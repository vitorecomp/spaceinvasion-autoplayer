#!/usr/bin/env python3
"""Streaming tar writing, extra-path bundling, and `podman unshare` subuid archiving for `scripts/backup.py`."""

from __future__ import annotations

from collections.abc import Sequence
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tarfile
import time

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts._backup_helpers import (  # noqa: E402
    DiscoveryResult,
    is_excluded_cache_path,
    is_socket_or_fifo_mode,
    load_tracked_files,
    map_workspace_arcname,
    normalize_rel_posix,
)
from scripts._backup_pg import build_manifest_bytes, render_restore_markdown  # noqa: E402

_HASH_CHUNK_BYTES: int = 1024 * 1024


def sha256_file(path: Path) -> str:
    """Compute hex SHA-256 of ``path`` by streaming fixed-size chunks."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(_HASH_CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()


def add_path_to_tar(
    tf: tarfile.TarFile,
    full_path: Path,
    arcname: str,
    entries: list[dict[str, object]],
    *,
    skipped_specials: list[str] | None = None,
) -> None:
    """Add one file, symlink, or directory to ``tf`` while computing SHA-256 without logging contents."""
    st = os.lstat(full_path)
    if is_socket_or_fifo_mode(st.st_mode):
        if skipped_specials is not None:
            skipped_specials.append(arcname)
        return
    tinfo = tf.gettarinfo(str(full_path), arcname=arcname)
    if tinfo.islnk():
        tf.addfile(tinfo)
        entries.append(
            {
                "arcname": arcname,
                "size_bytes": 0,
                "sha256": None,
                "kind": "hardlink",
                "linkname": tinfo.linkname,
            }
        )
        return
    if stat.S_ISLNK(st.st_mode):
        tf.addfile(tinfo)
        entries.append({"arcname": arcname, "size_bytes": 0, "sha256": None, "kind": "symlink"})
        return
    if stat.S_ISDIR(st.st_mode):
        tf.addfile(tinfo)
        entries.append({"arcname": arcname, "size_bytes": 0, "sha256": None, "kind": "dir"})
        return
    if not stat.S_ISREG(st.st_mode):
        if skipped_specials is not None:
            skipped_specials.append(arcname)
        return

    digest = sha256_file(full_path)
    with full_path.open("rb") as fh:
        tf.addfile(tinfo, fileobj=fh)
    entries.append({"arcname": arcname, "size_bytes": int(tinfo.size), "sha256": digest, "kind": "file"})


def add_bytes_to_tar(
    tf: tarfile.TarFile,
    arcname: str,
    payload: bytes,
    entries: list[dict[str, object]] | None = None,
    *,
    mode: int = 0o600,
) -> None:
    """Write an in-memory ``bytes`` payload into ``tf`` with strict permissions."""
    tinfo = tarfile.TarInfo(name=arcname)
    tinfo.size = len(payload)
    tinfo.mode = mode
    tinfo.mtime = int(time.time())
    tf.addfile(tinfo, fileobj=io.BytesIO(payload))
    if entries is not None:
        digest = hashlib.sha256(payload).hexdigest()
        entries.append({"arcname": arcname, "size_bytes": len(payload), "sha256": digest, "kind": "file"})


def _add_extra_path_recursive(
    tf: tarfile.TarFile,
    src: Path,
    arc_prefix: str,
    entries: list[dict[str, object]],
    skipped: list[str],
    warnings: list[str],
) -> None:
    try:
        st = os.lstat(src)
    except OSError as exc:
        warnings.append(f"--include-extra '{src}' unreadable: {exc.strerror or type(exc).__name__}")
        return
    if is_socket_or_fifo_mode(st.st_mode):
        skipped.append(arc_prefix)
        return
    if stat.S_ISDIR(st.st_mode):
        try:
            children = sorted(os.scandir(src), key=lambda e: e.name)
        except OSError as exc:
            warnings.append(f"--include-extra dir '{src}' unreadable: {exc.strerror or type(exc).__name__}")
            return
        if not children:
            add_path_to_tar(tf, src, arc_prefix, entries, skipped_specials=skipped)
            return
        for child in children:
            if is_excluded_cache_path(child.name, include_browser_profile=True):
                continue
            _add_extra_path_recursive(tf, Path(child.path), f"{arc_prefix}/{child.name}", entries, skipped, warnings)
        return
    add_path_to_tar(tf, src, arc_prefix, entries, skipped_specials=skipped)


def bundle_extra_paths(
    tf: tarfile.TarFile,
    extra_paths: Sequence[Path],
    entries: list[dict[str, object]],
    skipped: list[str],
    warnings: list[str],
) -> list[str]:
    """Bundle repeatable ``--include-extra`` local files/directories under ``extra/``."""
    included_extra: list[str] = []
    used_names: set[str] = set()
    for idx, raw_path in enumerate(extra_paths, start=1):
        resolved = raw_path.expanduser().resolve(strict=False)
        if not resolved.exists() and not resolved.is_symlink():
            warnings.append(f"--include-extra path does not exist: {raw_path}")
            continue
        base_name = resolved.name or f"item_{idx}"
        cand = base_name
        suffix = 2
        while cand in used_names:
            cand = f"{base_name}_{suffix}"
            suffix += 1
        used_names.add(cand)
        arc_root = f"extra/{cand}"
        _add_extra_path_recursive(tf, resolved, arc_root, entries, skipped, warnings)
        included_extra.append(arc_root)
    return included_extra


def _pack_subuid_walk(
    tf: tarfile.TarFile,
    repo_root: Path,
    rel: str,
    *,
    tracked: set[str],
    include_browser_profile: bool,
    entries: list[dict[str, object]],
    skipped: list[str],
    warnings: list[str],
) -> None:
    if is_excluded_cache_path(rel, include_browser_profile=include_browser_profile):
        return
    full = repo_root / rel
    try:
        st = os.lstat(full)
    except OSError as exc:
        warnings.append(f"subuid lstat skipped '{rel}': {exc.strerror or type(exc).__name__}")
        return
    if is_socket_or_fifo_mode(st.st_mode):
        skipped.append(rel)
        return
    if stat.S_ISDIR(st.st_mode):
        add_path_to_tar(tf, full, map_workspace_arcname(rel, warnings), entries, skipped_specials=skipped)
        try:
            children = sorted(os.scandir(full), key=lambda e: e.name)
        except OSError as exc:
            warnings.append(f"subuid scandir skipped '{rel}': {exc.strerror or type(exc).__name__}")
            return
        for child in children:
            _pack_subuid_walk(
                tf,
                repo_root,
                f"{rel}/{child.name}",
                tracked=tracked,
                include_browser_profile=include_browser_profile,
                entries=entries,
                skipped=skipped,
                warnings=warnings,
            )
        return
    if rel in tracked:
        return
    add_path_to_tar(tf, full, map_workspace_arcname(rel, warnings), entries, skipped_specials=skipped)


def _pack_subuid_tar_local(
    repo_root: Path,
    out_tar: Path,
    manifest_out: Path,
    rel_paths: Sequence[str],
    *,
    include_browser_profile: bool,
) -> None:
    entries: list[dict[str, object]] = []
    skipped: list[str] = []
    warnings: list[str] = []
    tracked = load_tracked_files(repo_root)
    with tarfile.open(out_tar, "w") as tf:
        for rel_root in rel_paths:
            _pack_subuid_walk(
                tf,
                repo_root,
                normalize_rel_posix(rel_root),
                tracked=tracked,
                include_browser_profile=include_browser_profile,
                entries=entries,
                skipped=skipped,
                warnings=warnings,
            )
    manifest_out.write_text(
        json.dumps({"entries": entries, "skipped": skipped, "warnings": warnings}, allow_nan=False),
        encoding="utf-8",
    )


def pack_subuid_paths_via_podman(
    repo_root: Path,
    unreadable_paths: Sequence[str],
    staging_dir: Path,
    *,
    include_browser_profile: bool,
) -> tuple[Path | None, list[dict[str, object]], list[str]]:
    """Archive rootless-Podman subuid-owned paths into a staging tar via ``podman unshare``."""
    if not unreadable_paths:
        return None, [], []
    podman = shutil.which("podman")
    if not podman:
        return (
            None,
            [],
            [
                f"Cannot read {len(unreadable_paths)} subuid-owned path(s) ({', '.join(unreadable_paths[:3])}): "
                "`podman` not found on PATH."
            ],
        )
    sub_tar = staging_dir / "subuid_paths.tar"
    sub_meta = staging_dir / "subuid_meta.json"
    cmd = [
        podman,
        "unshare",
        sys.executable,
        str(Path(__file__).resolve()),
        "--pack-subuid",
        str(repo_root),
        str(sub_tar),
        str(sub_meta),
        "1" if include_browser_profile else "0",
        *unreadable_paths,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0 or not sub_tar.is_file() or not sub_meta.is_file():
        err = (proc.stderr or proc.stdout or "").strip().splitlines()
        hint = err[-1] if err else f"rc={proc.returncode}"
        return None, [], [f"podman unshare subuid archive failed ({hint}); subuid paths skipped."]
    meta = json.loads(sub_meta.read_text(encoding="utf-8"))
    raw_entries = meta.get("entries")
    raw_warnings = meta.get("warnings")
    entries = [dict(item) for item in raw_entries] if isinstance(raw_entries, list) else []
    warnings = [str(w) for w in raw_warnings] if isinstance(raw_warnings, list) else []
    return sub_tar, entries, warnings


def stream_subuid_tar_into(dst_tf: tarfile.TarFile, src_tar_path: Path) -> None:
    """Copy all members from a staged subuid tar file into ``dst_tf`` preserving TarInfo metadata."""
    with tarfile.open(src_tar_path, "r") as src_tf:
        for member in src_tf.getmembers():
            if member.isfile():
                extracted = src_tf.extractfile(member)
                dst_tf.addfile(member, fileobj=extracted)
            else:
                dst_tf.addfile(member)


def populate_archive_tar(
    tf: tarfile.TarFile,
    *,
    repo_root: Path,
    discovery: DiscoveryResult,
    include_extra: Sequence[Path],
    created_utc: str,
    git_head: str,
    git_branch: str,
    git_dirty: bool,
    git_status_text: str,
    git_diff_patch: str,
    pg_mode: str,
    pg_files: Sequence[tuple[Path, str]],
    sub_tar: Path | None,
    sub_entries: Sequence[dict[str, object]],
    used_podman_unshare: bool,
    entries: list[dict[str, object]],
    warnings: list[str],
) -> list[str]:
    """Write workspace paths, subuid tar, PG dumps, extras, and `meta/*` into ``tf``."""
    skipped_extra: list[str] = []
    for rel in discovery.readable_paths:
        arcname = map_workspace_arcname(rel, warnings)
        add_path_to_tar(tf, repo_root / rel, arcname, entries, skipped_specials=skipped_extra)
    if sub_tar is not None:
        stream_subuid_tar_into(tf, sub_tar)
        entries.extend(sub_entries)
    pg_arcnames: list[str] = []
    for local_dump, dump_arc in pg_files:
        add_path_to_tar(tf, local_dump, dump_arc, entries)
        pg_arcnames.append(dump_arc)

    extra_roots = bundle_extra_paths(tf, include_extra, entries, skipped_extra, warnings)
    subuid_included = discovery.unreadable_paths if sub_tar is not None else ()
    included_paths = sorted({*discovery.readable_paths, *subuid_included, *extra_roots})

    add_bytes_to_tar(tf, "meta/git_status.txt", git_status_text.encode("utf-8"), entries)
    add_bytes_to_tar(tf, "meta/git_diff.patch", git_diff_patch.encode("utf-8"), entries)
    restore_md = render_restore_markdown(
        created_utc=created_utc,
        git_head=git_head,
        git_branch=git_branch,
        pg_dump_mode=pg_mode,
        used_podman_unshare=used_podman_unshare,
        pg_dump_arcnames=pg_arcnames,
    )
    add_bytes_to_tar(tf, "meta/RESTORE.md", restore_md.encode("utf-8"), entries)
    manifest_bytes = build_manifest_bytes(
        created_utc=created_utc,
        repo_root=repo_root,
        git_head=git_head,
        git_branch=git_branch,
        git_dirty=git_dirty,
        pg_dump_mode=pg_mode,
        used_podman_unshare=used_podman_unshare,
        included_paths=included_paths,
        excluded_cache_paths=discovery.excluded_cache_paths,
        entries=entries,
        warnings=warnings,
    )
    add_bytes_to_tar(tf, "meta/MANIFEST.json", manifest_bytes, entries=None)
    return included_paths


def _helper_cli(argv: Sequence[str]) -> int:
    if len(argv) >= 5 and argv[0] == "--pack-subuid":
        os.umask(0o077)
        _pack_subuid_tar_local(
            Path(argv[1]),
            Path(argv[2]),
            Path(argv[3]),
            argv[5:],
            include_browser_profile=(argv[4] == "1"),
        )
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(_helper_cli(sys.argv[1:]))
