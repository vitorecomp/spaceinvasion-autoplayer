"""Path discovery, cache/socket filtering, and git metadata collection for `scripts/backup.py`."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import os
from pathlib import Path
import stat
import subprocess

DEFAULT_BACKUP_DIR_NAME: str = "spaceinvasion-backups"
ARCHIVE_RESERVED_PREFIXES: tuple[str, ...] = ("meta", "pg_dumps", "extra", "repo_collisions")
EXCLUDED_EXACT_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "env",
        "frontend/node_modules",
        "frontend/dist",
        "frontend/.vite",
        "htmlcov",
        "build",
        "dist",
        "backups",
    }
)
EXCLUDED_EXACT_FILES: frozenset[str] = frozenset(
    {
        "backend/ui/app.js",
        "backend/ui/styles.css",
        "backend/ui/index.html",
        ".coverage",
    }
)
EXCLUDED_DIR_NAMES: frozenset[str] = frozenset(
    {
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".ipynb_checkpoints",
        "node_modules",
    }
)
EXCLUDED_FILE_SUFFIXES: tuple[str, ...] = (".pyc", ".pyo")
BROWSER_PROFILE_ROOTS: tuple[str, ...] = (".browser_profile", "data/browser_profile")
EXPLICIT_NON_GIT_PATHS: tuple[str, ...] = (
    ".env",
    "config.yaml",
    "data",
    ".sessions",
    ".browser_profile",
    "logs",
    "state",
    "scripts/instances.json",
    "notebooks/metadata",
    ".agents",
)


@dataclass(frozen=True)
class GitMetadata:
    """Git HEAD, branch, status, and tracked-file diff captured for backup metadata."""

    head: str
    branch: str
    dirty: bool
    status_text: str
    diff_patch: str
    warnings: tuple[str, ...]


@dataclass(frozen=True)
class DiscoveryResult:
    """Categorized non-git paths found in a repository."""

    readable_paths: tuple[str, ...]
    unreadable_paths: tuple[str, ...]
    excluded_cache_paths: tuple[str, ...]
    skipped_special_paths: tuple[str, ...]
    warnings: tuple[str, ...]


def normalize_rel_posix(raw: str) -> str:
    """Normalize a relative repository path into clean forward-slash form."""
    cleaned = raw.replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.strip("/")


def is_socket_or_fifo_mode(st_mode: int) -> bool:
    """Return True when ``st_mode`` is a UNIX domain socket or FIFO named pipe."""
    return stat.S_ISSOCK(st_mode) or stat.S_ISFIFO(st_mode)


def is_excluded_cache_path(rel_posix: str, *, include_browser_profile: bool = True) -> bool:
    """Return True when ``rel_posix`` is a regenerable cache/build artifact (or excluded browser profile)."""
    rel = normalize_rel_posix(rel_posix)
    if not rel:
        return True
    if rel in EXCLUDED_EXACT_FILES:
        return True
    for d in EXCLUDED_EXACT_DIRS:
        if rel == d or rel.startswith(f"{d}/"):
            return True
    if not include_browser_profile:
        for bp in BROWSER_PROFILE_ROOTS:
            if rel == bp or rel.startswith(f"{bp}/"):
                return True
    parts = rel.split("/")
    for seg in parts:
        if seg in EXCLUDED_DIR_NAMES or seg.endswith(".egg-info"):
            return True
        if seg == ".coverage" or seg.startswith(".coverage."):
            return True
    return parts[-1].endswith(EXCLUDED_FILE_SUFFIXES)


def map_workspace_arcname(rel_posix: str, warnings: list[str]) -> str:
    """Map a workspace relative path to its tar archive member name, avoiding collisions with reserved folders."""
    rel = normalize_rel_posix(rel_posix)
    head = rel.split("/", 1)[0]
    if head in ARCHIVE_RESERVED_PREFIXES:
        warnings.append(f"Relocated workspace path '{rel}' to 'repo_collisions/{rel}' to avoid archive collision.")
        return f"repo_collisions/{rel}"
    return rel


def _run_git(repo_root: Path, args: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo_root,
        capture_output=True,
        text=True,
        errors="replace",
        check=False,
    )


def load_tracked_files(repo_root: Path) -> set[str]:
    """Return the set of normalized relative paths currently tracked by git."""
    proc = _run_git(repo_root, ["ls-files", "-z"])
    if proc.returncode != 0:
        return set()
    return {normalize_rel_posix(item) for item in proc.stdout.split("\0") if item}


def collect_git_metadata(repo_root: Path) -> GitMetadata:
    """Collect git HEAD, branch, short status, and tracked-file diff patch without touching untracked secrets."""
    warnings: list[str] = []
    head_proc = _run_git(repo_root, ["rev-parse", "HEAD"])
    head = head_proc.stdout.strip() if head_proc.returncode == 0 else ""
    if head_proc.returncode != 0:
        warnings.append("git rev-parse HEAD failed (repository may have no commits yet).")

    branch_proc = _run_git(repo_root, ["rev-parse", "--abbrev-ref", "HEAD"])
    branch = branch_proc.stdout.strip() if branch_proc.returncode == 0 else ""

    status_proc = _run_git(repo_root, ["status", "--short"])
    status_text = status_proc.stdout if status_proc.returncode == 0 else ""
    dirty = bool(status_text.strip())

    diff_args = ["diff", "HEAD"] if head else ["diff"]
    diff_proc = _run_git(repo_root, diff_args)
    diff_patch = diff_proc.stdout if diff_proc.returncode == 0 else ""
    return GitMetadata(
        head=head,
        branch=branch,
        dirty=dirty,
        status_text=status_text,
        diff_patch=diff_patch,
        warnings=tuple(warnings),
    )


def _parse_porcelain_non_git(stdout: str) -> list[str]:
    tokens = stdout.split("\0")
    found: list[str] = []
    idx = 0
    while idx < len(tokens):
        entry = tokens[idx]
        idx += 1
        if len(entry) < 4:
            continue
        code = entry[:2]
        path_raw = entry[3:]
        if code[0] in ("R", "C") or code[1] in ("R", "C"):
            idx += 1
            continue
        if code in ("??", "!!"):
            norm = normalize_rel_posix(path_raw)
            if norm:
                found.append(norm)
    return found


def _explicit_candidate_paths(repo_root: Path) -> list[str]:
    candidates: list[str] = []
    for rel in EXPLICIT_NON_GIT_PATHS:
        full = repo_root / rel
        if full.exists() or full.is_symlink():
            candidates.append(rel)
    try:
        for entry in sorted(repo_root.iterdir(), key=lambda p: p.name):
            if entry.name.startswith(".env."):
                candidates.append(entry.name)
    except OSError:
        pass
    return candidates


def _is_under_output_path(full_path: Path, out_resolved: Path | None) -> bool:
    if out_resolved is None:
        return False
    try:
        cand = full_path.resolve(strict=False)
    except OSError:
        return False
    return cand == out_resolved or str(cand).startswith(f"{out_resolved}.")


def _walk_candidate(
    repo_root: Path,
    rel: str,
    *,
    tracked: set[str],
    include_browser_profile: bool,
    out_resolved: Path | None,
    readable: set[str],
    unreadable: set[str],
    excluded: set[str],
    specials: set[str],
) -> None:
    if is_excluded_cache_path(rel, include_browser_profile=include_browser_profile):
        excluded.add(rel)
        return
    full = repo_root / rel
    if _is_under_output_path(full, out_resolved):
        excluded.add(rel)
        return
    try:
        st = os.lstat(full)
    except PermissionError:
        unreadable.add(rel)
        return
    except OSError:
        return

    if is_socket_or_fifo_mode(st.st_mode):
        specials.add(rel)
        return
    if os.geteuid() != 0 and st.st_uid != os.geteuid():
        unreadable.add(rel)
        return
    if stat.S_ISLNK(st.st_mode):
        if rel not in tracked:
            readable.add(rel)
        return
    if stat.S_ISREG(st.st_mode):
        if rel in tracked:
            return
        if os.access(full, os.R_OK):
            readable.add(rel)
        else:
            unreadable.add(rel)
        return
    if not stat.S_ISDIR(st.st_mode):
        specials.add(rel)
        return

    try:
        children = sorted(os.scandir(full), key=lambda e: e.name)
    except PermissionError:
        unreadable.add(rel)
        return
    except OSError:
        return

    if not children:
        readable.add(rel)
        return
    for child in children:
        _walk_candidate(
            repo_root,
            f"{rel}/{child.name}",
            tracked=tracked,
            include_browser_profile=include_browser_profile,
            out_resolved=out_resolved,
            readable=readable,
            unreadable=unreadable,
            excluded=excluded,
            specials=specials,
        )


def discover_non_git_paths(
    repo_root: Path,
    *,
    include_browser_profile: bool = True,
    out_path: Path | None = None,
) -> DiscoveryResult:
    """Discover all untracked/gitignored non-cache paths in ``repo_root`` safely without crashing on subuid perms."""
    tracked = load_tracked_files(repo_root)
    warnings: list[str] = []
    proc = _run_git(repo_root, ["status", "--porcelain=v1", "--ignored=matching", "-z"])
    raw_candidates: list[str] = []
    if proc.returncode == 0:
        raw_candidates.extend(_parse_porcelain_non_git(proc.stdout))
    else:
        warnings.append("git status --ignored failed; falling back to explicit non-git path checks.")
    raw_candidates.extend(_explicit_candidate_paths(repo_root))

    out_resolved = out_path.resolve(strict=False) if out_path is not None else None
    readable: set[str] = set()
    unreadable: set[str] = set()
    excluded: set[str] = set()
    specials: set[str] = set()
    seen_roots: set[str] = set()
    for rel in sorted(set(raw_candidates)):
        if any(rel.startswith(f"{parent}/") for parent in seen_roots):
            continue
        seen_roots.add(rel)
        _walk_candidate(
            repo_root,
            rel,
            tracked=tracked,
            include_browser_profile=include_browser_profile,
            out_resolved=out_resolved,
            readable=readable,
            unreadable=unreadable,
            excluded=excluded,
            specials=specials,
        )

    if specials:
        warnings.append(f"Skipped {len(specials)} socket/FIFO special file(s) (e.g. Chrome SingletonSocket).")
    return DiscoveryResult(
        readable_paths=tuple(sorted(readable)),
        unreadable_paths=tuple(sorted(unreadable)),
        excluded_cache_paths=tuple(sorted(excluded)),
        skipped_special_paths=tuple(sorted(specials)),
        warnings=tuple(warnings),
    )
