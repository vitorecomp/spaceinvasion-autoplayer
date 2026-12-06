"""PostgreSQL logical dump collection, RESTORE.md rendering, and archive verification for `scripts/backup.py`."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tarfile
from typing import IO

_HASH_CHUNK_BYTES: int = 1024 * 1024
_PG_DUMP_EXTS: tuple[str, ...] = (".dump", ".sql")


@dataclass(frozen=True)
class PgDumpOutcome:
    """Result of collecting logical PostgreSQL dumps into a staging directory."""

    mode: str
    files: tuple[tuple[Path, str], ...]  # (local_path, arcname_under_pg_dumps)
    warnings: tuple[str, ...]


@dataclass(frozen=True)
class VerificationResult:
    """Summary returned by ``verify_backup_archive``."""

    ok: bool
    entries_verified: int
    archive_sha256: str
    errors: tuple[str, ...]


def _podman_container_running(podman: str, container_name: str) -> bool:
    proc = subprocess.run(
        [podman, "inspect", "--format", "{{.State.Running}}", container_name],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode == 0 and proc.stdout.strip().lower() == "true"


def _verify_pg_dump_custom(podman: str, container_name: str, dump_path: Path) -> bool:
    host_restore = shutil.which("pg_restore")
    if host_restore:
        proc = subprocess.run(
            [host_restore, "--list", str(dump_path)],
            capture_output=True,
            check=False,
        )
        return proc.returncode == 0
    with dump_path.open("rb") as fh:
        proc = subprocess.run(
            [podman, "exec", "-i", container_name, "pg_restore", "--list"],
            stdin=fh,
            capture_output=True,
            check=False,
        )
    return proc.returncode == 0


def _collect_extra_pg_dumps(extra_dir: Path) -> PgDumpOutcome:
    if not extra_dir.is_dir():
        raise FileNotFoundError(f"--extra-pg-dump-dir does not exist or is not a directory: {extra_dir}")
    collected: list[tuple[Path, str]] = []
    for item in sorted(extra_dir.iterdir(), key=lambda p: p.name):
        if item.is_file() and item.suffix.lower() in _PG_DUMP_EXTS:
            collected.append((item.resolve(), f"pg_dumps/{item.name}"))
    warnings = () if collected else (f"--extra-pg-dump-dir '{extra_dir}' contained no .dump/.sql files.",)
    return PgDumpOutcome(mode="extra_dir", files=tuple(collected), warnings=warnings)


def _collect_live_container_pg_dumps(container_name: str, staging_dir: Path) -> PgDumpOutcome:
    podman = shutil.which("podman")
    if not podman:
        return PgDumpOutcome(
            mode="skipped_no_podman",
            files=(),
            warnings=("`podman` not found on PATH; skipped live PostgreSQL logical dumps.",),
        )
    if not _podman_container_running(podman, container_name):
        return PgDumpOutcome(
            mode="skipped_container_not_running",
            files=(),
            warnings=(f"Container '{container_name}' is not running; skipped live PostgreSQL logical dumps.",),
        )

    dump_dir = staging_dir / "pg_dumps"
    dump_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    warnings: list[str] = []
    files: list[tuple[Path, str]] = []

    globals_path = dump_dir / "globals.sql"
    with globals_path.open("wb") as fh:
        g_proc = subprocess.run(
            [
                podman,
                "exec",
                container_name,
                "sh",
                "-lc",
                'pg_dumpall -U "${POSTGRES_USER:-spaceinvasion}" --globals-only',
            ],
            stdout=fh,
            stderr=subprocess.PIPE,
            check=False,
        )
    if g_proc.returncode == 0:
        files.append((globals_path, "pg_dumps/globals.sql"))
    else:
        globals_path.unlink(missing_ok=True)
        warnings.append(f"pg_dumpall --globals-only failed (rc={g_proc.returncode}).")

    list_proc = subprocess.run(
        [
            podman,
            "exec",
            container_name,
            "sh",
            "-lc",
            'psql -U "${POSTGRES_USER:-spaceinvasion}" -d postgres -Atc '
            '"SELECT datname FROM pg_database WHERE datistemplate = false AND datallowconn = true ORDER BY datname;"',
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if list_proc.returncode != 0:
        warnings.append(f"Failed to enumerate databases in '{container_name}' (rc={list_proc.returncode}).")
        return PgDumpOutcome(mode="container_live_partial", files=tuple(files), warnings=tuple(warnings))

    db_names = [line.strip() for line in list_proc.stdout.splitlines() if line.strip()]
    for db_name in db_names:
        safe_name = "".join(ch if (ch.isalnum() or ch in ("_", "-", ".")) else "_" for ch in db_name)
        dump_path = dump_dir / f"{safe_name}.dump"
        with dump_path.open("wb") as fh:
            d_proc = subprocess.run(
                [
                    podman,
                    "exec",
                    container_name,
                    "sh",
                    "-lc",
                    'pg_dump -U "${POSTGRES_USER:-spaceinvasion}" -Fc "$1"',
                    "sh",
                    db_name,
                ],
                stdout=fh,
                stderr=subprocess.PIPE,
                check=False,
            )
        if d_proc.returncode != 0:
            dump_path.unlink(missing_ok=True)
            warnings.append(f"pg_dump failed for database '{db_name}' (rc={d_proc.returncode}).")
            continue
        if not _verify_pg_dump_custom(podman, container_name, dump_path):
            warnings.append(f"pg_restore --list verification failed for database '{db_name}'.")
        files.append((dump_path, f"pg_dumps/{safe_name}.dump"))

    mode = "container_live" if files else "container_live_failed"
    return PgDumpOutcome(mode=mode, files=tuple(files), warnings=tuple(warnings))


def collect_pg_dumps(
    *,
    no_pg_dump: bool,
    extra_pg_dump_dir: Path | None,
    container_name: str,
    staging_dir: Path,
) -> PgDumpOutcome:
    """Collect PostgreSQL logical dumps from ``--extra-pg-dump-dir`` or a running container."""
    if extra_pg_dump_dir is not None:
        return _collect_extra_pg_dumps(extra_pg_dump_dir)
    if no_pg_dump:
        return PgDumpOutcome(mode="disabled", files=(), warnings=())
    return _collect_live_container_pg_dumps(container_name, staging_dir)


def build_manifest_bytes(
    *,
    created_utc: str,
    repo_root: Path,
    git_head: str,
    git_branch: str,
    git_dirty: bool,
    pg_dump_mode: str,
    used_podman_unshare: bool,
    included_paths: Sequence[str],
    excluded_cache_paths: Sequence[str],
    entries: Sequence[dict[str, object]],
    warnings: Sequence[str],
) -> bytes:
    """Serialize ``meta/MANIFEST.json`` deterministically as UTF-8 bytes."""
    manifest: dict[str, object] = {
        "schema_version": 1,
        "created_utc": created_utc,
        "repo_root": str(repo_root),
        "git_head": git_head,
        "git_branch": git_branch,
        "git_dirty": git_dirty,
        "pg_dump_mode": pg_dump_mode,
        "used_podman_unshare": used_podman_unshare,
        "included_paths": list(included_paths),
        "excluded_cache_paths": list(excluded_cache_paths),
        "entries": list(entries),
        "warnings": list(warnings),
    }
    return (json.dumps(manifest, indent=2, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")


def render_restore_markdown(
    *,
    created_utc: str,
    git_head: str,
    git_branch: str,
    pg_dump_mode: str,
    used_podman_unshare: bool,
    pg_dump_arcnames: Sequence[str],
) -> str:
    """Render concise, copy-pasteable ``meta/RESTORE.md`` instructions for full host or new-machine restore."""
    dump_list = "\n".join(f"- `{name}`" for name in pg_dump_arcnames) if pg_dump_arcnames else "- *(none bundled)*"
    subuid_note = (
        "Yes — `data/postgres` was archived via `podman unshare` preserving subuid ownership."
        if used_podman_unshare
        else "No — all workspace paths were readable from host UID."
    )
    return f"""# SpaceInvasion Autoplayer — Backup Restore Runbook

