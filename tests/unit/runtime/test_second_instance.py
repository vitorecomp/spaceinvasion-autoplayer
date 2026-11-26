"""Hermetic unit/contract suite for multi-instance isolation, registry, alerts, guard, and compose parity."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch
from urllib.request import urlopen

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
BIN_DIR = REPO_ROOT / "bin"
SCRIPTS_DIR = REPO_ROOT / "scripts"
for extra_dir in (BIN_DIR, SCRIPTS_DIR):
    if str(extra_dir) not in sys.path:
        sys.path.insert(0, str(extra_dir))

import game_api as game_api_cli  # noqa: E402
import login as login_cli  # noqa: E402
import register_instance  # noqa: E402

from backend.core.instances import (  # noqa: E402
    build_runtime_instance_meta,
    format_instance_alert_title,
    load_instance_registry,
    resolve_account_name,
    resolve_env_file_path,
    resolve_instance_name,
    save_instance_registry,
)
from backend.core.model import EnergyBalance, GameState, PlanetState, Resources  # noqa: E402
from backend.runtime.api.http_server import create_modular_api_server  # noqa: E402
from backend.runtime.bridge import GameApiBridge  # noqa: E402
from backend.runtime.bridge._helpers import (  # noqa: E402
    clear_entered_portal_universes,
    ensure_debug_browser_ready,
    get_entered_portal_universe,
)
from backend.runtime.bridge._operator_alerts_dispatch import dispatch_operator_alert_message  # noqa: E402
from backend.runtime.bridge._operator_alerts_text import AlertRuntimeState  # noqa: E402
from backend.runtime.bridge.universe_guard import (  # noqa: E402
    UNIVERSE_STAMP_META_KEY,
    UniverseMismatchError,
    get_universe_stamp,
)
from backend.session.auth import Credentials, UniverseOption, load_credentials  # noqa: E402
from backend.session.browser import BrowserLoginResult  # noqa: E402
from tests.pg_harness import get_shared_pg_harness  # noqa: E402

_COMPOSE_ENV_KEYS_TO_STRIP: tuple[str, ...] = (
    "SPACEINVASION_INSTANCE",
    "SPACEINVASION_ENV_FILE",
    "SPACEINVASION_DATA_DIR",
    "SPACEINVASION_ACCOUNT",
    "SPACEINVASION_PG_PORT",
    "SPACEINVASION_PG_DB",
    "SPACEINVASION_PG_USER",
    "SPACEINVASION_PG_PASSWORD",
    "SPACEINVASION_NOVNC_PORT",
    "SPACEINVASION_API_PORT",
    "SPACEINVASION_FRONTEND_PORT",
    "SPACEINVASION_DB_NAME",
)


def _clean_compose_env() -> dict[str, str]:
    env = dict(os.environ)
    for k in _COMPOSE_ENV_KEYS_TO_STRIP:
        env.pop(k, None)
    return env


def _make_state(universe_id: int, *, pid: int = 12476, ts: float = 1_750_000_000.0) -> GameState:
    return GameState(
        timestamp=ts,
        universe_id=universe_id,
        user_id=200100,
        nickname="MultiPilot",
        active_planet_id=pid,
        planets=(
            PlanetState(
                planet_id=pid,
                name="Homeworld",
                coords="01:100:05",
                planet_type="normal",
                temperature=20,
                fields_used=20,
                fields_max=200,
                resources=Resources(pig_iron=1000, metal=1000, kryptonite=1000, spice=500),
                storage=Resources(100_000, 100_000, 100_000, 100_000),
                energy=EnergyBalance(500, 200),
                buildings={"b1": 5},
            ),
        ),
    )


def _extract_compose_service_blocks(rendered_yaml: str) -> dict[str, str]:
    blocks: dict[str, list[str]] = {}
    in_services = False
    current_svc: str | None = None
    for line in rendered_yaml.splitlines():
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        if indent == 0:
            in_services = line.rstrip() == "services:"
            current_svc = None
            continue
        if not in_services:
            continue
        if indent == 2 and line.rstrip().endswith(":"):
            current_svc = line.strip()[:-1]
            blocks[current_svc] = []
        elif current_svc is not None:
            blocks[current_svc].append(line)
    return {k: "\n".join(v) for k, v in blocks.items()}


class TestPodmanComposeParityAndIsolation(unittest.TestCase):
    def test_default_compose_matches_main_and_si2_is_disjoint(self) -> None:
        compose_bin = shutil.which("podman-compose")
        if compose_bin is None:
            self.skipTest("podman-compose binary not installed")
        base_yml = subprocess.check_output(["git", "show", "0af75c2e:podman-compose.yml"], cwd=REPO_ROOT, text=True)
        cur_yml = (REPO_ROOT / "podman-compose.yml").read_text(encoding="utf-8")

        with tempfile.TemporaryDirectory(prefix="si_compose_") as td:
            root = Path(td)
            (root / "docker" / "postgres").mkdir(parents=True)
            (root / "docker" / "postgres" / "01-pg-stat-statements.sql").write_text("", encoding="utf-8")
            (root / ".env").write_text("", encoding="utf-8")
            (root / ".env.si2").write_text(
                "SPACEINVASION_INSTANCE=si2\n"
                "SPACEINVASION_ENV_FILE=.env.si2\n"
                "SPACEINVASION_DATA_DIR=./data/si2\n"
                "SPACEINVASION_ACCOUNT=si2\n"
                "SPACEINVASION_PG_PORT=5434\n"
                "SPACEINVASION_NOVNC_PORT=7901\n"
                "SPACEINVASION_API_PORT=8788\n"
                "SPACEINVASION_FRONTEND_PORT=5174\n"
                "SPACEINVASION_PG_DB=spaceinvasion_si2\n",
                encoding="utf-8",
            )
            (root / "main.yml").write_text(base_yml, encoding="utf-8")
            (root / "cur.yml").write_text(cur_yml, encoding="utf-8")
            clean_env = _clean_compose_env()

            out_main = subprocess.check_output(
                [compose_bin, "-f", "main.yml", "config"], cwd=root, env=clean_env, text=True
            )
            out_cur = subprocess.check_output(
                [compose_bin, "-f", "cur.yml", "config"], cwd=root, env=clean_env, text=True
            )
            self.assertEqual(out_cur, out_main)

            out_si2 = subprocess.check_output(
                [compose_bin, "-p", "si2", "--env-file", ".env.si2", "-f", "cur.yml", "config"],
                cwd=root,
                env=clean_env,
                text=True,
            )
            def_svcs = _extract_compose_service_blocks(out_cur)
            si2_svcs = _extract_compose_service_blocks(out_si2)
            self.assertEqual(set(def_svcs.keys()), {"postgres", "browser", "game_api", "commander", "frontend"})
            self.assertEqual(set(si2_svcs.keys()), set(def_svcs.keys()))

            for svc, exp_name in (
                ("postgres", "si2_postgres"),
                ("browser", "si2_browser"),
                ("game_api", "si2_api"),
                ("commander", "si2_commander"),
                ("frontend", "si2_frontend"),
            ):
                self.assertIn(f"container_name: spaceinvasion_{svc if svc != 'game_api' else 'api'}", def_svcs[svc])
                self.assertIn(f"container_name: {exp_name}", si2_svcs[svc])
                self.assertNotIn("container_name: spaceinvasion_", si2_svcs[svc])

            self.assertIn(".env.si2", si2_svcs["game_api"])
            self.assertIn("127.0.0.1:5434:5432", si2_svcs["postgres"])
            self.assertIn("127.0.0.1:7901:7900", si2_svcs["browser"])
            self.assertIn("127.0.0.1:8788:8787", si2_svcs["game_api"])
            self.assertIn("127.0.0.1:5174:5173", si2_svcs["frontend"])
            self.assertIn("SPACEINVASION_ACCOUNT: si2", si2_svcs["browser"])
            self.assertIn("./data/si2:/app/data:z", si2_svcs["game_api"])
            self.assertIn("./scripts:/app/scripts:z", si2_svcs["game_api"])
            self.assertIn("./backend:/app/backend:z", si2_svcs["game_api"])
            self.assertIn("./data/si2/postgres:/var/lib/postgresql/data:z", si2_svcs["postgres"])
            self.assertIn("spaceinvasion_si2", si2_svcs["game_api"])
            self.assertIn("http://127.0.0.1:7901/vnc.html?autoconnect=true&resize=scale", si2_svcs["game_api"])


class TestInstanceRegistryAndCliResolution(unittest.TestCase):
    def test_register_instance_round_trip_and_zero_secret_leakage(self) -> None:
        with tempfile.TemporaryDirectory(prefix="si_reg_") as td:
            root = Path(td)
            env_def = root / ".env"
            env_si2 = root / ".env.si2"
            reg_path = root / "instances.json"
            secret_tokens = (
                "pilot-secret@example.com",
                "super-secret-password",
                "654321",
                "https://ntfy.sh/very-private-topic",
                "pg-secret-pass",
            )
            env_def.write_text(
                f"SPACEINVASION_EMAIL={secret_tokens[0]}\n"
                f"SPACEINVASION_PASSWORD={secret_tokens[1]}\n"
                f"SPACEINVASION_PG_PASSWORD={secret_tokens[4]}\n"
                f"SPACEINVASION_ALERT_WEBHOOK_URL={secret_tokens[3]}\n"
                "SPACEINVASION_UNIVERSE=RETRO\n"
                "SPACEINVASION_UNIVERSE_ID=31\n",
                encoding="utf-8",
            )
            env_si2.write_text(
                "SPACEINVASION_INSTANCE=si2\n"
                "SPACEINVASION_UNIVERSE=SIRIUS\n"
                "SPACEINVASION_UNIVERSE_ID=32\n"
                "SPACEINVASION_API_PORT=8788\n"
                "SPACEINVASION_FRONTEND_PORT=5174\n"
                "SPACEINVASION_NOVNC_PORT=7901\n"
                "SPACEINVASION_PG_PORT=5434\n"
                f"SPACEINVASION_2FA_CODE={secret_tokens[2]}\n",
                encoding="utf-8",
            )

            rc = register_instance.main(
                [
                    "--from-env-file",
                    str(env_def),
                    "--from-env-file",
                    str(env_si2),
                    "--registry",
                    str(reg_path),
                ]
            )
            self.assertEqual(rc, 0)
            raw_json = reg_path.read_text(encoding="utf-8")
            for tok in secret_tokens:
                self.assertNotIn(tok, raw_json)

            loaded = load_instance_registry(reg_path)
            self.assertEqual([e["name"] for e in loaded], ["default", "si2"])
            self.assertEqual(loaded[0]["api_port"], 8787)
            self.assertEqual(loaded[1]["universe"], "SIRIUS")
            self.assertEqual(loaded[1]["universe_id"], 32)
            self.assertEqual(loaded[1]["novnc_port"], 7901)

            conflict_env = root / ".env.si3"
            conflict_env.write_text("SPACEINVASION_INSTANCE=si3\nSPACEINVASION_API_PORT=8788\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                register_instance.main(["--from-env-file", str(conflict_env), "--registry", str(reg_path)])

            rc_rm = register_instance.main(["--remove", "si2", "--registry", str(reg_path)])
            self.assertEqual(rc_rm, 0)
            self.assertEqual([e["name"] for e in load_instance_registry(reg_path)], ["default"])

    def test_env_defaults_and_non_default_env_credentials(self) -> None:
        self.assertEqual(resolve_instance_name({"SPACEINVASION_INSTANCE": ""}), "")
        self.assertEqual(resolve_instance_name({"SPACEINVASION_INSTANCE": "default"}), "")
        self.assertEqual(resolve_instance_name({"SPACEINVASION_INSTANCE": "spaceinvasion"}), "")
        self.assertEqual(resolve_instance_name({"SPACEINVASION_INSTANCE": "si2"}), "si2")

        with patch.dict(
            os.environ,
            {"SPACEINVASION_ENV_FILE": ".env.si2", "SPACEINVASION_ACCOUNT": "si2"},
            clear=False,
        ):
            self.assertEqual(resolve_env_file_path(), Path(".env.si2"))
            self.assertEqual(resolve_account_name(), "si2")
            api_args = game_api_cli._build_parser().parse_args([])
            login_args = login_cli._build_parser().parse_args([])
            self.assertEqual(api_args.env_file, Path(".env.si2"))
            self.assertEqual(api_args.account, "si2")
            self.assertEqual(login_args.env_file, Path(".env.si2"))
            self.assertEqual(login_args.account, "si2")

        with tempfile.TemporaryDirectory(prefix="si_auth_") as td:
            env_si2 = Path(td) / ".env.si2"
            env_si2.write_text(
                "SPACEINVASION_EMAIL=sirius@example.com\n"
                "SPACEINVASION_PASSWORD=pw-sirius\n"
                "SPACEINVASION_UNIVERSE=SIRIUS\n",
                encoding="utf-8",
            )
            creds = load_credentials(env_path=env_si2, account="si2", environ={})
            self.assertEqual(creds.email, "sirius@example.com")
            self.assertEqual(creds.account_name, "si2")
            self.assertEqual(creds.universe, "SIRIUS")


class TestAlertTitlesAndFreshUniverseGuard(unittest.TestCase):
    def test_alert_titles_preserve_default_and_prefix_named_instance(self) -> None:
        self.assertEqual(
            format_instance_alert_title("HOSTILE FLEET INBOUND (RETRO)", instance=""),
            "HOSTILE FLEET INBOUND (RETRO)",
        )
        self.assertEqual(
            format_instance_alert_title("HOSTILE FLEET INBOUND (RETRO)", instance="default"),
            "HOSTILE FLEET INBOUND (RETRO)",
        )
        prefixed = format_instance_alert_title(
            "HOSTILE FLEET INBOUND (SIRIUS)",
            instance="si2",
            universe_label="SIRIUS",
        )
        self.assertEqual(prefixed, "[si2 · SIRIUS] HOSTILE FLEET INBOUND (SIRIUS)")
        self.assertIn("HOSTILE", prefixed)

        rt = AlertRuntimeState()
        sent: list[dict[str, object]] = []
        rt.sender = lambda **kw: sent.append(kw) or (True, None)  # type: ignore[func-returns-value]
        fake_ctx = MagicMock()

        with patch.dict(os.environ, {"SPACEINVASION_INSTANCE": ""}, clear=False):
            dispatch_operator_alert_message(
                fake_ctx,
                rt,
                now_ts_fn=lambda _rt: 1_750_000_000.0,
                url="https://ntfy.sh/test",
                fmt="ntfy",
                title="HOSTILE FLEET INBOUND (RETRO)",
                message="body",
                sync_override=True,
            )
        with patch.dict(
            os.environ,
            {"SPACEINVASION_INSTANCE": "si2", "SPACEINVASION_UNIVERSE": "SIRIUS"},
            clear=False,
        ):
            dispatch_operator_alert_message(
                fake_ctx,
                rt,
                now_ts_fn=lambda _rt: 1_750_000_001.0,
                url="https://ntfy.sh/test",
                fmt="ntfy",
                title="HOSTILE FLEET INBOUND (SIRIUS)",
                message="body",
                sync_override=True,
            )

        self.assertEqual(sent[0]["title"], "HOSTILE FLEET INBOUND (RETRO)")
        self.assertEqual(sent[1]["title"], "[si2 · SIRIUS] HOSTILE FLEET INBOUND (SIRIUS)")
        self.assertIn("HOSTILE", str(sent[1]["title"]))

    def test_fresh_db_guard_rejects_mismatched_universe_across_signals(self) -> None:
        harness = get_shared_pg_harness()
        with tempfile.TemporaryDirectory(prefix="si_fguard_") as td:
            td_path = Path(td)
            reg_path = td_path / "instances.json"
            save_instance_registry(
                [
                    {"name": "default", "universe": "RETRO", "universe_id": 31, "api_port": 8787},
                    {"name": "si2", "universe": "SIRIUS", "universe_id": 32, "api_port": 8788},
                ],
                reg_path,
            )

            scenarios = [
                ("env_uid", {"SPACEINVASION_UNIVERSE_ID": "32"}, False),
                ("db_suffix_u32", {"SPACEINVASION_DB_NAME": "spaceinvasion_u32"}, False),
                (
                    "registry_conflict",
                    {"SPACEINVASION_UNIVERSE": "SIRIUS", "SPACEINVASION_INSTANCES_REGISTRY": str(reg_path)},
                    False,
                ),
                ("portal_uid", {"SPACEINVASION_UNIVERSE": "SIRIUS"}, True),
            ]
            for label, env_patch, seed_portal in scenarios:
                with self.subTest(scenario=label):
                    dsn = harness.create_database(prefix=f"fg_{label}", from_template=True)
                    fake_client = MagicMock()
                    fake_client.__enter__.return_value = fake_client
                    fake_client.driver = MagicMock(current_url="https://spaceinvasion.bitmeup.com/indexGame.es")
                    fake_client.last_home_daily_bonus_present = None
                    fake_client.last_building_upgrades = None
                    fake_client.last_snapshot_observed_active_planet = True
                    fake_client.read_full_snapshot.return_value = _make_state(31)

                    clear_entered_portal_universes()
                    if seed_portal:
                        creds = Credentials("p@ex.com", "pw", account_name="si2", universe="SIRIUS")
                        login_res = BrowserLoginResult(
                            account_name="si2",
                            email="p@ex.com",
                            final_url="https://spaceinvasion.bitmeup.com/indexGame.es",
                            page_title="SIRIUS",
                            profile_dir=td_path / "prof",
                            cookie_path=td_path / "c.json",
                            cookie_names=(),
                            already_logged_in=False,
                            universes=(UniverseOption("SIRIUS", "https://ex/u32", universe_id=32),),
                            entered_universe="SIRIUS",
                            debug_address="127.0.0.1:29999",
                        )
                        with (
                            patch("backend.runtime.bridge._helpers.is_debug_port_open", return_value=False),
                            patch("backend.runtime.bridge._helpers.load_credentials", return_value=creds),
                            patch("backend.runtime.bridge._helpers.login_with_browser", return_value=login_res),
                        ):
                            ensure_debug_browser_ready(
                                debug_port=29999, debug_host="127.0.0.1", env_file=td_path / "no.env", account="si2"
                            )
                        self.assertEqual(get_entered_portal_universe("127.0.0.1", 29999), (32, "SIRIUS"))

                    with patch.dict(os.environ, env_patch, clear=False):
                        bridge = GameApiBridge(
                            debug_port=29999,
                            env_file=td_path / "no.env",
                            db_path=dsn,
                            log_dir=None,
                            client_factory=lambda _port: fake_client,
                            ensure_session_fn=lambda: None,
                        )
                        try:
                            with pytest.raises(UniverseMismatchError):
                                bridge.get_state()
                            self.assertIsNone(get_universe_stamp(bridge.ctx))
                            self.assertIsNotNone(bridge.ctx.db)
                            assert bridge.ctx.db is not None
                            self.assertIsNone(bridge.ctx.db.load_meta_json(UNIVERSE_STAMP_META_KEY))
                            self.assertTrue(bridge.ctx.bot_control.get("paused"))
                            self.assertTrue(bridge.ctx.bot_control.get("universe_mismatch_blocked"))
                        finally:
                            bridge.close()
                            clear_entered_portal_universes()


class TestHttpDashboardInstanceMetaAndDocs(unittest.TestCase):
    def test_dashboard_omits_by_default_and_serves_meta_when_registered(self) -> None:
        mock_bridge = MagicMock()
        mock_bridge.log_dir = None
        mock_bridge.dashboard.return_value = {
            "ok": True,
            "state": {"universe_id": 32, "nickname": "SiriusPilot"},
            "universe_status": {"universe_name": "SIRIUS"},
            "health": {"ok": True, "novnc_url": "http://127.0.0.1:7901/vnc.html?autoconnect=true&resize=scale"},
            "novnc_url": "http://127.0.0.1:7901/vnc.html?autoconnect=true&resize=scale",
        }

        with tempfile.TemporaryDirectory(prefix="si_http_") as td:
            reg_path = Path(td) / "instances.json"
            save_instance_registry(
                [
                    {
                        "name": "default",
                        "universe": "RETRO",
                        "universe_id": 31,
                        "api_port": 8787,
                        "novnc_port": 7900,
                        "frontend_port": 5173,
                    },
                    {
                        "name": "si2",
                        "universe": "SIRIUS",
                        "universe_id": 32,
                        "api_port": 8788,
                        "novnc_port": 7901,
                        "frontend_port": 5174,
                    },
                ],
                reg_path,
            )
            server = create_modular_api_server(mock_bridge, host="127.0.0.1", port=0)
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                port = int(server.server_address[1])
                with urlopen(f"http://127.0.0.1:{port}/dashboard?refresh=1") as resp:
                    default_body = json.loads(resp.read().decode("utf-8"))
                self.assertNotIn("instance_meta", default_body)

                with patch.dict(
                    os.environ,
                    {
                        "SPACEINVASION_INSTANCE": "si2",
                        "SPACEINVASION_API_PORT": "8788",
                        "SPACEINVASION_INSTANCES_REGISTRY": str(reg_path),
                    },
                    clear=False,
                ):
                    with urlopen(f"http://127.0.0.1:{port}/dashboard?refresh=1") as resp:
                        si2_body = json.loads(resp.read().decode("utf-8"))
                meta = si2_body.get("instance_meta")
                self.assertIsInstance(meta, dict)
                assert isinstance(meta, dict)
                self.assertEqual(meta["instance"], "si2")
                self.assertEqual(meta["universe"], "SIRIUS")
                self.assertEqual(meta["universe_id"], 32)
                self.assertEqual(meta["api_port"], 8788)
                self.assertEqual(meta["novnc_port"], 7901)
                self.assertEqual([item["name"] for item in meta["instances"]], ["default", "si2"])
            finally:
                server.shutdown()
                server.server_close()
                t.join(timeout=2.0)

        self.assertIsNone(build_runtime_instance_meta(environ={}))

    def test_manual_and_instance_template_present_and_clean(self) -> None:
        manual = (REPO_ROOT / "docs" / "manual.md").read_text(encoding="utf-8")
        self.assertIn("## Second account", manual)
        self.assertIn("scripts/register_instance.py", manual)
        tpl = (REPO_ROOT / ".env.instance.example").read_text(encoding="utf-8")
        self.assertIn("SPACEINVASION_INSTANCE=si2", tpl)
        self.assertIn("SPACEINVASION_EMAIL=you@example.com", tpl)
