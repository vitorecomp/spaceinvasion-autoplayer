"""Pure HTML/JSON parsers and token redaction for `internalUniverse` Missions and Pioneer Path."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import re
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup, Tag

from backend.core.coercion import coerce_int
from backend.core.redaction import redact_text
from backend.parsing._common import attr_str, collapse_ws, tag_text
from backend.parsing._missions_card import (
    ALLOWED_MISSIONS_OPEN_CARDS,
    DailyMissionCardSpec,
    DailyMissionsCounter,
    MissionCardClickTargetInspection,
    OpenedMissionControlSpec,
    OpenedMissionDialogExtraction,
    extract_opened_mission_content,
    inspect_missions_card_target,
    parse_daily_missions_counter,
    text_has_mission_price_or_currency,
    validate_missions_open_card_param,
)
from backend.parsing._missions_card_nav import (
    DialogCloseInspection,
    HeaderPlanetOption,
    has_visible_mission_modal,
    inspect_dialog_close_candidates,
    is_safe_dialog_close_tag,
    parse_header_planet_options,
    truncate_redacted_html,
)
from backend.parsing._missions_redact import (
    MissionRedactionSummary,
    MissionsPanelState,
    parse_missions_panel_state,
    redact_mission_panel_content,
)

_BERLIN_TZ = ZoneInfo("Europe/Berlin")
_SPACE_RE = re.compile(r"\s+")
_URPLASMA_RE = re.compile(r"([\d.,]+)\s*urplasma\b", re.IGNORECASE | re.ASCII)


@dataclass(frozen=True)
class PioneerTaskInfo:
    """Single task row inside a Pioneer Path tier."""

    key: str
    label: str
    goal: int | None
    value: int | None
    done: bool


@dataclass(frozen=True)
class PioneerTierInfo:
    """Single tier entry inside the Events tab Pioneer Path block."""

    tier: int
    key: str
    name: str
    state: str
    locked: bool
    running: bool
    completed: bool
    claimable: bool
    tasks: tuple[PioneerTaskInfo, ...]
    rewards: tuple[str, ...]


@dataclass(frozen=True)
class PioneerPathInfo:
    """Parsed read-only summary of the `internalUniverse` Events tab Pioneer Path block."""

    present: bool
    title: str
    subtitle: str
    universe: str
    ends_in: str
    starts_at: int | None
    ends_at: int | None
    active: bool
    tiers: tuple[PioneerTierInfo, ...]


def _extract_js_subobject(script_text: str, key: str) -> dict[str, object] | None:
    m = re.search(rf"\b{re.escape(key)}\s*:\s*\{{", script_text)
    if not m:
        return None
    start = m.end() - 1
    try:
        obj, _ = json.JSONDecoder().raw_decode(script_text, start)
    except json.JSONDecodeError:
        return None
    return obj if isinstance(obj, dict) else None


def _parse_window_pio(soup: BeautifulSoup) -> tuple[dict[str, object], dict[str, str]]:
    for script in soup.find_all("script"):
        body = script.string or script.get_text() or ""
        if "__pio" not in body:
            continue
        view = _extract_js_subobject(body, "view") or {}
        raw_txt = _extract_js_subobject(body, "txt") or {}
        txt = {str(k): str(v) for k, v in raw_txt.items() if isinstance(k, str) and isinstance(v, str)}
        if view or txt:
            return view, txt
    return {}, {}


def _tier_state_from_view(t_raw: Mapping[str, object], txt: Mapping[str, str]) -> str:
    if t_raw.get("paid"):
        return txt.get("state.paid", "Collected")
    if bool(t_raw.get("claimable")):
        return txt.get("state.claimable", "Reward ready")
    if bool(t_raw.get("completed")):
        return txt.get("state.completed", "Reached")
    if bool(t_raw.get("running")):
        return txt.get("state.running", "In progress")
    if bool(t_raw.get("locked")):
        return txt.get("state.locked", "Locked")
    return txt.get("state.open", "Open")


def _dom_pioneer_tiers(box: Tag) -> dict[int, tuple[str, str, tuple[str, ...], tuple[str, ...]]]:
    out: dict[int, tuple[str, str, tuple[str, ...], tuple[str, ...]]] = {}
    for tier_node in box.select(".pio__tier"):
        num_el = tier_node.select_one(".pio__num")
        raw_num = attr_str(tier_node, "data-tier") or (tag_text(num_el) if isinstance(num_el, Tag) else "")
        tier_num = coerce_int(raw_num, 0)
        if tier_num <= 0:
            continue
        name_el = tier_node.select_one(".pio__tname")
        state_el = tier_node.select_one(".pio__tstate")
        name = collapse_ws(tag_text(name_el)) if isinstance(name_el, Tag) else f"Tier {tier_num}"
        state = collapse_ws(tag_text(state_el)) if isinstance(state_el, Tag) else ""
        tasks = tuple(
            collapse_ws(tag_text(el)) for el in tier_node.select(".pio__task .pio__tlabel") if collapse_ws(tag_text(el))
        )
        rewards = tuple(
            collapse_ws(tag_text(el))
            for el in tier_node.select(".pio__rewards .pio__rw span")
            if collapse_ws(tag_text(el))
        )
        out[tier_num] = (name, state, tasks, rewards)
    return out


def _format_countdown_from_epoch(ends_at: int | None, now_val: int | None) -> str:
    if ends_at is None or now_val is None or ends_at <= now_val:
        return ""
    rem = int(ends_at - now_val)
    days, rem = divmod(rem, 86400)
    hours, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    return f"{days} d {hours:02d}:{mins:02d}:{secs:02d}"


def _build_tier_from_json(
    t_raw: Mapping[str, object],
    txt: Mapping[str, str],
    dom_map: Mapping[int, tuple[str, str, tuple[str, ...], tuple[str, ...]]],
) -> PioneerTierInfo | None:
    t_id = coerce_int(t_raw.get("id"), 0)
    if t_id <= 0:
        return None
    dom_entry = dom_map.get(t_id)
    raw_tasks = t_raw.get("tasks")
    tasks: list[PioneerTaskInfo] = []
    if isinstance(raw_tasks, list):
        for tk in raw_tasks:
            if not isinstance(tk, Mapping):
                continue
            goal = coerce_int(tk.get("goal"), -1)
            val = coerce_int(tk.get("value"), -1)
            tasks.append(
                PioneerTaskInfo(
                    key=collapse_ws(str(tk.get("key") or "")),
                    label=collapse_ws(str(tk.get("label") or "")),
                    goal=goal if goal >= 0 else None,
                    value=val if val >= 0 else None,
                    done=bool(tk.get("done", False)),
                )
            )
    elif dom_entry is not None:
        tasks = [PioneerTaskInfo(key="", label=lbl, goal=None, value=None, done=False) for lbl in dom_entry[2]]

    raw_rewards = t_raw.get("rewards")
    rewards: list[str] = []
    if isinstance(raw_rewards, list):
        for rw in raw_rewards:
            if isinstance(rw, Mapping):
                lbl = collapse_ws(str(rw.get("label") or ""))
                if lbl:
                    rewards.append(lbl)
    elif dom_entry is not None:
        rewards = list(dom_entry[3])

    dom_state = dom_entry[1] if dom_entry is not None else ""
    state = dom_state or _tier_state_from_view(t_raw, txt)
    name = collapse_ws(str(t_raw.get("name") or (dom_entry[0] if dom_entry else "")))
    return PioneerTierInfo(
        tier=t_id,
        key=collapse_ws(str(t_raw.get("key") or "")),
        name=name,
        state=state,
        locked=bool(t_raw.get("locked", False)),
        running=bool(t_raw.get("running", False)),
        completed=bool(t_raw.get("completed", False)),
        claimable=bool(t_raw.get("claimable", False)),
        tasks=tuple(tasks),
        rewards=tuple(rewards),
    )


def parse_pioneer_path(html: object) -> PioneerPathInfo | None:
    """Parse read-only Pioneer Path event block (`#pionier-box` / `window.__pio`) from `internalUniverse` HTML."""
    if not isinstance(html, str) or not html.strip():
        return None
    soup = BeautifulSoup(html, "html.parser")
    box = soup.select_one("#pionier-box")
    view, txt = _parse_window_pio(soup)
    if box is None and not view:
        return None

    dom_map = _dom_pioneer_tiers(box) if isinstance(box, Tag) else {}
    title_el = box.select_one(".pio__title") if isinstance(box, Tag) else None
    sub_el = box.select_one("#pio-sub, .pio__sub") if isinstance(box, Tag) else None
    cd_el = box.select_one("#pio-cd b, #pio-cd") if isinstance(box, Tag) else None

    title = collapse_ws(tag_text(title_el)) if isinstance(title_el, Tag) else txt.get("title", "Pioneer Path")
    subtitle = collapse_ws(tag_text(sub_el)) if isinstance(sub_el, Tag) else txt.get("subtitle", "")
    universe = collapse_ws(str(view.get("universe") or ""))
    starts_raw = coerce_int(view.get("startsAt"), 0)
    ends_raw = coerce_int(view.get("endsAt"), 0)
    now_raw = coerce_int(view.get("now"), 0)
    starts_at = starts_raw if starts_raw > 0 else None
    ends_at = ends_raw if ends_raw > 0 else None

    ends_in = collapse_ws(tag_text(cd_el)) if isinstance(cd_el, Tag) else ""
    if ends_in.lower().startswith("ends in "):
        ends_in = ends_in[8:].strip()
    if not ends_in:
        ends_in = _format_countdown_from_epoch(ends_at, now_raw if now_raw > 0 else None)

    tiers: list[PioneerTierInfo] = []
    raw_tiers = view.get("tiers")
    if isinstance(raw_tiers, list) and raw_tiers:
        for t_item in raw_tiers:
            if isinstance(t_item, Mapping):
                built = _build_tier_from_json(t_item, txt, dom_map)
                if built is not None:
                    tiers.append(built)
    elif dom_map:
        for t_id in sorted(dom_map):
            d_name, d_state, d_tasks, d_rewards = dom_map[t_id]
            st_low = d_state.lower()
            tiers.append(
                PioneerTierInfo(
                    tier=t_id,
                    key="",
                    name=d_name,
                    state=d_state or "Open",
                    locked=(st_low == "locked"),
                    running=("progress" in st_low),
                    completed=(st_low in ("reached", "collected")),
                    claimable=("ready" in st_low),
                    tasks=tuple(
                        PioneerTaskInfo(key="", label=lbl, goal=None, value=None, done=False) for lbl in d_tasks
                    ),
                    rewards=d_rewards,
                )
            )

    active = bool(view.get("active", bool(tiers)))
    return PioneerPathInfo(
        present=True,
        title=redact_text(title or "Pioneer Path")[:120],
        subtitle=redact_text(subtitle)[:120],
        universe=redact_text(universe)[:40],
        ends_in=redact_text(ends_in)[:80],
        starts_at=starts_at,
        ends_at=ends_at,
        active=active,
        tiers=tuple(tiers),
    )


def pioneer_path_to_special_event(
    pioneer: PioneerPathInfo | None, *, ref_ts: float | None = None
) -> dict[str, object] | None:
    """Convert `PioneerPathInfo` into a stable non-rotation `SpecialEventItem` dict for console display."""
    if pioneer is None or not pioneer.present:
        return None
    eff_now = float(ref_ts) if ref_ts is not None and ref_ts > 0.0 else 0.0
    if pioneer.ends_at is not None and eff_now > 0.0 and pioneer.ends_at < int(eff_now):
        return None
    start_iso = (
        datetime.fromtimestamp(pioneer.starts_at, tz=timezone.utc).astimezone(_BERLIN_TZ).date().isoformat()
        if pioneer.starts_at is not None
        else None
    )
    end_iso = (
        datetime.fromtimestamp(pioneer.ends_at, tz=timezone.utc).astimezone(_BERLIN_TZ).date().isoformat()
        if pioneer.ends_at is not None
        else None
    )
    up_parts: list[str] = []
    open_tag = ""
    for tier in pioneer.tiers:
        if not open_tag and not tier.locked and tier.state:
            open_tag = f"T{tier.tier} {tier.state}"
        for rw in tier.rewards:
            m = _URPLASMA_RE.search(rw)
            if m:
                up_parts.append(m.group(1))
                break
    summary_bits: list[str] = []
    if open_tag:
        summary_bits.append(open_tag)
    if up_parts:
        summary_bits.append(f"{'/'.join(up_parts)} UP")
    base_label = f"{pioneer.title} ({pioneer.subtitle})" if pioneer.subtitle else pioneer.title
    full_name = f"{base_label} · {' · '.join(summary_bits)}" if summary_bits else base_label
    dates_text = f"Ends in {pioneer.ends_in}" if pioneer.ends_in else ""
    slug_sub = re.sub(r"[^a-z0-9]+", "_", (pioneer.subtitle or "event").lower()).strip("_") or "event"
    return {
        "key": f"pioneer_path:{slug_sub}",
        "name": _SPACE_RE.sub(" ", full_name).strip()[:120],
        "start_date": start_iso,
        "end_date": end_iso,
        "dates_text": dates_text[:80],
        "active": bool(pioneer.active),
        "boost": False,
    }


__all__ = [
    "ALLOWED_MISSIONS_OPEN_CARDS",
    "DailyMissionCardSpec",
    "DailyMissionsCounter",
    "DialogCloseInspection",
    "HeaderPlanetOption",
    "MissionCardClickTargetInspection",
    "MissionRedactionSummary",
    "MissionsPanelState",
    "OpenedMissionControlSpec",
    "OpenedMissionDialogExtraction",
    "PioneerPathInfo",
    "PioneerTaskInfo",
    "PioneerTierInfo",
    "extract_opened_mission_content",
    "has_visible_mission_modal",
    "inspect_dialog_close_candidates",
    "inspect_missions_card_target",
    "is_safe_dialog_close_tag",
    "parse_daily_missions_counter",
    "parse_header_planet_options",
    "parse_missions_panel_state",
    "parse_pioneer_path",
    "pioneer_path_to_special_event",
    "redact_mission_panel_content",
    "text_has_mission_price_or_currency",
    "truncate_redacted_html",
    "validate_missions_open_card_param",
]
