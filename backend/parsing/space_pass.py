"""Pure HTML parser for the SpaceInvasion Classic Space Pass (`internalSpacePass`) page."""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Literal

from bs4 import BeautifulSoup
from bs4.element import NavigableString, Tag

from backend.core.coercion import MAX_ASCII_INT_DIGITS, MAX_JSON_SAFE_INT, cap_json_int
from backend.core.redaction import redact_text
from backend.parsing._common import attr_opt_str, attr_str, attr_tokens, collapse_ws, tag_text

SpacePassRow = Literal["free", "vip", "booster", "unknown"]

_FORBIDDEN_CONTROL_TERMS: tuple[str, ...] = ("urplasma", "vip", "buy", "boost", "shop")
_CONTROL_SELECTOR: str = "a, button, input, [onclick]"
_RUNTIME_TEXT_RE = re.compile(
    r"\bruntime\s*:\s*(\d{1,3}:\d{1,2}:\d{2}:\d{2}|\d{1,3}:\d{2}:\d{2})\b",
    re.IGNORECASE | re.ASCII,
)
_PASS_LEFT_RE = re.compile(r"\bpassLeft\s*:\s*(\d{1,12})\b", re.ASCII)
_PROGRESS_RE = re.compile(r"^\s*(\d+(?:\.\d{3})*|\d+)\s*/\s*(\d+(?:\.\d{3})*|\d+)\s*$", re.ASCII)
_PURE_INT_RE = re.compile(r"^\s*(\d+(?:\.\d{3})*|\d+)\s*$", re.ASCII)
_COLLECTED_MARKER_RE = re.compile(r"\b(?:collected|claimed|abgeholt|erhalten)\b", re.IGNORECASE | re.ASCII)


@dataclass(frozen=True)
class SpacePassControl:
    """Single interactive control discovered inside a Space Pass task block."""

    index: int
    tag: str
    text: str
    href: str | None
    onclick: str | None
    row: SpacePassRow
    forbidden: bool


@dataclass(frozen=True)
class SpacePassTask:
    """Parsed weekly or boss task entry on `internalSpacePass`."""

    index: int
    period: str
    name: str
    description: str
    done: int | None
    goal: int | None
    booster_urplasma_price: int | None
    free_rewards: tuple[str, ...] = ()
    vip_rewards: tuple[str, ...] = ()
    controls: tuple[SpacePassControl, ...] = ()
    free_collected_hint: bool = False


@dataclass(frozen=True)
class SpacePassData:
    """Top-level parsed representation of the Space Pass page."""

    runtime_text: str | None
    runtime_seconds: int | None
    tasks: tuple[SpacePassTask, ...] = ()


def is_forbidden_space_pass_control(*, row: str, text: str, href: str | None, onclick: str | None) -> bool:
    """Return True when a control belongs to VIP/booster or mentions paid/shop terms."""
    if row in ("vip", "booster"):
        return True
    haystack = f"{text or ''} {href or ''} {onclick or ''}".lower()
    return any(term in haystack for term in _FORBIDDEN_CONTROL_TERMS)


def space_pass_control_to_dict(ctrl: SpacePassControl) -> dict[str, object]:
    """Serialize a `SpacePassControl` into a redacted JSON-safe dictionary."""
    return {
        "index": ctrl.index,
        "tag": ctrl.tag,
        "text": redact_text(ctrl.text),
        "href": redact_text(ctrl.href) if ctrl.href is not None else None,
        "onclick": redact_text(ctrl.onclick) if ctrl.onclick is not None else None,
        "row": ctrl.row,
        "forbidden": bool(ctrl.forbidden),
    }


def space_pass_task_to_dict(task: SpacePassTask, *, free_collected: bool | None = None) -> dict[str, object]:
    """Serialize a `SpacePassTask` into a JSON-safe dictionary."""
    out: dict[str, object] = {
        "index": task.index,
        "period": redact_text(task.period),
        "name": redact_text(task.name),
        "description": redact_text(task.description),
        "done": task.done,
        "goal": task.goal,
        "booster_urplasma_price": task.booster_urplasma_price,
        "free_rewards": [redact_text(item) for item in task.free_rewards],
        "vip_rewards": [redact_text(item) for item in task.vip_rewards],
        "controls": [space_pass_control_to_dict(ctrl) for ctrl in task.controls],
    }
    if free_collected is not None:
        out["free_collected"] = bool(free_collected)
    return out


