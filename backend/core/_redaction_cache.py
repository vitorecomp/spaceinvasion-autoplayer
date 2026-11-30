"""Scrubber resolution and high-capacity clean-key cache for `backend.core.redaction`."""

from __future__ import annotations

from collections.abc import Callable, Hashable, Mapping
import itertools
import os
import threading

ScrubberFn = Callable[[str], str]
ScrubberResolver = Callable[[], tuple[Hashable, ScrubberFn | None]]

_CLEAN_KEY_CACHE_MAXSIZE: int = 32_768
_MAX_KEY_CHARS: int = 4096
_SAFE_ERRS = (TypeError, ValueError, OSError, RuntimeError, AttributeError, LookupError, OverflowError, RecursionError)
_EXTRA_TEXT_SCRUBBERS: list[ScrubberFn] = []
_SCRUBBER_RESOLVERS: dict[ScrubberFn, ScrubberResolver] = {}


def _clip(text: str, limit: int = _MAX_KEY_CHARS) -> str:
    """Truncate overly long text values to `limit` characters with a deterministic suffix."""
    return text if len(text) <= limit else text[:limit] + "...[truncated]"


def _safe_text(val: object, default: str, depth: int, seen: set[int], budget: list[int]) -> str:
    """Cycle- and depth-bounded stringification for arbitrary objects/exceptions/paths during redaction."""
    if val is None or isinstance(val, str):
        return default if val is None else val
    if isinstance(val, (bytes, bytearray)):
        return bytes(val).decode("utf-8", errors="replace")
    if isinstance(val, int) and not isinstance(val, bool):
        bits = abs(val).bit_length()
        return f"{'-' if val < 0 else ''}~1e{int(bits * 0.3010299956639812)}" if bits >= 12_000 else str(val)
    if isinstance(val, os.PathLike):
        try:
            raw: object = os.fspath(val)
        except _SAFE_ERRS:
            return default
        return default if isinstance(raw, os.PathLike) else _safe_text(raw, default, depth + 1, seen, budget)
    if isinstance(val, (BaseException, tuple, list, set, frozenset, Mapping)):
        vid, d = id(val), depth + 1
        if vid in seen or depth >= 16 or budget[0] <= 0:
            if isinstance(val, BaseException):
                return f"<{type(val).__name__}>"
            return "(...)" if isinstance(val, tuple) else ("{...}" if isinstance(val, Mapping) else "[...]")
        budget[0] -= 1
        seen.add(vid)
        try:
            if isinstance(val, BaseException):
                str_fn = getattr(type(val), "__str__", BaseException.__str__)
                if str_fn not in (BaseException.__str__, KeyError.__str__):
                    try:
                        return _clip(str(val), 16_384)
                    except _SAFE_ERRS:
                        pass
                args = getattr(val, "args", ())
                if not isinstance(args, (tuple, list)) or not args:
                    return "" if str_fn is BaseException.__str__ else type(val).__name__
                if len(args) == 1:
                    a0 = args[0]
                    return (
                        _clip(repr(a0) if isinstance(val, KeyError) else a0, 16_384)
                        if isinstance(a0, str)
                        else _clip(_safe_text(a0, f"<{type(a0).__name__}>", d, seen, budget))
                    )
                parts = [
                    repr(a) if isinstance(a, str) else _safe_text(a, f"<{type(a).__name__}>", d, seen, budget)
                    for a in args[:8]
                    if budget[0] > 0
                ] + ([f"...+{len(args) - 8}"] if len(args) > 8 else [])
                return _clip(f"({', '.join(parts)})")
            if isinstance(val, Mapping):
                pairs = [
                    f"{_safe_text(k, '<key>', d, seen, budget)!r}: {_safe_text(v, '<val>', d, seen, budget)!r}"
                    for k, v in itertools.islice(val.items(), 32)
                    if budget[0] > 0
                ]
                return _clip("{" + ", ".join(pairs) + "}")
            items = [
                _safe_text(el, f"<{type(el).__name__}>", d, seen, budget)
                for el in itertools.islice(val, 64)
                if budget[0] > 0
            ]
            inner = ", ".join(items)
            return _clip((f"({inner},)" if len(val) == 1 else f"({inner})") if isinstance(val, tuple) else f"[{inner}]")
        finally:
            seen.discard(vid)
    try:
        return str(val)
    except _SAFE_ERRS:
        return f"<{type(val).__name__}>"


def register_text_scrubber(
    scrubber: ScrubberFn,
    *,
    resolver: ScrubberResolver | None = None,
) -> None:
    """Register an optional additional text scrubber (idempotent by function identity)."""
    if scrubber not in _EXTRA_TEXT_SCRUBBERS:
        _EXTRA_TEXT_SCRUBBERS.append(scrubber)
    if resolver is not None:
        _SCRUBBER_RESOLVERS[scrubber] = resolver


