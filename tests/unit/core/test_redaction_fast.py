"""Equivalence and security-parity tests for `redaction-fast` (`backend/core/redaction.py`)."""

from __future__ import annotations

from collections.abc import Mapping
import gc
import itertools
import json
import os
from pathlib import Path
import re
import types
from unittest.mock import patch
from urllib.parse import quote, urlparse

from backend.core import env as env_mod
from backend.core import redaction as red_mod

_REPO_ROOT = Path(__file__).resolve().parents[3]
_GOLDENS_ROOT = _REPO_ROOT / "tests" / "goldens" / "reference"
_LEGACY_MAX_KEY_NODES = 256
_LEGACY_MAX_KEY_CHARS = 4096
_LEGACY_MAX_TREE_NODES = 32_768
_LEGACY_MAX_TREE_DEPTH = 64
_SAFE_ERRS = (TypeError, ValueError, OSError, RuntimeError, AttributeError, LookupError, OverflowError, RecursionError)


def _legacy_clip(text: str, limit: int = _LEGACY_MAX_KEY_CHARS) -> str:
    return text if len(text) <= limit else text[:limit] + "...[truncated]"


def _legacy_safe_text(val: object, default: str, depth: int, seen: set[int], budget: list[int]) -> str:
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
        return default if isinstance(raw, os.PathLike) else _legacy_safe_text(raw, default, depth + 1, seen, budget)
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
                        return _legacy_clip(str(val), 16_384)
                    except _SAFE_ERRS:
                        pass
                args = getattr(val, "args", ())
                if not isinstance(args, (tuple, list)) or not args:
                    return "" if str_fn is BaseException.__str__ else type(val).__name__
                if len(args) == 1:
                    a0 = args[0]
                    return (
                        _legacy_clip(repr(a0) if isinstance(val, KeyError) else a0, 16_384)
                        if isinstance(a0, str)
                        else _legacy_clip(_legacy_safe_text(a0, f"<{type(a0).__name__}>", d, seen, budget))
                    )
                parts = [
                    repr(a) if isinstance(a, str) else _legacy_safe_text(a, f"<{type(a).__name__}>", d, seen, budget)
                    for a in args[:8]
                    if budget[0] > 0
                ] + ([f"...+{len(args) - 8}"] if len(args) > 8 else [])
                return _legacy_clip(f"({', '.join(parts)})")
            if isinstance(val, Mapping):
                pairs = [
                    f"{_legacy_safe_text(k, '<key>', d, seen, budget)!r}: {_legacy_safe_text(v, '<val>', d, seen, budget)!r}"
                    for k, v in itertools.islice(val.items(), 32)
                    if budget[0] > 0
                ]
                return _legacy_clip("{" + ", ".join(pairs) + "}")
            items = [
                _legacy_safe_text(el, f"<{type(el).__name__}>", d, seen, budget)
                for el in itertools.islice(val, 64)
                if budget[0] > 0
            ]
            inner = ", ".join(items)
            return _legacy_clip(
                (f"({inner},)" if len(val) == 1 else f"({inner})") if isinstance(val, tuple) else f"[{inner}]"
            )
        finally:
            seen.discard(vid)
    try:
        return str(val)
    except _SAFE_ERRS:
        return f"<{type(val).__name__}>"


def _legacy_scrub_configured_webhook(text: str) -> str:
    raw_hook = env_mod.get_env("SPACEINVASION_ALERT_WEBHOOK_URL", "").strip()
    if not raw_hook:
        return text
    candidates: list[str] = [raw_hook]
    try:
        encoded = quote(raw_hook, safe="")
        if encoded and encoded != raw_hook:
            candidates.append(encoded)
        parsed = urlparse(raw_hook)
        if parsed.netloc and parsed.path and parsed.path != "/":
            host_path = f"{parsed.netloc}{parsed.path}"
            base_no_query = f"{parsed.scheme}://{host_path}" if parsed.scheme else host_path
            candidates.extend((base_no_query, host_path))
            if parsed.query:
                candidates.append(f"{host_path}?{parsed.query}")
    except ValueError:
        pass
    out = text
    for tok in sorted(set(candidates), key=len, reverse=True):
        if tok in out:
            out = out.replace(tok, "REDACTED")
    return out


