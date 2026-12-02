"""Pure Selenium WebDriver message reading, hover overlay, batched delete, and year-2026 parser tests."""

from __future__ import annotations

from collections.abc import Callable, Sequence
import json

from bs4 import BeautifulSoup, Tag
from selenium.common.exceptions import ElementClickInterceptedException, NoSuchWindowException
from selenium.webdriver.common.by import By

from backend.parsing import (
    extract_message_folder_links,
    parse_header_unread_counts,
    parse_inbox_messages_html,
)
from backend.session.client import GameBrowserClient
from backend.session.limiter import PageViewLimiter


class _FakeOption:
    def __init__(self, value: str, text: str, parent: _FakeWebElement) -> None:
        self._value = value
        self.text = text
        self._parent = parent
        self._selected = False

    def get_attribute(self, name: str) -> str | None:
        if name == "value":
            return self._value
        return None

    def is_selected(self) -> bool:
        return self._selected

    def is_enabled(self) -> bool:
        return True

    def is_displayed(self) -> bool:
        return True

    def click(self) -> None:
        self._parent.select_option_value(self._value)


class _FakeWebElement:
    def __init__(
        self,
        tag_name: str,
        *,
        attrs: dict[str, str] | None = None,
        text: str = "",
        outer_html: str = "",
        displayed: bool = True,
        enabled: bool = True,
        selected: bool = False,
        on_click: Callable[[_FakeWebElement], None] | None = None,
        children: Sequence[_FakeWebElement] = (),
        options: Sequence[tuple[str, str]] = (),
    ) -> None:
        self.tag_name = tag_name
        self._attrs = dict(attrs or {})
        self.text = text
        self._outer_html = outer_html
        self._displayed = displayed
        self._enabled = enabled
        self._selected = selected
        self._on_click = on_click
        self.children: list[_FakeWebElement] = list(children)
        self.options: list[_FakeOption] = [_FakeOption(v, t, self) for v, t in options]
        self.selected_value: str = self.options[0].get_attribute("value") or "" if self.options else ""
        self.click_count: int = 0

    def select_option_value(self, value: str) -> None:
        self.selected_value = value
        for opt in self.options:
            opt._selected = opt.get_attribute("value") == value

    def get_attribute(self, name: str) -> str | None:
        if name == "outerHTML":
            return self._outer_html
        if name == "multiple":
            return None
        if name == "value" and self.tag_name == "select":
            return self.selected_value
        return self._attrs.get(name)

    def get_dom_attribute(self, name: str) -> str | None:
        return self.get_attribute(name)

    def is_displayed(self) -> bool:
        return self._displayed

    def is_enabled(self) -> bool:
        return self._enabled

    def is_selected(self) -> bool:
        return self._selected

    def click(self) -> None:
        self.click_count += 1
        if self._on_click is not None:
            self._on_click(self)
            return
        if self._attrs.get("type") == "checkbox":
            self._selected = not self._selected

    def clear(self) -> None:
        return None

    def send_keys(self, _value: str) -> None:
        return None

    def find_element(self, by: str, value: str) -> _FakeWebElement:
        els = self.find_elements(by, value)
        if not els:
            raise KeyError(f"Element not found: {by}={value}")
        return els[0]

    def find_elements(self, by: str, value: str) -> list[_FakeWebElement]:
        if by == By.TAG_NAME and value == "option":
            return self.options  # type: ignore[return-value]
        if (by == By.XPATH and "option" in value) or (by == By.CSS_SELECTOR and "option[" in value):
            for opt in self.options:
                ov = opt.get_attribute("value") or ""
                if f'"{ov}"' in value or f"'{ov}'" in value:
                    return [opt]  # type: ignore[list-item]
            return []
        return _match_elements(self.children, by, value)


def _elem_matches_part(el: _FakeWebElement, part: str) -> bool:
    p = part.strip()
    if not p:
        return False
    if p == "body":
        return el.tag_name == "body"
    if p == "th":
        return el.tag_name == "th"
    if p == "select":
        return el.tag_name == "select"
    if p == "button":
        return el.tag_name == "button"
    if p == "form":
        return el.tag_name == "form"
    if p.startswith("#"):
        return (el.get_attribute("id") or "") == p[1:]
    if p == "input#check":
        return el.tag_name == "input" and (el.get_attribute("id") or "") == "check"
    if p == 'form[name="messages"] input#check':
        return el.tag_name == "input" and (el.get_attribute("id") or "") == "check"
    if p.startswith('form[name="'):
        target = p.split('"')[1]
        return el.tag_name == "form" and (el.get_attribute("name") or "") == target
    if p.startswith('select[name="'):
        target = p.split('"')[1]
        return el.tag_name == "select" and (el.get_attribute("name") or "") == target
    if p.startswith('input[type="checkbox"][name="'):
        target = p.split('name="')[1].split('"')[0]
        return (
            el.tag_name == "input"
            and (el.get_attribute("type") or "") == "checkbox"
            and (el.get_attribute("name") or "") == target
        )
    if p == 'input[type="checkbox"]':
        return el.tag_name == "input" and (el.get_attribute("type") or "") == "checkbox"
    if p == 'input[name^="check_"]':
        return el.tag_name == "input" and (el.get_attribute("name") or "").startswith("check_")
    if p in ('input[name="check"]', 'input[name="checkTop"]'):
        target = p.split('"')[1]
        return el.tag_name == "input" and (el.get_attribute("name") or "") == target
    if p in ("input.js-msg-all-top", "input.js-msg-all"):
        cls = set(str(el.get_attribute("class") or "").split())
        return el.tag_name == "input" and p.split(".", 1)[1] in cls
    if p in ('input[type="submit"]', 'input[name="todoTopGo"]'):
        if p.startswith('input[name="'):
            target = p.split('"')[1]
            return el.tag_name == "input" and (el.get_attribute("name") or "") == target
        return el.tag_name == "input" and (el.get_attribute("type") or "") == "submit"
    if p == 'button[type="submit"]':
        return el.tag_name == "button" and (el.get_attribute("type") or "") == "submit"
    if p.startswith('[data-bsum="'):
        target = p.split('"')[1]
        return (el.get_attribute("data-bsum") or "") == target
    if "[onclick*=" in p:
        oc = el.get_attribute("onclick") or ""
        tokens = [seg.split('"')[0] for seg in p.split('[onclick*="')[1:]]
        return all(tok in oc for tok in tokens)
    if 'a[href*="' in p:
        if el.tag_name != "a":
            return False
        if p.startswith(".msg-top__pager ") and "top" not in str(el.get_attribute("class") or ""):
            return False
        if p.startswith(".msg-bot__pager ") and "bot" not in str(el.get_attribute("class") or ""):
            return False
        href = el.get_attribute("href") or ""
        tokens = [seg.split('"')[0] for seg in p.split('[href*="')[1:]]
        return all(tok in href for tok in tokens)
    return False


def _match_elements(pool: Sequence[_FakeWebElement], by: str, selector: str) -> list[_FakeWebElement]:
    if by == By.TAG_NAME:
        return [e for e in pool if e.tag_name == selector]
    if by == By.ID:
        return [e for e in pool if (e.get_attribute("id") or "") == selector]
    parts = [s.strip() for s in selector.split(",") if s.strip()]
    out: list[_FakeWebElement] = []
    for part in parts:
        for el in pool:
            if _elem_matches_part(el, part) and el not in out:
                out.append(el)
    return out


class _FakeSwitchTo:
    def __init__(self, driver: _FakeMessageDriver) -> None:
        self._driver = driver

    @property
    def alert(self) -> object:
        raise RuntimeError("no alert")

    def default_content(self) -> None:
        self._driver.active_frame = ""

    def frame(self, frame_el: object) -> None:
        self._driver.active_frame = str(getattr(frame_el, "_attrs", {}).get("id", "F_Hauptframe"))

    def window(self, handle: str) -> None:
        if handle in self._driver.fail_switch_handles:
            raise NoSuchWindowException(f"popup {handle} vanished")
        self._driver.current_window_handle = handle


class _FakeMessageDriver:
    def __init__(self, initial_html: str) -> None:
        self.current_window_handle: str = "win-main"
        self._window_html: dict[str, str] = {"win-main": initial_html}
        self._window_order: list[str] = ["win-main"]
        self.closed_handles: list[str] = []
        self.fail_switch_handles: set[str] = set()
        self.elements: list[_FakeWebElement] = []
        self.active_frame: str = "F_Hauptframe"
        self.scripts: list[str] = []
        self.hovered: list[_FakeWebElement] = []
        self.on_hover: Callable[[_FakeWebElement], None] | None = None
        self.switch_to = _FakeSwitchTo(self)
        self._frames = {
            "F_Hauptframe": _FakeWebElement("iframe", attrs={"id": "F_Hauptframe"}),
            "F_Navi": _FakeWebElement("iframe", attrs={"id": "F_Navi"}),
        }
        self._nav_token: str | None = None
        self.current_href: str = "https://uni.test/indexInternal.es?action=internalMessages&type=spio"

    @property
    def current_url(self) -> str:
        return self.current_href

    @property
    def page_source(self) -> str:
        return self._window_html.get(self.current_window_handle, "")

    @property
    def window_handles(self) -> list[str]:
        return list(self._window_order)

    def open_popup(self, handle: str, html: str) -> None:
        self._window_html[handle] = html
        if handle not in self._window_order:
            self._window_order.append(handle)

    def set_main_html(self, html: str, *, clear_nav_token: bool = True) -> None:
        self._window_html["win-main"] = html
        if clear_nav_token:
            self._nav_token = None

    def close(self) -> None:
        cur = self.current_window_handle
        self.closed_handles.append(cur)
        if cur in self._window_order:
            self._window_order.remove(cur)
            self._window_html.pop(cur, None)

    def find_element(self, by: str, value: str) -> _FakeWebElement:
        if by == By.ID and value in self._frames:
            return self._frames[value]
        found = self.find_elements(by, value)
        if not found:
            raise KeyError(f"Element not found: {by}={value}")
        return found[0]

    def find_elements(self, by: str, value: str) -> list[_FakeWebElement]:
        return _match_elements(self.elements, by, value)

    def execute_script(self, script: str, *args: object) -> object:
        self.scripts.append(script)
        if "window.__siNavToken = arguments[0]" in script:
            self._nav_token = str(args[0]) if args else None
            return None
        if "ready: String(document.readyState" in script:
            return {"ready": "complete", "href": self.current_href, "token": self._nav_token}
        if "document.readyState" in script:
            return "complete"
        if "location.href" in script:
            return self.current_href
        return None

    def execute(self, driver_command: str, params: dict[str, object] | None = None) -> object:
        if driver_command == "moveToElement" and params and isinstance(params.get("element"), _FakeWebElement):
            el = params["element"]
            assert isinstance(el, _FakeWebElement)
            self.hovered.append(el)
            if self.on_hover is not None:
                self.on_hover(el)
        return None


