#!/usr/bin/env bash
# 一键：先跑标准场景生成 out/report.json，再启动离线研判 Web 工作台。
set -euo pipefail
cd "$(dirname "$0")"

python3 scenario.py
exec python3 webapp.py --host "${HOST:-0.0.0.0}" --port "${PORT:-8000}"
