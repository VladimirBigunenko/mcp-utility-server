"""
MCP Utility Server — FastMCP entrypoint.

Provides 10 utility tools:
- file_convert   MD/HTML/CSV/JSON conversion
- page_monitor   URL diff + change notifications
- telegram_poll  Send Telegram polls (vote)
- trade_signal   Binance OHLCV → RSI/MA cross → BUY/SELL/HOLD
- backtest_report Freqtrade backtest results → markdown digest
- word_of_day    German word (A1/A2) with translations/examples
- weather_alert  Threshold-based alerts for configured cities
- antimatter_scan PET-scanner for trading logs (trades/errors/signals)
- soc_lang_card  Daily language card: German word + SOC term (EN/DE/RU)
- mcp_stats      Retry/backoff observability snapshot

Transport:
    uv run server.py                          # stdio
    uv run server.py --transport sse          # SSE
"""

from __future__ import annotations

import argparse
import json
import logging
import os

from mcp.server.fastmcp import FastMCP

from bridge import UtilityBridge

logging.basicConfig(level=os.getenv("MCP_LOG", "INFO"))
logger = logging.getLogger("mcp-utility")

mcp = FastMCP("mcp-utility")

# ── Lazy singleton ───────────────────────────────────────────────────────

_bridge: UtilityBridge | None = None


def _get_bridge() -> UtilityBridge:
    global _bridge
    if _bridge is None:
        _bridge = UtilityBridge()
    return _bridge


# ── MCP Tools ────────────────────────────────────────────────────────────


@mcp.tool()
def file_convert(path: str, fmt: str) -> str:
    """# Convert between MD/HTML/CSV/JSON/Text formats.

    Supported:
        md  -> html | txt | json
        html-> md
        csv -> json | md_table
        json-> csv | md_table | pretty
        txt -> md

    Returns dict: {status, output_path, output_format, preview, error?}
    """
    return json.dumps(_get_bridge().file_convert(path, fmt))


@mcp.tool()
def page_monitor(url: str, selector: str = "", chat_id: str = "") -> str:
    """# Check URL for changes; persist hash; notify Telegram on change.

    State stored in ~/.hermes/monitors/<sha256(url)[:16]>.json.
    Returns dict: {status, url, hash, is_first_check, changed, diff_summary, sent_to_telegram, error?}
    """
    return json.dumps(_get_bridge().page_monitor(url, selector, chat_id))


@mcp.tool()
def telegram_poll(
    question: str,
    options: list[str],
    chat_id: str = "",
    is_anonymous: bool = True,
) -> str:
    """# Send a Telegram Poll to configured/default chat.

    Returns dict: {status, message_id, poll_id, chat_id, question, error?}
    """
    return json.dumps(_get_bridge().telegram_poll(question, options, chat_id, is_anonymous))


@mcp.tool()
def trade_signal(symbol: str = "BTCUSDT", interval: str = "1d") -> str:
    """# Binance OHLCV → RSI(14) + SMA20/SMA50 cross → BUY/SELL/HOLD.

    symbol examples: BTCUSDT, ETHUSDT, SOLUSDT
    interval: 1h | 4h | 1d | 1w
    Returns dict: {status, symbol, interval, price, rsi, ma_fast, ma_slow, ma_signal, signal, error?}
    """
    return json.dumps(_get_bridge().trade_signal(symbol, interval))


@mcp.tool()
def backtest_report(file_path: str, top_n: int = 10) -> str:
    """# Parse Freqtrade backtest-result JSON → markdown digest.

    Returns dict: {status, strategy, timeframe, trades_total, profit_pct,
                   winrate_pct, avg_profit_pct, top_trades_md, hourly_md, error?}
    """
    return json.dumps(_get_bridge().backtest_report(file_path, top_n))


@mcp.tool()
def word_of_day(level: str = "A1") -> str:
    """# German word of the day with translations + IPA + examples.

    level: A1 | A2
    Selection is deterministic (hash of date+level) — same word all day.
    Returns dict: {status, word, level, pos, translations, examples, pronunciation_url, fetched_at}
    """
    return json.dumps(_get_bridge().word_of_day(level))


@mcp.tool()
def soc_lang_card(level: str = "A1", focus: str = "") -> str:
    """# Daily language card: German word (A1/A2) + SOC term (EN/DE/RU).

    level: A1 | A2
    focus: optional context filter: 'SOC Fundamentals' | 'Detect' | 'Triage' |
           'Correlate' | 'Respond' | 'Visualize' | 'Notify' | 'Interview'
    Selection is deterministic (hash of date) — same card all day.
    Returns dict: {status, selected_for_date, german_word, soc_term, fetched_at}
    """
    return json.dumps(_get_bridge().soc_lang_card(level, focus))


@mcp.tool()
def weather_alert(
    cities: list[str] | None = None,
    temp_change_threshold: float = 5.0,
    wind_threshold_kmh: float = 40.0,
    rain_threshold_mmh: float = 10.0,
) -> str:
    """# Check weather for cities; return alerts when thresholds exceeded.

    Default cities: Sumy, Lviv, Budapest, Vienna.
    Open-Meteo (no API key required).
    Returns dict: {status, cities_checked, alerts:[{city,condition,value,threshold,severity}], errors}
    """
    if cities is None or not cities:
        cities = ["Sumy", "Lviv", "Budapest", "Vienna"]
    return json.dumps(
        _get_bridge().weather_alert(
            list(cities), temp_change_threshold, wind_threshold_kmh, rain_threshold_mmh
        )
    )


@mcp.tool()
def antimatter_scan(logs_path: str, max_errors: int = 5) -> str:
    """# Scan Freqtrade logs for trades / errors / signals.

    logs_path: file path (e.g. /tmp/freqtrade.log) OR "docker:container_name"
    Returns dict: {status, source, lines_scanned, trades_count, buy_count, sell_count,
                   errors_count, signals_count, recent_errors, recent_signals, score, error?}
    """
    return json.dumps(_get_bridge().antimatter_scan(logs_path, max_errors))


@mcp.tool()
def mcp_stats() -> str:
    """observability — Snapshot of in-memory retry counter per tool.

    Returns dict: {status, stats:{tool: {retries, events, last_status, last_error, last_at}},
                   total_retries, total_events, stats_path, snapshot_at}
    Same data is also persisted to the stats JSON file for cross-process visibility.
    """
    return json.dumps(_get_bridge().hermes_mcp_stats())


# ── Entrypoint ───────────────────────────────────────────────────────────


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Hermes-MCP Server")
    parser.add_argument(
        "--transport",
        default=os.getenv("MCP_TRANSPORT", "stdio"),
        choices=["stdio", "sse"],
        help="Transport (default: stdio)",
    )
    args = parser.parse_args()
    logger.info("Starting MCP Utility Server (transport=%s)", args.transport)
    mcp.run(transport=args.transport)