def _make_client(driver: _FakeMessageDriver) -> GameBrowserClient:
    limiter = PageViewLimiter(max_views_per_minute=200, min_delay_range=(0.0, 0.0), sleeper=lambda _s: None)
    return GameBrowserClient(
        driver,  # type: ignore[arg-type]
        detach_on_close=True,
        min_nav_delay=(0.0, 0.0),
        timeout=2.0,
        page_limiter=limiter,
    )


def _assert_no_injected_requests_or_clicks(scripts: Sequence[str]) -> None:
    for sc in scripts:
        low = sc.lower()
        assert "window.fetch" not in low
        assert ".submit(" not in low
        assert ".click(" not in low
        assert "dispatchevent" not in low


def test_pure_webdriver_spio_popup_battle_hover_and_fleet_read_without_injected_scripts() -> None:
    # 1) Spy report folder: clicks ONLY unpersisted #501 popup, skips DB-known #502
    spio_list_html = """
    <html><body><form name="messages"><table>
      <tr><td><input type="checkbox" name="check_501" value="1"></td><td>2026-11-25 10:00:00</td>
          <td>System</td><td><a href="#" onclick="showSpionageReport(501);">Espionage report [02:380:09]</a></td></tr>
      <tr><td><input type="checkbox" name="check_502" value="1"></td><td>2026-11-25 10:01:00</td>
          <td>System</td><td><a href="#" onclick="showSpionageReport(502);">Espionage report [02:380:10]</a></td></tr>
    </table></form></body></html>
    """
    spy_payload = json.dumps(
        {
            "info": {"type": "spy-report"},
            "planet": {
                "coords": "02:380:09",
                "name": "Spacia",
                "owner": "Spacia",
                "resources": {"roheisen": 120000, "metall": 85000, "kryptonit": 45000, "spice": 15000},
                "ships": {},
                "defense": {},
            },
        }
    )
    spio_popup_html = (
        f"<html><body><div>Espionage report on Spacia [02:380:09] (Player: Spacia) "
        f"Pig iron: 120.000 Metal: 85.000 Kryptonite: 45.000 Spice: 15.000</div>"
        f'<div id="json-element">{spy_payload}</div></body></html>'
    )
    drv_spio = _FakeMessageDriver(spio_list_html)
    spio_501 = _FakeWebElement(
        "a",
        attrs={"onclick": "showSpionageReport(501);"},
        on_click=lambda _el: drv_spio.open_popup("win-spio-501", spio_popup_html),
    )
    spio_502 = _FakeWebElement(
        "a",
        attrs={"onclick": "showSpionageReport(502);"},
        on_click=lambda _el: drv_spio.open_popup("win-spio-502", "<html>should-not-open</html>"),
    )
    drv_spio.elements = [spio_501, spio_502]
    client_spio = _make_client(drv_spio)

    merged_spio = client_spio.expand_collapsed_messages_on_page(
        folder_type="spio",
        known_server_msg_ids={"502"},
    )
    assert merged_spio is not None
    assert spio_501.click_count == 1
    assert spio_502.click_count == 0
    assert drv_spio.window_handles == ["win-main"]
    assert client_spio.last_message_ui_warnings == ()
    _assert_no_injected_requests_or_clicks(drv_spio.scripts)

    parsed_spio = parse_inbox_messages_html(merged_spio, folder_type="spio")
    m501 = next(m for m in parsed_spio if m.server_msg_id == "501")
    assert m501.body_complete is True
    assert m501.spy_report is not None
    assert m501.spy_report.resources.pig_iron == 120_000
    assert m501.spy_report.resources.metal == 85_000

    # 2) Battle folder: hover [data-bsum="601"] reads #battle-overlay, and #602 falls back to popup click
    battle_list_html = """
    <html><body><form name="messages"><table>
      <tr><td><input type="checkbox" name="check_601" value="1"></td><td>2026-11-25 10:05:00</td>
          <td data-bsum="601"><a href="#" onclick="showBattleReport(601);">Battle report [02:380:09]</a></td></tr>
      <tr><td><input type="checkbox" name="check_602" value="1"></td><td>2026-11-25 10:06:00</td>
          <td data-bsum="602"><a href="#" onclick="showBattleReport(602);">Battle report [02:380:11]</a></td></tr>
    </table></form></body></html>
    """
    overlay_601_html = """
    <div id="battle-overlay" class="bsum">
      <div class="bsum__head"><span>Attacker wins</span><span class="bsum__rounds">Battle over 2 rounds</span></div>
      <div class="bsum__side--a"><span class="bsum__name">Commander</span><span class="bsum__lost"><b>1.500</b></span></div>
      <div class="bsum__side--d"><span class="bsum__name">Spacia</span><span class="bsum__lost"><b>42.000</b></span></div>
      <div class="bsum__row bsum__row--loot"><span class="bsum__k">Loot</span>
        <span class="bsum__res"><img alt="Pig iron"><b>50.000</b></span>
        <span class="bsum__res"><img alt="Metal"><b>30.000</b></span>
        <span class="bsum__res"><img alt="Kryptonite"><b>10.000</b></span>
        <span class="bsum__res"><img alt="Spice"><b>5.000</b></span>
        <span class="bsum__res bsum__res--spice"><b>15.500</b></span>
      </div>
      <div class="bsum__row"><span class="bsum__k">Debris field</span>
        <span class="bsum__res"><img alt="Pig iron"><b>12.000</b></span>
        <span class="bsum__res"><img alt="Metal"><b>8.000</b></span>
      </div>
    </div>
    """
    popup_602_html = (
        "<html><body><div>Battle report [02:380:11] Defender wins Battle over 3 rounds "
        "Attacker: Commander Defender: Pirate Plundered Pig iron: 0 Metal: 0</div></body></html>"
    )
    drv_bat = _FakeMessageDriver(battle_list_html)
    drv_bat.current_href = "https://uni.test/indexInternal.es?action=internalMessages&type=battle"
    overlay_el = _FakeWebElement("div", attrs={"id": "battle-overlay"}, outer_html=overlay_601_html, displayed=False)
    cell_601 = _FakeWebElement("td", attrs={"data-bsum": "601"})
    cell_602 = _FakeWebElement("td", attrs={"data-bsum": "602"})
    link_602 = _FakeWebElement(
        "a",
        attrs={"onclick": "showBattleReport(602);"},
        on_click=lambda _el: drv_bat.open_popup("win-bat-602", popup_602_html),
    )
    th_neutral = _FakeWebElement("th")

    def _on_hover(el: _FakeWebElement) -> None:
        overlay_el._displayed = el is cell_601

    drv_bat.on_hover = _on_hover
    drv_bat.elements = [th_neutral, cell_601, cell_602, link_602, overlay_el]
    client_bat = _make_client(drv_bat)

    merged_bat = client_bat.expand_collapsed_messages_on_page(folder_type="battle")
    assert merged_bat is not None
    assert link_602.click_count == 1
    assert client_bat.last_message_ui_warnings == ()
    _assert_no_injected_requests_or_clicks(drv_bat.scripts)

    parsed_bat = parse_inbox_messages_html(merged_bat, folder_type="battle")
    b601 = next(m for m in parsed_bat if m.server_msg_id == "601")
    assert b601.category == "battle_report" and b601.body_complete is True
    assert b601.parsed_data["outcome"] == "win"
    assert b601.parsed_data["rounds"] == 2
    assert b601.parsed_data["loot"] == {"pig_iron": 50_000, "metal": 30_000, "kryptonite": 10_000, "spice": 5_000}
    assert b601.parsed_data["debris"] == {"pig_iron": 12_000, "metal": 8_000}
    assert b601.parsed_data["has_debris"] is True
    b602 = next(m for m in parsed_bat if m.server_msg_id == "602")
    assert b602.category == "battle_report" and b602.parsed_data["outcome"] == "loss"

    # 3) Fleet folder: NEVER opens fleet_return / fleet_transport; clicks ONLY recycle_report
    fleet_list_html = """
    <html><body><form name="messages"><table>
      <tr><td><input type="checkbox" name="check_701" value="1"></td><td>2026-11-25 10:10:00</td>
          <td>System</td><td><a href="indexInternal.es?action=internalMessages&amp;type=fleet&amp;read=701">Fleet return [02:380:12]</a></td></tr>
      <tr><td><input type="checkbox" name="check_702" value="1"></td><td>2026-11-25 10:11:00</td>
          <td>System</td><td><a href="indexInternal.es?action=internalMessages&amp;type=fleet&amp;read=702">Recycling report [02:380:09]</a></td></tr>
      <tr><td><input type="checkbox" name="check_703" value="1"></td><td>2026-11-25 10:12:00</td>
          <td>System</td><td><a href="indexInternal.es?action=internalMessages&amp;type=fleet&amp;read=703">Transport [02:380:14]</a></td></tr>
    </table></form></body></html>
    """
    read_702_html = (
        "<html><body><div class='nachricht'>Your 4 recyclers harvested 18.000 Pig iron and 11.000 Metal "
        "from space rubble [02:380:09].</div></body></html>"
    )
    drv_flt = _FakeMessageDriver(fleet_list_html)
    drv_flt.current_href = "https://uni.test/indexInternal.es?action=internalMessages&type=fleet"
    link_701 = _FakeWebElement("a", attrs={"href": "indexInternal.es?action=internalMessages&type=fleet&read=701"})
    link_702 = _FakeWebElement(
        "a",
        attrs={"href": "indexInternal.es?action=internalMessages&type=fleet&read=702"},
        on_click=lambda _el: drv_flt.set_main_html(read_702_html),
    )
    link_703 = _FakeWebElement("a", attrs={"href": "indexInternal.es?action=internalMessages&type=fleet&read=703"})
    drv_flt.elements = [link_701, link_702, link_703]
    client_flt = _make_client(drv_flt)

    merged_flt = client_flt.expand_collapsed_messages_on_page(folder_type="fleet")
    assert merged_flt is not None
    assert link_701.click_count == 0
    assert link_703.click_count == 0
    assert link_702.click_count == 1
    _assert_no_injected_requests_or_clicks(drv_flt.scripts)

    parsed_flt = parse_inbox_messages_html(merged_flt, folder_type="fleet")
    by_id = {m.server_msg_id: m for m in parsed_flt}
    assert by_id["701"].category == "fleet_return" and by_id["701"].body_complete is True
    assert by_id["703"].category == "fleet_transport" and by_id["703"].body_complete is True
    assert by_id["702"].category == "recycle_report" and by_id["702"].body_complete is True


