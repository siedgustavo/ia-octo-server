from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path
from typing import Any
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel

from .cli import OctofanCli, percent_to_pwm
from .config import AppConfig, DisplayConfig, WatchdogConfig, load_config, save_config
from .control import (
    CriticalTemperatureGuard,
    GpuFanRamp,
    calculate_fan_control_decision,
    clamp_active_fan_percent,
)
from .display import render_display, resolve_display_title
from .docker import DockerApiClient
from .flux import FluxClient, FluxStatus
from .hostwatchdog import HostWatchdog
from .llamacpp import LlamaCppClient, LlamaCppStatus
from .metrics import metrics_payload, update_metrics, watchdog_metric
from .nvidia import NvidiaSmi, NvidiaStatus
from .ollama import OllamaClient, OllamaStatus
from .parser import ControllerStatus
from .strata import StrataClient, StrataStatus
from .watchdog import WatchdogResult, gpu_watchdog_errors, run_watchdog_checks


CONFIG_PATH = Path(os.getenv("OCTOFAN_CONFIG", "/config/octofan.yaml"))
BIN_PATH = os.getenv("OCTOFAN_BIN", "/opt/octofan/fan_controller_cli")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    tasks = [
        asyncio.create_task(poll_loop()),
        asyncio.create_task(watchdog_loop()),
        asyncio.create_task(display_loop()),
        asyncio.create_task(led_loop()),
    ]
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        # Intentional stop (compose recreate/stop): do not let the chipset timer reset the host.
        _disarm_host_watchdog("controller shutdown")


app = FastAPI(title="Octofan AI Controller", version="0.1.0", lifespan=lifespan)
cli = OctofanCli(BIN_PATH)
llamacpp_client = LlamaCppClient()
ollama_client = OllamaClient()
strata_client = StrataClient()
flux_client = FluxClient()
nvidia_smi = NvidiaSmi()
docker_client = DockerApiClient()
critical_temperature_guard = CriticalTemperatureGuard()
state: dict[str, Any] = {
    "config": load_config(CONFIG_PATH),
    "status": ControllerStatus(ok=False, error="not polled yet"),
    "llamacpp": LlamaCppStatus(),
    "ollama": OllamaStatus(),
    "strata": StrataStatus(),
    "flux": FluxStatus(),
    "nvidia": NvidiaStatus(ok=False, gpus=[], error="not polled yet"),
    "nvidia_ready": False,
    "target_fan": None,
    "fan_control": None,
    "applied_fan_target": None,
    "applied_fan_ids": [],
    "gpu_idle_since": None,
    "gpu_idle_stop_active": False,
    "eeprom_display_signature": None,
    "led_modes": {},
    "events": [],
    "watchdog": None,
    "watchdog_maintenance_until": None,
    "host_watchdog": None,
    "host_watchdog_error": None,
    "ai_watchdog_down": None,
    "ai_recovery_failures": 0,
    "ai_recovery_cooldown_until": None,
    "ai_recovery_restarts": 0,
}


class ManualFanRequest(BaseModel):
    percent: int


class DisplayRenderRequest(BaseModel):
    profile: str | None = None


async def poll_loop() -> None:
    gpu_ramp = GpuFanRamp()
    previous_fan_config = None
    while True:
        cfg: AppConfig = state["config"]
        if cfg.fans != previous_fan_config:
            gpu_ramp.reset()
            previous_fan_config = cfg.fans.model_copy()
        status = await asyncio.to_thread(cli.status)
        llamacpp = await llamacpp_client.status(cfg.llamacpp)
        ollama = await ollama_client.status(cfg.ollama.base_url, cfg.ollama.enabled, cfg.ollama.timeout_seconds)
        strata = await strata_client.status_any(
            [(e.name, e.base_url) for e in cfg.strata.resolved_endpoints()],
            cfg.strata.enabled,
            cfg.strata.timeout_seconds,
        )
        flux = await flux_client.status(cfg.flux.base_url, cfg.flux.enabled, cfg.flux.timeout_seconds)
        nvidia = await asyncio.to_thread(nvidia_smi.status)
        ai_generating = llamacpp.generating or (ollama.enabled and ollama.generating)
        gpu_idle_stop_active = _gpu_idle_stop_active(cfg, status, nvidia, ai_generating)
        critical_confirmed = critical_temperature_guard.observe(status, cfg.fans, nvidia)
        fan_control = calculate_fan_control_decision(
            status,
            cfg.fans,
            state["target_fan"],
            ai_generating,
            gpu_idle_stop_active,
            nvidia,
            critical_confirmed,
            gpu_ramp,
        )
        target = fan_control.target_percent
        fan_ids = sorted(status.fans.keys()) if status.ok and status.fans else list(range(12))
        desired_pwm = percent_to_pwm(target)
        hardware_drifted = any(
            fan.current_pwm is not None and fan.current_pwm != desired_pwm
            for fan in status.fans.values()
        )
        if target != state["applied_fan_target"] or fan_ids != state["applied_fan_ids"] or hardware_drifted:
            try:
                await asyncio.to_thread(cli.set_all_fans_percent, fan_ids, target)
                state["applied_fan_target"] = target
                state["applied_fan_ids"] = fan_ids
            except Exception as exc:
                _event(f"failed to set fan target: {exc}")
        state.update(
            status=status,
            llamacpp=llamacpp,
            ollama=ollama,
            strata=strata,
            flux=flux,
            nvidia=nvidia,
            nvidia_ready=True,
            target_fan=target,
            fan_control=fan_control,
            gpu_idle_stop_active=gpu_idle_stop_active,
        )
        update_metrics(status, llamacpp, target, nvidia, fan_control, strata=strata, ollama=ollama, flux=flux)
        await asyncio.sleep(cfg.fans.poll_interval_seconds)


