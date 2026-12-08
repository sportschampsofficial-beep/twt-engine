"""X / Twitter profile poller (cookie-session, zero cost).

Architecture
------------
* :class:`TweetSource` – a protocol: "give me the latest tweets of @handle".
  The production implementation, :class:`TwscrapeSource`, uses
  `twscrape <https://github.com/vladkens/twscrape>`_, which talks to X's
  *web* GraphQL endpoints with browser session cookies (``auth_token`` +
  ``ct0``) – no paid API. twscrape keeps an **account pool** in SQLite and
  rotates between accounts automatically, locking any account that hits a
  per-endpoint rate limit until its window resets.
* :class:`TwitterWatcher` – polls every handle in ``config/targets.json``
  with bounded concurrency + random jitter, de-duplicates tweets via an
  in-memory LRU set backed by the SQLite ``processed_tweets`` table, and
  pushes new :class:`RawTweet` objects onto an ``asyncio.Queue``.

Anti-ban measures
-----------------
* Per-handle exponential backoff with jitter on errors.
* Global pause on anything that looks like a 429 / rate-limit / lock.
* Requests spread across the poll interval (no bursts).
* First poll after start-up only *marks* existing tweets (no alert storm).
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

from src.storage.tracker import SignalTracker

log = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #
@dataclass(slots=True)
class RawTweet:
    tweet_id: str
    handle: str
    text: str
    created_at: datetime
    url: str = ""
    is_retweet: bool = False
    is_reply: bool = False
    quoted_text: str = ""

    @property
    def full_text(self) -> str:
        """Tweet text plus quoted tweet text (CAs are often in the quoted post)."""
        return f"{self.text}\n{self.quoted_text}".strip() if self.quoted_text else self.text


class TweetSource(Protocol):
    async def fetch_latest(self, handle: str, limit: int) -> list[RawTweet]: ...
    async def close(self) -> None: ...


class RateLimitedError(RuntimeError):
    """Raised by a source when X signals rate limiting / no usable account."""


# --------------------------------------------------------------------------- #
# twscrape-backed source
# --------------------------------------------------------------------------- #
def parse_accounts_env(raw: str | None) -> list[tuple[str, str, str]]:
    """Parse ``TWITTER_ACCOUNTS=user:auth_token:ct0;user2:auth_token2:ct0_2``."""
    accounts: list[tuple[str, str, str]] = []
    for entry in (raw or "").replace("\n", ";").split(";"):
        entry = entry.strip()
        if not entry:
            continue
        parts = [p.strip() for p in entry.split(":")]
        if len(parts) != 3 or not all(parts):
            log.error("Malformed TWITTER_ACCOUNTS entry (expected user:auth_token:ct0): %r",
                      entry[:12] + "…")
            continue
        accounts.append((parts[0], parts[1], parts[2]))
    return accounts


class TwscrapeSource:
    """:class:`TweetSource` implemented with twscrape's cookie-auth account pool."""

    def __init__(self, db_path: str = "data/twscrape_accounts.db",
                 proxy: str | None = None) -> None:
        # Imported lazily so tests / tooling don't require twscrape.
        from twscrape import API  # type: ignore[import-untyped]

        try:
            # raise_when_no_account: fail fast instead of blocking for up to
            # 15 min when every account is rate-limited; we back off ourselves.
            self.api = API(db_path, proxy=proxy, raise_when_no_account=True)
        except TypeError:  # older twscrape without the kwarg
            self.api = API(db_path, proxy=proxy)
        self._user_ids: dict[str, int] = {}

    async def setup_accounts(self, accounts: list[tuple[str, str, str]]) -> int:
        """Register cookie sessions in the pool. Returns number of active accounts.

        With cookies containing ``ct0`` twscrape marks the account active
        without a password login, so password/email fields are placeholders.
        """
        pool = self.api.pool
        existing = {a.username for a in await pool.get_all()}
        for username, auth_token, ct0 in accounts:
            cookies = f"auth_token={auth_token}; ct0={ct0}"
            if hasattr(pool, "add_account_cookies"):
                # twscrape >= 0.17: upsert that keeps rate-limit lock state.
                await pool.add_account_cookies(username, cookies)
                continue
            if username in existing:
                # Older twscrape: refresh cookies in case they were rotated in .env.
                await pool.delete_accounts(username)
            await pool.add_account(
                username, password="cookie-auth", email=f"{username}@cookie.invalid",
                email_password="cookie-auth", cookies=cookies,
            )
        stats = await self.api.pool.stats()
        active = int(stats.get("active", 0)) if isinstance(stats, dict) else len(accounts)
        log.info("twscrape pool ready: %s", stats)
        return active

    async def _user_id(self, handle: str) -> int:
        key = handle.lower()
        if key not in self._user_ids:
            user = await self.api.user_by_login(handle)
            if user is None:
                raise LookupError(f"X user @{handle} not found / suspended")
            self._user_ids[key] = int(user.id)
        return self._user_ids[key]

    async def fetch_latest(self, handle: str, limit: int) -> list[RawTweet]:
        try:
            uid = await self._user_id(handle)
            out: list[RawTweet] = []
            # user_tweets yields pinned tweet + timeline; limit is approximate
            # (twscrape fetches page-wise), so we also slice manually.
            async for tw in self.api.user_tweets(uid, limit=limit):
                out.append(self._convert(tw, handle))
                if len(out) >= limit:
                    break
            return out
        except Exception as exc:  # twscrape raises a variety of types
            msg = str(exc).lower()
            if type(exc).__name__ == "NoAccountError" or any(
                s in msg for s in ("429", "rate limit", "no account", "locked")
            ):
                raise RateLimitedError(str(exc)) from exc
            raise

    @staticmethod
    def _convert(tw: Any, handle: str) -> RawTweet:
        quoted = getattr(tw, "quotedTweet", None)
        created = getattr(tw, "date", None) or datetime.now(timezone.utc)
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        author = getattr(getattr(tw, "user", None), "username", None) or handle
        return RawTweet(
            tweet_id=str(tw.id),
            handle=author,
            text=getattr(tw, "rawContent", "") or "",
            created_at=created,
            url=getattr(tw, "url", "") or f"https://x.com/{author}/status/{tw.id}",
            is_retweet=getattr(tw, "retweetedTweet", None) is not None,
            is_reply=getattr(tw, "inReplyToTweetId", None) is not None,
            quoted_text=(getattr(quoted, "rawContent", "") or "") if quoted else "",
        )

    async def close(self) -> None:  # twscrape manages its own sessions per request
        return None


