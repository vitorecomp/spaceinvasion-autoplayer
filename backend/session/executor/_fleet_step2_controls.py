"""Step 2 (`internalSendFleet`) form-control inspection and HTML secret scrubbing helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import re

from bs4 import BeautifulSoup
from bs4.element import NavigableString, Tag

from backend.core.redaction import is_secret_dict_key, redact_text

_INPUT_TAG_RE = re.compile(r"<input\b[^>]*>", re.IGNORECASE)
_NAME_OR_ID_ATTR_RE = re.compile(r"""\b(?:name|id)\s*=\s*(?:(["'])(.*?)\1|([^\s>"'/=]+))""", re.IGNORECASE)
_VALUE_ATTR_RE = re.compile(r"""(\bvalue\s*=\s*)(["'])(.*?)(\2)""", re.IGNORECASE | re.DOTALL)
_CONTROL_TAGS: tuple[str, ...] = ("input", "select", "textarea", "button")
_SKIP_LABEL_PARENTS: frozenset[str] = frozenset({"option", "select", "textarea", "script", "style"})
_CONTAINER_SCOPES: tuple[str, ...] = ("td", "th", "li", "span", "p", "dd", "tr", "div")


def _is_secret_control_attr(attr_name: str) -> bool:
    low = attr_name.strip().lower()
    return bool(low) and (is_secret_dict_key(low) or low == "token" or low.endswith("_token"))


def _scrub_secret_input_tag(match: re.Match[str]) -> str:
    tag_html = match.group(0)
    is_pw = bool(re.search(r"""\btype\s*=\s*(["']?)password\1""", tag_html, re.IGNORECASE))
    is_secret_name = any(
        _is_secret_control_attr(m.group(2) if m.group(2) is not None else (m.group(3) or ""))
        for m in _NAME_OR_ID_ATTR_RE.finditer(tag_html)
    )
    if not (is_pw or is_secret_name):
        return tag_html
    return _VALUE_ATTR_RE.sub(lambda vm: f"{vm.group(1)}{vm.group(2)}REDACTED{vm.group(4)}", tag_html)


def redact_step2_html(raw_html: str) -> str:
    """Redact Step 2 URLs/tokens and secret `<input>` values without reformatting safe markup."""
    redacted = redact_text(raw_html or "")
    return _INPUT_TAG_RE.sub(_scrub_secret_input_tag, redacted)


def _collapse_ws(text: str) -> str:
    return " ".join(text.split())


def _non_select_text(node: Tag) -> str:
    parts: list[str] = []
    for desc in node.descendants:
        if isinstance(desc, NavigableString):
            parent_name = desc.parent.name if isinstance(desc.parent, Tag) else ""
            if parent_name not in _SKIP_LABEL_PARENTS:
                chunk = str(desc)
                if chunk.strip():
                    parts.append(chunk)
    return _collapse_ws(" ".join(parts))


def _is_non_hidden_control(node: Tag) -> bool:
    if node.name != "input":
        return True
    return str(node.get("type") or "text").strip().lower() != "hidden"


def _resolve_control_label(el: Tag, for_labels: Mapping[str, str], ctrl_type: str) -> str:
    el_id = str(el.get("id") or "").strip()
    if el_id and for_labels.get(el_id):
        return for_labels[el_id]
    lbl_parent = el.find_parent("label")
    if isinstance(lbl_parent, Tag):
        lbl_txt = _non_select_text(lbl_parent)
        if lbl_txt:
            return redact_text(lbl_txt)[:240]
    if el.name == "button":
        btn_txt = _collapse_ws(el.get_text(" ", strip=True))
        if btn_txt:
            return redact_text(btn_txt)[:240]
    for attr_name in ("aria-label", "title", "placeholder"):
        raw_attr = str(el.get(attr_name) or "").strip()
        if raw_attr:
            return redact_text(_collapse_ws(raw_attr))[:240]
    if ctrl_type != "hidden":
        for scope_name in _CONTAINER_SCOPES:
            container = el.find_parent(scope_name)
            if not isinstance(container, Tag):
                continue
            visible_ctrls = [c for c in container.find_all(_CONTROL_TAGS) if _is_non_hidden_control(c)]
            if len(visible_ctrls) <= 1:
                ctx_txt = _non_select_text(container)
                if ctx_txt:
                    return redact_text(ctx_txt)[:240]
    return ""


def _collect_select_options(select_tag: Tag) -> list[dict[str, object]]:
    opts: list[dict[str, object]] = []
    for opt in select_tag.find_all("option"):
        raw_val = str(opt.get("value")) if opt.has_attr("value") else _collapse_ws(opt.get_text(" ", strip=True))
        opt_txt = _collapse_ws(opt.get_text(" ", strip=True))
        opts.append(
            {
                "value": redact_text(raw_val),
                "text": redact_text(opt_txt),
                "selected": bool(opt.has_attr("selected")),
                "disabled": bool(opt.has_attr("disabled")),
            }
        )
    return opts


def _resolve_control_value(el: Tag, *, ctrl_type: str, is_secret: bool) -> str:
    if is_secret:
        return "REDACTED"
    if el.name == "select":
        sel_opt = next((o for o in el.find_all("option") if o.has_attr("selected")), None)
        if isinstance(sel_opt, Tag):
            raw = str(sel_opt.get("value")) if sel_opt.has_attr("value") else sel_opt.get_text(" ", strip=True)
            return redact_text(_collapse_ws(raw))
        return ""
    if el.name == "textarea":
        return redact_text(_collapse_ws(el.get_text(" ", strip=True)))
    return redact_text(str(el.get("value") or ""))


def collect_step2_form_controls(
    eff_soup: BeautifulSoup,
    eff_form_css: str,
    *,
    selected_radio_id: str = "",
    selected_radio_val: str = "",
    selected_radio_name: str = "",
    selected_radio_checked: bool = False,
    filled_input_values: Mapping[str, str] | None = None,
) -> list[dict[str, object]]:
    """Collect every redacted input, radio, checkbox, select (+ options), textarea, and button on Step 2."""
    send_form = eff_soup.select_one(eff_form_css) if eff_form_css else None
    send_elem_ids = {id(t) for t in send_form.find_all(list(_CONTROL_TAGS))} if isinstance(send_form, Tag) else set()
    for_labels: dict[str, str] = {}
    for lbl in eff_soup.find_all("label"):
        raw_for = lbl.get("for")
        if isinstance(raw_for, str) and raw_for.strip():
            lbl_txt = _non_select_text(lbl)
            if lbl_txt:
                for_labels[raw_for.strip()] = redact_text(lbl_txt)[:240]

    filled_map = filled_input_values if isinstance(filled_input_values, Mapping) else {}
    controls: list[dict[str, object]] = []
    for el in eff_soup.find_all(list(_CONTROL_TAGS)):
        ctrl_type = str(el.get("type") or ("select" if el.name == "select" else el.name)).strip().lower()
        name = str(el.get("name") or "").strip()
        el_id = str(el.get("id") or "").strip()
        is_secret = _is_secret_control_attr(name) or _is_secret_control_attr(el_id) or (ctrl_type == "password")
        parent_form = el.find_parent("form")
        form_id = str(parent_form.get("id") or "").strip() if isinstance(parent_form, Tag) else ""

        ctrl_val = _resolve_control_value(el, ctrl_type=ctrl_type, is_secret=is_secret)
        if not is_secret and ctrl_type in ("text", "number", "input"):
            if name and name in filled_map:
                ctrl_val = redact_text(str(filled_map[name]))
            elif el_id and el_id in filled_map:
                ctrl_val = redact_text(str(filled_map[el_id]))

        entry: dict[str, object] = {
            "tag": el.name,
            "type": ctrl_type,
            "name": name,
            "id": el_id,
            "form_id": form_id,
            "in_send_form": id(el) in send_elem_ids,
            "value": ctrl_val,
            "label": _resolve_control_label(el, for_labels, ctrl_type),
            "disabled": bool(el.has_attr("disabled")),
            "hidden": ctrl_type == "hidden",
        }
        if ctrl_type in ("radio", "checkbox"):
            raw_val = str(el.get("value") or "")
            checked = bool(el.has_attr("checked"))
            if ctrl_type == "radio":
                name_matches = (selected_radio_name and name == selected_radio_name) or (
                    not selected_radio_name and name in ("mission", "todo")
                )
                if (selected_radio_id and el_id == selected_radio_id) or (
                    name_matches and selected_radio_val and raw_val == selected_radio_val
                ):
                    checked = bool(selected_radio_checked)
                elif selected_radio_checked and name_matches and selected_radio_val and raw_val != selected_radio_val:
                    checked = False
            entry["checked"] = checked
        if el.name == "select":
            entry["options"] = _collect_select_options(el)
        controls.append(entry)
    return controls


def build_step2_inspect_details(
    *,
    origin_planet_id: int,
    coords_s: str,
    target_coords: str,
    ships_to_send: Mapping[str, int],
    eff_form_css: str,
    launch_btn_found: bool,
    available_missions: list[str],
    cargo_inputs_found: Mapping[str, str],
    step2_block: str | None,
    eff_html: str,
    eff_soup: BeautifulSoup,
    mission_kind: str,
    mission_radio_found: bool,
    radio_selected: bool,
    radio_val: str | None,
    radio_id: str | None,
    speed_pct: int | None = None,
    speed_selected: bool | None = None,
    speed_options: Sequence[int] | None = None,
    radio_name: str | None = None,
    cargo_requested: Mapping[str, int] | None = None,
    filled_cargo: Mapping[str, str] | None = None,
) -> dict[str, object]:
    """Assemble redacted Step 2 inspection payload preserving legacy escape keys or generic form controls."""
    details: dict[str, object] = {
        "origin_planet_id": int(origin_planet_id),
        "origin_coords": coords_s,
        "target_coords": target_coords,
        "ships": {str(k): int(v) for k, v in ships_to_send.items() if int(v) > 0},
        "form_css": eff_form_css,
        "launch_button_found": launch_btn_found,
        "available_missions": available_missions,
        "cargo_inputs_found": dict(cargo_inputs_found),
        "step2_block": step2_block,
        "page_text": redact_text(" ".join(eff_soup.get_text(" ", strip=True).split()))[:4000],
        "html": redact_step2_html(eff_html),
    }
    if speed_pct is not None:
        details["speed_pct"] = int(speed_pct)
    if speed_selected is not None:
        details["speed_selected"] = bool(speed_selected)
    if speed_options is not None:
        details["speed_options"] = [int(x) for x in speed_options]
    if cargo_requested is not None:
        details["cargo"] = {str(k): int(v) for k, v in cargo_requested.items()}
    if filled_cargo is not None:
        details["filled_cargo"] = {str(k): redact_text(str(v)) for k, v in filled_cargo.items()}
    if mission_kind in ("ESCAPE", "ESCAPE_FLIGHT"):
        details["escape_radio_found"] = mission_radio_found
        details["escape_radio_selected"] = radio_selected
        details["escape_radio_val"] = radio_val
        details["escape_radio_id"] = radio_id
        return details
    details["mission_kind"] = mission_kind
    details["mission_radio_found"] = mission_radio_found
    details["mission_radio_selected"] = radio_selected
    details["mission_radio_val"] = radio_val
    details["mission_radio_id"] = radio_id
    if radio_name:
        details["mission_radio_name"] = radio_name
    details["form_controls"] = collect_step2_form_controls(
        eff_soup,
        eff_form_css,
        selected_radio_id=radio_id or "",
        selected_radio_val=radio_val or "",
        selected_radio_name=radio_name or "",
        selected_radio_checked=radio_selected,
        filled_input_values=filled_cargo,
    )
    return details


def collect_cargo_input_names(
    eff_soup: BeautifulSoup,
    eff_form_css: str,
    input_candidates: Mapping[str, tuple[str, ...]],
) -> dict[str, str]:
    """Return `{resource_key: input_name}` for cargo text inputs present in the Step 2 form."""
    cargo_inputs: dict[str, str] = {}
    for res_key, candidates in input_candidates.items():
        for cand in candidates:
            if eff_soup.select_one(f'{eff_form_css} input[name="{cand}"]') is not None:
                cargo_inputs[res_key] = cand
                break
    return cargo_inputs


def resolve_cargo_inputs_from_soup(
    send_soup: BeautifulSoup,
    form_css: str,
    input_candidates: Mapping[str, tuple[str, ...]],
) -> tuple[dict[str, tuple[str, str, str]], list[str]]:
    """Resolve `{rk: (css_selector, ctrl_key, value)}` and `seen_names` from Step 2 HTML (0 Selenium IPCs)."""
    root = (send_soup.select_one(form_css) if form_css else None) or send_soup
    by_key: dict[str, tuple[str, str, str]] = {}
    seen_names: list[str] = []
    prefix = f"{form_css} " if form_css else ""
    for inp in root.find_all("input"):
        if not isinstance(inp, Tag):
            continue
        itype = str(inp.get("type") or "").strip().lower()
        if itype in ("hidden", "submit", "button", "reset", "radio", "checkbox", "image", "file"):
            continue
        raw_nm = str(inp.get("name") or "").strip()
        raw_id = str(inp.get("id") or "").strip()
        nm = raw_nm.lower()
        iid = raw_id.lower()
        if nm:
            seen_names.append(nm)
        if nm in ("gal", "sun", "pla", "sid", "todo") or any(k in nm for k in ("ship", "procent", "percent", "speed")):
            continue
        raw_val = str(inp.get("value") or "").strip()
        for rk, cands in input_candidates.items():
            if rk in by_key:
                continue
            if nm in cands or iid in cands or any(c in (nm.replace("-", "_"), iid.replace("-", "_")) for c in cands):
                if raw_nm:
                    esc_n = raw_nm.replace('"', '\\"')
                    css = f'{prefix}input[name="{esc_n}"]'
                elif raw_id:
                    esc_i = raw_id.replace('"', '\\"')
                    css = f'{prefix}input[id="{esc_i}"]'
                else:
                    continue
                by_key[rk] = (css, raw_nm or raw_id or rk, raw_val)
                break
    return by_key, seen_names


__all__ = [
    "build_step2_inspect_details",
    "collect_cargo_input_names",
    "collect_step2_form_controls",
    "redact_step2_html",
    "resolve_cargo_inputs_from_soup",
]
