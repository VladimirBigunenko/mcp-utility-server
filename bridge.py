"""
UtilityBridge — implementation of 9 utility tools.

All methods return dict (serialised to JSON by server.py).
Common return shape:
    {"status": "ok"|"error", ..., "error": "<message>" (only on error)}
"""

from __future__ import annotations

import csv as csv_mod
import datetime as dt
import hashlib
import html as html_mod
import io
import json
import logging
import os
import random
import re
import subprocess
import time
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import httpx

logger = logging.getLogger("hermes-mcp")

# ── Retry/backoff constants ─────────────────────────────────────────────────────

RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
DEFAULT_MAX_RETRIES = 2        # means 1 initial + 2 retries = 3 attempts max
DEFAULT_RETRY_BASE_DELAY = 1.0  # seconds; doubles each attempt with ±20% jitter

# ── Constants ────────────────────────────────────────────────────────────

UTILITY_STATE_DIR = Path(os.getenv("UTILITY_STATE_DIR", Path.home() / ".mcp-utility" / "state"))
UTILITY_STATE_DIR.mkdir(parents=True, exist_ok=True)

HTTP_TIMEOUT = 15.0
TELEGRAM_API = "https://api.telegram.org/bot{token}/{method}"

# City coords for weather_alert (#1110)
CITY_COORDS: dict[str, tuple[float, float, str]] = {
    "Sumy":     (50.9077, 34.7981, "UA"),
    "Lviv":     (49.8397, 24.0297, "UA"),
    "Budapest": (47.4979, 19.0402, "HU"),
    "Vienna":   (48.2082, 16.3738, "AT"),
    "Kyiv":     (50.4501, 30.5234, "UA"),
}

# German word of the day — curated list (#1109)
GERMAN_WORDS_A1: list[dict[str, str]] = [
    {"word": "Haus",      "pos": "noun",   "article": "das", "ua": "дім",     "en": "house",  "ipa": "haʊs", "example_de": "Das Haus ist groß.",       "example_en": "The house is big."},
    {"word": "Buch",      "pos": "noun",   "article": "das", "ua": "книга",   "en": "book",   "ipa": "buːx", "example_de": "Ich lese ein Buch.",        "example_en": "I am reading a book."},
    {"word": "Wasser",    "pos": "noun",   "article": "das", "ua": "вода",    "en": "water",  "ipa": "ˈvasɐ", "example_de": "Das Wasser ist kalt.",    "example_en": "The water is cold."},
    {"word": "Auto",      "pos": "noun",   "article": "das", "ua": "авто",  "en": "car",    "ipa": "ˈaʊto", "example_de": "Das Auto ist rot.",        "example_en": "The car is red."},
    {"word": "Apfel",     "pos": "noun",   "article": "der", "ua": "яблуко", "en": "apple",  "ipa": "ˈapfl̩", "example_de": "Der Apfel ist süß.",       "example_en": "The apple is sweet."},
    {"word": "Bruder",    "pos": "noun",   "article": "der", "ua": "брат",  "en": "brother","ipa": "ˈbʁuːdɐ", "example_de": "Mein Bruder ist 20.",    "example_en": "My brother is 20."},
    {"word": "Mutter",   "pos": "noun",   "article": "die", "ua": "мати",   "en": "mother", "ipa": "ˈmʊtɐ", "example_de": "Meine Mutter kocht.",    "example_en": "My mother cooks."},
    {"word": "Schule",   "pos": "noun",   "article": "die", "ua": "школа",  "en": "school", "ipa": "ˈʃuːlə", "example_de": "Die Schule beginnt um 8.", "example_en": "School starts at 8."},
    {"word": "gehen",    "pos": "verb",   "article": "",    "ua": "йти",    "en": "to go",  "ipa": "ˈɡeːən", "example_de": "Ich gehe zur Schule.",    "example_en": "I go to school."},
    {"word": "essen",    "pos": "verb",   "article": "",    "ua": "їсти",   "en": "to eat", "ipa": "ˈɛsn̩", "example_de": "Wir essen Brot.",       "example_en": "We eat bread."},
    {"word": "trinken",  "pos": "verb",   "article": "",    "ua": "пити",   "en": "to drink","ipa":"ˈtʁɪŋkn̩","example_de": "Ich trinke Kaffee.",    "example_en": "I drink coffee."},
    {"word": "schlafen", "pos": "verb",   "article": "",    "ua": "спати",  "en": "to sleep","ipa":"ˈʃlaːfn̩", "example_de": "Er schläft 8 Stunden.","example_en": "He sleeps 8 hours."},
    {"word": "freundlich","pos": "adj",   "article": "",    "ua": "добрий", "en": "friendly","ipa":"ˈfʁɔʏntlɪç","example_de": "Sie ist freundlich.","example_en": "She is friendly."},
    {"word": "groß",     "pos": "adj",    "article": "",    "ua": "великий","en": "big",    "ipa": "ɡʁoːs","example_de": "Berlin ist groß.",       "example_en": "Berlin is big."},
    {"word": "klein",    "pos": "adj",    "article": "",    "ua": "малий",  "en": "small",  "ipa": "klaɪ̯n","example_de": "Mein Hund ist klein.",   "example_en": "My dog is small."},
    {"word": "heute",    "pos": "adv",    "article": "",    "ua": "сьогодні","en":"today",  "ipa": "ˈhɔʏ̯tə","example_de": "Heute ist Montag.",      "example_en": "Today is Monday."},
    {"word": "morgen",   "pos": "adv",    "article": "",    "ua": "завтра", "en": "tomorrow","ipa": "ˈmɔʁɡn̩","example_de": "Morgen komme ich.","example_en": "Tomorrow I'll come."},
    {"word": "ja",       "pos": "particle","article":"",    "ua": "так",    "en": "yes",    "ipa": "jaː", "example_de": "Ja, bitte.",                 "example_en": "Yes, please."},
    {"word": "nein",     "pos": "particle","article":"",    "ua": "ні",     "en": "no",     "ipa": "naɪ̯n","example_de": "Nein, danke.",               "example_en": "No, thanks."},
    {"word": "bitte",    "pos": "particle","article":"",    "ua": "будь ласка","en":"please","ipa": "ˈbɪtə","example_de": "Bitte, hilf mir.",        "example_en": "Please, help me."},
    {"word": "Tag",      "pos": "noun",   "article": "der", "ua": "день",   "en": "day",    "ipa": "taːk","example_de": "Der Tag ist lang.",        "example_en": "The day is long."},
    {"word": "Nacht",    "pos": "noun",   "article": "die", "ua": "ніч",    "en": "night",  "ipa": "naxt","example_de": "Die Nacht ist kalt.",      "example_en": "The night is cold."},
    {"word": "Stadt",    "pos": "noun",   "article": "die", "ua": "місто",  "en": "city",   "ipa": "ʃtat","example_de": "Die Stadt ist schön.",     "example_en": "The city is beautiful."},
    {"word": "Land",     "pos": "noun",   "article": "das", "ua": "країна", "en": "country","ipa": "lant","example_de": "Mein Land ist die Ukraine.","example_en": "My country is Ukraine."},
    {"word": "Sprache",  "pos": "noun",   "article": "die", "ua": "мова",   "en": "language","ipa": "ˈʃpʁaːxə","example_de": "Ich lerne die Sprache.","example_en": "I am learning the language."},
    {"word": "Freund",   "pos": "noun",   "article": "der", "ua": "друг",   "en": "friend", "ipa": "fʁɔʏ̯nt","example_de": "Mein Freund heißt Tom.","example_en": "My friend is called Tom."},
    {"word": "Liebe",    "pos": "noun",   "article": "die", "ua": "любов",  "en": "love",   "ipa": "ˈliːbə","example_de": "Die Liebe ist schön.",   "example_en": "Love is beautiful."},
    {"word": "Glück",    "pos": "noun",   "article": "das", "ua": "щастя",  "en": "luck/happiness","ipa":"ɡlʏk","example_de": "Viel Glück!",            "example_en": "Good luck!"},
    {"word": "Zeit",     "pos": "noun",   "article": "die", "ua": "час",    "en": "time",   "ipa": "tsaɪ̯t","example_de": "Ich habe keine Zeit.",  "example_en": "I have no time."},
    {"word": "Geld",     "pos": "noun",   "article": "das", "ua": "гроші",  "en": "money",  "ipa": "ɡɛlt","example_de": "Geld ist nicht alles.",   "example_en": "Money isn't everything."},
]

