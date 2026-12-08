"""Tweet text -> token candidate extraction.

Extracts three kinds of signals from raw tweet text:

* **EVM contract addresses** – ``0x`` followed by exactly 40 hex characters.
* **Solana contract addresses** – Base58 strings of 32-44 characters that
  decode to exactly 32 bytes (a real ed25519 public key length).
* **Cashtags** – ``$TICKER`` symbols (2-10 alphanumerics, at least one letter
  so ``$100`` / ``$5k`` dollar amounts are not picked up).

URLs are stripped *before* matching so path segments / query strings
(e.g. ``https://pump.fun/coin/<CA>`` is fine, but random base64 tokens in
tracking URLs are not) do not create false positives. Addresses embedded in
known token-explorer / DEX URLs are rescued explicitly because influencers
often paste a chart link instead of the raw CA.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Iterable

# --------------------------------------------------------------------------- #
# Regex patterns
# --------------------------------------------------------------------------- #

#: Bitcoin-style Base58 alphabet (no 0, O, I, l).
BASE58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_B58_CLASS = "1-9A-HJ-NP-Za-km-z"

#: EVM address: not preceded/followed by other word chars so we don't slice a
#: longer hex blob (tx hashes are 64 hex chars and must NOT match).
EVM_RE = re.compile(r"(?<![0-9A-Za-z])0x[a-fA-F0-9]{40}(?![0-9A-Za-z])")

#: Solana address candidate: 32-44 Base58 chars bounded by non-Base58 chars.
SOLANA_RE = re.compile(rf"(?<![{_B58_CLASS}0OIl])[{_B58_CLASS}]{{32,44}}(?![{_B58_CLASS}0OIl])")

#: Cashtag: `$` not preceded by a word char or another `$`; 2-10 alnum chars
#: with at least one letter; not followed by more alnum chars (length cap) or
#: by `.`/`,` + digit (``$1.5``/``$1,000`` amounts).
CASHTAG_RE = re.compile(
    r"(?<![\w$])\$(?=[A-Za-z0-9]*[A-Za-z])([A-Za-z0-9]{2,10})(?![A-Za-z0-9]|[.,]\d)"
)

#: Any URL (http(s), bare www., or t.co short links).
URL_RE = re.compile(r"(?:https?://|www\.)\S+|\bt\.co/\S+", re.IGNORECASE)

#: Hosts whose URLs commonly embed a token address in the path. Addresses
#: found inside these URLs are kept even though URLs are otherwise stripped.
TOKEN_URL_HOSTS = (
    "dexscreener.com",
    "pump.fun",
    "birdeye.so",
    "solscan.io",
    "photon-sol.tinyastro.io",
    "gmgn.ai",
    "bullx.io",
    "dextools.io",
    "geckoterminal.com",
    "etherscan.io",
    "basescan.org",
    "bscscan.com",
    "jup.ag",
    "raydium.io",
    "uniswap.org",
)


class DetectionType(StrEnum):
    """How a token was found in the tweet."""

    DIRECT_CA = "DIRECT_CA"
    TICKER_MATCH = "TICKER_MATCH"


class AddressKind(StrEnum):
    SOLANA = "solana"
    EVM = "evm"


@dataclass(frozen=True, slots=True)
class TokenCandidate:
    """A single token reference extracted from a tweet."""

    value: str                      # CA (original case) or ticker (upper-case, no `$`)
    detection_type: DetectionType
    address_kind: AddressKind | None = None


@dataclass(slots=True)
class ParsedTweet:
    """Result of parsing one tweet."""

    solana_addresses: list[str] = field(default_factory=list)
    evm_addresses: list[str] = field(default_factory=list)
    cashtags: list[str] = field(default_factory=list)

    @property
    def contract_addresses(self) -> list[str]:
        return [*self.solana_addresses, *self.evm_addresses]

    @property
    def has_signals(self) -> bool:
        return bool(self.solana_addresses or self.evm_addresses or self.cashtags)

    def candidates(
        self,
        *,
        include_tickers_when_ca_present: bool = False,
        max_candidates: int | None = None,
    ) -> list[TokenCandidate]:
        """Ordered candidate list: direct CAs first (highest confidence), then tickers."""
        out: list[TokenCandidate] = [
            TokenCandidate(a, DetectionType.DIRECT_CA, AddressKind.SOLANA)
            for a in self.solana_addresses
        ]
        out += [
            TokenCandidate(a, DetectionType.DIRECT_CA, AddressKind.EVM)
            for a in self.evm_addresses
        ]
        if not out or include_tickers_when_ca_present:
            out += [TokenCandidate(t, DetectionType.TICKER_MATCH) for t in self.cashtags]
        return out[:max_candidates] if max_candidates else out


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

_B58_INDEX = {c: i for i, c in enumerate(BASE58_ALPHABET)}


def base58_decode(value: str) -> bytes:
    """Minimal Base58 decoder (no external dependency).

    Raises:
        ValueError: if ``value`` contains a non-Base58 character.
    """
    num = 0
    for ch in value:
        try:
            num = num * 58 + _B58_INDEX[ch]
        except KeyError as exc:
            raise ValueError(f"invalid base58 character {ch!r}") from exc
    # Leading '1's encode leading zero bytes.
    pad = len(value) - len(value.lstrip("1"))
    body = num.to_bytes((num.bit_length() + 7) // 8, "big") if num else b""
    return b"\x00" * pad + body


def is_valid_solana_address(value: str) -> bool:
    """True when ``value`` is plausibly a Solana public key.

    Checks: length 32-44, Base58 alphabet, decodes to exactly 32 bytes and is
    not a plain dictionary-ish word (must mix at least two character classes
    among upper / lower / digit). Real keys virtually always mix all three.
    """
    if not 32 <= len(value) <= 44:
        return False
    try:
        if len(base58_decode(value)) != 32:
            return False
    except ValueError:
        return False
    classes = sum(
        (
            any(c.isupper() for c in value),
            any(c.islower() for c in value),
            any(c.isdigit() for c in value),
        )
    )
    return classes >= 2


def is_valid_evm_address(value: str) -> bool:
    """True for ``0x`` + 40 hex chars, excluding the zero / burn-pattern address."""
    if not EVM_RE.fullmatch(value):
        return False
    body = value[2:].lower()
    return body.strip("0") != "" and body not in {"dead" * 10}


def _dedupe(items: Iterable[str], *, key=lambda s: s) -> list[str]:
    """Order-preserving de-duplication."""
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        k = key(item)
        if k not in seen:
            seen.add(k)
            out.append(item)
    return out


def _split_urls(text: str) -> tuple[str, list[str]]:
    """Return (text with URLs replaced by spaces, list of token-host URLs)."""
    token_urls: list[str] = []

    def _repl(m: re.Match[str]) -> str:
        url = m.group(0)
        if any(host in url.lower() for host in TOKEN_URL_HOSTS):
            token_urls.append(url)
        return " "

    return URL_RE.sub(_repl, text), token_urls


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #


def extract_evm_addresses(text: str) -> list[str]:
    return _dedupe(
        (m for m in EVM_RE.findall(text) if is_valid_evm_address(m)),
        key=str.lower,  # EVM addresses are case-insensitive (EIP-55 is only a checksum)
    )


def extract_solana_addresses(text: str) -> list[str]:
    # Remove EVM addresses first so their hex tails can't be mis-read as Base58.
    cleaned = EVM_RE.sub(" ", text)
    return _dedupe(m for m in SOLANA_RE.findall(cleaned) if is_valid_solana_address(m))


def extract_cashtags(text: str, ignored: Iterable[str] = ()) -> list[str]:
    ignored_set = {t.upper().lstrip("$") for t in ignored}
    tags = (m.upper() for m in CASHTAG_RE.findall(text))
    return _dedupe(t for t in tags if t not in ignored_set)


def parse_tweet(text: str, ignored_tickers: Iterable[str] = ()) -> ParsedTweet:
    """Parse a tweet into Solana CAs, EVM CAs and cashtags.

    Args:
        text: Raw tweet text (may include URLs, emojis, line breaks).
        ignored_tickers: Cashtags to drop (e.g. ``["BTC", "USD"]``).
    """
    if not text:
        return ParsedTweet()

    body, token_urls = _split_urls(text)
    # Addresses inside known DEX/explorer URLs are legitimate signals; scan the
    # URL paths separately (split on / ? = & # so path segments are bounded).
    url_text = " ".join(re.sub(r"[/?=&#:]", " ", u) for u in token_urls)
    scan = f"{body} {url_text}"

    return ParsedTweet(
        solana_addresses=extract_solana_addresses(scan),
        evm_addresses=extract_evm_addresses(scan),
        cashtags=extract_cashtags(body, ignored_tickers),
    )
