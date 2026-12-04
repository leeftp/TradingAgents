#!/bin/zsh
# Research Desk（TradingAgents v1）を LAN で動かす起動スクリプト。project_portal から起動・停止する。
# 1. 本系 v1（TypeScript CLI）を、このチェックアウトのコミットでまだビルドしていなければビルドする
# 2. moomoo OpenD の閲覧専用中継（web/opend_bridge.py）を 127.0.0.1:8792 で起動する
# 3. 標準ライブラリだけの Web サーバ（web/research_desk.py）を 0.0.0.0:8790 で起動する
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

# moomoo OpenD の閲覧専用中継（127.0.0.1 のみ）。moomoo SDK の入った python で動かす。
# portal は停止時にプロセスグループごと止めるので、中継も一緒に止まる。
BRIDGE_PY="${OPEND_BRIDGE_PYTHON:-/usr/bin/python3}"
if [ "${OPEND_BRIDGE:-on}" != "off" ] && "$BRIDGE_PY" -c 'import moomoo' >/dev/null 2>&1; then
  BRIDGE_PORT="${OPEND_BRIDGE_PORT:-8792}"
  "$BRIDGE_PY" "$REPO/web/opend_bridge.py" --port "$BRIDGE_PORT" &
  export MOOMOO_BRIDGE_URL="http://127.0.0.1:$BRIDGE_PORT"
  echo "[run.sh] OpenD 中継を起動（$MOOMOO_BRIDGE_URL）"
else
  echo "[run.sh] OpenD 中継なし（moomoo SDK が無いか OPEND_BRIDGE=off）。株価は Yahoo から取得"
fi

PY="$REPO/.venv/bin/python"
[ -x "$PY" ] || PY="$(command -v python3)"
exec "$PY" "$REPO/web/research_desk.py" --host "${TRADINGAGENTS_WEB_HOST:-0.0.0.0}" --port "${TRADINGAGENTS_WEB_PORT:-8790}"
