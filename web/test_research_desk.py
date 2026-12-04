"""Research Desk のテスト（標準ライブラリのみ）: python3 -m unittest web/test_research_desk.py"""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import research_desk as rd  # noqa: E402

FAKE_EVENTS = [
    {"run": "t1.main", "event": {"type": "agent.started", "agent": "main", "tier": "deep", "model": "openai/x"}},
    {"run": "t1.equity.1", "parent": "t1.main", "event": {"type": "agent.started", "agent": "equity", "label": "Equity Research", "tier": "quick", "model": "openai/x"}},
    {"run": "t1.equity.1", "parent": "t1.main", "event": {"type": "tool.called", "call": "c1", "name": "price_history", "args": {}, "label": "AAPL 1y daily"}},
    {"run": "t1.equity.1", "parent": "t1.main", "event": {"type": "model.step.completed", "finish": "stop", "usage": {"inputTokens": 1, "outputTokens": 1}}},
    {"run": "t1.equity.1", "parent": "t1.main", "event": {"type": "agent.completed", "report": "強気の材料が多い。"}},
    {"run": "t1.main", "event": {"type": "turn.completed", "answer": "売上が伸びている [e1, e2]。\n\n最終判断: OVERWEIGHT",
     "sources": [{"id": "e1", "n": 1, "tool": "price_history", "label": "AAPL", "source": "Yahoo", "asOf": "2026-12-03"}, {"id": "e2", "n": 2, "tool": "news", "source": "SEC"}],
     "usage": {"inputTokens": 1200, "outputTokens": 340}, "durationMs": 4200}},
]


class UnitTests(unittest.TestCase):
    def test_citations_are_numbered(self):
        sources = [{"id": "e7", "n": 1}, {"id": "e9", "n": 2}]
        self.assertEqual(rd.number_citations("値 [e7]、別 [e9; e7]、不明 [e3]。", sources), "値 [1]、別 [2, 1]、不明。")
        self.assertEqual(rd.number_citations("範囲 [e7-e9]", [{"id": "e7", "n": 1}, {"id": "e8", "n": 2}, {"id": "e9", "n": 3}]), "範囲 [1, 2, 3]")

    def test_decision_is_read_from_last_lines(self):
        self.assertEqual(rd.extract_decision("本文\n最終判断: hold"), "HOLD")
        self.assertEqual(rd.extract_decision("最終判断：**SELL**"), "SELL")
        self.assertIsNone(rd.extract_decision("判断なし"))

    def test_inputs_are_validated(self):
        self.assertEqual(rd.normalize_ticker(" 7203.t "), "7203.T")
        with self.assertRaises(ValueError):
            rd.normalize_ticker("AA PL")
        with self.assertRaises(ValueError):
            rd.normalize_trade_date("2999-01-01")
        self.assertEqual(rd.normalize_analysts(["fundamentals", "market"], "BTC-USD"), ["market"])
        with self.assertRaises(ValueError):
            rd.normalize_research_depth(2)
        with self.assertRaises(ValueError):
            rd.normalize_portfolio({"positions": [{"ticker": "NVDA", "quantity": "nan"}]})
        p = rd.normalize_portfolio({"cash": "1000", "currency": "usd", "positions": [{"ticker": "nvda", "quantity": 10, "average_price": ""}]})
        self.assertEqual(p, {"cash": 1000.0, "currency": "USD", "positions": [{"ticker": "NVDA", "quantity": 10.0, "average_price": None}]})

    def test_instrument_keys_follow_v1(self):
        self.assertEqual(rd.instrument_key("0700.HK"), "XHKG:700")
        self.assertEqual(rd.instrument_key("7203.T"), "XTKS:7203")
        self.assertEqual(rd.instrument_key("BTC-USD"), "crypto:BTC-USD")
        self.assertEqual(rd.instrument_key("BRK.B"), "BRK.B")
        job = rd.Job(id="x", ticker="0700.HK", trade_date="2026-12-01", analysts=["market"], model="openai/x")
        self.assertIn("銘柄キーは XHKG:700", rd.build_question(job))

    def test_question_mentions_portfolio_and_format(self):
        job = rd.Job(id="x", ticker="AAPL", trade_date="2026-12-01", analysts=["market"], model="openai/x",
                     portfolio={"cash": 500.0, "currency": "USD", "positions": [{"ticker": "AAPL", "quantity": 3.0, "average_price": 150.0}]})
        q = rd.build_question(job)
        self.assertIn("AAPL 3株（平均取得単価 150）", q)
        self.assertIn("最終判断:", q)

    def test_catalog_is_grouped_by_provider(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "c.json")
            path.write_text(json.dumps({"openai/a": {"name": "A"}, "anthropic/b": {"name": "B"}}))
            self.assertEqual(rd.load_catalog(path), {"openai": [{"id": "openai/a", "label": "A"}], "anthropic": [{"id": "anthropic/b", "label": "B"}]})


