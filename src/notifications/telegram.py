"""Telegram Bot API notifier (free).

Messages use Telegram **MarkdownV2**: every reserved character in dynamic text
is escaped by :func:`escape_md`, the contract address goes in an inline code
span (tap-to-copy in Telegram clients) and the chart is a proper link.

If ``TELEGRAM_BOT_TOKEN`` / ``TELEGRAM_CHAT_ID`` are not configured, the
notifier runs in *log-only* mode so the engine still works end-to-end.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

import aiohttp

from src.intelligence.dexi import PairInfo
from src.intelligence.safety import SafetyVerdict
from src.storage.tracker import Outcome, SignalRecord

log = logging.getLogger(__name__)

TELEGRAM_API = "https://api.telegram.org"
MAX_MESSAGE_LEN = 4096

_MD_SPECIAL = re.compile(r"([_*\[\]()~`>#+\-=|{}.!\\])")
_MD_CODE_SPECIAL = re.compile(r"([`\\])")
_MD_URL_SPECIAL = re.compile(r"([)\\])")


def escape_md(text: Any) -> str:
    """Escape text for MarkdownV2 normal context."""
    return _MD_SPECIAL.sub(r"\\\1", str(text))


def escape_code(text: Any) -> str:
    """Escape text inside a `code` span (only ` and \\ are special)."""
    return _MD_CODE_SPECIAL.sub(r"\\\1", str(text))


def escape_url(url: str) -> str:
    """Escape text inside the (...) part of an inline link."""
    return _MD_URL_SPECIAL.sub(r"\\\1", url)


def fmt_usd(value: float | None) -> str:
    """Human USD formatting that also handles micro-cap prices like $0.00000123."""
    if value is None:
        return "n/a"
    if value == 0:
        return "$0"
    abs_v = abs(value)
    if abs_v >= 1_000_000_000:
        return f"${value / 1_000_000_000:.2f}B"
    if abs_v >= 1_000_000:
        return f"${value / 1_000_000:.2f}M"
    if abs_v >= 10_000:
        return f"${value / 1_000:.1f}K"
    if abs_v >= 1:
        return f"${value:,.2f}"
    # Sub-dollar: keep 4 significant digits.
    return f"${value:.4g}" if abs_v >= 1e-4 else f"${value:.4e}"


def format_signal_alert(
    *,
    handle: str,
    tweet_id: str,
    tweet_text: str,
    pair: PairInfo,
    detection_type: str,
    verdict: SafetyVerdict | None = None,
    signal_id: int | None = None,
    max_tweet_chars: int = 280,
) -> str:
    """Build the MarkdownV2 alert for a new signal."""
    handle = handle.lstrip("@")
    det_label = "Direct CA" if detection_type == "DIRECT_CA" else "Ticker match"
    tweet_url = f"https://x.com/{handle}/status/{tweet_id}"
    snippet = " ".join(tweet_text.split())
    if len(snippet) > max_tweet_chars:
        snippet = snippet[: max_tweet_chars - 1] + "…"

    spike = (
        f"{verdict.volume_spike_ratio:.1f}x"
        if verdict and verdict.volume_spike_ratio is not None
        else "new pair"
    )
    lines = [
        f"🚨 *NEW MEME SIGNAL*{escape_md(f' #{signal_id}') if signal_id else ''}",
        "",
        f"👤 *Author:* [@{escape_md(handle)}]({escape_url(tweet_url)})",
        f"🪙 *Token:* ${escape_md(pair.base_symbol)} \\({escape_md(pair.base_name)}\\)",
        f"🔎 *Detected:* {escape_md(det_label)}",
        f"⛓ *Chain:* {escape_md(pair.chain_id)} · {escape_md(pair.dex_id)}",
        "",
        "📋 *Contract Address:*",
        f"`{escape_code(pair.base_address)}`",
        "",
        f"💧 *Liquidity:* {escape_md(fmt_usd(pair.liquidity_usd))}",
        f"💵 *Entry Price:* {escape_md(fmt_usd(pair.price_usd))}",
        f"🏷 *FDV:* {escape_md(fmt_usd(pair.fdv))}",
        f"📈 *5m:* vol {escape_md(fmt_usd(pair.volume_m5))} · "
        f"{pair.buys_m5}B/{pair.sells_m5}S · spike {escape_md(spike)}",
    ]
    if verdict and verdict.warnings:
        lines.append(f"⚠️ _{escape_md('; '.join(verdict.warnings))}_")
    lines += [
        "",
        f"💬 _{escape_md(snippet)}_",
        "",
        f"📊 [DexScreener Chart]({escape_url(pair.chart_url)})",
    ]
    return "\n".join(lines)


def format_outcome_update(rec: SignalRecord, delay_minutes: float) -> str:
    """Build the MarkdownV2 follow-up once a signal has been evaluated."""
    icon = {
        Outcome.POSITIVE.value: "🟢 UP",
        Outcome.NEGATIVE.value: "🔴 DOWN",
        Outcome.NEUTRAL.value: "⚪ NEUTRAL",
    }.get(rec.outcome, rec.outcome)
    pct = f"{rec.price_change_pct:+.2f}%" if rec.price_change_pct is not None else "n/a"
    lines = [
        f"📊 *Signal \\#{rec.id} result* \\({escape_md(f'{delay_minutes:g}')}m\\): *{escape_md(icon)}*",
        f"🪙 ${escape_md(rec.token_symbol)} via @{escape_md(rec.influencer_handle)}",
        f"💵 {escape_md(fmt_usd(rec.entry_price_usd))} → "
        f"{escape_md(fmt_usd(rec.eval_price_usd))} \\({escape_md(pct)}\\)",
        f"`{escape_code(rec.contract_address)}`",
    ]
    if rec.notes:
        lines.append(f"_{escape_md(rec.notes)}_")
    return "\n".join(lines)


def _fmt_minutes(minutes: float | None) -> str:
    if minutes is None:
        return "never"
    if minutes < 1:
        return "just now"
    if minutes < 90:
        return f"{minutes:.0f} min ago"
    return f"{minutes / 60:.1f} h ago"


def format_startup(*, handles: int, accounts: int, eval_delay_minutes: float,
                   dry_run_note: str = "") -> str:
    """Sent once when the engine boots (so you know a restart happened)."""
    lines = [
        "✅ *twt\\-meme\\-engine is online*",
        f"👀 Watching {handles} X handle\\(s\\) with {accounts} account\\(s\\)",
        f"⏱ Outcomes checked after {escape_md(f'{eval_delay_minutes:g}')} min",
    ]
    if dry_run_note:
        lines.append(f"_{escape_md(dry_run_note)}_")
    return "\n".join(lines)


def format_heartbeat(
    *,
    uptime_hours: float,
    window_hours: float,
    window: dict[str, int],
    minutes_since_success: float | None,
    failing_handles: list[str],
    rate_limited: bool,
    tweets_seen: int,
) -> str:
    """Periodic "still alive" summary."""
    resolved = window.get("positive", 0) + window.get("negative", 0) + window.get("neutral", 0)
    win = f"{100 * window.get('positive', 0) / resolved:.0f}%" if resolved else "n/a"
    healthy = (minutes_since_success is not None and minutes_since_success < 15
               and not rate_limited)
    lines = [
        f"{'💚' if healthy else '🟠'} *Heartbeat* · up {escape_md(f'{uptime_hours:.1f}')}h",
        f"🐦 Last good X fetch: {escape_md(_fmt_minutes(minutes_since_success))}"
        + (" · ⏸ rate\\-limited" if rate_limited else ""),
        f"📨 New tweets processed since start: {tweets_seen}",
        f"📊 Last {escape_md(f'{window_hours:g}')}h: {window.get('total', 0)} signals · "
        f"🟢 {window.get('positive', 0)} 🔴 {window.get('negative', 0)} "
        f"⚪ {window.get('neutral', 0)} ⏳ {window.get('pending', 0)} · win {escape_md(win)}",
    ]
    if failing_handles:
        shown = ", ".join(f"@{h}" for h in failing_handles[:8])
        lines.append(f"⚠️ Failing: {escape_md(shown)}")
    return "\n".join(lines)


def format_stale_alert(minutes_since_success: float | None, last_error: str | None) -> str:
    """Sent when X has not been readable for a while (expired cookies / ban / outage)."""
    lines = [
        "🚨 *X feed is DOWN*",
        f"No successful X fetch {escape_md(_fmt_minutes(minutes_since_success))}\\.",
        "Most likely cause: expired or locked cookies\\. Refresh `auth_token` / `ct0` in "
        "`.env` and restart the service\\.",
    ]
    if last_error:
        lines.append(f"Last error: `{escape_code(last_error[:200])}`")
    return "\n".join(lines)


def format_recovered(down_minutes: float) -> str:
    return f"✅ *X feed recovered* after {escape_md(f'{down_minutes:.0f}')} min"


class TelegramNotifier:
    """Async Telegram sender with 429 handling and retries."""

    def __init__(
        self,
        bot_token: str | None,
        chat_id: str | None,
        *,
        timeout_seconds: float = 15,
        max_retries: int = 3,
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        self.bot_token = (bot_token or "").strip()
        self.chat_id = (chat_id or "").strip()
        self.max_retries = max_retries
        self._timeout = aiohttp.ClientTimeout(total=timeout_seconds)
        self._session = session
        self._owns_session = session is None
        if not self.enabled:
            log.warning("Telegram not configured – alerts will be logged only")

    @property
    def enabled(self) -> bool:
        return bool(self.bot_token and self.chat_id)

    async def close(self) -> None:
        if self._owns_session and self._session and not self._session.closed:
            await self._session.close()

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=self._timeout, trust_env=True)
            self._owns_session = True
        return self._session

    async def send(self, text: str, *, disable_preview: bool = True) -> bool:
        """Send a MarkdownV2 message. Returns True on success."""
        if len(text) > MAX_MESSAGE_LEN:
            text = text[: MAX_MESSAGE_LEN - 2] + "…"
        if not self.enabled:
            log.info("[telegram:log-only]\n%s", text)
            return False

        url = f"{TELEGRAM_API}/bot{self.bot_token}/sendMessage"
        payload = {
            "chat_id": self.chat_id,
            "text": text,
            "parse_mode": "MarkdownV2",
            "disable_web_page_preview": disable_preview,
        }
        for attempt in range(1, self.max_retries + 1):
            try:
                session = await self._get_session()
                async with session.post(url, json=payload) as resp:
                    body = await resp.json(content_type=None)
                    if resp.status == 200 and body.get("ok"):
                        return True
                    if resp.status == 429:
                        wait = float((body.get("parameters") or {}).get("retry_after", 3))
                        log.warning("Telegram 429 – retrying in %.0fs", wait)
                        await asyncio.sleep(wait)
                        continue
                    if resp.status == 400 and "parse" in str(body.get("description", "")).lower():
                        # Markdown parse failure: fall back to plain text rather than lose the alert.
                        log.error("Telegram markdown rejected (%s) – sending plain text",
                                  body.get("description"))
                        payload.pop("parse_mode", None)
                        payload["text"] = re.sub(r"\\(.)", r"\1", text)
                        continue
                    log.error("Telegram error %s: %s", resp.status, body.get("description"))
                    if 400 <= resp.status < 500:
                        return False  # bad token / chat id – retrying won't help
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
                log.warning("Telegram send attempt %d failed: %s", attempt, exc)
            await asyncio.sleep(min(2**attempt, 10))
        return False
