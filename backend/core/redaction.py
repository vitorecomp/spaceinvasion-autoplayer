"""Canonical secret redaction for logs, errors, API payloads, configs, and DB DSNs."""

from __future__ import annotations

from collections.abc import Hashable, Mapping
import functools
import os
import re
from typing import TypeVar, overload
from urllib.parse import parse_qs, urlparse, urlunparse

from backend.core._redaction_cache import (
    ScrubberFn,
    make_clean_key_cache,
    redact_non_str_key,
    resolve_active_scrubbers,
)
from backend.core._redaction_cache import (
    _clip as _clip,
)
from backend.core._redaction_cache import (
    _safe_text as _safe_text,
)
from backend.core._redaction_cache import (
    register_text_scrubber as register_text_scrubber,
)
from backend.core._redaction_cache import (
    unregister_text_scrubber as unregister_text_scrubber,
)

_KT = TypeVar("_KT")

SECRET_DICT_KEYS = frozenset("sid password passwd cookie api_key secret authorization webhook_url webhook".split())
_SECRET_STEMS = tuple("password passwd cookie api_key api-key secret authorization sid webhook_url webhook".split())
_BENIGN_PREFIXES = frozenset("has no non without is allow require enable disable need check use missing empty".split())
_CONFUSABLES: tuple[str, ...] = ("\u0130", "\u0131", "\u017f", "\u212a")
_MAX_KEY_NODES, _MAX_TREE_NODES, _MAX_TREE_DEPTH = 256, 32_768, 64


def is_secret_dict_key(key: object) -> bool:
    """Return True if ``key`` names a secret field (handling Unicode confusables and benign prefixes)."""
    if not isinstance(key, str) or not (low := key.strip().lower()):
        return False
    if not low.isascii():
        low = low.replace("i\u0307", "i").replace("\u0131", "i").replace("\u017f", "s")
    if low == "api-key" or low in SECRET_DICT_KEYS:
        return True
    for stem in _SECRET_STEMS:
        if not low.endswith(stem):
            continue
        prefix = low[: len(low) - len(stem)]
        if not prefix or prefix[-1] not in ("_", "-"):
            return not prefix
        parts = [p for p in prefix.strip("_-").replace("-", "_").split("_") if p]
        return (not parts) or (all(p.isascii() and p.isalnum() for p in parts) and parts[0] not in _BENIGN_PREFIXES)
    return False


_PRE = r"[_-]*(?:[a-z0-9]+[_-]+)*"
_K_ALL = rf"(?P<key>{_PRE}(?:sid|password|passwd|cookie|api_key|api-key|secret|authorization|webhook_url|webhook))"
_K_KV = rf"(?P<key>{_PRE}(?:password|passwd|cookie|api_key|api-key|secret|webhook_url|webhook))"
_K_AUTH, _SCHEME = rf"(?P<key>{_PRE}authorization)", r"(?:bearer|basic|token|digest)"
_KV_SEP, _SCH_SEP = r"(?:[ \t]*[:=][ \t]*|%(?:25){0,4}3[ad])", r"(?:[ \t]+|%(?:25){0,4}20|\+)"
_SAFE_CH, _STOP = r"[^\s&,;\"'`<>#)}\]\[]", r"%(?:25){0,4}(?:26|23|3[bce]|22|27|5[bd])"
_UNQ = rf"(?:(?!%(?:25){{0,4}}(?:26|23|20|09|0[ad]|22|27|3[bce]|5[bd])){_SAFE_CH})+"


def _qpat(p: str) -> str:
    return (
        rf"(?P<{p}_vq>[\"'])(?:(?P<{p}_qval>(?:(?!(?P={p}_vq))(?:\\[^\r\n]|[^\\\r\n]))+)(?P<{p}_cq>(?P={p}_vq))|"
        rf"(?!(?P={p}_vq)|\\?[\"'])(?P<{p}_uqval>{_UNQ}))|"
        rf"(?P<{p}_evq2>\\\\(?P<{p}_ec2>[\"']))(?:(?P<{p}_eqval2>(?:[^\\\r\n]|\\\\(?!(?P={p}_ec2))|"
        rf"\\(?!(?P={p}_ec2)|\\)|\\\\\\(?P={p}_ec2))+)(?P<{p}_ecq2>(?P={p}_evq2))|"
        rf"(?!(?P={p}_evq2)|\\?[\"'])(?P<{p}_euqval2>{_UNQ}))|"
        rf"(?P<{p}_evq>\\(?P<{p}_ec>[\"']))(?:(?P<{p}_eqval>(?:[^\\\r\n]|\\\\\\\\|\\\\\\(?P={p}_ec)|"
        rf"\\\\(?!(?P={p}_ec))[^\\\r\n]|\\(?!(?P={p}_ec))[^\\\r\n])+)(?P<{p}_ecq>(?P={p}_evq))|"
        rf"(?!(?P={p}_evq)|\\?[\"'])(?P<{p}_euqval>{_UNQ}))"
    )


