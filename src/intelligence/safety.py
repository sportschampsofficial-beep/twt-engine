"""Anti-rug / liquidity gatekeeper.

Pure, synchronous logic over a :class:`~src.intelligence.dexi.PairInfo` so it
can be unit-tested without network access. The gate returns a
:class:`SafetyVerdict` with every failed rule listed (not just the first), so
the logs explain exactly *why* a token was rejected.

Hard rules (any failure => reject):

1. A pair must exist and expose a pair address.
2. Liquidity >= ``min_liquidity_usd`` (default $3,000).
3. A USD price must be available (required for UP/DOWN evaluation).
4. FOMO validation: 5-minute volume >= ``min_m5_volume_usd`` **or**
   5-minute transaction count >= ``min_m5_txns``. A token nobody is trading
   right now is not a live signal.
5. Optional: volume spike required, FDV band, pair age cap, chain allow-list.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

from src.intelligence.dexi import PairInfo


@dataclass(slots=True)
class SafetyConfig:
    min_liquidity_usd: float = 3000.0
    require_pair_address: bool = True
    require_price: bool = True
    min_m5_volume_usd: float = 500.0
    min_m5_txns: int = 10
    spike_multiplier: float = 2.0
    require_spike: bool = False
    min_fdv_usd: float = 0.0        # 0 disables
    max_fdv_usd: float = 0.0        # 0 disables
    max_pair_age_hours: float = 0.0  # 0 disables
    allowed_chains: list[str] = field(default_factory=list)

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any] | None) -> "SafetyConfig":
        """Build from the ``safety:`` block of settings.yaml, ignoring unknown keys."""
        data = dict(data or {})
        known = {k: data[k] for k in cls.__dataclass_fields__ if k in data}
        if known.get("allowed_chains") is None:
            known.pop("allowed_chains", None)
        return cls(**known)


@dataclass(slots=True)
class SafetyVerdict:
    passed: bool
    reasons: list[str] = field(default_factory=list)   # hard failures
    warnings: list[str] = field(default_factory=list)  # soft flags (informational)
    volume_spike_ratio: float | None = None

    def summary(self) -> str:
        if self.passed:
            return "PASS" + (f" (warnings: {'; '.join(self.warnings)})" if self.warnings else "")
        return "REJECT: " + "; ".join(self.reasons)


def volume_spike_ratio(pair: PairInfo) -> float | None:
    """5-minute volume relative to the average 5-minute slice of the last hour.

    ``ratio = volume_m5 / (volume_h1 / 12)``. A value of 3.0 means the last
    five minutes traded 3x the hourly average pace. Returns ``None`` when the
    hourly volume is zero (brand-new pair: no baseline yet).
    """
    if pair.volume_h1 <= 0:
        return None
    return pair.volume_m5 / (pair.volume_h1 / 12.0)


class SafetyGate:
    """Applies :class:`SafetyConfig` rules to a pair."""

    def __init__(self, config: SafetyConfig | None = None) -> None:
        self.config = config or SafetyConfig()

    def evaluate(self, pair: PairInfo | None) -> SafetyVerdict:
        cfg = self.config
        reasons: list[str] = []
        warnings: list[str] = []

        # --- 1. existence ------------------------------------------------
        if pair is None:
            return SafetyVerdict(False, ["no DexScreener pair found"])
        if cfg.require_pair_address and not pair.pair_address:
            reasons.append("pair has no active pair address")

        # --- chain allow-list -------------------------------------------
        if cfg.allowed_chains and pair.chain_id.lower() not in {
            c.lower() for c in cfg.allowed_chains
        }:
            reasons.append(f"chain '{pair.chain_id}' not in allowed_chains")

        # --- 2. liquidity -----------------------------------------------
        if pair.liquidity_usd < cfg.min_liquidity_usd:
            reasons.append(
                f"liquidity ${pair.liquidity_usd:,.0f} < min ${cfg.min_liquidity_usd:,.0f}"
            )

        # --- 3. price ---------------------------------------------------
        if cfg.require_price and (pair.price_usd is None or pair.price_usd <= 0):
            reasons.append("no USD price available")

        # --- 4. FOMO / activity -----------------------------------------
        vol_ok = pair.volume_m5 >= cfg.min_m5_volume_usd
        tx_ok = pair.txns_m5 >= cfg.min_m5_txns
        if not (vol_ok or tx_ok):
            reasons.append(
                f"no 5m activity (vol ${pair.volume_m5:,.0f} < ${cfg.min_m5_volume_usd:,.0f} "
                f"and txns {pair.txns_m5} < {cfg.min_m5_txns})"
            )

        ratio = volume_spike_ratio(pair)
        is_spike = ratio is None or ratio >= cfg.spike_multiplier  # new pairs count as spiking
        if not is_spike:
            msg = f"no 5m volume spike (ratio {ratio:.2f}x < {cfg.spike_multiplier:.2f}x)"
            (reasons if cfg.require_spike else warnings).append(msg)

        # Lopsided order flow is a classic dump signature – warn only.
        if pair.txns_m5 >= 10 and pair.sells_m5 > 3 * max(pair.buys_m5, 1):
            warnings.append(f"sell pressure (5m buys {pair.buys_m5} / sells {pair.sells_m5})")

        # --- 5. optional bands ------------------------------------------
        fdv = pair.fdv if pair.fdv is not None else pair.market_cap
        if cfg.min_fdv_usd > 0 and (fdv is None or fdv < cfg.min_fdv_usd):
            reasons.append(f"FDV {fdv} below min ${cfg.min_fdv_usd:,.0f}")
        if cfg.max_fdv_usd > 0 and fdv is not None and fdv > cfg.max_fdv_usd:
            reasons.append(f"FDV ${fdv:,.0f} above max ${cfg.max_fdv_usd:,.0f}")

        age = pair.pair_age_hours
        if cfg.max_pair_age_hours > 0 and age is not None and age > cfg.max_pair_age_hours:
            reasons.append(f"pair age {age:.1f}h > max {cfg.max_pair_age_hours:.1f}h")

        # Liquidity way below FDV => thin book, easy to dump on. Informational.
        if fdv and pair.liquidity_usd and fdv / pair.liquidity_usd > 50:
            warnings.append(f"thin liquidity vs FDV ({fdv / pair.liquidity_usd:.0f}x)")

        return SafetyVerdict(
            passed=not reasons, reasons=reasons, warnings=warnings, volume_spike_ratio=ratio
        )