async def watchdog_loop() -> None:
    configured = False
    unhealthy_failures = 0
    gpu_recovery_deadline: float | None = None
    loop_started = time.monotonic()
    while True:
        cfg: AppConfig = state["config"]
        _sync_host_watchdog(cfg.watchdog)
        if cfg.watchdog.enabled:
            if _watchdog_needs_rearm(configured, state["status"]):
                configured = False
                _event("watchdog disarmed in firmware, re-arming")
            if not configured:
                try:
                    await asyncio.to_thread(
                        cli.configure_watchdog, cfg.watchdog.short_timeout_seconds, cfg.watchdog.long_timeout_seconds
                    )
                    configured = True
                except Exception as exc:
                    _event(f"failed to configure watchdog: {exc}")
            maintenance_left = _watchdog_maintenance_seconds_left()
            watchdog_metric.labels("maintenance").set(1 if maintenance_left else 0)
            base = await run_watchdog_checks(cfg.watchdog)
            gpu_errors = gpu_watchdog_errors(state["nvidia"], cfg.watchdog.gpus_expected) if state["nvidia_ready"] else []
            blocking, gpu_recovery_deadline, run_recovery, gpu_note = _gpu_recovery_state(
                gpu_errors, gpu_recovery_deadline, time.monotonic(), cfg.watchdog
            )
            if run_recovery:
                _event(f"GPU watchdog: {gpu_errors[0]}; restarting {cfg.watchdog.gpu_recovery_restart_containers or 'nothing configured'} before escalating to firmware reset")
                asyncio.create_task(_restart_containers(cfg.watchdog.gpu_recovery_restart_containers, "GPU watchdog"))
            errors = list(base.errors)
            if gpu_errors:
                if blocking:
                    errors.extend(gpu_errors)
                elif gpu_note:
                    errors.append(gpu_note)
            ai_note = await _observe_ai_watchdog(cfg, time.monotonic())
            if ai_note:
                errors.append(ai_note)
            result = WatchdogResult(healthy=not base.errors and not blocking, checked=base.checked + (1 if gpu_errors else 0), errors=errors)
            state["watchdog"] = result
            if maintenance_left:
                await _feed_watchdogs("failed to feed watchdog during maintenance")
            elif result.healthy:
                unhealthy_failures = 0
                await _feed_watchdogs("failed to feed watchdog")
            else:
                unhealthy_failures += 1
                errors_text = ", ".join(result.errors)
                startup_grace = _watchdog_startup_grace_active(loop_started, time.monotonic())
                if startup_grace or _watchdog_in_grace_period(unhealthy_failures, cfg.watchdog.unhealthy_failures_before_reset):
                    _event(
                        "watchdog unhealthy "
                        f"({unhealthy_failures}/{cfg.watchdog.unhealthy_failures_before_reset}"
                        f"{', startup grace' if startup_grace else ''}): {errors_text}"
                    )
                    await _feed_watchdogs("failed to feed watchdog during unhealthy grace period")
                else:
                    _event(f"watchdog unhealthy: {errors_text}")
        else:
            configured = False
            unhealthy_failures = 0
            gpu_recovery_deadline = None
            state["watchdog"] = None
            state["ai_watchdog_down"] = None
            state["ai_recovery_failures"] = 0
            state["ai_recovery_cooldown_until"] = None
            if cfg.watchdog.keepalive_when_disabled:
                await _feed_watchdogs("failed to keep watchdog alive")
        await asyncio.sleep(cfg.watchdog.feed_interval_seconds)


async def _feed_watchdogs(failure_message: str) -> None:
    """Feed the Octofan firmware and, independently, the host hardware watchdog."""
    try:
        await asyncio.to_thread(cli.feed_watchdog)
    except Exception as exc:
        _event(f"{failure_message}: {exc}")
    host: HostWatchdog | None = state["host_watchdog"]
    if host is not None and host.armed:
        try:
            host.feed()
        except OSError as exc:
            _event(f"failed to feed host watchdog {host.device}: {exc}")


