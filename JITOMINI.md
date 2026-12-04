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

## データ源: moomoo OpenD（jitomini 追加分）

現在値と株価履歴（日足）は **Tauric → moomoo OpenD → Yahoo** の順で取る（`src/data/routes.ts`）。
財務・開示・ニュースは従来どおり Tauric キーが必要。

- `web/opend_bridge.py`: OpenD（127.0.0.1:11111）を **相場コンテキストだけ** で読む中継。127.0.0.1:8792 で待ち受け、
  取引用コンテキストは作らない。`run.sh` が `/usr/bin/python3`（moomoo SDK 入り）で一緒に起動する
- `src/data/moomoo/provider.ts`: v1 側のプロバイダー。`MOOMOO_BRIDGE_URL` があるときだけ有効
- 銘柄の対応: `AAPL`・米国の MIC → `US.AAPL`、`XHKG:700` → `HK.00700`、`XTKS:7203` → `JP.7203`
- OpenD が止まっている・相場権限が無い（例: 日本株）・履歴 K 線の枠を使い切った、のどれでも Yahoo に回る
- 止めたいときは portal の起動環境で `OPEND_BRIDGE=off`
- 本系の取り込みで衝突しうるのは `src/data/routes.ts` と `src/engine/factory.ts` の数行だけ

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