_LEGACY_FAST_MARKER_RE = re.compile(r"sid|pass|cookie|api_key|api-key|secret|auth|bearer|webhook")
_LEGACY_CONFUSABLES: tuple[str, ...] = ("\u0130", "\u0131", "\u017f", "\u212a")


def _legacy_redact_text(text: str) -> str:
    if not text or len(text) < 5:
        return text
    # Independently verify cached webhook scrubber and original fast-marker regex gate.
    scrubbed = _legacy_scrub_configured_webhook(text)
    assert env_mod.scrub_configured_webhook(text) == scrubbed
    low = scrubbed.lower()
    has_dsn = "://" in scrubbed and "@" in scrubbed and "postgres" in low
    if not has_dsn and _LEGACY_FAST_MARKER_RE.search(low) is None:
        if scrubbed.isascii() or not any(c in scrubbed for c in _LEGACY_CONFUSABLES):
            return scrubbed
    return red_mod.redact_text(text)


def _legacy_is_clean_api_key(key: str) -> bool:
    return (
        bool(key)
        and len(key) <= 64
        and key.isascii()
        and _legacy_redact_text(key) == key
        and not red_mod.is_secret_dict_key(key)
    )


def _legacy_redact_key(key: object, api: bool, depth: int, seen: set[int], budget: list[int]) -> object:
    if key is None or isinstance(key, (bool, int, float)):
        return key
    if isinstance(key, (str, bytes, bytearray)):
        return _legacy_redact_text(key if isinstance(key, str) else bytes(key).decode("utf-8", errors="replace"))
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
                items.append(_legacy_redact_key(el, api, depth + 1, seen, budget))
            return tuple(items) if isinstance(key, tuple) else frozenset(items)
        except TypeError:
            pass
        finally:
            seen.discard(vid)
    out = _legacy_redact_text(_legacy_safe_text(key, err_tok, depth, seen, budget))
    return out[:512] if api and isinstance(key, BaseException) and len(out) > 512 else out


def _legacy_redact_tree(obj: object, api: bool, depth: int, seen: set[int], budget: list[int]) -> object:
    if obj is None or isinstance(obj, (bool, int, float)):
        return obj
    if isinstance(obj, str):
        return obj if (len(obj) < 5 and obj.isascii()) else _legacy_redact_text(obj)
    if not isinstance(obj, (dict, list, tuple)):
        if isinstance(obj, (bytes, bytearray)):
            return _legacy_redact_text(bytes(obj).decode("utf-8", errors="replace"))
        if isinstance(obj, (BaseException, os.PathLike)):
            err_tok = "<unprintable>" if api else f"<{type(obj).__name__}>"
            out = _legacy_redact_text(_legacy_safe_text(obj, err_tok, 0, set(), [_LEGACY_MAX_KEY_NODES]))
            return out[:2048] if api and isinstance(obj, BaseException) and len(out) > 2048 else out
        if not isinstance(obj, (Mapping, set, frozenset)):
            return obj
    vid = id(obj)
    if vid in seen or depth >= _LEGACY_MAX_TREE_DEPTH or budget[0] <= 0:
        return "[Cycle]" if vid in seen else "[Truncated]"
    budget[0] -= 1
    seen.add(vid)
    try:
        if isinstance(obj, dict) or (not isinstance(obj, (list, tuple, set, frozenset)) and isinstance(obj, Mapping)):
            out_map: dict[object, object] = {}
            for k, v in obj.items():
                if budget[0] <= 0:
                    out_map["[Truncated]"] = "[Truncated]"
                    break
                if type(k) is str and _legacy_is_clean_api_key(k):
                    out_map[k] = _legacy_redact_tree(v, api, depth + 1, seen, budget)
                    continue
                ck: object = (
                    _legacy_redact_text(k)
                    if isinstance(k, str)
                    else _legacy_redact_key(k, api, 0, set(), [_LEGACY_MAX_KEY_NODES])
                )
                if isinstance(ck, str) and red_mod.is_secret_dict_key(ck):
                    empty_b = isinstance(v, (bytes, bytearray)) and not v
                    out_map[ck] = v if (v is None or v == "") else ("" if empty_b else "REDACTED")
                else:
                    out_map[ck] = _legacy_redact_tree(v, api, depth + 1, seen, budget)
            return out_map
        out_list: list[object] = []
        for item in obj if isinstance(obj, (list, tuple, set, frozenset)) else ():
            if budget[0] <= 0:
                out_list.append("[Truncated]")
                break
            out_list.append(_legacy_redact_tree(item, api, depth + 1, seen, budget))
        return out_list
    finally:
        seen.discard(vid)