def test_unclickable_control_retries_once_leaves_message_and_records_warning_no_js_fallback() -> None:
    list_html = """
    <html><body><form name="messages"><table>
      <tr><td><input type="checkbox" name="check_801" value="1"></td><td>2026-11-25 11:00:00</td>
          <td><a href="#" onclick="showSpionageReport(801);">Espionage report [02:380:09]</a></td></tr>
    </table></form></body></html>
    """
    drv = _FakeMessageDriver(list_html)

    def _always_intercepted(_el: _FakeWebElement) -> None:
        raise ElementClickInterceptedException("banner covering link")

    blocked_link = _FakeWebElement("a", attrs={"onclick": "showSpionageReport(801);"}, on_click=_always_intercepted)
    drv.elements = [blocked_link]
    client = _make_client(drv)

    out = client.expand_collapsed_messages_on_page(folder_type="spio")
    assert out is None
    assert blocked_link.click_count == 2  # initial attempt + exactly 1 retry
    assert len(client.last_message_ui_warnings) == 1
    assert "801" in client.last_message_ui_warnings[0]
    _assert_no_injected_requests_or_clicks(drv.scripts)


def test_pure_webdriver_batched_delete_select_all_and_partial_without_form_submit_js() -> None:
    list_html = """
    <html><body><form name="messages">
      <input type="checkbox" id="check" name="check" value="Check" onclick="AllMessages(this.form);">
      <input type="checkbox" name="check_501" value="1">
      <input type="checkbox" name="check_502" value="1">
      <input type="checkbox" name="check_503" value="1">
      <select name="todo"><option value="READ">Read</option><option value="DELETED">Delete</option><option value="ALLDELETED">Delete all</option></select>
      <input type="submit" value="Proceed">
    </form></body></html>
    """

    def _build_delete_driver(*, fail_submit: bool = False) -> tuple[_FakeMessageDriver, dict[str, _FakeWebElement]]:
        drv = _FakeMessageDriver(list_html)
        cb_all = _FakeWebElement("input", attrs={"type": "checkbox", "id": "check", "name": "check"})
        cb_501 = _FakeWebElement("input", attrs={"type": "checkbox", "name": "check_501", "value": "1"})
        cb_502 = _FakeWebElement("input", attrs={"type": "checkbox", "name": "check_502", "value": "1"})
        cb_503 = _FakeWebElement("input", attrs={"type": "checkbox", "name": "check_503", "value": "1"})
        sel_todo = _FakeWebElement(
            "select",
            attrs={"name": "todo"},
            options=[("READ", "Mark read"), ("DELETED", "Delete"), ("ALLDELETED", "Delete all")],
        )

        def _on_submit(_el: _FakeWebElement) -> None:
            if fail_submit:
                raise ElementClickInterceptedException("submit covered")
            drv.set_main_html("<html><body><form name='messages'>Empty</form></body></html>")

        btn_sub = _FakeWebElement("input", attrs={"type": "submit", "value": "Proceed"}, on_click=_on_submit)
        form = _FakeWebElement(
            "form",
            attrs={"name": "messages"},
            children=[cb_all, cb_501, cb_502, cb_503, sel_todo, btn_sub],
        )
        drv.elements = [form, cb_all, cb_501, cb_502, cb_503, sel_todo, btn_sub]
        return drv, {
            "all": cb_all,
            "501": cb_501,
            "502": cb_502,
            "503": cb_503,
            "todo": sel_todo,
            "submit": btn_sub,
        }

    # 1) all_on_page_persisted=True uses select-all #check + DELETED (never ALLDELETED) + ordinary submit click
    drv_all, w_all = _build_delete_driver()
    ok_all, _ = _make_client(drv_all).delete_messages_on_current_page(["501", "502", "503"], all_on_page_persisted=True)
    assert ok_all is True
    assert w_all["all"].is_selected() is True
    assert w_all["todo"].selected_value == "DELETED"
    assert w_all["submit"].click_count == 1
    _assert_no_injected_requests_or_clicks(drv_all.scripts)

    # 2) Partial delete selects ONLY specified checkboxes
    drv_part, w_part = _build_delete_driver()
    ok_part, _ = _make_client(drv_part).delete_messages_on_current_page(["501", "503"], all_on_page_persisted=False)
    assert ok_part is True
    assert w_part["all"].is_selected() is False
    assert w_part["501"].is_selected() is True
    assert w_part["502"].is_selected() is False
    assert w_part["503"].is_selected() is True
    assert w_part["todo"].selected_value == "DELETED"
    assert w_part["submit"].click_count == 1
    _assert_no_injected_requests_or_clicks(drv_part.scripts)

    # 3) Unclickable submit retries once, aborts cleanly with warning, ZERO form.submit() fallback
    drv_fail, w_fail = _build_delete_driver(fail_submit=True)
    client_fail = _make_client(drv_fail)
    ok_fail, _ = client_fail.delete_messages_on_current_page(["501"], all_on_page_persisted=False)
    assert ok_fail is False
    assert w_fail["submit"].click_count == 2
    assert len(client_fail.last_message_ui_warnings) == 1
    _assert_no_injected_requests_or_clicks(drv_fail.scripts)


def test_year_2026_date_in_message_row_never_parsed_as_unread_folder_count() -> None:
    live_fleet_page_html = """
    <html><body>
      <div id="msg.info.container"><table>
        <tr><td><a href="indexInternal.es?action=internalMessages&amp;type=spio">Spying</a></td><td id="msg-spio"> 0 / 2 </td></tr>
        <tr><td><a href="indexInternal.es?action=internalMessages&amp;type=battle">Battle</a></td><td id="msg-battle"> 1 / 4 </td></tr>
        <tr><td><a href="indexInternal.es?action=internalMessages&amp;type=fleet">Fleets</a></td><td id="msg-fleet"> 0 / 3 </td></tr>
      </table></div>
      <form name="messages"><table>
        <tr class="hover-ui">
          <td><input type="checkbox" name="check_9901" value="1"></td>
          <td>2026-11-25 11:25:38</td>
          <td>System</td>
          <td><a href="indexInternal.es?action=internalMessages&amp;type=fleet&amp;read=9901">Fleet return [02:380:12]</a></td>
          <td><a href="indexInternal.es?action=internalMessages&amp;type=fleet&amp;deleteID=9901">X</a></td>
        </tr>
      </table></form>
    </body></html>
    """
    links = {ft: (unread, total) for ft, _href, unread, total in extract_message_folder_links(live_fleet_page_html)}
    assert links["fleet"] == (0, 3)
    assert links["battle"] == (1, 4)
    assert links["spio"] == (0, 2)
    counts = parse_header_unread_counts(live_fleet_page_html)
    assert counts["fleet"] == 0
    assert counts["battle"] == 1
    assert counts["spio"] == 0
    # Ensure BeautifulSoup sanity on row HTML (no stray unused import)
    assert isinstance(BeautifulSoup(live_fleet_page_html, "html.parser").find("form"), Tag)


