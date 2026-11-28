"""Token redaction and `#uni-tab-missions` / `#uni-quests` DOM readiness helpers."""

from __future__ import annotations

from dataclasses import dataclass
import re
from urllib.parse import unquote

from bs4 import BeautifulSoup, Tag

from backend.core.redaction import redact_text
from backend.parsing._common import attr_str, collapse_ws, tag_text

_DISPLAY_NONE_RE = re.compile(r"display\s*:\s*none", re.IGNORECASE | re.ASCII)
_LOADING_PHRASES: tuple[str, ...] = ("loading missions", "lade missionen", "loading ...")

_URL_PARAM_RE = re.compile(
    r"(?P<prefix>(?:[?&]|&amp;|%3[fF]|%26)(?P<param>[a-zA-Z0-9_-]*(?:sid|key|token|auth[a-zA-Z0-9_-]*|secret|sig(?:nature)?|csrf|nonce))(?P<sep>=|%3[dD]))"
    r"(?P<val>[^&#\"'\s<>)]+)",
    re.IGNORECASE | re.ASCII,
)
_ATTR_SECRET_RE = re.compile(
    r"(?P<prefix>\b(?P<attr>(?:data-)?(?:[a-z0-9_-]*[-_])?(?:sid|key|token|auth[a-z0-9_-]*|secret|session|sig(?:nature)?|jwt|csrf|nonce))\s*=\s*(?P<q>[\"']))"
    r"(?P<val>[^\"']*)"
    r"(?P<cq>(?P=q))",
    re.IGNORECASE | re.ASCII,
)
_JS_KV_SECRET_RE = re.compile(
    r"(?P<prefix>(?:(?P<kq>[\"'])(?P<name>[a-zA-Z0-9_-]*(?:sid|token|auth[a-z0-9_-]*|secret|api_?key|bmu_?key|session_?key|access_?key|sig(?:nature)?|jwt|csrf|nonce|key))(?P=kq)|(?<![\w-])(?P<uname>sid|token|auth[a-z0-9_-]*|secret|api_?key|bmu_?key|session_?key|access_?key|sig(?:nature)?|jwt|csrf|nonce|key))\s*:\s*(?P<vq>[\"']))"
    r"(?P<val>[^\"']*)"
    r"(?P<cq>(?P=vq))",
    re.IGNORECASE | re.ASCII,
)
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*\b", re.ASCII)
_ATTR_OR_PARAM_VAL_RE = re.compile(
    r"(?P<prefix>(?:[=:]\s*(?P<q>[\"'])|(?:[?&]|&amp;)[a-zA-Z0-9_-]+=))(?P<val>[^\"'&#\s<>]+)(?P<suffix>(?P=q)|)",
    re.ASCII,
)
_LONG_HEX_RE = re.compile(r"^[0-9a-fA-F]{16,}$", re.ASCII)
_BASE64_TOKEN_RE = re.compile(r"^[A-Za-z0-9+/=_-]{24,}$", re.ASCII)
_BENIGN_ATTR_PREFIXES = ("http://", "https://", "/", "./", "../", "indexinternal.es", "data:image")


@dataclass(frozen=True)
class MissionsPanelState:
    """Extracted `#uni-tab-missions` / `#uni-quests` DOM readiness and raw fragment."""

    has_quests_container: bool
    is_loading: bool
    panel_title: str
    panel_html: str
    panel_text: str


@dataclass(frozen=True)
class MissionRedactionSummary:
    """Scrubbed Missions panel HTML/text alongside redacted token category labels."""

    html: str
    text: str
    redacted_tokens: tuple[str, ...]
    redacted_count: int


def _classify_param_category(raw_name: str) -> str:
    low = raw_name.strip().lower()
    if low == "sid" or low.endswith("_sid") or low.endswith("-sid"):
        return "sid"
    if "jwt" in low:
        return "jwt"
    if "token" in low:
        return "token"
    if "auth" in low or "sig" in low or low in ("csrf", "nonce"):
        return "auth"
    if "key" in low or "secret" in low or "session" in low:
        return "key"
    return "token"


