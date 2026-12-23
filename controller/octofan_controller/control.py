from __future__ import annotations

from dataclasses import dataclass
from time import monotonic

from .config import FanConfig
from .nvidia import NvidiaStatus
from .parser import ControllerStatus, is_sane_temperature


@dataclass(frozen=True)
class FanControlDecision:
    target_percent: int
    raw_target_percent: int
    reason: str
    temperature_delta_c: float | None = None
    intake_target_percent: int | None = None
    exhaust_target_percent: int | None = None
    delta_target_percent: int | None = None
    gpu_target_percent: int | None = None
    gpu_load_target_percent: int | None = None
    gpu_memory_target_percent: int | None = None


@dataclass
class GpuFanRamp:
    warm_since: float | None = None
    loaded_since: float | None = None
    last_sample: float | None = None

    def reset(self) -> None:
        self.warm_since = self.loaded_since = self.last_sample = None

    def apply(
        self,
        cfg: FanConfig,
        nvidia: NvidiaStatus,
        temperature: float,
        thermal_target: int,
    ) -> tuple[int, int | None]:
        now = monotonic()
        max_sample_gap = max(30, 3 * cfg.poll_interval_seconds)
        if self.last_sample is not None and now - self.last_sample > max_sample_gap:
            self.reset()
        self.last_sample = now

        self.warm_since = _active_since(temperature > cfg.gpu_ramp_start_c, self.warm_since, now)
        bypass = cfg.gpu_ramp_bypass_c if cfg.gpu_ramp_bypass_c is not None else cfg.gpu_full_speed_c
        if temperature >= bypass:
            # Keep following the normal curve while the GPU cools after crossing the bypass.
            self.warm_since = now - cfg.gpu_ramp_delay_seconds
        elif self.warm_since is not None and now - self.warm_since < cfg.gpu_ramp_delay_seconds:
            thermal_target = cfg.min_percent

        load_threshold = cfg.gpu_load_power_watts
        loaded = load_threshold is not None and any(
            gpu.power_draw_watts is not None and gpu.power_draw_watts >= load_threshold
            for gpu in nvidia.gpus
        )
        self.loaded_since = _active_since(loaded, self.loaded_since, now)
        load_target = None
        if self.loaded_since is not None and now - self.loaded_since >= cfg.gpu_ramp_delay_seconds:
            load_target = max(cfg.min_percent, min(cfg.gpu_curve_max_percent, cfg.gpu_load_percent))
        return thermal_target, load_target


def _active_since(active: bool, since: float | None, now: float) -> float | None:
    if not active:
        return None
    return since if since is not None else now


@dataclass
class CriticalTemperatureGuard:
    source: str | None = None
    consecutive_samples: int = 0

    def observe(
        self,
        status: ControllerStatus,
        cfg: FanConfig,
        nvidia: NvidiaStatus | None = None,
    ) -> bool:
        source = critical_temperature_source(status, cfg, nvidia)
        if source is None:
            self.source = None
            self.consecutive_samples = 0
            return False
        if source == self.source:
            self.consecutive_samples += 1
        else:
            self.source = source
            self.consecutive_samples = 1
        return self.consecutive_samples >= cfg.critical_confirm_samples


def calculate_target_fan_percent(
    status: ControllerStatus,
    cfg: FanConfig,
    previous_percent: int | None,
    ai_generating: bool = False,
    gpu_idle_stop_active: bool = False,
    nvidia: NvidiaStatus | None = None,
) -> int:
    return calculate_fan_control_decision(
        status,
        cfg,
        previous_percent,
        ai_generating,
        gpu_idle_stop_active,
        nvidia,
    ).target_percent


