"""SQLite + CSV signal recorder.

* **SQLite** (``data/signals.db``) is the source of truth: one row per
  (tweet, token) signal, updated in place when the evaluator resolves it.
  A second table, ``processed_tweets``, backs the watcher's de-duplication.
* **CSV** (``data/signals.csv``) is an append-only event log for easy
  spreadsheet viewing: a ``SIGNAL`` row is appended when a signal is created
  and an ``EVALUATED`` row (same ``signal_id``) when its outcome is known.
  :meth:`SignalTracker.export_snapshot` writes a de-duplicated one-row-per-
  signal export at any time (``python -m src.storage.tracker export``).

sqlite3 is synchronous; every public coroutine runs the blocking work in a
worker thread (``asyncio.to_thread``) behind a lock so the event loop never
stalls and writes are serialised.
"""

from __future__ import annotations

import asyncio
import csv
import sqlite3
import sys
import threading
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from pathlib import Path
from typing import Any, Iterable


class Outcome(StrEnum):
    PENDING = "PENDING"
    POSITIVE = "POSITIVE"   # UP
    NEGATIVE = "NEGATIVE"   # DOWN
    NEUTRAL = "NEUTRAL"


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    """ISO-8601 UTC with seconds precision and explicit ``+00:00``."""
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def compute_outcome(
    entry_price: float, current_price: float, threshold_pct: float = 2.0
) -> tuple[float, Outcome]:
    """Percentage change and UP/DOWN/NEUTRAL classification.

    ``pct = ((current - entry) / entry) * 100``

    * ``pct >= +threshold`` -> POSITIVE
    * ``pct <= -threshold`` -> NEGATIVE
    * otherwise             -> NEUTRAL

    Raises:
        ValueError: if ``entry_price`` is not strictly positive.
    """
    if entry_price is None or entry_price <= 0:
        raise ValueError(f"entry_price must be > 0, got {entry_price!r}")
    pct = ((current_price - entry_price) / entry_price) * 100.0
    pct = round(pct, 4)  # avoid float noise like 1.9999999 at the boundary
    if pct >= threshold_pct:
        return pct, Outcome.POSITIVE
    if pct <= -threshold_pct:
        return pct, Outcome.NEGATIVE
    return pct, Outcome.NEUTRAL


@dataclass(slots=True)
class Signal:
    """A new signal to record (pre-evaluation)."""

    tweet_id: str
    influencer_handle: str
    tweet_text: str
    token_symbol: str
    contract_address: str
    entry_price_usd: float
    chain_id: str = ""
    pair_address: str = ""
    detection_type: str = ""
    liquidity_usd: float | None = None
    dex_url: str = ""
    timestamp: str = ""  # ISO-8601 UTC; filled automatically when empty


@dataclass(slots=True)
class SignalRecord:
    """A row of the ``signals`` table."""

    id: int
    timestamp: str
    tweet_id: str
    influencer_handle: str
    tweet_text: str
    token_symbol: str
    contract_address: str
    chain_id: str
    pair_address: str
    detection_type: str
    liquidity_usd: float | None
    entry_price_usd: float
    evaluation_timestamp: str | None
    eval_price_usd: float | None
    price_change_pct: float | None
    outcome: str
    eval_attempts: int
    notes: str | None
    dex_url: str


CSV_COLUMNS: list[str] = [
    "event",
    "signal_id",
    "timestamp",
    "tweet_id",
    "influencer_handle",
    "tweet_text",
    "token_symbol",
    "contract_address",
    "chain_id",
    "pair_address",
    "detection_type",
    "liquidity_usd",
    "entry_price_usd",
    "evaluation_timestamp",
    "eval_price_usd",
    "price_change_pct",
    "outcome",
    "notes",
    "dex_url",
]

def _fmt_price(v: float | None) -> str:
    if v is None:
        return "n/a"
    if v >= 1:
        return f"${v:,.4f}"
    return f"${v:.10f}".rstrip("0").rstrip(".") if v >= 1e-10 else f"${v:.3e}"


def _fmt_money(v: float | None) -> str:
    if v is None:
        return "n/a"
    for div, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if abs(v) >= div:
            return f"${v / div:.1f}{suffix}"
    return f"${v:,.0f}"


def _fmt_ts(ts: str | None) -> str:
    if not ts:
        return "n/a"
    try:
        return datetime.fromisoformat(ts).strftime("%Y-%m-%d %H:%M UTC")
    except ValueError:
        return ts


