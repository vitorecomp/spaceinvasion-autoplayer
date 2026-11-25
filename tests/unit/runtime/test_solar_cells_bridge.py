"""Runtime bridge and config validation tests for orbital Solar cells (``s9``)."""

from __future__ import annotations

from types import SimpleNamespace
import unittest
from unittest import mock

from backend.core.config import StrategyConfig, strategy_config_from_dict
from backend.core.model import EnergyBalance, GameState, PlanetState, Resources
from backend.runtime.bridge._helpers_validation import validate_config_patch
from backend.runtime.bridge._planner_jobs_ai_runner import bootstrap_config_optimizer_for_ai, resolve_ai_job_params
from backend.runtime.bridge._planner_jobs_co_runner import prepare_config_opt_params
from backend.runtime.bridge._planner_jobs_telemetry import detect_drift_reason


def _sample_state(*, pid: int = 1, active: bool = True) -> GameState:
    p1 = PlanetState(
        planet_id=pid,
        name="Home",
        coords="1:1:1",
        planet_type="normal",
        temperature=0,
        fields_used=40,
        fields_max=220,
        resources=Resources(500_000, 500_000, 500_000, 500_000),
        storage=Resources(5_000_000, 5_000_000, 5_000_000, 5_000_000),
        energy=EnergyBalance(produced=500, used=400),
        buildings={"b1": 10, "b2": 6, "b3": 8, "b4": 8, "b5": 8, "b8": 5, "b9": 1, "b11": 4},
    )
    return GameState(
        universe_id=1,
        user_id=100,
        nickname="Tester",
        timestamp=1_700_000_000.0,
        planets=(p1,),
        active_planet_id=pid if active else None,
        researches={"r2": 2},
    )


class SolarBridgeConfigTests(unittest.TestCase):
    def test_validation_co_and_ai_param_sync(self) -> None:
        raw_patch = {
            "solar_cells_mode": "trial",
            "solar_cells_trial_planet_id": 42,
            "solar_vs_fusion_cost_ratio": 0.4,
            "solar_cells_max_per_planet": 750,
        }
        validate_config_patch(raw_patch)
        cfg_parsed = strategy_config_from_dict(raw_patch)
        self.assertEqual(cfg_parsed.solar_cells_mode, "trial")
        self.assertEqual(cfg_parsed.solar_cells_trial_planet_id, 42)
        self.assertAlmostEqual(float(cfg_parsed.solar_vs_fusion_cost_ratio), 0.4, places=6)
        self.assertEqual(cfg_parsed.solar_cells_max_per_planet, 750)

        with self.assertRaises(ValueError):
            validate_config_patch({"solar_cells_mode": "invalid_mode"})
        with self.assertRaises(ValueError):
            validate_config_patch({"solar_vs_fusion_cost_ratio": -0.1})

        # prepare_config_opt_params strips solar keys when off and syncs live cfg when enabled.
        cfg_on = StrategyConfig(
            solar_cells_mode="trial",
            solar_cells_trial_planet_id=7,
            solar_vs_fusion_cost_ratio=0.35,
            solar_cells_max_per_planet=450,
        )
        co_p, _, _ = prepare_config_opt_params(None, {}, {}, {}, cfg_on, None)
        self.assertEqual(co_p["solar_cells_mode"], "trial")
        self.assertEqual(co_p["solar_cells_trial_planet_id"], 7)

        cfg_off = StrategyConfig(solar_cells_mode="off", solar_cells_trial_planet_id=7)
        co_off, _, _ = prepare_config_opt_params(
            {"params": {"solar_cells_mode": "trial", "solar_cells_trial_planet_id": 7}},
            {},
            {},
            {},
            cfg_off,
            None,
        )
        self.assertNotIn("solar_cells_mode", co_off)
        self.assertNotIn("solar_cells_trial_planet_id", co_off)

        # resolve_ai_job_params mirrors live cfg onto AI base params and strips when off.
        active_co = {"run_id": 1, "result": {"schema_version": 1, "planets": [{"planet_id": 1}]}}
        _, _, ai_on, _ = resolve_ai_job_params(
            active_co,
            None,
            params=None,
            auto_run_config_if_missing=False,
            override_config_run_id=None,
            override_config_result=None,
            cfg=cfg_on,
        )
        self.assertEqual(ai_on["solar_cells_mode"], "trial")
        self.assertEqual(ai_on["solar_cells_trial_planet_id"], 7)

        _, _, ai_off, _ = resolve_ai_job_params(
            active_co,
            {"params": {"solar_cells_mode": "trial", "solar_cells_trial_planet_id": 7}},
            params=None,
            auto_run_config_if_missing=False,
            override_config_run_id=None,
            override_config_result=None,
            cfg=cfg_off,
        )
        self.assertNotIn("solar_cells_mode", ai_off)

    def test_bootstrap_co_and_drift_detection(self) -> None:
        state = _sample_state()
        cfg = StrategyConfig(
            solar_cells_mode="trial",
            solar_cells_trial_planet_id=1,
            solar_vs_fusion_cost_ratio=0.5,
            solar_cells_max_per_planet=300,
        )
        captured: dict[str, object] = {}

        def _fake_run_co(*_args: object, params: dict[str, object], **_kwargs: object) -> dict[str, object]:
            captured.update(params)
            return {"schema_version": 1, "planets": [], "meta_parameters": {}}

        fake_ctx = SimpleNamespace(strategy_config=cfg, db=None, universe_status={}, colony_refusal_state={})
        with (
            mock.patch(
                "backend.runtime.bridge._planner_jobs_ai_runner.co_mod.run_config_optimizer", side_effect=_fake_run_co
            ),
            mock.patch(
                "backend.runtime.bridge._planner_jobs_ai_runner.persist_config_optimizer_result", return_value=9
            ),
        ):
            run_id, _ = bootstrap_config_optimizer_for_ai(
                fake_ctx,  # type: ignore[arg-type]
                state,
                uni_max={},
                reserved_floors={},
                custom_names={},
                cfg=cfg,
                base_params={},
            )
        self.assertEqual(run_id, 9)
        self.assertEqual(captured["solar_cells_mode"], "trial")
        self.assertEqual(captured["solar_cells_max_per_planet"], 300)

        active_res = {
            "meta_parameters": {
                "target_config_colonies_allocated": 1,
                "planner_valuation": "starbase",
                "payback_window_days": 14.0,
                "ai_use_measured_travel_law": True,
                "ai_pig_build_value_enabled": True,
                "ai_slot_saturation_enabled": True,
                "ai_accelerator_payback_enabled": True,
                "transport_dispatch_delay_minutes": 30.0,
            }
        }
        active_rec = {"config_optimizer_run_id": 1}
        ledgers = mock.Mock(telemetry_income_basis=lambda _t: "expected")
        with mock.patch(
            "backend.runtime.bridge._planner_jobs_telemetry.get_active_config_optimizer", return_value=None
        ):
            self.assertEqual(
                detect_drift_reason(fake_ctx, ledgers, state, active_rec, active_res, 100.0, 200.0),  # type: ignore[arg-type]
                "solar_cells_config_changed",
            )
            fake_ctx_off = SimpleNamespace(
                strategy_config=StrategyConfig(solar_cells_mode="off", solar_cells_trial_planet_id=99),
                db=None,
                universe_status={},
                colony_refusal_state={},
            )
            self.assertIsNone(
                detect_drift_reason(fake_ctx_off, ledgers, state, active_rec, active_res, 100.0, 200.0)  # type: ignore[arg-type]
            )
