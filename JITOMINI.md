# jitomini での運用メモ

このチェックアウトは本系 TauricResearch/TradingAgents に、日本語 Web UI「Research Desk」
（`tradingagents/web.py`、`web_static/`）を足したもの。

| remote | 先 | 用途 |
|---|---|---|
| `origin` | `leeftp/TradingAgents`（フォーク） | push 先。カスタマイズはブランチ `codex/run-tradingagents` |
| `upstream` | `TauricResearch/TradingAgents`（本系） | 取り込み専用。**push しない**（push URL を無効化済み） |

## 本系の最新を取り込む

```bash
gh api -X POST repos/leeftp/TradingAgents/merge-upstream -f branch=main   # フォークの main を本系に同期
git fetch origin upstream
git merge upstream/main                  # 衝突したら手で解消
uv pip install --python .venv/bin/python -e .
.venv/bin/python -m pytest -q            # tests/test_web.py も通ること
git push origin codex/run-tradingagents
```

そのあと project_portal（http://jitoMini.local:8090）で Research Desk を停止 → 起動する。
本系でモジュール名が変わると `web.py` の import が黙って効かなくなることがある（v0.5.1 で
`symbol_utils` → `symbols` が実例）。
