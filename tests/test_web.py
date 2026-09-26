from datetime import date, timedelta

import pytest

from tradingagents.web import (
    normalize_portfolio,
    normalize_research_depth,
    WEB_STATIC_DIR,
    HistoryStore,
    Job,
    available_providers,
    normalize_analysts,
    normalize_model_selection,
    normalize_ticker,
    normalize_trade_date,
)


def test_normalize_ticker_accepts_market_symbols():
    assert normalize_ticker(" aapl ") == "AAPL"
    assert normalize_ticker("0700.hk") == "0700.HK"


@pytest.mark.parametrize("ticker", ["", "AAPL/../../secret", "A" * 33])
def test_normalize_ticker_rejects_unsafe_values(ticker):
    with pytest.raises(ValueError):
        normalize_ticker(ticker)


def test_normalize_trade_date_rejects_future_dates():
    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    with pytest.raises(ValueError):
        normalize_trade_date(tomorrow)


def test_crypto_analysis_drops_fundamentals():
    assert normalize_analysts(["market", "fundamentals"], "BTC-USD") == ["market"]


def test_crypto_analysis_rejects_fundamentals_only():
    with pytest.raises(ValueError, match="少なくとも1人"):
        normalize_analysts(["fundamentals"], "BTC-USD")


def test_model_selection_uses_shared_catalog(monkeypatch):
    # 本系のモデル一覧は版ごとに入れ替わるので、名前を直書きせずカタログの先頭を使う
    from tradingagents.llm_clients.model_catalog import MODEL_OPTIONS

    def first_model(mode):
        entry = MODEL_OPTIONS["google"][mode][0]
        return entry[1] if isinstance(entry, tuple) else entry

    quick, deep = first_model("quick"), first_model("deep")
    monkeypatch.setenv("GOOGLE_API_KEY", "configured-for-test")
    assert normalize_model_selection(
        {"provider": "google", "quick_model": quick, "deep_model": deep}
    ) == ("google", quick, deep)


def test_model_selection_rejects_unknown_model(monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "configured-for-test")
    with pytest.raises(ValueError, match="本系カタログ"):
        normalize_model_selection(
            {
                "provider": "google",
                "quick_model": "made-up-model",
                "deep_model": "gemini-3.1-pro-preview",
            }
        )


def test_provider_config_never_exposes_key_name_or_value(monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "super-secret-test-value")
    payload = available_providers()
    serialized = str(payload)
    assert "super-secret-test-value" not in serialized
    google = next(item for item in payload if item["id"] == "google")
    assert google["configured"] is True


def _completed_job(job_id: str, ticker: str = "AAPL") -> Job:
    return Job(
        id=job_id,
        ticker=ticker,
        trade_date="2026-08-14",
        analysts=["market"],
        provider="google",
        quick_model="gemini-3.5-flash",
        deep_model="gemini-3.1-pro-preview",
        status="completed",
        created_at="2026-08-14T00:00:00+00:00",
        finished_at="2026-08-14T00:01:00+00:00",
        result={"decision": "Hold", "reports": {"market_report": "report"}},
        usage={"tokens_in": 100, "tokens_out": 20, "llm_calls": 2, "tool_calls": 1},
    )


def test_history_store_persists_and_returns_summaries(tmp_path):
    path = tmp_path / "history.json"
    store = HistoryStore(path=path, limit=2)
    store.save(_completed_job("one"))

    reloaded = HistoryStore(path=path, limit=2)
    assert reloaded.get("one")["result"]["decision"] == "Hold"
    summary = reloaded.list()[0]
    assert summary["decision"] == "Hold"
    assert summary["report_count"] == 1
    assert "result" not in summary


def test_history_store_applies_limit(tmp_path):
    store = HistoryStore(path=tmp_path / "history.json", limit=2)
    store.save(_completed_job("one"))
    store.save(_completed_job("two", "MSFT"))
    store.save(_completed_job("three", "NVDA"))

    assert [item["id"] for item in store.list()] == ["three", "two"]


def test_web_static_assets_exist():
    assert (WEB_STATIC_DIR / "index.html").is_file()
    assert (WEB_STATIC_DIR / "app.css").is_file()
    assert (WEB_STATIC_DIR / "app.js").is_file()


def test_research_depth_accepts_cli_values_only():
    assert normalize_research_depth(None) == 1
    assert normalize_research_depth("3") == 3
    assert normalize_research_depth(5) == 5
    for bad in (2, "x", 0):
        with pytest.raises(ValueError):
            normalize_research_depth(bad)


def test_portfolio_is_validated_and_normalized():
    assert normalize_portfolio(None) is None
    p = normalize_portfolio({"cash": 1000, "currency": "USD", "positions": [
        {"ticker": " nvda ", "quantity": 10, "average_price": 150},
        {"ticker": "", "quantity": 5},              # 空行は無視
        {"ticker": "7203.t", "quantity": -3, "average_price": ""},
    ]})
    assert p["cash"] == 1000 and p["currency"] == "USD"
    assert [(x["ticker"], x["quantity"], x["average_price"]) for x in p["positions"]] == [
        ("NVDA", 10.0, 150.0), ("7203.T", -3.0, None)]
    flat = normalize_portfolio({"cash": 500, "currency": "JPY", "positions": []})
    assert flat["positions"] == []  # 現金のみ（持っていない）も渡せる
    with pytest.raises(ValueError):
        normalize_portfolio({"positions": [{"ticker": "AAPL", "quantity": "abc"}]})