def _sync_host_watchdog(cfg: WatchdogConfig) -> None:
    """Open, reconfigure or close the host watchdog to match the config.

    It runs under the same policy as the firmware feed: armed while the reset policy
    is enabled or kept alive, closed (magic 'V') when neither applies.
    """
    host: HostWatchdog | None = state["host_watchdog"]
    wanted = cfg.host_device if (cfg.enabled or cfg.keepalive_when_disabled) else None
    if host is not None and (wanted != host.device or cfg.host_timeout_seconds != host.requested_timeout):
        _disarm_host_watchdog("config changed")
        host = None
    if wanted and host is None:
        candidate = HostWatchdog(wanted, cfg.host_timeout_seconds)
        try:
            candidate.open()
        except OSError as exc:
            message = f"cannot arm host watchdog {wanted}: {exc}"
            if state["host_watchdog_error"] != message:
                _event(message)
            state["host_watchdog_error"] = message
        else:
            state["host_watchdog"] = candidate
            state["host_watchdog_error"] = None
            _event(f"host watchdog {wanted} armed, timeout {candidate.timeout}s")
    host = state["host_watchdog"]
    watchdog_metric.labels("host_armed").set(1 if host is not None and host.armed else 0)
    watchdog_metric.labels("host_timeout_seconds").set((host.timeout or 0) if host is not None else 0)


def _disarm_host_watchdog(reason: str) -> None:
    host: HostWatchdog | None = state["host_watchdog"]
    state["host_watchdog"] = None
    if host is None:
        return
    try:
        host.disarm()
        _event(f"host watchdog {host.device} disarmed ({reason})")
    except OSError as exc:
        _event(f"failed to disarm host watchdog {host.device} ({reason}): {exc}")


def _watchdog_in_grace_period(unhealthy_failures: int, threshold: int) -> bool:
    return unhealthy_failures < threshold


def _watchdog_startup_grace_active(loop_started: float, now: float, grace_seconds: float = 120.0) -> bool:
    return now - loop_started < grace_seconds


def _gpu_recovery_state(
    gpu_errors: list[str],
    deadline: float | None,
    now: float,
    cfg: WatchdogConfig,
) -> tuple[bool, float | None, bool, str | None]:
    if not gpu_errors:
        return False, None, False, None
    if not cfg.gpu_recovery_enabled:
        return True, deadline, False, None
    if deadline is None:
        return False, now + cfg.gpu_recovery_grace_seconds, True, "GPU recovery in progress"
    if now < deadline:
        return False, deadline, False, "GPU recovery in progress"
    return True, deadline, False, "GPU recovery exhausted"


def _watchdog_maintenance_seconds_left() -> int:
    until = state.get("watchdog_maintenance_until")
    if until is None:
        return 0
    left = until - time.monotonic()
    if left <= 0:
        state["watchdog_maintenance_until"] = None
        return 0
    return int(left)


def _ai_recovery_cooldown_seconds_left() -> int:
    until = state.get("ai_recovery_cooldown_until")
    if until is None:
        return 0
    left = until - time.monotonic()
    if left <= 0:
        return 0
    return int(left)


def _ai_watchdog_down(cfg: AppConfig, ollama: OllamaStatus, strata: StrataStatus) -> str | None:
    """Name of the enabled inference backend that is currently failing health.

    A backend whose first poll has not landed yet (empty base_url) is not judged:
    the daemon must not restart a healthy service during its own startup.
    """
    if cfg.strata.enabled and strata.base_url and not strata.up:
        return "strata"
    if cfg.ollama.enabled and ollama.base_url and not ollama.up:
        return "ollama"
    return None


def _ai_recovery_decision(
    down: str | None,
    starting: bool,
    failures: int,
    cooldown_until: float | None,
    now: float,
    cfg: WatchdogConfig,
) -> tuple[int, float | None, bool, str | None]:
    """Return (failures, cooldown_until, run_restart, note) for the AI health check.

    Unlike GPU recovery this never blocks the firmware feed: restarting the model
    server is the whole recovery, and GGUF load times exceed any sane reset timeout.
    """
    if down is None or starting:
        return 0, cooldown_until, False, None
    if cooldown_until is not None and now < cooldown_until:
        return 0, cooldown_until, False, f"AI recovery cooldown: {down} still down after restart"
    if not cfg.ai_recovery_enabled or not cfg.ai_recovery_restart_containers:
        # Do not bank failures while recovery is off: re-enabling it must not
        # fire an immediate restart for an outage that was intentional.
        return 0, cooldown_until, False, f"AI down: {down}"
    failures += 1
    if failures < cfg.ai_recovery_min_failures:
        return failures, cooldown_until, False, f"AI down: {down} ({failures}/{cfg.ai_recovery_min_failures})"
    containers = ", ".join(cfg.ai_recovery_restart_containers)
    return 0, now + cfg.ai_recovery_cooldown_seconds, True, f"AI recovery: restarting {containers}"