def _parse_game_int(raw: str) -> int | None:
    cleaned = raw.strip()
    if not cleaned or not _PURE_INT_RE.fullmatch(cleaned):
        return None
    digits = cleaned.replace(".", "")
    if not digits:
        return None
    return (
        MAX_JSON_SAFE_INT if len(digits) > MAX_ASCII_INT_DIGITS else cap_json_int(int(digits), limit=MAX_JSON_SAFE_INT)
    )


def _parse_dhms_seconds(raw: str) -> int | None:
    parts = [p.strip() for p in raw.strip().split(":")]
    if len(parts) not in (3, 4) or not all(p.isascii() and p.isdigit() for p in parts):
        return None
    nums = [int(p) for p in parts]
    total = (
        nums[0] * 86400 + nums[1] * 3600 + nums[2] * 60 + nums[3]
        if len(nums) == 4
        else nums[0] * 3600 + nums[1] * 60 + nums[2]
    )
    return cap_json_int(total, limit=MAX_JSON_SAFE_INT)


def _parse_runtime(soup: BeautifulSoup, html: str) -> tuple[str | None, int | None]:
    runtime_text: str | None = None
    runtime_seconds: int | None = None
    if isinstance(counter := soup.find(id="counter-spacepass"), Tag) and (txt := tag_text(counter)):
        runtime_text, runtime_seconds = txt, _parse_dhms_seconds(txt)
    if runtime_text is None and (match := _RUNTIME_TEXT_RE.search(tag_text(soup))):
        runtime_text = match.group(1)
        runtime_seconds = _parse_dhms_seconds(runtime_text)
    if runtime_seconds is None and (m_left := _PASS_LEFT_RE.search(html)):
        runtime_seconds = _parse_game_int(m_left.group(1))
    return runtime_text, runtime_seconds


def _direct_child_divs(parent: Tag) -> list[Tag]:
    return [c for c in parent.find_all("div", recursive=False) if isinstance(c, Tag)]


def _reward_box_kind(box: Tag) -> Literal["free", "vip"] | None:
    sub = _direct_child_divs(box)
    if not sub:
        return None
    hdr = tag_text(sub[0]).lower()
    return "free" if hdr == "free" else ("vip" if hdr in ("vip pass", "vip") else None)


def _is_booster_box(box: Tag) -> bool:
    return bool({t.lower() for t in attr_tokens(box, "class")} & {"booster", "booster2"}) or attr_str(
        box, "id"
    ).strip().lower().startswith("booster-")


def _find_task_blocks(soup: BeautifulSoup) -> list[Tag]:
    cands = [
        d
        for d in soup.find_all("div")
        if isinstance(d, Tag)
        and (
            "handleboostover" in attr_str(d, "onmouseover").lower()
            or (
                any(_reward_box_kind(c) == "free" for c in _direct_child_divs(d))
                and any(_reward_box_kind(c) == "vip" for c in _direct_child_divs(d))
            )
        )
    ]
    cand_ids = {id(d) for d in cands}
    # Keep only innermost task cards so wrapper containers are never double-counted.
    return [d for d in cands if not any(isinstance(x, Tag) and id(x) in cand_ids for x in d.find_all("div"))]


def _extract_progress(block: Tag) -> tuple[int | None, int | None]:
    for node in block.find_all(("div", "span")):
        if isinstance(node, Tag) and not _direct_child_divs(node):
            if match := _PROGRESS_RE.fullmatch(tag_text(node)):
                return _parse_game_int(match.group(1)), _parse_game_int(match.group(2))
    return None, None


