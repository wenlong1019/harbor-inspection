#!/bin/bash
set -eu
cd "$(dirname "$0")/.."
mkdir -p .web-tools
if [ ! -x .web-tools/codex ] || [ ! -x .web-tools/codex-code-mode-host ]; then
    src="${CODEX_BINARY:-$(npm root -g)/@openai/codex/node_modules/@openai/codex-linux-x64/vendor/x86_64-unknown-linux-musl/bin/codex}"
    install -m755 "$src" .web-tools/codex
    install -m755 "$(dirname "$src")/codex-code-mode-host" .web-tools/codex-code-mode-host
fi
echo 'edfc602904a8b44824d8741ee1c38574ba880734157e17181de72aa56deac316  .web-tools/codex' | sha256sum -c -
echo 'f7d8d2508f4c757b712ba736579b95d3249b602245136760cd95770cd21d9fec  .web-tools/codex-code-mode-host' | sha256sum -c -
