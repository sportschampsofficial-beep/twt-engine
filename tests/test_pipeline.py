"""Integration-style tests: watcher dedup/backoff, engine pipeline, Telegram formatting.

All network dependencies are replaced with in-memory fakes.
"""

from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta, timezone

import pytest

from src.engine import SignalProcessor
from src.intelligence.safety import SafetyGate
from src.notifications.telegram import escape_md, fmt_usd, format_signal_alert
from src.storage.tracker import SignalTracker
from src.twitter.watcher import (
    RateLimitedError,
    RawTweet,
    TwitterWatcher,
    WatcherConfig,
    parse_accounts_env,
)
from tests.conftest import SOL_CA, make_pair


@pytest.fixture
def tracker(tmp_path):
    t = SignalTracker(tmp_path / "s.db", tmp_path / "s.csv")
    yield t
    t.close()


def tweet(tid: str, text: str = "gm", minutes_ago: float = 1) -> RawTweet:
    return RawTweet(tid, "alpha", text, datetime.now(timezone.utc) - timedelta(minutes=minutes_ago))


class FakeSource:
    def __init__(self):
        self.batches: list[list[RawTweet] | Exception] = []

    async def fetch_latest(self, handle, limit):
        item = self.batches.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def close(self):
        pass


def _watcher(tracker, source, **cfg):
    q: asyncio.Queue = asyncio.Queue()
    conf = WatcherConfig(jitter_seconds=0, **cfg)
    return TwitterWatcher(["@alpha"], source, tracker, q, conf), q


async def test_watcher_bootstrap_then_emits_only_new(tracker):
    src = FakeSource()
    src.batches = [[tweet("1"), tweet("2")], [tweet("1"), tweet("2"), tweet("3")]]
    w, q = _watcher(tracker, src)
    assert await w.poll_handle("alpha") == 0          # bootstrap: mark only
    assert await w.poll_handle("alpha") == 1
    assert (await q.get()).tweet_id == "3"
    assert await tracker.is_tweet_processed("1")


async def test_watcher_dedup_survives_restart(tracker):
    await tracker.mark_tweets_processed([("9", "alpha")])
    src = FakeSource()
    src.batches = [[tweet("9"), tweet("10")]]
    w, q = _watcher(tracker, src, skip_existing_on_start=False)
    assert await w.poll_handle("alpha") == 1
    assert (await q.get()).tweet_id == "10"


async def test_watcher_filters_old_and_retweets(tracker):
    src = FakeSource()
    old = tweet("1", minutes_ago=120)
    rt = tweet("2")
    rt.is_retweet = True
    src.batches = [[old, rt, tweet("3")]]
    w, q = _watcher(tracker, src, skip_existing_on_start=False)
    assert await w.poll_handle("alpha") == 1


async def test_watcher_backoff_and_global_pause(tracker):
    src = FakeSource()
    src.batches = [RuntimeError("network down")]
    w, _ = _watcher(tracker, src)
    assert await w.poll_handle("alpha") == 0
    assert w._state["alpha"].failures == 1
    # In backoff window: no request is made (batches list would raise IndexError).
    assert await w.poll_handle("alpha") == 0

    src.batches = [RateLimitedError("429")]
    w2, _ = _watcher(tracker, src)
    await w2.poll_handle("alpha")
    assert w2._global_pause_until > 0


def test_backoff_is_exponential_and_capped(tracker):
    w, _ = _watcher(tracker, FakeSource(), backoff_base_seconds=10, backoff_max_seconds=100)
    assert 5 <= w._backoff_delay(1) <= 10
    assert 20 <= w._backoff_delay(3) <= 40
    assert w._backoff_delay(20) <= 100


def test_parse_accounts_env():
    assert parse_accounts_env("a:tok:ct;b:tok2:ct2;bad") == [("a", "tok", "ct"), ("b", "tok2", "ct2")]
    assert parse_accounts_env("") == []


# --------------------------------------------------------------------------- #
# Engine pipeline
# --------------------------------------------------------------------------- #
class FakeDex:
    def __init__(self, pair):
        self.pair = pair

    async def best_pair_for_token(self, address, chains=None):
        return self.pair if self.pair and self.pair.base_address == address else None

    async def best_pair_for_ticker(self, ticker, chains=None):
        return self.pair if self.pair and self.pair.base_symbol == ticker else None


class FakeNotifier:
    def __init__(self):
        self.sent: list[str] = []

    async def send(self, text):
        self.sent.append(text)
        return True

    async def close(self):
        pass


def _processor(tracker, pair):
    n = FakeNotifier()
    p = SignalProcessor(dex=FakeDex(pair), gate=SafetyGate(), tracker=tracker, notifier=n,
                        parser_cfg={"ignored_tickers": ["SOL"]})
    return p, n


async def test_pipeline_direct_ca_records_and_alerts(tracker):
    proc, notifier = _processor(tracker, make_pair())
    results = await proc.process(tweet("100", f"new gem {SOL_CA} 🚀"))
    assert len(results) == 1 and results[0].record is not None
    assert results[0].record.detection_type == "DIRECT_CA"
    assert len(notifier.sent) == 1 and SOL_CA in notifier.sent[0]