GERMAN_WORDS_A2: list[dict[str, str]] = [
    {"word": "Erinnerung","pos": "noun", "article":"die","ua":"спогад","en":"memory","ipa":"ɛɐ̯ˈʁɪnɐʁʊŋ","example_de":"Das ist eine schöne Erinnerung.","example_en":"That's a nice memory."},
    {"word": "Erfahrung","pos": "noun",  "article":"die","ua":"досвід","en":"experience","ipa":"ɛɐ̯ˈfaːʁʊŋ","example_de":"Ich habe viel Erfahrung.","example_en":"I have a lot of experience."},
    {"word": "Verantwortung","pos":"noun","article":"die","ua":"відповідальність","en":"responsibility","ipa":"fɛɐ̯ˈantvɔʁtʊŋ","example_de":"Das ist meine Verantwortung.","example_en":"That is my responsibility."},
    {"word": "Gesellschaft","pos":"noun","article":"die","ua":"суспільство","en":"society","ipa":"ɡəˈzɛlʃaft","example_de":"Die Gesellschaft verändert sich.","example_en":"Society is changing."},
    {"word": "Gesundheit","pos":"noun","article":"die","ua":"здоров'я","en":"health","ipa":"ɡəˈzʊnthaɪ̯t","example_de":"Gesundheit ist wichtig.","example_en":"Health is important."},
    {"word": "benutzen","pos":"verb","article":"","ua":"використовувати","en":"to use","ipa":"bəˈnʊtsn̩","example_de":"Ich benutze das jeden Tag.","example_en":"I use it every day."},
    {"word": "erklären","pos":"verb","article":"","ua":"пояснювати","en":"to explain","ipa":"ɛɐ̯ˈklɛːʁən","example_de":"Kannst du das erklären?","example_en":"Can you explain that?"},
    {"word": "entwickeln","pos":"verb","article":"","ua":"розвивати","en":"to develop","ipa":"ɛntˈvɪkl̩n","example_de":"Wir entwickeln neue Ideen.","example_en":"We develop new ideas."},
    {"word": "verbessern","pos":"verb","article":"","ua":"покращувати","en":"to improve","ipa":"fɛɐ̯ˈbɛsɐn","example_de":"Ich will mein Deutsch verbessern.","example_en":"I want to improve my German."},
    {"word": "beschreiben","pos":"verb","article":"","ua":"описати","en":"to describe","ipa":"bəˈʃʁaɪ̯bn̩","example_de":"Beschreibe das Bild.","example_en":"Describe the picture."},
    {"word": "erfolgreich","pos":"adj","article":"","ua":"успішний","en":"successful","ipa":"ɛɐ̯ˈfoːlɡʁaɪ̯ç","example_de":"Er ist sehr erfolgreich.","example_en":"He is very successful."},
    {"word": "unabhängig","pos":"adj","article":"","ua":"незалежний","en":"independent","ipa":"ˈʊnʔaphɛŋɪç","example_de":"Sie ist unabhängig.","example_en":"She is independent."},
    {"word": "verantwortlich","pos":"adj","article":"","ua":"відповідальний","en":"responsible","ipa":"fɛɐ̯ˈantvɔʁtlɪç","example_de":"Er ist verantwortlich.","example_en":"He is responsible."},
    {"word": "wahrscheinlich","pos":"adj","article":"","ua":"ймовірний","en":"probable","ipa":"ˈvaːʁʃaɪ̯nlɪç","example_de":"Das ist wahrscheinlich.","example_en":"That is probable."},
    {"word": "Einfluss","pos":"noun","article":"der","ua":"вплив","en":"influence","ipa":"ˈaɪ̯nflʊs","example_de":"Das hat großen Einfluss.","example_en":"That has great influence."},
    {"word": "Entwicklung","pos":"noun","article":"die","ua":"розвиток","en":"development","ipa":"ɛntˈvɪklʊŋ","example_de":"Die Entwicklung ist positiv.","example_en":"The development is positive."},
    {"word": "Forschung","pos":"noun","article":"die","ua":"дослідження","en":"research","ipa":"ˈfɔʁʃʊŋ","example_de":"Forschung ist wichtig.","example_en":"Research is important."},
    {"word": "Zusammenarbeit","pos":"noun","article":"die","ua":"співпраця","en":"cooperation","ipa":"tsuˈzamənʔaʁbaɪ̯t","example_de":"Zusammenarbeit ist der Schlüssel.","example_en":"Cooperation is the key."},
    {"word": "Gelegenheit","pos":"noun","article":"die","ua":"нагода","en":"opportunity","ipa":"ɡəˈleːɡn̩haɪ̯t","example_de":"Das ist eine gute Gelegenheit.","example_en":"This is a good opportunity."},
    {"word": "Herausforderung","pos":"noun","article":"die","ua":"виклик","en":"challenge","ipa":"hɛˈʁaʊsfɔʁdɐʁʊŋ","example_de":"Das ist eine Herausforderung.","example_en":"That is a challenge."},
]