def _dpat(p: str) -> str:
    return (
        f"{_qpat(p)}|"
        rf"(?P<{p}_bk><)(?:(?P<{p}_bkval>[ \t]*[^\s<>\r\n][^<>\r\n]*)(?P<{p}_bkc>>)|(?P<{p}_ubkval>{_UNQ}))|"
        rf"(?P<{p}_sb>\[)(?:(?P<{p}_sbval>[ \t]*[^\s\[\]\r\n][^\[\]\r\n]*)(?P<{p}_sbc>\])|(?P<{p}_usbval>{_UNQ}))|"
        rf"(?P<{p}_pq>%(?:25){{0,4}}(?:22|27))(?:(?P<{p}_pqval>(?:(?!(?P={p}_pq)|{_STOP}){_SAFE_CH})+)(?P<{p}_pqc>(?P={p}_pq))|(?P<{p}_upqval>{_UNQ}))|"
        rf"(?P<{p}_pb>%(?:25){{0,4}}3c)(?:(?P<{p}_pbval>(?:(?!{_STOP}){_SAFE_CH})+)(?P<{p}_pbc>%(?:25){{0,4}}3e)|(?P<{p}_upbval>{_UNQ}))|"
        rf"(?P<{p}_psb>%(?:25){{0,4}}5b)(?:(?P<{p}_psbval>(?:(?!{_STOP}){_SAFE_CH})+)(?P<{p}_psbc>%(?:25){{0,4}}5d)|(?P<{p}_upsbval>{_UNQ}))|"
        rf"(?!(?:\\?[\"']|<|\[|%(?:25){{0,4}}(?:22|27|3c|5b)))(?P<{p}_uval>{_UNQ})"
    )


_FMT_Q = (("vq", "cq", None), ("evq2", "ecq2", None), ("evq", "ecq", None))
_FMT_U = (("bk", "bkc", ">"), ("sb", "sbc", "]"), ("pq", "pqc", None), ("pb", "pbc", None), ("psb", "psbc", None))


def _fmt_val(match: re.Match[str], p: str, *, quoted_only: bool = False) -> str:
    for ok, ck, close_ch in _FMT_Q if quoted_only else (_FMT_Q + _FMT_U):
        if (tok := match.group(f"{p}_{ok}")) is not None:
            return f"{tok}REDACTED{(close_ch or tok) if match.group(f'{p}_{ck}') is not None else ''}"
    return "" if quoted_only else "REDACTED"


