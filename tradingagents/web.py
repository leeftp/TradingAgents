"""Local/LAN web frontend for TradingAgents.

The web layer deliberately stays independent from MongoDB, Redis, and a
JavaScript build toolchain. Analysis history is persisted as a bounded JSON
file, while the supported provider/model list comes from the same catalog as
the CLI.
"""

from __future__ import annotations

import argparse
import copy
import json
import logging
import os
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from dotenv import load_dotenv

from tradingagents.llm_clients.api_key_env import get_api_key_env
from tradingagents.llm_clients.model_catalog import MODEL_OPTIONS

LOGGER = logging.getLogger("tradingagents.web")
MAX_BODY_BYTES = 64 * 1024
ALLOWED_ANALYSTS = ("market", "social", "news", "fundamentals")
WEB_STATIC_DIR = Path(__file__).with_name("web_static")
DEFAULT_HISTORY_PATH = Path("~/.tradingagents/web/history.json").expanduser()
PROVIDER_LABELS = {
    "openai": "OpenAI",
    "anthropic": "Anthropic",
    "google": "Google Gemini",
    "xai": "xAI",
    "deepseek": "DeepSeek",
    "qwen": "Qwen Global",
    "qwen-cn": "Qwen China",
    "glm": "GLM Global",
    "glm-cn": "GLM China",
    "minimax": "MiniMax Global",
    "minimax-cn": "MiniMax China",
    "ollama": "Ollama",
}


def normalize_ticker(value: Any) -> str:
    ticker = str(value or "").strip().upper()
    if not ticker or len(ticker) > 32:
        raise ValueError("銘柄コードは1〜32文字で入力してください。")
    if not all(ch.isalnum() or ch in "._-^=" for ch in ticker):
        raise ValueError("銘柄コードに使用できない文字が含まれています。")
    try:
        from tradingagents.dataflows.symbols import normalize_symbol

        return normalize_symbol(ticker)
    except Exception:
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


def normalize_analysts(value: Any, ticker: str) -> list[str]:
    requested = value if isinstance(value, list) else list(ALLOWED_ANALYSTS)
    analysts = [str(item) for item in requested if str(item) in ALLOWED_ANALYSTS]
    analysts = list(dict.fromkeys(analysts))
    if ticker.endswith(("-USD", "-USDT", "-USDC", "-BTC", "-ETH")):
        analysts = [item for item in analysts if item != "fundamentals"]
    if not analysts:
        raise ValueError("少なくとも1人の利用可能なアナリストを選択してください。")
    return analysts


def _catalog_models(provider: str, mode: str) -> list[dict[str, str]]:
    options = MODEL_OPTIONS.get(provider, {}).get(mode, [])
    return [
        {"label": label, "id": model_id}
        for label, model_id in options
        if model_id != "custom"
    ]


def available_providers() -> list[dict[str, Any]]:
    """Return web-selectable providers without exposing credentials."""
    providers = []
    for provider in PROVIDER_LABELS:
        quick = _catalog_models(provider, "quick")
        deep = _catalog_models(provider, "deep")
        if not quick or not deep:
            continue
        key_env = get_api_key_env(provider)
        providers.append(
            {
                "id": provider,
                "label": PROVIDER_LABELS[provider],
                "configured": key_env is None or bool(os.getenv(key_env)),
                "quick_models": quick,
                "deep_models": deep,
            }
        )
    return providers


def _default_model(provider: str, mode: str) -> str:
    env_name = (
        "TRADINGAGENTS_QUICK_THINK_LLM"
        if mode == "quick"
        else "TRADINGAGENTS_DEEP_THINK_LLM"
    )
    configured = os.getenv(env_name)
    allowed = [item["id"] for item in _catalog_models(provider, mode)]
    if configured in allowed:
        return configured
    defaults = {
        ("google", "quick"): "gemini-3.5-flash",
        ("google", "deep"): "gemini-3.1-pro-preview",
    }
    preferred = defaults.get((provider, mode))
    return preferred if preferred in allowed else (allowed[0] if allowed else "")


RESEARCH_DEPTHS = {1: "浅い（速い・安い）", 3: "標準", 5: "深い（遅い・高い）"}


