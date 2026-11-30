#!/usr/bin/env python3
"""Parallel hermetic pytest runner with duration-balanced file shards and JUnit merging."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import dataclass
import errno
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from backend.core.env import get_process_env  # noqa: E402

DEFAULT_DURATIONS_PATH = REPO_ROOT / "scripts" / "test_durations.json"
MAIN_ROOTS: tuple[str, ...] = ("tests/unit", "tests/goldens", "tests/integration", "tests/invariants")
E2E_ROOTS: tuple[str, ...] = ("tests/e2e",)
_FAIL_LINE_RE = re.compile(r"^(?:FAILED|ERROR)\s+(\S+)")


@dataclass(frozen=True)
class ShardResult:
    """Measured outcome and XML summary of one hermetic pytest shard."""

    index: int
    total_shards: int
    label: str
    files: tuple[str, ...]
    est_seconds: float
    wall_seconds: float
    returncode: int
    timed_out: bool
    tests: int
    passed: int
    failed: int
    errors: int
    skipped: int
    failed_ids: tuple[str, ...]
    xml_path: Path
    log_path: Path
    xml_error: str | None


def _emit(line: str, *, err: bool = False) -> None:
    stream = sys.stderr if err else sys.stdout
    stream.write(f"{line}\n")
    stream.flush()


def _resolve_python(repo_root: Path, explicit: Path | None) -> str:
    if explicit is not None:
        return str(explicit)
    repo_venv = repo_root / ".venv" / "bin" / "python3"
    if repo_venv.is_file():
        return str(repo_venv)
    return sys.executable


def sanitize_path_env(base_env: dict[str, str]) -> dict[str, str]:
    """Drop PATH entries returning non-ENOENT errors (e.g., expired credential mounts yielding ENOKEY)."""
    env = dict(base_env)
    raw_path = env.get("PATH", "")
    if not raw_path:
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        return env
    clean_dirs: list[str] = []
    probe_name = f".si_path_probe_{os.getpid()}"
    for entry in raw_path.split(os.pathsep):
        if not entry:
            continue
        try:
            if not Path(entry).is_dir():
                continue
            os.stat(Path(entry) / probe_name)
            clean_dirs.append(entry)
        except OSError as exc:
            if exc.errno == errno.ENOENT:
                clean_dirs.append(entry)
    if clean_dirs:
        env["PATH"] = os.pathsep.join(clean_dirs)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def resolve_test_file_from_classname(classname: str, repo_root: Path = REPO_ROOT) -> str:
    """Map a JUnit `classname` back to its repo-relative test `.py` path."""
    parts = classname.split(".")
    for k in range(len(parts), 0, -1):
        cand = repo_root.joinpath(*parts[:k]).with_suffix(".py")
        if cand.is_file():
            return cand.relative_to(repo_root).as_posix()
    return classname


def testcase_to_nodeid(classname: str, name: str, repo_root: Path = REPO_ROOT) -> str:
    """Convert a JUnit `(classname, name)` pair into a pytest node ID."""
    parts = classname.split(".")
    for k in range(len(parts), 0, -1):
        cand = repo_root.joinpath(*parts[:k]).with_suffix(".py")
        if cand.is_file():
            rel = cand.relative_to(repo_root).as_posix()
            suffix = "::".join(parts[k:])
            return f"{rel}::{suffix}::{name}" if suffix else f"{rel}::{name}"
    return f"{classname}::{name}" if classname else name


def load_durations(path: Path) -> dict[str, float]:
    """Load per-file measured durations from JSON; return empty mapping if absent or malformed."""
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    raw_files = payload.get("files") if isinstance(payload, dict) else None
    if not isinstance(raw_files, dict):
        return {}
    return {
        k: float(v)
        for k, v in raw_files.items()
        if isinstance(k, str) and isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0.0
    }


def write_durations_from_junits(
    junit_paths: Sequence[Path],
    out_path: Path,
    repo_root: Path = REPO_ROOT,
) -> dict[str, float]:
    """Aggregate testcase durations per file from JUnit XML files and write deterministic JSON."""
    by_file: dict[str, float] = defaultdict(float)
    test_counts: Counter[str] = Counter()
    for jp in junit_paths:
        tree = ET.parse(jp)
        for tc in tree.getroot().iter("testcase"):
            cls = tc.attrib.get("classname", "")
            dur = float(tc.attrib.get("time", "0") or "0")
            rel = resolve_test_file_from_classname(cls, repo_root)
            by_file[rel] += dur
            test_counts[rel] += 1
    rounded = {k: round(v, 3) for k, v in sorted(by_file.items())}
    payload = {
        "schema_version": 1,
        "total_seconds": round(sum(rounded.values()), 3),
        "total_tests": sum(test_counts.values()),
        "files": rounded,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, indent=2, sort_keys=True, allow_nan=False) + "\n", encoding="utf-8")
    return rounded


def _preflight_and_discover(
    repo_root: Path,
    python_exe: str,
    roots: Sequence[str],
    marker_expr: str | None,
    env: dict[str, str],
) -> tuple[list[str], dict[str, int]]:
    """Verify hermetic sandbox + node availability and collect active test files via pytest."""
    pytest_args = [python_exe, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider"]
    if marker_expr:
        pytest_args.extend(["-m", marker_expr])
    pytest_args.extend(roots)
    shell_cmd = 'ip link set lo up && command -v node >/dev/null && exec "$@"'
    cmd = ["podman", "unshare", "unshare", "-n", "sh", "-c", shell_cmd, "_", *pytest_args]
    proc = subprocess.run(cmd, cwd=repo_root, env=env, capture_output=True, text=True, timeout=90.0, check=False)
    if proc.returncode != 0:
        msg = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"Hermetic preflight/collection failed (rc={proc.returncode}):\n{msg[-2000:]}")
    files: list[str] = []
    counts: Counter[str] = Counter()
    seen: set[str] = set()
    for line in (proc.stdout or "").splitlines():
        if "::" not in line:
            continue
        rel = line.split("::", 1)[0].strip()
        if not (repo_root / rel).is_file():
            continue
        counts[rel] += 1
        if rel not in seen:
            seen.add(rel)
            files.append(rel)
    return files, dict(counts)


def balance_shards(
    files: Sequence[str],
    durations: dict[str, float],
    n_shards: int,
    repo_root: Path = REPO_ROOT,
) -> list[tuple[list[str], float]]:
    """Partition test files across `n_shards` via LPT greedy bin-packing on measured durations."""
    if not files:
        return []
    k = max(1, min(int(n_shards), len(files)))

    def _weight(rel: str) -> float:
        if rel in durations:
            return max(0.05, durations[rel])
        try:
            return max(0.5, (repo_root / rel).stat().st_size / 8000.0)
        except OSError:
            return 1.0

    ordered = sorted(files, key=lambda rel: (-_weight(rel), rel))
    buckets: list[list[str]] = [[] for _ in range(k)]
    loads: list[float] = [0.0] * k
    for rel in ordered:
        w = _weight(rel)
        idx = min(range(k), key=lambda i: (loads[i], len(buckets[i]), i))
        buckets[idx].append(rel)
        loads[idx] += w
    return [(b, loads[i]) for i, b in enumerate(buckets) if b]


def _terminate_process_group(proc: subprocess.Popen[str]) -> None:
    for sig, wait_s in ((signal.SIGINT, 15.0), (signal.SIGTERM, 5.0), (signal.SIGKILL, 5.0)):
        try:
            os.killpg(proc.pid, sig)
        except OSError:
            return
        try:
            proc.wait(timeout=wait_s)
            return
        except subprocess.TimeoutExpired:
            continue


def _extract_failed_ids_from_log(log_path: Path) -> list[str]:
    if not log_path.is_file():
        return []
    found: list[str] = []
    seen: set[str] = set()
    for line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
        m = _FAIL_LINE_RE.match(line.strip())
        if m:
            nid = m.group(1)
            if nid not in seen:
                seen.add(nid)
                found.append(nid)
    return found


def parse_shard_xml(
    xml_path: Path,
    log_path: Path,
    repo_root: Path = REPO_ROOT,
) -> tuple[int, int, int, int, int, tuple[str, ...], str | None]:
    """Parse one shard's JUnit XML (with log fallback on crash/missing XML)."""
    if not xml_path.is_file():
        fallback = tuple(_extract_failed_ids_from_log(log_path))
        return 0, 0, len(fallback), 0, 0, fallback, f"missing JUnit XML: {xml_path.name}"
    try:
        tree = ET.parse(xml_path)
    except ET.ParseError as exc:
        fallback = tuple(_extract_failed_ids_from_log(log_path))
        return 0, 0, len(fallback), 0, 0, fallback, f"invalid JUnit XML ({exc})"

    tests = passed = failed = errors = skipped = 0
    failed_ids: list[str] = []
    for tc in tree.getroot().iter("testcase"):
        tests += 1
        cls = tc.attrib.get("classname", "")
        name = tc.attrib.get("name", "")
        if tc.find("error") is not None:
            errors += 1
            failed_ids.append(testcase_to_nodeid(cls, name, repo_root))
        elif tc.find("failure") is not None:
            failed += 1
            failed_ids.append(testcase_to_nodeid(cls, name, repo_root))
        elif tc.find("skipped") is not None:
            skipped += 1
        else:
            passed += 1
    return tests, passed, failed, errors, skipped, tuple(failed_ids), None


