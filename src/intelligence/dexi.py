"""Free DexScreener REST integration.

Endpoints used (no API key, free tier ~300 req/min):

* ``GET /latest/dex/tokens/{address}`` – all pairs for a token address.
* ``GET /latest/dex/search?q={query}`` – full-text pair search (used for
  ``$TICKER`` resolution).

Responses are normalised into :class:`PairInfo` so the rest of the engine
never touches raw JSON.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any

import aiohttp

log = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://api.dexscreener.com"


def _f(value: Any) -> float | None:
    """Best-effort float conversion (DexScreener returns prices as strings)."""
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


@dataclass(slots=True)
class PairInfo:
    """Normalised view of one DexScreener pair."""

    chain_id: str
    dex_id: str
    pair_address: str
    url: str
    base_address: str
    base_symbol: str
    base_name: str
    quote_symbol: str
    price_usd: float | None
    liquidity_usd: float
    fdv: float | None
    market_cap: float | None
    volume_m5: float
    volume_h1: float
    volume_h24: float
    buys_m5: int
    sells_m5: int
    price_change_m5: float | None
    price_change_h1: float | None
    pair_created_at_ms: int | None

    @property
    def txns_m5(self) -> int:
        return self.buys_m5 + self.sells_m5

    @property
    def pair_age_hours(self) -> float | None:
        if not self.pair_created_at_ms:
            return None
        return max(0.0, (time.time() * 1000 - self.pair_created_at_ms) / 3_600_000)

    @property
    def chart_url(self) -> str:
        """Canonical DexScreener chart URL."""
        return self.url or f"https://dexscreener.com/{self.chain_id}/{self.pair_address}"

    @classmethod
    def from_api(cls, raw: dict[str, Any]) -> "PairInfo":
        base = raw.get("baseToken") or {}
        quote = raw.get("quoteToken") or {}
        vol = raw.get("volume") or {}
        txns = (raw.get("txns") or {}).get("m5") or {}
        change = raw.get("priceChange") or {}
        liq = raw.get("liquidity") or {}
        return cls(
            chain_id=str(raw.get("chainId") or ""),
            dex_id=str(raw.get("dexId") or ""),
            pair_address=str(raw.get("pairAddress") or ""),
            url=str(raw.get("url") or ""),
            base_address=str(base.get("address") or ""),
            base_symbol=str(base.get("symbol") or ""),
            base_name=str(base.get("name") or ""),
            quote_symbol=str(quote.get("symbol") or ""),
            price_usd=_f(raw.get("priceUsd")),
            liquidity_usd=_f(liq.get("usd")) or 0.0,
            fdv=_f(raw.get("fdv")),
            market_cap=_f(raw.get("marketCap")),
            volume_m5=_f(vol.get("m5")) or 0.0,
            volume_h1=_f(vol.get("h1")) or 0.0,
            volume_h24=_f(vol.get("h24")) or 0.0,
            buys_m5=int(txns.get("buys") or 0),
            sells_m5=int(txns.get("sells") or 0),
            price_change_m5=_f(change.get("m5")),
            price_change_h1=_f(change.get("h1")),
            pair_created_at_ms=int(raw["pairCreatedAt"]) if raw.get("pairCreatedAt") else None,
        )


class DexScreenerError(RuntimeError):
    """Raised when DexScreener cannot be reached after all retries."""


class _RateLimiter:
    """Simple async token bucket: at most ``per_minute`` calls per 60 s."""

    def __init__(self, per_minute: int) -> None:
        self._interval = 60.0 / max(1, per_minute)
        self._lock = asyncio.Lock()
        self._next = 0.0

    async def wait(self) -> None:
        async with self._lock:
            now = time.monotonic()
            if self._next > now:
                await asyncio.sleep(self._next - now)
            self._next = max(now, self._next) + self._interval


class DexScreenerClient:
    """Async DexScreener client with retries + client-side rate limiting.

    Use as an async context manager or call :meth:`close` explicitly.
    """

    def __init__(
        self,
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout_seconds: float = 10,
        max_retries: int = 3,
        requests_per_minute: int = 250,
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.max_retries = max_retries
        self._timeout = aiohttp.ClientTimeout(total=timeout_seconds)
        self._session = session
        self._owns_session = session is None
        self._limiter = _RateLimiter(requests_per_minute)

    async def __aenter__(self) -> "DexScreenerClient":
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=self._timeout,
                trust_env=True,  # honour HTTP(S)_PROXY env vars
                headers={"Accept": "application/json", "User-Agent": "twt-meme-engine/1.0"},
            )
            self._owns_session = True
        return self._session

    async def close(self) -> None:
        if self._owns_session and self._session and not self._session.closed:
            await self._session.close()

    # ------------------------------------------------------------------ #
    # Low-level request
    # ------------------------------------------------------------------ #
    async def _get_json(self, path: str, params: dict[str, str] | None = None) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        last_exc: Exception | None = None
        for attempt in range(1, self.max_retries + 1):
            await self._limiter.wait()
            try:
                session = await self._get_session()
                async with session.get(url, params=params) as resp:
                    if resp.status == 429:
                        # Respect server back-pressure, then retry.
                        retry_after = float(resp.headers.get("Retry-After", 2 * attempt))
                        log.warning("DexScreener 429, sleeping %.1fs", retry_after)
                        await asyncio.sleep(retry_after)
                        continue
                    if resp.status >= 500:
                        raise aiohttp.ClientResponseError(
                            resp.request_info, resp.history, status=resp.status
                        )
                    if resp.status != 200:
                        # 4xx (other than 429) won't succeed on retry.
                        log.warning("DexScreener %s for %s", resp.status, url)
                        return {}
                    data = await resp.json(content_type=None)
                    return data if isinstance(data, dict) else {}
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
                last_exc = exc
                delay = min(2**attempt, 10)
                log.debug("DexScreener attempt %d failed (%s); retry in %ss", attempt, exc, delay)
                await asyncio.sleep(delay)
        raise DexScreenerError(f"GET {url} failed after {self.max_retries} attempts: {last_exc}")

    # ------------------------------------------------------------------ #
    # High-level helpers
    # ------------------------------------------------------------------ #
    async def get_token_pairs(self, address: str) -> list[PairInfo]:
        """All pairs whose base (or quote) token is ``address``."""
        data = await self._get_json(f"/latest/dex/tokens/{address}")
        return [PairInfo.from_api(p) for p in (data.get("pairs") or []) if isinstance(p, dict)]

    async def search_pairs(self, query: str) -> list[PairInfo]:
        data = await self._get_json("/latest/dex/search", params={"q": query})
        return [PairInfo.from_api(p) for p in (data.get("pairs") or []) if isinstance(p, dict)]

    @staticmethod
    def pick_best_pair(
        pairs: list[PairInfo],
        *,
        base_address: str | None = None,
        symbol: str | None = None,
        allowed_chains: list[str] | None = None,
    ) -> PairInfo | None:
        """Choose the highest-liquidity pair matching the filters.

        ``base_address`` keeps only pairs where the token is the *base* token
        (so we price the token itself, not e.g. SOL in a TOKEN/SOL pair listed
        under the quote side). ``symbol`` does a case-insensitive exact match.
        """
        cands = pairs
        if base_address:
            # Solana addresses are case-sensitive, EVM are not.
            if base_address.startswith("0x"):
                cands = [p for p in cands if p.base_address.lower() == base_address.lower()]
            else:
                cands = [p for p in cands if p.base_address == base_address]
        if symbol:
            sym = symbol.upper().lstrip("$")
            cands = [p for p in cands if p.base_symbol.upper() == sym]
        if allowed_chains:
            allowed = {c.lower() for c in allowed_chains}
            cands = [p for p in cands if p.chain_id.lower() in allowed]
        return max(cands, key=lambda p: p.liquidity_usd, default=None)

    async def best_pair_for_token(
        self, address: str, allowed_chains: list[str] | None = None
    ) -> PairInfo | None:
        pairs = await self.get_token_pairs(address)
        return self.pick_best_pair(pairs, base_address=address, allowed_chains=allowed_chains)

    async def best_pair_for_ticker(
        self, ticker: str, allowed_chains: list[str] | None = None
    ) -> PairInfo | None:
        """Resolve ``$TICKER`` -> highest-liquidity pair with that exact base symbol."""
        pairs = await self.search_pairs(ticker.lstrip("$"))
        return self.pick_best_pair(pairs, symbol=ticker, allowed_chains=allowed_chains)

    async def get_current_price(
        self, address: str, pair_address: str | None = None
    ) -> tuple[float | None, bool]:
        """Current USD price for ``address``.

        Prefers the exact pair recorded at signal time (consistent
        entry/exit pricing); falls back to the highest-liquidity base pair.

        Returns:
            ``(price, has_pairs)`` – ``has_pairs`` is False when DexScreener
            lists no pairs at all for the token (delisted / rugged).
        """
        pairs = await self.get_token_pairs(address)
        if not pairs:
            return None, False
        if pair_address:
            for p in pairs:
                if p.pair_address.lower() == pair_address.lower() and p.price_usd:
                    return p.price_usd, True
        best = self.pick_best_pair(pairs, base_address=address)
        return (best.price_usd if best else None), True