# ── SOC Glossary (EN/DE/RU) for daily language cards ────────────────

SOC_GLOSSARY: list[dict[str, str]] = [
    {"en": "Security Operations Center (SOC)", "de": "das Sicherheitsoperationszentrum", "ru": "центр мониторинга безопасности", "context": "SOC Fundamentals"},
    {"en": "SOC Analyst L1/L2/L3", "de": "der SOC-Analyst", "ru": "аналитик 1/2/3 уровня", "context": "SOC Fundamentals"},
    {"en": "Alert", "de": "der Alarm", "ru": "алерт", "context": "Detect"},
    {"en": "Incident", "de": "der Sicherheitsvorfall", "ru": "инцидент", "context": "Correlate"},
    {"en": "Severity", "de": "der Schweregrad", "ru": "серьёзность", "context": "Triage"},
    {"en": "Escalation", "de": "die Eskalation", "ru": "эскалация", "context": "Triage"},
    {"en": "Indicator of Compromise (IoC)", "de": "der Kompromittierungsindikator", "ru": "индикатор компрометации", "context": "Triage"},
    {"en": "Threat", "de": "die Bedrohung", "ru": "угроза", "context": "SOC Fundamentals"},
    {"en": "Threat Intelligence", "de": "die Bedrohungsinformationen", "ru": "разведка угроз", "context": "SOC Fundamentals"},
    {"en": "Threat Hunting", "de": "die Bedrohungssuche", "ru": "охота за угрозами", "context": "SOC Fundamentals"},
    {"en": "Vulnerability", "de": "die Schwachstelle", "ru": "уязвимость", "context": "SOC Fundamentals"},
    {"en": "Exploit", "de": "der Exploit", "ru": "эксплойт", "context": "Detect"},
    {"en": "Malware", "de": "die Schadsoftware", "ru": "вредоносное ПО", "context": "SOC Fundamentals"},
    {"en": "Ransomware", "de": "die Ransomware", "ru": "программа-вымогатель", "context": "SOC Fundamentals"},
    {"en": "SIEM", "de": "das SIEM", "ru": "SIEM", "context": "SOC Fundamentals"},
    {"en": "SOAR", "de": "das SOAR", "ru": "SOAR", "context": "SOC Fundamentals"},
    {"en": "Firewall", "de": "die Firewall", "ru": "межсетевой экран", "context": "SOC Fundamentals"},
    {"en": "Endpoint", "de": "der Endpunkt", "ru": "конечная точка", "context": "SOC Fundamentals"},
    {"en": "Authentication", "de": "die Authentifizierung", "ru": "аутентификация", "context": "SOC Fundamentals"},
    {"en": "Multi-Factor Authentication (MFA)", "de": "die Mehrfaktorauthentifizierung", "ru": "многофакторная аутентификация", "context": "SOC Fundamentals"},
    {"en": "Brute Force", "de": "die Brute-Force-Attacke", "ru": "подбор пароля", "context": "Detect"},
    {"en": "SQL Injection", "de": "die SQL-Injektion", "ru": "SQL-инъекция", "context": "Detect"},
    {"en": "Cross-Site Scripting (XSS)", "de": "das Cross-Site-Scripting", "ru": "межсайтовый скриптинг", "context": "Detect"},
    {"en": "Port Scan", "de": "der Portscan", "ru": "сканирование портов", "context": "Detect"},
    {"en": "Phishing", "de": "das Phishing", "ru": "фишинг", "context": "Detect"},
    {"en": "False Positive", "de": "der Fehlalarm", "ru": "ложное срабатывание", "context": "Triage"},
    {"en": "Playbook", "de": "das Playbook / das Handbuch", "ru": "плейбук", "context": "Respond"},
    {"en": "Mitigation", "de": "die Schadensbegrenzung", "ru": "смягчение", "context": "Respond"},
    {"en": "Containment", "de": "die Eindämmung", "ru": "сдерживание", "context": "Respond"},
    {"en": "Eradication", "de": "die Beseitigung", "ru": "устранение", "context": "Respond"},
    {"en": "Recovery", "de": "die Wiederherstellung", "ru": "восстановление", "context": "Respond"},
    {"en": "Dashboard", "de": "das Dashboard", "ru": "дашборд", "context": "Visualize"},
    {"en": "Report", "de": "der Bericht", "ru": "отчёт", "context": "Visualize"},
    {"en": "Notification", "de": "die Benachrichtigung", "ru": "уведомление", "context": "Notify"},
    {"en": "Monitoring", "de": "die Überwachung / das Monitoring", "ru": "мониторинг", "context": "SOC Fundamentals"},
    {"en": "Documentation", "de": "die Dokumentation", "ru": "документирование", "context": "SOC Fundamentals"},
    {"en": "Shift / Night shift", "de": "die Schicht / die Nachtschicht", "ru": "смена / ночная смена", "context": "SOC Fundamentals"},
    {"en": "Criminal record extract", "de": "der Strafregisterauszug", "ru": "справка о несудимости", "context": "Interview"},
    {"en": "Collective agreement", "de": "der Kollektivvertrag", "ru": "коллективный договор", "context": "Interview"},
    {"en": "Full-time / Part-time", "de": "die Vollzeit / die Teilzeit", "ru": "полная / частичная занятость", "context": "Interview"},
]


# ── UtilityBridge class ───────────────────────────────────────────────────


