"""Unit tests for signal logging (SQLite + CSV) and outcome evaluation."""

from __future__ import annotations

import csv
from datetime import datetime, timedelta, timezone

import pytest

from src.intelligence.evaluator import EvaluatorConfig, OutcomeEvaluator
from src.intelligence.dexi import DexScreenerError
from src.storage.tracker import (
    CSV_COLUMNS,
    Outcome,
    Signal,
    SignalTracker,
    compute_outcome,
    iso,
)
from tests.conftest import SOL_CA


@pytest.fixture
def tracker(tmp_path):
    t = SignalTracker(tmp_path / "signals.db", tmp_path / "signals.csv")
    yield t
    t.close()


def make_signal(tweet_id="1", ca=SOL_CA, price=1.0, ts: datetime | None = None) -> Signal:
    return Signal(
        tweet_id=tweet_id,
        influencer_handle="@alpha",
        tweet_text="aping\nthis one",
        token_symbol="BONK",
        contract_address=ca,
        entry_price_usd=price,
        chain_id="solana",
        pair_address="pair1",
        detection_type="DIRECT_CA",
        liquidity_usd=50_000,
        dex_url="https://dexscreener.com/solana/pair1",
        timestamp=iso(ts) if ts else "",
    )


def read_csv(path):
    with open(path, newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


# --------------------------------------------------------------------------- #
# compute_outcome
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("entry", "current", "pct", "outcome"),
    [
        (1.0, 1.02, 2.0, Outcome.POSITIVE),      # exactly +2% boundary
        (1.0, 1.50, 50.0, Outcome.POSITIVE),
        (1.0, 0.98, -2.0, Outcome.NEGATIVE),     # exactly -2% boundary
        (1.0, 0.10, -90.0, Outcome.NEGATIVE),
        (1.0, 1.0199, 1.99, Outcome.NEUTRAL),
        (1.0, 0.9801, -1.99, Outcome.NEUTRAL),
        (1.0, 1.0, 0.0, Outcome.NEUTRAL),
        (0.0000123, 0.0000246, 100.0, Outcome.POSITIVE),  # micro-cap prices
    ],
)
def test_compute_outcome(entry, current, pct, outcome):
    got_pct, got_outcome = compute_outcome(entry, current)
    assert got_pct == pytest.approx(pct, abs=1e-6)
    assert got_outcome is outcome


def test_compute_outcome_custom_threshold():
    assert compute_outcome(1.0, 1.04, threshold_pct=5.0)[1] is Outcome.NEUTRAL


def test_compute_outcome_rejects_bad_entry():
    with pytest.raises(ValueError):
        compute_outcome(0.0, 1.0)


# --------------------------------------------------------------------------- #
# Recording
# --------------------------------------------------------------------------- #
async def test_record_signal_persists_all_fields(tracker):
    rec = await tracker.record_signal(make_signal())
    assert rec is not None
    assert rec.outcome == "PENDING"
    assert rec.influencer_handle == "alpha"            # '@' stripped
    assert rec.evaluation_timestamp is None
    assert rec.eval_price_usd is None and rec.price_change_pct is None
    # ISO-8601 UTC
    assert datetime.fromisoformat(rec.timestamp).tzinfo is not None


async def test_duplicate_signal_ignored(tracker):
    assert await tracker.record_signal(make_signal()) is not None
    assert await tracker.record_signal(make_signal()) is None
    # Same tweet, different token -> allowed.
    assert await tracker.record_signal(make_signal(ca="OtherCA")) is not None


async def test_csv_header_and_signal_row(tracker):
    await tracker.record_signal(make_signal())
    rows = read_csv(tracker.csv_path)
    assert list(rows[0].keys()) == CSV_COLUMNS
    assert rows[0]["event"] == "SIGNAL"
    assert rows[0]["outcome"] == "PENDING"
    assert rows[0]["tweet_text"] == "aping this one"   # newlines flattened


# --------------------------------------------------------------------------- #
# Pending / evaluation
# --------------------------------------------------------------------------- #
async def test_pending_respects_age(tracker):
    now = datetime.now(timezone.utc)
    await tracker.record_signal(make_signal("old", ts=now - timedelta(minutes=20)))
    await tracker.record_signal(make_signal("new", ts=now - timedelta(minutes=5)))
    due = await tracker.get_pending_signals(timedelta(minutes=15), now=now)
    assert [r.tweet_id for r in due] == ["old"]


async def test_evaluate_signal_updates_db_and_appends_csv(tracker):
    rec = await tracker.record_signal(make_signal(price=2.0))
    updated = await tracker.evaluate_signal(rec, current_price=2.5)
    assert updated.outcome == "POSITIVE"
    assert updated.price_change_pct == pytest.approx(25.0)
    assert updated.eval_price_usd == pytest.approx(2.5)
    assert updated.evaluation_timestamp is not None

    rows = read_csv(tracker.csv_path)
    assert [r["event"] for r in rows] == ["SIGNAL", "EVALUATED"]
    assert rows[1]["outcome"] == "POSITIVE"
    assert rows[1]["signal_id"] == rows[0]["signal_id"]

    # Resolved signals are no longer pending and cannot be re-evaluated.
    assert await tracker.get_pending_signals(timedelta(0)) == []
    again = await tracker.update_evaluation(rec.id, 1.0, -50.0, Outcome.NEGATIVE)
    assert again.outcome == "POSITIVE"
    assert len(read_csv(tracker.csv_path)) == 2


