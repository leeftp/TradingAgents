# jitomini での運用メモ（v1 / TypeScript 版）

本系 TauricResearch/TradingAgents は v1.0 で TypeScript の CLI に作り直された（Python 版は v0.7.1 が最後）。
このブランチ `jitomini/v1` は本系 v1 に、日本語 Web 画面「Research Desk」（`web/`）を足したもの。
Research Desk は標準ライブラリだけの Python サーバで、分析は `tradingagents -p <質問> --json` を
子プロセスで動かして JSON Lines のイベントから進捗と回答を拾う。

| remote | 先 | 用途 |
|---|---|---|
| `origin` | `leeftp/TradingAgents`（フォーク） | push 先。v1 はブランチ `jitomini/v1`、旧 Python 版は `codex/run-tradingagents` |
| `upstream` | `TauricResearch/TradingAgents`（本系） | 取り込み専用。**push しない** |

## 起動

project_portal（http://jitoMini.local:8090）の「TradingAgents Research Desk」から起動・停止する。
起動コマンドは `web/run.sh`：コミットが変わっていれば `npm ci && npm run build` で CLI をビルドし、
`web/research_desk.py` を 0.0.0.0:8790 で動かす。Node.js 22 以上が必要（`brew install node`）。

- API キー: `~/.config/jitomini/ai.env`（model-hub と共通）または `.env`。`OPENAI_API_KEY` など
- モデル: 画面で `provider/id` を選ぶ（一覧は `src/models/catalog.generated.json`）
- 履歴: `~/.tradingagents/web/history.json`（旧版の履歴もそのまま見える）
- 分析の深さ 1/3/5 = 1 問の時間上限 10m/20m/40m（`--limit question.time`）
- セッション同期は既定で off（`TRADINGAGENTS_SYNC=off`）

## 本系の最新を取り込む

```bash
git fetch upstream
git merge upstream/main
python3 -m unittest web/test_research_desk.py
git push origin jitomini/v1
```

そのあと portal で Research Desk を停止 → 起動（run.sh が自動で再ビルドする）。

## 外部公開

Cloudflare Tunnel 経由で公開し、Cloudflare Access（メール認証）で本人だけに限定する。
Research Desk 自体には認証が無いので、Access なしで公開しないこと。