def calculate_fan_control_decision(
    status: ControllerStatus,
    cfg: FanConfig,
    previous_percent: int | None,
    ai_generating: bool = False,
    gpu_idle_stop_active: bool = False,
    nvidia: NvidiaStatus | None = None,
    critical_confirmed: bool = True,
    gpu_ramp: GpuFanRamp | None = None,
) -> FanControlDecision:
    if not status.ok:
        if gpu_ramp is not None:
            gpu_ramp.reset()
        if cfg.mode == "manual":
            target = clamp_active_fan_percent(cfg.manual_percent, cfg)
            return FanControlDecision(target, target, "manual")
        target = calculate_fail_safe_target(cfg, previous_percent)
        return FanControlDecision(target, cfg.fail_safe_percent, "controller_fail_safe")

    intake = status.intake_temp_c
    exhaust = status.exhaust_temp_c
    intake_target = _temperature_curve_target(
        intake, cfg.intake_ramp_start_c, cfg.intake_full_speed_c, cfg
    )
    exhaust_target = _temperature_curve_target(
        exhaust, cfg.exhaust_ramp_start_c, cfg.exhaust_full_speed_c, cfg
    )
    temperature_delta = None
    if intake is not None and exhaust is not None:
        temperature_delta = max(0.0, exhaust - intake)
    delta_target = _temperature_curve_target(
        temperature_delta,
        cfg.delta_ramp_start_c,
        cfg.delta_full_speed_c,
        cfg,
    )

    gpu_temperatures = []
    gpu_memory_target = None
    if nvidia is not None and nvidia.ok:
        gpu_temperatures = [
            gpu.temperature_gpu_c
            for gpu in nvidia.gpus
            if is_sane_temperature(gpu.temperature_gpu_c)
        ]
        if cfg.gpu_memory_ramp_start_c is not None:
            hottest_memory = max(
                (gpu.temperature_memory_c for gpu in nvidia.gpus if is_sane_temperature(gpu.temperature_memory_c)),
                default=None,
            )
            gpu_memory_target = _temperature_curve_target(
                hottest_memory, cfg.gpu_memory_ramp_start_c, cfg.gpu_memory_full_speed_c,
                cfg, cfg.gpu_curve_max_percent,
            )
    max_gpu_temp = max(gpu_temperatures, default=None)
    gpu_target = _temperature_curve_target(
        max_gpu_temp,
        cfg.gpu_ramp_start_c,
        cfg.gpu_full_speed_c,
        cfg,
        cfg.gpu_curve_max_percent,
    )
    gpu_load_target = None
    if gpu_ramp is not None:
        if cfg.mode == "auto" and nvidia is not None and max_gpu_temp is not None and gpu_target is not None:
            gpu_target, gpu_load_target = gpu_ramp.apply(cfg, nvidia, max_gpu_temp, gpu_target)
        else:
            gpu_ramp.reset()

    candidates = {
        "intake": intake_target,
        "exhaust": exhaust_target,
        "delta": delta_target,
        "gpu": gpu_target,
        "gpu_load": gpu_load_target,
        "gpu_memory": gpu_memory_target,
    }
    available = {name: target for name, target in candidates.items() if target is not None}
    if cfg.mode == "manual":
        target = clamp_active_fan_percent(cfg.manual_percent, cfg)
        auto_demand = max(available.values(), default=target)
        return FanControlDecision(
            target_percent=target,
            raw_target_percent=auto_demand,
            reason="manual",
            temperature_delta_c=temperature_delta,
            intake_target_percent=intake_target,
            exhaust_target_percent=exhaust_target,
            delta_target_percent=delta_target,
            gpu_target_percent=gpu_target,
            gpu_memory_target_percent=gpu_memory_target,
        )
    if not available:
        target = calculate_fail_safe_target(cfg, previous_percent)
        return FanControlDecision(target, cfg.fail_safe_percent, "temperature_fail_safe")

    raw_target = max(available.values())
    reason = max(available, key=available.get)
    if cfg.ai_load_assist and ai_generating:
        raw_target += cfg.ai_load_boost_percent
        reason += "+ai_load"
    raw_target = clamp_active_fan_percent(raw_target, cfg)

    critical_source = critical_temperature_source(status, cfg, nvidia)
    if critical_source is not None and critical_confirmed:
        raw_target = cfg.max_percent
        target = cfg.max_percent
        reason = "critical_" + critical_source
    elif gpu_idle_stop_active and (gpu_memory_target is None or gpu_memory_target <= cfg.min_percent):
        raw_target = clamp_active_fan_percent(cfg.gpu_idle_stop_percent, cfg)
        target = raw_target
        reason = "gpu_idle"
    else:
        target = _slew_target(raw_target, previous_percent, cfg)
        if critical_source is not None:
            reason = "critical_" + critical_source + "_pending"

    return FanControlDecision(
        target_percent=target,
        raw_target_percent=raw_target,
        reason=reason,
        temperature_delta_c=temperature_delta,
        intake_target_percent=intake_target,
        exhaust_target_percent=exhaust_target,
        delta_target_percent=delta_target,
        gpu_target_percent=gpu_target,
        gpu_load_target_percent=gpu_load_target,
        gpu_memory_target_percent=gpu_memory_target,
    )