def _legacy_redact(obj: object, *, api: bool) -> object:
    return _legacy_redact_tree(obj, api, 0, set(), [_LEGACY_MAX_TREE_NODES])


def test_new_redaction_matches_legacy_on_every_golden_payload() -> None:
    """Old and new `redact_api_payload` / `redact_sensitive` match bit-for-bit across all golden JSONs."""
    golden_files = sorted(_GOLDENS_ROOT.rglob("*.json"))
    live_golden = _REPO_ROOT / "tests" / "goldens" / "live" / "sanitized_live_outputs.json"
    if live_golden.is_file():
        golden_files.append(live_golden)
    assert len(golden_files) >= 100

    payloads = [(path.name, json.loads(path.read_text(encoding="utf-8"))) for path in golden_files]
    hook_url = "https://hooks.example.test/notify/SECRET_WEBHOOK_TOKEN_9182?k=1"

    for env_patch in (
        {"SPACEINVASION_ALERT_WEBHOOK_URL": ""},
        {"SPACEINVASION_ALERT_WEBHOOK_URL": hook_url},
    ):
        with patch.dict(os.environ, env_patch, clear=False):
            for name, data in payloads:
                assert red_mod.redact_api_payload(data) == _legacy_redact(data, api=True), name
                assert red_mod.redact_sensitive(data) == _legacy_redact(data, api=False), name


def test_new_redaction_matches_legacy_on_session_id_and_adversarial_keys() -> None:
    """Keys looking like session IDs, confusables, webhooks, and 8k sector keys match legacy identically."""
    hook_url = "https://ntfy.sh/secret_topic_token_7711?auth=abc"
    probe_keys = [
        "sid",
        "SID",
        "Sid",
        "user_sid",
        "session-sid",
        "x_sid",
        "s\u0131d",
        "\u017fid",
        "S\u0130D",
        "password",
        "user_password",
        "db-passwd",
        "api_key",
        "api-key",
        "x-api-key",
        "secret",
        "client_secret",
        "authorization",
        "proxy_authorization",
        "cookie",
        "session_cookie",
        "webhook",
        "webhook_url",
        "alert_webhook",
        "sid=KEY_SID_001",
        "https://spaceinvasion.bitmeup.com/indexGame.es?sid=KEY_SID_002",
        "foo?password=KEY_PW_003",
        "Bearer KEY_BEARER_004",
        hook_url,
        "has_sid",
        "no_password",
        "allow_webhook",
        "is_secret",
        "enable_cookie",
        "bsid",
        "",
        "a" * 64,
        "a" * 65,
        "\u0130",
        "\u0131",
        "1:1",
        "20:400",
        "03:120:01",
    ]
    sample: dict[object, object] = {k: f"val_for_{i}_?sid=VAL_{i}_{hook_url}" for i, k in enumerate(probe_keys)}
    sample["empty_sid"] = ""
    sample["sid_empty_str"] = ""
    sample["sid_none"] = None
    sample["sid_bytes_empty"] = b""
    sample["sid_bytes_nonempty"] = b"RAW_SECRET"
    sample[("tuple_key", "sid=TUP_SECRET")] = [
        "plain",
        "ok",
        "s\u0131d=UNI_VAL",
        b"bytes?sid=BYT_VAL",
        Path("/tmp/page?sid=PATH_VAL.html"),
        RuntimeError("boom ?sid=EXC_VAL"),
    ]
    sample["scanned_systems"] = {f"{(i // 400) + 1}:{(i % 400) + 1}": 1_700_000_000.0 - i for i in range(8_000)}
    sample["scanned_systems_mixed"] = {"1:1": 1.0, "sid": "MIXED_SECRET", "20:400": 2.0}
    sample["self"] = sample

    with patch.dict(os.environ, {"SPACEINVASION_ALERT_WEBHOOK_URL": hook_url}, clear=False):
        for key in probe_keys:
            assert red_mod.is_clean_api_key(key) == _legacy_is_clean_api_key(key), repr(key)
        assert red_mod.redact_api_payload(sample) == _legacy_redact(sample, api=True)
        assert red_mod.redact_sensitive(sample) == _legacy_redact(sample, api=False)

        red_out = red_mod.redact_api_payload(sample)
        assert isinstance(red_out, dict)
        assert red_out["sid"] == "REDACTED"
        assert red_out["s\u0131d"] == "REDACTED"
        assert red_out["\u017fid"] == "REDACTED"
        assert red_out["scanned_systems_mixed"]["sid"] == "REDACTED"
        serialized = repr(red_out)
        for secret in ("KEY_SID_001", "KEY_SID_002", "KEY_PW_003", "MIXED_SECRET", "secret_topic_token_7711"):
            assert secret not in serialized