def test_popup_switch_failure_never_closes_main_window_and_sweeps_stray_popups() -> None:
    # 1) Spy popup vanishes right before switch_to.window(popup): main window MUST NOT close, frames restored
    spio_html = """
    <html><body><form name="messages"><table>
      <tr><td><input type="checkbox" name="check_901" value="1"></td><td>2026-11-25 12:00:00</td>
          <td><a href="#" onclick="showSpionageReport(901);">Espionage report [02:380:09]</a></td></tr>
    </table></form></body></html>
    """
    drv = _FakeMessageDriver(spio_html)
    drv.fail_switch_handles.add("win-vanished-901")
    link_901 = _FakeWebElement(
        "a",
        attrs={"onclick": "showSpionageReport(901);"},
        on_click=lambda _el: drv.open_popup("win-vanished-901", "<html>gone</html>"),
    )
    drv.elements = [link_901]
    client = _make_client(drv)

    out = client.expand_collapsed_messages_on_page(folder_type="spio")
    assert out is None
    assert drv.closed_handles == []
    assert "win-main" in drv.window_handles
    assert drv.current_window_handle == "win-main"
    assert drv.active_frame == "F_Hauptframe"
    assert client.main_window_handle == "win-main"
    assert len(client.last_message_ui_warnings) == 1
    assert "NoSuchWindowException" in client.last_message_ui_warnings[0]

    # 2) Battle popup fallback also guards main window when switch_to.window raises
    bat_html = """
    <html><body><form name="messages"><table>
      <tr><td><input type="checkbox" name="check_902" value="1"></td><td>2026-11-25 12:01:00</td>
          <td data-bsum="902"><a href="#" onclick="showBattleReport(902);">Battle report [02:380:09]</a></td></tr>
    </table></form></body></html>
    """
    drv_bat = _FakeMessageDriver(bat_html)
    drv_bat.fail_switch_handles.add("win-vanished-902")
    cell_902 = _FakeWebElement("td", attrs={"data-bsum": "902"})
    link_902 = _FakeWebElement(
        "a",
        attrs={"onclick": "showBattleReport(902);"},
        on_click=lambda _el: drv_bat.open_popup("win-vanished-902", "<html>gone</html>"),
    )
    drv_bat.elements = [cell_902, link_902]
    client_bat = _make_client(drv_bat)

    out_bat = client_bat.expand_collapsed_messages_on_page(folder_type="battle")
    assert out_bat is None
    assert drv_bat.closed_handles == []
    assert "win-main" in drv_bat.window_handles
    assert drv_bat.current_window_handle == "win-main"
    assert drv_bat.active_frame == "F_Hauptframe"

    # 3) Late stray popups (even if focus moved to one!) are closed at the start of the next read,
    #    using the pinned main handle ("win-main"), NEVER closing "win-main", and counted in warnings
    drv_stray = _FakeMessageDriver("<html><body><form name='messages'><table></table></form></body></html>")
    client_stray = _make_client(drv_stray)
    client_stray.main_window_handle = "win-main"
    drv_stray.open_popup("win-late-1", "<html>late1</html>")
    drv_stray.open_popup("win-late-2", "<html>late2</html>")
    drv_stray.open_popup("win-late-vanished", "<html>vanished</html>")
    drv_stray.fail_switch_handles.add("win-late-vanished")
    drv_stray.current_window_handle = "win-late-1"  # focus drifted onto stray popup!

    client_stray.expand_collapsed_messages_on_page(folder_type="spio")
    assert sorted(drv_stray.closed_handles) == ["win-late-1", "win-late-2"]
    assert "win-main" in drv_stray.window_handles
    assert drv_stray.current_window_handle == "win-main"
    assert drv_stray.active_frame == "F_Hauptframe"
    assert any("closed 2 stray popup" in w for w in client_stray.last_message_ui_warnings)


def test_real_msg_top_bar_select_all_and_single_checkbox_cap_never_alldeleted() -> None:
    from pathlib import Path

    fixture_path = Path(__file__).resolve().parents[2] / "fixtures" / "internal_messages_fleet_top_bar_sanitized.html"
    real_html = fixture_path.read_text(encoding="utf-8")

    # 1) Live top-bar DOM (`checkTop` / `js-msg-all-top` + `todo_top` + `todoTopGo`) deletes via 1 select-all click
    drv_top = _FakeMessageDriver(real_html)
    cb_rows: dict[str, _FakeWebElement] = {}
    for mid in ("9901001", "9901002", "9901003", "9901004"):
        cb_rows[mid] = _FakeWebElement("input", attrs={"type": "checkbox", "name": f"check_{mid}", "value": "1"})

    def _on_check_top(_el: _FakeWebElement) -> None:
        for cb in cb_rows.values():
            cb._selected = True

    cb_check_top = _FakeWebElement(
        "input",
        attrs={"type": "checkbox", "name": "checkTop", "value": "1", "class": "js-msg-all-top"},
        on_click=_on_check_top,
    )
    cb_bottom_all = _FakeWebElement("input", attrs={"type": "checkbox", "id": "check", "name": "check"})
    sel_top = _FakeWebElement(
        "select",
        attrs={"name": "todo_top", "class": "msg-top__select"},
        options=[("READ", "Mark read"), ("DELETED", "Delete"), ("ALLDELETED", "Delete all")],
    )
    sel_bot = _FakeWebElement(
        "select",
        attrs={"name": "todo"},
        options=[("READ", "Mark read"), ("DELETED", "Delete"), ("ALLDELETED", "Delete all")],
    )
    btn_top = _FakeWebElement(
        "input",
        attrs={"type": "submit", "name": "todoTopGo", "value": "Proceed"},
        on_click=lambda _el: drv_top.set_main_html("<html><body><form name='messages'>Empty</form></body></html>"),
    )
    btn_bot = _FakeWebElement("input", attrs={"type": "submit", "value": "Proceed"})
    form = _FakeWebElement(
        "form",
        attrs={"name": "messages"},
        children=[cb_check_top, sel_top, btn_top, *cb_rows.values(), cb_bottom_all, sel_bot, btn_bot],
    )
    drv_top.elements = [form, cb_check_top, sel_top, btn_top, *cb_rows.values(), cb_bottom_all, sel_bot, btn_bot]
    cli_top = _make_client(drv_top)
    ok_top, _ = cli_top.delete_messages_on_current_page(
        ["9901001", "9901002", "9901003", "9901004"],
        all_on_page_persisted=True,
    )
    assert ok_top is True
    assert cb_check_top.click_count == 1
    assert all(cb.click_count == 0 for cb in cb_rows.values())
    assert cb_bottom_all.click_count == 0
    assert sel_top.selected_value == "DELETED"
    assert sel_bot.selected_value == "DELETED"
    assert btn_top.click_count == 1
    assert btn_bot.click_count == 0
    assert cli_top.last_delete_single_clicks == 0
    assert cli_top.last_deleted_server_msg_ids == ("9901001", "9901002", "9901003", "9901004")

    # 2) Partial/mixed page with 28 persisted IDs + 2 unpersisted rows caps single-checkbox clicks at 20
    persisted_ids = [str(7000 + i) for i in range(28)]
    unpersisted_ids = ["7998", "7999"]
    all_ids = [*persisted_ids, *unpersisted_ids]
    rows_html = "".join(f'<tr><td><input type="checkbox" name="check_{mid}" value="1"></td></tr>' for mid in all_ids)
    cap_html = f'<html><body><form name="messages"><table>{rows_html}</table><select name="todo"><option value="DELETED">Delete</option><option value="ALLDELETED">Delete all</option></select><input type="submit" value="Proceed"></form></body></html>'
    drv_cap = _FakeMessageDriver(cap_html)
    cap_cbs = [
        _FakeWebElement("input", attrs={"type": "checkbox", "name": f"check_{mid}", "value": "1"}) for mid in all_ids
    ]
    cap_sel = _FakeWebElement(
        "select", attrs={"name": "todo"}, options=[("DELETED", "Delete"), ("ALLDELETED", "Delete all")]
    )
    cap_sub = _FakeWebElement(
        "input",
        attrs={"type": "submit", "value": "Proceed"},
        on_click=lambda _el: drv_cap.set_main_html("<html><body><form name='messages'>8 left</form></body></html>"),
    )
    cap_form = _FakeWebElement("form", attrs={"name": "messages"}, children=[*cap_cbs, cap_sel, cap_sub])
    drv_cap.elements = [cap_form, *cap_cbs, cap_sel, cap_sub]
    cli_cap = _make_client(drv_cap)
    ok_cap, _ = cli_cap.delete_messages_on_current_page(persisted_ids, all_on_page_persisted=False)
    assert ok_cap is True
    assert cli_cap.last_delete_single_clicks == 20
    assert len(cli_cap.last_deleted_server_msg_ids) == 20
    assert sum(cb.click_count for cb in cap_cbs) == 20
    assert all(not cb.is_selected() for cb in cap_cbs[20:])
    assert cap_sel.selected_value == "DELETED"

    # 3) Default expand_collapsed_messages_on_page cap is 4 reports max per tick
    spio_rows = "".join(
        f'<tr><td><input type="checkbox" name="check_{800 + i}" value="1"></td>'
        f'<td><a href="#" onclick="showSpionageReport({800 + i});">Espionage report [02:380:{i + 1:02d}]</a></td></tr>'
        for i in range(7)
    )
    drv_exp = _FakeMessageDriver(f'<html><body><form name="messages"><table>{spio_rows}</table></form></body></html>')
    exp_links = [
        _FakeWebElement(
            "a",
            attrs={"onclick": f"showSpionageReport({800 + i});"},
            on_click=lambda _el, k=i: drv_exp.open_popup(
                f"win-sp-{k}", f"<html><body>Espionage report [02:380:{k + 1:02d}] Pig iron: 100</body></html>"
            ),
        )
        for i in range(7)
    ]
    drv_exp.elements = exp_links
    cli_exp = _make_client(drv_exp)
    merged_exp = cli_exp.expand_collapsed_messages_on_page(folder_type="spio")
    assert merged_exp is not None
    assert cli_exp.last_expand_fetch_count == 4
    assert sum(el.click_count for el in exp_links) == 4