def critical_temperature_source(
    status: ControllerStatus,
    cfg: FanConfig,
    nvidia: NvidiaStatus | None = None,
) -> str | None:
    if not status.ok:
        return None
    intake = status.intake_temp_c
    exhaust = status.exhaust_temp_c
    if intake is not None and intake >= cfg.intake_critical_c:
        return "intake"
    if exhaust is not None and exhaust >= cfg.exhaust_critical_c:
        return "exhaust"
    if intake is not None and exhaust is not None:
        if max(0.0, exhaust - intake) >= cfg.delta_critical_c:
            return "delta"
    if nvidia is not None and nvidia.ok:
        if any(
            is_sane_temperature(gpu.temperature_gpu_c)
            and gpu.temperature_gpu_c >= cfg.gpu_critical_c
            for gpu in nvidia.gpus
        ):
            return "gpu"
        if cfg.gpu_memory_ramp_start_c is not None and any(
            is_sane_temperature(gpu.temperature_memory_c)
            and gpu.temperature_memory_c >= cfg.gpu_memory_critical_c
            for gpu in nvidia.gpus
        ):
            return "gpu_memory"
    return None


def _temperature_curve_target(
    temperature_c: float | None,
    ramp_start_c: float,
    full_speed_c: float,
    cfg: FanConfig,
    curve_max_percent: int | None = None,
) -> int | None:
    if not is_sane_temperature(temperature_c):
        return None
    if temperature_c <= ramp_start_c:
        return cfg.min_percent
    maximum = curve_max_percent if curve_max_percent is not None else cfg.max_percent
    if temperature_c >= full_speed_c:
        return maximum
    span = max(0.1, full_speed_c - ramp_start_c)
    ratio = (temperature_c - ramp_start_c) / span
    return round(cfg.min_percent + (maximum - cfg.min_percent) * ratio)


def _slew_target(raw_target: int, previous_percent: int | None, cfg: FanConfig) -> int:
    previous = previous_percent if previous_percent is not None else cfg.min_percent
    if raw_target != cfg.min_percent and abs(raw_target - previous) <= cfg.target_deadband_percent:
        return clamp_active_fan_percent(previous, cfg)
    if raw_target > previous:
        return min(raw_target, previous + cfg.max_step_percent)
    return max(raw_target, previous - cfg.max_down_step_percent)


def clamp_active_fan_percent(percent: int, cfg: FanConfig) -> int:
    return max(cfg.min_percent, min(cfg.max_percent, percent))


def calculate_fail_safe_target(cfg: FanConfig, previous_percent: int | None) -> int:
    if not cfg.fail_safe_ramp:
        return cfg.fail_safe_percent
    previous = previous_percent if previous_percent is not None else cfg.min_percent
    target = min(cfg.fail_safe_percent, previous + cfg.max_step_percent)
    return max(cfg.min_percent, min(cfg.fail_safe_percent, target))
