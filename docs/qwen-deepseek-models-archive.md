# Archivo frío de Qwen y DeepSeek Mix-256G en inference2

**Fecha:** 2026-12-15. **Motivo:** el disco de octoserver se va a reemplazar por uno de 1 TB y no entraba todo.

## Qué se movió

Origen `octoserver:/opt/models-archive`, destino `inference2:/mnt/raid1hdd/archive/models-archive` (mismas rutas relativas):

| Carpeta | Tamaño | Uso anterior |
|---|---:|---|
| `DeepSeek-V4.1-Flash-1017-abliterated-GGUF/Mix-256G` | 220 GiB | variante grande de Maya, ~4x más lenta |
| `Qwen3.8-Flash-Next-Uncensored-Q4_K_S` | 105 GiB | Ollama / llama.cpp |
| `UD-Q4_K_XL` | 105 GiB | Ollama / llama.cpp (`docker-compose.qwen38flash*.yml`) |
| `MTP` | 7,3 GiB | drafters de llama.cpp |

Copia con rsync a 59 MB/s: 36 archivos, 468,5 GB. SHA-256 de los 36 iguales en origen y destino antes de
borrar; lista en `SHA256SUMS-2026-12-15` del destino. Octoserver pasó de 1008 GB a 573 GB usados.
El RAID1 es un espejo local, no un backup remoto.

## DeepSeek 1017 Mix-128G (2026-12-25)

Después de activar y probar el 1214, se copiaron al mismo destino las carpetas
`Mix-128G`, `Engram-Q6_K`, `dspark` y `vision` del 1017 (unos 280 GiB en total).
Los 44 archivos pasaron la verificación SHA-256. El manifiesto es
`SHA256SUMS-deepseek-1017-2026-12-25` en la raíz del archivo de inference2.
La copia en octoserver se conserva por ahora; Maya ya usa el 1214.

## Qué sigue en octoserver

- `Huihui-Qwen38-abliterated-v2-UD-Q4_K_XL` y `/opt/strata-test` (Strata).
- `UD-Q4_K_XL/mmproj-F16.gguf`: **no borrar**, Strata lo monta para visión. También hay copia en el archivo.
- `DeepSeek-V4.1-Flash-1214-abliterated-GGUF` es el modelo actual de Maya. La copia local del 1017 queda
  como respaldo. Si se restaura el Mix-256G del 1017, usar también `Engram-Q6_K`, `dspark` y `vision` del 1017
  que ahora están en inference2.

## Restauración

Desde una máquina con acceso a los dos hosts y agent forwarding (ejemplo con Mix-256G; los otros igual):

```bash
ssh -A root@octoserver.core.sied.ar 'cd /opt/models-archive &&
systemd-run --scope -p MemoryMax=2G ionice -c2 -n7 nice -n19 \
  rsync -aHR --numeric-ids --whole-file --partial --info=progress2 --bwlimit=60M \
  root@inference2.core.sied.ar:/mnt/raid1hdd/archive/models-archive/./DeepSeek-V4.1-Flash-1017-abliterated-GGUF/Mix-256G ./'
```

El `MemoryMax=2G` evita que la lectura de cientos de GB desplace el page cache que usa Strata.