def test_clean_key_cache_respects_dynamic_webhook_env_and_custom_scrubbers() -> None:
    """Changing `SPACEINVASION_ALERT_WEBHOOK_URL` or adding custom scrubbers never serves stale cache."""
    dynamic_key = "https://ntfy.sh/dynamic_topic_4242"

    # 1. Warm cache while webhook is unset -> key is clean.
    with patch.dict(os.environ, {"SPACEINVASION_ALERT_WEBHOOK_URL": ""}, clear=False):
        assert red_mod.is_clean_api_key(dynamic_key) is True
        res_before = red_mod.redact_api_payload({dynamic_key: "hello"})
        assert isinstance(res_before, dict) and dynamic_key in res_before

    # 2. Set webhook URL matching that exact key -> must NOT return stale cached True.
    with patch.dict(os.environ, {"SPACEINVASION_ALERT_WEBHOOK_URL": dynamic_key}, clear=False):
        assert red_mod.is_clean_api_key(dynamic_key) is False
        res_after = red_mod.redact_api_payload({dynamic_key: "hello", "msg": f"sent to {dynamic_key}"})
        assert isinstance(res_after, dict)
        assert dynamic_key not in res_after
        assert "REDACTED" in res_after
        assert res_after["msg"] == "sent to REDACTED"

    # 3. Custom un-resolved scrubber still applies to dict keys and values.
    def _custom_scrub(txt: str) -> str:
        return txt.replace("CUSTOM_TOKEN_99", "REDACTED")

    red_mod.register_text_scrubber(_custom_scrub)
    try:
        assert red_mod.is_clean_api_key("CUSTOM_TOKEN_99") is False
        out = red_mod.redact_api_payload({"CUSTOM_TOKEN_99": "v", "k": "hit CUSTOM_TOKEN_99"})
        assert isinstance(out, dict)
        assert "CUSTOM_TOKEN_99" not in out
        assert out["k"] == "hit REDACTED"
    finally:
        red_mod.unregister_text_scrubber(_custom_scrub)


