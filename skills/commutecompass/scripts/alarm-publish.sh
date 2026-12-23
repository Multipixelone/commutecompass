#!/usr/bin/env bash
set -euo pipefail
export COMMUTECOMPASS_INTERACTIVE=1
exec commutecompass-skill alarm publish "$@"
