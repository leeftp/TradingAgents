"""Research Desk: jitomini 用の日本語 Web 画面（TradingAgents v1 / TypeScript 版向け）。

v1 は Python ライブラリではなく CLI なので、分析は `tradingagents -p <質問> --json` を
子プロセスで動かし、JSON Lines のイベントから進捗と回答を拾う。標準ライブラリだけで動く。
"""

from __future__ import annotations

import argparse
import copy
import json
import logging
import os
import re
import shlex
import subprocess
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import parse_qs, urlsplit

LOGGER = logging.getLogger("research_desk")
MAX_BODY_BYTES = 64 * 1024
WEB_DIR = Path(__file__).resolve().parent
REPO_DIR = WEB_DIR.parent
STATIC_DIR = WEB_DIR / "static"
CATALOG_PATH = REPO_DIR / "src" / "models" / "catalog.generated.json"
DEFAULT_HISTORY_PATH = Path("~/.tradingagents/web/history.json").expanduser()
ALLOWED_ANALYSTS = {
    "market": "価格・テクニカル",
    "social": "センチメント（ニュース・SNS）",
    "news": "企業ニュースとマクロ",
    "fundamentals": "業績・財務・バリュエーション",
}
PROVIDERS = {
    "openai": ("OpenAI", ("OPENAI_API_KEY",)),
    "anthropic": ("Anthropic", ("ANTHROPIC_API_KEY",)),
    "google": ("Google Gemini", ("GEMINI_API_KEY", "GOOGLE_GENERATIVE_AI_API_KEY", "GOOGLE_API_KEY")),
    "deepseek": ("DeepSeek", ("DEEPSEEK_API_KEY",)),
    "openrouter": ("OpenRouter", ("OPENROUTER_API_KEY",)),
    "tauric": ("Tauric", ("TAURIC_API_KEY",)),
}
# 深さ = 1 問あたりの時間上限。v1 は討論回数ではなく、時間内で調べる深さを自分で決める。
RESEARCH_DEPTHS = {1: ("浅い（速い・安い）", "10m"), 3: ("標準", "20m"), 5: ("深い（遅い・高い）", "40m")}
DECISIONS = ("BUY", "OVERWEIGHT", "HOLD", "UNDERWEIGHT", "SELL")
CITATION = re.compile(r"\s?\[\s*(e\d+(?:\s*[-–—]\s*e\d+)?(?:\s*[,;]\s*e\d+(?:\s*[-–—]\s*e\d+)?)*)\s*\]")


# ---------------------------------------------------------------- 入力チェック
def normalize_ticker(value: Any) -> str:
    ticker = str(value or "").strip().upper()
    if not ticker or len(ticker) > 32:
        raise ValueError("銘柄コードは1〜32文字で入力してください。")
    if not all(ch.isalnum() or ch in "._-^=" for ch in ticker):
        raise ValueError("銘柄コードに使用できない文字が含まれています。")
    return ticker


def normalize_trade_date(value: Any) -> str:
    raw = str(value or date.today().isoformat()).strip()
    try:
        parsed = datetime.strptime(raw, "%Y-%m-%d").date()
    except ValueError as exc:
        raise ValueError("分析日はYYYY-MM-DD形式で入力してください。") from exc
    if parsed > date.today():
        raise ValueError("未来の日付は分析できません。")
    return parsed.isoformat()


def is_crypto(ticker: str) -> bool:
    return ticker.endswith(("-USD", "-USDT", "-USDC", "-BTC", "-ETH"))


def normalize_analysts(value: Any, ticker: str) -> list[str]:
    requested = value if isinstance(value, list) else list(ALLOWED_ANALYSTS)
    analysts = list(dict.fromkeys(str(item) for item in requested if str(item) in ALLOWED_ANALYSTS))
    if is_crypto(ticker):
        analysts = [item for item in analysts if item != "fundamentals"]
    if not analysts:
        raise ValueError("少なくとも1つの観点を選択してください。")
    return analysts


def normalize_research_depth(value: Any) -> int:
    try:
        depth = int(value) if value not in (None, "") else 1
    except (TypeError, ValueError) as exc:
        raise ValueError("分析の深さは 1・3・5 のいずれかです。") from exc
    if depth not in RESEARCH_DEPTHS:
        raise ValueError("分析の深さは 1・3・5 のいずれかです。")
    return depth