def _run_hermetic_pytest(
    *,
    repo_root: Path,
    index: int,
    total_shards: int,
    label: str,
    files: Sequence[str],
    est_seconds: float,
    python_exe: str,
    marker_expr: str | None,
    out_dir: Path,
    shard_timeout_s: float,
    env: dict[str, str],
) -> ShardResult:
    xml_path = out_dir / f"{label}.xml"
    log_path = out_dir / f"{label}.log"
    xml_path.unlink(missing_ok=True)
    pytest_args = [
        python_exe,
        "-m",
        "pytest",
        "-q",
        "-p",
        "no:cacheprovider",
        "-o",
        "faulthandler_timeout=420",
        "-rA",
        f"--junitxml={xml_path}",
    ]
    if marker_expr:
        pytest_args.extend(["-m", marker_expr])
    pytest_args.extend(files)
    cmd = ["podman", "unshare", "unshare", "-n", "sh", "-c", 'ip link set lo up && exec "$@"', "_", *pytest_args]

    t0 = time.monotonic()
    timed_out = False
    with log_path.open("w", encoding="utf-8") as log_fh:
        proc = subprocess.Popen(
            cmd,
            cwd=repo_root,
            env=env,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
        )
        try:
            rc = proc.wait(timeout=shard_timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
            _terminate_process_group(proc)
            rc = 124
            log_fh.write(f"\nSHARD_TIMEOUT after {shard_timeout_s:.1f}s\n")
    wall = time.monotonic() - t0
    tests, passed, failed, errors, skipped, failed_ids, xml_err = parse_shard_xml(xml_path, log_path, repo_root)
    return ShardResult(
        index=index,
        total_shards=total_shards,
        label=label,
        files=tuple(files),
        est_seconds=est_seconds,
        wall_seconds=wall,
        returncode=rc,
        timed_out=timed_out,
        tests=tests,
        passed=passed,
        failed=failed,
        errors=errors,
        skipped=skipped,
        failed_ids=failed_ids,
        xml_path=xml_path,
        log_path=log_path,
        xml_error=xml_err,
    )


def merge_junit_xmls(xml_paths: Sequence[Path], out_xml: Path, total_wall_s: float) -> tuple[int, int, int, int]:
    """Merge shard JUnit XML files into one `<testsuites>/<testsuite>` document."""
    root = ET.Element("testsuites", {"name": "pytest tests"})
    suite = ET.SubElement(
        root,
        "testsuite",
        {"name": "pytest", "errors": "0", "failures": "0", "skipped": "0", "tests": "0", "time": f"{total_wall_s:.3f}"},
    )
    tests = errors = failures = skipped = 0
    for path in xml_paths:
        if not path.is_file():
            continue
        try:
            parsed = ET.parse(path)
        except ET.ParseError:
            continue
        for tc in parsed.getroot().iter("testcase"):
            suite.append(tc)
            tests += 1
            if tc.find("error") is not None:
                errors += 1
            elif tc.find("failure") is not None:
                failures += 1
            elif tc.find("skipped") is not None:
                skipped += 1
    suite.set("tests", str(tests))
    suite.set("errors", str(errors))
    suite.set("failures", str(failures))
    suite.set("skipped", str(skipped))
    ET.ElementTree(root).write(out_xml, encoding="utf-8", xml_declaration=True)
    return tests, failures, errors, skipped


def _build_group_jobs(
    *,
    repo_root: Path,
    python_exe: str,
    roots: Sequence[str],
    marker_expr: str | None,
    prefix: str,
    n_shards: int,
    durations: dict[str, float],
    env: dict[str, str],
) -> tuple[list[tuple[str, list[str], float, str | None]], int]:
    files, counts = _preflight_and_discover(repo_root, python_exe, roots, marker_expr, env)
    shards = balance_shards(files, durations, n_shards, repo_root)
    jobs: list[tuple[str, list[str], float, str | None]] = [
        (f"{prefix}_{i:02d}", fl, est, marker_expr) for i, (fl, est) in enumerate(shards)
    ]
    return jobs, sum(counts.values())


def _plan_jobs(
    args: argparse.Namespace,
    repo_root: Path,
    python_exe: str,
    durations: dict[str, float],
    env: dict[str, str],
) -> tuple[list[tuple[str, list[str], float, str | None]], int]:
    if args.paths:
        return _build_group_jobs(
            repo_root=repo_root,
            python_exe=python_exe,
            roots=args.paths,
            marker_expr="not notebooks",
            prefix="shard",
            n_shards=args.shards,
            durations=durations,
            env=env,
        )
    if args.suite == "main":
        return _build_group_jobs(
            repo_root=repo_root,
            python_exe=python_exe,
            roots=MAIN_ROOTS,
            marker_expr="not notebooks",
            prefix="shard",
            n_shards=args.shards,
            durations=durations,
            env=env,
        )
    if args.suite == "e2e":
        return _build_group_jobs(
            repo_root=repo_root,
            python_exe=python_exe,
            roots=E2E_ROOTS,
            marker_expr=None,
            prefix="e2e",
            n_shards=args.shards,
            durations=durations,
            env=env,
        )
    if args.e2e_shards > 0:
        m_jobs, m_cnt = _build_group_jobs(
            repo_root=repo_root,
            python_exe=python_exe,
            roots=MAIN_ROOTS,
            marker_expr="not notebooks",
            prefix="main",
            n_shards=args.shards,
            durations=durations,
            env=env,
        )
        e_jobs, e_cnt = _build_group_jobs(
            repo_root=repo_root,
            python_exe=python_exe,
            roots=E2E_ROOTS,
            marker_expr=None,
            prefix="e2e",
            n_shards=args.e2e_shards,
            durations=durations,
            env=env,
        )
        return [*m_jobs, *e_jobs], m_cnt + e_cnt
    return _build_group_jobs(
        repo_root=repo_root,
        python_exe=python_exe,
        roots=(*MAIN_ROOTS, *E2E_ROOTS),
        marker_expr="not notebooks",
        prefix="shard",
        n_shards=args.shards,
        durations=durations,
        env=env,
    )


def _report_and_collect_failures(
    results: Sequence[ShardResult],
    expected_tests: int,
    total_wall: float,
    out_dir: Path,
) -> tuple[bool, list[str]]:
    merged_xml = out_dir / "junit.xml"
    m_tests, m_failed, m_errors, m_skipped = merge_junit_xmls([r.xml_path for r in results], merged_xml, total_wall)
    all_failed_ids: list[str] = []
    seen_fail: set[str] = set()
    any_bad_shard = False
    for r in results:
        tag = (
            "TIMEOUT"
            if r.timed_out
            else ("OK" if r.returncode == 0 and r.xml_error is None and r.failed == 0 and r.errors == 0 else "FAIL")
        )
        if r.returncode != 0 or r.timed_out or r.xml_error is not None or r.failed > 0 or r.errors > 0:
            any_bad_shard = True
        _emit(
            f"[{r.label} {r.index + 1:02d}/{r.total_shards:02d}] {tag} rc={r.returncode} "
            f"wall={r.wall_seconds:.1f}s est={r.est_seconds:.1f}s "
            f"tests={r.tests} passed={r.passed} failed={r.failed} error={r.errors} skipped={r.skipped} "
            f"files={len(r.files)}" + (f" ({r.xml_error})" if r.xml_error else "")
        )
        for fid in r.failed_ids:
            if fid not in seen_fail:
                seen_fail.add(fid)
                all_failed_ids.append(fid)
    for fid in all_failed_ids:
        _emit(f"FAILED {fid}", err=True)
    count_mismatch = m_tests != expected_tests
    if count_mismatch:
        _emit(f"[WARN] merged test count {m_tests} != collected {expected_tests}", err=True)
    ok = not any_bad_shard and not count_mismatch and m_failed == 0 and m_errors == 0
    m_passed = max(0, m_tests - m_failed - m_errors - m_skipped)
    _emit(
        f"[{'PASS' if ok else 'FAIL'}] shards={len(results)} wall={total_wall:.1f}s "
        f"tests={m_tests}/{expected_tests} passed={m_passed} failed={m_failed} error={m_errors} "
        f"skipped={m_skipped} out={out_dir}"
    )
    return ok, all_failed_ids


def _run_sequential_check(
    *,
    repo_root: Path,
    failed_ids: Sequence[str],
    max_checks: int,
    python_exe: str,
    out_dir: Path,
    shard_timeout_s: float,
    env: dict[str, str],
) -> None:
    if not failed_ids:
        _emit("[sequential-check] skipped: no failed test ids extracted (crash/timeout).", err=True)
        return
    if len(failed_ids) > max_checks:
        _emit(f"[sequential-check] skipped: {len(failed_ids)} failed ids > max {max_checks}.", err=True)
        return
    _emit(f"[sequential-check] rerunning {len(failed_ids)} failed test(s) sequentially...")
    seq_res = _run_hermetic_pytest(
        repo_root=repo_root,
        index=0,
        total_shards=1,
        label="sequential_check",
        files=failed_ids,
        est_seconds=0.0,
        python_exe=python_exe,
        marker_expr=None,
        out_dir=out_dir,
        shard_timeout_s=shard_timeout_s,
        env=env,
    )
    tag = "PASS" if seq_res.returncode == 0 and not seq_res.timed_out else "FAIL"
    _emit(
        f"[sequential-check] {tag} rc={seq_res.returncode} wall={seq_res.wall_seconds:.1f}s "
        f"passed={seq_res.passed} failed={seq_res.failed} error={seq_res.errors}"
    )
    for fid in seq_res.failed_ids:
        _emit(f"SEQUENTIAL_FAILED {fid}", err=True)


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Run spaceinvasion-autoplayer pytest shards hermetic in parallel.")
    p.add_argument("paths", nargs="*", help="Optional explicit test paths (overrides --suite).")
    p.add_argument("--repo-root", type=Path, default=REPO_ROOT, help="Repository root path.")
    p.add_argument("--suite", choices=("all", "main", "e2e"), default="all", help="Test suite scope (default: all).")
    p.add_argument("--shards", type=int, default=12, help="Total parallel shards (default: 12).")
    p.add_argument(
        "--e2e-shards",
        type=int,
        default=0,
        help="When >0 and --suite=all, run e2e in separate K shards beside --shards main shards.",
    )
    p.add_argument("--durations", type=Path, default=None, help="Durations JSON path.")
    p.add_argument("--out", type=Path, default=None, help="Directory for shard logs, XMLs, and merged junit.xml.")
    p.add_argument(
        "--python", type=Path, default=None, help="Python executable path (default: .venv or sys.executable)."
    )
    p.add_argument("--shard-timeout", type=float, default=900.0, help="Per-shard timeout in seconds (default: 900).")
    p.add_argument("--sequential-check", action="store_true", help="Rerun failed test ids sequentially on failure.")
    p.add_argument("--max-sequential-check", type=int, default=25, help="Max failed ids to rerun (default: 25).")
    p.add_argument(
        "--write-durations", type=Path, nargs="+", default=None, help="Build durations JSON from JUnit XMLs."
    )
    return p


def main(argv: Sequence[str] | None = None) -> int:
    """Discover, balance, execute hermetic pytest shards in parallel, and merge results."""
    args = _build_parser().parse_args(argv)
    repo_root = args.repo_root.resolve()
    durations_path = args.durations or (repo_root / "scripts" / "test_durations.json")
    if args.write_durations:
        written = write_durations_from_junits(args.write_durations, durations_path, repo_root)
        _emit(f"[durations] wrote {len(written)} files to {durations_path}")
        return 0

    python_exe = _resolve_python(repo_root, args.python)
    env = sanitize_path_env(get_process_env())
    durations = load_durations(durations_path)

    with ExitStack() as stack:
        if args.out is not None:
            out_dir = args.out.resolve()
            out_dir.mkdir(parents=True, exist_ok=True)
        else:
            out_dir = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="si_test_parallel_")))

        t_start = time.monotonic()
        try:
            jobs, expected_tests = _plan_jobs(args, repo_root, python_exe, durations, env)
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            _emit(f"[ERROR] {exc}", err=True)
            return 2
        if not jobs:
            _emit("[ERROR] No test files discovered.", err=True)
            return 2

        with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
            futs = [
                pool.submit(
                    _run_hermetic_pytest,
                    repo_root=repo_root,
                    index=i,
                    total_shards=len(jobs),
                    label=label,
                    files=flist,
                    est_seconds=est,
                    python_exe=python_exe,
                    marker_expr=marker_expr,
                    out_dir=out_dir,
                    shard_timeout_s=float(args.shard_timeout),
                    env=env,
                )
                for i, (label, flist, est, marker_expr) in enumerate(jobs)
            ]
            results = sorted((f.result() for f in futs), key=lambda r: r.index)

        total_wall = time.monotonic() - t_start
        ok, failed_ids = _report_and_collect_failures(results, expected_tests, total_wall, out_dir)
        if not ok and args.sequential_check:
            _run_sequential_check(
                repo_root=repo_root,
                failed_ids=failed_ids,
                max_checks=args.max_sequential_check,
                python_exe=python_exe,
                out_dir=out_dir,
                shard_timeout_s=float(args.shard_timeout),
                env=env,
            )
        return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
