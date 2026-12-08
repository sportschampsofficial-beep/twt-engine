"""Unit tests for the liquidity / anti-rug gatekeeper and pair selection."""

from __future__ import annotations

import time

import pytest

from src.intelligence.dexi import DexScreenerClient, PairInfo
from src.intelligence.safety import SafetyConfig, SafetyGate, volume_spike_ratio
from tests.conftest import SOL_CA, make_pair


def test_healthy_pair_passes():
    v = SafetyGate().evaluate(make_pair())
    assert v.passed, v.reasons
    assert v.summary().startswith("PASS")


def test_missing_pair_rejected():
    v = SafetyGate().evaluate(None)
    assert not v.passed
    assert "no DexScreener pair" in v.reasons[0]


def test_low_liquidity_rejected():
    v = SafetyGate().evaluate(make_pair(liquidity_usd=2_999))
    assert not v.passed
    assert any("liquidity" in r for r in v.reasons)


def test_liquidity_exactly_at_threshold_passes():
    assert SafetyGate().evaluate(make_pair(liquidity_usd=3_000)).passed


def test_custom_liquidity_threshold():
    gate = SafetyGate(SafetyConfig(min_liquidity_usd=100_000))
    assert not gate.evaluate(make_pair(liquidity_usd=50_000)).passed


def test_no_pair_address_rejected():
    v = SafetyGate().evaluate(make_pair(pair_address=""))
    assert not v.passed
    assert any("pair address" in r for r in v.reasons)


def test_missing_price_rejected():
    assert not SafetyGate().evaluate(make_pair(price_usd=None)).passed
    assert not SafetyGate().evaluate(make_pair(price_usd=0.0)).passed


def test_dead_5m_activity_rejected():
    v = SafetyGate().evaluate(make_pair(volume_m5=10, buys_m5=1, sells_m5=1))
    assert not v.passed
    assert any("5m activity" in r for r in v.reasons)


def test_volume_or_txns_is_enough():
    # Low volume but many txns -> passes FOMO check.
    assert SafetyGate().evaluate(make_pair(volume_m5=100, buys_m5=8, sells_m5=4)).passed
    # High volume, few txns -> passes.
    assert SafetyGate().evaluate(make_pair(volume_m5=2_000, buys_m5=1, sells_m5=0)).passed


def test_spike_ratio_math():
    # h1 = 12_000 -> avg 5m slice = 1_000; m5 = 5_000 -> 5x.
    assert volume_spike_ratio(make_pair()) == pytest.approx(5.0)
    assert volume_spike_ratio(make_pair(volume_h1=0)) is None


def test_no_spike_is_warning_by_default():
    v = SafetyGate().evaluate(make_pair(volume_m5=600, volume_h1=60_000))
    assert v.passed
    assert any("spike" in w for w in v.warnings)


def test_no_spike_rejected_when_required():
    gate = SafetyGate(SafetyConfig(require_spike=True))
    v = gate.evaluate(make_pair(volume_m5=600, volume_h1=60_000))
    assert not v.passed
    assert any("spike" in r for r in v.reasons)


def test_new_pair_without_h1_counts_as_spike():
    gate = SafetyGate(SafetyConfig(require_spike=True))
    assert gate.evaluate(make_pair(volume_h1=0)).passed


def test_fdv_bounds():
    gate = SafetyGate(SafetyConfig(min_fdv_usd=2_000_000))
    assert not gate.evaluate(make_pair(fdv=1_000_000)).passed
    gate = SafetyGate(SafetyConfig(max_fdv_usd=500_000))
    assert not gate.evaluate(make_pair(fdv=1_000_000)).passed


def test_pair_age_cap():
    old_ms = int((time.time() - 100 * 3600) * 1000)
    gate = SafetyGate(SafetyConfig(max_pair_age_hours=72))
    assert not gate.evaluate(make_pair(pair_created_at_ms=old_ms)).passed
    fresh_ms = int((time.time() - 3600) * 1000)
    assert gate.evaluate(make_pair(pair_created_at_ms=fresh_ms)).passed


def test_chain_allow_list():
    gate = SafetyGate(SafetyConfig(allowed_chains=["base"]))
    v = gate.evaluate(make_pair(chain_id="solana"))
    assert not v.passed and any("chain" in r for r in v.reasons)


def test_multiple_reasons_reported():
    v = SafetyGate().evaluate(make_pair(liquidity_usd=10, price_usd=None,
                                        volume_m5=0, buys_m5=0, sells_m5=0))
    assert len(v.reasons) >= 3
    assert v.summary().startswith("REJECT")


def test_sell_pressure_warning():
    v = SafetyGate().evaluate(make_pair(buys_m5=3, sells_m5=30))
    assert any("sell pressure" in w for w in v.warnings)


def test_config_from_mapping_ignores_unknown_keys():
    cfg = SafetyConfig.from_mapping({"min_liquidity_usd": 5000, "bogus": 1, "allowed_chains": None})
    assert cfg.min_liquidity_usd == 5000 and cfg.allowed_chains == []


# --------------------------------------------------------------------------- #
# DexScreener parsing & pair selection (no network)
# --------------------------------------------------------------------------- #
RAW_PAIR = {
    "chainId": "solana", "dexId": "raydium", "url": "https://dexscreener.com/solana/abc",
    "pairAddress": "abc",
    "baseToken": {"address": SOL_CA, "name": "Bonk", "symbol": "BONK"},
    "quoteToken": {"address": "So11111111111111111111111111111111111111112", "symbol": "SOL"},
    "priceUsd": "0.00002",
    "txns": {"m5": {"buys": 12, "sells": 3}},
    "volume": {"m5": 1500.5, "h1": 9000, "h24": 100000},
    "priceChange": {"m5": 1.2, "h1": -3},
    "liquidity": {"usd": 45000.25},
    "fdv": 1500000, "marketCap": 1400000, "pairCreatedAt": 1700000000000,
}


def test_pairinfo_from_api():
    p = PairInfo.from_api(RAW_PAIR)
    assert p.price_usd == pytest.approx(0.00002)
    assert p.liquidity_usd == pytest.approx(45000.25)
    assert p.txns_m5 == 15
    assert p.base_symbol == "BONK"
    assert p.chart_url == "https://dexscreener.com/solana/abc"


def test_pairinfo_from_sparse_api():
    p = PairInfo.from_api({"chainId": "base", "pairAddress": "x"})
    assert p.price_usd is None and p.liquidity_usd == 0.0 and p.txns_m5 == 0
    assert not SafetyGate().evaluate(p).passed


def test_pick_best_pair_highest_liquidity_and_symbol_match():
    pairs = [
        make_pair(base_symbol="WIF", liquidity_usd=10_000, pair_address="a"),
        make_pair(base_symbol="WIF", liquidity_usd=90_000, pair_address="b"),
        make_pair(base_symbol="WIFE", liquidity_usd=900_000, pair_address="c"),
    ]
    best = DexScreenerClient.pick_best_pair(pairs, symbol="$wif")
    assert best is not None and best.pair_address == "b"


def test_pick_best_pair_base_address_filter():
    pairs = [
        make_pair(base_address="OTHER", liquidity_usd=1e9, pair_address="x"),
        make_pair(base_address=SOL_CA, liquidity_usd=1e4, pair_address="y"),
    ]
    assert DexScreenerClient.pick_best_pair(pairs, base_address=SOL_CA).pair_address == "y"
    assert DexScreenerClient.pick_best_pair([], symbol="X") is None
