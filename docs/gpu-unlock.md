# gpu-unlock en las RTX 3090 (2026-12-03)

[`Zagitta/gpu-unlock`](https://github.com/Zagitta/gpu-unlock) 2.0.0 es un módulo de kernel que,
al arrancar y antes de que `nvidia` tome las placas, quita el límite de media velocidad que
NVIDIA aplica a los Tensor Cores de las GeForce en FP16/BF16/TF32 con acumulación FP32. No toca
el driver ni la VBIOS. **Queda activo en prod.**

## Resultado

Microbenchmark cuBLAS (`cublasGemmEx`, n=6144, GPU 1 y 3, con Strata cargado en las placas):

| Caso | Sin tope (350/370 W) | 250 W | 3090 de fábrica (referencia) |
| --- | ---: | ---: | ---: |
| BF16, acumulación FP32 | 113–116 TFLOPS | 100–105 TFLOPS | ~71 teórico, ~75 medido upstream |
| FP16, acumulación FP32 | 111–113 | 101–105 | ~71 |
| FP16, acumulación FP16 (nunca limitado) | 124–125 | 121–123 | ~142 teórico |
| TF32 | 67 | 61–62 | ~35 |

El desbloqueo funciona: FP16 con acumulación FP32 rinde casi lo mismo que FP16/FP16.

Strata 0.2.20 (Huihui Qwen3.8 Flash Next V2 `UD-Q4_K_XL`, MTP) con
`scripts/bench-openai-timings.py`, mismo snapshot de `docs/*.md`, medianas de dos pasadas
(prefill / decode, tok/s):

| Caso | Antes (250 W) | Unlock, 250 W | Unlock, sin tope |
| --- | ---: | ---: | ---: |
| Corto (~64 tok) | 216 / 160,4 | 214 / 163,4 | 214 / 161,9 |
| Código (~97 tok) | 242 / 164,4 | 243 / 163,3 | 250 / 165,2 |
| 8,7k de prompt | 1962 / 120,9 | 2130 / 122,0 | 2130 / 125,4 |
| 37k de prompt | 3078 / 118,5 | 3156 / 116,4 | 3239 / 118,8 |
| 115k de prompt | 3448 / 114,6 | 3563 / 114,8 | 3742 / 118,0 |

- Con 250 W el prefill largo gana **3–9 %** y el decode no cambia. Es lo esperable: Strata usa
  pesos Q4/Q8 (camino entero) y el decode está limitado por la memoria. Solo una parte del
  prefill (atención y kernels FP16 con acumulación FP32) aprovecha el doble de throughput.
- Sin tope de potencia el prefill de 115k gana otro ~5 % (3563 → 3742) y el decode ~3 %. Picos
  de 286–306 W por placa, SM hasta 1965 MHz, 67–80 °C.
- El "antes" se midió con Strata arriba hace 2 días y el "después" justo tras el reinicio. No
  se hizo un reinicio de control sin unlock: parte de la diferencia puede deberse al arranque
  limpio. El prefill de 115k de base (≈3450) ya estaba por debajo del medido el 2026-11-24 (≈4790).
- Las respuestas empiezan igual que antes (temperatura 0; el caso código ya variaba entre
  corridas de la base por el nonce) y la aceptación de MTP no cambió.

Decisión: **queda el unlock y se mantiene el tope de 250 W** (`nvidia-power-limit.service`).
El tope se puso también por temperatura y consumo, no solo por las caídas de bus. Sin tope se
gana ~5 % de prefill largo (unos 2 s en una request de 115k) a cambio de 35–55 W más por placa
en el prefill, más temperatura y, con la curva automática, más ruido de fans. No compensa.

## Instalación en prod

- El firmware se generó en una máquina de desarrollo (`make assets`, que baja el driver 610.43.03
  de NVIDIA solo para extraerlo) y se copió a `/usr/lib/firmware/gpu-unlock/610.43.03/`.
- Fuente del módulo en `/usr/src/gpu-unlock-2.0.0`, con `dkms add/build/install`
  (`AUTOINSTALL=yes`: se recompila para kernels nuevos).
- `/usr/lib/dracut/dracut.conf.d/gpu-unlock.conf` (`force_drivers+=" gpu_unlock "`) para cargarlo
  desde la initramfs antes que `nvidia`. Copia previa de la initramfs:
  `/boot/initramfs-6.12.0-124.56.5.el10_1.x86_64.img.pre-gpu-unlock`.
- `grubby --update-kernel=ALL --args="gpu_unlock.targets=all"` (también quedó en
  `/etc/default/grub` y `/etc/kernel/cmdline`).

Verificar después de cada arranque:

```bash
ssh root@octoserver.core.sied.ar 'journalctl -k -b | grep "gpu_unlock: unlocked"'   # 4 líneas
ssh root@octoserver.core.sied.ar 'journalctl -k -b | grep -E "gpu_unlock.*stage=host"'  # ss0=0x88888888 ss1=0x8
```

Notas:

- Solo actúa sobre placas que nadie inicializó desde el encendido. Cargarlo a mano con `nvidia`
  arriba no hace nada. Un reinicio en caliente alcanzó (WPR2 estaba en 0 en las cuatro).
- Taintea el kernel (módulo fuera del árbol, sin firma del kernel). No hay Secure Boot.
- Para desactivarlo: `grubby --update-kernel=ALL --remove-args="gpu_unlock.targets=all"` y
  reiniciar. Sin el parámetro el módulo no hace nada. Para quitarlo del todo:
  `dkms remove gpu-unlock/2.0.0 --all`, borrar el drop-in de dracut y el firmware, y `dracut -f`.
