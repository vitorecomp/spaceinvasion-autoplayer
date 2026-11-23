"""Unit tests for the pure Space Pass (`internalSpacePass`) HTML parser."""

from __future__ import annotations

from backend.parsing.space_pass import (
    SpacePassData,
    is_forbidden_space_pass_control,
    parse_space_pass,
    parse_space_pass_with_blocks,
)

HAND_MADE_SPACE_PASS_HTML: str = """
<html>
<body>
  <div class="bp-header">
    <div>runtime: <span id="counter-spacepass">10:15:42:58</span></div>
    <script>window.SI_TPL = { spacePass: { passLeft: 920578 } };</script>
    <a href="indexInternal.es?action=internalSpacePass&amp;getPass=1&amp;sid=secret123">buy for 500</a>
  </div>

  <!-- Task 0: incomplete, booster + VIP controls only -->
  <div class="task-card" onmouseover="handleBoostOver(1)">
    <div>All Time</div>
    <div>Spacia-Raid<span>Attack 100 times Spacia</span></div>
    <div>93 / 100</div>
    <div class="booster" id="booster-1">
      <div class="booster2">
        <a href="indexInternal.es?action=internalSpacePass&amp;boost=1&amp;sid=secret123"
           onclick="boostTask(1, 'sid=secret123')">35</a>
      </div>
    </div>
    <div>
      <div>Free</div>
      <div>
        <div>200x Transmitter free-spins</div>
        <div>10x Spice-Bonus (24h)</div>
      </div>
    </div>
    <div>
      <div>VIP Pass</div>
      <div>
        <div>25x Multi-Production (24h)</div>
        <div><a href="indexInternal.es?action=internalSpacePass&amp;getReward=1&amp;v=1&amp;sid=secret123">Claim</a></div>
      </div>
    </div>
  </div>

  <!-- Task 1: completed, invented free claim link + VIP claim link + booster -->
  <div class="task-card" onmouseover="handleBoostOver(2)">
    <div>Weekly</div>
    <div>Rubblefields<span>Recycle 100 rubblefields</span></div>
    <div>100 / 100</div>
    <div class="booster" id="booster-2">
      <div class="booster2">
        <button type="button" onclick="openBoostModal(2)">600</button>
      </div>
    </div>
    <div>
      <div>Free</div>
      <div>
        <div>15x Research Assistant (24h)</div>
        <div>
          <a href="indexInternal.es?action=internalSpacePass&amp;getReward=2&amp;v=0&amp;sid=secret123"
             onclick="collectBattlePassReward(2, 0)">Collect reward</a>
        </div>
      </div>
    </div>
    <div>
      <div>VIP Pass</div>
      <div>
        <div>50x Merchant Assistant (24h)</div>
        <div><button type="button" onclick="collectBattlePassReward(2, 1)">Collect VIP</button></div>
      </div>
    </div>
  </div>

  <!-- Task 2: blank &nbsp; title falls back to period ("wave boss") + already collected hint -->
  <div class="task-card" onmouseover="handleBoostOver(3)">
    <div>wave boss</div>
    <div>&nbsp;<span>Attack 20 times an alien boss</span></div>
    <div>20 / 20</div>
    <div class="booster" id="booster-3">
      <div class="booster2">
        <a href="indexInternal.es?action=internalSpacePass&amp;shop=1">500</a>
      </div>
    </div>
    <div>
      <div>Free</div>
      <div>
        <div>1.000x Battle Cruisers</div>
        <div>Collected</div>
      </div>
    </div>
    <div>
      <div>VIP Pass</div>
      <div>
        <div>2.000x Interceptors</div>
      </div>
    </div>
  </div>
</body>
</html>
"""