def _finite(value: Any, label: str, *, minimum: float | None = None) -> float | None:
    if value in (None, ""):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label}は数値で入力してください。") from exc
    if number != number or number in (float("inf"), float("-inf")):
        raise ValueError(f"{label}は有限の数値で入力してください。")
    if minimum is not None and number < minimum:
        raise ValueError(f"{label}は{minimum:g}以上で入力してください。")
    return number


def normalize_portfolio(value: Any) -> dict[str, Any] | None:
    """保有状況（任意）。未指定なら None（保有を考慮しない）。"""
    if value in (None, "", {}):
        return None
    if not isinstance(value, dict):
        raise ValueError("保有状況の形式が不正です。")
    positions = []
    for row in value.get("positions") or []:
        row = row or {}
        ticker = str(row.get("ticker") or "").strip()
        if not ticker:
            continue
        quantity = _finite(row.get("quantity"), "数量")
        if quantity is None:
            raise ValueError(f"{ticker} の数量を入力してください。")
        positions.append({
            "ticker": normalize_ticker(ticker),
            "quantity": quantity,
            "average_price": _finite(row.get("average_price"), "平均取得単価", minimum=0),
        })
    currency = str(value.get("currency") or "").strip().upper() or None
    if currency and not currency.isalpha():
        raise ValueError("通貨コードが不正です。")
    return {"cash": _finite(value.get("cash"), "現金", minimum=0), "currency": currency, "positions": positions}


# ---------------------------------------------------------------- モデル
def load_catalog(path: Path = CATALOG_PATH) -> dict[str, list[dict[str, str]]]:
    """本系のモデル表（src/models/catalog.generated.json）をプロバイダー別に返す。"""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        LOGGER.warning("model catalog not readable: %s", path)
        return {}
    catalog: dict[str, list[dict[str, str]]] = {}
    for model_id, info in raw.items():
        provider = model_id.split("/", 1)[0]
        name = info.get("name", model_id) if isinstance(info, dict) else model_id
        catalog.setdefault(provider, []).append({"id": model_id, "label": name})
    return catalog


def provider_configured(provider: str) -> bool:
    envs = PROVIDERS.get(provider, ("", ()))[1]
    return any(os.getenv(name) for name in envs)


def available_providers() -> list[dict[str, Any]]:
    catalog = load_catalog()
    providers = []
    for provider, (label, _envs) in PROVIDERS.items():
        models = catalog.get(provider, [])
        if not models:
            continue
        providers.append({"id": provider, "label": label, "configured": provider_configured(provider), "models": models})
    return providers


def default_model(providers: list[dict[str, Any]]) -> tuple[str, str]:
    configured = os.getenv("TRADINGAGENTS_MODEL", "")
    for item in providers:
        if item["configured"] and any(m["id"] == configured for m in item["models"]):
            return item["id"], configured
    preferred = os.getenv("RESEARCH_DESK_PROVIDER", "openai")
    usable = [item for item in providers if item["configured"]]
    entry = next((item for item in usable if item["id"] == preferred), usable[0] if usable else None)
    if entry is None:
        return preferred, ""
    return entry["id"], entry["models"][0]["id"]


def normalize_model(payload: dict[str, Any]) -> str:
    model = str(payload.get("model") or "").strip()
    providers = available_providers()
    entry = next((item for item in providers if any(m["id"] == model for m in item["models"])), None)
    if entry is None:
        raise ValueError("選択されたモデルは本系のカタログにありません。")
    if not entry["configured"]:
        raise ValueError(f"{entry['label']}のAPIキーが設定されていません（{' / '.join(PROVIDERS[entry['id']][1])}）。")
    return model


def public_config() -> dict[str, Any]:
    providers = available_providers()
    provider, model = default_model(providers)
    return {
        "provider": provider,
        "model": model,
        "providers": providers,
        "research_depths": [{"id": k, "label": v[0], "limit": v[1]} for k, v in RESEARCH_DEPTHS.items()],
        "analysts": [{"id": k, "label": v} for k, v in ALLOWED_ANALYSTS.items()],
        "engine": "TradingAgents v1 (CLI)",
        "markets": [
            {"id": "US", "label": "米国", "example": "AAPL"},
            {"id": "JP", "label": "日本", "example": "7203.T"},
            {"id": "HK", "label": "香港", "example": "0700.HK"},
        ],
    }