_JSON_KV_RE = re.compile(rf"(?P<prefix>(?P<kq>\\{{0,2}}[\"']){_K_ALL}(?P=kq)[ \t]*:[ \t]*)(?:{_qpat('j')})", re.I)
_URLENC_JSON_RE = re.compile(
    rf"(?P<prefix>(?P<kq>%(?:25){{0,4}}(?:22|27)){_K_ALL}(?P=kq)(?:[ \t]|%(?:25){{0,4}}20|\+)*(?::|%(?:25){{0,4}}3a)"
    rf"(?:[ \t]|%(?:25){{0,4}}20|\+)*)(?:{_qpat('uj')}|(?P<uj_pq>%(?:25){{0,4}}(?:22|27))"
    rf"(?:(?P<uj_pqval>(?:(?!(?P=uj_pq)|{_STOP}){_SAFE_CH})+)(?P<uj_pqc>(?P=uj_pq))|(?P<uj_upqval>{_UNQ})))",
    re.I,
)
_QUOTED_KV_RE = re.compile(rf"(?P<prefix>(?<![\w-]){_K_ALL}{_KV_SEP}(?:{_SCHEME}{_SCH_SEP})?)(?:{_qpat('qk')})", re.I)
_AUTH_HDR_RE = re.compile(
    rf"(?<![\w-])(?P<hdr>{_K_AUTH}{_KV_SEP})(?:(?P<scheme>{_SCHEME}{_SCH_SEP})(?:{_dpat('s')})|"
    rf"(?!{_SCHEME}(?:{_SCH_SEP}|$|(?=[&,;\"'`<>#)}}\[%]|\])))(?:{_dpat('r')}))",
    re.I,
)
_BEARER_RE = re.compile(
    rf"(?P<prefix>(?:(?<![A-Za-z0-9_])|%(?:25){{0,4}}(?:20|22|27|3[acd]|2c|5b|7b))bearer(?:[ \t]+|%(?:25){{0,4}}20))(?:{_dpat('b')})",
    re.I,
)
_SID_RE = re.compile(
    rf"(?P<bprefix>(?<![\w-])|%(?:25){{0,4}}(?:3[fb]|26|3b|20|09|22|27))(?P<key>{_PRE}sid)(?P<sep>=|%(?:25){{0,4}}3d)(?:{_dpat('sid')})",
    re.I,
)
_KV_RE = re.compile(rf"(?<![\w-]){_K_KV}(?P<sep>{_KV_SEP})(?:{_dpat('kv')})", re.I)
_DSN_RE = re.compile(r"(postgres(?:ql)?(?:\+[a-z0-9_]+)?://[^:/@\s\"'<>]*:)[^@\s\"'<>]+(@)", re.I)
_HTML_INP_RE = re.compile(r"<input\b[^>]*>", re.I)
_HTML_NAME_RE = re.compile(r"""(?<![\w-])name\s*=\s*(?:"(?P<dq>[^"]*)"|'(?P<sq>[^']*)'|(?P<uq>[^\s"'=<>`/]+))""", re.I)
_HTML_VAL_RE = re.compile(
    r"""(?P<prefix>(?<![\w-])value\s*=\s*)(?:"(?P<dq>[^"]+)"|'(?P<sq>[^']+)'|(?P<uq>[^\s"'=<>`]+?)(?=(?:\s|/>|>|$)))""",
    re.I,
)
_WD_STACK_RE = re.compile(r"(?:\r?\n|\s)+Stacktrace:\s*(?:\r?\n\s*#\d+\s+[^\r\n]*)*.*$", re.DOTALL)
_WD_INFO_RE = re.compile(r"(?:\r?\n|\s)+\((?:Session|Driver|Build) info:[^\r\n)]*\)", re.I)


def _sub_html_input(match: re.Match[str]) -> str:
    if (m_name := _HTML_NAME_RE.search(tag := match.group(0))) is None:
        return tag
    dq = m_name.group("dq")
    if not is_secret_dict_key(dq if dq is not None else (m_name.group("sq") or m_name.group("uq") or "")):
        return tag

    def _val(vm: re.Match[str]) -> str:
        pre, dq, sq = vm.group("prefix"), vm.group("dq"), vm.group("sq")
        if dq is not None or sq is not None:
            return f'{pre}"REDACTED"' if dq is not None else f"{pre}'REDACTED'"
        return vm.group(0) if (vm.group("uq") or "") in ('""', "''") else f"{pre}REDACTED"

    return _HTML_VAL_RE.sub(_val, tag)


def _sub_secret(match: re.Match[str], p: str, mode: str) -> str:
    if mode == "bearer":
        return f"{match.group('prefix')}{_fmt_val(match, p)}"
    if not is_secret_dict_key(match.group("key")):
        return match.group(0)
    if mode == "quoted":
        return f"{match.group('prefix')}{_fmt_val(match, p, quoted_only=True)}"
    if mode == "urlenc":
        if quoted := _fmt_val(match, p, quoted_only=True):
            return f"{match.group('prefix')}{quoted}"
        pq = match.group("uj_pq")
        return f"{match.group('prefix')}{pq}REDACTED{pq if match.group('uj_pqc') is not None else ''}"
    if mode == "auth":
        hdr, scheme = match.group("hdr"), match.group("scheme")
        return f"{hdr}{_fmt_val(match, 'r')}" if scheme is None else f"{hdr}{scheme}{_fmt_val(match, 's')}"
    head = f"{match.group('bprefix') if mode == 'sid' else ''}{match.group('key')}{match.group('sep')}"
    return f"{head}{_fmt_val(match, p)}"


