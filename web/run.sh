#!/bin/zsh
# Research Desk（TradingAgents v1）を LAN で動かす起動スクリプト。project_portal から起動・停止する。
# 1. 本系 v1（TypeScript CLI）を、このチェックアウトのコミットでまだビルドしていなければビルドする
# 2. 標準ライブラリだけの Web サーバ（web/research_desk.py）を 0.0.0.0:8790 で起動する
set -eu
export PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:$PATH"
REPO="${0:A:h:h}"
cd "$REPO"

if ! command -v node >/dev/null 2>&1; then
  echo "[run.sh] node が見つかりません。'brew install node' で Node.js 22 以上を入れてください。" >&2
  exit 1
fi
NODE_MAJOR="$(node -p 'process.versions.node.split(".")[0]')"
if [ "$NODE_MAJOR" -lt 22 ]; then
  echo "[run.sh] Node.js $(node -v) は古すぎます（22 以上が必要）。'brew upgrade node' してください。" >&2
  exit 1
fi

HEAD_REV="$(git rev-parse HEAD)"
if [ ! -f dist/cli/main.js ] || [ "$(cat dist/.built-from 2>/dev/null || true)" != "$HEAD_REV" ]; then
  echo "[run.sh] TradingAgents v1 をビルドします（$HEAD_REV）"
  npm ci --no-audit --no-fund
  npm run build
  echo "$HEAD_REV" > dist/.built-from
fi
echo "[run.sh] CLI: $(node dist/cli/main.js --version 2>/dev/null || echo '?')"

PY="$REPO/.venv/bin/python"
[ -x "$PY" ] || PY="$(command -v python3)"
exec "$PY" "$REPO/web/research_desk.py" --host "${TRADINGAGENTS_WEB_HOST:-0.0.0.0}" --port "${TRADINGAGENTS_WEB_PORT:-8790}"