# ---------------------------------------------------------------- 質問文と結果
def instrument_key(ticker: str) -> str:
    """画面の表記（Yahoo 風）を v1 の銘柄キーへ: 0700.HK → XHKG:700、7203.T → XTKS:7203、BTC-USD → crypto:BTC-USD。"""
    hk = re.fullmatch(r"(\d{1,5})\.HK", ticker)
    if hk:
        return f"XHKG:{int(hk.group(1))}"
    jp = re.fullmatch(r"(\d{4}[A-Z0-9]?)\.T", ticker)
    if jp:
        return f"XTKS:{jp.group(1)}"
    if is_crypto(ticker):
        return f"crypto:{ticker}"
    return ticker


def build_question(job: "Job") -> str:
    key = instrument_key(job.ticker)
    target = job.ticker if key == job.ticker else f"{job.ticker}（データ取得時の銘柄キーは {key}）"
    lines = [
        f"{target} について、{job.trade_date} 時点で入手できる情報だけを使って投資判断のための総合分析をしてください。",
        "見る観点: " + "、".join(ALLOWED_ANALYSTS[a] for a in job.analysts) + "。",
        "強気・弱気の両方の論点と、主なリスク（下振れシナリオ・損切りの目安）を検討してください。",
    ]
    if job.portfolio is not None:
        p = job.portfolio
        held = [f"{x['ticker']} {x['quantity']:g}株" + (f"（平均取得単価 {x['average_price']:g}）" if x.get("average_price") is not None else "") for x in p["positions"]]
        cash = f"現金 {p['cash']:g} {p.get('currency') or ''}".strip() if p.get("cash") is not None else "現金 不明"
        lines.append(f"私の保有状況: {cash}、保有銘柄 {('、'.join(held)) if held else 'なし'}。これを前提に、何をどれだけ売買すべきかまで判断してください。")
    lines += [
        "回答は日本語で、最後の行を次の形式にしてください: 「最終判断: BUY / OVERWEIGHT / HOLD / UNDERWEIGHT / SELL のいずれか1つ」。",
        "これは調査であり、注文は出しません。",
    ]
    return "\n".join(lines)


def number_citations(text: str, sources: list[dict[str, Any]]) -> str:
    numbers = {s.get("id"): s.get("n") for s in sources if s.get("id") is not None}

    def ids(group: str) -> Iterable[str]:
        for item in re.split(r"[,;]", group):
            ends = [e.strip() for e in re.split(r"[-–—]", item) if e.strip()]
            if len(ends) == 2:
                a, b = int(ends[0][1:]), int(ends[1][1:])
                step = 1 if a <= b else -1
                yield from (f"e{i}" for i in range(a, b + step, step))
            elif ends:
                yield ends[0]

    def repl(match: re.Match[str]) -> str:
        known = list(dict.fromkeys(numbers[i] for i in ids(match.group(1)) if i in numbers))
        space = "" if match.group(0).startswith("[") else match.group(0)[0]
        return f"{space}[{', '.join(str(n) for n in known)}]" if known else ""

    return CITATION.sub(repl, text)


def source_line(source: dict[str, Any]) -> str:
    about = ", ".join(x for x in (source.get("source"), f"as of {source['asOf']}" if source.get("asOf") else None) if x)
    label = f" {source['label']}" if source.get("label") else ""
    return f"[{source.get('n')}] {source.get('tool', '')}{label} ({about})"


def extract_decision(answer: str) -> str | None:
    for line in reversed([ln for ln in answer.strip().splitlines() if ln.strip()][-5:]):
        match = re.search(r"最終判断[^A-Za-z]*\b(" + "|".join(DECISIONS) + r")\b", line, re.I)
        if match:
            return match.group(1).upper()
    return None