def _looks_token_like_value(val: str) -> str | None:
    stripped = val.strip()
    if len(stripped) < 16 or stripped.isdigit():
        return None
    low = stripped.lower()
    if low.startswith(_BENIGN_ATTR_PREFIXES):
        return None
    if _LONG_HEX_RE.fullmatch(stripped):
        has_alpha = any("a" <= ch.lower() <= "f" for ch in stripped)
        has_digit = any(ch.isdigit() for ch in stripped)
        if len(stripped) >= 24 or (has_alpha and has_digit):
            return "long_hex"
        return None
    if _BASE64_TOKEN_RE.fullmatch(stripped):
        has_upper = any(ch.isupper() for ch in stripped)
        has_lower = any(ch.islower() for ch in stripped)
        has_digit = any(ch.isdigit() for ch in stripped)
        has_pad_or_plus = "+" in stripped or stripped.endswith("=")
        classes = int(has_upper) + int(has_lower) + int(has_digit)
        if classes >= 2 and (has_pad_or_plus or len(stripped) >= 24):
            if "/" not in stripped and "." not in stripped:
                return "long_base64"
            if has_pad_or_plus and " " not in stripped:
                return "long_base64"
    return None


def _scrub_secret_tokens(raw: str, categories: set[str], counts: list[int]) -> str:
    out = raw or ""
    if not out:
        return ""
    before_core = out
    out = redact_text(out)
    if out != before_core:
        low_b = before_core.lower()
        if "sid" in low_b:
            categories.add("sid")
        if "auth" in low_b or "bearer" in low_b:
            categories.add("auth")
        if "api_key" in low_b or "api-key" in low_b or "secret" in low_b:
            categories.add("key")
        counts[0] += 1

    def _sub_param(m: re.Match[str]) -> str:
        val = m.group("val")
        if val == "REDACTED":
            categories.add(_classify_param_category(m.group("param")))
            return m.group(0)
        categories.add(_classify_param_category(m.group("param")))
        counts[0] += 1
        return f"{m.group('prefix')}REDACTED"

    out = _URL_PARAM_RE.sub(_sub_param, out)

    def _sub_attr(m: re.Match[str]) -> str:
        val = m.group("val")
        if not val or val == "REDACTED":
            if val == "REDACTED":
                categories.add(_classify_param_category(m.group("attr")))
            return m.group(0)
        categories.add(_classify_param_category(m.group("attr")))
        counts[0] += 1
        return f"{m.group('prefix')}REDACTED{m.group('cq')}"

    out = _ATTR_SECRET_RE.sub(_sub_attr, out)

    def _sub_js(m: re.Match[str]) -> str:
        name = m.group("name") or m.group("uname") or ""
        val = m.group("val")
        if not val or val == "REDACTED":
            return m.group(0)
        if name.lower() == "key" and len(val) < 12 and _looks_token_like_value(val) is None:
            return m.group(0)
        categories.add(_classify_param_category(name))
        counts[0] += 1
        return f"{m.group('prefix')}REDACTED{m.group('cq')}"

    out = _JS_KV_SECRET_RE.sub(_sub_js, out)

    def _sub_jwt(m: re.Match[str]) -> str:
        categories.add("jwt")
        counts[0] += 1
        return "REDACTED"

    out = _JWT_RE.sub(_sub_jwt, out)

    def _sub_blob(m: re.Match[str]) -> str:
        val = m.group("val")
        if val == "REDACTED":
            return m.group(0)
        kind = _looks_token_like_value(unquote(val))
        if kind is None:
            return m.group(0)
        categories.add(kind)
        counts[0] += 1
        return f"{m.group('prefix')}REDACTED{m.group('suffix') or ''}"

    out = _ATTR_OR_PARAM_VAL_RE.sub(_sub_blob, out)
    return out