_TEXT_RULES = (
    (_JSON_KV_RE, "j", "quoted"),
    (_URLENC_JSON_RE, "uj", "urlenc"),
    (_QUOTED_KV_RE, "qk", "quoted"),
    (_AUTH_HDR_RE, "s", "auth"),
    (_BEARER_RE, "b", "bearer"),
    (_SID_RE, "sid", "sid"),
    (_KV_RE, "kv", "kv"),
)


def _redact_text_with(text: str, scrubbers: tuple[ScrubberFn, ...]) -> str:
    if not text or len(text) < 5:
        return text
    out = text
    for scrubber in scrubbers:
        out = scrubber(out)
    low = out.lower()
    has_dsn = "://" in out and "@" in out and "postgres" in low
    if not has_dsn and not (
        "sid" in low
        or "pass" in low
        or "cookie" in low
        or "api_key" in low
        or "api-key" in low
        or "secret" in low
        or "auth" in low
        or "bearer" in low
        or "webhook" in low
    ):
        if out.isascii() or not any(c in out for c in _CONFUSABLES):
            return out
    if has_dsn:
        out = _DSN_RE.sub(r"\1***\2", out)
    if "<input" in low:
        out = _HTML_INP_RE.sub(_sub_html_input, out)
    for regex, p, mode in _TEXT_RULES:
        out = regex.sub(functools.partial(_sub_secret, p=p, mode=mode), out)
    return out


def redact_text(text: str) -> str:
    """Scrub session tokens, auth headers, webhook URLs, secret KVs, HTML secret inputs, and DSN passwords."""
    if not text or len(text) < 5:
        return text
    _, scrubbers = resolve_active_scrubbers()
    return _redact_text_with(text, scrubbers)


_CLEAN_KEY_CACHE = make_clean_key_cache(_redact_text_with, is_secret_dict_key)


def _is_clean_api_key_fast(
    key: str,
    sig: Hashable | None,
    scrubbers: tuple[ScrubberFn, ...],
    clean_set: set[str] | None,
) -> bool:
    if clean_set is not None and key in clean_set:
        return True
    if not key or len(key) > 64 or not key.isascii():
        return False
    if _redact_text_with(key, scrubbers) != key or is_secret_dict_key(key):
        return False
    if sig is not None:
        _CLEAN_KEY_CACHE.record_clean(key, sig)
    return True


def is_clean_api_key(key: str) -> bool:
    """Fast cached check for short ASCII dict keys containing no secret tokens."""
    if not key or len(key) > 64 or not key.isascii():
        return False
    sig, scrubbers = resolve_active_scrubbers()
    clean_set = _CLEAN_KEY_CACHE.get_clean_set(sig) if sig is not None else None
    return _is_clean_api_key_fast(key, sig, scrubbers, clean_set)


def redact_db_url(url_or_path: object) -> str:
    """Mask password credentials in PostgreSQL DSNs while preserving host/socket/query structure."""
    txt = str(url_or_path or "").strip()
    if not txt.lower().startswith(("postgresql://", "postgres://", "postgresql+")):
        return redact_text(txt)
    try:
        parsed = urlparse(txt)
        is_unix = any(str(h).strip().startswith("/") for h in parse_qs(parsed.query).get("host", ()))
        q = redact_text(parsed.query)
        if parsed.password or q != parsed.query:
            netloc = parsed.netloc
            if parsed.password:
                user = f"{parsed.username}:***" if parsed.username else "***"
                host = parsed.hostname if parsed.hostname is not None else ("" if is_unix else "127.0.0.1")
                netloc = f"{user}@{host}:{parsed.port}" if parsed.port else f"{user}@{host}"
            return urlunparse((parsed.scheme, netloc, parsed.path, parsed.params, q, parsed.fragment))
        return txt
    except ValueError:
        return _DSN_RE.sub(r"\1***\2", txt)