# ---------------------------------------------------------------- ジョブ
@dataclass
class Job:
    id: str
    ticker: str
    trade_date: str
    analysts: list[str]
    model: str
    research_depth: int = 1
    portfolio: dict[str, Any] | None = None
    status: str = "queued"
    progress: str = "待機中"
    steps: list[str] = field(default_factory=list)
    created_at: str = ""
    started_at: str | None = None
    finished_at: str | None = None
    result: dict[str, Any] | None = None
    usage: dict[str, int] = field(default_factory=dict)
    error: str | None = None
    # 旧画面・旧履歴との互換用
    provider: str = ""


def cli_command() -> list[str]:
    configured = os.getenv("TRADINGAGENTS_BIN")
    if configured:
        return shlex.split(configured)
    built = REPO_DIR / "dist" / "cli" / "main.js"
    if built.is_file():
        return ["node", str(built)]
    return ["tradingagents"]


def run_cli(job: Job, on_event: Callable[[dict[str, Any]], None]) -> tuple[int, str]:
    """CLI を動かし、JSON Lines を 1 行ずつ on_event に渡す。(終了コード, 標準エラーの末尾) を返す。"""
    limit = RESEARCH_DEPTHS[job.research_depth][1]
    command = [*cli_command(), "-p", build_question(job), "--json", "--model", job.model, "--limit", f"question.time={limit}"]
    env = {**os.environ, "TRADINGAGENTS_NO_UPDATE_CHECK": "1", "TRADINGAGENTS_SYNC": os.getenv("TRADINGAGENTS_SYNC", "off")}
    stderr_tail: list[str] = []
    with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env, cwd=str(REPO_DIR)) as proc:

        def drain() -> None:
            assert proc.stderr is not None
            for line in proc.stderr:
                stderr_tail.append(line.rstrip())
                del stderr_tail[:-20]

        reader = threading.Thread(target=drain, daemon=True)
        reader.start()
        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                envelope = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(envelope, dict):
                on_event(envelope)
        code = proc.wait()
        reader.join(timeout=2)
    return code, "\n".join(stderr_tail)