def test_v1665_checktop_all_persisted_uses_minimal_webdriver_calls() -> None:
    ids_100 = [str(4218100000 + i) for i in range(100)]
    rows_html = "".join(f'<tr><td><input name="check_{mid}" type="checkbox" value="1"/></td></tr>' for mid in ids_100)
    page_html = (
        '<html><body><form name="messages">'
        '<input type="checkbox" name="checkTop" class="js-msg-all-top" value="1">'
        '<select name="todo_top"><option value="DELETED">Delete</option></select>'
        '<input type="submit" name="todoTopGo" value="Proceed">'
        f"<table>{rows_html}</table>"
        "</form></body></html>"
    )
    attr_calls = 0
    in_css_match = False

    class _CountingElement(_FakeWebElement):
        def get_attribute(self, name: str) -> str | None:
            nonlocal attr_calls
            if not in_css_match:
                attr_calls += 1
            return super().get_attribute(name)

    find_calls = 0

    class _CountingForm(_CountingElement):
        def find_elements(self, by: str, value: str) -> list[_FakeWebElement]:
            nonlocal find_calls, in_css_match
            find_calls += 1
            in_css_match = True
            try:
                return super().find_elements(by, value)
            finally:
                in_css_match = False

    class _CountingDriver(_FakeMessageDriver):
        def find_elements(self, by: str, value: str) -> list[_FakeWebElement]:
            nonlocal in_css_match
            in_css_match = True
            try:
                return super().find_elements(by, value)
            finally:
                in_css_match = False

    drv = _CountingDriver(page_html)
    row_cbs = [
        _CountingElement("input", attrs={"name": f"check_{mid}", "type": "checkbox", "value": "1"}) for mid in ids_100
    ]

    def _on_check_top(_el: _FakeWebElement) -> None:
        for cb in row_cbs:
            cb._selected = True

    cb_top = _CountingElement(
        "input",
        attrs={"type": "checkbox", "name": "checkTop", "value": "1", "class": "js-msg-all-top"},
        on_click=_on_check_top,
    )
    sel_top = _CountingElement("select", attrs={"name": "todo_top"}, options=[("DELETED", "Delete")])
    btn_top = _CountingElement(
        "input",
        attrs={"type": "submit", "name": "todoTopGo", "value": "Proceed"},
        on_click=lambda _el: drv.set_main_html("<html><body><form name='messages'>Empty</form></body></html>"),
    )
    form = _CountingForm("form", attrs={"name": "messages"}, children=[cb_top, sel_top, btn_top, *row_cbs])
    drv.elements = [form, cb_top, sel_top, btn_top, *row_cbs]

    cli = _make_client(drv)
    ok, _ = cli.delete_messages_on_current_page(ids_100, all_on_page_persisted=True)
    assert ok is True
    assert cb_top.click_count == 1
    assert cli.last_delete_single_clicks == 0
    assert len(cli.last_deleted_server_msg_ids) == 100
    assert find_calls <= 10
    assert attr_calls <= 20


def test_v1665_partial_20_delete_targets_only_matching_rows() -> None:
    ids_100 = [str(4218200000 + i) for i in range(100)]
    target_ids = ids_100[80:]
    rows_html = "".join(f'<tr><td><input name="check_{mid}" type="checkbox" value="1"/></td></tr>' for mid in ids_100)
    page_html = (
        '<html><body><form name="messages">'
        '<select name="todo_top"><option value="DELETED">Delete</option></select>'
        '<input type="submit" name="todoTopGo" value="Proceed">'
        f"<table>{rows_html}</table>"
        "</form></body></html>"
    )
    skipped_attr_calls = 0
    in_css_match = False

    class _TrackedRow(_FakeWebElement):
        def __init__(self, mid: str) -> None:
            super().__init__("input", attrs={"name": f"check_{mid}", "type": "checkbox", "value": "1"})
            self.is_target = mid in target_ids

        def get_attribute(self, name: str) -> str | None:
            nonlocal skipped_attr_calls
            if (
                not in_css_match
                and not self.is_target
                and name in ("name", "id", "class", "onclick", "onchange", "title", "value")
            ):
                skipped_attr_calls += 1
            return super().get_attribute(name)

    class _SelectorDriver(_FakeMessageDriver):
        def find_elements(self, by: str, value: str) -> list[_FakeWebElement]:
            nonlocal in_css_match
            in_css_match = True
            try:
                return super().find_elements(by, value)
            finally:
                in_css_match = False

    class _SelectorForm(_FakeWebElement):
        def find_elements(self, by: str, value: str) -> list[_FakeWebElement]:
            nonlocal in_css_match
            in_css_match = True
            try:
                return super().find_elements(by, value)
            finally:
                in_css_match = False

    drv = _SelectorDriver(page_html)
    row_cbs = [_TrackedRow(mid) for mid in ids_100]
    sel_top = _FakeWebElement("select", attrs={"name": "todo_top"}, options=[("DELETED", "Delete")])
    btn_top = _FakeWebElement(
        "input",
        attrs={"type": "submit", "name": "todoTopGo", "value": "Proceed"},
        on_click=lambda _el: drv.set_main_html("<html><body><form name='messages'>Partial</form></body></html>"),
    )
    form = _SelectorForm("form", attrs={"name": "messages"}, children=[sel_top, btn_top, *row_cbs])
    drv.elements = [form, sel_top, btn_top, *row_cbs]

    cli = _make_client(drv)
    ok, _ = cli.delete_messages_on_current_page(target_ids, all_on_page_persisted=False)
    assert ok is True
    assert cli.last_delete_single_clicks == 20
    assert list(cli.last_deleted_server_msg_ids) == target_ids
    assert all(cb.click_count == 0 for cb in row_cbs[:80])
    assert all(cb.click_count == 1 for cb in row_cbs[80:])
    assert skipped_attr_calls == 0


def test_partial_delete_honors_deadline_mono_between_clicks() -> None:
    target_ids = [str(9100 + i) for i in range(6)]
    rows_html = "".join(
        f'<tr><td><input name="check_{mid}" type="checkbox" value="1"/></td></tr>' for mid in target_ids
    )
    page_html = (
        '<html><body><form name="messages">'
        f"<table>{rows_html}</table>"
        '<select name="todo"><option value="DELETED">Delete</option></select>'
        '<input type="submit" value="Proceed">'
        "</form></body></html>"
    )
    drv = _FakeMessageDriver(page_html)
    row_cbs = [
        _FakeWebElement("input", attrs={"name": f"check_{mid}", "type": "checkbox", "value": "1"}) for mid in target_ids
    ]
    sel = _FakeWebElement("select", attrs={"name": "todo"}, options=[("DELETED", "Delete")])
    sub = _FakeWebElement(
        "input",
        attrs={"type": "submit", "value": "Proceed"},
        on_click=lambda _el: drv.set_main_html("<html><body><form name='messages'>After</form></body></html>"),
    )
    form = _FakeWebElement("form", attrs={"name": "messages"}, children=[*row_cbs, sel, sub])
    drv.elements = [form, *row_cbs, sel, sub]

    ticks = [0.0]

    def _adv_clock() -> float:
        ticks[0] += 0.25
        return ticks[0]

    cli = _make_client(drv)
    ok, _ = cli.delete_messages_on_current_page(
        target_ids,
        all_on_page_persisted=False,
        deadline_mono=1.5,
        clock_fn=_adv_clock,
    )
    assert ok is True
    assert 1 <= cli.last_delete_single_clicks < len(target_ids)
    assert sub.click_count == 1
    assert len(cli.last_deleted_server_msg_ids) == cli.last_delete_single_clicks

    # Already expired deadline aborts cleanly without clicking checkboxes or submit
    drv2 = _FakeMessageDriver(page_html)
    row_cbs2 = [
        _FakeWebElement("input", attrs={"name": f"check_{mid}", "type": "checkbox", "value": "1"}) for mid in target_ids
    ]
    sel2 = _FakeWebElement("select", attrs={"name": "todo"}, options=[("DELETED", "Delete")])
    sub2 = _FakeWebElement("input", attrs={"type": "submit", "value": "Proceed"})
    form2 = _FakeWebElement("form", attrs={"name": "messages"}, children=[*row_cbs2, sel2, sub2])
    drv2.elements = [form2, *row_cbs2, sel2, sub2]
    cli2 = _make_client(drv2)
    ok2, _ = cli2.delete_messages_on_current_page(
        target_ids,
        all_on_page_persisted=False,
        deadline_mono=1.0,
        clock_fn=lambda: 5.0,
    )
    assert ok2 is False
    assert cli2.last_delete_single_clicks == 0
    assert sub2.click_count == 0