def _any_container_starting(container_names: list[str]) -> bool:
    """True while any listed container is inside its healthcheck start period.

    That is the model-load window (Strata declares 600 s); restarting during it
    would only restart the load.
    """
    return any(docker_client.container_health(name) == "starting" for name in container_names)


async def _observe_ai_watchdog(cfg: AppConfig, now: float) -> str | None:
    """Track inference-backend health for the watchdog and restart on persistent failure.

    Returns an informational note for the watchdog status. It never affects the
    healthy/unhealthy result that gates the firmware feed.
    """
    down = _ai_watchdog_down(cfg, state["ollama"], state["strata"])
    state["ai_watchdog_down"] = down
    starting = (
        down is not None
        and cfg.watchdog.ai_recovery_enabled
        and bool(cfg.watchdog.ai_recovery_restart_containers)
        and await asyncio.to_thread(_any_container_starting, cfg.watchdog.ai_recovery_restart_containers)
    )
    failures, cooldown_until, run_restart, note = _ai_recovery_decision(
        down,
        starting,
        state["ai_recovery_failures"],
        state["ai_recovery_cooldown_until"],
        now,
        cfg.watchdog,
    )
    state["ai_recovery_failures"] = failures
    state["ai_recovery_cooldown_until"] = cooldown_until
    if starting:
        return f"AI recovery: {down} model load in progress (docker health starting)"
    if run_restart:
        state["ai_recovery_restarts"] += 1
        watchdog_metric.labels("ai_recovery_restarts").set(state["ai_recovery_restarts"])
        _event(f"AI watchdog: {down} health failing; restarting {', '.join(cfg.watchdog.ai_recovery_restart_containers)}")
        asyncio.create_task(_restart_containers(cfg.watchdog.ai_recovery_restart_containers, "AI watchdog"))
        return note
    if down and failures == 1:
        _event(f"AI watchdog: {down} health check failed")
    return note


async def _restart_containers(container_names: list[str], reason: str) -> None:
    """Restart the listed containers that are running.

    A stopped one is left alone: the model backends (Strata, Maya) share the GPUs
    and llama-swap stops the one not in use; starting it would take the GPUs from
    the other. If Docker cannot say, the container is restarted as before.
    """
    restarted = 0
    for name in container_names:
        running = await asyncio.to_thread(docker_client.container_running, name)
        if running is False:
            continue
        ok = await asyncio.to_thread(docker_client.restart_container, name)
        restarted += 1
        _event(f"{reason}: container {name} restart {'ok' if ok else 'FAILED'}")
    if container_names and not restarted:
        _event(f"{reason}: none of {', '.join(container_names)} is running; nothing restarted")


def _watchdog_needs_rearm(configured: bool, status: ControllerStatus) -> bool:
    if not configured or not status.ok:
        return False
    return status.watchdog_mode in (None, 0)


async def display_loop() -> None:
    while True:
        cfg: AppConfig = state["config"]
        if cfg.display.enabled:
            await _write_display(cfg.display.profile)
        await asyncio.sleep(cfg.display.refresh_interval_seconds)


async def led_loop() -> None:
    while True:
        cfg: AppConfig = state["config"]
        try:
            if cfg.leds.enabled:
                desired = _desired_led_modes(
                    cfg, state["status"], state["llamacpp"], state["ollama"], state["strata"], state["nvidia"]
                )
                await asyncio.to_thread(_apply_led_modes, desired)
        except Exception as exc:
            _event(f"failed to update leds: {exc}")
        await asyncio.sleep(cfg.leds.poll_interval_seconds)


@app.get("/", response_class=HTMLResponse)
async def index() -> str:
    return UI_HTML


@app.get("/metrics")
async def metrics() -> Response:
    return Response(metrics_payload(), media_type="text/plain; version=0.0.4")


@app.get("/api/status")
async def api_status() -> dict[str, Any]:
    return serialize_status()


@app.get("/api/config")
async def api_config() -> dict[str, Any]:
    return state["config"].model_dump(mode="json")


@app.put("/api/config")
async def api_update_config(payload: dict[str, Any]) -> dict[str, Any]:
    cfg = AppConfig.model_validate(payload)
    save_config(CONFIG_PATH, cfg)
    state["config"] = cfg
    _event("config updated")
    return cfg.model_dump(mode="json")