class HistoryStore:
    """Thread-safe, bounded JSON history store."""

    def __init__(self, path: str | Path | None = None, limit: int | None = None) -> None:
        self.path = Path(path or os.getenv("TRADINGAGENTS_WEB_HISTORY_PATH", DEFAULT_HISTORY_PATH)).expanduser()
        self.limit = limit or int(os.getenv("TRADINGAGENTS_WEB_HISTORY_LIMIT", "100"))
        self._lock = threading.Lock()
        self._records = self._load()

    def _load(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(payload, list):
                return [item for item in payload if isinstance(item, dict)][: self.limit]
        except (OSError, json.JSONDecodeError):
            LOGGER.exception("Could not read history from %s", self.path)
        return []

    def save(self, job: Job) -> None:
        record = asdict(job)
        with self._lock:
            self._records = [item for item in self._records if item.get("id") != job.id]
            self._records.insert(0, record)
            self._records = self._records[: self.limit]
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self.path.with_suffix(self.path.suffix + ".tmp")
            tmp_path.write_text(json.dumps(self._records, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp_path.replace(self.path)

    def list(self, limit: int = 30) -> list[dict[str, Any]]:
        with self._lock:
            summaries = []
            for record in self._records[: max(1, min(limit, 100))]:
                item = {key: value for key, value in record.items() if key not in ("result", "steps")}
                result = record.get("result") or {}
                item["decision"] = result.get("decision")
                item["model"] = record.get("model") or record.get("quick_model") or record.get("provider")
                summaries.append(copy.deepcopy(item))
            return summaries

    def get(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            record = next((item for item in self._records if item.get("id") == job_id), None)
            return copy.deepcopy(record) if record else None


class JobStore:
    def __init__(self, history: HistoryStore | None = None, runner: Callable[..., tuple[int, str]] = run_cli) -> None:
        self._jobs: dict[str, Job] = {}
        self._lock = threading.Lock()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="analysis")
        self._history = history
        self._runner = runner

    def create(self, **values: Any) -> Job:
        job = Job(id=uuid.uuid4().hex, created_at=datetime.now(timezone.utc).isoformat(), **values)
        job.provider = job.model.split("/", 1)[0]
        with self._lock:
            self._jobs[job.id] = job
        self._executor.submit(self._run, job.id)
        return job

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return copy.deepcopy(job) if job else None

    def _update(self, job_id: str, **values: Any) -> None:
        with self._lock:
            job = self._jobs[job_id]
            for key, value in values.items():
                setattr(job, key, value)

    def _step(self, job_id: str, text: str) -> None:
        with self._lock:
            job = self._jobs[job_id]
            job.progress = text
            job.steps = (job.steps + [text])[-40:]

    def _run(self, job_id: str) -> None:
        self._update(job_id, status="running", progress="AIが調査を開始", started_at=datetime.now(timezone.utc).isoformat())
        job = self.get(job_id)
        assert job is not None
        state: dict[str, Any] = {"reports": {}, "agents": {}, "calls": 0, "completed": None, "failed": None, "notices": []}

        def on_event(envelope: dict[str, Any]) -> None:
            event = envelope.get("event") or {}
            kind = event.get("type")
            parent = envelope.get("parent")
            run = str(envelope.get("run") or "")
            if kind == "agent.started" and parent is not None:
                label = event.get("label") or event.get("agent") or "エージェント"
                state["agents"][run] = label
                self._step(job_id, f"{label} が調査中")
            elif kind == "tool.called":
                self._step(job_id, f"データ取得: {event.get('label') or event.get('name')}")
            elif kind in ("agent.completed", "agent.capped") and parent is not None and event.get("report"):
                label = state["agents"].get(run) or f"レポート {len(state['reports']) + 1}"
                if label in state["reports"]:
                    label = f"{label} ({len(state['reports']) + 1})"
                state["reports"][label] = event["report"]
            elif kind == "model.step.completed":
                state["calls"] += 1
            elif kind == "notice" and parent is None and event.get("level") != "info":
                state["notices"].append(event.get("text", ""))
            elif kind == "turn.completed":
                state["completed"] = event
                self._step(job_id, "回答をまとめています")
            elif kind == "turn.failed":
                state["failed"] = (event.get("error") or {}).get("message")

        try:
            code, stderr = self._runner(job, on_event)
            done = state["completed"]
            if done is None:
                reason = state["failed"] or stderr.strip().splitlines()[-1:] or [f"終了コード {code}"]
                raise RuntimeError(reason if isinstance(reason, str) else reason[0])
            sources = done.get("sources") or []
            answer = number_citations(done.get("answer", ""), sources).strip()
            if sources:
                answer += "\n\n出典:\n" + "\n".join(source_line(s) for s in sources)
            reports = dict(state["reports"])
            reports["最終回答"] = answer
            usage = done.get("usage") or {}
            self._update(
                job_id,
                status="completed",
                progress="分析完了" if code == 0 else "時間上限で打ち切り（途中までの回答）",
                result={"decision": extract_decision(done.get("answer", "")), "answer": answer, "reports": reports, "notices": state["notices"]},
                usage={
                    "tokens_in": int(usage.get("inputTokens") or 0),
                    "tokens_out": int(usage.get("outputTokens") or 0),
                    "llm_calls": state["calls"],
                    "duration_ms": int(done.get("durationMs") or 0),
                },
                finished_at=datetime.now(timezone.utc).isoformat(),
            )
        except Exception as exc:  # サーバは落とさず、画面にエラーを返す
            LOGGER.exception("Analysis job %s failed", job_id)
            self._update(job_id, status="failed", progress="分析失敗", error=f"{type(exc).__name__}: {exc}", finished_at=datetime.now(timezone.utc).isoformat())
        finally:
            if self._history:
                saved = self.get(job_id)
                if saved:
                    self._history.save(saved)


HISTORY: HistoryStore | None = None
JOBS: JobStore | None = None


# ---------------------------------------------------------------- HTTP
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/assets/app.css": ("app.css", "text/css; charset=utf-8"),
    "/assets/app.js": ("app.js", "text/javascript; charset=utf-8"),
}


class RequestHandler(BaseHTTPRequestHandler):
    server_version = "ResearchDesk/3.0"

    def log_message(self, fmt: str, *args: Any) -> None:
        LOGGER.info("%s - %s", self.headers.get("Cf-Connecting-Ip") or self.client_address[0], fmt % args)

    def _bytes(self, status: int, content_type: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self'; script-src 'self'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, payload: Any) -> None:
        self._bytes(status, "application/json; charset=utf-8", json.dumps(payload, ensure_ascii=False).encode())

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlsplit(self.path)
        path = parsed.path
        if path in STATIC_FILES:
            name, content_type = STATIC_FILES[path]
            try:
                self._bytes(HTTPStatus.OK, content_type, (STATIC_DIR / name).read_bytes())
            except OSError:
                self._json(HTTPStatus.NOT_FOUND, {"error": "Static asset not found"})
            return
        if path == "/health":
            self._json(HTTPStatus.OK, {"status": "ok", "service": "research-desk", "engine": "tradingagents-v1"})
            return
        if path == "/api/config":
            self._json(HTTPStatus.OK, public_config())
            return
        if path == "/api/history":
            try:
                limit = int(parse_qs(parsed.query).get("limit", ["30"])[0])
            except ValueError:
                limit = 30
            self._json(HTTPStatus.OK, {"items": HISTORY.list(limit)})
            return
        if path.startswith("/api/history/"):
            record = HISTORY.get(path.removeprefix("/api/history/"))
            self._json(HTTPStatus.OK, record) if record else self._json(HTTPStatus.NOT_FOUND, {"error": "履歴が見つかりません。"})
            return
        if path.startswith("/api/jobs/"):
            job = JOBS.get(path.removeprefix("/api/jobs/"))
            self._json(HTTPStatus.OK, asdict(job)) if job else self._json(HTTPStatus.NOT_FOUND, {"error": "ジョブが見つかりません。"})
            return
        self._json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    def do_POST(self) -> None:  # noqa: N802
        if urlsplit(self.path).path != "/api/analyze":
            self._json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > MAX_BODY_BYTES:
                raise ValueError("リクエストサイズが不正です。")
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict):
                raise ValueError("JSONオブジェクトを送信してください。")
            ticker = normalize_ticker(payload.get("ticker"))
            job = JOBS.create(
                ticker=ticker,
                trade_date=normalize_trade_date(payload.get("trade_date")),
                analysts=normalize_analysts(payload.get("analysts"), ticker),
                model=normalize_model(payload),
                research_depth=normalize_research_depth(payload.get("research_depth")),
                portfolio=normalize_portfolio(payload.get("portfolio")),
            )
            self._json(HTTPStatus.ACCEPTED, asdict(job))
        except (ValueError, json.JSONDecodeError) as exc:
            self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})