# --------------------------------------------------------------------------- #
# Watcher
# --------------------------------------------------------------------------- #
@dataclass(slots=True)
class WatcherConfig:
    poll_interval_seconds: float = 60.0
    tweets_per_poll: int = 20
    max_concurrent_requests: int = 2
    jitter_seconds: float = 8.0
    include_retweets: bool = False
    include_replies: bool = True
    include_quoted_text: bool = True
    skip_existing_on_start: bool = True
    max_tweet_age_minutes: float = 30.0
    backoff_base_seconds: float = 30.0
    backoff_max_seconds: float = 1800.0
    rate_limit_pause_seconds: float = 900.0

    @classmethod
    def from_mapping(cls, data: dict | None) -> "WatcherConfig":
        data = dict(data or {})
        backoff = data.pop("backoff", {}) or {}
        mapped = {f"backoff_{k}" if k in ("base_seconds", "max_seconds") else k: v
                  for k, v in backoff.items()}
        data.update(mapped)
        return cls(**{k: data[k] for k in cls.__dataclass_fields__ if k in data})


@dataclass(slots=True)
class _HandleState:
    failures: int = 0
    next_allowed: float = 0.0   # monotonic timestamp
    bootstrapped: bool = False


class SeenCache:
    """Bounded insertion-ordered set (LRU-ish) for fast tweet-id dedup."""

    def __init__(self, maxsize: int = 20_000) -> None:
        self._data: OrderedDict[str, None] = OrderedDict()
        self.maxsize = maxsize

    def __contains__(self, key: str) -> bool:
        return key in self._data

    def add(self, key: str) -> None:
        self._data[key] = None
        self._data.move_to_end(key)
        while len(self._data) > self.maxsize:
            self._data.popitem(last=False)

    def __len__(self) -> int:
        return len(self._data)


