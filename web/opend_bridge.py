"""OpenD（moomoo OpenAPI）の閲覧専用中継。TradingAgents v1 の moomoo プロバイダーが呼ぶ。

- 使うのは OpenQuoteContext（相場）だけ。取引用のコンテキストは一切作らない。
- 127.0.0.1 だけで待ち受ける。LAN や Cloudflare には出さない。
- /usr/bin/python3（3.9）と moomoo SDK で動くよう、標準ライブラリ以外は moomoo だけ使う。

  GET /health
  GET /snapshot?codes=US.AAPL,HK.00700
  GET /kline?code=US.AAPL&start=2026-01-01&end=2026-12-03
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, urlsplit

LOGGER = logging.getLogger("opend_bridge")
OPEND_HOST = os.environ.get("OPEND_HOST", "127.0.0.1")
OPEND_PORT = int(os.environ.get("OPEND_PORT", "11111"))
SNAPSHOT_FIELDS = (
    "code", "name", "update_time", "last_price", "open_price", "high_price", "low_price",
    "prev_close_price", "volume", "turnover", "highest52weeks_price", "lowest52weeks_price",
    "total_market_val", "pe_ratio", "pe_ttm_ratio", "pb_ratio", "dividend_ratio_ttm", "lot_size",
    "sec_status", "price_spread",
)


def _clean(value: Any) -> Any:
    """NaN や numpy の型を JSON にできる形へ。"""
    if value is None:
        return None
    if hasattr(value, "item"):
        value = value.item()
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return None
    return value


class Quotes:
    """OpenQuoteContext を 1 つ持ち回す。切れたら次の呼び出しで作り直す。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._ctx = None

    def _context(self):
        if self._ctx is None:
            from moomoo import OpenQuoteContext  # 取引用（OpenSecTradeContext 等）は import もしない

            self._ctx = OpenQuoteContext(host=OPEND_HOST, port=OPEND_PORT)
        return self._ctx

    def _reset(self) -> None:
        try:
            if self._ctx is not None:
                self._ctx.close()
        except Exception:
            pass
        self._ctx = None

    def _call(self, name: str, *args: Any, **kwargs: Any):
        from moomoo import RET_OK

        with self._lock:
            try:
                result = getattr(self._context(), name)(*args, **kwargs)
            except Exception as exc:
                self._reset()
                raise ConnectionError(f"OpenD に接続できません ({OPEND_HOST}:{OPEND_PORT}): {exc}") from exc
        # SDK は (ret, data) か (ret, data, page_req_key) を返す
        ret, payload = result[0], result[1:]
        if ret != RET_OK:
            raise LookupError(str(payload[0]))
        return payload[0] if len(payload) == 1 else payload

    def snapshot(self, codes: List[str]) -> Dict[str, Any]:
        """コードごとに引く。1 つが失敗しても残りは返す（moomoo は 1 つ不正だと全体を失敗にするため）。"""
        quotes, errors = [], []
        for code in codes:
            try:
                frame = self._call("get_market_snapshot", [code])
                row = frame.iloc[0].to_dict()
                quotes.append({key: _clean(row.get(key)) for key in SNAPSHOT_FIELDS})
            except ConnectionError:
                raise
            except Exception as exc:
                errors.append({"code": code, "message": str(exc)})
        return {"quotes": quotes, "errors": errors}

    def kline(self, code: str, start: str, end: str) -> Dict[str, Any]:
        from moomoo import AuType, KLType

        bars: List[Dict[str, Any]] = []
        page_key: Optional[bytes] = None
        while True:
            data = self._call(
                "request_history_kline", code, start=start, end=end, ktype=KLType.K_DAY,
                autype=AuType.QFQ, max_count=1000, page_req_key=page_key,
            )
            frame, page_key = data if isinstance(data, tuple) else (data, None)
            page_key = page_key or None
            for row in frame.to_dict("records"):
                bars.append({
                    "date": str(row.get("time_key", ""))[:10],
                    "open": _clean(row.get("open")), "high": _clean(row.get("high")),
                    "low": _clean(row.get("low")), "close": _clean(row.get("close")),
                    "volume": _clean(row.get("volume")),
                })
            if not page_key:
                break
        name = None
        try:
            name = self.snapshot([code])["quotes"][0]["name"]
        except Exception:
            pass
        return {"code": code, "name": name, "adjust": "qfq", "bars": bars}


QUOTES = Quotes()


class Handler(BaseHTTPRequestHandler):
    server_version = "OpenDBridge/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:
        LOGGER.info(fmt % args)

    def _json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        url = urlsplit(self.path)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        try:
            if url.path == "/health":
                QUOTES._call("get_global_state")
                self._json(HTTPStatus.OK, {"status": "ok", "opend": f"{OPEND_HOST}:{OPEND_PORT}"})
            elif url.path == "/snapshot":
                codes = [c.strip() for c in query.get("codes", "").split(",") if c.strip()][:50]
                if not codes:
                    raise ValueError("codes が必要です")
                self._json(HTTPStatus.OK, QUOTES.snapshot(codes))
            elif url.path == "/kline":
                code, start, end = query.get("code"), query.get("start"), query.get("end")
                if not (code and start and end):
                    raise ValueError("code, start, end が必要です")
                self._json(HTTPStatus.OK, QUOTES.kline(code, start, end))
            else:
                self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
        except ValueError as exc:
            self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc), "kind": "invalid"})
        except LookupError as exc:
            LOGGER.warning("OpenD refused %s: %s", url.path, exc)
            self._json(HTTPStatus.UNPROCESSABLE_ENTITY, {"error": str(exc), "kind": "no_data"})
        except ConnectionError as exc:
            self._json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": str(exc), "kind": "unavailable"})
        except Exception as exc:
            LOGGER.exception("bridge error")
            self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"{type(exc).__name__}: {exc}", "kind": "unavailable"})


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s opend-bridge %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description="OpenD read-only bridge")
    parser.add_argument("--port", type=int, default=int(os.environ.get("OPEND_BRIDGE_PORT", "8792")))
    args = parser.parse_args()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    LOGGER.info("Listening on http://127.0.0.1:%s (OpenD %s:%s, quote only)", args.port, OPEND_HOST, OPEND_PORT)
    server.serve_forever()


if __name__ == "__main__":
    main()
