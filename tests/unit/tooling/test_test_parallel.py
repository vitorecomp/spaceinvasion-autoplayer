"""Unit tests for ``scripts/test_parallel.py`` (duration balancing, JUnit merge, failures, and --out isolation)."""

from __future__ import annotations

import json
from pathlib import Path
from unittest import mock

import pytest

from scripts import test_parallel as tp


def test_balance_shards_packs_by_measured_durations(tmp_path: Path) -> None:
    files = ["a.py", "b.py", "c.py", "d.py", "e.py"]
    durations = {"a.py": 100.0, "b.py": 60.0, "c.py": 40.0, "d.py": 30.0, "e.py": 20.0}
    shards = tp.balance_shards(files, durations, 2, tmp_path)
    assert len(shards) == 2
    loads = sorted(round(est, 1) for _, est in shards)
    assert loads == [120.0, 130.0]
    assigned = sorted(f for fl, _ in shards for f in fl)
    assert assigned == sorted(files)


def test_testcase_to_nodeid_resolves_module_and_class_paths() -> None:
    nid_cls = tp.testcase_to_nodeid("tests.e2e.test_tier2_r2.TestTier2R2", "test_r2a_t2_01")
    assert nid_cls == "tests/e2e/test_tier2_r2.py::TestTier2R2::test_r2a_t2_01"
    nid_fn = tp.testcase_to_nodeid("tests.unit.runtime.test_lock_light", "test_bot_status_answers[case1]")
    assert nid_fn == "tests/unit/runtime/test_lock_light.py::test_bot_status_answers[case1]"
    assert (
        tp.resolve_test_file_from_classname("tests.unit.runtime.test_lock_light")
        == "tests/unit/runtime/test_lock_light.py"
    )


def test_parse_merge_and_write_durations(tmp_path: Path) -> None:
    xml_ok = tmp_path / "shard_00.xml"
    xml_ok.write_text(
        '<?xml version="1.0" encoding="utf-8"?>'
        '<testsuites><testsuite name="pytest" tests="2" failures="0" errors="0" skipped="1" time="3.5">'
        '<testcase classname="tests.unit.runtime.test_lock_light" name="test_a" time="2.25"/>'
        '<testcase classname="tests.unit.runtime.test_lock_light" name="test_b" time="1.25">'
        '<skipped message="skip reason"/></testcase>'
        "</testsuite></testsuites>\n",
        encoding="utf-8",
    )
    xml_fail = tmp_path / "shard_01.xml"
    xml_fail.write_text(
        '<?xml version="1.0" encoding="utf-8"?>'
        '<testsuites><testsuite name="pytest" tests="2" failures="1" errors="1" skipped="0" time="1.5">'
        '<testcase classname="tests.e2e.test_tier2_r2.TestTier2R2" name="test_fail" time="1.0">'
        '<failure message="boom"/></testcase>'
        '<testcase classname="tests.e2e.test_tier2_r2.TestTier2R2" name="test_err" time="0.5">'
        '<error message="setup boom"/></testcase>'
        "</testsuite></testsuites>\n",
        encoding="utf-8",
    )
    log_dummy = tmp_path / "shard_01.log"
    log_dummy.write_text("", encoding="utf-8")

    parsed = tp.parse_shard_xml(xml_fail, log_dummy)
    assert parsed[:5] == (2, 0, 1, 1, 0)
    assert parsed[5] == (
        "tests/e2e/test_tier2_r2.py::TestTier2R2::test_fail",
        "tests/e2e/test_tier2_r2.py::TestTier2R2::test_err",
    )
    assert parsed[6] is None

    merged = tmp_path / "merged.xml"
    totals = tp.merge_junit_xmls([xml_ok, xml_fail], merged, 4.0)
    assert totals == (4, 1, 1, 1)

    dur_path = tmp_path / "durations.json"
    written = tp.write_durations_from_junits([xml_ok, xml_fail], dur_path)
    assert written["tests/unit/runtime/test_lock_light.py"] == 3.5
    assert written["tests/e2e/test_tier2_r2.py"] == 1.5
    assert tp.load_durations(dur_path) == written


def test_parse_shard_xml_falls_back_to_log_when_missing(tmp_path: Path) -> None:
    missing_xml = tmp_path / "shard_missing.xml"
    log_path = tmp_path / "shard_missing.log"
    log_path.write_text("FAILED tests/unit/core/test_config.py::test_bad\n", encoding="utf-8")
    tests, passed, failed, errors, skipped, fids, err = tp.parse_shard_xml(missing_xml, log_path)
    assert (tests, passed, failed, errors, skipped) == (0, 0, 1, 0, 0)
    assert fids == ("tests/unit/core/test_config.py::test_bad",)
    assert err is not None and "missing JUnit XML" in err


