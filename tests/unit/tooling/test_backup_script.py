"""Hermetic unit tests for root `./backup` wrapper and `scripts/backup.py`."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tarfile

import pytest

from scripts.backup import BackupConfig, main, run_backup, verify_backup_archive

REPO_ROOT = Path(__file__).resolve().parents[3]
SECRET_VALUE = "never_print_this_value"
ALT_SECRET_VALUE = "never_print_alt_secret"

_TEST_GITIGNORE = """
.env
.env.*
!.env.example
config.yaml
data/
.sessions/
.browser_profile/
logs/
state/
backups/
scripts/instances.json
notebooks/metadata/config_optimizer_result.json
.venv/
frontend/node_modules/
frontend/dist/
frontend/.vite/
backend/ui/app.js
backend/ui/styles.css
backend/ui/index.html
__pycache__/
*.pyc
.pytest_cache/
.mypy_cache/
.ruff_cache/
.coverage
htmlcov/
build/
dist/
*.egg-info/
.ipynb_checkpoints/
""".lstrip()


def _git(repo: Path, *args: str) -> None:
    proc = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"git {' '.join(args)} failed: {proc.stderr}"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _build_fixture_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "Backup Tester")

    # Tracked files.
    _write(repo / ".gitignore", _TEST_GITIGNORE)
    _write(repo / "README.md", "# Demo\nline1\n")
    _write(repo / ".env.example", "SECRET_TOKEN=changeme\n")
    _write(repo / "notebooks/metadata/buildings.json", '{"b1": "Pig iron mine"}\n')
    _git(repo, "add", ".gitignore", "README.md", ".env.example", "notebooks/metadata/buildings.json")
    _git(repo, "commit", "-m", "initial")

    # Uncommitted tracked modification (should land in meta/git_diff.patch).
    _write(repo / "README.md", "# Demo\nline1\nlocal-tracked-change\n")

    # Non-git secrets, config, state, browser profile, metadata, and custom untracked file.
    _write(repo / ".env", f"SECRET_TOKEN={SECRET_VALUE}\n")
    _write(repo / ".env.alt", f"ALT_TOKEN={ALT_SECRET_VALUE}\n")
    _write(repo / "config.yaml", "planner_mode: ai_planner\n")
    _write(repo / "data/state.json", '{"planets": 14}\n')
    _write(repo / "data/hardlink_a.dat", "shared-inode-content-for-pg-and-leveldb\n" * 6)
    os.link(repo / "data/hardlink_a.dat", repo / "data/hardlink_b.dat")
    _write(repo / "data/browser_profile/Cookies", "sqlite-cookie-bytes\n")
    _write(repo / ".browser_profile/LocalState", '{"profile": "ok"}\n')
    _write(repo / "notebooks/metadata/config_optimizer_result.json", '{"ships_per_month": 30000}\n')
    _write(repo / "my_local_notes.txt", "keep these local notes\n")

    # Dangling symlink (Chrome SingletonLock pattern) + FIFO named pipe (socket/FIFO exclusion).
    os.symlink("fakehost-99999", repo / "data/browser_profile/SingletonLock")
    os.mkfifo(repo / "data/browser_profile/SingletonFifo")
    sock_path = repo / "data/s.sock"
    if len(str(sock_path).encode("utf-8")) < 100:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.bind(str(sock_path))
        finally:
            sock.close()

    # Regenerable caches & build artifacts (MUST all be excluded).
    _write(repo / ".venv/x", "venv-file\n")
    _write(repo / "frontend/node_modules/y", "node-module\n")
    _write(repo / "frontend/dist/app.js", "dist-js\n")
    _write(repo / "frontend/.vite/deps.json", "{}\n")
    _write(repo / "__pycache__/z.pyc", "bytecode\n")
    _write(repo / "backend/__pycache__/mod.pyc", "bytecode\n")
    _write(repo / ".mypy_cache/m", "mypy\n")
    _write(repo / ".pytest_cache/p", "pytest\n")
    _write(repo / ".ruff_cache/r", "ruff\n")
    _write(repo / "backend/ui/app.js", "built-ui\n")
    _write(repo / "backend/ui/styles.css", "built-css\n")
    _write(repo / "backend/ui/index.html", "built-html\n")
    _write(repo / ".coverage", "cov\n")
    _write(repo / "htmlcov/index.html", "cov-html\n")
    _write(repo / "build/out.o", "obj\n")
    _write(repo / "dist/pkg.whl", "whl\n")
    _write(repo / "demo.egg-info/PKG-INFO", "egg\n")
    _write(repo / ".ipynb_checkpoints/nb.ipynb", "{}\n")
    _write(repo / "backups/stale.tar.gz", "old\n")
    return repo


def test_dry_run_lists_non_git_skips_caches_creates_no_archive_and_never_prints_secrets(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """--dry-run lists non-git items, skips caches & tracked files, writes nothing, and leaks no secret."""
    repo = _build_fixture_repo(tmp_path)
    out_file = tmp_path / "out" / "should_not_exist.tar.gz"

    rc = main(["--repo-root", str(repo), "--out", str(out_file), "--dry-run", "--no-pg-dump"])
    captured = capsys.readouterr()
    combined = captured.out + captured.err

    assert rc == 0
    assert not out_file.exists()
    assert SECRET_VALUE not in combined
    assert ALT_SECRET_VALUE not in combined
    for expected in (
        ".env",
        ".env.alt",
        "config.yaml",
        "data/state.json",
        "data/browser_profile/Cookies",
        "notebooks/metadata/config_optimizer_result.json",
        "my_local_notes.txt",
    ):
        assert f"+ {expected}" in captured.out
    for forbidden in (
        ".venv",
        "node_modules",
        "__pycache__",
        ".mypy_cache",
        "backend/ui/app.js",
        ".env.example",
        "notebooks/metadata/buildings.json",
    ):
        assert f"+ {forbidden}" not in captured.out


def test_real_backup_with_verify_extra_pg_dumps_and_include_extra(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Real run with --verify + --extra-pg-dump-dir creates 0600 tar.gz with manifest, restore doc, and zero caches."""
    repo = _build_fixture_repo(tmp_path)
    pg_dir = tmp_path / "pre_dumps"
    pg_dir.mkdir()
    _write(pg_dir / "globals.sql", "-- dummy globals\n")
    real_dump = tmp_path / "real_spaceinvasion.dump"
    real_dump.write_bytes(b"PGDMP_TEST_BYTES_123456")
    os.symlink(real_dump, pg_dir / "spaceinvasion.dump")

    extra_note = tmp_path / "external_note.txt"
    _write(extra_note, "extra local operator file\n")

    out_dir = tmp_path / "backup_out"
    out_file = out_dir / "custom_backup.tar.gz"
    rc = main(
        [
            "--repo-root",
            str(repo),
            "--out",
            str(out_file),
            "--verify",
            "--extra-pg-dump-dir",
            str(pg_dir),
            "--include-extra",
            str(extra_note),
        ]
    )
    captured = capsys.readouterr()
    combined = captured.out + captured.err

    assert rc == 0
    assert out_file.is_file()
    assert (out_dir.stat().st_mode & 0o777) == 0o700
    assert (out_file.stat().st_mode & 0o777) == 0o600
    assert SECRET_VALUE not in combined
    assert ALT_SECRET_VALUE not in combined
    assert "[verify] OK" in captured.out

    with tarfile.open(out_file, "r:gz") as tf:
        names = set(tf.getnames())
        for required in (
            ".env",
            ".env.alt",
            "config.yaml",
            "data/state.json",
            "data/hardlink_a.dat",
            "data/hardlink_b.dat",
            "data/browser_profile/Cookies",
            "data/browser_profile/SingletonLock",
            ".browser_profile/LocalState",
            "notebooks/metadata/config_optimizer_result.json",
            "my_local_notes.txt",
            "pg_dumps/globals.sql",
            "pg_dumps/spaceinvasion.dump",
            "extra/external_note.txt",
            "meta/MANIFEST.json",
            "meta/RESTORE.md",
            "meta/git_status.txt",
            "meta/git_diff.patch",
        ):
            assert required in names, f"Missing expected archive member: {required}"

        for forbidden_substr in (
            ".venv",
            "node_modules",
            "__pycache__",
            ".mypy_cache",
            ".pytest_cache",
            ".ruff_cache",
            "backend/ui/app.js",
            "backend/ui/styles.css",
            "backend/ui/index.html",
            ".coverage",
            "htmlcov",
            "egg-info",
            ".ipynb_checkpoints",
            "SingletonFifo",
            "s.sock",
            ".env.example",
            "notebooks/metadata/buildings.json",
        ):
            assert not any(forbidden_substr in n for n in names), f"Forbidden member leaked: {forbidden_substr}"

        # Symlink preserved without following dangling target; hardlink preserved as LNKTYPE; symlinked dump bundled as bytes.
        lock_info = tf.getmember("data/browser_profile/SingletonLock")
        assert lock_info.issym()
        assert lock_info.linkname == "fakehost-99999"

        hl_info = tf.getmember("data/hardlink_b.dat")
        assert hl_info.islnk()
        assert hl_info.linkname == "data/hardlink_a.dat"

        dump_info = tf.getmember("pg_dumps/spaceinvasion.dump")
        assert dump_info.isfile()
        dump_fh = tf.extractfile(dump_info)
        assert dump_fh is not None and dump_fh.read() == b"PGDMP_TEST_BYTES_123456"

        # Manifest and tracked-file diff contents.
        manifest_fh = tf.extractfile("meta/MANIFEST.json")
        assert manifest_fh is not None
        manifest = json.loads(manifest_fh.read().decode("utf-8"))
        hl_entries = [e for e in manifest["entries"] if e["arcname"] == "data/hardlink_b.dat"]
        assert len(hl_entries) == 1
        assert hl_entries[0]["kind"] == "hardlink"
        assert hl_entries[0]["linkname"] == "data/hardlink_a.dat"
        assert manifest["pg_dump_mode"] == "extra_dir"
        assert manifest["used_podman_unshare"] is False
        assert manifest["git_dirty"] is True
        assert len(str(manifest["git_head"])) == 40
        assert isinstance(manifest["entries"], list) and len(manifest["entries"]) >= 12
        assert isinstance(manifest["excluded_cache_paths"], list) and len(manifest["excluded_cache_paths"]) >= 5

        diff_fh = tf.extractfile("meta/git_diff.patch")
        assert diff_fh is not None
        diff_text = diff_fh.read().decode("utf-8")
        assert "local-tracked-change" in diff_text
        assert SECRET_VALUE not in diff_text

        restore_fh = tf.extractfile("meta/RESTORE.md")
        assert restore_fh is not None
        restore_text = restore_fh.read().decode("utf-8")
        assert "podman unshare" in restore_text
        assert "pg_restore" in restore_text
        assert "chmod 600 .env" in restore_text

    # Verify catches overly loose archive permissions.
    os.chmod(out_file, 0o644)
    bad_verify = verify_backup_archive(out_file)
    assert not bad_verify.ok
    assert any("0o600" in err for err in bad_verify.errors)


