#!/bin/sh
cd "$(dirname "$0")" || exit 1
export PYTHONPATH="${LAMBDA_RUNTIME_DIR:-/var/runtime}${PYTHONPATH:+:${PYTHONPATH}}"
exec python handler.py