def test_main_writes_only_inside_out_and_handles_timeout_and_sequential_check(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    (repo / "tests" / "unit").mkdir(parents=True)
    (repo / "tests" / "unit" / "test_a.py").write_text("def test_a(): pass\n", encoding="utf-8")
    (repo / "tests" / "unit" / "test_b.py").write_text("def test_b(): pass\n", encoding="utf-8")
    dur_file = repo / "scripts" / "test_durations.json"
    dur_file.parent.mkdir(parents=True)
    dur_file.write_text(
        json.dumps({"files": {"tests/unit/test_a.py": 2.0, "tests/unit/test_b.py": 1.0}}),
        encoding="utf-8",
    )
    out_dir = tmp_path / "out_artifacts"
    seq_calls: list[list[str]] = []

    monkeypatch.setattr(
        tp,
        "_preflight_and_discover",
        lambda *_a, **_kw: (
            ["tests/unit/test_a.py", "tests/unit/test_b.py"],
            {"tests/unit/test_a.py": 1, "tests/unit/test_b.py": 1},
        ),
    )

    def _fake_run(**kwargs: object) -> tp.ShardResult:
        label = str(kwargs["label"])
        files = tuple(str(x) for x in kwargs["files"])  # type: ignore[attr-defined]
        od = kwargs["out_dir"]
        assert isinstance(od, Path)
        xml_p = od / f"{label}.xml"
        log_p = od / f"{label}.log"
        log_p.write_text("run\n", encoding="utf-8")
        if label == "sequential_check":
            seq_calls.append(list(files))
            xml_p.write_text(
                '<testsuites><testsuite tests="1" failures="0" errors="0" skipped="0" time="0.2">'
                '<testcase classname="tests.unit.test_b" name="test_b" time="0.2"/>'
                "</testsuite></testsuites>\n",
                encoding="utf-8",
            )
            return tp.ShardResult(0, 1, label, files, 0.0, 0.2, 0, False, 1, 1, 0, 0, 0, (), xml_p, log_p, None)
        if "tests/unit/test_b.py" in files:
            xml_p.write_text(
                '<testsuites><testsuite tests="1" failures="1" errors="0" skipped="0" time="0.5">'
                '<testcase classname="tests.unit.test_b" name="test_b" time="0.5"><failure message="x"/></testcase>'
                "</testsuite></testsuites>\n",
                encoding="utf-8",
            )
            return tp.ShardResult(
                int(kwargs["index"]),  # type: ignore[arg-type]
                int(kwargs["total_shards"]),  # type: ignore[arg-type]
                label,
                files,
                1.0,
                0.5,
                1,
                False,
                1,
                0,
                1,
                0,
                0,
                ("tests/unit/test_b.py::test_b",),
                xml_p,
                log_p,
                None,
            )
        xml_p.write_text(
            '<testsuites><testsuite tests="1" failures="0" errors="0" skipped="0" time="0.3">'
            '<testcase classname="tests.unit.test_a" name="test_a" time="0.3"/>'
            "</testsuite></testsuites>\n",
            encoding="utf-8",
        )
        return tp.ShardResult(
            int(kwargs["index"]),  # type: ignore[arg-type]
            int(kwargs["total_shards"]),  # type: ignore[arg-type]
            label,
            files,
            2.0,
            0.3,
            0,
            False,
            1,
            1,
            0,
            0,
            0,
            (),
            xml_p,
            log_p,
            None,
        )

    with mock.patch.object(tp, "_run_hermetic_pytest", side_effect=_fake_run):
        rc = tp.main(
            [
                "--repo-root",
                str(repo),
                "--shards",
                "2",
                "--out",
                str(out_dir),
                "--sequential-check",
            ]
        )
    assert rc == 1
    captured = capsys.readouterr()
    assert "[shard_00 01/02] OK" in captured.out
    assert "[shard_01 02/02] FAIL" in captured.out
    assert "FAILED tests/unit/test_b.py::test_b" in captured.err
    assert "[sequential-check] PASS" in captured.out
    assert seq_calls == [["tests/unit/test_b.py::test_b"]]
    assert (out_dir / "junit.xml").is_file()
    # Verify nothing was written into the repo directory outside --out
    assert sorted(p.name for p in repo.iterdir()) == ["scripts", "tests"]
    assert sorted(p.name for p in (repo / "scripts").iterdir()) == ["test_durations.json"]

    # Timeout case also exits non-zero even with 0 parsed failures
    out_to = tmp_path / "out_timeout"

    def _timeout_run(**kwargs: object) -> tp.ShardResult:
        od = kwargs["out_dir"]
        assert isinstance(od, Path)
        label = str(kwargs["label"])
        return tp.ShardResult(
            int(kwargs["index"]),  # type: ignore[arg-type]
            int(kwargs["total_shards"]),  # type: ignore[arg-type]
            label,
            tuple(str(x) for x in kwargs["files"]),  # type: ignore[attr-defined]
            1.0,
            900.0,
            124,
            True,
            0,
            0,
            0,
            0,
            0,
            (),
            od / f"{label}.xml",
            od / f"{label}.log",
            "missing JUnit XML",
        )

    with mock.patch.object(tp, "_run_hermetic_pytest", side_effect=_timeout_run):
        rc_to = tp.main(["--repo-root", str(repo), "--shards", "2", "--out", str(out_to)])
    assert rc_to == 1
    assert "TIMEOUT" in capsys.readouterr().out


def test_preexisting_shard_xml_unlinked_and_zero_rc_failures_tagged_fail(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out_dir = tmp_path / "reuse_out"
    out_dir.mkdir(parents=True)
    stale_xml = out_dir / "shard_00.xml"
    stale_xml.write_text(
        '<testsuites><testsuite tests="1" failures="0" errors="0" skipped="0" time="0.1">'
        '<testcase classname="tests.unit.test_a" name="test_a" time="0.1"/>'
        "</testsuite></testsuites>\n",
        encoding="utf-8",
    )
    seen_cmds: list[list[str]] = []

    class _DeadProc:
        pid = 12345

        def wait(self, timeout: float | None = None) -> int:
            _ = timeout
            return 1

    def _fake_popen(cmd: list[str], **_kwargs: object) -> _DeadProc:
        seen_cmds.append(list(cmd))
        return _DeadProc()

    with mock.patch.object(tp.subprocess, "Popen", side_effect=_fake_popen):
        res = tp._run_hermetic_pytest(
            repo_root=tmp_path,
            index=0,
            total_shards=1,
            label="shard_00",
            files=("tests/unit/test_a.py",),
            est_seconds=1.0,
            python_exe="python3",
            marker_expr="not notebooks",
            out_dir=out_dir,
            shard_timeout_s=30.0,
            env={},
        )
    assert res.returncode == 1
    assert not stale_xml.exists()
    assert res.xml_error is not None and "missing JUnit XML" in res.xml_error
    assert seen_cmds and "ip link set lo up && exec" in " ".join(seen_cmds[0])

    repo = tmp_path / "repo2"
    (repo / "tests" / "unit").mkdir(parents=True)
    (repo / "tests" / "unit" / "test_a.py").write_text("def test_a(): pass\n", encoding="utf-8")
    (repo / "scripts").mkdir(parents=True)
    (repo / "scripts" / "test_durations.json").write_text(json.dumps({"files": {}}), encoding="utf-8")
    monkeypatch.setattr(
        tp,
        "_preflight_and_discover",
        lambda *_a, **_kw: (["tests/unit/test_a.py"], {"tests/unit/test_a.py": 1}),
    )

    def _rc0_with_failure(**kwargs: object) -> tp.ShardResult:
        od = kwargs["out_dir"]
        assert isinstance(od, Path)
        xml_p = od / "shard_00.xml"
        xml_p.write_text(
            '<testsuites><testsuite tests="1" failures="1" errors="0" skipped="0" time="0.1">'
            '<testcase classname="tests.unit.test_a" name="test_a" time="0.1"><failure message="bad"/></testcase>'
            "</testsuite></testsuites>\n",
            encoding="utf-8",
        )
        return tp.ShardResult(
            0,
            1,
            "shard_00",
            ("tests/unit/test_a.py",),
            1.0,
            0.1,
            0,
            False,
            1,
            0,
            1,
            0,
            0,
            ("tests/unit/test_a.py::test_a",),
            xml_p,
            od / "shard_00.log",
            None,
        )

    out_rc0 = tmp_path / "out_rc0"
    with mock.patch.object(tp, "_run_hermetic_pytest", side_effect=_rc0_with_failure):
        rc = tp.main(["--repo-root", str(repo), "--shards", "1", "--out", str(out_rc0)])
    assert rc == 1
    out_txt = capsys.readouterr().out
    assert "[shard_00 01/01] FAIL rc=0" in out_txt
    assert "[shard_00 01/01] OK" not in out_txt
