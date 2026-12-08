"""Shared pytest fixtures."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.intelligence.dexi import PairInfo  # noqa: E402

# Real-format addresses used across tests.
SOL_CA = "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263"   # BONK mint
SOL_PUMP_CA = "6p6xgHyF7AeE6TZkSmFsko444wqoP15icUSqi2jfGiPN"
EVM_CA = "0x6982508145454Ce325dDbE47a25d4ec3d2311933"      # PEPE


def make_pair(**overrides) -> PairInfo:
    """A healthy pair that passes default safety rules; override fields per test."""
    base = dict(
        chain_id="solana",
        dex_id="raydium",
        pair_address="PairAddr1111111111111111111111111111111111",
        url="https://dexscreener.com/solana/pairaddr",
        base_address=SOL_CA,
        base_symbol="BONK",
        base_name="Bonk",
        quote_symbol="SOL",
        price_usd=0.0000123,
        liquidity_usd=50_000.0,
        fdv=1_000_000.0,
        market_cap=1_000_000.0,
        volume_m5=5_000.0,
        volume_h1=12_000.0,
        volume_h24=100_000.0,
        buys_m5=40,
        sells_m5=20,
        price_change_m5=5.0,
        price_change_h1=10.0,
        pair_created_at_ms=None,
    )
    base.update(overrides)
    return PairInfo(**base)


@pytest.fixture
def pair_factory():
    return make_pair