@app.post("/api/fans/manual")
async def api_fans_manual(req: ManualFanRequest) -> dict[str, Any]:
    cfg: AppConfig = state["config"]
    cfg.fans.mode = "manual"
    cfg.fans.manual_percent = clamp_active_fan_percent(req.percent, cfg.fans)
    save_config(CONFIG_PATH, cfg)
    state["config"] = cfg
    state["applied_fan_target"] = None
    state["applied_fan_ids"] = []
    try:
        status: ControllerStatus = state["status"]
        fan_ids = sorted(status.fans.keys()) if status.ok and status.fans else list(range(12))
        await asyncio.to_thread(cli.set_all_fans_percent, fan_ids, cfg.fans.manual_percent)
        state["applied_fan_target"] = cfg.fans.manual_percent
        state["applied_fan_ids"] = fan_ids
    except Exception as exc:
        _event(f"failed to set manual fans: {exc}")
    _event(f"manual fan set to {cfg.fans.manual_percent}%")
    return {"ok": True, "percent": cfg.fans.manual_percent}


@app.post("/api/fans/auto")
async def api_fans_auto() -> dict[str, Any]:
    cfg: AppConfig = state["config"]
    cfg.fans.mode = "auto"
    save_config(CONFIG_PATH, cfg)
    state["config"] = cfg
    state["applied_fan_target"] = None
    state["applied_fan_ids"] = []
    _event("auto fan enabled")
    return {"ok": True}


@app.post("/api/display/render")
async def api_display_render(req: DisplayRenderRequest) -> dict[str, Any]:
    return {"ok": True, "lines": await _write_display(req.profile, force_eeprom=True)}


@app.post("/api/watchdog/test")
async def api_watchdog_test() -> dict[str, Any]:
    result = await run_watchdog_checks(state["config"].watchdog)
    return {"healthy": result.healthy, "checked": result.checked, "errors": result.errors}


class WatchdogMaintenanceRequest(BaseModel):
    minutes: int


@app.post("/api/watchdog/maintenance")
async def api_watchdog_maintenance(req: WatchdogMaintenanceRequest) -> dict[str, Any]:
    if req.minutes <= 0:
        state["watchdog_maintenance_until"] = None
        _event("watchdog maintenance disabled")
    elif req.minutes > 240:
        raise HTTPException(422, "maintenance minutes must be between 0 and 240")
    else:
        state["watchdog_maintenance_until"] = time.monotonic() + req.minutes * 60
        _event(f"watchdog maintenance enabled for {req.minutes} minutes: feeding regardless of checks")
    return {"maintenance_seconds_left": _watchdog_maintenance_seconds_left()}


@app.post("/api/calibrate-fans")
async def api_calibrate_fans() -> dict[str, Any]:
    status: ControllerStatus = state["status"]
    if not status.ok:
        raise HTTPException(503, "controller unavailable")
    for fan_id in sorted(status.fans.keys()):
        max_rpm = status.fans[fan_id].rpm or 0
        await asyncio.to_thread(cli.set_fan_max_rpm, fan_id, max_rpm)
    _event("fan calibration saved from current RPM")
    return {"ok": True}


async def _write_display(profile: str | None, force_eeprom: bool = False) -> list[str]:
    cfg: AppConfig = state["config"]
    display_cfg = cfg.display.model_copy(update={"profile": profile or cfg.display.profile})
    lines = render_display(
        state["status"],
        display_cfg,
        state["target_fan"],
        state["llamacpp"],
        state["nvidia"],
        state["ollama"],
        state["strata"],
    )
    try:
        # Several USB CLI calls (~0.3-0.6 s each): run them off the event loop so
        # the watchdog checks and the API keep their timing.
        await asyncio.to_thread(_push_display_lines, display_cfg, lines, force_eeprom)
    except Exception as exc:
        _event(f"failed to update display: {exc}")
    return lines


def _push_display_lines(display_cfg: DisplayConfig, lines: list[str], force_eeprom: bool) -> None:
    signature = (resolve_display_title(display_cfg), display_cfg.profile)
    title_written = False
    if display_cfg.persist_to_eeprom and (force_eeprom or state["eeprom_display_signature"] != signature):
        cli.oled_text(0, 0, 4, "0")
        cli.oled_text(0, 0, 3, lines[0])
        title_written = True
        for y, line in enumerate(lines[2:], start=2):
            cli.oled_text(0, y, 2, line)
        state["eeprom_display_signature"] = signature

    for y, line in enumerate(lines):
        if y == 0:
            if not display_cfg.persist_to_eeprom and not title_written:
                cli.oled_text(0, 0, 3, line)
        elif y == 1:
            continue
        else:
            cli.oled_text(0, y, 0, line)