async def test_dedup_processed_tweets(tracker):
    assert not await tracker.is_tweet_processed("123")
    await tracker.mark_tweets_processed([("123", "@alpha"), ("124", "alpha")])
    await tracker.mark_tweets_processed([("123", "alpha")])  # idempotent
    assert await tracker.is_tweet_processed("123")
    assert set(await tracker.recent_processed_ids()) == {"123", "124"}


async def test_stats_and_snapshot(tracker, tmp_path):
    a = await tracker.record_signal(make_signal("1", price=1.0))
    b = await tracker.record_signal(make_signal("2", price=1.0))
    await tracker.record_signal(make_signal("3", price=1.0))
    await tracker.evaluate_signal(a, 1.10)
    await tracker.evaluate_signal(b, 0.50)
    stats = await tracker.stats()
    assert stats["resolved"] == 2
    assert stats["win_rate_pct"] == 50.0
    assert stats["by_outcome"]["PENDING"]["count"] == 1
    assert stats["by_handle"][0]["influencer_handle"] == "alpha"

    out = await tracker.export_snapshot(tmp_path / "snap.csv")
    rows = read_csv(out)
    assert len(rows) == 3 and {r["event"] for r in rows} == {"SNAPSHOT"}


# --------------------------------------------------------------------------- #
# Evaluator daemon logic (with a fake price source)
# --------------------------------------------------------------------------- #
class FakePrices:
    def __init__(self, price=None, has_pairs=True, error=False):
        self.price, self.has_pairs, self.error = price, has_pairs, error
        self.calls = 0

    async def get_current_price(self, address, pair_address=None):
        self.calls += 1
        if self.error:
            raise DexScreenerError("boom")
        return self.price, self.has_pairs


def _cfg(**kw):
    return EvaluatorConfig(evaluation_delay_minutes=15, **kw)


async def _old_signal(tracker, price=1.0):
    ts = datetime.now(timezone.utc) - timedelta(minutes=16)
    return await tracker.record_signal(make_signal(price=price, ts=ts))


async def test_evaluator_resolves_down(tracker):
    await _old_signal(tracker, price=1.0)
    seen = []

    async def cb(rec):
        seen.append(rec)

    ev = OutcomeEvaluator(tracker, FakePrices(price=0.9), _cfg(), on_outcome=cb)
    resolved = await ev.run_once()
    assert len(resolved) == 1 and resolved[0].outcome == "NEGATIVE"
    assert resolved[0].price_change_pct == pytest.approx(-10.0)
    assert seen and seen[0].id == resolved[0].id


async def test_evaluator_skips_signals_not_yet_due(tracker):
    await tracker.record_signal(make_signal())  # just now
    prices = FakePrices(price=2.0)
    assert await OutcomeEvaluator(tracker, prices, _cfg()).run_once() == []
    assert prices.calls == 0


async def test_evaluator_retries_then_neutral_on_errors(tracker):
    rec = await _old_signal(tracker)
    ev = OutcomeEvaluator(tracker, FakePrices(error=True), _cfg(max_attempts=2))
    assert await ev.run_once() == []                     # attempt 1 -> still pending
    resolved = await ev.run_once()                       # attempt 2 -> give up
    assert resolved[0].outcome == "NEUTRAL"
    assert resolved[0].notes == "price_unavailable"
    assert (await tracker.get_signal(rec.id)).outcome == "NEUTRAL"


async def test_evaluator_dead_token_negative(tracker):
    await _old_signal(tracker)
    ev = OutcomeEvaluator(tracker, FakePrices(price=None, has_pairs=False), _cfg(max_attempts=1))
    resolved = await ev.run_once()
    assert resolved[0].outcome == "NEGATIVE"
    assert resolved[0].price_change_pct == -100.0
    assert resolved[0].notes == "no_pairs"


# --------------------------------------------------------------------------- #
# Human-readable text report
# --------------------------------------------------------------------------- #
async def test_text_report_written_and_updated(tmp_path):
    from src.storage.tracker import render_text_report

    txt = tmp_path / "signals.txt"
    t = SignalTracker(tmp_path / "r.db", tmp_path / "r.csv", txt)
    try:
        a = await t.record_signal(make_signal("1", price=1.0))
        assert txt.read_text(encoding="utf-8").endswith('| $BONK | PENDING\n"aping this one"\n')

        b = await t.record_signal(make_signal("2", ca="SecondCA", price=1.0))
        await t.evaluate_signal(a, 1.5)
        await t.evaluate_signal(b, 0.5)
        report = txt.read_text(encoding="utf-8")
        blocks = report.strip().split("\n\n")
        assert len(blocks) == 2
        assert blocks[0].splitlines()[0].endswith("| $BONK | NEGATIVE")   # newest (#2) first
        assert blocks[1].splitlines()[0].endswith("| $BONK | POSITIVE")
        assert blocks[1].splitlines()[1] == '"aping this one"'
        assert not (tmp_path / "signals.txt.tmp").exists()
    finally:
        t.close()
    assert render_text_report([]) == "No signals yet.\n"