# ---------------------------------------------------------------- 起動
def load_env_file(path: Path) -> None:
    """KEY=VALUE 形式の .env を読み、未設定のものだけ環境変数に入れる。"""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.removeprefix("export ").split("=", 1)
        key, value = key.strip(), value.strip().strip("'\"")
        if key and key not in os.environ:
            os.environ[key] = value


def load_shared_keys() -> None:
    """jitomini 共通の API キー（model-hub 経由、~/.config/jitomini/ai.env）で足りないキーを補う。"""
    load_env_file(Path("~/.config/jitomini/ai.env").expanduser())
    try:
        import sys

        home = Path(os.getenv("MODEL_HUB_HOME", "~/ai-work/model-hub")).expanduser()
        if (home / "model_hub" / "__init__.py").is_file():
            sys.path.insert(0, str(home))
            import model_hub

            loaded = model_hub.load_keys()
            if loaded:
                LOGGER.info("shared API keys loaded: %s", ", ".join(loaded))
    except Exception:  # model-hub が無くても .env だけで動く
        LOGGER.info("model-hub not used")


def main() -> None:
    global HISTORY, JOBS
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    load_env_file(REPO_DIR / ".env")
    load_shared_keys()
    parser = argparse.ArgumentParser(description="Research Desk (TradingAgents v1)")
    parser.add_argument("--host", default=os.getenv("TRADINGAGENTS_WEB_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.getenv("TRADINGAGENTS_WEB_PORT", "8790")))
    args = parser.parse_args()
    HISTORY = HistoryStore()
    JOBS = JobStore(HISTORY)
    server = ThreadingHTTPServer((args.host, args.port), RequestHandler)
    LOGGER.info("Listening on http://%s:%s (cli: %s)", args.host, args.port, " ".join(cli_command()))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