def normalize_research_depth(value: Any) -> int:
    """議論の回数（強気・弱気の討論とリスク討論の往復数）。本系 CLI の research depth と同じ 1/3/5。"""
    try:
        depth = int(value) if value not in (None, "") else 1
    except (TypeError, ValueError) as exc:
        raise ValueError("分析の深さは 1・3・5 のいずれかです。") from exc
    if depth not in RESEARCH_DEPTHS:
        raise ValueError("分析の深さは 1・3・5 のいずれかです。")
    return depth


def normalize_portfolio(value: Any) -> dict[str, Any] | None:
    """保有状況（任意）。本系の PortfolioContext と同じ形。未指定なら None（保有を考慮しない）。"""
    if value in (None, "", {}):
        return None
    if not isinstance(value, dict):
        raise ValueError("保有状況の形式が不正です。")
    from tradingagents.portfolio import PortfolioContext

    positions = []
    for row in value.get("positions") or []:
        ticker = str((row or {}).get("ticker") or "").strip()
        if not ticker:
            continue
        positions.append({
            "ticker": normalize_ticker(ticker),
            "quantity": row.get("quantity"),
            "average_price": row.get("average_price") if row.get("average_price") not in ("", None) else None,
        })
    data = {"cash": value.get("cash") if value.get("cash") not in ("", None) else None,
            "currency": (str(value.get("currency") or "").strip() or None), "positions": positions}
    try:
        return PortfolioContext.model_validate(data).model_dump()
    except Exception as exc:
        raise ValueError(f"保有状況を読み取れません: {exc}") from exc


def normalize_model_selection(payload: dict[str, Any]) -> tuple[str, str, str]:
    provider = str(payload.get("provider") or "openai").strip().lower()
    provider_entry = next((item for item in available_providers() if item["id"] == provider), None)
    if provider_entry is None:
        raise ValueError("Web画面で利用できないLLMプロバイダーです。")
    if not provider_entry["configured"]:
        key_env = get_api_key_env(provider)
        suffix = f"（{key_env}）" if key_env else ""
        raise ValueError(f"{provider_entry['label']}の認証設定がありません{suffix}。")

    quick_model = str(payload.get("quick_model") or _default_model(provider, "quick"))
    deep_model = str(payload.get("deep_model") or _default_model(provider, "deep"))
    quick_ids = {item["id"] for item in provider_entry["quick_models"]}
    deep_ids = {item["id"] for item in provider_entry["deep_models"]}
    if quick_model not in quick_ids:
        raise ValueError("選択されたクイックモデルは本系カタログにありません。")
    if deep_model not in deep_ids:
        raise ValueError("選択された詳細モデルは本系カタログにありません。")
    return provider, quick_model, deep_model


def public_config() -> dict[str, Any]:
    providers = available_providers()
    configured_ids = {item["id"] for item in providers if item["configured"]}
    requested = os.getenv("TRADINGAGENTS_LLM_PROVIDER", "openai").lower()
    provider = requested if requested in configured_ids else next(iter(configured_ids), requested)
    return {
        "provider": provider,
        "quick_model": _default_model(provider, "quick"),
        "deep_model": _default_model(provider, "deep"),
        "output_language": os.getenv("TRADINGAGENTS_OUTPUT_LANGUAGE", "Japanese"),
        "research_depths": [{"id": k, "label": v} for k, v in RESEARCH_DEPTHS.items()],
        "api_key_configured": provider in configured_ids,
        "providers": providers,
        "markets": [
            {"id": "US", "label": "米国", "example": "AAPL"},
            {"id": "JP", "label": "日本", "example": "7203.T"},
            {"id": "HK", "label": "香港", "example": "0700.HK"},
        ],
    }