class TwitterWatcher:
    """Polls target handles and emits new tweets onto ``queue``."""

    def __init__(
        self,
        handles: list[str],
        source: TweetSource,
        tracker: SignalTracker,
        queue: asyncio.Queue[RawTweet],
        config: WatcherConfig | None = None,
    ) -> None:
        self.handles = [h.lstrip("@").strip() for h in handles if h and h.strip()]
        self.source = source
        self.tracker = tracker
        self.queue = queue
        self.config = config or WatcherConfig()
        self.seen = SeenCache()
        self._state: dict[str, _HandleState] = {h: _HandleState() for h in self.handles}
        self._global_pause_until = 0.0
        self._sem = asyncio.Semaphore(max(1, self.config.max_concurrent_requests))
        # Health tracking (read by the engine's heartbeat / stale-feed alert).
        self.started_at = datetime.now(timezone.utc)
        self.last_success_at: datetime | None = None
        self.last_error: str | None = None
        self.tweets_emitted = 0

    # ------------------------------------------------------------------ #
    # Health
    # ------------------------------------------------------------------ #
    def failing_handles(self) -> list[str]:
        """Handles whose most recent poll(s) failed."""
        return [h for h, st in self._state.items() if st.failures > 0]

    def is_rate_limit_paused(self) -> bool:
        return time.monotonic() < self._global_pause_until

    def minutes_since_success(self) -> float | None:
        """Minutes since any handle was fetched OK (None = never succeeded)."""
        if self.last_success_at is None:
            return None
        return (datetime.now(timezone.utc) - self.last_success_at).total_seconds() / 60

    # ------------------------------------------------------------------ #
    # Backoff
    # ------------------------------------------------------------------ #
    def _backoff_delay(self, failures: int) -> float:
        """Exponential backoff with full jitter: U(0.5, 1.0) * min(base*2^(n-1), max)."""
        cfg = self.config
        raw = min(cfg.backoff_base_seconds * (2 ** max(0, failures - 1)), cfg.backoff_max_seconds)
        return raw * random.uniform(0.5, 1.0)

    def _register_failure(self, handle: str, exc: Exception) -> None:
        st = self._state[handle]
        st.failures += 1
        self.last_error = f"{type(exc).__name__}: {exc}"[:300]
        delay = self._backoff_delay(st.failures)
        st.next_allowed = time.monotonic() + delay
        if isinstance(exc, RateLimitedError):
            self._global_pause_until = time.monotonic() + self.config.rate_limit_pause_seconds
            log.warning("Rate limited while polling @%s – pausing ALL polling for %ss (%s)",
                        handle, self.config.rate_limit_pause_seconds, exc)
        else:
            log.warning("Poll @%s failed (#%d): %s – backing off %.0fs",
                        handle, st.failures, exc, delay)

    # ------------------------------------------------------------------ #
    # Polling
    # ------------------------------------------------------------------ #
    async def warm_cache(self) -> None:
        """Load recent processed ids from SQLite into the in-memory set."""
        for tid in await self.tracker.recent_processed_ids(self.seen.maxsize):
            self.seen.add(tid)
        log.info("Dedup cache warmed with %d tweet ids", len(self.seen))

    def _is_relevant(self, tw: RawTweet) -> bool:
        cfg = self.config
        if tw.is_retweet and not cfg.include_retweets:
            return False
        if tw.is_reply and not cfg.include_replies:
            return False
        if cfg.max_tweet_age_minutes > 0:
            age = datetime.now(timezone.utc) - tw.created_at
            if age > timedelta(minutes=cfg.max_tweet_age_minutes):
                return False
        return True

    async def poll_handle(self, handle: str) -> int:
        """Poll a single handle. Returns the number of tweets emitted."""
        st = self._state.setdefault(handle, _HandleState())
        now = time.monotonic()
        if now < st.next_allowed or now < self._global_pause_until:
            return 0

        async with self._sem:
            # Spread requests out; avoids a recognisable burst pattern.
            if self.config.jitter_seconds > 0:
                await asyncio.sleep(random.uniform(0, self.config.jitter_seconds))
            try:
                tweets = await self.source.fetch_latest(handle, self.config.tweets_per_poll)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._register_failure(handle, exc)
                return 0

        st.failures = 0
        self.last_success_at = datetime.now(timezone.utc)
        new = [t for t in tweets if t.tweet_id not in self.seen]
        # Second-level dedup against SQLite (survives restarts / cache eviction).
        fresh: list[RawTweet] = []
        for t in new:
            if await self.tracker.is_tweet_processed(t.tweet_id):
                self.seen.add(t.tweet_id)
            else:
                fresh.append(t)

        # Mark everything as processed *before* emitting: at-most-once alerts.
        await self.tracker.mark_tweets_processed((t.tweet_id, handle) for t in fresh)
        for t in fresh:
            self.seen.add(t.tweet_id)

        if not st.bootstrapped:
            st.bootstrapped = True
            if self.config.skip_existing_on_start:
                log.info("@%s bootstrapped: %d existing tweet(s) marked as seen", handle, len(fresh))
                return 0

        emitted = 0
        # Oldest first so alerts arrive in chronological order.
        for t in sorted(fresh, key=lambda x: x.created_at):
            if not self._is_relevant(t):
                continue
            if not self.config.include_quoted_text:
                t.quoted_text = ""
            await self.queue.put(t)
            emitted += 1
        self.tweets_emitted += emitted
        if emitted:
            log.info("@%s: %d new tweet(s) queued", handle, emitted)
        return emitted

    async def poll_all(self) -> int:
        results = await asyncio.gather(
            *(self.poll_handle(h) for h in self.handles), return_exceptions=True
        )
        total = 0
        for h, r in zip(self.handles, results):
            if isinstance(r, BaseException):
                log.error("Unexpected error polling @%s: %r", h, r)
            else:
                total += r
        return total

    async def run(self, stop: asyncio.Event) -> None:
        if not self.handles:
            log.error("No target handles configured – watcher idle")
            await stop.wait()
            return
        await self.warm_cache()
        log.info("Twitter watcher started: %d handle(s), every %ss",
                 len(self.handles), self.config.poll_interval_seconds)
        while not stop.is_set():
            started = time.monotonic()
            try:
                await self.poll_all()
            except Exception:
                log.exception("Poll cycle crashed")
            # Sleep the remainder of the interval (+ small jitter).
            elapsed = time.monotonic() - started
            wait = max(1.0, self.config.poll_interval_seconds - elapsed) + random.uniform(0, 3)
            try:
                await asyncio.wait_for(stop.wait(), timeout=wait)
            except asyncio.TimeoutError:
                pass
        log.info("Twitter watcher stopped")


def build_source_from_env() -> TwscrapeSource:
    """Factory used by the engine (reads TWSCRAPE_DB_PATH / TWITTER_PROXY)."""
    return TwscrapeSource(
        db_path=os.getenv("TWSCRAPE_DB_PATH", "data/twscrape_accounts.db"),
        proxy=os.getenv("TWITTER_PROXY") or None,
    )