_RESULT_LABEL = {
    Outcome.POSITIVE.value: "UP",
    Outcome.NEGATIVE.value: "DOWN",
    Outcome.NEUTRAL.value: "NEUTRAL",
    Outcome.PENDING.value: "PENDING",
}


def render_text_report(records: list["SignalRecord"], now: datetime | None = None) -> str:
    """Plain-text report of all signals, newest first, with a summary header.

    Pure function (no I/O) so it can be unit-tested and reused.
    """
    now = now or utc_now()
    counts = {o.value: 0 for o in Outcome}
    for r in records:
        counts[r.outcome] = counts.get(r.outcome, 0) + 1
    resolved = counts["POSITIVE"] + counts["NEGATIVE"] + counts["NEUTRAL"]
    win = f"{100 * counts['POSITIVE'] / resolved:.0f}%" if resolved else "n/a"
    line = "=" * 78

    out = [
        "TWT-MEME-ENGINE  SIGNAL LOG",
        f"Last updated: {now.strftime('%Y-%m-%d %H:%M:%S UTC')}",
        f"Total {len(records)} | UP {counts['POSITIVE']} | DOWN {counts['NEGATIVE']} | "
        f"NEUTRAL {counts['NEUTRAL']} | PENDING {counts['PENDING']} | Win rate {win}",
        line,
    ]
    if not records:
        out += ["", "No signals recorded yet."]
    for r in sorted(records, key=lambda x: x.id, reverse=True):
        label = _RESULT_LABEL.get(r.outcome, r.outcome)
        if r.outcome == Outcome.PENDING.value:
            result = "PENDING (waiting for evaluation)"
        else:
            pct = f"{r.price_change_pct:+.2f}%" if r.price_change_pct is not None else "n/a"
            result = (f"{label} {pct}  (price {_fmt_price(r.eval_price_usd)} "
                      f"at {_fmt_ts(r.evaluation_timestamp)})")
            if r.notes:
                result += f"  [{r.notes}]"
        detected = "Direct CA" if r.detection_type == "DIRECT_CA" else "Ticker match"
        tweet = " ".join(r.tweet_text.split())
        if len(tweet) > 200:
            tweet = tweet[:199] + "..."
        out += [
            "",
            f"#{r.id}  {_fmt_ts(r.timestamp)}  @{r.influencer_handle}  "
            f"${r.token_symbol} ({r.chain_id or '?'})  {detected}",
            f"    CA:        {r.contract_address}",
            f"    Entry:     {_fmt_price(r.entry_price_usd)}   Liquidity: {_fmt_money(r.liquidity_usd)}",
            f"    Result:    {result}",
            f"    Tweet:     https://x.com/{r.influencer_handle}/status/{r.tweet_id}",
            f"    Text:      {tweet}",
            f"    Chart:     {r.dex_url or 'n/a'}",
        ]
    return "\n".join(out) + "\n"


_SCHEMA = """
CREATE TABLE IF NOT EXISTS signals (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp            TEXT    NOT NULL,
    tweet_id             TEXT    NOT NULL,
    influencer_handle    TEXT    NOT NULL,
    tweet_text           TEXT    NOT NULL,
    token_symbol         TEXT    NOT NULL,
    contract_address     TEXT    NOT NULL,
    chain_id             TEXT    NOT NULL DEFAULT '',
    pair_address         TEXT    NOT NULL DEFAULT '',
    detection_type       TEXT    NOT NULL DEFAULT '',
    liquidity_usd        REAL,
    entry_price_usd      REAL    NOT NULL,
    evaluation_timestamp TEXT,
    eval_price_usd       REAL,
    price_change_pct     REAL,
    outcome              TEXT    NOT NULL DEFAULT 'PENDING',
    eval_attempts        INTEGER NOT NULL DEFAULT 0,
    notes                TEXT,
    dex_url              TEXT    NOT NULL DEFAULT '',
    UNIQUE (tweet_id, contract_address)
);
CREATE INDEX IF NOT EXISTS idx_signals_outcome_ts ON signals (outcome, timestamp);
CREATE INDEX IF NOT EXISTS idx_signals_handle ON signals (influencer_handle);

CREATE TABLE IF NOT EXISTS processed_tweets (
    tweet_id          TEXT PRIMARY KEY,
    influencer_handle TEXT NOT NULL,
    processed_at      TEXT NOT NULL
);
"""


