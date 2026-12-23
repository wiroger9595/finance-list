#!/usr/bin/env bash
# 本機與 server 共用的啟動腳本。dev 會自動 reload，prod 不會。
set -euo pipefail
cd "$(dirname "$0")"

MODE="${1:-dev}"
PORT="${PORT:-8000}"

if [[ ! -d .venv ]]; then
  echo "找不到 .venv，先執行：uv venv --python 3.12 .venv && uv pip install -e '.[dev]'" >&2
  exit 1
fi
if [[ ! -f .env ]]; then
  echo "找不到 .env，請複製 .env.example 並填入 FL_SECRET_KEY" >&2
  exit 1
fi

# 每次啟動都把資料表帶到最新，省得忘記跑 migration。
# 先印出連的是哪個 DB：本機與 Turso 只差 .env 裡兩行，跑錯邊很難發現。
.venv/bin/python manage.py info
.venv/bin/alembic upgrade head

case "$MODE" in
  dev)
    exec .venv/bin/uvicorn app.main:app --reload --port "$PORT"
    ;;
  prod)
    # 綁 127.0.0.1：對外一律走前面的反向代理，不讓它直接吃外網流量
    exec .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port "$PORT"
    ;;
  *)
    echo "用法：./run.sh [dev|prod]" >&2
    exit 1
    ;;
esac