@dataclass
class Job:
    id: str
    ticker: str
    trade_date: str
    analysts: list[str]
    provider: str
    quick_model: str
    deep_model: str
    research_depth: int = 1
    portfolio: dict[str, Any] | None = None
    status: str = "queued"
    progress: str = "待機中"
    created_at: str = ""
    started_at: str | None = None
    finished_at: str | None = None
    result: dict[str, Any] | None = None
    usage: dict[str, int] = field(default_factory=dict)
    error: str | None = None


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
            LOGGER.exception("Could not read web analysis history from %s", self.path)
        return []

    def save(self, job: Job) -> None:
        record = asdict(job)
        with self._lock:
            self._records = [item for item in self._records if item.get("id") != job.id]
            self._records.insert(0, record)
            self._records = self._records[: self.limit]
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self.path.with_suffix(self.path.suffix + ".tmp")
            tmp_path.write_text(
                json.dumps(self._records, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            tmp_path.replace(self.path)

    def list(self, limit: int = 30) -> list[dict[str, Any]]:
        with self._lock:
            summaries = []
            for record in self._records[: max(1, min(limit, 100))]:
                item = {key: value for key, value in record.items() if key != "result"}
                result = record.get("result") or {}
                item["decision"] = result.get("decision")
                item["report_count"] = len(result.get("reports") or {})
                summaries.append(copy.deepcopy(item))
            return summaries

    def get(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            record = next((item for item in self._records if item.get("id") == job_id), None)
            return copy.deepcopy(record) if record else None


class JobStore:
    def __init__(self, history: HistoryStore | None = None) -> None:
        self._jobs: dict[str, Job] = {}
        self._lock = threading.Lock()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="analysis")
        self._history = history

    def create(
        self,
        ticker: str,
        trade_date: str,
        analysts: list[str],
        provider: str,
        quick_model: str,
        deep_model: str,
        research_depth: int = 1,
        portfolio: dict[str, Any] | None = None,
    ) -> Job:
        job = Job(
            id=uuid.uuid4().hex,
            ticker=ticker,
            trade_date=trade_date,
            analysts=analysts,
            provider=provider,
            quick_model=quick_model,
            deep_model=deep_model,
            research_depth=research_depth,
            portfolio=portfolio,
            created_at=datetime.now(timezone.utc).isoformat(),
        )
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

    def _save_terminal_job(self, job_id: str) -> None:
        if self._history:
            job = self.get(job_id)
            if job:
                self._history.save(job)

    def _run(self, job_id: str) -> None:
        self._update(
            job_id,
            status="running",
            progress="AIチームが分析中",
            started_at=datetime.now(timezone.utc).isoformat(),
        )
        job = self.get(job_id)
        assert job is not None
        try:
            from cli.stats_handler import StatsCallbackHandler
            from tradingagents.default_config import DEFAULT_CONFIG
            from tradingagents.graph.trading_graph import TradingAgentsGraph

            stats = StatsCallbackHandler()
            config = copy.deepcopy(DEFAULT_CONFIG)
            config.update(
                {
                    "llm_provider": job.provider,
                    "quick_think_llm": job.quick_model,
                    "deep_think_llm": job.deep_model,
                    "backend_url": None,
                    "max_debate_rounds": job.research_depth,
                    "max_risk_discuss_rounds": job.research_depth,
                    "output_language": os.getenv("TRADINGAGENTS_OUTPUT_LANGUAGE", "Japanese"),
                }
            )
            asset_type = (
                "crypto"
                if job.ticker.endswith(("-USD", "-USDT", "-USDC", "-BTC", "-ETH"))
                else "stock"
            )
            graph = TradingAgentsGraph(
                selected_analysts=job.analysts,
                config=config,
                callbacks=[stats],
            )
            portfolio = None
            if job.portfolio is not None:
                from tradingagents.portfolio import PortfolioContext

                portfolio = PortfolioContext.model_validate(job.portfolio)
            final_state, decision = graph.propagate(
                job.ticker, job.trade_date, asset_type=asset_type, portfolio=portfolio
            )
            report_keys = (
                "market_report",
                "sentiment_report",
                "news_report",
                "fundamentals_report",
                "investment_plan",
                "trader_investment_plan",
                "final_trade_decision",
            )
            result = {
                "decision": str(decision),
                "reports": {
                    key: str(final_state.get(key) or "")
                    for key in report_keys
                    if final_state.get(key)
                },
            }
            self._update(
                job_id,
                status="completed",
                progress="分析完了",
                result=result,
                usage=stats.get_stats(),
                finished_at=datetime.now(timezone.utc).isoformat(),
            )
        except Exception as exc:  # Keep server alive and return a safe UI error.
            LOGGER.exception("Analysis job %s failed", job_id)
            self._update(
                job_id,
                status="failed",
                progress="分析失敗",
                error=f"{type(exc).__name__}: {exc}",
                finished_at=datetime.now(timezone.utc).isoformat(),
            )
        finally:
            self._save_terminal_job(job_id)


HISTORY = HistoryStore()
JOBS = JobStore(HISTORY)


class RequestHandler(BaseHTTPRequestHandler):
    server_version = "TradingAgentsWeb/2.0"

    def log_message(self, fmt: str, *args: Any) -> None:
        LOGGER.info("%s - %s", self.client_address[0], fmt % args)

    def _headers(self, status: int, content_type: str, length: int) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; style-src 'self'; script-src 'self'; frame-ancestors 'none'",
        )
        self.end_headers()

    def _bytes(self, status: int, content_type: str, body: bytes) -> None:
        self._headers(status, content_type, len(body))
        self.wfile.write(body)

    def _json(self, status: int, payload: Any) -> None:
        self._bytes(
            status,
            "application/json; charset=utf-8",
            json.dumps(payload, ensure_ascii=False).encode(),
        )

    def _static(self, filename: str, content_type: str) -> None:
        try:
            body = (WEB_STATIC_DIR / filename).read_bytes()
        except OSError:
            self._json(HTTPStatus.NOT_FOUND, {"error": "Static asset not found"})
            return
        self._bytes(HTTPStatus.OK, content_type, body)

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlsplit(self.path)
        path = parsed.path
        if path == "/":
            self._static("index.html", "text/html; charset=utf-8")
            return
        if path == "/assets/app.css":
            self._static("app.css", "text/css; charset=utf-8")
            return
        if path == "/assets/app.js":
            self._static("app.js", "text/javascript; charset=utf-8")
            return
        if path == "/health":
            self._json(HTTPStatus.OK, {"status": "ok", "service": "tradingagents"})
            return
        if path == "/api/config":
            self._json(HTTPStatus.OK, public_config())
            return
        if path == "/api/history":
            query = parse_qs(parsed.query)
            try:
                limit = int(query.get("limit", ["30"])[0])
            except ValueError:
                limit = 30
            self._json(HTTPStatus.OK, {"items": HISTORY.list(limit)})
            return
        if path.startswith("/api/history/"):
            record = HISTORY.get(path.removeprefix("/api/history/"))
            if record:
                self._json(HTTPStatus.OK, record)
            else:
                self._json(HTTPStatus.NOT_FOUND, {"error": "履歴が見つかりません。"})
            return
        if path.startswith("/api/jobs/"):
            job = JOBS.get(path.removeprefix("/api/jobs/"))
            if job:
                self._json(HTTPStatus.OK, asdict(job))
            else:
                self._json(HTTPStatus.NOT_FOUND, {"error": "ジョブが見つかりません。"})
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
            trade_date = normalize_trade_date(payload.get("trade_date"))
            analysts = normalize_analysts(payload.get("analysts"), ticker)
            provider, quick_model, deep_model = normalize_model_selection(payload)
            research_depth = normalize_research_depth(payload.get("research_depth"))
            portfolio = normalize_portfolio(payload.get("portfolio"))
            job = JOBS.create(
                ticker,
                trade_date,
                analysts,
                provider,
                quick_model,
                deep_model,
                research_depth,
                portfolio,
            )
            self._json(HTTPStatus.ACCEPTED, asdict(job))
        except (ValueError, json.JSONDecodeError) as exc:
            self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})


def load_shared_keys() -> None:
    """jitomini 共通の API キー（~/.config/jitomini/ai.env）で、.env に無いキーを補う。"""
    try:
        import model_hub
    except ImportError:
        home = Path(os.getenv("MODEL_HUB_HOME", "~/ai-work/model-hub")).expanduser()
        if not (home / "model_hub" / "__init__.py").is_file():
            return
        import sys

        sys.path.insert(0, str(home))
        import model_hub
    loaded = model_hub.load_keys()
    if loaded:
        LOGGER.info("shared API keys loaded: %s", ", ".join(loaded))


def main() -> None:
    load_dotenv()
    load_shared_keys()
    parser = argparse.ArgumentParser(description="TradingAgents web backend")
    parser.add_argument("--host", default=os.getenv("TRADINGAGENTS_WEB_HOST", "127.0.0.1"))
    parser.add_argument(
        "--port", type=int, default=int(os.getenv("TRADINGAGENTS_WEB_PORT", "8790"))
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    server = ThreadingHTTPServer((args.host, args.port), RequestHandler)
    LOGGER.info("Listening on http://%s:%s", args.host, args.port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
