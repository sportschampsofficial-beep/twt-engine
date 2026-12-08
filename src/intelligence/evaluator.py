"""Outcome evaluator daemon.

Every ``scan_interval`` seconds, loads PENDING signals older than
``evaluation_delay`` (default 15 minutes), re-prices them on DexScreener and
records the verdict:

* ``price_change_pct >= +threshold`` -> POSITIVE (UP)
* ``price_change_pct <= -threshold`` -> NEGATIVE (DOWN)
* otherwise                          -> NEUTRAL

Failure handling:

* Network/API errors leave the signal PENDING and bump ``eval_attempts``.
* If DexScreener lists **no pairs at all** for the token after
  ``max_attempts`` tries (pulled liquidity / delisted) and
  ``dead_token_is_negative`` is enabled, the signal resolves NEGATIVE at
  -100% with note ``no_pairs`` – the honest outcome of a rug.
* Otherwise after ``max_attempts`` the signal resolves NEUTRAL with note
  ``price_unavailable`` so it does not stay PENDING forever.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import timedelta
from typing import Awaitable, Callable, Protocol

from src.intelligence.dexi import DexScreenerError
from src.storage.tracker import Outcome, SignalRecord, SignalTracker, compute_outcome

log = logging.getLogger(__name__)

#: Optional callback fired after each resolved signal (e.g. Telegram follow-up).
OutcomeCallback = Callable[[SignalRecord], Awaitable[None]]


class PriceSource(Protocol):
    """Anything that can return ``(price, has_pairs)`` for a token."""

    async def get_current_price(
        self, address: str, pair_address: str | None = None
    ) -> tuple[float | None, bool]: ...


@dataclass(slots=True)
class EvaluatorConfig:
    evaluation_delay_minutes: float = 15.0
    scan_interval_seconds: float = 60.0
    threshold_pct: float = 2.0
    max_attempts: int = 5
    dead_token_is_negative: bool = True

    @classmethod
    def from_mapping(cls, data: dict | None) -> "EvaluatorConfig":
        data = data or {}
        return cls(**{k: data[k] for k in cls.__dataclass_fields__ if k in data})


class OutcomeEvaluator:
    """Background worker resolving PENDING signals into UP / DOWN / NEUTRAL."""

    def __init__(
        self,
        tracker: SignalTracker,
        prices: PriceSource,
        config: EvaluatorConfig | None = None,
        on_outcome: OutcomeCallback | None = None,
    ) -> None:
        self.tracker = tracker
        self.prices = prices
        self.config = config or EvaluatorConfig()
        self.on_outcome = on_outcome

    async def evaluate_one(self, rec: SignalRecord) -> SignalRecord | None:
        """Evaluate a single due signal. Returns the updated record if resolved."""
        cfg = self.config
        try:
            price, has_pairs = await self.prices.get_current_price(
                rec.contract_address, rec.pair_address or None
            )
        except (DexScreenerError, asyncio.TimeoutError, OSError) as exc:
            attempts = await self.tracker.bump_attempts(rec.id, f"fetch_error: {exc}"[:200])
            log.warning("Signal #%s price fetch failed (%d/%d): %s",
                        rec.id, attempts, cfg.max_attempts, exc)
            return await self._maybe_give_up(rec, attempts, has_pairs=True)

        if price is None or price <= 0:
            attempts = await self.tracker.bump_attempts(
                rec.id, "no_pairs" if not has_pairs else "no_price"
            )
            log.info("Signal #%s has no price yet (pairs=%s, attempt %d/%d)",
                     rec.id, has_pairs, attempts, cfg.max_attempts)
            return await self._maybe_give_up(rec, attempts, has_pairs=has_pairs)

        pct, outcome = compute_outcome(rec.entry_price_usd, price, cfg.threshold_pct)
        updated = await self.tracker.update_evaluation(rec.id, price, pct, outcome)
        log.info("Signal #%s %s %s: entry $%.10g -> $%.10g (%+.2f%%) => %s",
                 rec.id, rec.token_symbol, rec.contract_address[:8],
                 rec.entry_price_usd, price, pct, outcome.value)
        return updated

    async def _maybe_give_up(
        self, rec: SignalRecord, attempts: int, *, has_pairs: bool
    ) -> SignalRecord | None:
        cfg = self.config
        if attempts < cfg.max_attempts:
            return None  # stay PENDING, retry next scan
        if not has_pairs and cfg.dead_token_is_negative:
            log.warning("Signal #%s: token has no pairs left – resolving NEGATIVE (-100%%)", rec.id)
            return await self.tracker.update_evaluation(
                rec.id, None, -100.0, Outcome.NEGATIVE, notes="no_pairs"
            )
        log.warning("Signal #%s: price unavailable after %d attempts – NEUTRAL", rec.id, attempts)
        return await self.tracker.update_evaluation(
            rec.id, None, 0.0, Outcome.NEUTRAL, notes="price_unavailable"
        )

    async def run_once(self) -> list[SignalRecord]:
        """One scan pass. Returns the signals resolved in this pass."""
        due = await self.tracker.get_pending_signals(
            timedelta(minutes=self.config.evaluation_delay_minutes)
        )
        if due:
            log.debug("Evaluator: %d signal(s) due", len(due))
        resolved: list[SignalRecord] = []
        for rec in due:
            try:
                updated = await self.evaluate_one(rec)
            except Exception:  # never let one bad row kill the daemon
                log.exception("Evaluator crashed on signal #%s", rec.id)
                continue
            if updated and updated.outcome != Outcome.PENDING.value:
                resolved.append(updated)
                if self.on_outcome:
                    try:
                        await self.on_outcome(updated)
                    except Exception:
                        log.exception("on_outcome callback failed for #%s", rec.id)
        return resolved

    async def run(self, stop: asyncio.Event) -> None:
        """Loop until ``stop`` is set."""
        log.info("Outcome evaluator started (delay=%sm, every %ss, threshold ±%s%%)",
                 self.config.evaluation_delay_minutes, self.config.scan_interval_seconds,
                 self.config.threshold_pct)
        while not stop.is_set():
            try:
                await self.run_once()
            except Exception:
                log.exception("Evaluator pass failed")
            try:
                await asyncio.wait_for(stop.wait(), timeout=self.config.scan_interval_seconds)
            except asyncio.TimeoutError:
                pass
        log.info("Outcome evaluator stopped")