async def test_pipeline_ticker_resolution(tracker):
    proc, notifier = _processor(tracker, make_pair())
    results = await proc.process(tweet("101", "$BONK looking strong vs $SOL"))
    assert [r.record.detection_type for r in results if r.record] == ["TICKER_MATCH"]
    assert len(notifier.sent) == 1


async def test_pipeline_rejects_unsafe(tracker):
    proc, notifier = _processor(tracker, make_pair(liquidity_usd=100))
    results = await proc.process(tweet("102", SOL_CA))
    assert results[0].record is None and not results[0].verdict.passed
    assert notifier.sent == []


async def test_pipeline_token_cooldown(tracker):
    proc, notifier = _processor(tracker, make_pair())
    await proc.process(tweet("103", SOL_CA))
    await proc.process(tweet("104", SOL_CA))
    assert len(notifier.sent) == 1


# --------------------------------------------------------------------------- #
# Telegram formatting
# --------------------------------------------------------------------------- #
def test_escape_md_escapes_all_reserved():
    assert escape_md("a_b*c.d-e!(f)") == r"a\_b\*c\.d\-e\!\(f\)"


def test_fmt_usd():
    assert fmt_usd(3000) == "$3,000.00"
    assert fmt_usd(1_500_000) == "$1.50M"
    assert fmt_usd(0.0000123) == "$1.2300e-05"
    assert fmt_usd(0.0123) == "$0.0123"
    assert fmt_usd(None) == "n/a"


def test_alert_contains_required_parts():
    msg = format_signal_alert(handle="@al_pha", tweet_id="55", tweet_text="buy $BONK. now!",
                              pair=make_pair(), detection_type="DIRECT_CA", signal_id=7)
    assert "@al\\_pha" in msg
    assert f"`{SOL_CA}`" in msg                       # copyable code span
    assert "Direct CA" in msg
    assert "[DexScreener Chart](https://dexscreener.com/solana/pairaddr)" in msg
    # Outside code spans / link URLs: no unescaped reserved chars except the
    # formatting markers themselves, and bold/italic markers must be balanced.
    stripped = re.sub(r"`[^`]*`|\]\([^)]*\)", "", msg)
    assert not re.search(r"(?<!\\)[.!\-=+|{}#>()]", stripped)
    assert len(re.findall(r"(?<!\\)\*", stripped)) % 2 == 0
    assert len(re.findall(r"(?<!\\)_", stripped)) % 2 == 0


# --------------------------------------------------------------------------- #
# 24/7 health monitor
# --------------------------------------------------------------------------- #
async def test_monitor_startup_stale_recovery_and_heartbeat(tmp_path):
    from src.engine import Engine

    settings = {
        "storage": {"db_path": str(tmp_path / "m.db"), "csv_path": str(tmp_path / "m.csv")},
        "engine": {"heartbeat_hours": 1e-9, "stale_alert_minutes": 30},
    }
    eng = Engine(settings, ["alpha"], FakeSource(), dry_run=True, accounts=2)
    notifier = FakeNotifier()
    eng.notifier = notifier
    # Last good X fetch 2 hours ago -> feed is stale on the first tick.
    eng.watcher.last_success_at = datetime.now(timezone.utc) - timedelta(hours=2)

    ticks = iter([False, "recover", False, True])

    async def fake_sleep(_seconds):
        step = next(ticks)
        if step == "recover":
            eng.watcher.last_success_at = datetime.now(timezone.utc)
            return False
        return step

    eng._sleep_or_stop = fake_sleep
    await asyncio.wait_for(eng._monitor(), timeout=5)
    await eng.aclose()

    text = "\n".join(notifier.sent)
    assert "is online" in notifier.sent[0]
    assert "2 account" in notifier.sent[0]
    assert "X feed is DOWN" in text
    assert "X feed recovered" in text
    assert "Heartbeat" in text
    # The stale alert fires once, not on every tick.
    assert text.count("X feed is DOWN") == 1


async def test_window_stats(tmp_path):
    from src.storage.tracker import Signal

    t = SignalTracker(tmp_path / "w.db", tmp_path / "w.csv")
    try:
        old = (datetime.now(timezone.utc) - timedelta(days=3)).replace(microsecond=0).isoformat()
        await t.record_signal(Signal("1", "a", "x", "AAA", "ca1", 1.0, timestamp=old))
        rec = await t.record_signal(Signal("2", "a", "x", "BBB", "ca2", 1.0))
        await t.evaluate_signal(rec, 1.5)
        await t.record_signal(Signal("3", "a", "x", "CCC", "ca3", 1.0))
        w = await t.window_stats(datetime.now(timezone.utc) - timedelta(hours=24))
        assert w == {"total": 2, "positive": 1, "negative": 0, "neutral": 0, "pending": 1}
    finally:
        t.close()