def _visible_tag_hidden(tag: Tag, boundary: Tag | None = None) -> bool:
    cur: Tag | None = tag
    while isinstance(cur, Tag):
        if cur.attrs is None:
            return True
        if cur.has_attr("hidden"):
            return True
        if _DISPLAY_NONE_RE.search(attr_str(cur, "style")):
            return True
        if cur is boundary:
            break
        cur = cur.parent if isinstance(cur.parent, Tag) else None
    return False


def _extract_visible_panel_text(root: Tag) -> str:
    clone = BeautifulSoup(str(root), "html.parser")
    for bad in list(clone.select("script, style")):
        if isinstance(bad, Tag) and bad.attrs is not None:
            bad.decompose()
    for node in list(clone.find_all(True)):
        # Decomposing an ancestor clears descendant `.attrs = None` in BeautifulSoup4.
        if not isinstance(node, Tag) or node.attrs is None:
            continue
        if node.has_attr("hidden") or _DISPLAY_NONE_RE.search(attr_str(node, "style")):
            node.decompose()
    return collapse_ws(clone.get_text(" ", strip=True))


def parse_missions_panel_state(html: str) -> MissionsPanelState:
    """Inspect `#uni-tab-missions` and `#uni-quests` loading status, raw HTML, and visible text."""
    raw = html or ""
    soup = BeautifulSoup(raw, "html.parser")
    panel = soup.select_one("#uni-tab-missions")
    quests = soup.select_one("#uni-quests")

    title = ""
    if isinstance(panel, Tag):
        title_node = panel.select_one(".rahmen, h1, h2")
        if isinstance(title_node, Tag):
            title = collapse_ws(tag_text(title_node))[:160]
    if not title:
        t_node = soup.find("title")
        if isinstance(t_node, Tag):
            title = collapse_ws(tag_text(t_node))[:160]

    has_container = isinstance(quests, Tag)
    is_loading = not has_container
    if isinstance(quests, Tag):
        wait_el = quests.select_one("#uni-q-wait, .uq__wait")
        wait_loading = False
        if isinstance(wait_el, Tag) and not _visible_tag_hidden(wait_el, boundary=quests):
            wait_txt = collapse_ws(tag_text(wait_el))
            if wait_txt:
                wait_loading = True
        vis_quests_txt = _extract_visible_panel_text(quests).lower()
        phrase_loading = any(phrase in vis_quests_txt for phrase in _LOADING_PHRASES)
        is_loading = wait_loading or phrase_loading

    target_root: Tag | None = panel if isinstance(panel, Tag) else quests
    panel_html = str(target_root) if isinstance(target_root, Tag) else ""
    panel_text = _extract_visible_panel_text(target_root) if isinstance(target_root, Tag) else ""
    return MissionsPanelState(
        has_quests_container=has_container,
        is_loading=is_loading,
        panel_title=title,
        panel_html=panel_html,
        panel_text=panel_text,
    )


def redact_mission_panel_content(panel_html: str) -> MissionRedactionSummary:
    """Scrub `sid=`, `key=`, `token=`, `auth`, JWT, long hex, and base64 blobs from Missions HTML/text."""
    categories: set[str] = set()
    counts = [0]
    safe_html = _scrub_secret_tokens(panel_html or "", categories, counts)
    soup = BeautifulSoup(safe_html, "html.parser")
    root = soup.select_one("#uni-tab-missions") or soup.select_one("#uni-quests") or soup
    raw_text = _extract_visible_panel_text(root) if isinstance(root, Tag) else ""
    safe_text = _scrub_secret_tokens(raw_text, categories, counts)
    ordered = tuple(sorted(categories))
    return MissionRedactionSummary(
        html=safe_html,
        text=safe_text,
        redacted_tokens=ordered,
        redacted_count=counts[0],
    )


__all__ = [
    "MissionRedactionSummary",
    "MissionsPanelState",
    "parse_missions_panel_state",
    "redact_mission_panel_content",
]
