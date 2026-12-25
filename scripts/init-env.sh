#!/bin/sh
set -eu
umask 077
cd "$(dirname "$0")/.."

if [ -e .env ]; then
    echo '已保留现有 .env。'
    exit 0
fi

python3 - <<'PY'
from pathlib import Path
from secrets import token_hex

with Path(".env").open("x", encoding="utf-8") as output:
    print(f"DJANGO_SECRET_KEY={token_hex(48)}", file=output)
    print(f"POSTGRES_PASSWORD={token_hex(32)}", file=output)
    print(f"ERP_DB_ADMIN_PASSWORD={token_hex(32)}", file=output)
    print("ERP_LOCAL_PORT=8767", file=output)
PY
