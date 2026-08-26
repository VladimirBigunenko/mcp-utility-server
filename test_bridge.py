"""
Tests for UtilityBridge — 9 tools, ~30 tests total.

Each TestXxx class covers happy path + edge cases.
Network calls are mocked via monkeypatch bridge.http.get/post to avoid external deps.
"""

from __future__ import annotations

import csv as csv_mod
import io
import json
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest

# Run from this dir so `from bridge import UtilityBridge` works
HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))

from bridge import UtilityBridge, UTILITY_STATE_DIR, CITY_COORDS  # noqa: E402


# ── Helpers ──────────────────────────────────────────────────────────────


@pytest.fixture
def tmp_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Redirect UTILITY_STATE_DIR to tmp so tests don't pollute ~/.mcp-utility."""
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setattr("bridge.UTILITY_STATE_DIR", state)
    return state


@pytest.fixture
def bridge(tmp_state: Path) -> UtilityBridge:
    return UtilityBridge()


class MockHTTPClient:
    """Replaces bridge.http.get / .post with queue of canned responses."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict | None]] = []
        self.next = None  # set per test

    def get(self, url: str, params: dict | None = None, headers: dict | None = None):
        self.calls.append(("GET", url, params))
        return self._build_resp(self.next or self._default_get(url))

    def post(self, url: str, json: dict | None = None, **kwargs):
        self.calls.append(("POST", url, json))
        return self._build_resp(self.next or self._default_post(url, json or {}))

    @staticmethod
    def _build_resp(payload):
        r = MagicMock()
        r.json.return_value = payload
        r.text = json.dumps(payload)
        r.status_code = 200
        r.raise_for_status = lambda: None
        return r

    @staticmethod
    def _default_get(url):
        return {"ok": True, "result": []}

    @staticmethod
    def _default_post(url, body):
        return {"ok": True, "result": {"message_id": 1, "poll": {"id": 100}}}


# ── #1104 TestFileConvert ───────────────────────────────────────────────


class TestFileConvert:
    def test_md_to_html(self, bridge: UtilityBridge, tmp_path: Path):
        src = tmp_path / "a.md"
        src.write_text("# Title\n\n- one\n- two\n\nbody", encoding="utf-8")
        r = bridge.file_convert(str(src), "md_to_html")
        assert r["status"] == "ok"
        assert Path(r["output_path"]).exists()
        assert "<h1>" in r["preview"]

    def test_csv_to_json(self, bridge: UtilityBridge, tmp_path: Path):
        src = tmp_path / "a.csv"
        src.write_text("a,b\n1,2\n3,4", encoding="utf-8")
        r = bridge.file_convert(str(src), "csv_to_json")
        assert r["status"] == "ok"
        data = json.loads(Path(r["output_path"]).read_text())
        assert data == [{"a": "1", "b": "2"}, {"a": "3", "b": "4"}]

    def test_json_to_csv(self, bridge: UtilityBridge, tmp_path: Path):
        src = tmp_path / "a.json"
        src.write_text(json.dumps([{"k": 1}, {"k": 2}]), encoding="utf-8")
        r = bridge.file_convert(str(src), "json_to_csv")
        assert r["status"] == "ok"
        rows = list(csv_mod.reader(io.StringIO(Path(r["output_path"]).read_text())))
        assert rows[0] == ["k"]
        assert rows[1] == ["1"]

    def test_json_to_md_table(self, bridge: UtilityBridge, tmp_path: Path):
        src = tmp_path / "a.json"
        src.write_text(json.dumps([{"a": 1, "b": 2}]), encoding="utf-8")
        r = bridge.file_convert(str(src), "json_to_md_table")
        assert r["status"] == "ok"
        assert "| a | b |" in r["preview"]

    def test_html_to_md(self, bridge: UtilityBridge, tmp_path: Path):
        src = tmp_path / "a.html"
        src.write_text("<h1>X</h1><p>hi</p><ul><li>a</li></ul>", encoding="utf-8")
        r = bridge.file_convert(str(src), "html_to_md")
        assert r["status"] == "ok"
        text = Path(r["output_path"]).read_text()
        assert "# X" in text and "- a" in text

    def test_file_missing(self, bridge: UtilityBridge):
        r = bridge.file_convert("/nope/missing.md", "md_to_html")
        assert r["status"] == "error" and "not found" in r["error"]

    def test_unsupported_fmt(self, bridge: UtilityBridge, tmp_path: Path):
        src = tmp_path / "a.md"
        src.write_text("x", encoding="utf-8")
        r = bridge.file_convert(str(src), "md_to_pdf")
        assert r["status"] == "error" and "supported" in r


# ── #1105 TestPageMonitor ──────────────────────────────────────────────


class TestPageMonitor:
    def test_first_check_creates_state(self, bridge: UtilityBridge, monkeypatch):
        mock = MockHTTPClient()
        mock.next = {"html": "<p>hi</p>"}  # not used; httpx.get returns MagicMock with .text
        # Real text-based response mock
        real_resp = MagicMock()
        real_resp.text = "<p>hi</p>"
        real_resp.raise_for_status = lambda: None
        mock.get = lambda url, params=None, headers=None: real_resp
        monkeypatch.setattr(bridge.http, "get", mock.get)

        r = bridge.page_monitor("https://example.com/")
        assert r["status"] == "ok"
        assert r["is_first_check"] is True
        assert r["changed"] is True
        assert r["hash"]

    def test_second_check_no_change(self, bridge: UtilityBridge, monkeypatch):
        # Run twice with same content → second should be no change
        real_resp = MagicMock()
        real_resp.text = "<p>hi</p>"
        real_resp.raise_for_status = lambda: None
        real_resp2 = MagicMock()
        real_resp2.text = "<p>hi</p>"
        real_resp2.raise_for_status = lambda: None
        flip = [real_resp, real_resp2]
        idx = {"i": 0}

        def get(url, params=None, headers=None):
            r = flip[idx["i"]]
            idx["i"] += 1
            return r

        monkeypatch.setattr(bridge.http, "get", get)
        bridge.page_monitor("https://example.com/")
        r2 = bridge.page_monitor("https://example.com/")
        assert r2["is_first_check"] is False
        assert r2["changed"] is False

    def test_invalid_url(self, bridge: UtilityBridge):
        r = bridge.page_monitor("ftp://nope/")
        assert r["status"] == "error" and "http(s)" in r["error"]


# ── #1106 TestTelegramPoll ─────────────────────────────────────────────


class TestTelegramPoll:
    def test_sends_poll(self, bridge: UtilityBridge, monkeypatch):
        monkeypatch.setattr(bridge, "telegram_token", "T")
        monkeypatch.setattr(bridge, "telegram_chat_id", "CID")
        mock = MagicMock()
        mock.json.return_value = {
            "ok": True,
            "result": {"message_id": 42, "poll": {"id": 999}},
        }
        monkeypatch.setattr(bridge.http, "post", lambda url, json=None, **kw: mock)
        r = bridge.telegram_poll("Pizza?", ["Yes", "No"])
        assert r["status"] == "ok"
        assert r["poll_id"] == 999
        assert r["chat_id"] == "CID"

    def test_no_token(self, bridge: UtilityBridge, monkeypatch):
        monkeypatch.setattr(bridge, "telegram_token", "")
        r = bridge.telegram_poll("Q?", ["a", "b"])
        assert r["status"] == "error" and "TELEGRAM" in r["error"]

    def test_too_few_options(self, bridge: UtilityBridge):
        bridge.telegram_token = "tok"  # bypass token check to reach options validation
        r = bridge.telegram_poll("Q?", ["only-one"])
        assert r["status"] == "error" and "2-10" in r["error"]


# ── #1107 TestTradeSignal ──────────────────────────────────────────────


class TestTradeSignal:
    def test_happy_path_bullish(self, bridge: UtilityBridge, monkeypatch):
        # Build 60 closes trending up so RSI is high & MA20 > MA50
        closes = [100 + i * 0.5 for i in range(60)]
        klines = [[0, 0, 0, 0, str(c), 0, 0, 0, 0, 0, 0, 0] for c in closes]
        mock = MagicMock()
        mock.json.return_value = klines
        mock.status_code = 200
        mock.raise_for_status = lambda: None
        monkeypatch.setattr(bridge.http, "get", lambda url, params=None, headers=None: mock)
        r = bridge.trade_signal("BTCUSDT", "1d")
        assert r["status"] == "ok"
        assert r["symbol"] == "BTCUSDT"
        assert r["signal"] in ("BUY", "SELL", "HOLD")
        assert 0 <= r["rsi"] <= 100

    def test_binance_http_error(self, bridge: UtilityBridge, monkeypatch):
        mock = MagicMock()
        mock.status_code = 429
        mock.text = "Too Many Requests"
        monkeypatch.setattr(bridge.http, "get", lambda url, params=None, headers=None: mock)
        r = bridge.trade_signal("BTCUSDT")
        assert r["status"] == "error" and "429" in r["error"]

    def test_rsi_calculation(self):
        # 14-period with strictly-up closes → RSI ~ 100
        closes = [100.0 + i for i in range(20)]
        rsi = UtilityBridge._rsi(closes, period=14)
        assert 95 <= rsi <= 100


# ── #1108 TestBacktestReport ──────────────────────────────────────────


class TestBacktestReport:
    def test_parses_backtest_result(self, bridge: UtilityBridge, tmp_path: Path):
        fixture = {
            "strategy": {"StrategyName": "IchimokuCloud"},
            "timeframe": "5m",
            "profit_total_pct": 12.34,
            "winrate": 0.65,
            "trades": [
                {"pair": "BTC/USDT", "open_date": "2024-01-01 10:00:00", "close_date": "2024-01-01 12:00:00",
                 "profit_pct": 5.0, "profit_abs": 10.5, "trade_duration": "2h"},
                {"pair": "ETH/USDT", "open_date": "2024-01-02 10:00:00", "close_date": "2024-01-02 11:00:00",
                 "profit_pct": -1.0, "profit_abs": -2.5, "trade_duration": "1h"},
            ],
        }
        p = tmp_path / "backtest-result.json"
        p.write_text(json.dumps(fixture), encoding="utf-8")
        r = bridge.backtest_report(str(p), top_n=5)
        assert r["status"] == "ok"
        assert r["strategy"] == "IchimokuCloud"
        assert r["trades_total"] == 2
        assert r["profit_pct"] == 12.34
        assert r["winrate_pct"] == 65.0
        assert "BTC/USDT" in r["top_n_trades_md"]

    def test_missing_file(self, bridge: UtilityBridge):
        r = bridge.backtest_report("/nope.json")
        assert r["status"] == "error" and "not found" in r["error"]


# ── #1109 TestWordOfDay ──────────────────────────────────────────────


class TestWordOfDay:
    def test_returns_a1(self, bridge: UtilityBridge):
        r = bridge.word_of_day("A1")
        assert r["status"] == "ok"
        assert r["level"] == "A1"
        assert r["word"] and r["translation_ua"] and r["translation_en"]

    def test_returns_a2(self, bridge: UtilityBridge):
        r = bridge.word_of_day("A2")
        assert r["status"] == "ok"
        assert r["level"] == "A2"

    def test_deterministic_per_date(self, bridge: UtilityBridge):
        r1 = bridge.word_of_day("A1")
        r2 = bridge.word_of_day("A1")
        assert r1["word"] == r2["word"]  # same day → same word


# ── #1113 TestSocLangCard ──────────────────────────────────────────────


class TestSocLangCard:
    def test_returns_card(self, bridge: UtilityBridge):
        r = bridge.soc_lang_card("A1")
        assert r["status"] == "ok"
        assert r["german_word"]["word"]
        assert r["soc_term"]["en"] and r["soc_term"]["de"] and r["soc_term"]["ru"]

    def test_deterministic_per_date(self, bridge: UtilityBridge):
        r1 = bridge.soc_lang_card("A1")
        r2 = bridge.soc_lang_card("A1")
        assert r1["soc_term"]["en"] == r2["soc_term"]["en"]

    def test_focus_filter(self, bridge: UtilityBridge):
        r = bridge.soc_lang_card("A1", focus="Detect")
        assert r["status"] == "ok"
        assert r["soc_term"]["context"] == "Detect"

    def test_unknown_focus_error(self, bridge: UtilityBridge):
        r = bridge.soc_lang_card("A1", focus="Bogus")
        assert r["status"] == "error"


# ── #1110 TestWeatherAlert ────────────────────────────────────────────


class TestWeatherAlert:
    def test_wind_alert(self, bridge: UtilityBridge, monkeypatch):
        mock = MagicMock()
        mock.status_code = 200
        mock.json.return_value = {
            "current": {
                "temperature_2m": 20.0,
                "wind_speed_10m": 65.0,  # ≥ 40 threshold
                "precipitation": 0.0,
            }
        }
        mock.raise_for_status = lambda: None
        monkeypatch.setattr(bridge.http, "get", lambda url, params=None, headers=None: mock)
        r = bridge.weather_alert(["Sumy", "Lviv"])
        assert r["status"] == "ok"
        assert r["cities_checked"] == 2
        assert r["alerts_count"] == 2
        assert all("wind" in a["conditions"][0] for a in r["alerts"])

    def test_unknown_city(self, bridge: UtilityBridge):
        r = bridge.weather_alert(["Mars"])
        assert r["status"] == "ok"
        assert r["errors"] and "unknown city" in r["errors"][0]

    def test_no_alerts_when_calm(self, bridge: UtilityBridge, monkeypatch):
        mock = MagicMock()
        mock.status_code = 200
        mock.json.return_value = {
            "current": {
                "temperature_2m": 20.0,
                "wind_speed_10m": 5.0,
                "precipitation": 0.0,
            }
        }
        mock.raise_for_status = lambda: None
        monkeypatch.setattr(bridge.http, "get", lambda url, params=None, headers=None: mock)
        r = bridge.weather_alert(["Vienna"])
        assert r["status"] == "ok"
        assert r["alerts_count"] == 0


# ── #1111 TestAntimatterScan ─────────────────────────────────────────


class TestAntimatterScan:
    def test_counts_trades_errors_signals(self, bridge: UtilityBridge, tmp_path: Path):
        log = (
            "2024-01-01 10:00:00 TRADE BUY BTCUSDT price=42000\n"
            "2024-01-01 11:00:00 TRADE SELL BTCUSDT price=42500\n"
            "2024-01-01 11:30:00 INFO Profit 0.5\n"
            "2024-01-01 12:00:00 Signal: enter_long BTC\n"
            "2024-01-01 12:30:00 ERROR order failed\n"
            "2024-01-01 13:00:00 Traceback (most recent call last)\n"
        )
        p = tmp_path / "freqtrade.log"
        p.write_text(log, encoding="utf-8")
        r = bridge.antimatter_scan(str(p))
        assert r["status"] == "ok"
        assert r["lines_scanned"] == 6
        assert r["trades_count"] >= 2
        assert r["buy_count"] >= 1
        assert r["sell_count"] >= 1
        assert r["errors_count"] >= 2
        assert r["signals_count"] >= 1
        assert "score" in r
        assert r["score"] >= 0

    def test_docker_prefix_handled(self, bridge: UtilityBridge):
        r = bridge.antimatter_scan("docker:nonexistent_container_xyz")
        # docker logs returns empty → "empty" error
        assert r["status"] == "error" and "empty" in r["error"]

    def test_missing_path(self, bridge: UtilityBridge):
        r = bridge.antimatter_scan("/nope/freqtrade.log")
        assert r["status"] == "error" and "empty" in r["error"]


# ── TestRetryBackoff ─────────────────────────────────────────────────
#
# Uses httpx.MockTransport (canonical httpx mocking pattern). Avoids the
# brittle `monkeypatch.setattr(client, "get", lambda ...)` pattern, which
# doesn't reliably shadow httpx.Client.get due to slotted-class resolution.


class TestRetryBackoff:
    @staticmethod
    def _make_bridge(handler):
        """Build a UtilityBridge with the http client replaced by MockTransport.

        Returns a bridge whose http layer returns whatever the handler produces,
        and whose retry sleep is 0 so tests don't wait.
        """
        bridge = UtilityBridge()
        bridge._retry_base_delay = 0.0
        transport = httpx.MockTransport(handler)
        bridge.http = httpx.Client(transport=transport, timeout=15.0)
        return bridge

    @staticmethod
    def _klines_for(closes: list[float]):
        return [[0, 0, 0, 0, str(c), 0, 0, 0, 0, 0, 0, 0] for c in closes]

    def test_succeeds_after_two_503s(self):
        """503, 503, 200 → retry recovers; attempts=3."""
        responses = [503, 503, 200]
        idx = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            status = responses[idx["n"]]
            idx["n"] += 1
            if status == 200:
                closes = [100 + i * 0.5 for i in range(60)]
                return httpx.Response(200, json=self._klines_for(closes))
            return httpx.Response(status, text="Service Unavailable")

        bridge = self._make_bridge(handler)
        r = bridge.trade_signal("BTCUSDT", "1d")
        assert r["status"] == "ok"
        assert r["attempts"] == 3
        assert idx["n"] == 3

    def test_no_retry_on_4xx(self):
        """400 → NOT retried. Exactly one HTTP call."""
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            return httpx.Response(400, text="Bad Request")

        bridge = self._make_bridge(handler)
        r = bridge.trade_signal("BTCUSDT")
        assert r["status"] == "error"
        assert "400" in r["error"]
        assert calls["n"] == 1

    def test_exhausted_retries_returns_error(self):
        """All 503s → after 1+max(2)=3 attempts, returns last 503; attempts=3."""
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            return httpx.Response(503, text="Service Unavailable")

        bridge = self._make_bridge(handler)
        r = bridge.trade_signal("BTCUSDT")
        assert r["status"] == "error"
        assert "503" in r["error"]
        assert r["attempts"] == 3
        assert calls["n"] == 3

    def test_429_is_retried(self):
        """429, 200 → retried; attempts=2."""
        responses = [429, 200]
        idx = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            status = responses[idx["n"]]
            idx["n"] += 1
            if status == 200:
                closes = [100 + i * 0.5 for i in range(60)]
                return httpx.Response(200, json=self._klines_for(closes))
            return httpx.Response(status, text="rate limit")

        bridge = self._make_bridge(handler)
        r = bridge.trade_signal("BTCUSDT", "1d")
        assert r["status"] == "ok"
        assert r["attempts"] == 2

    def test_compute_backoff_formula(self):
        """Exponential with ±20% jitter; attempt 1 = base; attempt N = base * 2^(N-1)."""
        # Attempt 1, base=1.0 → range [0.8, 1.2)
        samples = [UtilityBridge._compute_backoff(1, base=1.0) for _ in range(50)]
        assert all(0.79 <= s <= 1.21 for s in samples), f"out of bounds: {samples[:5]}"
        # Attempt 3, base=1.0 → range [3.2, 4.8). Use loose bounds (jitter spreads wide).
        for _ in range(20):
            d = UtilityBridge._compute_backoff(3, base=1.0)
            assert 3.0 <= d <= 5.0, f"got {d}"

    def test_max_retries_configurable_via_env(self, monkeypatch):
        """HTTP_MAX_RETRIES=0 → 1 attempt only."""
        monkeypatch.setenv("HTTP_RETRY_DELAY", "0")
        monkeypatch.setenv("HTTP_MAX_RETRIES", "0")
        bridge = UtilityBridge()
        assert bridge._max_retries == 0

        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            return httpx.Response(503, text="503")

        bridge._retry_base_delay = 0.0
        bridge.http = httpx.Client(transport=httpx.MockTransport(handler), timeout=15.0)
        r = bridge.trade_signal("BTCUSDT")
        assert calls["n"] == 1
        assert r["attempts"] == 1

    def test_weather_alert_records_retry_attempts(self):
        """weather_alert records retry_attempts per city and max_retries_config."""
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200, json={
                    "current": {
                        "temperature_2m": 20.0,
                        "wind_speed_10m": 65.0,
                        "precipitation": 0.0,
                    }
                },
            )

        bridge = self._make_bridge(handler)
        r = bridge.weather_alert(["Sumy", "Lviv"])
        assert r["status"] == "ok"
        assert r["cities_checked"] == 2
        assert r["retry_attempts"]["Sumy"] == 1
        assert r["retry_attempts"]["Lviv"] == 1
        assert r["max_retries_config"] == 2