def _redact_tree(
    obj: object,
    api: bool,
    depth: int,
    seen: set[int],
    budget: list[int],
    sig: Hashable | None,
    scrubbers: tuple[ScrubberFn, ...],
    clean_set: set[str] | None,
) -> object:
    if obj is None or isinstance(obj, (bool, int, float)):
        return obj
    if isinstance(obj, str):
        return obj if (len(obj) < 5 and obj.isascii()) else _redact_text_with(obj, scrubbers)
    if not isinstance(obj, (dict, list, tuple)):
        if isinstance(obj, (bytes, bytearray)):
            return _redact_text_with(bytes(obj).decode("utf-8", errors="replace"), scrubbers)
        if isinstance(obj, (BaseException, os.PathLike)):
            err_tok = "<unprintable>" if api else f"<{type(obj).__name__}>"
            out = _redact_text_with(_safe_text(obj, err_tok, 0, set(), [_MAX_KEY_NODES]), scrubbers)
            return out[:2048] if api and isinstance(obj, BaseException) and len(out) > 2048 else out
        if not isinstance(obj, (Mapping, set, frozenset)):
            return obj
    vid = id(obj)
    if vid in seen or depth >= _MAX_TREE_DEPTH or budget[0] <= 0:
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
                if type(k) is str and (
                    (clean_set is not None and k in clean_set) or _is_clean_api_key_fast(k, sig, scrubbers, clean_set)
                ):
                    tv = type(v)
                    if v is None or tv is int or tv is float or tv is bool:
                        out_map[k] = v
                    elif tv is str:
                        out_map[k] = v if (len(v) < 5 and v.isascii()) else _redact_text_with(v, scrubbers)
                    else:
                        out_map[k] = _redact_tree(v, api, depth + 1, seen, budget, sig, scrubbers, clean_set)
                    continue
                ck: object = (
                    _redact_text_with(k, scrubbers)
                    if isinstance(k, str)
                    else redact_non_str_key(k, api, 0, set(), [_MAX_KEY_NODES], scrubbers, _redact_text_with)
                )
                if isinstance(ck, str) and is_secret_dict_key(ck):
                    empty_b = isinstance(v, (bytes, bytearray)) and not v
                    out_map[ck] = v if (v is None or v == "") else ("" if empty_b else "REDACTED")
                else:
                    out_map[ck] = _redact_tree(v, api, depth + 1, seen, budget, sig, scrubbers, clean_set)
            return out_map
        out_list: list[object] = []
        for item in obj if isinstance(obj, (list, tuple, set, frozenset)) else ():
            if budget[0] <= 0:
                out_list.append("[Truncated]")
                break
            ti = type(item)
            if item is None or ti is int or ti is float or ti is bool:
                out_list.append(item)
            elif ti is str:
                out_list.append(item if (len(item) < 5 and item.isascii()) else _redact_text_with(item, scrubbers))
            else:
                out_list.append(_redact_tree(item, api, depth + 1, seen, budget, sig, scrubbers, clean_set))
        return out_list
    finally:
        seen.discard(vid)


@overload
def redact_sensitive(obj: str) -> str: ...
@overload
def redact_sensitive(obj: Mapping[_KT, object]) -> dict[_KT, object]: ...
@overload
def redact_sensitive(obj: object) -> object: ...
def redact_sensitive(obj: object) -> object:
    """Recursively mask session tokens, credentials, and secret key-value fields."""
    sig, scrubbers = resolve_active_scrubbers()
    clean_set = _CLEAN_KEY_CACHE.get_clean_set(sig) if sig is not None else None
    return _redact_tree(obj, False, 0, set(), [_MAX_TREE_NODES], sig, scrubbers, clean_set)


def redact_api_payload(value: object) -> object:
    """Recursively scrub API response payloads using the cached ASCII-clean key fast path."""
    sig, scrubbers = resolve_active_scrubbers()
    clean_set = _CLEAN_KEY_CACHE.get_clean_set(sig) if sig is not None else None
    return _redact_tree(value, True, 0, set(), [_MAX_TREE_NODES], sig, scrubbers, clean_set)


def strip_webdriver_stacktrace(text: str) -> str:
    """Strip noisy ChromeDriver/Selenium C++ stacktrace and session-info footers."""
    if not isinstance(text, str) or not text:
        return ""
    return re.sub(r"\s*\r?\n\s*", " ", _WD_INFO_RE.sub("", _WD_STACK_RE.sub("", text))).strip()


def format_clean_error(err: object, *, max_chars: int = 512) -> str:
    """Redact sensitive tokens, strip ChromeDriver stacktraces, and format an error cleanly."""
    red, tok = redact_sensitive(err), f"<{type(err).__name__}>"
    txt = red if isinstance(red, str) else ("" if red is None else _safe_text(red, tok, 0, set(), [_MAX_KEY_NODES]))
    clean = strip_webdriver_stacktrace(txt) or (tok if isinstance(err, BaseException) else "")
    return clean[:max_chars].rstrip() + "...[truncated]" if (max_chars > 0 and len(clean) > max_chars) else clean