class UtilityBridge:
    """9-tool bridge. Lazy, stateless across calls except for monitor state."""

    def __init__(self) -> None:
        self.telegram_token = os.getenv("TELEGRAM_BOT_TOKEN", "")
        self.telegram_chat_id = os.getenv("TELEGRAM_CHAT_ID", "")
        self.http = httpx.Client(timeout=HTTP_TIMEOUT, follow_redirects=True)
        # Retry config (tunable via env; safe integers)
        self._max_retries = max(0, int(os.getenv("HTTP_MAX_RETRIES", str(DEFAULT_MAX_RETRIES))))
        self._retry_base_delay = max(0.0, float(os.getenv("HTTP_RETRY_DELAY", str(DEFAULT_RETRY_BASE_DELAY))))
        # Retry observability: in-memory counter per tool
        # Persisted to a JSON file for cross-process visibility.
        self._retry_stats: dict[str, dict[str, Any]] = {}
        self._stats_path = Path(os.getenv("MCP_STATS_PATH", "/tmp/mcp_utility_stats.json"))
        logger.info(
            "UtilityBridge initialised (max_retries=%d, retry_delay=%.2fs, stats_path=%s)",
            self._max_retries, self._retry_base_delay, self._stats_path,
        )

    # ── Retry/backoff helper ────────────────────────────────────────────────

    def _get_with_retry(
        self,
        url: str,
        params: dict | None = None,
        headers: dict | None = None,
        tool_name: str = "unknown",
    ) -> tuple[Any, int]:
        """GET with exponential backoff on transient 5xx/429 + network errors.

        Returns (response, attempts). attempts >= 1.
        If all retries exhausted on retriable error, returns last response on the
        caller's normal status-code branch; on non-retriable Exception, re-raises.

        Observability:
        - Each retry logs WARNING with tool/url/attempt/status/backoff
        - On terminal state (final success-after-retries, exhausted-retries, or
          exhausted-network-error), increments self._retry_stats[tool_name] and
          persists the dict to the stats JSON file for cross-process visibility.
        - Successful first-attempt calls do NOT bump the counter (zero retries).
        """
        attempts = 0
        r: Any = None
        last_status: int | None = None
        last_exc: str | None = None
        while attempts <= self._max_retries:
            attempts += 1
            try:
                r = self.http.get(url, params=params, headers=headers)
            except (httpx.TimeoutException, httpx.ConnectError, httpx.RemoteProtocolError) as exc:
                last_exc = type(exc).__name__
                if attempts > self._max_retries:
                    self._record_retry(tool_name, attempts - 1, last_status, exc_type=last_exc)
                    raise
                delay = self._compute_backoff(attempts, self._retry_base_delay)
                logger.warning(
                    "hermes_mcp retry: tool=%s url=%s attempt=%d/%d error=%s backoff=%.2fs",
                    tool_name, url[:60], attempts, self._max_retries + 1, last_exc, delay,
                )
                time.sleep(delay)
                continue
            last_status = r.status_code
            if r.status_code not in RETRYABLE_STATUS_CODES:
                if attempts > 1:
                    # Successful retry after earlier failures — record for diagnostics
                    self._record_retry(tool_name, attempts - 1, last_status)
                return r, attempts
            if attempts > self._max_retries:
                self._record_retry(tool_name, attempts - 1, last_status)
                return r, attempts
            delay = self._compute_backoff(attempts, self._retry_base_delay)
            logger.warning(
                "hermes_mcp retry: tool=%s url=%s attempt=%d/%d status=%d backoff=%.2fs",
                tool_name, url[:60], attempts, self._max_retries + 1, r.status_code, delay,
            )
            time.sleep(delay)
        return r, attempts

    @staticmethod
    def _compute_backoff(attempt: int, base: float = 1.0) -> float:
        """Exponential backoff with ±20% jitter. attempt=1 → base seconds."""
        delay = base * (2 ** (attempt - 1))
        jitter = delay * 0.2 * (random.random() * 2 - 1)
        return max(0.0, delay + jitter)

    # ── Retry observability ─────────────────────────────────────────────

    def _record_retry(
        self,
        tool_name: str,
        retries: int,
        last_status: int | None,
        exc_type: str | None = None,
    ) -> None:
        """Update in-memory counter and persist to /tmp file.

        Called only on RETRY events (not on clean first-attempt success).
        """
        if retries <= 0:
            return  # nothing to record
        bucket = self._retry_stats.setdefault(tool_name, {
            "retries": 0,
            "events": 0,
            "last_status": None,
            "last_error": None,
            "last_at": None,
        })
        bucket["retries"] += retries
        bucket["events"] += 1
        bucket["last_status"] = last_status
        bucket["last_error"] = exc_type
        bucket["last_at"] = dt.datetime.utcnow().isoformat() + "Z"
        self._persist_stats()

    def _persist_stats(self) -> None:
        """Atomic write of _retry_stats to JSON file (tmpfs typically)."""
        try:
            tmp = self._stats_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps({
                "stats": self._retry_stats,
                "updated_at": dt.datetime.utcnow().isoformat() + "Z",
                "total_retries": sum(b.get("retries", 0) for b in self._retry_stats.values()),
                "total_events": sum(b.get("events", 0) for b in self._retry_stats.values()),
            }, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self._stats_path)
        except OSError as exc:
            logger.debug("hermes_mcp stats persist failed: %s", exc)

    def hermes_mcp_stats(self) -> dict[str, Any]:
        """Return current in-memory retry stats snapshot.

        Exposed as MCP tool `hermes_mcp_stats` so the counter is also visible
        to agents (in addition to the JSON file for shell commands).
        """
        return {
            "status": "ok",
            "stats": self._retry_stats,
            "total_retries": sum(b.get("retries", 0) for b in self._retry_stats.values()),
            "total_events": sum(b.get("events", 0) for b in self._retry_stats.values()),
            "stats_path": str(self._stats_path),
            "snapshot_at": dt.datetime.utcnow().isoformat() + "Z",
        }

    # ── file_convert ───────────────────────────────────────────────

    def file_convert(self, path: str, fmt: str) -> dict[str, Any]:
        try:
            sandbox_str = os.getenv("FILE_SANDBOX", "").strip()
            if sandbox_str:
                sandbox = Path(sandbox_str).resolve()
                sandbox.mkdir(parents=True, exist_ok=True)
                src_abs = Path(path).resolve()
                try:
                    src_abs.relative_to(sandbox)
                except ValueError:
                    return {
                        "status": "error",
                        "error": f"path outside sandbox: {path} not under {sandbox}",
                        "hint": "set FILE_SANDBOX to allow this dir, or unset it to disable sandbox",
                    }
                src = src_abs
            else:
                src = Path(path)
            if not src.exists():
                return {"status": "error", "error": f"file not found: {path}"}
            content = src.read_text(encoding="utf-8", errors="replace")
            stem = src.stem
            ext_map = {
                "md_to_html":      (".html", self._md_to_html,   None),
                "md_to_txt":       (".txt",  self._md_to_txt,    None),
                "md_to_json":      (".json", self._md_to_json,   None),
                "html_to_md":      (".md",   self._html_to_md,   None),
                "csv_to_json":     (".json", self._csv_to_json,  None),
                "csv_to_md_table": (".md",   self._csv_to_md,    None),
                "json_to_csv":     (".csv",  self._json_to_csv,  None),
                "json_to_md_table":(".md",   self._json_to_md,   None),
                "json_pretty":     (".json", self._json_pretty,  None),
                "txt_to_md":       (".md",   self._txt_to_md,    None),
            }
            key = fmt.strip().lower()
            if key not in ext_map:
                return {
                    "status": "error",
                    "error": f"unsupported fmt: {fmt}",
                    "supported": list(ext_map.keys()),
                }
            out_ext, converter, _ = ext_map[key]
            payload = converter(content)
            out_path = src.parent / f"{stem}_converted{out_ext}"
            out_path.write_text(payload, encoding="utf-8")
            return {
                "status": "ok",
                "output_path": str(out_path),
                "output_format": key,
                "preview": payload[:400] if isinstance(payload, str) else str(payload)[:400],
            }
        except Exception as exc:  # noqa: BLE001
            return {"status": "error", "error": f"{type(exc).__name__}: {exc}"}

    # MD pipeline uses a tiny stdlib-only renderer
    def _md_to_html(self, text: str) -> str:
        lines = []
        for ln in text.splitlines():
            if ln.startswith("# "):
                lines.append(f"<h1>{self._esc(ln[2:])}</h1>")
            elif ln.startswith("## "):
                lines.append(f"<h2>{self._esc(ln[3:])}</h2>")
            elif ln.startswith("### "):
                lines.append(f"<h3>{self._esc(ln[4:])}</h3>")
            elif ln.strip().startswith("- "):
                lines.append(f"<li>{self._esc(ln.strip()[2:])}</li>")
            elif not ln.strip():
                lines.append("</ul><ul>" if lines and lines[-1].endswith("</li>") else "<br/>")
            else:
                lines.append(f"<p>{self._esc(ln)}</p>")
        body = "\n".join(lines)
        return f"<!DOCTYPE html>\n<html><head><meta charset='utf-8'><title>Converted</title></head>\n<body><ul>{body}</ul></body></html>"

    @staticmethod
    def _esc(s: str) -> str:
        return html_mod.escape(s).replace("\n", "<br/>")

    def _md_to_txt(self, text: str) -> str:
        return re.sub(r"^[#*\->\s]+", "", text, flags=re.M)

    def _md_to_json(self, text: str) -> str:
        out = []
        for ln in text.splitlines():
            ln = ln.strip()
            if not ln:
                continue
            if ln.startswith("# "):
                out.append({"type": "h1", "text": ln[2:]})
            elif ln.startswith("## "):
                out.append({"type": "h2", "text": ln[3:]})
            elif ln.startswith("- "):
                out.append({"type": "li", "text": ln[2:]})
            else:
                out.append({"type": "p", "text": ln})
        return json.dumps(out, ensure_ascii=False, indent=2)

    def _html_to_md(self, text: str) -> str:
        # Strip tags; preserve paragraphs as blank lines
        class _Strip(HTMLParser):
            def __init__(self) -> None:
                super().__init__()
                self.buf: list[str] = []
                self.skip = 0

            def handle_starttag(self, tag, attrs):
                if tag in ("script", "style"):
                    self.skip += 1
                if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
                    level = int(tag[1])
                    self.buf.append("\n" + "#" * level + " ")
                if tag == "li":
                    self.buf.append("\n- ")
                if tag == "p":
                    self.buf.append("\n")

            def handle_endtag(self, tag):
                if tag in ("script", "style") and self.skip > 0:
                    self.skip -= 1
                if tag in ("p", "li", "h1", "h2", "h3", "h4", "h5", "h6"):
                    self.buf.append("\n")

            def handle_data(self, data):
                if self.skip == 0:
                    self.buf.append(data)

        p = _Strip()
        p.feed(text)
        return re.sub(r"\n{3,}", "\n\n", "".join(p.buf)).strip()

    def _csv_to_json(self, text: str) -> str:
        reader = csv_mod.DictReader(io.StringIO(text))
        rows = [dict(r) for r in reader]
        return json.dumps(rows, ensure_ascii=False, indent=2)

    def _csv_to_md(self, text: str) -> str:
        rows = list(csv_mod.reader(io.StringIO(text)))
        if not rows:
            return ""
        header, *body = rows
        md = ["| " + " | ".join(header) + " |",
              "|" + "|".join(["---"] * len(header)) + "|"]
        md.extend("| " + " | ".join(r) + " |" for r in body)
        return "\n".join(md)

    def _json_to_csv(self, text: str) -> str:
        data = json.loads(text)
        if not isinstance(data, list) or not data:
            return ""
        out = io.StringIO()
        writer = csv_mod.DictWriter(out, fieldnames=list(data[0].keys()))
        writer.writeheader()
        writer.writerows(data)
        return out.getvalue()

    def _json_to_md(self, text: str) -> str:
        data = json.loads(text)
        if isinstance(data, list) and data and isinstance(data[0], dict):
            keys = list(data[0].keys())
            lines = ["| " + " | ".join(keys) + " |",
                     "|" + "|".join(["---"] * len(keys)) + "|"]
            for row in data:
                lines.append("| " + " | ".join(str(row.get(k, "")) for k in keys) + " |")
            return "\n".join(lines)
        # non-tabular: dump pretty
        return "```json\n" + json.dumps(data, ensure_ascii=False, indent=2) + "\n```"

    def _json_pretty(self, text: str) -> str:
        return json.dumps(json.loads(text), ensure_ascii=False, indent=2)

    def _txt_to_md(self, text: str) -> str:
        return "```\n" + text + "\n```\n"

    # ── page_monitor ──────────────────────────────────────────────

    def page_monitor(self, url: str, selector: str = "", chat_id: str = "") -> dict[str, Any]:
        try:
            if not url.startswith(("http://", "https://")):
                return {"status": "error", "error": f"url must start with http(s)://: {url!r}"}
            key = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
            state_path = UTILITY_STATE_DIR / "monitors" / f"{key}.json"
            state_path.parent.mkdir(parents=True, exist_ok=True)
            old: dict[str, Any] = {}
            if state_path.exists():
                try:
                    old = json.loads(state_path.read_text(encoding="utf-8"))
                except json.JSONDecodeError:
                    old = {}

            r = self.http.get(url)
            r.raise_for_status()
            content = r.text
            extracted = self._extract_by_marker(content, selector) if selector else content
            new_hash = hashlib.sha256(extracted.encode("utf-8")).hexdigest()
            is_first = not old
            changed = is_first or (old.get("hash") != new_hash)

            diff_summary = ""
            if changed and old:
                diff_summary = f"length delta: {len(extracted) - len(old.get('content', ''))}, new chars: {len(extracted)}"

            sent_to_tg = False
            if changed and chat_id:
                ok, _ = self._telegram_send(chat_id, f"🔔 URL змінився: {url}\n{diff_summary}")
                sent_to_tg = ok

            new_state: dict[str, Any] = {
                "url": url,
                "hash": new_hash,
                "content": extracted[-4000:],  # tail only
                "checked_at": dt.datetime.utcnow().isoformat() + "Z",
                "history": (old.get("history", []) + [{
                    "hash": new_hash,
                    "at": dt.datetime.utcnow().isoformat() + "Z",
                }])[-20:],
                "selector": selector,
            }
            state_path.write_text(json.dumps(new_state, ensure_ascii=False), encoding="utf-8")

            return {
                "status": "ok",
                "url": url,
                "hash": new_hash,
                "is_first_check": is_first,
                "changed": changed,
                "diff_summary": diff_summary,
                "sent_to_telegram": sent_to_tg,
                "history_count": len(new_state["history"]),
            }
        except Exception as exc:  # noqa: BLE001
            return {"status": "error", "error": f"{type(exc).__name__}: {exc}"}

    @staticmethod
    def _extract_by_marker(html: str, marker: str) -> str:
        """Very small selector: extract substring between two markers (start,end)."""
        if "," in marker:
            start, end = marker.split(",", 1)
            s = html.find(start.strip())
            e = html.find(end.strip(), s + 1)
            if s >= 0 and e >= 0:
                return html[s:e + len(end.strip())]
        return html

    # ── telegram_poll ─────────────────────────────────────────────

    def telegram_poll(
        self,
        question: str,
        options: list[str],
        chat_id: str = "",
        is_anonymous: bool = True,
    ) -> dict[str, Any]:
        try:
            if not self.telegram_token:
                return {"status": "error", "error": "TELEGRAM_BOT_TOKEN not set"}
            if not (2 <= len(options) <= 10):
                return {"status": "error", "error": f"options must be 2-10 items, got {len(options)}"}
            target = chat_id or self.telegram_chat_id
            if not target:
                return {"status": "error", "error": "chat_id required (no default TELEGRAM_CHAT_ID)"}
            url = TELEGRAM_API.format(token=self.telegram_token, method="sendPoll")
            payload = {
                "chat_id": target,
                "question": question,
                "options": [{"text": o} for o in options],
                "is_anonymous": is_anonymous,
            }
            r = self.http.post(url, json=payload)
            data = r.json()
            if not data.get("ok"):
                return {"status": "error", "error": data.get("description", "unknown")}
            msg = data["result"]
            return {
                "status": "ok",
                "message_id": msg.get("message_id"),
                "poll_id": msg.get("poll", {}).get("id"),
                "chat_id": target,
                "question": question,
                "options_count": len(options),
            }
        except Exception as exc:  # noqa: BLE001
            return {"status": "error", "error": f"{type(exc).__name__}: {exc}"}

    # ── trade_signal ──────────────────────────────────────────────

    def trade_signal(self, symbol: str = "BTCUSDT", interval: str = "1d") -> dict[str, Any]:
        try:
            sym = symbol.upper().strip()
            url = "https://api.binance.com/api/v3/klines"
            try:
                r, attempts = self._get_with_retry(
                    url,
                    params={"symbol": sym, "interval": interval, "limit": 100},
                    tool_name=f"trade_signal[{sym}:{interval}]",
                )
            except (httpx.TimeoutException, httpx.ConnectError, httpx.RemoteProtocolError) as exc:
                return {"status": "error", "error": f"{type(exc).__name__}: {exc}", "attempts": self._max_retries + 1}
            if r.status_code != 200:
                # _get_with_retry already returns attempts=1 for non-retriable 4xx
                return {"status": "error", "error": f"binance http {r.status_code}: {r.text[:200]}", "attempts": attempts}
            raw = r.json()
            closes = [float(c[4]) for c in raw]
            if len(closes) < 30:
                return {"status": "error", "error": f"insufficient klines ({len(closes)})"}

            rsi = self._rsi(closes, period=14)
            ma_fast = sum(closes[-20:]) / 20
            ma_slow = sum(closes[-50:]) / 50
            ma_signal = "bullish_cross" if ma_fast > ma_slow else ("bearish_cross" if ma_fast < ma_slow else "neutral")
            price = closes[-1]

            signal = "HOLD"
            reasons: list[str] = []
            if rsi < 30:
                signal = "BUY"
                reasons.append(f"RSI={rsi:.1f} < 30 (oversold)")
            elif rsi > 70:
                signal = "SELL"
                reasons.append(f"RSI={rsi:.1f} > 70 (overbought)")
            if ma_signal == "bullish_cross" and signal != "SELL":
                signal = "BUY"
                reasons.append(f"MA20 ({ma_fast:.2f}) > MA50 ({ma_slow:.2f})")
            elif ma_signal == "bearish_cross" and signal != "BUY":
                signal = "SELL"
                reasons.append(f"MA20 ({ma_fast:.2f}) < MA50 ({ma_slow:.2f})")

            return {
                "status": "ok",
                "symbol": sym,
                "interval": interval,
                "price": round(price, 4),
                "rsi": round(rsi, 2),
                "ma_fast": round(ma_fast, 4),
                "ma_slow": round(ma_slow, 4),
                "ma_signal": ma_signal,
                "signal": signal,
                "reasons": reasons,
                "attempts": attempts,
                "fetched_at": dt.datetime.utcnow().isoformat() + "Z",
            }
        except Exception as exc:  # noqa: BLE001
            return {"status": "error", "error": f"{type(exc).__name__}: {exc}"}

    @staticmethod
    def _rsi(closes: list[float], period: int = 14) -> float:
        if len(closes) < period + 1:
            return 50.0
        gains: list[float] = []
        losses: list[float] = []
        for i in range(1, len(closes)):
            d = closes[i] - closes[i - 1]
            (gains if d >= 0 else losses).append(abs(d))
        avg_g = sum(gains[-period:]) / period if gains else 0.0
        avg_l = sum(losses[-period:]) / period if losses else 1e-9
        if avg_l == 0:
            return 100.0
        rs = avg_g / avg_l
        return 100 - (100 / (1 + rs))

    # ── backtest_report ───────────────────────────────────────────

    def backtest_report(self, file_path: str, top_n: int = 10) -> dict[str, Any]:
        try:
            p = Path(file_path)
            if not p.exists():
                return {"status": "error", "error": f"file not found: {file_path}"}
            data = json.loads(p.read_text(encoding="utf-8"))
            strat = data.get("strategy", {})
            strategy_name = strat.get("StrategyName") or data.get("strategy_name", "Unknown")
            timeframe = data.get("timeframe", "?")
            trades = data.get("trades", [])
            profit_pct = data.get("profit_total_pct", data.get("profit_total", 0))
            winrate = data.get("winrate", 0) * 100 if data.get("winrate", 0) <= 1 else data.get("winrate", 0)

            # Sort trades by profit_abs / profit_pct descending
            top = sorted(
                trades,
                key=lambda t: t.get("profit_abs", t.get("profit_pct", 0)),
                reverse=True,
            )[: max(0, top_n)]

            top_md_lines = ["| Pair | Open | Close | Profit % | Profit abs | Duration |",
                            "|------|------|-------|----------|------------|----------|"]
            for t in top:
                top_md_lines.append(
                    f"| {t.get('pair','')} | {t.get('open_date','')[:10] if t.get('open_date') else ''} | "
                    f"{t.get('close_date','')[:10] if t.get('close_date') else ''} | "
                    f"{t.get('profit_pct', 0):.2f}% | {t.get('profit_abs', 0):.4f} | "
                    f"{t.get('trade_duration', '')} |"
                )
            top_md = "\n".join(top_md_lines) if top else "_no trades_"

            return {
                "status": "ok",
                "strategy": strategy_name,
                "timeframe": timeframe,
                "trades_total": len(trades),
                "profit_pct": round(profit_pct, 2) if isinstance(profit_pct, (int, float)) else profit_pct,
                "winrate_pct": round(winrate, 2),
                "top_n_trades_md": top_md,
                "source_file": file_path,
                "generated_at": dt.datetime.utcnow().isoformat() + "Z",
            }
        except Exception as exc:  # noqa: BLE001
            return {"status": "error", "error": f"{type(exc).__name__}: {exc}"}

    # ── word_of_day ───────────────────────────────────────────────

    def word_of_day(self, level: str = "A1") -> dict[str, Any]:
        try:
            lvl = (level or "A1").upper().strip()
            pool = GERMAN_WORDS_A2 if lvl == "A2" else GERMAN_WORDS_A1
            today = dt.datetime.utcnow().strftime("%Y-%m-%d")
            i = int(hashlib.sha256(f"{today}:{lvl}".encode()).hexdigest(), 16) % len(pool)
            w = pool[i]
            return {
                "status": "ok",
                "level": lvl,
                "word": w["word"],
                "article": w.get("article", ""),
                "pos": w["pos"],
                "translation_ua": w["ua"],
                "translation_en": w["en"],
                "ipa": w["ipa"],
                "example_de": w["example_de"],
                "example_en": w["example_en"],
                "pronunciation_url": f"https://www.duden.de/rechtschreibung/{w['word']}",
                "fetched_at": dt.datetime.utcnow().isoformat() + "Z",
                "selected_for_date": today,
            }
        except Exception as exc:  # noqa: BLE001
            return {"status": "error", "error": f"{type(exc).__name__}: {exc}"}

    # ── soc_lang_card ─────────────────────────────────────────────

    def soc_lang_card(self, level: str = "A1", focus: str = "") -> dict[str, Any]:
        """Deterministic daily language card: German word + SOC term (EN/DE/RU)."""
        try:
            lvl = (level or "A1").upper().strip()
            today = dt.datetime.utcnow().strftime("%Y-%m-%d")

            # German word (reuse word_of_day logic)
            word_pool = GERMAN_WORDS_A2 if lvl == "A2" else GERMAN_WORDS_A1
            wi = int(hashlib.sha256(f"{today}:{lvl}:word".encode()).hexdigest(), 16) % len(word_pool)
            w = word_pool[wi]

            # SOC term (deterministic per day; optional focus filter)
            if focus:
                pool = [t for t in SOC_GLOSSARY if t["context"].lower() == focus.lower()]
            else:
                pool = SOC_GLOSSARY
            if not pool:
                return {"status": "error", "error": f"no SOC terms for focus={focus!r}"}
            ti = int(hashlib.sha256(f"{today}:{lvl}:term".encode()).hexdigest(), 16) % len(pool)
            t = pool[ti]

            return {
                "status": "ok",
                "selected_for_date": today,
                "level": lvl,
                "german_word": {
                    "word": w["word"],
                    "article": w.get("article", ""),
                    "pos": w["pos"],
                    "translation_ua": w["ua"],
                    "translation_en": w["en"],
                    "ipa": w["ipa"],
                    "example_de": w["example_de"],
                    "example_en": w["example_en"],
                    "pronunciation_url": f"https://www.duden.de/rechtschreibung/{w['word']}",
                },
                "soc_term": {
                    "en": t["en"],
                    "de": t["de"],
                    "ru": t["ru"],
                    "context": t["context"],
                },
                "fetched_at": dt.datetime.utcnow().isoformat() + "Z",
            }
        except Exception as exc:  # noqa: BLE001
            return {"status": "error", "error": f"{type(exc).__name__}: {exc}"}

    # ── weather_alert ─────────────────────────────────────────────

    def weather_alert(
        self,
        cities: list[str],
        temp_change_threshold: float = 5.0,
        wind_threshold_kmh: float = 40.0,
        rain_threshold_mmh: float = 10.0,
    ) -> dict[str, Any]:
        try:
            alerts: list[dict[str, Any]] = []
            errors: list[str] = []
            retry_attempts: dict[str, int] = {}
            for city in cities:
                if city not in CITY_COORDS:
                    errors.append(f"unknown city: {city} (supported: {list(CITY_COORDS)})")
                    continue
                lat, lon, country = CITY_COORDS[city]
                try:
                    r, attempts = self._get_with_retry(
                        "https://api.open-meteo.com/v1/forecast",
                        params={
                            "latitude": lat,
                            "longitude": lon,
                            "current": "temperature_2m,wind_speed_10m,precipitation",
                            "wind_speed_unit": "kmh",
                            "precipitation_unit": "mm",
                            "timezone": "auto",
                        },
                        tool_name=f"weather_alert[{city}]",
                    )
                except (httpx.TimeoutException, httpx.ConnectError, httpx.RemoteProtocolError) as exc:
                    errors.append(f"{city}: network {type(exc).__name__} after retries")
                    continue
                retry_attempts[city] = attempts
                if r.status_code != 200:
                    errors.append(f"{city}: http {r.status_code} attempts={attempts}")
                    continue
                current = r.json().get("current", {})
                t = current.get("temperature_2m", 0)
                w = current.get("wind_speed_10m", 0)
                pp = current.get("precipitation", 0)
                severity = "info"
                conditions: list[str] = []
                if w >= wind_threshold_kmh:
                    conditions.append(f"wind {w:.1f} km/h ≥ {wind_threshold_kmh}")
                    severity = "warning"
                if pp >= rain_threshold_mmh:
                    conditions.append(f"rain {pp:.1f} mm/h ≥ {rain_threshold_mmh}")
                    severity = "warning"
                if conditions:
                    alerts.append({
                        "city": city,
                        "country": country,
                        "temperature_c": t,
                        "wind_kmh": w,
                        "precipitation_mmh": pp,
                        "conditions": conditions,
                        "severity": severity,
                    })
            return {
                "status": "ok",
                "cities_checked": len(cities),
                "alerts_count": len(alerts),
                "alerts": alerts,
                "errors": errors,
                "retry_attempts": retry_attempts,
                "fetched_at": dt.datetime.utcnow().isoformat() + "Z",
                "thresholds": {
                    "temp_change_threshold": temp_change_threshold,
                    "wind_threshold_kmh": wind_threshold_kmh,
                    "rain_threshold_mmh": rain_threshold_mmh,
                },
                "max_retries_config": self._max_retries,
            }
        except Exception as exc:  # noqa: BLE001
            return {"status": "error", "error": f"{type(exc).__name__}: {exc}"}

    # ── antimatter_scan ───────────────────────────────────────────

    _TRADE_LINE = re.compile(
        r"\bTRADE\s+(BUY|SELL|OPEN|CLOSE)\b|\b(BUY|SELL|OPEN|CLOSE)\s+([A-Z]{2,10}/[A-Z]{2,10}|[\w]+USDT?)",
        re.IGNORECASE,
    )
    _ERR_PATTERN = re.compile(r"\b(ERROR|Exception|Traceback|CRITICAL)\b")
    _SIG_PATTERN = re.compile(
        r"\b(Signal|signal|enter_long|enter_short|exit_long|exit_short)\b[:=]?\s*(\w+)?",
    )

    def antimatter_scan(self, logs_path: str, max_errors: int = 5) -> dict[str, Any]:
        try:
            content = self._read_logs(logs_path)
            if not content:
                return {"status": "error", "error": f"empty or unreadable: {logs_path}"}
            lines = content.splitlines()
            # Count trades by line (correctly distinguishes BUY vs SELL even when prefixed with TRADE)
            buy_count = 0
            sell_count = 0
            for ln in lines:
                m = self._TRADE_LINE.search(ln)
                if not m:
                    continue
                action = (m.group(1) or m.group(2) or "").upper()
                if action in ("BUY", "OPEN"):
                    buy_count += 1
                elif action in ("SELL", "CLOSE"):
                    sell_count += 1
            trades_count = buy_count + sell_count
            err_hits = self._ERR_PATTERN.findall(content)
            sig_hits = self._SIG_PATTERN.findall(content)
            recent_errors: list[str] = []
            for ln in lines[-500:]:
                if self._ERR_PATTERN.search(ln):
                    recent_errors.append(ln[:240])
                    if len(recent_errors) >= max_errors:
                        break
            recent_signals: list[str] = []
            for ln in lines[-500:]:
                if self._SIG_PATTERN.search(ln):
                    recent_signals.append(ln[:240])
                    if len(recent_signals) >= 5:
                        break

            score = self._resonance_score(len(lines), trades_count, len(err_hits))
            return {
                "status": "ok",
                "source": logs_path,
                "lines_scanned": len(lines),
                "trades_count": trades_count,
                "buy_count": buy_count,
                "sell_count": sell_count,
                "errors_count": len(err_hits),
                "signals_count": len(sig_hits),
                "recent_errors": recent_errors,
                "recent_signals": recent_signals,
                "score": score,
                "scanned_at": dt.datetime.utcnow().isoformat() + "Z",
            }
        except Exception as exc:  # noqa: BLE001
            return {"status": "error", "error": f"{type(exc).__name__}: {exc}"}

    @staticmethod
    def _read_logs(path: str) -> str:
        if path.startswith("docker:"):
            container = path.split(":", 1)[1].strip()
            try:
                cp = subprocess.run(
                    ["docker", "logs", "--tail", "2000", container],
                    capture_output=True, text=True, timeout=10, check=False,
                )
                if cp.returncode != 0:
                    return ""
                return cp.stdout or ""
            except Exception:  # noqa: BLE001
                return ""
        p = Path(path)
        if not p.exists():
            return ""
        return p.read_text(encoding="utf-8", errors="replace")

    @staticmethod
    def _resonance_score(lines: int, trades: int, errors: int) -> float:
        if lines == 0:
            return 0.0
        activity = min(trades / max(lines, 1) * 1000, 10.0)  # 0..10 by density
        err_pen = min(errors / max(lines, 1) * 100, 5.0)     # 0..5 penalty
        return round(max(0.0, activity - err_pen), 2)

    # ── Helpers ─────────────────────────────────────────────────────────

    def _telegram_send(self, chat_id: str, text: str) -> tuple[bool, dict[str, Any]]:
        if not self.telegram_token:
            return False, {"status": "error", "error": "no TELEGRAM_BOT_TOKEN"}
        target = chat_id or self.telegram_chat_id
        if not target:
            return False, {"status": "error", "error": "no chat_id"}
        url = TELEGRAM_API.format(token=self.telegram_token, method="sendMessage")
        r = self.http.post(url, json={"chat_id": target, "text": text[:4096]})
        try:
            data = r.json()
            return bool(data.get("ok")), data
        except json.JSONDecodeError:
            return False, {"raw": r.text[:300]}

    def __del__(self) -> None:
        try:
            self.http.close()
        except Exception:  # noqa: BLE001
            pass
