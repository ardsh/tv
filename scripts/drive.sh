#!/usr/bin/env bash
# Drive a real browser (headful on :0) via the ~/web/browser engine, against this
# project's .drive/ config. Persistent warm browser (daemon) keyed by DRIVE_SESSION.
#
#   scripts/drive.sh -e 'await browser.goto("/"); return browser.url()'
#   scripts/drive.sh path/to/script.mjs          # run a script file
#   scripts/drive.sh --status                    # daemon + env probes
#   scripts/drive.sh --stop                       # stop the warm browser
#
# Screenshots land in ~/web/browser/src/.drive/artifacts/ (path printed per run).
set -e
NODE="${NODE:-$HOME/.nvm/versions/node/v22.23.1/bin/node}"
TSX="/home/ard/web/browser/node_modules/tsx/dist/loader.mjs"
export DISPLAY="${DISPLAY:-:0}" XAUTHORITY="${XAUTHORITY:-$HOME/.Xauthority}"
export DRIVE_BASE_URL="${DRIVE_BASE_URL:-http://localhost:7676}"
export DRIVE_SESSION="${DRIVE_SESSION:-tv}"
cd "$(cd "$(dirname "$0")/.." && pwd)"
exec "$NODE" --import "$TSX" /home/ard/web/browser/src/cli/drive.ts "$@"
