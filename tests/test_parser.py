"""Unit tests for contract address & ticker extraction."""

from __future__ import annotations

import pytest

from src.twitter.parser import (
    AddressKind,
    DetectionType,
    base58_decode,
    extract_cashtags,
    extract_evm_addresses,
    extract_solana_addresses,
    is_valid_solana_address,
    parse_tweet,
)
from tests.conftest import EVM_CA, SOL_CA, SOL_PUMP_CA


# --------------------------------------------------------------------------- #
# Solana
# --------------------------------------------------------------------------- #
class TestSolana:
    def test_extracts_plain_ca(self):
        assert extract_solana_addresses(f"aping {SOL_CA} now") == [SOL_CA]

    def test_extracts_pump_suffix_ca(self):
        assert parse_tweet(f"CA: {SOL_PUMP_CA} 🚀").solana_addresses == [SOL_PUMP_CA]

    def test_dedupes_repeated_ca(self):
        assert extract_solana_addresses(f"{SOL_CA} {SOL_CA}\n{SOL_CA}") == [SOL_CA]

    def test_rejects_invalid_base58_chars(self):
        # '0', 'O', 'I', 'l' are not in the Base58 alphabet.
        bad = "0" + SOL_CA[1:]
        assert extract_solana_addresses(bad) == []

    def test_rejects_long_plain_word(self):
        # 35 lowercase letters (no digits / upper) – not a key.
        assert extract_solana_addresses("a" * 35) == []
        assert not is_valid_solana_address("supercalifragilisticexpialidociouss")

    def test_rejects_wrong_decoded_length(self):
        # 32 '1's decodes to 32 zero bytes? No: each leading '1' is one zero byte -> 32 bytes,
        # but it has only one char class, so rejected by the mix heuristic.
        assert not is_valid_solana_address("1" * 32)
        # 44 chars of 'z' decodes to > 32 bytes.
        assert not is_valid_solana_address("z" * 44)

    def test_rejects_too_short_or_long(self):
        assert extract_solana_addresses(SOL_CA[:20]) == []
        assert extract_solana_addresses(SOL_CA + "abcd1234") == []

    def test_base58_decode_roundtrip_length(self):
        assert len(base58_decode(SOL_CA)) == 32
        with pytest.raises(ValueError):
            base58_decode("0OIl")

    def test_ignores_generic_url_tokens(self):
        text = "read https://example.com/a/9xQeWvG816bUx9EPjHmaT23yvVM2ZWbrrpZb9PusVFin?x=1 lol"
        assert parse_tweet(text).solana_addresses == []

    def test_rescues_ca_from_dex_url(self):
        text = f"chart https://dexscreener.com/solana/{SOL_CA}"
        assert parse_tweet(text).solana_addresses == [SOL_CA]

    def test_rescues_ca_from_pump_fun_url(self):
        text = f"https://pump.fun/coin/{SOL_PUMP_CA}"
        assert parse_tweet(text).solana_addresses == [SOL_PUMP_CA]


# --------------------------------------------------------------------------- #
# EVM
# --------------------------------------------------------------------------- #
class TestEvm:
    def test_extracts_checksum_address(self):
        assert extract_evm_addresses(f"buy {EVM_CA}!") == [EVM_CA]

    def test_case_insensitive_dedupe(self):
        assert extract_evm_addresses(f"{EVM_CA} {EVM_CA.lower()}") == [EVM_CA]

    def test_rejects_tx_hash(self):
        tx = "0x" + "ab" * 32  # 64 hex chars
        assert extract_evm_addresses(tx) == []

    def test_rejects_short_and_non_hex(self):
        assert extract_evm_addresses("0x1234") == []
        assert extract_evm_addresses("0x" + "g" * 40) == []

    def test_rejects_zero_and_dead_addresses(self):
        assert extract_evm_addresses("0x" + "0" * 40) == []
        assert extract_evm_addresses("0x" + "dead" * 10) == []

    def test_evm_not_misread_as_solana(self):
        parsed = parse_tweet(f"eth play {EVM_CA}")
        assert parsed.evm_addresses == [EVM_CA]
        assert parsed.solana_addresses == []


# --------------------------------------------------------------------------- #
# Cashtags
# --------------------------------------------------------------------------- #
class TestCashtags:
    def test_basic(self):
        assert extract_cashtags("loading $WIF and $bonk") == ["WIF", "BONK"]

    def test_dollar_amounts_are_not_tickers(self):
        assert extract_cashtags("up $100 today, $5 coffee, $1.5M mc, $1,000") == []

    def test_alnum_ticker_with_letter(self):
        assert extract_cashtags("$PEPE2 and $4CHAN") == ["PEPE2", "4CHAN"]

    def test_length_bounds(self):
        assert extract_cashtags("$A") == []                    # too short
        assert extract_cashtags("$ABCDEFGHIJK") == []          # 11 chars -> no partial match
        assert extract_cashtags("$ABCDEFGHIJ") == ["ABCDEFGHIJ"]

    def test_not_inside_words_or_double_dollar(self):
        assert extract_cashtags("US$ABC and a$XYZ and $$MOON") == []

    def test_ignored_list(self):
        assert extract_cashtags("$BTC $eth $POPCAT", ignored=["BTC", "ETH"]) == ["POPCAT"]

    def test_dedupe_case_insensitive(self):
        assert extract_cashtags("$wif $WIF $Wif") == ["WIF"]

    def test_punctuation_boundaries(self):
        assert extract_cashtags("($MEW), $GIGA. $FWOG!") == ["MEW", "GIGA", "FWOG"]


# --------------------------------------------------------------------------- #
# parse_tweet / candidates
# --------------------------------------------------------------------------- #
class TestParseTweet:
    def test_empty(self):
        p = parse_tweet("")
        assert not p.has_signals and p.candidates() == []

    def test_mixed(self):
        p = parse_tweet(f"$BONK {SOL_CA} also {EVM_CA} $PEPE", ignored_tickers=[])
        assert p.solana_addresses == [SOL_CA]
        assert p.evm_addresses == [EVM_CA]
        assert p.cashtags == ["BONK", "PEPE"]
        assert p.contract_addresses == [SOL_CA, EVM_CA]

    def test_candidates_prefer_ca_and_skip_tickers(self):
        p = parse_tweet(f"$BONK {SOL_CA}")
        cands = p.candidates()
        assert [c.value for c in cands] == [SOL_CA]
        assert cands[0].detection_type is DetectionType.DIRECT_CA
        assert cands[0].address_kind is AddressKind.SOLANA

    def test_candidates_include_tickers_when_requested(self):
        p = parse_tweet(f"$BONK {SOL_CA}")
        cands = p.candidates(include_tickers_when_ca_present=True)
        assert [c.detection_type for c in cands] == [DetectionType.DIRECT_CA, DetectionType.TICKER_MATCH]

    def test_ticker_only(self):
        cands = parse_tweet("$WIF is going higher").candidates()
        assert len(cands) == 1 and cands[0].detection_type is DetectionType.TICKER_MATCH

    def test_max_candidates(self):
        p = parse_tweet("$AAA $BBB $CCC $DDD")
        assert len(p.candidates(max_candidates=2)) == 2

    def test_plain_text_no_signal(self):
        assert not parse_tweet("gm frens, markets look spicy today https://t.co/abc123").has_signals
