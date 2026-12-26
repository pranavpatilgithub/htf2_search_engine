import asyncio
import hashlib
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Optional
from urllib.parse import urldefrag

from config import CACHE_MAX_ENTRIES, CACHE_TTL_SEC
from models import AccountInput, SliceKind, WarningItem


@dataclass
class ParsedSlice:
    slice_id: str
    kind: SliceKind
    title: str
    breadcrumb: str
    tokens: int
    content: str
    warnings: list[WarningItem] = field(default_factory=list)


@dataclass
class ParsedPage:
    url: str
    final_url: str
    title: str
    date: Optional[str]
    is_outdated: bool
    slices: list[ParsedSlice]
    slice_map: dict[str, ParsedSlice]
    warnings: list[WarningItem]
    fetched_at: float = field(default_factory=time.monotonic)


def normalize_cache_url(url: str) -> str:
    """Strip URL #fragments and whitespace so identical pages share one cache entry."""
    clean, _ = urldefrag(url.strip())
    return clean


def account_scope_hash(account: Optional[AccountInput]) -> str:
    """Hash account credentials into an opaque cache key to isolate authenticated pages without storing secrets."""
    if account is None:
        return "anon"
    if not (account.username or account.password or account.cookie or account.login_url):
        return "anon"
    raw = f"{account.login_url}|{account.username}|{account.cookie}|{account.password}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


class AsyncPageCache:
    """Async TTL + LRU cache with per-key single-flight locks."""

    def __init__(self, max_entries: int = CACHE_MAX_ENTRIES, ttl_sec: int = CACHE_TTL_SEC) -> None:
        """Initialize the in-memory page cache with an LRU size cap and expiration TTL."""
        self._max_entries = max_entries
        self._ttl_sec = ttl_sec
        self._store: OrderedDict[str, ParsedPage] = OrderedDict()
        self._inflight_locks: dict[str, asyncio.Lock] = {}
        self._guard = asyncio.Lock()

    def make_key(self, url: str, account: Optional[AccountInput]) -> str:
        """Build a cache key scoped by normalized URL and hashed account identity."""
        return f"{normalize_cache_url(url)}::{account_scope_hash(account)}"

    async def get(self, key: str) -> Optional[ParsedPage]:
        """Return a cached ParsedPage if present and unexpired, updating LRU recency."""
        async with self._guard:
            entry = self._store.get(key)
            if entry is None:
                return None
            if (time.monotonic() - entry.fetched_at) > self._ttl_sec:
                self._store.pop(key, None)
                return None
            self._store.move_to_end(key)
            return entry

    async def set(self, key: str, page: ParsedPage) -> None:
        """Store a parsed page in the cache and evict the oldest entry if over capacity."""
        async with self._guard:
            self._store[key] = page
            self._store.move_to_end(key)
            while len(self._store) > self._max_entries:
                self._store.popitem(last=False)

    async def get_or_load(
        self,
        url: str,
        account: Optional[AccountInput],
        loader: Callable[[], Awaitable[ParsedPage]],
    ) -> ParsedPage:
        """Return cached page or run `loader` once per URL using a per-key lock to coalesce concurrent fetches."""
        key = self.make_key(url, account)
        cached = await self.get(key)
        if cached is not None:
            return cached

        async with self._guard:
            lock = self._inflight_locks.get(key)
            if lock is None:
                lock = asyncio.Lock()
                self._inflight_locks[key] = lock

        try:
            async with lock:
                cached = await self.get(key)
                if cached is not None:
                    return cached
                page = await loader()
                await self.set(key, page)
                return page
        finally:
            async with self._guard:
                if not lock.locked():
                    self._inflight_locks.pop(key, None)