class SignalTracker:
    """Async-friendly SQLite + CSV signal store."""

    def __init__(self, db_path: str | Path = "data/signals.db",
                 csv_path: str | Path = "data/signals.csv",
                 txt_path: str | Path | None = None) -> None:
        self.db_path = Path(db_path)
        self.csv_path = Path(csv_path)
        # Optional human-readable report, rewritten after every change.
        self.txt_path = Path(txt_path) if txt_path else None
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.csv_path.parent.mkdir(parents=True, exist_ok=True)
        # check_same_thread=False: we access the connection from worker
        # threads, but always under self._lock, so this is safe.
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.executescript(_SCHEMA)
        self._lock = threading.Lock()
        self._ensure_csv_header()

    # ------------------------------------------------------------------ #
    # Lifecycle
    # ------------------------------------------------------------------ #
    def close(self) -> None:
        with self._lock:
            self._conn.close()

    async def _run(self, fn, *args):
        """Run a blocking DB function in a thread, serialised by the lock."""
        def _locked():
            with self._lock:
                return fn(*args)
        return await asyncio.to_thread(_locked)

    # ------------------------------------------------------------------ #
    # CSV helpers
    # ------------------------------------------------------------------ #
    def _ensure_csv_header(self) -> None:
        if not self.csv_path.exists() or self.csv_path.stat().st_size == 0:
            with self.csv_path.open("w", newline="", encoding="utf-8") as fh:
                csv.writer(fh).writerow(CSV_COLUMNS)

    def _append_csv(self, event: str, rec: SignalRecord) -> None:
        row = self._csv_row(event, rec)
        with self.csv_path.open("a", newline="", encoding="utf-8") as fh:
            csv.DictWriter(fh, fieldnames=CSV_COLUMNS).writerow(row)

    @staticmethod
    def _csv_row(event: str, rec: SignalRecord) -> dict[str, Any]:
        data = asdict(rec)
        data["signal_id"] = data.pop("id")
        data["event"] = event
        # Keep each CSV record on one line for spreadsheet friendliness.
        data["tweet_text"] = " ".join(str(data["tweet_text"]).split())
        return {k: ("" if data.get(k) is None else data.get(k)) for k in CSV_COLUMNS}

    # ------------------------------------------------------------------ #
    # Human-readable text report
    # ------------------------------------------------------------------ #
    def _write_txt_sync(self) -> None:
        """Rewrite ``txt_path`` (newest signal first). Never raises."""
        if not self.txt_path:
            return
        try:
            report = render_text_report(self._all_sync())
            # Write to a temp file then rename, so a reader (e.g. the laptop
            # sync script) never sees a half-written file.
            tmp = self.txt_path.with_suffix(self.txt_path.suffix + ".tmp")
            tmp.write_text(report, encoding="utf-8")
            tmp.replace(self.txt_path)
        except OSError:
            pass  # the report is a convenience; never break signal recording

    # ------------------------------------------------------------------ #
    # Sync implementations (run inside worker thread)
    # ------------------------------------------------------------------ #
    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> SignalRecord:
        return SignalRecord(**{f.name: row[f.name] for f in fields(SignalRecord)})

    def _get_sync(self, signal_id: int) -> SignalRecord | None:
        row = self._conn.execute("SELECT * FROM signals WHERE id = ?", (signal_id,)).fetchone()
        return self._row_to_record(row) if row else None

    def _record_sync(self, sig: Signal) -> SignalRecord | None:
        ts = sig.timestamp or iso(utc_now())
        try:
            cur = self._conn.execute(
                """INSERT INTO signals (timestamp, tweet_id, influencer_handle, tweet_text,
                       token_symbol, contract_address, chain_id, pair_address, detection_type,
                       liquidity_usd, entry_price_usd, outcome, dex_url)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (ts, sig.tweet_id, sig.influencer_handle.lstrip("@"), sig.tweet_text,
                 sig.token_symbol, sig.contract_address, sig.chain_id, sig.pair_address,
                 sig.detection_type, sig.liquidity_usd, sig.entry_price_usd,
                 Outcome.PENDING.value, sig.dex_url),
            )
        except sqlite3.IntegrityError:
            return None  # same token already recorded for this tweet
        rec = self._get_sync(int(cur.lastrowid))
        assert rec is not None
        self._append_csv("SIGNAL", rec)
        self._write_txt_sync()
        return rec

    def _pending_sync(self, cutoff_iso: str) -> list[SignalRecord]:
        rows = self._conn.execute(
            "SELECT * FROM signals WHERE outcome = ? AND timestamp <= ? ORDER BY timestamp",
            (Outcome.PENDING.value, cutoff_iso),
        ).fetchall()
        return [self._row_to_record(r) for r in rows]

    def _update_eval_sync(self, signal_id: int, eval_price: float | None, pct: float,
                          outcome: Outcome, eval_ts: str, notes: str | None) -> SignalRecord | None:
        self._conn.execute(
            """UPDATE signals SET evaluation_timestamp = ?, eval_price_usd = ?,
                   price_change_pct = ?, outcome = ?, notes = COALESCE(?, notes),
                   eval_attempts = eval_attempts + 1
               WHERE id = ? AND outcome = ?""",
            (eval_ts, eval_price, pct, outcome.value, notes, signal_id, Outcome.PENDING.value),
        )
        rec = self._get_sync(signal_id)
        if rec is not None and rec.outcome == outcome.value:
            self._append_csv("EVALUATED", rec)
            self._write_txt_sync()
        return rec

    def _bump_attempts_sync(self, signal_id: int, note: str | None) -> int:
        self._conn.execute(
            "UPDATE signals SET eval_attempts = eval_attempts + 1, notes = COALESCE(?, notes) "
            "WHERE id = ?", (note, signal_id),
        )
        row = self._conn.execute(
            "SELECT eval_attempts FROM signals WHERE id = ?", (signal_id,)
        ).fetchone()
        return int(row[0]) if row else 0

    def _is_processed_sync(self, tweet_id: str) -> bool:
        return self._conn.execute(
            "SELECT 1 FROM processed_tweets WHERE tweet_id = ?", (tweet_id,)
        ).fetchone() is not None

    def _mark_processed_sync(self, items: list[tuple[str, str]]) -> None:
        now = iso(utc_now())
        self._conn.executemany(
            "INSERT OR IGNORE INTO processed_tweets (tweet_id, influencer_handle, processed_at) "
            "VALUES (?,?,?)",
            [(tid, h.lstrip("@"), now) for tid, h in items],
        )

    def _recent_processed_sync(self, limit: int) -> list[str]:
        rows = self._conn.execute(
            "SELECT tweet_id FROM processed_tweets ORDER BY processed_at DESC LIMIT ?", (limit,)
        ).fetchall()
        return [r[0] for r in rows]

    def _all_sync(self) -> list[SignalRecord]:
        rows = self._conn.execute("SELECT * FROM signals ORDER BY id").fetchall()
        return [self._row_to_record(r) for r in rows]

    def _stats_sync(self) -> dict[str, Any]:
        rows = self._conn.execute(
            "SELECT outcome, COUNT(*), AVG(price_change_pct) FROM signals GROUP BY outcome"
        ).fetchall()
        by_outcome = {r[0]: {"count": r[1], "avg_change_pct": r[2]} for r in rows}
        resolved = sum(v["count"] for k, v in by_outcome.items() if k != Outcome.PENDING.value)
        wins = by_outcome.get(Outcome.POSITIVE.value, {}).get("count", 0)
        handles = self._conn.execute(
            """SELECT influencer_handle,
                      COUNT(*) AS total,
                      SUM(outcome = 'POSITIVE') AS wins,
                      SUM(outcome = 'NEGATIVE') AS losses,
                      AVG(CASE WHEN outcome != 'PENDING' THEN price_change_pct END) AS avg_pct
               FROM signals GROUP BY influencer_handle ORDER BY total DESC"""
        ).fetchall()
        return {
            "by_outcome": by_outcome,
            "resolved": resolved,
            "win_rate_pct": round(100.0 * wins / resolved, 2) if resolved else None,
            "by_handle": [dict(r) for r in handles],
        }

    def _window_sync(self, since_iso: str) -> dict[str, int]:
        row = self._conn.execute(
            """SELECT COUNT(*),
                      COALESCE(SUM(outcome = 'POSITIVE'), 0),
                      COALESCE(SUM(outcome = 'NEGATIVE'), 0),
                      COALESCE(SUM(outcome = 'NEUTRAL'), 0),
                      COALESCE(SUM(outcome = 'PENDING'), 0)
               FROM signals WHERE timestamp >= ?""", (since_iso,),
        ).fetchone()
        return dict(zip(("total", "positive", "negative", "neutral", "pending"),
                        (int(x) for x in row)))

    # ------------------------------------------------------------------ #
    # Public async API
    # ------------------------------------------------------------------ #
    async def record_signal(self, signal: Signal) -> SignalRecord | None:
        """Insert a PENDING signal; returns None if it was a duplicate."""
        return await self._run(self._record_sync, signal)

    async def get_signal(self, signal_id: int) -> SignalRecord | None:
        return await self._run(self._get_sync, signal_id)

    async def get_pending_signals(self, older_than: timedelta,
                                  now: datetime | None = None) -> list[SignalRecord]:
        """PENDING signals whose ``timestamp`` is at least ``older_than`` ago."""
        cutoff = iso((now or utc_now()) - older_than)
        return await self._run(self._pending_sync, cutoff)

    async def update_evaluation(
        self,
        signal_id: int,
        eval_price: float | None,
        price_change_pct: float,
        outcome: Outcome,
        *,
        eval_timestamp: datetime | None = None,
        notes: str | None = None,
    ) -> SignalRecord | None:
        """Resolve a PENDING signal and append an ``EVALUATED`` row to the CSV.

        Idempotent: a signal that is no longer PENDING is not modified.
        """
        ts = iso(eval_timestamp or utc_now())
        return await self._run(self._update_eval_sync, signal_id, eval_price,
                               price_change_pct, outcome, ts, notes)

    async def evaluate_signal(
        self, rec: SignalRecord, current_price: float, threshold_pct: float = 2.0,
        *, eval_timestamp: datetime | None = None,
    ) -> SignalRecord | None:
        """Convenience: compute outcome from ``current_price`` and persist it."""
        pct, outcome = compute_outcome(rec.entry_price_usd, current_price, threshold_pct)
        return await self.update_evaluation(rec.id, current_price, pct, outcome,
                                            eval_timestamp=eval_timestamp)

    async def bump_attempts(self, signal_id: int, note: str | None = None) -> int:
        """Increment the failed-evaluation counter; returns the new count."""
        return await self._run(self._bump_attempts_sync, signal_id, note)

    async def is_tweet_processed(self, tweet_id: str) -> bool:
        return await self._run(self._is_processed_sync, str(tweet_id))

    async def mark_tweets_processed(self, items: Iterable[tuple[str, str]]) -> None:
        """Mark ``(tweet_id, handle)`` pairs as processed (idempotent)."""
        batch = [(str(t), h) for t, h in items]
        if batch:
            await self._run(self._mark_processed_sync, batch)

    async def recent_processed_ids(self, limit: int = 5000) -> list[str]:
        """Most recent processed tweet ids – used to warm the in-memory cache."""
        return await self._run(self._recent_processed_sync, limit)

    async def all_signals(self) -> list[SignalRecord]:
        return await self._run(self._all_sync)

    async def window_stats(self, since: datetime) -> dict[str, int]:
        """Outcome counts for signals created at or after ``since``."""
        return await self._run(self._window_sync, iso(since))

    async def stats(self) -> dict[str, Any]:
        return await self._run(self._stats_sync)

    async def export_snapshot(self, path: str | Path) -> Path:
        """Write one row per signal (current state) to ``path``."""
        out = Path(path)
        records = await self.all_signals()

        def _write() -> None:
            out.parent.mkdir(parents=True, exist_ok=True)
            with out.open("w", newline="", encoding="utf-8") as fh:
                w = csv.DictWriter(fh, fieldnames=CSV_COLUMNS)
                w.writeheader()
                for rec in records:
                    w.writerow(self._csv_row("SNAPSHOT", rec))

        await asyncio.to_thread(_write)
        return out


# --------------------------------------------------------------------------- #
# Tiny CLI:  python -m src.storage.tracker [stats|export [path]]
# --------------------------------------------------------------------------- #
async def _cli(argv: list[str]) -> int:
    import json

    tracker = SignalTracker()
    try:
        cmd = argv[0] if argv else "stats"
        if cmd == "stats":
            print(json.dumps(await tracker.stats(), indent=2, default=str))
        elif cmd == "export":
            path = argv[1] if len(argv) > 1 else "data/signals_snapshot.csv"
            print(f"Wrote {await tracker.export_snapshot(path)}")
        else:
            print("usage: python -m src.storage.tracker [stats|export [path]]")
            return 2
        return 0
    finally:
        tracker.close()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_cli(sys.argv[1:])))