- **Created (UTC):** `{created_utc}`
- **Git HEAD:** `{git_head or "(unknown)"}` (`{git_branch or "(unknown)"}`)
- **PostgreSQL dump mode:** `{pg_dump_mode}`
- **Used `podman unshare`:** {subuid_note}

## Bundled PostgreSQL logical dumps
{dump_list}

## 1. Clone / checkout repository at matching commit
```bash
git clone <repo-url> spaceinvasion-autoplayer
cd spaceinvasion-autoplayer
git checkout {git_head or "main"}
# Optional: apply any uncommitted tracked-file changes saved in meta/git_diff.patch
```

## 2. Extract non-git files into repository root
Keep permissions strict (`umask 077`). If restoring `data/postgres/` directly on the same host userns,
extract `data/postgres` via `podman unshare` so PostgreSQL subuid ownership is preserved:

```bash
umask 077
# Extract everything except archive metadata and cold data/postgres:
tar -xzf /path/to/backup.tar.gz --exclude='meta/*' --exclude='pg_dumps/*' --exclude='extra/*' --exclude='data/postgres*'
chmod 600 .env .env.* 2>/dev/null || true

# Option A — Restore cold data/postgres directory directly (same PG 16 major version):
podman unshare tar -xzf /path/to/backup.tar.gz data/postgres
```

## 3. Option B — Portable logical PostgreSQL restore (recommended across hosts)
Start only PostgreSQL first, then restore `pg_dumps/globals.sql` and each `pg_dumps/<db>.dump`:

```bash
podman-compose up -d postgres
mkdir -p /tmp/si_restore_pg && chmod 700 /tmp/si_restore_pg
tar -xzf /path/to/backup.tar.gz -C /tmp/si_restore_pg pg_dumps

# Inspect globals/users and restore databases:
podman exec -i spaceinvasion_postgres sh -lc 'psql -U "${{POSTGRES_USER:-spaceinvasion}}" -d postgres' < /tmp/si_restore_pg/pg_dumps/globals.sql
for f in /tmp/si_restore_pg/pg_dumps/*.dump; do
  db="$(basename "$f" .dump)"
  podman exec spaceinvasion_postgres sh -lc 'createdb -U "${{POSTGRES_USER:-spaceinvasion}}" "$1" 2>/dev/null || true' sh "$db"
  podman exec -i spaceinvasion_postgres sh -lc 'pg_restore -U "${{POSTGRES_USER:-spaceinvasion}}" -d "$1" --clean --if-exists --no-owner' sh "$db" < "$f"
done
rm -rf /tmp/si_restore_pg
```

## 4. Boot the full stack & verify
```bash
podman-compose up -d --build
curl -s http://127.0.0.1:8787/health
```
"""


def _hash_stream(fh: IO[bytes]) -> tuple[int, str]:
    digest = hashlib.sha256()
    total = 0
    while chunk := fh.read(_HASH_CHUNK_BYTES):
        total += len(chunk)
        digest.update(chunk)
    return total, digest.hexdigest()


def verify_backup_archive(archive_path: Path) -> VerificationResult:
    """Read back a backup ``.tar.gz`` and verify permissions, metadata, and SHA-256 of every manifest file."""
    errors: list[str] = []
    if not archive_path.is_file():
        return VerificationResult(ok=False, entries_verified=0, archive_sha256="", errors=("Archive file missing.",))

    mode = archive_path.stat().st_mode & 0o777
    if mode != 0o600:
        errors.append(f"Expected archive mode 0o600, found {oct(mode)}.")

    arch_digest = hashlib.sha256()
    with archive_path.open("rb") as afh:
        while chunk := afh.read(_HASH_CHUNK_BYTES):
            arch_digest.update(chunk)
    archive_sha256 = arch_digest.hexdigest()

    verified = 0
    try:
        with tarfile.open(archive_path, "r:gz") as tf:
            members = {m.name: m for m in tf.getmembers()}
            if "meta/MANIFEST.json" not in members:
                errors.append("Missing required member 'meta/MANIFEST.json'.")
                return VerificationResult(False, 0, archive_sha256, tuple(errors))
            if "meta/RESTORE.md" not in members:
                errors.append("Missing required member 'meta/RESTORE.md'.")
            m_fh = tf.extractfile(members["meta/MANIFEST.json"])
            if m_fh is None:
                errors.append("Unable to extract 'meta/MANIFEST.json'.")
                return VerificationResult(False, 0, archive_sha256, tuple(errors))
            manifest = json.loads(m_fh.read().decode("utf-8"))
            raw_entries = manifest.get("entries")
            if not isinstance(raw_entries, list):
                errors.append("Manifest 'entries' field is missing or not a list.")
                return VerificationResult(False, 0, archive_sha256, tuple(errors))
            for entry in raw_entries:
                if not isinstance(entry, dict):
                    continue
                arcname = str(entry.get("arcname") or "")
                kind = str(entry.get("kind") or "file")
                member = members.get(arcname)
                if member is None:
                    errors.append(f"Manifest entry missing from archive: {arcname}")
                    continue
                if kind == "hardlink":
                    if not member.islnk():
                        errors.append(f"Expected hardlink member for {arcname}")
                        continue
                    exp_target = str(entry.get("linkname") or member.linkname or "")
                    if not exp_target or member.linkname != exp_target or exp_target not in members:
                        errors.append(f"Invalid hardlink target for {arcname}: {member.linkname!r}")
                        continue
                elif kind == "file":
                    efh = tf.extractfile(member)
                    if efh is None:
                        errors.append(f"Unreadable regular file member: {arcname}")
                        continue
                    size_actual, sha_actual = _hash_stream(efh)
                    exp_size = int(entry.get("size_bytes", -1))
                    exp_sha = str(entry.get("sha256") or "")
                    if size_actual != exp_size:
                        errors.append(f"Size mismatch for {arcname}: {size_actual} != {exp_size}")
                        continue
                    if exp_sha and sha_actual != exp_sha:
                        errors.append(f"SHA-256 mismatch for {arcname}")
                        continue
                verified += 1
    except (OSError, tarfile.TarError, ValueError) as exc:
        errors.append(f"Archive read/parse error: {exc}")

    return VerificationResult(
        ok=not errors,
        entries_verified=verified,
        archive_sha256=archive_sha256,
        errors=tuple(errors),
    )