def test_no_browser_profile_excludes_both_profile_locations(tmp_path: Path) -> None:
    """--no-browser-profile excludes both `data/browser_profile` and `.browser_profile` while keeping other data."""
    repo = _build_fixture_repo(tmp_path)
    out_file = tmp_path / "out" / "no_profile.tar.gz"

    res = run_backup(
        BackupConfig(
            repo_root=repo,
            out_path=out_file,
            verify=True,
            include_browser_profile=False,
            no_pg_dump=True,
        )
    )
    assert res.verification is not None and res.verification.ok
    assert res.pg_dump_mode == "disabled"
    with tarfile.open(out_file, "r:gz") as tf:
        names = set(tf.getnames())
    assert ".env" in names
    assert "data/state.json" in names
    assert "my_local_notes.txt" in names
    assert not any("browser_profile" in n for n in names)


def test_root_backup_wrapper_dry_run_executes_cleanly(tmp_path: Path) -> None:
    """Executable root `./backup` wrapper runs via subprocess cleanly and never prints secrets."""
    wrapper = REPO_ROOT / "backup"
    assert wrapper.is_file()
    assert os.access(wrapper, os.X_OK)

    repo = _build_fixture_repo(tmp_path)
    out_file = tmp_path / "wrapper_out" / "dry.tar.gz"
    proc = subprocess.run(
        [str(wrapper), "--repo-root", str(repo), "--out", str(out_file), "--dry-run", "--no-pg-dump"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"./backup failed: {proc.stderr}"
    assert not out_file.exists()
    assert "+ .env" in proc.stdout
    assert "+ data/state.json" in proc.stdout
    assert SECRET_VALUE not in (proc.stdout + proc.stderr)
    assert ALT_SECRET_VALUE not in (proc.stdout + proc.stderr)


def test_unreadable_subuid_fallback_warns_without_crashing_when_podman_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When a path is unreadable (e.g. subuid `data/postgres`) and `podman` is absent, warn and archive the rest."""
    repo = _build_fixture_repo(tmp_path)
    pg_data = repo / "data/postgres"
    pg_data.mkdir(parents=True)
    _write(pg_data / "PG_VERSION", "16\n")
    os.chmod(pg_data, 0o000)
    monkeypatch.setattr(shutil, "which", lambda _cmd: None)
    out_file = tmp_path / "out" / "fallback.tar.gz"
    try:
        res = run_backup(
            BackupConfig(
                repo_root=repo,
                out_path=out_file,
                verify=True,
                no_pg_dump=True,
            )
        )
    finally:
        os.chmod(pg_data, 0o700)

    assert res.verification is not None and res.verification.ok
    assert res.used_podman_unshare is False
    # If running as root inside userns (uid=0), chmod 000 stays readable; on normal UID, warning is recorded.
    if os.geteuid() != 0:
        assert any("podman" in w.lower() for w in res.warnings)
        assert "data/postgres" not in res.included_paths
        with tarfile.open(out_file, "r:gz") as tf_chk:
            mf_fh = tf_chk.extractfile("meta/MANIFEST.json")
            assert mf_fh is not None
            mf = json.loads(mf_fh.read().decode("utf-8"))
            assert "data/postgres" not in mf["included_paths"]
    with tarfile.open(out_file, "r:gz") as tf:
        names = set(tf.getnames())
    assert ".env" in names
    assert "data/state.json" in names


def test_real_podman_unshare_archives_subuid_owned_postgres_dir(tmp_path: Path) -> None:
    """Real rootless `podman unshare` archives subuid-owned `data/postgres` preserving container uid/mode."""
    podman = shutil.which("podman")
    if not podman or os.geteuid() == 0:
        pytest.skip("Requires non-root host UID with podman installed.")

    repo = _build_fixture_repo(tmp_path)
    pg_dir = repo / "data/postgres/pgdata"
    pg_dir.mkdir(parents=True)
    _write(pg_dir / "PG_VERSION", "16\n")
    os.link(pg_dir / "PG_VERSION", pg_dir / "PG_VERSION.hl")
    os.chmod(pg_dir, 0o700)
    chown_proc = subprocess.run(
        [podman, "unshare", "chown", "-R", "70:70", str(repo / "data/postgres")],
        capture_output=True,
        text=True,
        check=False,
    )
    if chown_proc.returncode != 0:
        pytest.skip(f"podman unshare chown unavailable: {chown_proc.stderr.strip()}")

    out_file = tmp_path / "out" / "subuid_backup.tar.gz"
    try:
        res = run_backup(
            BackupConfig(
                repo_root=repo,
                out_path=out_file,
                verify=True,
                no_pg_dump=True,
            )
        )
    finally:
        subprocess.run(
            [podman, "unshare", "rm", "-rf", str(repo / "data/postgres")],
            capture_output=True,
            check=False,
        )

    assert res.used_podman_unshare is True
    assert res.verification is not None and res.verification.ok
    with tarfile.open(out_file, "r:gz") as tf:
        names = set(tf.getnames())
        assert "data/postgres/pgdata" in names
        assert "data/postgres/pgdata/PG_VERSION" in names
        assert "data/postgres/pgdata/PG_VERSION.hl" in names
        assert tf.getmember("data/postgres/pgdata/PG_VERSION.hl").islnk()
        pgdata_member = tf.getmember("data/postgres/pgdata")
        assert pgdata_member.isdir()
        assert pgdata_member.uid == 70 and pgdata_member.gid == 70
        assert (pgdata_member.mode & 0o777) == 0o700
        ver_fh = tf.extractfile("data/postgres/pgdata/PG_VERSION")
        assert ver_fh is not None and ver_fh.read() == b"16\n"
