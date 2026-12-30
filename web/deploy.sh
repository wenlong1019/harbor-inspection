#!/bin/bash
set -eu
cd "$(dirname "$0")/.."
umask 077
mkdir -p .inspection-web/{tmp,packages} results
test -f .env || { echo '请先配置 .env 中的 CODEX_MODEL、CODEX_API_KEY 和 CODEX_API_BASE_URL'; exit 1; }
if [ ! -s .inspection-web/server.crt ]; then
    openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -days 365 \
        -keyout .inspection-web/server.key -out .inspection-web/server.crt \
        -subj '/CN=Harbor Inspection' -addext "subjectAltName=DNS:localhost,IP:127.0.0.1${INSPECTION_IP:+,IP:$INSPECTION_IP}"
fi
if [ ! -d .web-wheels ]; then
    python3 -m pip download --only-binary=:all: -r web/requirements.txt -d .web-wheels
fi
bash web/prepare-codex.sh
docker compose --env-file /dev/null up --build -d --wait