class JobTests(unittest.TestCase):
    def run_job(self, runner):
        with tempfile.TemporaryDirectory() as tmp:
            store = rd.JobStore(rd.HistoryStore(Path(tmp, "h.json")), runner=runner)
            job = store.create(ticker="AAPL", trade_date="2026-12-01", analysts=["market"], model="openai/x")
            for _ in range(100):
                current = store.get(job.id)
                if current.status in ("completed", "failed"):
                    break
                time.sleep(0.05)
            time.sleep(0.1)
            return current, store._history.list()

    def test_events_become_result(self):
        def runner(job, on_event):
            for envelope in FAKE_EVENTS:
                on_event(envelope)
            return 0, ""

        job, history = self.run_job(runner)
        self.assertEqual(job.status, "completed", job.error)
        self.assertEqual(job.result["decision"], "OVERWEIGHT")
        self.assertIn("売上が伸びている [1, 2]。", job.result["answer"])
        self.assertIn("[1] price_history AAPL (Yahoo, as of 2026-12-03)", job.result["answer"])
        self.assertEqual(job.result["reports"]["Equity Research"], "強気の材料が多い。")
        self.assertEqual(job.usage, {"tokens_in": 1200, "tokens_out": 340, "llm_calls": 1, "duration_ms": 4200})
        self.assertIn("データ取得: AAPL 1y daily", job.steps)
        self.assertEqual(history[0]["decision"], "OVERWEIGHT")

    def test_failure_is_reported(self):
        def runner(job, on_event):
            on_event({"run": "t1.main", "event": {"type": "turn.failed", "error": {"kind": "auth", "message": "key rejected"}}})
            return 1, ""

        job, _ = self.run_job(runner)
        self.assertEqual(job.status, "failed")
        self.assertIn("key rejected", job.error)


class CliAndHttpTests(unittest.TestCase):
    """偽の tradingagents（JSON Lines を出すスクリプト）で、子プロセス〜HTTP まで通す。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        fake = Path(self.tmp.name, "fake-ta")
        lines = "\n".join(json.dumps(e, ensure_ascii=False) for e in FAKE_EVENTS)
        fake.write_text(f"#!/bin/sh\necho \"args: $*\" >&2\ncat <<'EOF'\n{lines}\nEOF\n")
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        catalog = Path(self.tmp.name, "catalog.json")
        catalog.write_text(json.dumps({"openai/gpt-test": {"name": "GPT Test"}, "anthropic/c": {"name": "C"}}))
        self.env = {"TRADINGAGENTS_BIN": str(fake), "OPENAI_API_KEY": "sk-test"}
        self.saved = {k: os.environ.get(k) for k in [*self.env, "ANTHROPIC_API_KEY", "TRADINGAGENTS_MODEL"]}
        os.environ.update(self.env)
        os.environ.pop("ANTHROPIC_API_KEY", None)
        os.environ.pop("TRADINGAGENTS_MODEL", None)
        self.catalog_path = rd.CATALOG_PATH
        rd.CATALOG_PATH = catalog
        rd.load_catalog.__defaults__ = (catalog,)
        rd.HISTORY = rd.HistoryStore(Path(self.tmp.name, "h.json"))
        rd.JOBS = rd.JobStore(rd.HISTORY)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), rd.RequestHandler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        rd.load_catalog.__defaults__ = (self.catalog_path,)
        rd.CATALOG_PATH = self.catalog_path
        for key, value in self.saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.tmp.cleanup()

    def request(self, path, payload=None):
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(self.base + path, data=data, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read())

    def test_config_lists_catalog_and_keys(self):
        status, cfg = self.request("/api/config")
        self.assertEqual(status, 200)
        by_id = {p["id"]: p for p in cfg["providers"]}
        self.assertTrue(by_id["openai"]["configured"])
        self.assertFalse(by_id["anthropic"]["configured"])
        self.assertEqual(cfg["model"], "openai/gpt-test")

    def test_unconfigured_or_unknown_model_is_refused(self):
        status, body = self.request("/api/analyze", {"ticker": "AAPL", "model": "anthropic/c"})
        self.assertEqual(status, 400)
        self.assertIn("ANTHROPIC_API_KEY", body["error"])
        status, _ = self.request("/api/analyze", {"ticker": "AAPL", "model": "openai/nope"})
        self.assertEqual(status, 400)

    def test_analysis_runs_through_cli(self):
        status, job = self.request("/api/analyze", {"ticker": "aapl", "trade_date": "2026-12-01", "model": "openai/gpt-test", "research_depth": 3})
        self.assertEqual(status, 202, job)
        for _ in range(100):
            status, job = self.request(f"/api/jobs/{job['id']}")
            if job["status"] in ("completed", "failed"):
                break
            time.sleep(0.05)
        self.assertEqual(job["status"], "completed", job.get("error"))
        self.assertEqual(job["result"]["decision"], "OVERWEIGHT")
        time.sleep(0.1)
        status, hist = self.request("/api/history")
        self.assertEqual(hist["items"][0]["ticker"], "AAPL")
        status, health = self.request("/health")
        self.assertEqual(health["engine"], "tradingagents-v1")


if __name__ == "__main__":
    unittest.main()