def _extract_booster_price(booster_boxes: list[Tag]) -> int | None:
    ordered = sorted(
        booster_boxes,
        key=lambda b: 0 if "booster2" in {t.lower() for t in attr_tokens(b, "class")} else 1,
    )
    for box in ordered:
        for node in box.find_all(("span", "td", "div", "a", "button")):
            if isinstance(node, Tag) and not _direct_child_divs(node):
                if (val := _parse_game_int(tag_text(node))) is not None:
                    return val
    return None


def _is_standalone_control_wrapper(item: Tag) -> bool:
    if item.has_attr("onclick") and item.find("img") is None and item.find(class_="mentor_star") is None:
        return True
    ctrls = item.select(_CONTROL_SELECTOR)
    if not ctrls:
        return False
    ctrl_txt = collapse_ws(" ".join(tag_text(c) for c in ctrls if isinstance(c, Tag)))
    return bool(ctrl_txt) and ctrl_txt == tag_text(item)


def _extract_rewards(box: Tag | None) -> tuple[tuple[str, ...], bool]:
    if box is None:
        return (), False
    sub = _direct_child_divs(box)
    body = sub[1] if len(sub) >= 2 else box
    rewards: list[str] = []
    collected = False
    for child in _direct_child_divs(body):
        txt = tag_text(child)
        if not txt or _is_standalone_control_wrapper(child):
            continue
        if _COLLECTED_MARKER_RE.fullmatch(txt):
            collected = True
            continue
        rewards.append(txt)
    if not collected:
        rem = tag_text(body)
        for rew in rewards:
            rem = rem.replace(rew, " ")
        collected = bool(_COLLECTED_MARKER_RE.search(rem))
    return tuple(rewards), collected


def _extract_period_and_title(block: Tag, *, excluded_ids: set[int], index: int) -> tuple[str, str, str]:
    period, name, description = "", "", ""
    for child in _direct_child_divs(block):
        if id(child) in excluded_ids or child.find("img") is not None:
            continue
        txt = tag_text(child)
        if not txt or _PROGRESS_RE.fullmatch(txt):
            continue
        inner = _direct_child_divs(child)
        node = inner[0] if len(inner) == 1 else child
        if isinstance(span := node.find("span"), Tag):
            description = tag_text(span)
            parts = [collapse_ws(str(n).replace("\xa0", " ")) for n in node.contents if isinstance(n, NavigableString)]
            name = collapse_ws(" ".join(p for p in parts if p))
            continue
        if not period:
            period = txt
        elif not name:
            name = txt
    return period, (name or period or description or f"Task {index}"), description


def _classify_control_row(
    el: Tag, *, block: Tag, booster_ids: set[int], free_id: int | None, vip_id: int | None
) -> SpacePassRow:
    cur: Tag | None = el
    while cur is not None and cur is not block:
        cid = id(cur)
        if cid in booster_ids or _is_booster_box(cur):
            return "booster"
        if vip_id is not None and cid == vip_id:
            return "vip"
        if free_id is not None and cid == free_id:
            return "free"
        cur = cur.parent if isinstance(cur.parent, Tag) else None
    return "unknown"


def _extract_controls(
    block: Tag, *, booster_ids: set[int], free_id: int | None, vip_id: int | None, doc_index_map: dict[int, int]
) -> tuple[tuple[SpacePassControl, ...], tuple[int, ...]]:
    controls: list[SpacePassControl] = []
    doc_indices: list[int] = []
    for el in block.select(_CONTROL_SELECTOR):
        if not isinstance(el, Tag) or el is block:
            continue
        row = _classify_control_row(el, block=block, booster_ids=booster_ids, free_id=free_id, vip_id=vip_id)
        tag = str(el.name or "").lower()
        lbl = tag_text(el) or collapse_ws(
            (attr_str(el, "value") if tag == "input" else "") or attr_str(el, "aria-label") or attr_str(el, "title")
        )
        raw_href, raw_onclick = attr_opt_str(el, "href"), attr_opt_str(el, "onclick")
        text = redact_text(lbl)
        href = redact_text(raw_href) if raw_href is not None else None
        onclick = redact_text(raw_onclick) if raw_onclick is not None else None
        controls.append(
            SpacePassControl(
                index=len(controls),
                tag=tag,
                text=text,
                href=href,
                onclick=onclick,
                row=row,
                forbidden=is_forbidden_space_pass_control(row=row, text=text, href=href, onclick=onclick),
            )
        )
        doc_indices.append(doc_index_map.get(id(el), -1))
    return tuple(controls), tuple(doc_indices)