def serialize_status() -> dict[str, Any]:
    status: ControllerStatus = state["status"]
    watchdog = state["watchdog"]
    gpu_idle_since = state["gpu_idle_since"]
    return {
        "controller": {
            "ok": status.ok,
            "error": status.error,
            "serial": status.serial,
            "versions": {
                "cli": status.version_cli,
                "fw": status.version_fw,
                "hw": status.version_hw,
                "boot": status.version_boot,
            },
            "intake_temp_c": status.intake_temp_c,
            "exhaust_temp_c": status.exhaust_temp_c,
            "power_ac_total_w": status.power_ac_total_w,
        },
        "fans": {k: vars(v) for k, v in status.fans.items()},
        "psus": {k: vars(v) for k, v in status.psus.items()},
        "bme280": {k: vars(v) for k, v in status.bme280.items()},
        "watchdog": None if watchdog is None else vars(watchdog),
        "watchdog_maintenance_seconds_left": _watchdog_maintenance_seconds_left(),
        "host_watchdog": _host_watchdog_status(),
        "llamacpp": state["llamacpp"].to_dict(),
        "ollama": state["ollama"].to_dict(),
        "strata": state["strata"].to_dict(),
        "flux": state["flux"].to_dict(),
        "ai_recovery": {
            "down": state.get("ai_watchdog_down"),
            "consecutive_failures": state.get("ai_recovery_failures", 0),
            "cooldown_seconds_left": _ai_recovery_cooldown_seconds_left(),
            "restarts": state.get("ai_recovery_restarts", 0),
        },
        "nvidia": state["nvidia"].to_dict(),
        "leds": {
            "enabled": state["config"].leds.enabled,
            "modes": dict(state["led_modes"]),
        },
        "target_fan_percent": state["target_fan"],
        "fan_control": vars(state["fan_control"]) if state["fan_control"] else None,
        "gpu_idle_seconds": None if gpu_idle_since is None else round(time.monotonic() - gpu_idle_since, 1),
        "gpu_idle_stop_active": state["gpu_idle_stop_active"],
        "events": state["events"][-50:],
    }


def _host_watchdog_status() -> dict[str, Any] | None:
    host: HostWatchdog | None = state["host_watchdog"]
    if host is None:
        error = state["host_watchdog_error"]
        return None if error is None else {"armed": False, "error": error}
    return {"armed": host.armed, "device": host.device, "timeout_seconds": host.timeout}


def _event(message: str) -> None:
    state["events"].append(message)
    state["events"] = state["events"][-200:]


def _desired_led_modes(
    cfg: AppConfig,
    status: ControllerStatus,
    llamacpp: LlamaCppStatus,
    ollama: OllamaStatus,
    strata: StrataStatus,
    nvidia: NvidiaStatus,
) -> dict[int, int]:
    leds = cfg.leds
    controlled_ids = {leds.warning_led_id, leds.online_led_id, leds.activity_led_id}
    desired = {led_id: leds.off_mode for led_id in controlled_ids}
    ai_health_ok = (
        (not cfg.llamacpp.enabled or llamacpp.ok)
        and (not cfg.ollama.enabled or ollama.up)
        and (not cfg.strata.enabled or strata.up)
    )
    if status.ok and ai_health_ok:
        desired[leds.online_led_id] = leds.on_mode
    if _led_activity_active(cfg, nvidia):
        desired[leds.activity_led_id] = leds.fast_blink_mode
    if not status.ok or not ai_health_ok:
        desired[leds.warning_led_id] = leds.slow_blink_mode
    return desired


def _led_activity_active(cfg: AppConfig, nvidia: NvidiaStatus) -> bool:
    if not nvidia.ok:
        return False
    for gpu in nvidia.gpus:
        if (
            gpu.utilization_gpu_percent is not None
            and gpu.utilization_gpu_percent >= cfg.leds.gpu_activity_utilization_percent
        ):
            return True
        if gpu.power_draw_watts is not None and gpu.power_draw_watts >= cfg.leds.gpu_activity_power_watts:
            return True
    return False


def _apply_led_modes(desired: dict[int, int]) -> None:
    previous: dict[int, int] = state["led_modes"]
    for led_id, mode in sorted(desired.items()):
        if previous.get(led_id) == mode:
            continue
        cli.set_led(led_id, mode)
        previous[led_id] = mode
    for led_id in sorted(set(previous) - set(desired)):
        cli.set_led(led_id, state["config"].leds.off_mode)
        del previous[led_id]


def _gpu_idle_stop_active(
    cfg: AppConfig,
    status: ControllerStatus,
    nvidia: NvidiaStatus,
    ai_generating: bool,
) -> bool:
    fans = cfg.fans
    now = time.monotonic()
    if not _gpu_idle_stop_candidate(cfg, status, nvidia, ai_generating):
        state["gpu_idle_since"] = None
        return False

    if state["gpu_idle_since"] is None:
        state["gpu_idle_since"] = now
    return now - state["gpu_idle_since"] >= fans.gpu_idle_stop_delay_seconds


