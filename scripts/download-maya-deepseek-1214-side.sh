#!/bin/bash
# Baja las piezas "side" del DeepSeek-V4.1-Flash-1214 para Maya, del repo de Maya
# (peasantsmith/DeepSeek-V4.1-Flash-1214-Maya-GGUF, sin gateo), junto al Mix-128G de
# orcarouter ya bajado por download-maya-deepseek-1214.sh:
#   - Engram-Q6_K/: shards 4-5 de Maya-XS, las tablas n-gram Q6_K que el pack usa con
#     --engram (las del 1017 no sirven: la tabla es peso entrenado de cada checkpoint).
#   - dspark/: drafter DSpark 2-bit ya empaquetado (dspark-xs2.bin/json).
#   - vision/: torre de vision BF16 ya empaquetada (vision.bin/json).
# Tamanos y sha256 fijados de tools/ds4/download_1214.json de Maya main (seccion "side",
# revision fc831292). aria2 un archivo a la vez, retoma a medias, sha256 + .ok por archivo.
set -uo pipefail
REPO=${REPO:-peasantsmith/DeepSeek-V4.1-Flash-1214-Maya-GGUF}
REV=${REV:-fc831292f2de1db914235bf9ee4651504b2ccbba}
D=${MODELS_DIR:-/opt/models-archive/DeepSeek-V4.1-Flash-1214-abliterated-GGUF}
TOKEN_FILE=${HF_TOKEN_FILE:-/root/.cache/huggingface/token}
TOKEN=$(cat "$TOKEN_FILE" 2>/dev/null || true)

# src dst size sha256 (rutas src del repo; dst relativa a $D)
FILES="
Maya-XS/DeepSeek-V4.1-Flash-1214-Maya-XS-IQ1_S-00004-of-00005.gguf Engram-Q6_K/DeepSeek-V4.1-Flash-1214-Maya-XS-IQ1_S-00004-of-00005.gguf 80641295472 eb5522d10145c7fe7a292fd80d192d04695405ad875e17c33d224395d366d20a
Maya-XS/DeepSeek-V4.1-Flash-1214-Maya-XS-IQ1_S-00005-of-00005.gguf Engram-Q6_K/DeepSeek-V4.1-Flash-1214-Maya-XS-IQ1_S-00005-of-00005.gguf 80643503412 f8312f9dbc60ce6442840e0dc6c3bb34c8d57b7d171d5fffc0e68a0a8d81f72c
dspark/dspark-xs2.bin dspark/dspark-xs2.bin 4251725568 eaed5796673b77b0b59fec15c05fa29e85dbecebbe6c8251cad0cf51043e8b9b
dspark/dspark-xs2.json dspark/dspark-xs2.json 99146 56d47ad12d6548a8d3d50a79be96451411f18d5b77064de7b8544bb2da22988f
vision/vision.bin vision/vision.bin 970536960 7933b9cc8c44b3965e3cdf627e7060ab7354c19b053333547241ba92d011b359
vision/vision.json vision/vision.json 19786 fa968b76e39e749f7d4a7095eaaceb2b9f38ac1a1844fa77521a6d76c7bdaedb
"

while read -r src dst size sha; do
  [ -z "${src:-}" ] && continue
  out=$D/$dst
  [ -f "$out.ok" ] && { echo "skip $dst"; continue; }
  mkdir -p "$(dirname "$out")"
  if [ ! -f "$out" ]; then
    for i in $(seq 1 20); do
      aria2c -c -x 16 -s 16 -k 64M --file-allocation=none --auto-file-renaming=false --max-tries=10 \
        --retry-wait=10 --console-log-level=warn --summary-interval=0 --download-result=hide \
        --header="Authorization: Bearer $TOKEN" -d "$(dirname "$out")" -o "$(basename "$out").part" \
        "https://huggingface.co/$REPO/resolve/$REV/$src" && break
      echo "retry $i $dst $(date)"; sleep 30
    done
    mv "$out.part" "$out" || exit 1
  fi
  actual_size=$(stat -c %s "$out")
  actual_sha=$(sha256sum "$out" | cut -d" " -f1)
  if [ "$actual_size" = "$size" ] && [ "$actual_sha" = "$sha" ]; then
    echo "OK  $dst"
    touch "$out.ok"
  else
    echo "BAD $dst ($actual_size/$size ${actual_sha:0:12}/${sha:0:12})"
    exit 1
  fi
done <<< "$FILES"
echo "ALL_DONE side 1214 (Engram-Q6_K + dspark + vision) $(date)"
