"""Core security & secret-redaction invariants.

Tagged ``@pytest.mark.invariants``. Ensures ``redact_sensitive`` scrubs transient
``sid=<token>`` values across URLs, headers, nested containers, and exceptions.
"""

from __future__ import annotations

import ast
from pathlib import Path
import unittest

import pytest

from backend.core.config import StrategyConfig
from backend.core.model import EnergyBalance, GameState, PlanetState, ResearchOffer, Resources
from backend.core.redaction import redact_sensitive
from backend.planner.urplasma_research import (
    URPLASMA_EXTRACTION_ID,
    plan_balanced_lab_research,
    plan_urplasma_research_action,
)
from backend.runtime.bridge import MENU_ACTION_DENYLIST

_REPO_ROOT = Path(__file__).resolve().parents[2]
_DISALLOWED_SHOP_DIRS = (
    "backend/planner",
    "backend/session/exec_ops",
    "backend/session/executor",
    "backend/runtime/commander",
)

pytestmark = pytest.mark.invariants


@pytest.mark.invariants
class TestSecurityInvariants(unittest.TestCase):
    """``redact_sensitive`` must scrub ``sid=<token>`` across all log/error surfaces."""

    def test_redact_sensitive_scrubs_sid_in_urls_and_headers(self) -> None:
        url_cases = [
            (
                "https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalHome&sid=SECRET_SID_9911&p=1",
                "SECRET_SID_9911",
            ),
            ("https://spaceinvasion.bitmeup.com/indexGame.es?SID=UPPER_SID_7722", "UPPER_SID_7722"),
            ("https://spaceinvasion.bitmeup.com/indexInternal.es?next=foo%3Fsid%3DENC_SID_4433%26ok=1", "ENC_SID_4433"),
            ("Cookie: sid=COOKIE_SID_5544; theme=dark", "COOKIE_SID_5544"),
            ("Authorization: Bearer BEARER_SECRET_6655", "BEARER_SECRET_6655"),
        ]
        for raw, secret in url_cases:
            cleaned = redact_sensitive(raw)
            self.assertNotIn(secret, cleaned, f"Secret {secret!r} leaked in redacted text: {cleaned!r}")
            self.assertIn("REDACTED", cleaned)

        # Preserve benign non-secret lookalike tokens.
        self.assertEqual(redact_sensitive("has_sid=false&bsid=123"), "has_sid=false&bsid=123")

    def test_redact_sensitive_scrubs_nested_dicts_sequences_bytes_and_paths(self) -> None:
        cyclic: dict[str, object] = {
            "url": "https://spaceinvasion.bitmeup.com/indexGame.es?sid=NESTED_SID_111",
            "headers": {
                "Cookie": "sid=HDR_SID_222; lang=en",
                "X-Trace": "ok",
            },
            "sid": "DIRECT_SID_333",
            "items": [
                ("https://example.com/?sid=TUPLE_SID_444", b"raw?sid=BYTES_SID_555"),
                Path("/tmp/req?sid=PATH_SID_666.html"),
            ],
            "sid=KEY_SID_777": "value",
        }
        cyclic["self"] = cyclic

        cleaned = redact_sensitive(cyclic)
        serialized = repr(cleaned)
        for leaked in (
            "NESTED_SID_111",
            "HDR_SID_222",
            "DIRECT_SID_333",
            "TUPLE_SID_444",
            "BYTES_SID_555",
            "PATH_SID_666",
            "KEY_SID_777",
        ):
            self.assertNotIn(leaked, serialized, f"Secret {leaked!r} leaked in nested redaction: {serialized}")
        self.assertEqual(cleaned["sid"], "REDACTED")
        self.assertEqual(cleaned["self"], "[Cycle]")
        self.assertEqual(cleaned["headers"]["X-Trace"], "ok")

    def test_redact_sensitive_scrubs_exception_messages(self) -> None:
        exc = RuntimeError(
            "Navigation failed at https://spaceinvasion.bitmeup.com/indexInternal.es?action=internalBuildings&sid=EXC_SID_8899"
        )
        cleaned = redact_sensitive(exc)
        self.assertNotIn("EXC_SID_8899", cleaned)
        self.assertIn("sid=REDACTED", cleaned)

    def test_shop_read_is_operator_only_and_denylist_stays_intact(self) -> None:
        self.assertIn("shop", MENU_ACTION_DENYLIST)
        self.assertIn("urplasma", MENU_ACTION_DENYLIST)

        offenders: list[str] = []
        for rel_dir in _DISALLOWED_SHOP_DIRS:
            root = _REPO_ROOT / rel_dir
            for path in sorted(root.rglob("*.py")):
                text = path.read_text(encoding="utf-8")
                if "shop_inspect" in text or "internalShop" in text:
                    offenders.append(str(path.relative_to(_REPO_ROOT)))
        self.assertEqual(offenders, [], f"Automated path references shop_inspect/internalShop: {offenders}")

    def test_missions_read_is_operator_only_no_automated_references(self) -> None:
        forbidden = (
            "missions_inspect",
            "uni-tab-missions",
            "internalPionier",
            "_universe_missions",
            "_exec_missions",
            "MISSIONS_INSPECT_CARD",
            "_missions_card",
            "_missions_cleanup",
            "bmu-q-strip-w",
        )
        offenders: list[str] = []
        for rel_dir in _DISALLOWED_SHOP_DIRS:
            root = _REPO_ROOT / rel_dir
            for path in sorted(root.rglob("*.py")):
                text = path.read_text(encoding="utf-8")
                if any(tok in text for tok in forbidden):
                    offenders.append(str(path.relative_to(_REPO_ROOT)))
        self.assertEqual(offenders, [], f"Automated path references missions_inspect/missions tab: {offenders}")

    def test_inventory_read_is_operator_only_no_automated_references(self) -> None:
        forbidden = (
            "inventory_inspect",
            "inventory_activate",
            "setting-multi",
            "_inventory_inspect",
            "_inventory_activate",
            "_exec_inventory",
            "_exec_inventory_activate",
            "INVENTORY_INSPECT",
            "INVENTORY_ACTIVATE",
            "enableProd",
            "enableAlienBonus",
        )
        offenders: list[str] = []
        for rel_dir in _DISALLOWED_SHOP_DIRS:
            root = _REPO_ROOT / rel_dir
            for path in sorted(root.rglob("*.py")):
                text = path.read_text(encoding="utf-8")
                if any(tok in text for tok in forbidden):
                    offenders.append(str(path.relative_to(_REPO_ROOT)))
        self.assertEqual(offenders, [], f"Automated path references inventory_inspect/Bonus Inventory: {offenders}")

    def test_never_spend_urplasma_static_and_behavioral_invariant(self) -> None:
        """Planner, executor, and commander modules never open internalShop or spend Urplasma."""
        repo_root = Path(__file__).resolve().parents[2]
        forbidden_tokens = (
            "internalShop",
            "shop_inspect",
            "shop_claim_free",
            "blackfriday",
            "expShopBuy",
            "buy_urplasma",
            "spend_urplasma",
        )
        for sub in (
            repo_root / "backend" / "planner",
            repo_root / "backend" / "session" / "exec_ops",
            repo_root / "backend" / "session" / "executor",
            repo_root / "backend" / "runtime" / "commander",
        ):
            for py_path in sorted(sub.rglob("*.py")):
                text = py_path.read_text(encoding="utf-8")
                tree = ast.parse(text)
                literals = [
                    node.value
                    for node in ast.walk(tree)
                    if isinstance(node, ast.Constant) and isinstance(node.value, str)
                ]
                for lit in literals:
                    for tok in forbidden_tokens:
                        self.assertNotIn(
                            tok.lower(),
                            lit.lower(),
                            f"Forbidden Urplasma/shop literal {lit!r} found in {py_path.relative_to(repo_root)}",
                        )
        deny_lower = {k.lower() for k in MENU_ACTION_DENYLIST}
        self.assertIn("shop", deny_lower)
        self.assertIn("urplasma", deny_lower)

        planet = PlanetState(
            planet_id=100,
            name="Hub",
            coords="02:380:12",
            planet_type="normal",
            temperature=20,
            fields_used=50,
            fields_max=250,
            resources=Resources(10_000_000, 10_000_000, 10_000_000, 10_000_000),
            storage=Resources(50_000_000, 50_000_000, 50_000_000, 50_000_000),
            energy=EnergyBalance(500, 200),
            buildings={"b8": 12},
        )
        offer = ResearchOffer(
            research_id=URPLASMA_EXTRACTION_ID,
            research_key="r16",
            name="Urplasma-extraction",
            current_level=3,
            target_level=4,
            cost=Resources(),
            can_research=True,
            status_text="Available",
            research_href="indexInternal.es?action=internalResearch&research=16",
        )
        st = GameState(
            universe_id=31,
            user_id=1,
            nickname="Op",
            active_planet_id=100,
            planets=(planet,),
            researches={"r2": 10, "r4": 8, "r6": 10, "r13": 10, "r14": 6, "r15": 2, "r16": 3},
            research_offers=(offer,),
            timestamp=0.0,
        )
        cfg = StrategyConfig(research_urplasma_lab_share=1.0, max_planets=1, allow_colonize=False)
        act_direct = plan_urplasma_research_action(st, cfg)
        act_bal, _meta = plan_balanced_lab_research(st, cfg)
        for act in (act_direct, act_bal):
            assert act is not None
            self.assertEqual(act.kind, "RESEARCH")
            self.assertEqual(act.target_id, URPLASMA_EXTRACTION_ID)
            self.assertTrue(act.cost.is_zero())
            self.assertTrue(act.missing.is_zero())
            self.assertNotIn("shop", str(act.action_href or "").lower())