def _gpu_idle_stop_candidate(
    cfg: AppConfig,
    status: ControllerStatus,
    nvidia: NvidiaStatus,
    ai_generating: bool,
) -> bool:
    fans = cfg.fans
    intake_temp = status.intake_temp_c
    if (
        not fans.gpu_idle_stop_enabled
        or fans.mode != "auto"
        or not status.ok
        or intake_temp is None
        or intake_temp > fans.gpu_idle_max_intake_temp_c
        or ai_generating
        or not nvidia.ok
        or not nvidia.gpus
    ):
        return False

    for gpu in nvidia.gpus:
        if gpu.temperature_gpu_c is None or gpu.temperature_gpu_c > fans.gpu_idle_max_gpu_temp_c:
            return False
        if gpu.utilization_gpu_percent is None or gpu.utilization_gpu_percent > fans.gpu_idle_utilization_percent:
            return False
        if gpu.power_draw_watts is None or gpu.power_draw_watts > fans.gpu_idle_power_watts:
            return False
        if (gpu.encoder_sessions or 0) > 0 or (gpu.decoder_sessions or 0) > 0:
            return False
    return True


UI_HTML = """
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Octofan AI Controller</title>
  <style>
    body{font-family:system-ui,Arial,sans-serif;margin:0;background:#111827;color:#e5e7eb}
    main{max-width:1120px;margin:0 auto;padding:24px}
    section{border-top:1px solid #374151;padding:18px 0}
    label{display:block;margin:10px 0 4px;color:#93c5fd}
    input,select,button{font:inherit;padding:8px;border-radius:6px;border:1px solid #4b5563;background:#1f2937;color:#fff}
    button{cursor:pointer;background:#2563eb;border-color:#2563eb;margin-top:12px}
    .grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:12px}
    .metric{background:#1f2937;padding:14px;border-radius:8px}
    pre{white-space:pre-wrap;background:#0b1220;padding:12px;border-radius:8px}
  </style>
</head>
<body><main>
  <h1>Octofan AI Controller</h1>
  <section class="grid" id="metrics"></section>
  <section>
    <h2>Fans</h2>
    <label>Mode <select id="fanMode"><option>auto</option><option>manual</option></select></label>
    <div class="grid">
      <label>Min fan % <input id="minFan" type="number"></label>
      <label>Max fan % <input id="maxFan" type="number"></label>
      <label>Manual fan % <input id="manualFan" type="number"></label>
      <label>Intake ramp start C <input id="intakeStart" type="number" step="0.5"></label>
      <label>Intake full speed C <input id="intakeFull" type="number" step="0.5"></label>
      <label>Intake critical C <input id="intakeCritical" type="number" step="0.5"></label>
      <label>Exhaust ramp start C <input id="exhaustStart" type="number" step="0.5"></label>
      <label>Exhaust full speed C <input id="exhaustFull" type="number" step="0.5"></label>
      <label>Exhaust critical C <input id="exhaustCritical" type="number" step="0.5"></label>
      <label>Delta ramp start C <input id="deltaStart" type="number" step="0.5"></label>
      <label>Delta full speed C <input id="deltaFull" type="number" step="0.5"></label>
      <label>Delta critical C <input id="deltaCritical" type="number" step="0.5"></label>
      <label>GPU ramp start C <input id="gpuStart" type="number" step="0.5"></label>
      <label>GPU full speed C <input id="gpuFull" type="number" step="0.5"></label>
      <label>GPU critical C <input id="gpuCritical" type="number" step="0.5"></label>
      <label>GPU curve max fan % <input id="gpuCurveMax" type="number"></label>
    </div>
    <button onclick="saveConfig()">Save config</button>
    <button onclick="applyManualFan()">Apply manual fan</button>
    <button onclick="autoFan()">Auto mode</button>
  </section>
  <section>
    <h2>Display</h2>
    <label>Profile <select id="displayProfile"><option>ai</option><option>system</option><option>thermal</option><option>power</option></select></label>
    <button onclick="renderDisplay()">Render now</button>
    <pre id="display"></pre>
  </section>
  <section>
    <h2>Watchdog</h2>
    <label><input id="watchdogEnabled" type="checkbox"> Enabled</label>
    <label>Check target <input id="watchdogTarget"></label>
    <button onclick="saveConfig()">Save config</button>
    <button onclick="testWatchdog()">Test watchdog</button>
    <pre id="watchdog"></pre>
  </section>
  <section>
    <h2>Raw status</h2><pre id="raw"></pre>
  </section>
</main>
<script>
let cfg={}
async function refresh(){
  cfg=await (await fetch('/api/config')).json()
  const st=await (await fetch('/api/status')).json()
  fanMode.value=cfg.fans.mode; minFan.value=cfg.fans.min_percent
  maxFan.value=cfg.fans.max_percent; manualFan.value=cfg.fans.manual_percent
  intakeStart.value=cfg.fans.intake_ramp_start_c; intakeFull.value=cfg.fans.intake_full_speed_c; intakeCritical.value=cfg.fans.intake_critical_c
  exhaustStart.value=cfg.fans.exhaust_ramp_start_c; exhaustFull.value=cfg.fans.exhaust_full_speed_c; exhaustCritical.value=cfg.fans.exhaust_critical_c
  deltaStart.value=cfg.fans.delta_ramp_start_c; deltaFull.value=cfg.fans.delta_full_speed_c; deltaCritical.value=cfg.fans.delta_critical_c
  gpuStart.value=cfg.fans.gpu_ramp_start_c; gpuFull.value=cfg.fans.gpu_full_speed_c; gpuCritical.value=cfg.fans.gpu_critical_c
  gpuCurveMax.value=cfg.fans.gpu_curve_max_percent
  displayProfile.value=cfg.display.profile; watchdogEnabled.checked=cfg.watchdog.enabled
  watchdogTarget.value=(cfg.watchdog.checks[0]||{target:'host.docker.internal:22'}).target
  metrics.innerHTML=[
    ['Controller', st.controller.ok?'OK':'DOWN'],
    ['Intake', st.controller.intake_temp_c+' C'],
    ['Exhaust', st.controller.exhaust_temp_c+' C'],
    ['Target fan', st.target_fan_percent+' %'],
    ['Fan policy', st.fan_control ? st.fan_control.reason+' ('+st.fan_control.raw_target_percent+' % demand)' : '--'],
    ['Power', st.controller.power_ac_total_w+' W'],
    ['llama.cpp', st.llamacpp.available_models+' available / '+st.llamacpp.running_models+' generating'],
    ['Strata', st.strata.enabled ? (st.strata.up ? st.strata.loaded_models+'/'+st.strata.total_models+' loaded' : 'DOWN') : 'disabled'],
    ['Flux', st.flux.enabled ? (st.flux.up ? 'up' : 'DOWN') : 'disabled'],
    ['AI recovery', st.ai_recovery.down ? ('down: '+st.ai_recovery.down+' ('+st.ai_recovery.consecutive_failures+' fails, '+st.ai_recovery.restarts+' restarts)') : 'ok'],
    ['AI activity', (st.nvidia.gpus||[]).some(g=>g.utilization_gpu_percent>=cfg.leds.gpu_activity_utilization_percent || g.power_draw_watts>=cfg.leds.gpu_activity_power_watts) ? 'GPU active' : 'idle'],
    ['LEDs', st.leds.enabled ? JSON.stringify(st.leds.modes) : 'disabled'],
    ['GPUs', (st.nvidia.gpus||[]).length],
    ['GPU temp', (st.nvidia.gpus||[]).map(g=>g.temperature_gpu_c+' C').join(' / ') || '--']
  ].map(([k,v])=>`<div class="metric"><b>${k}</b><br>${v}</div>`).join('')
  raw.textContent=JSON.stringify(st,null,2)
}
async function saveConfig(){
  cfg.fans.mode=fanMode.value
  cfg.fans.min_percent=parseInt(minFan.value); cfg.fans.max_percent=parseInt(maxFan.value); cfg.fans.manual_percent=parseInt(manualFan.value)
  cfg.fans.intake_ramp_start_c=parseFloat(intakeStart.value); cfg.fans.intake_full_speed_c=parseFloat(intakeFull.value); cfg.fans.intake_critical_c=parseFloat(intakeCritical.value)
  cfg.fans.exhaust_ramp_start_c=parseFloat(exhaustStart.value); cfg.fans.exhaust_full_speed_c=parseFloat(exhaustFull.value); cfg.fans.exhaust_critical_c=parseFloat(exhaustCritical.value)
  cfg.fans.delta_ramp_start_c=parseFloat(deltaStart.value); cfg.fans.delta_full_speed_c=parseFloat(deltaFull.value); cfg.fans.delta_critical_c=parseFloat(deltaCritical.value)
  cfg.fans.gpu_ramp_start_c=parseFloat(gpuStart.value); cfg.fans.gpu_full_speed_c=parseFloat(gpuFull.value); cfg.fans.gpu_critical_c=parseFloat(gpuCritical.value)
  cfg.fans.gpu_curve_max_percent=parseInt(gpuCurveMax.value)
  cfg.display.profile=displayProfile.value; cfg.watchdog.enabled=watchdogEnabled.checked
  cfg.watchdog.checks=[{type: watchdogTarget.value.startsWith('http')?'http':'tcp', target: watchdogTarget.value, timeout_seconds:1}]
  await fetch('/api/config',{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(cfg)})
  refresh()
}
async function applyManualFan(){await fetch('/api/fans/manual',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({percent:parseInt(manualFan.value)})}); refresh()}
async function autoFan(){await fetch('/api/fans/auto',{method:'POST'}); refresh()}
async function renderDisplay(){const r=await (await fetch('/api/display/render',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({profile:displayProfile.value})})).json(); display.textContent=r.lines.join('\\n')}
async function testWatchdog(){watchdog.textContent=JSON.stringify(await (await fetch('/api/watchdog/test',{method:'POST'})).json(),null,2)}
refresh(); setInterval(refresh,5000)
</script></body></html>
"""