def test_parse_space_pass_hand_made_fixture() -> None:
    parsed, blocks, doc_indices = parse_space_pass_with_blocks(HAND_MADE_SPACE_PASS_HTML)
    assert isinstance(parsed, SpacePassData)
    assert parsed.runtime_text == "10:15:42:58"
    assert parsed.runtime_seconds == 10 * 86400 + 15 * 3600 + 42 * 60 + 58
    assert len(parsed.tasks) == 3
    assert len(blocks) == 3
    assert len(doc_indices) == 3

    # Task 0: booster + VIP only; SID redacted everywhere.
    t0 = parsed.tasks[0]
    assert t0.period == "All Time"
    assert t0.name == "Spacia-Raid"
    assert t0.description == "Attack 100 times Spacia"
    assert (t0.done, t0.goal) == (93, 100)
    assert t0.booster_urplasma_price == 35
    assert t0.free_rewards == ("200x Transmitter free-spins", "10x Spice-Bonus (24h)")
    assert t0.vip_rewards == ("25x Multi-Production (24h)",)
    assert t0.free_collected_hint is False
    assert len(t0.controls) == 2
    assert t0.controls[0].row == "booster"
    assert t0.controls[0].forbidden is True
    assert "secret123" not in (t0.controls[0].href or "")
    assert "secret123" not in (t0.controls[0].onclick or "")
    assert "sid=REDACTED" in (t0.controls[0].href or "")
    assert t0.controls[1].row == "vip"
    assert t0.controls[1].forbidden is True
    assert "secret123" not in (t0.controls[1].href or "")

    # Task 1: single allowed free control + forbidden booster and VIP controls.
    t1 = parsed.tasks[1]
    assert t1.period == "Weekly"
    assert t1.name == "Rubblefields"
    assert (t1.done, t1.goal) == (100, 100)
    assert t1.booster_urplasma_price == 600
    assert t1.free_rewards == ("15x Research Assistant (24h)",)
    assert t1.vip_rewards == ("50x Merchant Assistant (24h)",)
    free_allowed = [c for c in t1.controls if c.row == "free" and not c.forbidden]
    assert len(free_allowed) == 1
    assert free_allowed[0].text == "Collect reward"
    assert "getReward=2" in (free_allowed[0].href or "")
    assert "secret123" not in (free_allowed[0].href or "")
    assert all(c.forbidden for c in t1.controls if c.row != "free")

    # Task 2: blank &nbsp; title falls back to period ("wave boss") and detects Collected marker.
    t2 = parsed.tasks[2]
    assert t2.period == "wave boss"
    assert t2.name == "wave boss"
    assert t2.description == "Attack 20 times an alien boss"
    assert (t2.done, t2.goal) == (20, 20)
    assert t2.booster_urplasma_price == 500
    assert t2.free_rewards == ("1.000x Battle Cruisers",)
    assert t2.free_collected_hint is True


def test_parse_space_pass_pass_left_fallback_and_missing_page() -> None:
    assert parse_space_pass("") is None
    assert parse_space_pass("<html><body><div>Command central</div></body></html>") is None

    fallback_html = """
    <html><body>
      <script>SI_TPL.spacePass = { passLeft: 12345 };</script>
      <div class="card">
        <div>Daily</div>
        <div>Scan<span>Scan 5 sectors</span></div>
        <div>5 / 5</div>
        <div><div>Free</div><div><div>10x Spice</div></div></div>
        <div><div>VIP Pass</div><div><div>20x Spice</div></div></div>
      </div>
    </body></html>
    """
    parsed = parse_space_pass(fallback_html)
    assert parsed is not None
    assert parsed.runtime_text is None
    assert parsed.runtime_seconds == 12345
    assert len(parsed.tasks) == 1
    assert parsed.tasks[0].name == "Scan"


def test_parse_space_pass_never_raises_on_malformed_html() -> None:
    for odd in (
        "<<<not html>>>",
        '<div onmouseover="handleBoostOver(1)"><div>Free</div><div>VIP Pass</div><a href="::">x',
        "runtime: 99999999999999999999:99:99:99",
    ):
        res = parse_space_pass(odd)
        assert res is None or isinstance(res, SpacePassData)


def test_is_forbidden_space_pass_control_rules() -> None:
    assert is_forbidden_space_pass_control(row="free", text="Collect", href="?getReward=1", onclick=None) is False
    assert is_forbidden_space_pass_control(row="vip", text="Collect", href="?getReward=1", onclick=None) is True
    assert is_forbidden_space_pass_control(row="booster", text="35", href=None, onclick="x()") is True
    for term in ("Urplasma", "VIP", "buy", "Boost", "SHOP"):
        assert (
            is_forbidden_space_pass_control(row="free", text=f"Click {term}", href="?getReward=1", onclick=None) is True
        )
        assert is_forbidden_space_pass_control(row="free", text="Collect", href=f"?x={term}", onclick=None) is True
        assert is_forbidden_space_pass_control(row="free", text="Collect", href=None, onclick=f"do_{term}()") is True