def _parse_single_task(
    block: Tag, *, index: int, doc_index_map: dict[int, int]
) -> tuple[SpacePassTask, str, tuple[int, ...]]:
    booster_boxes: list[Tag] = []
    free_box: Tag | None = None
    vip_box: Tag | None = None
    for child in _direct_child_divs(block):
        if _is_booster_box(child):
            booster_boxes.append(child)
        elif (kind := _reward_box_kind(child)) == "free" and free_box is None:
            free_box = child
        elif kind == "vip" and vip_box is None:
            vip_box = child

    booster_ids = {id(b) for b in booster_boxes}
    free_id = id(free_box) if free_box is not None else None
    vip_id = id(vip_box) if vip_box is not None else None
    excluded = booster_ids | ({free_id} if free_id is not None else set()) | ({vip_id} if vip_id is not None else set())

    period, name, description = _extract_period_and_title(block, excluded_ids=excluded, index=index)
    done, goal = _extract_progress(block)
    free_rewards, free_hint = _extract_rewards(free_box)
    vip_rewards, _ = _extract_rewards(vip_box)
    controls, doc_indices = _extract_controls(
        block, booster_ids=booster_ids, free_id=free_id, vip_id=vip_id, doc_index_map=doc_index_map
    )
    has_free_ctrl = any(c.row == "free" and not c.forbidden for c in controls)
    task = SpacePassTask(
        index=index,
        period=period,
        name=name,
        description=description,
        done=done,
        goal=goal,
        booster_urplasma_price=_extract_booster_price(booster_boxes),
        free_rewards=free_rewards,
        vip_rewards=vip_rewards,
        controls=controls,
        free_collected_hint=bool(free_hint and not has_free_ctrl),
    )
    return task, redact_text(str(block)), doc_indices


def parse_space_pass_with_blocks(
    html: object,
) -> tuple[SpacePassData | None, tuple[str, ...], tuple[tuple[int, ...], ...]]:
    """Parse `internalSpacePass` HTML, returning `(data, redacted_block_htmls, control_doc_indices)`."""
    if not isinstance(html, str) or not html.strip():
        return None, (), ()
    soup = BeautifulSoup(html, "html.parser")
    runtime_text, runtime_seconds = _parse_runtime(soup, html)
    blocks = _find_task_blocks(soup)
    low = html.lower()
    has_marker = (
        runtime_text is not None
        or runtime_seconds is not None
        or soup.find(id="counter-spacepass") is not None
        or "si_tpl.spacepass" in low
        or "collectbattlepassreward" in low
    )
    if not blocks and not has_marker:
        return None, (), ()

    doc_index_map = {id(el): idx for idx, el in enumerate(soup.select(_CONTROL_SELECTOR)) if isinstance(el, Tag)}
    parsed = [_parse_single_task(blk, index=i, doc_index_map=doc_index_map) for i, blk in enumerate(blocks)]
    return (
        SpacePassData(runtime_text=runtime_text, runtime_seconds=runtime_seconds, tasks=tuple(p[0] for p in parsed)),
        tuple(p[1] for p in parsed),
        tuple(p[2] for p in parsed),
    )


def parse_space_pass(html: object) -> SpacePassData | None:
    """Parse the Space Pass page (`internalSpacePass`) into a typed `SpacePassData` or `None`."""
    data, _, _ = parse_space_pass_with_blocks(html)
    return data


__all__ = [
    "SpacePassControl",
    "SpacePassData",
    "SpacePassRow",
    "SpacePassTask",
    "is_forbidden_space_pass_control",
    "parse_space_pass",
    "parse_space_pass_with_blocks",
    "space_pass_control_to_dict",
    "space_pass_task_to_dict",
]
