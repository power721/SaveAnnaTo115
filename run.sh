#!/usr/bin/env bash
set -euo pipefail

project_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cd "$project_dir"

if command -v uv >/dev/null 2>&1; then
  exec uv run python -m app
fi

if [[ -x "$project_dir/.venv/bin/python" ]]; then
  exec "$project_dir/.venv/bin/python" -m app
fi

python_cmd=""
if command -v python3 >/dev/null 2>&1; then
  python_cmd="python3"
elif command -v python >/dev/null 2>&1; then
  python_cmd="python"
fi

if [[ -n "$python_cmd" ]] && "$python_cmd" -c 'import fastapi, httpx, uvicorn' >/dev/null 2>&1; then
  exec "$python_cmd" -m app
fi

cat >&2 <<'EOF'
未找到 uv，也没有可用的 Python 依赖环境。
请先安装 uv 并运行 uv sync，然后重新启动。
EOF
exit 1