def _reachable_strings(root: object, *, skip_ids: frozenset[int] = frozenset(), max_nodes: int = 80_000) -> set[str]:
    """Collect all `str` objects reachable from `root` within `backend.core` (excluding stdlib globals)."""
    found: set[str] = set()
    seen: set[int] = set(skip_ids) | {id(os.environ)}
    stack: list[object] = [root]
    while stack and len(seen) < max_nodes:
        cur = stack.pop()
        cid = id(cur)
        if cid in seen:
            continue
        seen.add(cid)
        if isinstance(cur, str):
            found.add(cur)
            continue
        if isinstance(cur, (int, float, bool, bytes, type(None), type)):
            continue
        if isinstance(cur, types.ModuleType) and not str(cur.__name__).startswith("backend.core"):
            continue
        if isinstance(cur, types.FunctionType):
            if not str(cur.__module__ or "").startswith("backend.core"):
                continue
            for ref in gc.get_referents(cur):
                if ref is cur.__globals__ and id(ref) in seen:
                    continue
                if id(ref) not in seen:
                    stack.append(ref)
            continue
        for ref in gc.get_referents(cur):
            if id(ref) not in seen:
                stack.append(ref)
    return found


def test_secret_dict_keys_are_never_retained_in_clean_key_cache() -> None:
    """Non-clean dict keys (`sid=...`, `password=...`, webhook URL) must never be stored in cache heap."""
    secret_keys = (
        "sid=HEAP_RETENTION_SID_99182",
        "password=HEAP_RETENTION_PW_77312",
        "user_sid",
        "x-api-key",
    )
    with patch.dict(os.environ, {"SPACEINVASION_ALERT_WEBHOOK_URL": ""}, clear=False):
        red_mod.redact_api_payload({k: "val" for k in secret_keys})
        for key in secret_keys:
            assert red_mod.is_clean_api_key(key) is False
        gc.collect()
        retained = _reachable_strings(red_mod)
        for key in secret_keys:
            assert key not in retained, f"Non-clean key retained in redaction cache heap: {key!r}"


def test_rotated_and_unset_webhook_urls_are_not_retained_and_sig_is_digest() -> None:
    """`resolve_webhook_scrubber` uses a SHA-256 digest and drops rotated or cleared webhook URLs from heap."""
    hook_a = "https://ntfy.sh/rotated_old_secret_topic_11111"
    hook_b = "https://ntfy.sh/rotated_new_secret_topic_22222"

    with patch.dict(os.environ, {"SPACEINVASION_ALERT_WEBHOOK_URL": hook_a}, clear=False):
        sig_a, sc_a = env_mod.resolve_webhook_scrubber()
        assert sc_a is not None
        assert len(sig_a) == 64 and hook_a not in sig_a and "rotated_old_secret_topic_11111" not in sig_a
        red_mod.redact_api_payload({"1:1": 1.0, hook_a: "v", "msg": hook_a})
        # Active raw webhook URL must not appear in `redaction` / clean-key cache (only digest is stored).
        red_strings = _reachable_strings(red_mod, skip_ids=frozenset({id(env_mod), id(env_mod.__dict__)}))
        assert not any("rotated_old_secret_topic_11111" in s for s in red_strings)

    # Rotate to hook_b -> hook_a must disappear from BOTH env and redaction module referents.
    with patch.dict(os.environ, {"SPACEINVASION_ALERT_WEBHOOK_URL": hook_b}, clear=False):
        sig_b, sc_b = env_mod.resolve_webhook_scrubber()
        assert sc_b is not None and sig_b != sig_a and len(sig_b) == 64
        red_mod.redact_api_payload({"1:1": 2.0, "msg": hook_b})
        del sc_a
        gc.collect()
        for mod_obj in (env_mod, red_mod):
            retained = _reachable_strings(mod_obj)
            assert not any("rotated_old_secret_topic_11111" in s for s in retained)

    # Unset webhook -> hook_b must also disappear from BOTH env and redaction module referents.
    with patch.dict(os.environ, {"SPACEINVASION_ALERT_WEBHOOK_URL": ""}, clear=False):
        sig_empty, sc_empty = env_mod.resolve_webhook_scrubber()
        assert sig_empty == "" and sc_empty is None
        red_mod.redact_api_payload({"1:1": 3.0})
        del sc_b
        gc.collect()
        for mod_obj in (env_mod, red_mod):
            retained = _reachable_strings(mod_obj)
            assert not any("rotated_new_secret_topic_22222" in s for s in retained)