def test_delete_wait_timeout_unchanged_rows_and_deadline_pace() -> None:
    """Timeout waiting post-delete with unchanged rows returns False without auth loss; deadline_mono bounds pace()."""
    from unittest.mock import patch

    from backend.session.auth import SpaceInvasionAuthError

    page_html = (
        '<html><body><form name="messages">'
        '<table><tr><td><input type="checkbox" name="check_501" value="1"></td></tr></table>'
        '<select name="todo"><option value="DELETED">Delete</option></select>'
        '<input type="submit" value="Proceed">'
        "</form></body></html>"
    )
    drv = _FakeMessageDriver(page_html)
    cb = _FakeWebElement("input", attrs={"name": "check_501", "type": "checkbox", "value": "1"})
    sel = _FakeWebElement("select", attrs={"name": "todo"}, options=[("DELETED", "Delete")])
    sub = _FakeWebElement("input", attrs={"type": "submit", "value": "Proceed"})
    form = _FakeWebElement("form", attrs={"name": "messages"}, children=[cb, sel, sub])
    drv.elements = [form, cb, sel, sub]
    cli = _make_client(drv)

    with patch.object(
        cli._frames,
        "wait_frame_ready",
        side_effect=SpaceInvasionAuthError("Timed out waiting for frame F_Hauptframe (internalMessages)."),
    ):
        ok, ret_html = cli.delete_messages_on_current_page(["501"], all_on_page_persisted=False)
    assert ok is False
    assert "check_501" in ret_html
    assert cli.last_deleted_server_msg_ids == ()
    assert any("unchanged rows" in w for w in cli.last_message_ui_warnings)

    # Genuine portal redirect timeout still raises SpaceInvasionAuthError
    drv_login = _FakeMessageDriver(page_html)
    cb_l = _FakeWebElement("input", attrs={"name": "check_501", "type": "checkbox", "value": "1"})
    sel_l = _FakeWebElement("select", attrs={"name": "todo"}, options=[("DELETED", "Delete")])
    sub_l = _FakeWebElement(
        "input",
        attrs={"type": "submit", "value": "Proceed"},
        on_click=lambda _el: drv_login.set_main_html('<div class="bitmeup-login"><input name="password"></div>'),
    )
    form_l = _FakeWebElement("form", attrs={"name": "messages"}, children=[cb_l, sel_l, sub_l])
    drv_login.elements = [form_l, cb_l, sel_l, sub_l]
    cli_l = _make_client(drv_login)
    with patch.object(
        cli_l._frames,
        "wait_frame_ready",
        side_effect=SpaceInvasionAuthError("Timed out waiting for frame F_Hauptframe (internalMessages)."),
    ):
        try:
            cli_l.delete_messages_on_current_page(["501"], all_on_page_persisted=False)
            raise AssertionError("Expected SpaceInvasionAuthError on portal redirect")
        except SpaceInvasionAuthError:
            pass

    # Expired deadline right after checkboxes skips pace() and submit click cleanly (zero sleep/RateLimitError)
    now_clock = [100.0]

    def _adv_to_deadline(*_a: object, **_kw: object) -> bool:
        now_clock[0] = 102.0
        return True

    drv_dl = _FakeMessageDriver(page_html)
    cb_d = _FakeWebElement("input", attrs={"name": "check_501", "type": "checkbox", "value": "1"})
    cb_d.click = lambda: (_adv_to_deadline(), cb_d.__dict__.__setitem__("_selected", True))[1]  # type: ignore[method-assign]
    sel_d = _FakeWebElement("select", attrs={"name": "todo"}, options=[("DELETED", "Delete")])
    sub_d = _FakeWebElement("input", attrs={"type": "submit", "value": "Proceed"})
    form_d = _FakeWebElement("form", attrs={"name": "messages"}, children=[cb_d, sel_d, sub_d])
    drv_dl.elements = [form_d, cb_d, sel_d, sub_d]
    pace_calls: list[object] = []
    cli_d = _make_client(drv_dl)
    cli_d._state.pace = lambda **_kw: pace_calls.append(_kw) or 0.0  # type: ignore[method-assign]
    ok_d, _ = cli_d.delete_messages_on_current_page(["501"], deadline_mono=101.0, clock_fn=lambda: now_clock[0])
    assert ok_d is False
    assert pace_calls == []
    assert sub_d.click_count == 0
    assert cli_d.last_deleted_server_msg_ids == ()


def test_open_messages_clicks_live_next_pager_anchor_before_url_fallback() -> None:
    """When already on the matching `internalMessages` folder, `open_messages(..., start=N)` clicks the live pager anchor."""
    from unittest.mock import patch

    drv = _FakeMessageDriver("<html><body><table></table></body></html>")
    drv.current_href = "https://uni.test/indexInternal.es?action=internalMessages&type=fleet&sid=S1"
    decoy_1000 = _FakeWebElement(
        "a",
        text="11",
        attrs={
            "class": "top",
            "href": "indexInternal.es?action=internalMessages&type=fleet&start=1000&limit_friends=&limit_ignore=&sid=S1",
        },
    )
    next_100 = _FakeWebElement(
        "a",
        text="Next »",
        attrs={
            "class": "top",
            "href": "indexInternal.es?action=internalMessages&type=fleet&start=100&limit_friends=&limit_ignore=&sid=S1&sid=S1",
        },
        on_click=lambda _el: (
            setattr(
                drv, "current_href", "https://uni.test/indexInternal.es?action=internalMessages&type=fleet&start=100"
            ),
            drv.set_main_html("<div id='page2'>Fleet page 2</div>"),
        ),
    )
    drv.elements = [decoy_1000, next_100]
    cli = _make_client(drv)

    url_opens: list[str] = []
    with (
        patch.object(cli._frames, "resolve_sid_query", return_value="sid=S1"),
        patch.object(cli._frames, "open_frame_url_with_retry", side_effect=lambda u, **_kw: url_opens.append(u) or ""),
        patch.object(cli._frames, "wait_frame_ready", side_effect=lambda *_a, **_kw: drv.page_source),
    ):
        html = cli.open_messages("fleet", start=100)
        assert "Fleet page 2" in html
        assert next_100.click_count == 1
        assert decoy_1000.click_count == 0
        assert url_opens == []

        # Cold open from another folder falls back cleanly to URL navigation
        drv.current_href = "https://uni.test/indexInternal.es?action=internalHome&sid=S1"
        cli.open_messages("fleet", start=200)
        assert len(url_opens) == 1 and "type=fleet&start=200&sid=S1" in url_opens[0]


def test_batched_messages_ipc_fast_paths_and_read_link_break() -> None:
    """Verify batched page-size select, batched delete prep/verify/ActionChains, frame snapshot, and read_link stop."""
    from unittest.mock import patch

    page_html = (
        '<html><body><form name="messages">'
        '<input type="checkbox" name="checkTop" class="js-msg-all-top" value="1">'
        '<input type="checkbox" id="check" name="check" value="1">'
        '<input type="checkbox" name="check_101" value="1">'
        '<input type="checkbox" name="check_102" value="1">'
        '<select name="todo_top"><option value="DELETED">Delete</option></select>'
        '<input type="submit" name="todoTopGo" value="Proceed">'
        "</form></body></html>"
    )
    cb_top = _FakeWebElement("input", attrs={"type": "checkbox", "name": "checkTop", "class": "js-msg-all-top"})
    cb_bot = _FakeWebElement("input", attrs={"type": "checkbox", "id": "check", "name": "check"})
    cb_101 = _FakeWebElement("input", attrs={"type": "checkbox", "name": "check_101", "value": "1"})
    cb_102 = _FakeWebElement("input", attrs={"type": "checkbox", "name": "check_102", "value": "1"})
    cb_top._on_click = lambda _el: (setattr(cb_101, "_selected", True), setattr(cb_102, "_selected", True)) and None
    cb_bot._on_click = lambda _el: (setattr(cb_101, "_selected", True), setattr(cb_102, "_selected", True)) and None
    sel_top = _FakeWebElement("select", attrs={"name": "todo_top"}, options=[("DELETED", "Delete")])
    opt_del = _FakeOption("DELETED", "Delete", sel_top)

    class _BatchDrv(_FakeMessageDriver):
        def __init__(self) -> None:
            super().__init__(page_html)
            self.select_all_prechecked = False
            self.fallback_el: _FakeWebElement | None = cb_bot
            self.legacy_finds = 0

        def find_elements(self, by: str, value: str) -> list[_FakeWebElement]:
            self.legacy_finds += 1
            return super().find_elements(by, value)

        def execute_script(self, script: str, *args: object) -> object:
            self.scripts.append(script)
            if "document.querySelectorAll('iframe, frame')" in script:
                return [
                    {"name": "F_Navi", "url": "https://uni.test/navi", "len": 0, "html": None, "hit": False},
                    {
                        "name": "F_Hauptframe",
                        "url": self.current_href,
                        "len": len(self.page_source),
                        "html": self.page_source,
                        "hit": True,
                    },
                ]
            if "var std = {'10': 1" in script:
                return {"status": "already", "el": None}
            if "toClickEls" in script:
                all_p = bool(args[1]) if len(args) > 1 else False
                return {
                    "ok": True,
                    "form_el": form,
                    "submit_el": btn_sub,
                    "prefer_top": True,
                    "selects": [
                        {"el": sel_top, "opt_el": opt_del, "value": "DELETED", "exact": True, "already": False}
                    ],
                    "select_all_el": cb_top,
                    "select_all_checked": self.select_all_prechecked,
                    "select_all_fallback_el": self.fallback_el,
                    "first_row_el": cb_101,
                    "row_count": 2,
                    "all_row_ids": ["101", "102"],
                    "already_checked_ids": [],
                    "to_click_els": [] if all_p else [cb_101, cb_102],
                    "to_click_ids": [] if all_p else ["101", "102"],
                }
            if "if (firstEl && firstEl.isConnected" in script:
                return bool(cb_101.is_selected())
            return super().execute_script(script, *args)

    drv = _BatchDrv()
    btn_sub = _FakeWebElement(
        "input",
        attrs={"type": "submit", "name": "todoTopGo", "value": "Proceed"},
        on_click=lambda _el: drv.set_main_html("<html><body><form name='messages'>Empty</form></body></html>"),
    )
    form = _FakeWebElement(
        "form",
        attrs={"name": "messages"},
        children=[cb_top, cb_bot, cb_101, cb_102, sel_top, btn_sub],
    )
    drv.elements = [form, cb_top, cb_bot, cb_101, cb_102, sel_top, btn_sub]
    cli = _make_client(drv)

    # 1) read_page_frames batch + select_messages_page_size already selected + all_on_page_persisted batch
    with (
        patch("backend.session.client._frames_inspect.is_real_selenium_driver", return_value=True),
        patch("backend.session.client._messages_batch_js.is_real_selenium_driver", return_value=True),
        patch("backend.session.client._messages_batch.is_real_selenium_driver", return_value=True),
    ):
        snap = cli.read_page_frames(frame="F_Hauptframe", include_html=True)
        assert snap.selected_frame == "F_Hauptframe" and snap.selected_html == page_html
        assert cli._messages.select_messages_page_size(100) is None
        legacy_before = drv.legacy_finds
        ok_all, _ = cli.delete_messages_on_current_page(["101", "102"], all_on_page_persisted=True)
        assert ok_all is True
        assert cb_top.click_count == 1 and btn_sub.click_count == 1
        assert sel_top.selected_value == "DELETED"
        assert drv.legacy_finds == legacy_before

        # 2) Partial ActionChains batch clicks both checkboxes in 1 ActionChains chain
        drv.set_main_html(page_html)
        cb_101._selected = False
        cb_102._selected = False
        opt_del._selected = False
        sel_top.selected_value = ""
        clicked_actions: list[_FakeWebElement] = []

        class _FakeAC:
            def __init__(self, _drv: object, duration: int = 0) -> None:
                self._items: list[_FakeWebElement] = []

            def click(self, el: _FakeWebElement) -> _FakeAC:
                self._items.append(el)
                return self

            def perform(self) -> None:
                for el in self._items:
                    el.click()
                    clicked_actions.append(el)

        with patch("backend.session.client._messages_batch.ActionChains", _FakeAC):
            ok_part, _ = cli.delete_messages_on_current_page(["101", "102"], all_on_page_persisted=False)
        assert ok_part is True
        assert clicked_actions == [cb_101, cb_102]
        assert cli.last_delete_single_clicks == 2

        # 2b) select_all_checked=True still verifies row checkboxes and aborts if unchecked without fallback
        drv.set_main_html(page_html)
        drv.select_all_prechecked = True
        drv.fallback_el = None
        cb_top._selected = True
        cb_101._selected = False
        cb_102._selected = False
        opt_del._selected = False
        sel_top.selected_value = ""
        cli._state.last_message_ui_warnings = ()
        ok_sa_abort, _ = cli.delete_messages_on_current_page(["101", "102"], all_on_page_persisted=True)
        assert ok_sa_abort is False
        assert btn_sub.click_count == 2
        assert cb_top.click_count == 1 and cb_bot.click_count == 0
        assert cli.last_deleted_server_msg_ids == ()
        assert "messages: select_all did not check row checkboxes" in cli.last_message_ui_warnings

        # 2c) select_all_checked=True with unchecked rows falls back to #check and succeeds once verified
        drv.set_main_html(page_html)
        drv.select_all_prechecked = True
        drv.fallback_el = cb_bot
        cb_top._selected = True
        cb_101._selected = False
        cb_102._selected = False
        opt_del._selected = False
        sel_top.selected_value = ""
        cli._state.last_message_ui_warnings = ()
        ok_sa_fb, _ = cli.delete_messages_on_current_page(["101", "102"], all_on_page_persisted=True)
        assert ok_sa_fb is True
        assert cb_top.click_count == 1 and cb_bot.click_count == 1 and btn_sub.click_count == 3
        assert cli.last_deleted_server_msg_ids == ("101", "102")

    # 3) expand_collapsed stops after read_link navigates F_Hauptframe away from the list
    fleet_two = """
    <html><body><form name="messages"><table>
      <tr><td><input type="checkbox" name="check_702" value="1"></td><td>2026-11-25 10:11:00</td>
          <td>System</td><td><a href="indexInternal.es?action=internalMessages&amp;type=fleet&amp;read=702">Recycling report [02:380:09]</a></td></tr>
      <tr><td><input type="checkbox" name="check_704" value="1"></td><td>2026-11-25 10:12:00</td>
          <td>System</td><td><a href="indexInternal.es?action=internalMessages&amp;type=fleet&amp;read=704">Recycling report [02:380:10]</a></td></tr>
    </table></form></body></html>
    """
    read_702 = "<html><body><div class='nachricht'>Your 4 recyclers harvested 18.000 Pig iron from [02:380:09].</div></body></html>"
    drv_r = _FakeMessageDriver(fleet_two)
    l_702 = _FakeWebElement(
        "a",
        attrs={"href": "indexInternal.es?action=internalMessages&type=fleet&read=702"},
        on_click=lambda _el: drv_r.set_main_html(read_702),
    )
    l_704 = _FakeWebElement("a", attrs={"href": "indexInternal.es?action=internalMessages&type=fleet&read=704"})
    drv_r.elements = [l_702, l_704]
    cli_r = _make_client(drv_r)
    merged = cli_r.expand_collapsed_messages_on_page(folder_type="fleet", max_fetches=4)
    assert merged is not None
    assert l_702.click_count == 1 and l_704.click_count == 0


