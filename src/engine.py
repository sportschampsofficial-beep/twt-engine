"""twt-meme-engine – central async orchestrator.

Pipeline::

    TwitterWatcher ──► asyncio.Queue[RawTweet] ──► N workers
                                                     │
                       parse_tweet (CA / $TICKER) ◄──┘
                                │
                DexScreener resolve (token or search)
                                │
                      SafetyGate (liquidity / FOMO)
                                │ pass
                 SignalTracker.record_signal (SQLite + CSV)
                                │
                     TelegramNotifier.send(alert)

    OutcomeEvaluator (background) ─► re-price after N minutes ─► UP / DOWN / NEUTRAL

Run:  ``python src/engine.py``  (or ``python -m src.engine``)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

# Allow `python src/engine.py` from the project root (adds root to sys.path).
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import yaml  # noqa: E402
from dotenv import load_dotenv  # noqa: E402

from src.intelligence.dexi import DexScreenerClient, DexScreenerError, PairInfo  # noqa: E402
from src.intelligence.evaluator import EvaluatorConfig, OutcomeEvaluator  # noqa: E402
from src.intelligence.safety import SafetyConfig, SafetyGate, SafetyVerdict  # noqa: E402
from src.notifications.telegram import (  # noqa: E402
    TelegramNotifier,
    format_heartbeat,
    format_outcome_update,
    format_recovered,
    format_signal_alert,
    format_stale_alert,
    format_startup,
)
from src.storage.tracker import Signal, SignalRecord, SignalTracker  # noqa: E402
from src.twitter.parser import DetectionType, TokenCandidate, parse_tweet  # noqa: E402
from src.twitter.watcher import (  # noqa: E402
    RawTweet,
    TweetSource,
    TwitterWatcher,
    WatcherConfig,
    build_source_from_env,
    parse_accounts_env,
)

log = logging.getLogger("engine")


# --------------------------------------------------------------------------- #
# Configuration loading
# --------------------------------------------------------------------------- #
def _resolve(path: str | Path) -> Path:
    p = Path(path)
    return p if p.is_absolute() else PROJECT_ROOT / p


def load_settings(path: str | Path) -> dict[str, Any]:
    p = _resolve(path)
    if not p.exists():
        log.warning("Settings file %s missing – using built-in defaults", p)
        return {}
    with p.open(encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{p} must contain a YAML mapping")
    return data


def load_targets(path: str | Path) -> list[str]:
    """Accepts either ``["a", "b"]`` or ``{"handles": ["a", "b"]}``."""
    p = _resolve(path)
    with p.open(encoding="utf-8") as fh:
        data = json.load(fh)
    handles = data.get("handles", []) if isinstance(data, dict) else data
    if not isinstance(handles, list):
        raise ValueError(f"{p}: expected a list of handles")
    # De-dupe case-insensitively, keep order.
    seen: set[str] = set()
    out: list[str] = []
    for h in handles:
        h = str(h).strip().lstrip("@")
        if h and h.lower() not in seen:
            seen.add(h.lower())
            out.append(h)
    return out


def setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)-28s | %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )
    # twscrape / aiohttp are chatty at DEBUG.
    for noisy in ("httpx", "twscrape", "aiohttp.access"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


# --------------------------------------------------------------------------- #
# Signal processing
# --------------------------------------------------------------------------- #
@dataclass(slots=True)
class ProcessResult:
    candidate: TokenCandidate
    pair: PairInfo | None
    verdict: SafetyVerdict | None
    record: SignalRecord | None


class SignalProcessor:
    """tweet -> parse -> resolve -> gate -> record -> notify."""

    def __init__(
        self,
        *,
        dex: DexScreenerClient,
        gate: SafetyGate,
        tracker: SignalTracker,
        notifier: TelegramNotifier,
        parser_cfg: dict[str, Any],
    ) -> None:
        self.dex = dex
        self.gate = gate
        self.tracker = tracker
        self.notifier = notifier
        self.ignored_tickers: list[str] = list(parser_cfg.get("ignored_tickers") or [])
        self.max_candidates = int(parser_cfg.get("max_candidates_per_tweet", 5))
        self.tickers_with_ca = bool(parser_cfg.get("resolve_tickers_when_ca_present", False))
        # Token-level cooldown: one alert per token per process lifetime
        # window – avoids 5 alerts when 5 influencers shill the same CA.
        self._recent_tokens: dict[str, float] = {}
        self.token_cooldown_seconds = float(parser_cfg.get("token_cooldown_seconds", 600))

    async def _resolve(self, cand: TokenCandidate) -> PairInfo | None:
        chains = self.gate.config.allowed_chains or None
        if cand.detection_type is DetectionType.DIRECT_CA:
            return await self.dex.best_pair_for_token(cand.value, chains)
        return await self.dex.best_pair_for_ticker(cand.value, chains)

    def _on_cooldown(self, address: str) -> bool:
        loop_now = asyncio.get_running_loop().time()
        key = address.lower() if address.startswith("0x") else address
        last = self._recent_tokens.get(key)
        if last is not None and loop_now - last < self.token_cooldown_seconds:
            return True
        self._recent_tokens[key] = loop_now
        return False

    async def process(self, tweet: RawTweet) -> list[ProcessResult]:
        parsed = parse_tweet(tweet.full_text, self.ignored_tickers)
        if not parsed.has_signals:
            log.debug("@%s %s: no token mentions", tweet.handle, tweet.tweet_id)
            return []

        candidates = parsed.candidates(
            include_tickers_when_ca_present=self.tickers_with_ca,
            max_candidates=self.max_candidates,
        )
        log.info("@%s tweet %s -> %d candidate(s): %s", tweet.handle, tweet.tweet_id,
                 len(candidates), ", ".join(c.value[:12] for c in candidates))

        results: list[ProcessResult] = []
        for cand in candidates:
            try:
                pair = await self._resolve(cand)
            except DexScreenerError as exc:
                log.warning("DexScreener lookup failed for %s: %s", cand.value, exc)
                results.append(ProcessResult(cand, None, None, None))
                continue

            verdict = self.gate.evaluate(pair)
            label = pair.base_symbol if pair else cand.value
            if not verdict.passed or pair is None:
                log.info("  ✗ %s %s", label, verdict.summary())
                results.append(ProcessResult(cand, pair, verdict, None))
                continue

            if self._on_cooldown(pair.base_address):
                log.info("  ↺ %s already alerted recently – skipping", label)
                results.append(ProcessResult(cand, pair, verdict, None))
                continue

            record = await self.tracker.record_signal(
                Signal(
                    tweet_id=tweet.tweet_id,
                    influencer_handle=tweet.handle,
                    tweet_text=tweet.full_text,
                    token_symbol=pair.base_symbol,
                    contract_address=pair.base_address,
                    entry_price_usd=float(pair.price_usd or 0.0),
                    chain_id=pair.chain_id,
                    pair_address=pair.pair_address,
                    detection_type=cand.detection_type.value,
                    liquidity_usd=pair.liquidity_usd,
                    dex_url=pair.chart_url,
                )
            )
            if record is None:
                log.info("  = %s already recorded for this tweet", label)
                results.append(ProcessResult(cand, pair, verdict, None))
                continue

            log.info("  ✓ SIGNAL #%d %s %s liq=$%.0f price=$%.10g", record.id, label,
                     pair.base_address, pair.liquidity_usd, pair.price_usd or 0)
            await self.notifier.send(
                format_signal_alert(
                    handle=tweet.handle,
                    tweet_id=tweet.tweet_id,
                    tweet_text=tweet.full_text,
                    pair=pair,
                    detection_type=cand.detection_type.value,
                    verdict=verdict,
                    signal_id=record.id,
                )
            )
            results.append(ProcessResult(cand, pair, verdict, record))
        return results


# --------------------------------------------------------------------------- #
# Engine
# --------------------------------------------------------------------------- #
class Engine:
    def __init__(self, settings: dict[str, Any], handles: list[str],
                 source: TweetSource, *, dry_run: bool = False, accounts: int = 0) -> None:
        self.settings = settings
        self.dry_run = dry_run
        self.accounts = accounts
        storage = settings.get("storage", {}) or {}
        dex_cfg = settings.get("dexscreener", {}) or {}
        eng_cfg = settings.get("engine", {}) or {}

        txt = storage.get("txt_path", "data/signals.txt")
        self.tracker = SignalTracker(
            _resolve(storage.get("db_path", "data/signals.db")),
            _resolve(storage.get("csv_path", "data/signals.csv")),
            _resolve(txt) if txt else None,
        )
        self.dex = DexScreenerClient(
            base_url=dex_cfg.get("base_url", "https://api.dexscreener.com"),
            timeout_seconds=float(dex_cfg.get("timeout_seconds", 10)),
            max_retries=int(dex_cfg.get("max_retries", 3)),
            requests_per_minute=int(dex_cfg.get("requests_per_minute", 250)),
        )
        self.notifier = TelegramNotifier(
            None if dry_run else os.getenv("TELEGRAM_BOT_TOKEN"),
            None if dry_run else os.getenv("TELEGRAM_CHAT_ID"),
        )
        self.gate = SafetyGate(SafetyConfig.from_mapping(settings.get("safety")))
        self.processor = SignalProcessor(
            dex=self.dex, gate=self.gate, tracker=self.tracker, notifier=self.notifier,
            parser_cfg=settings.get("parser", {}) or {},
        )

        self.queue: asyncio.Queue[RawTweet] = asyncio.Queue(
            maxsize=int(eng_cfg.get("queue_maxsize", 1000))
        )
        self.worker_count = max(1, int(eng_cfg.get("worker_count", 3)))
        # 24/7 health monitoring (0 disables each feature).
        self.heartbeat_hours = float(eng_cfg.get("heartbeat_hours", 6))
        self.stale_alert_minutes = float(eng_cfg.get("stale_alert_minutes", 30))
        self.startup_message = bool(eng_cfg.get("startup_message", True))
        self.source = source
        self.watcher = TwitterWatcher(
            handles, source, self.tracker, self.queue,
            WatcherConfig.from_mapping(settings.get("twitter")),
        )

        ev_raw = settings.get("evaluator", {}) or {}
        self.eval_cfg = EvaluatorConfig.from_mapping(ev_raw)
        self.evaluator = OutcomeEvaluator(
            self.tracker, self.dex, self.eval_cfg,
            on_outcome=self._notify_outcome if ev_raw.get("notify_outcomes", True) else None,
        )
        self.stop = asyncio.Event()

    async def _notify_outcome(self, rec: SignalRecord) -> None:
        await self.notifier.send(format_outcome_update(rec, self.eval_cfg.evaluation_delay_minutes))

    async def _sleep_or_stop(self, seconds: float) -> bool:
        """Sleep up to ``seconds``; returns True if a stop was requested."""
        try:
            await asyncio.wait_for(self.stop.wait(), timeout=seconds)
            return True
        except asyncio.TimeoutError:
            return False

    async def _monitor(self) -> None:
        """Startup ping, periodic heartbeat and stale-X-feed alerting.

        Runs once a minute. The stale alert fires once when no X fetch has
        succeeded for ``stale_alert_minutes`` (typically: cookies expired or
        the burner got locked) and a recovery message is sent when it heals.
        """
        started = datetime.now(timezone.utc)
        if self.startup_message:
            await self.notifier.send(format_startup(
                handles=len(self.watcher.handles), accounts=self.accounts,
                eval_delay_minutes=self.eval_cfg.evaluation_delay_minutes,
                dry_run_note="dry-run: alerts are logged only" if self.dry_run else "",
            ))
        next_beat = (started + timedelta(hours=self.heartbeat_hours)
                     if self.heartbeat_hours > 0 else None)
        stale_since: datetime | None = None

        while not await self._sleep_or_stop(60):
            now = datetime.now(timezone.utc)
            try:
                # --- stale feed detection ------------------------------------
                if self.stale_alert_minutes > 0:
                    mins = self.watcher.minutes_since_success()
                    # Never succeeded: measure from start-up instead.
                    age = mins if mins is not None else (now - started).total_seconds() / 60
                    if age >= self.stale_alert_minutes and stale_since is None:
                        stale_since = now - timedelta(minutes=age)
                        log.error("X feed stale for %.0f min – alerting", age)
                        await self.notifier.send(format_stale_alert(mins, self.watcher.last_error))
                    elif mins is not None and mins < 5 and stale_since is not None:
                        down = (now - stale_since).total_seconds() / 60
                        log.info("X feed recovered after %.0f min", down)
                        await self.notifier.send(format_recovered(down))
                        stale_since = None

                # --- heartbeat ------------------------------------------------
                if next_beat is not None and now >= next_beat:
                    window_h = max(24.0, self.heartbeat_hours)
                    window = await self.tracker.window_stats(now - timedelta(hours=window_h))
                    await self.notifier.send(format_heartbeat(
                        uptime_hours=(now - started).total_seconds() / 3600,
                        window_hours=window_h,
                        window=window,
                        minutes_since_success=self.watcher.minutes_since_success(),
                        failing_handles=self.watcher.failing_handles(),
                        rate_limited=self.watcher.is_rate_limit_paused(),
                        tweets_seen=self.watcher.tweets_emitted,
                    ))
                    next_beat = now + timedelta(hours=self.heartbeat_hours)
            except Exception:
                log.exception("Monitor iteration failed")

    async def _worker(self, idx: int) -> None:
        while True:
            tweet = await self.queue.get()
            try:
                await self.processor.process(tweet)
            except Exception:
                log.exception("Worker %d failed processing tweet %s", idx, tweet.tweet_id)
            finally:
                self.queue.task_done()

    def _install_signal_handlers(self) -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, self._request_stop, sig)
            except (NotImplementedError, RuntimeError):  # Windows
                signal.signal(sig, lambda *_: self._request_stop(sig))

    def _request_stop(self, sig: Any) -> None:
        if not self.stop.is_set():
            log.info("Received %s – shutting down gracefully…", getattr(sig, "name", sig))
            self.stop.set()

    async def run(self) -> None:
        self._install_signal_handlers()
        workers = [asyncio.create_task(self._worker(i), name=f"worker-{i}")
                   for i in range(self.worker_count)]
        daemons = [
            asyncio.create_task(self.watcher.run(self.stop), name="twitter-watcher"),
            asyncio.create_task(self.evaluator.run(self.stop), name="outcome-evaluator"),
            asyncio.create_task(self._monitor(), name="health-monitor"),
        ]
        log.info("Engine running – %d handle(s), %d worker(s). Ctrl+C to stop.",
                 len(self.watcher.handles), self.worker_count)
        try:
            # If a daemon dies unexpectedly, stop the whole engine (fail loud).
            done, _ = await asyncio.wait(
                [*daemons, asyncio.create_task(self.stop.wait())],
                return_when=asyncio.FIRST_COMPLETED,
            )
            for t in done:
                if t in daemons and t.exception():
                    log.error("Daemon %s crashed: %r", t.get_name(), t.exception())
            self.stop.set()
            await asyncio.gather(*daemons, return_exceptions=True)
            # Drain queued tweets (bounded wait) so nothing in-flight is lost.
            try:
                await asyncio.wait_for(self.queue.join(), timeout=30)
            except asyncio.TimeoutError:
                log.warning("Shutdown: %d tweet(s) left unprocessed", self.queue.qsize())
        finally:
            for w in workers:
                w.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
            await self.aclose()

    async def aclose(self) -> None:
        await self.dex.close()
        await self.notifier.close()
        await self.source.close()
        self.tracker.close()
        log.info("Engine stopped")


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Zero-cost X -> meme-coin signal engine")
    ap.add_argument("--settings", default=os.getenv("SETTINGS_PATH", "config/settings.yaml"))
    ap.add_argument("--targets", default=os.getenv("TARGETS_PATH", "config/targets.json"))
    ap.add_argument("--dry-run", action="store_true",
                    help="never send Telegram messages (alerts are logged)")
    ap.add_argument("--stats", action="store_true", help="print performance stats and exit")
    ap.add_argument("--evaluate-once", action="store_true",
                    help="run one evaluator pass over due signals and exit")
    return ap.parse_args(argv)


async def amain(argv: list[str] | None = None) -> int:
    load_dotenv(PROJECT_ROOT / ".env")
    args = _parse_args(argv)
    setup_logging(os.getenv("LOG_LEVEL", "INFO"))
    settings = load_settings(args.settings)

    if args.stats or args.evaluate_once:
        storage = settings.get("storage", {}) or {}
        tracker = SignalTracker(_resolve(storage.get("db_path", "data/signals.db")),
                                _resolve(storage.get("csv_path", "data/signals.csv")))
        try:
            if args.stats:
                print(json.dumps(await tracker.stats(), indent=2, default=str))
            else:
                async with DexScreenerClient() as dex:
                    ev = OutcomeEvaluator(tracker, dex,
                                          EvaluatorConfig.from_mapping(settings.get("evaluator")))
                    resolved = await ev.run_once()
                    print(f"Resolved {len(resolved)} signal(s)")
        finally:
            tracker.close()
        return 0

    handles = load_targets(args.targets)
    accounts = parse_accounts_env(os.getenv("TWITTER_ACCOUNTS"))
    if not accounts:
        log.error("TWITTER_ACCOUNTS is empty – add at least one user:auth_token:ct0 to .env")
        return 1

    source = build_source_from_env()
    active = await source.setup_accounts(accounts)
    if active == 0:
        log.error("No active X accounts in the pool – check your auth_token / ct0 cookies")
        return 1

    engine = Engine(settings, handles, source, dry_run=args.dry_run, accounts=active)
    await engine.run()
    return 0


def main() -> None:
    try:
        raise SystemExit(asyncio.run(amain()))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
