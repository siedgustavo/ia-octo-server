#!/bin/bash
# Descarga el Mix-128G del DeepSeek-V4.1-Flash-1214 abliterado de orcarouter para Maya
# (receta de download-maya-deepseek.sh). El manifiesto tools/ds4/download_gguf.json de Maya
# v1.1.75 aun apunta al 1017 y el de 1214 (download_1214.json) no cubre el Mix de orcarouter,
# asi que tamanos y sha256 se leen del puntero LFS de cada archivo (raw/<rev>/<ruta>, que
# trae "oid sha256:"): el API de arbol de Hugging Face para repos xet devuelve en lfs.oid un
# hash que NO es el sha256 del contenido (verificado 2026-12-25). Queda afuera el shard 2,
# que solo trae la tabla Engram en IQ4_NL: Maya usa las tablas Q6_K de su repo de 1214
# (peasantsmith/DeepSeek-V4.1-Flash-1214-Maya-GGUF, shards 4-5 de Maya-XS, a bajar en el
# paso de activacion). Repo gated: si la cuenta del token aun no acepto los terminos, el
# script espera y reintenta cada 60 s. aria2 con 16 conexiones, un archivo a la vez, y
# retoma lo que quedo a medias. Correr de a una descarga (docs/incidente-2026-11-16-nvme-pico-atx.md).
set -uo pipefail
REPO=${REPO:-orcarouter/DeepSeek-V4.1-Flash-1214-abliterated-GGUF}
REV=${REV:-5eb4c98642af002456366f559d3b27419d2cc53b}
D=${MODELS_DIR:-/opt/models-archive/DeepSeek-V4.1-Flash-1214-abliterated-GGUF}
TOKEN_FILE=${HF_TOKEN_FILE:-/root/.cache/huggingface/token}
TABLE=Mix-128G/DeepSeek-V4.1-Flash-1214-abliterated-Mix-128G-00002-of-00005.gguf
FIRST=Mix-128G/DeepSeek-V4.1-Flash-1214-abliterated-Mix-128G-00001-of-00005.gguf
TOKEN=$(cat "$TOKEN_FILE")

echo "esperando acceso a $REPO (terminos del repo gated, cuenta $(curl -s -H "Authorization: Bearer $TOKEN" https://huggingface.co/api/whoami-v2 | python3 -c 'import json,sys; print(json.load(sys.stdin).get("name","?"))'))"
while :; do
  code=$(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $TOKEN" -r 0-0 -L \
    "https://huggingface.co/$REPO/resolve/$REV/$FIRST")
  [ "$code" = 206 ] || [ "$code" = 200 ] && break
  sleep 60
done
echo "acceso concedido $(date)"

mkdir -p "$D/Mix-128G"
for n in 00001 00002 00003 00004 00005; do
  k=Mix-128G/DeepSeek-V4.1-Flash-1214-abliterated-Mix-128G-$n-of-00005.gguf
  [ "$k" = "$TABLE" ] && { echo "skip tabla IQ4_NL $k"; continue; }
  read -r size sha < <(curl -s -H "Authorization: Bearer $TOKEN" "https://huggingface.co/$REPO/raw/$REV/$k" | python3 -c '
import re,sys
t=sys.stdin.read()
m=re.search(r"oid sha256:([0-9a-f]{64})",t); s=re.search(r"size (\d+)",t)
if not (m and s): sys.exit(1)
print(s.group(1), m.group(1))
') || { echo "MANIFEST_BAD $k"; exit 1; }
  out=$D/$k
  [ -f "$out.ok" ] && { echo "skip $k"; continue; }
  if [ ! -f "$out" ]; then
    for i in $(seq 1 20); do
      aria2c -c -x 16 -s 16 -k 64M --file-allocation=none --auto-file-renaming=false --max-tries=10 \
        --retry-wait=10 --console-log-level=warn --summary-interval=0 --download-result=hide \
        --header="Authorization: Bearer $TOKEN" -d "$(dirname "$out")" -o "$(basename "$out").part" \
        "https://huggingface.co/$REPO/resolve/$REV/$k" && break
      echo "retry $i $k $(date)"; sleep 30
    done
    mv "$out.part" "$out" || exit 1
  fi
  actual_size=$(stat -c %s "$out")
  actual_sha=$(sha256sum "$out" | cut -d" " -f1)
  if [ "$actual_size" = "$size" ] && [ "$actual_sha" = "$sha" ]; then
    echo "OK  $k"
    touch "$out.ok"
  else
    echo "BAD $k ($actual_size/$size ${actual_sha:0:12}/${sha:0:12})"
    exit 1
  fi
done
echo "ALL_DONE Mix-128G 1214 (sin la tabla IQ4_NL) $(date)"