def _build_inverted_test_page(
    row_specs: Sequence[tuple[str, str]],
    *,
    stuck_names: set[str] | None = None,
    include_select_all: bool = True,
) -> tuple[_FakeMessageDriver, _FakeWebElement | None, dict[str, _FakeWebElement], _FakeWebElement, _FakeWebElement]:
    stuck = stuck_names or set()
    rows_html = "".join(f'<tr><td><input type="checkbox" name="{nm}" value="1"></td></tr>' for nm, _mid in row_specs)
    sa_html = '<input type="checkbox" name="checkTop" class="js-msg-all-top" value="1">' if include_select_all else ""
    html = (
        f'<html><body><form name="messages">{sa_html}'
        '<select name="todo_top"><option value="READ">Mark read</option><option value="DELETED">Delete</option></select>'
        '<input type="submit" name="todoTopGo" value="Proceed">'
        f"<table>{rows_html}</table></form></body></html>"
    )
    drv = _FakeMessageDriver(html)
    row_cbs: dict[str, _FakeWebElement] = {}
    for nm, _mid in row_specs:
        if nm in stuck:
            cb = _FakeWebElement(
                "input",
                attrs={"type": "checkbox", "name": nm, "value": "1"},
                on_click=lambda el: setattr(el, "_selected", True),
            )
        else:
            cb = _FakeWebElement("input", attrs={"type": "checkbox", "name": nm, "value": "1"})
        row_cbs[nm] = cb

    cb_top: _FakeWebElement | None = None
    if include_select_all:

        def _toggle_all(el: _FakeWebElement) -> None:
            el._selected = not el._selected
            for rcb in row_cbs.values():
                rcb._selected = el._selected

        cb_top = _FakeWebElement(
            "input",
            attrs={"type": "checkbox", "name": "checkTop", "class": "js-msg-all-top", "value": "1"},
            on_click=_toggle_all,
        )

    sel_top = _FakeWebElement(
        "select", attrs={"name": "todo_top"}, options=[("READ", "Mark read"), ("DELETED", "Delete")]
    )
    submitted_checked: list[list[str]] = []

    def _on_submit(_el: _FakeWebElement) -> None:
        checked_names = [nm for nm, rcb in row_cbs.items() if rcb.is_selected()]
        submitted_checked.append(checked_names)
        rem_html = "".join(
            f'<tr><td><input type="checkbox" name="{nm}" value="1"></td></tr>'
            for nm, _mid in row_specs
            if nm not in checked_names
        )
        drv.set_main_html(f'<html><body><form name="messages"><table>{rem_html}</table></form></body></html>')

    btn_top = _FakeWebElement(
        "input", attrs={"type": "submit", "name": "todoTopGo", "value": "Proceed"}, on_click=_on_submit
    )
    children = ([cb_top] if cb_top is not None else []) + [sel_top, btn_top, *row_cbs.values()]
    form = _FakeWebElement("form", attrs={"name": "messages"}, children=children)
    drv.elements = [form, *children]
    drv.submitted_checked = submitted_checked  # type: ignore[attr-defined]
    return drv, cb_top, row_cbs, sel_top, btn_top


