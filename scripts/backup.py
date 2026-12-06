#!/usr/bin/env python3
"""Archive all non-git SpaceInvasion state, secrets, browser profiles, and PostgreSQL dumps into a 0600 tar.gz."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from dataclasses import dataclass
import datetime as dt
import os
from pathlib import Path
import sys
import tarfile
import tempfile

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from backend.core.env import get_env  # noqa: E402
from scripts._backup_helpers import (  # noqa: E402
    DEFAULT_BACKUP_DIR_NAME,
    DiscoveryResult,
    collect_git_metadata,
    discover_non_git_paths,
)
from scripts._backup_pg import (  # noqa: E402
    VerificationResult,
    collect_pg_dumps,
    verify_backup_archive,
)
from scripts._backup_tar import (  # noqa: E402
    pack_subuid_paths_via_podman,
    populate_archive_tar,
    sha256_file,
)


@dataclass(frozen=True)
class BackupConfig:
    """Resolved runtime configuration for one backup run."""

    repo_root: Path
    out_path: Path
    dry_run: bool = False
    verify: bool = False
    include_browser_profile: bool = True
    no_pg_dump: bool = False
    extra_pg_dump_dir: Path | None = None
    include_extra: tuple[Path, ...] = ()
    container_name: str = "spaceinvasion_postgres"


@dataclass(frozen=True)
class BackupResult:
    """Structured outcome of ``run_backup``."""

    archive_path: Path
    dry_run: bool
    included_paths: tuple[str, ...]
    excluded_cache_paths: tuple[str, ...]
    pg_dump_mode: str
    used_podman_unshare: bool
    entries_count: int
    archive_size_bytes: int
    archive_sha256: str
    warnings: tuple[str, ...]
    verification: VerificationResult | None = None


def _emit(line: str, *, err: bool = False) -> None:
    stream = sys.stderr if err else sys.stdout
    stream.write(f"{line}\n")


def default_container_name() -> str:
    """Return default PostgreSQL container name from ``SPACEINVASION_INSTANCE``."""
    inst = get_env("SPACEINVASION_INSTANCE", "spaceinvasion").strip() or "spaceinvasion"
    return f"{inst}_postgres"


def resolve_output_path(out: str | None, out_dir: str | None, *, now_utc: dt.datetime | None = None) -> Path:
    """Resolve the destination ``.tar.gz`` path (outside the repository by default)."""
    if out:
        return Path(out).expanduser().resolve(strict=False)
    stamp = (now_utc or dt.datetime.now(dt.timezone.utc)).strftime("%Y%m%d-%H%M%S")
    base_dir = (
        Path(out_dir).expanduser().resolve(strict=False)
        if out_dir
        else (Path.home() / DEFAULT_BACKUP_DIR_NAME).resolve(strict=False)
    )
    return base_dir / f"spaceinvasion-backup-{stamp}.tar.gz"


def _write_archive(cfg: BackupConfig, discovery: DiscoveryResult, *, created_utc: str) -> BackupResult:
    git_meta = collect_git_metadata(cfg.repo_root)
    warnings: list[str] = [*git_meta.warnings, *discovery.warnings]
    out_dir = cfg.out_path.parent
    out_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(out_dir, 0o700)

    entries: list[dict[str, object]] = []
    used_podman_unshare = False
    with tempfile.TemporaryDirectory(prefix="si_backup_stage_") as stage_raw:
        staging_dir = Path(stage_raw)
        os.chmod(staging_dir, 0o700)
        pg_outcome = collect_pg_dumps(
            no_pg_dump=cfg.no_pg_dump,
            extra_pg_dump_dir=cfg.extra_pg_dump_dir,
            container_name=cfg.container_name,
            staging_dir=staging_dir,
        )
        warnings.extend(pg_outcome.warnings)

        sub_tar, sub_entries, sub_warnings = pack_subuid_paths_via_podman(
            cfg.repo_root,
            discovery.unreadable_paths,
            staging_dir,
            include_browser_profile=cfg.include_browser_profile,
        )
        warnings.extend(sub_warnings)
        if sub_tar is not None:
            used_podman_unshare = True

        tmp_fd, tmp_name = tempfile.mkstemp(prefix=".backup_tmp_", suffix=".tar.gz", dir=str(out_dir))
        os.close(tmp_fd)
        tmp_archive = Path(tmp_name)
        os.chmod(tmp_archive, 0o600)
        try:
            with tarfile.open(tmp_archive, "w:gz") as tf:
                included_paths = populate_archive_tar(
                    tf,
                    repo_root=cfg.repo_root,
                    discovery=discovery,
                    include_extra=cfg.include_extra,
                    created_utc=created_utc,
                    git_head=git_meta.head,
                    git_branch=git_meta.branch,
                    git_dirty=git_meta.dirty,
                    git_status_text=git_meta.status_text,
                    git_diff_patch=git_meta.diff_patch,
                    pg_mode=pg_outcome.mode,
                    pg_files=pg_outcome.files,
                    sub_tar=sub_tar,
                    sub_entries=sub_entries,
                    used_podman_unshare=used_podman_unshare,
                    entries=entries,
                    warnings=warnings,
                )
            os.chmod(tmp_archive, 0o600)
            os.replace(tmp_archive, cfg.out_path)
            os.chmod(cfg.out_path, 0o600)
        except (OSError, tarfile.TarError, ValueError):
            tmp_archive.unlink(missing_ok=True)
            raise

    archive_size = int(cfg.out_path.stat().st_size)
    archive_sha = sha256_file(cfg.out_path)
    verification = verify_backup_archive(cfg.out_path) if cfg.verify else None
    return BackupResult(
        archive_path=cfg.out_path,
        dry_run=False,
        included_paths=tuple(included_paths),
        excluded_cache_paths=discovery.excluded_cache_paths,
        pg_dump_mode=pg_outcome.mode,
        used_podman_unshare=used_podman_unshare,
        entries_count=len(entries),
        archive_size_bytes=archive_size,
        archive_sha256=archive_sha,
        warnings=tuple(warnings),
        verification=verification,
    )


def run_backup(cfg: BackupConfig) -> BackupResult:
    """Discover non-git workspace state and create (or dry-run) a ``0600`` backup archive."""
    os.umask(0o077)
    repo_root = cfg.repo_root.resolve()
    discovery = discover_non_git_paths(
        repo_root,
        include_browser_profile=cfg.include_browser_profile,
        out_path=cfg.out_path,
    )
    if cfg.dry_run:
        all_inc = tuple(sorted({*discovery.readable_paths, *discovery.unreadable_paths}))
        pg_mode = "extra_dir" if cfg.extra_pg_dump_dir is not None else ("disabled" if cfg.no_pg_dump else "planned")
        return BackupResult(
            archive_path=cfg.out_path,
            dry_run=True,
            included_paths=all_inc,
            excluded_cache_paths=discovery.excluded_cache_paths,
            pg_dump_mode=pg_mode,
            used_podman_unshare=bool(discovery.unreadable_paths),
            entries_count=len(all_inc),
            archive_size_bytes=0,
            archive_sha256="",
            warnings=discovery.warnings,
            verification=None,
        )

    created_utc = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    resolved_cfg = BackupConfig(
        repo_root=repo_root,
        out_path=cfg.out_path,
        dry_run=False,
        verify=cfg.verify,
        include_browser_profile=cfg.include_browser_profile,
        no_pg_dump=cfg.no_pg_dump,
        extra_pg_dump_dir=cfg.extra_pg_dump_dir,
        include_extra=cfg.include_extra,
        container_name=cfg.container_name,
    )
    return _write_archive(resolved_cfg, discovery, created_utc=created_utc)


def build_arg_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for ``./backup`` / ``scripts/backup.py``."""
    parser = argparse.ArgumentParser(
        description="Backup all non-git SpaceInvasion files, secrets, profiles, and PostgreSQL dumps."
    )
    parser.add_argument("--out", default=None, help="Explicit destination .tar.gz file path.")
    parser.add_argument(
        "--out-dir",
        default=None,
        help=f"Destination directory for timestamped archive (default: ~/{DEFAULT_BACKUP_DIR_NAME}).",
    )
    parser.add_argument("--dry-run", action="store_true", help="List non-git paths to archive without writing files.")
    parser.add_argument("--verify", action="store_true", help="Verify archive readability, permissions, and SHA-256.")
    parser.add_argument(
        "--no-browser-profile",
        action="store_true",
        help="Exclude .browser_profile and data/browser_profile from the archive.",
    )
    parser.add_argument("--no-pg-dump", action="store_true", help="Skip live PostgreSQL container logical dumps.")
    parser.add_argument(
        "--extra-pg-dump-dir",
        default=None,
        help="Directory of pre-captured .dump/.sql files to bundle under pg_dumps/.",
    )
    parser.add_argument(
        "--include-extra",
        action="append",
        default=[],
        help="Additional local file or directory to bundle under extra/ (repeatable).",
    )
    parser.add_argument(
        "--container-name",
        default=None,
        help="PostgreSQL container name (default: ${SPACEINVASION_INSTANCE:-spaceinvasion}_postgres).",
    )
    parser.add_argument("--repo-root", default=None, help="Repository root to back up (default: this repo).")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint returning 0 on success and non-zero on failure."""
    os.umask(0o077)
    args = build_arg_parser().parse_args(argv)
    repo_root = Path(args.repo_root).expanduser().resolve() if args.repo_root else _REPO_ROOT
    out_path = resolve_output_path(args.out, args.out_dir)
    extra_pg = Path(args.extra_pg_dump_dir).expanduser().resolve() if args.extra_pg_dump_dir else None
    cfg = BackupConfig(
        repo_root=repo_root,
        out_path=out_path,
        dry_run=bool(args.dry_run),
        verify=bool(args.verify),
        include_browser_profile=not bool(args.no_browser_profile),
        no_pg_dump=bool(args.no_pg_dump),
        extra_pg_dump_dir=extra_pg,
        include_extra=tuple(Path(p) for p in (args.include_extra or ())),
        container_name=(args.container_name or default_container_name()),
    )
    try:
        res = run_backup(cfg)
    except (OSError, tarfile.TarError, ValueError) as exc:
        _emit(f"[ERROR] Backup failed: {exc}", err=True)
        return 1

    if res.dry_run:
        _emit(f"[dry-run] Target archive: {res.archive_path}")
        _emit(f"[dry-run] Would include {len(res.included_paths)} non-git path(s):")
        for rel in res.included_paths:
            _emit(f"  + {rel}")
        _emit(f"[dry-run] Excluded {len(res.excluded_cache_paths)} cache/build path(s).")
    else:
        _emit(f"[backup] Wrote {res.archive_path} ({res.archive_size_bytes} bytes, mode=0600)")
        _emit(f"[backup] Entries={res.entries_count} pg_dump_mode={res.pg_dump_mode} unshare={res.used_podman_unshare}")
        _emit(f"[backup] SHA-256: {res.archive_sha256}")
        if res.verification is not None:
            if res.verification.ok:
                _emit(f"[verify] OK ({res.verification.entries_verified} manifest entries verified)")
            else:
                for err in res.verification.errors:
                    _emit(f"[verify] FAIL: {err}", err=True)
                return 1

    for warn in res.warnings:
        _emit(f"[warn] {warn}", err=True)
    return 0


__all__ = [
    "BackupConfig",
    "BackupResult",
    "DiscoveryResult",
    "VerificationResult",
    "build_arg_parser",
    "default_container_name",
    "discover_non_git_paths",
    "main",
    "resolve_output_path",
    "run_backup",
    "verify_backup_archive",
]

if __name__ == "__main__":
    raise SystemExit(main())