def unregister_text_scrubber(scrubber: ScrubberFn) -> None:
    """Remove a previously registered text scrubber if present."""
    if scrubber in _EXTRA_TEXT_SCRUBBERS:
        _EXTRA_TEXT_SCRUBBERS.remove(scrubber)
    _SCRUBBER_RESOLVERS.pop(scrubber, None)


def resolve_active_scrubbers() -> tuple[Hashable | None, tuple[ScrubberFn, ...]]:
    """Resolve currently active extra text scrubbers once per call/tree walk.

    Returns `(cache_sig, active_scrubbers)`. When every registered scrubber provides a
    `resolver`, `cache_sig` is a hashable tuple identifying the active configuration
    (e.g. current webhook URL), allowing the clean-key cache to stay valid across env
    changes without re-running scrubbers on every key. If any custom scrubber lacks a
    resolver, `cache_sig` is `None` and key caching is bypassed for full fidelity.
    """
    if not _EXTRA_TEXT_SCRUBBERS:
        return (), ()
    sigs: list[Hashable] = []
    active: list[ScrubberFn] = []
    cacheable = True
    for sc in _EXTRA_TEXT_SCRUBBERS:
        res_fn = _SCRUBBER_RESOLVERS.get(sc)
        if res_fn is not None:
            sig, act = res_fn()
            sigs.append(sig)
            if act is not None:
                active.append(act)
        else:
            cacheable = False
            active.append(sc)
    return (tuple(sigs) if cacheable else None), tuple(active)


class PositiveCleanKeyCache:
    """Bounded positive-only cache storing exclusively proven-clean short ASCII dict keys.

    Non-clean keys (`False` verdicts such as `sid=<token>`, passwords, or webhook URLs)
    are never inserted. Rotating or clearing the active scrubber digest drops the prior
    set immediately so no stale entries survive across config changes.
    """

    def __init__(self, maxsize: int = _CLEAN_KEY_CACHE_MAXSIZE) -> None:
        self._lock = threading.Lock()
        self._state: tuple[Hashable, set[str]] = ((), set())
        self._maxsize = maxsize

    def get_clean_set(self, sig: Hashable) -> set[str] | None:
        """Return the active proven-clean key set for `sig`, clearing stale epochs if `sig` changed."""
        cur_sig, cur_keys = self._state
        if cur_sig == sig:
            return cur_keys
        with self._lock:
            cur_sig, cur_keys = self._state
            if cur_sig != sig:
                cur_keys = set()
                self._state = (sig, cur_keys)
            return cur_keys

    def record_clean(self, key: str, sig: Hashable) -> None:
        """Insert a proven-clean short ASCII dict key into the bounded store for `sig`."""
        with self._lock:
            cur_sig, cur_keys = self._state
            if cur_sig != sig:
                self._state = (sig, {key})
                return
            if len(cur_keys) >= self._maxsize:
                self._state = (sig, {key})
                return
            cur_keys.add(key)

    def clear(self) -> None:
        """Drop all cached clean keys immediately."""
        with self._lock:
            self._state = ((), set())


def redact_non_str_key(
    key: object,
    api: bool,
    depth: int,
    seen: set[int],
    budget: list[int],
    scrubbers: tuple[ScrubberFn, ...],
    redact_with_fn: Callable[[str, tuple[ScrubberFn, ...]], str],
) -> object:
    """Recursively redact non-string mapping keys (tuples, frozensets, bytes, exceptions)."""
    if key is None or isinstance(key, (bool, int, float)):
        return key
    if isinstance(key, (str, bytes, bytearray)):
        raw_s = key if isinstance(key, str) else bytes(key).decode("utf-8", errors="replace")
        return redact_with_fn(raw_s, scrubbers)
    err_tok = "<unprintable>" if api else f"<{type(key).__name__}>"
    if isinstance(key, (tuple, frozenset)):
        vid = id(key)
        if vid in seen or depth >= 16 or budget[0] <= 0:
            return "(...)" if isinstance(key, tuple) else "frozenset({...})"
        budget[0] -= 1
        seen.add(vid)
        try:
            items: list[object] = []
            for idx, el in enumerate(key):
                if idx >= 64 or budget[0] <= 0:
                    items.append("...")
                    break
                items.append(redact_non_str_key(el, api, depth + 1, seen, budget, scrubbers, redact_with_fn))
            return tuple(items) if isinstance(key, tuple) else frozenset(items)
        except TypeError:
            pass
        finally:
            seen.discard(vid)
    out = redact_with_fn(_safe_text(key, err_tok, depth, seen, budget), scrubbers)
    return out[:512] if api and isinstance(key, BaseException) and len(out) > 512 else out


def make_clean_key_cache(
    redact_with_fn: Callable[[str, tuple[ScrubberFn, ...]], str],
    is_secret_key_fn: Callable[[object], bool],
) -> PositiveCleanKeyCache:
    """Create a `PositiveCleanKeyCache` instance (predicates kept for explicit call-site binding)."""
    _ = (redact_with_fn, is_secret_key_fn)
    return PositiveCleanKeyCache(maxsize=_CLEAN_KEY_CACHE_MAXSIZE)