def test_inverted_select_all_legacy_95_of_100_fail_closed_fallback_and_missing_id() -> None:
    """Inverted select-all deletes 95/100 in 1+5 clicks, fail-closed aborts on stuck row, falls back cleanly, and keeps missing-ID rows."""
    # 1) 100-row page: 95 persisted + 5 unstored -> inverted select-all (1 + 5 clicks), leaves 5 unstored untouched
    specs_100 = [(f"check_{5000 + i}", str(5000 + i)) for i in range(100)]
    persisted_95 = [str(5000 + i) for i in range(95)]
    unstored_5 = [str(5000 + i) for i in range(95, 100)]
    drv, cb_top, row_cbs, sel_top, btn_top = _build_inverted_test_page(specs_100)
    assert cb_top is not None
    cli = _make_client(drv)
    ok, post_html = cli.delete_messages_on_current_page(persisted_95, all_on_page_persisted=False)
    assert ok is True
    assert cb_top.click_count == 1
    assert btn_top.click_count == 1
    assert sel_top.selected_value == "DELETED"
    assert cli.last_delete_single_clicks == 5
    assert set(cli.last_deleted_server_msg_ids) == set(persisted_95)
    assert all(row_cbs[f"check_{mid}"].click_count == 0 for mid in persisted_95)
    assert all(row_cbs[f"check_{mid}"].click_count == 1 for mid in unstored_5)
    assert drv.submitted_checked == [[f"check_{mid}" for mid in persisted_95]]  # type: ignore[attr-defined]
    assert all(f"check_{mid}" in post_html for mid in unstored_5)
    assert all(f"check_{mid}" not in post_html for mid in persisted_95)

    # 2) Fail-closed abort: if an unstored row refuses to uncheck, NEVER submit Proceed and delete 0
    drv_ab, cb_top_ab, _cbs_ab, sel_ab, btn_ab = _build_inverted_test_page(specs_100, stuck_names={"check_5097"})
    assert cb_top_ab is not None
    cli_ab = _make_client(drv_ab)
    ok_ab, _ = cli_ab.delete_messages_on_current_page(persisted_95, all_on_page_persisted=False)
    assert ok_ab is False
    assert btn_ab.click_count == 0
    assert sel_ab.selected_value != "DELETED"
    assert cli_ab.last_deleted_server_msg_ids == ()
    assert cb_top_ab.is_selected() is False
    assert any("inverted select_all aborted" in w for w in cli_ab.last_message_ui_warnings)

    # 3a) Fallback to direct [:click_cap] when len(keep_ids) > click_cap (70 persisted + 30 unstored, cap=20)
    persisted_70 = [str(5000 + i) for i in range(70)]
    drv_fb1, cb_top_fb1, cbs_fb1, _sel1, btn_fb1 = _build_inverted_test_page(specs_100)
    assert cb_top_fb1 is not None
    cli_fb1 = _make_client(drv_fb1)
    ok_fb1, _ = cli_fb1.delete_messages_on_current_page(
        persisted_70, all_on_page_persisted=False, max_checkbox_clicks=20
    )
    assert ok_fb1 is True
    assert cb_top_fb1.click_count == 0
    assert btn_fb1.click_count == 1
    assert cli_fb1.last_delete_single_clicks == 20
    assert len(cli_fb1.last_deleted_server_msg_ids) == 20
    assert all(cbs_fb1[f"check_{5000 + i}"].click_count == 0 for i in range(70, 100))

    # 3b) Fallback to direct [:click_cap] when persisted_on_page <= click_cap (20 persisted + 5 unstored, cap=20)
    specs_25 = [(f"check_{6000 + i}", str(6000 + i)) for i in range(25)]
    persisted_20 = [str(6000 + i) for i in range(20)]
    drv_fb2, cb_top_fb2, _cbs_fb2, _sel2, btn_fb2 = _build_inverted_test_page(specs_25)
    assert cb_top_fb2 is not None
    cli_fb2 = _make_client(drv_fb2)
    ok_fb2, _ = cli_fb2.delete_messages_on_current_page(
        persisted_20, all_on_page_persisted=False, max_checkbox_clicks=20
    )
    assert ok_fb2 is True
    assert cb_top_fb2.click_count == 0
    assert btn_fb2.click_count == 1
    assert cli_fb2.last_delete_single_clicks == 20
    assert set(cli_fb2.last_deleted_server_msg_ids) == set(persisted_20)

    # 4) Missing-ID row is ALWAYS treated as unstored (`keep`) and NEVER deleted (both normal and stuck fail-closed)
    specs_missing = [(f"check_{7000 + i}", str(7000 + i)) for i in range(96)] + [
        ("check_7096", "7096"),
        ("check_7097", "7097"),
        ("check_7098", "7098"),
        ("check_misc", ""),
    ]
    persisted_96 = [str(7000 + i) for i in range(96)]
    drv_m, cb_top_m, cbs_m, _sel_m, btn_m = _build_inverted_test_page(specs_missing)
    assert cb_top_m is not None
    cli_m = _make_client(drv_m)
    ok_m, post_m = cli_m.delete_messages_on_current_page(persisted_96, all_on_page_persisted=False)
    assert ok_m is True
    assert cb_top_m.click_count == 1
    assert btn_m.click_count == 1
    assert cli_m.last_delete_single_clicks == 4
    assert cbs_m["check_misc"].click_count == 1
    assert cbs_m["check_misc"].is_selected() is False
    assert "check_misc" in post_m
    assert set(cli_m.last_deleted_server_msg_ids) == set(persisted_96)

    drv_ms, cb_top_ms, _cbs_ms, _sel_ms, btn_ms = _build_inverted_test_page(specs_missing, stuck_names={"check_misc"})
    assert cb_top_ms is not None
    cli_ms = _make_client(drv_ms)
    ok_ms, _ = cli_ms.delete_messages_on_current_page(persisted_96, all_on_page_persisted=False)
    assert ok_ms is False
    assert btn_ms.click_count == 0
    assert cli_ms.last_deleted_server_msg_ids == ()


def test_inverted_select_all_batched_action_chains_and_fail_closed_verify() -> None:
    """Real-driver batched path uses inverted select-all + ActionChains unchecks + mandatory fail-closed JS verify."""
    from unittest.mock import patch

    specs = [(f"check_{8000 + i}", str(8000 + i)) for i in range(95)] + [
        ("check_8095", "8095"),
        ("check_8096", "8096"),
        ("check_8097", "8097"),
        ("check_8098", "8098"),
        ("check_misc", ""),
    ]
    persisted_95 = [str(8000 + i) for i in range(95)]
    keep_names = {"check_8095", "check_8096", "check_8097", "check_8098", "check_misc"}
    base_drv, cb_top, row_cbs, sel_top, btn_top = _build_inverted_test_page(specs)
    assert cb_top is not None
    opt_del = _FakeOption("DELETED", "Delete", sel_top)
    form = base_drv.elements[0]
    first_row = row_cbs["check_8000"]

    class _InvBatchDrv(_FakeMessageDriver):
        def __init__(self, *, stuck_name: str | None = None) -> None:
            super().__init__(base_drv.page_source)
            self.elements = list(base_drv.elements)
            self.stuck_name = stuck_name

        def execute_script(self, script: str, *args: object) -> object:
            self.scripts.append(script)
            if "keep_els: keepEls" in script:
                tset = {str(x) for x in (args[0] if args and isinstance(args[0], list) else ())}
                max_c = int(args[2]) if len(args) > 2 else 20  # type: ignore[arg-type]
                keep_els, keep_ids, to_click_els, to_click_ids = [], [], [], []
                persisted_cnt = 0
                for nm, mid in specs:
                    cb = row_cbs[nm]
                    if not mid or mid not in tset:
                        keep_els.append(cb)
                        keep_ids.append(mid)
                    else:
                        persisted_cnt += 1
                        if len(to_click_els) < max_c:
                            to_click_els.append(cb)
                            to_click_ids.append(mid)
                return {
                    "ok": True,
                    "form_el": form,
                    "submit_el": btn_top,
                    "prefer_top": True,
                    "selects": [
                        {"el": sel_top, "opt_el": opt_del, "value": "DELETED", "exact": True, "already": False}
                    ],
                    "select_all_el": cb_top,
                    "select_all_checked": cb_top.is_selected(),
                    "select_all_fallback_el": None,
                    "first_row_el": first_row,
                    "row_count": len(specs),
                    "all_row_ids": [mid for _, mid in specs if mid],
                    "already_checked_ids": [],
                    "to_click_els": to_click_els,
                    "to_click_ids": to_click_ids,
                    "keep_els": keep_els,
                    "keep_ids": keep_ids,
                    "persisted_on_page": persisted_cnt,
                }
            if "unsafe_els: unsafeEls" in script:
                tset = {str(x) for x in (args[1] if len(args) > 1 and isinstance(args[1], list) else ())}
                checked_ids, unsafe_els, unsafe_ids = [], [], []
                for nm, mid in specs:
                    cb = row_cbs[nm]
                    if not cb.is_selected():
                        continue
                    if not mid or mid not in tset:
                        unsafe_els.append(cb)
                        unsafe_ids.append(mid)
                    else:
                        checked_ids.append(mid)
                return {"ok": True, "checked_ids": checked_ids, "unsafe_els": unsafe_els, "unsafe_ids": unsafe_ids}
            if "if (firstEl && firstEl.isConnected" in script:
                return bool(first_row.is_selected())
            return super().execute_script(script, *args)

    clicked_chains: list[list[_FakeWebElement]] = []

    class _FakeAC:
        def __init__(self, _drv: object, duration: int = 0) -> None:
            self._items: list[_FakeWebElement] = []

        def click(self, el: _FakeWebElement) -> _FakeAC:
            self._items.append(el)
            return self

        def perform(self) -> None:
            clicked_chains.append(list(self._items))
            for el in self._items:
                el.click()

    drv_ok = _InvBatchDrv()
    btn_top._on_click = lambda _el: drv_ok.set_main_html(
        '<html><body><form name="messages"><table>'
        + "".join(
            f'<tr><td><input type="checkbox" name="{nm}" value="1"></td></tr>'
            for nm, _m in specs
            if not row_cbs[nm].is_selected()
        )
        + "</table></form></body></html>"
    )
    cli_ok = _make_client(drv_ok)
    with (
        patch("backend.session.client._messages_batch.is_real_selenium_driver", return_value=True),
        patch("backend.session.client._messages_batch.ActionChains", _FakeAC),
    ):
        ok, post_html = cli_ok.delete_messages_on_current_page(persisted_95, all_on_page_persisted=False)
    assert ok is True
    assert cb_top.click_count == 1
    assert btn_top.click_count == 1
    assert len(clicked_chains) == 1 and len(clicked_chains[0]) == 5
    assert cli_ok.last_delete_single_clicks == 5
    assert set(cli_ok.last_deleted_server_msg_ids) == set(persisted_95)
    assert all(not row_cbs[nm].is_selected() for nm in keep_names)
    assert all(nm in post_html for nm in keep_names)

    # Now make `check_8097` refuse to uncheck -> mandatory fail-closed JS verification aborts before submit!
    for cb in row_cbs.values():
        cb._selected = False
    cb_top._selected = False
    row_cbs["check_8097"]._on_click = lambda el: setattr(el, "_selected", True)
    drv_fail = _InvBatchDrv()
    cli_fail = _make_client(drv_fail)
    with (
        patch("backend.session.client._messages_batch.is_real_selenium_driver", return_value=True),
        patch("backend.session.client._messages_batch.ActionChains", _FakeAC),
    ):
        ok_f, _ = cli_fail.delete_messages_on_current_page(persisted_95, all_on_page_persisted=False)
    assert ok_f is False
    assert btn_top.click_count == 1  # unchanged — NEVER submitted!
    assert cli_fail.last_deleted_server_msg_ids == ()
    assert cb_top.is_selected() is False
    assert any("inverted select_all aborted" in w for w in cli_fail.last_message_ui_warnings)
