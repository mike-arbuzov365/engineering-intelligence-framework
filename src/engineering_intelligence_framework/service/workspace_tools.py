"""Read-only workspace visibility, session report digest and worktree admission."""
from __future__ import annotations

import datetime as dt
import os
import re
import stat
import subprocess
from pathlib import Path, PureWindowsPath
from typing import Any

import yaml

from ..commands import projects as projects_cmd
from ..commands import session as session_cmd
from ..workspace_contract import (
    DEFAULT_REGISTRY,
    WorkspaceContractError,
    default_locations_path,
    read_yaml,
)
from .admission import MODE, invalid_mode, read_admission
from .instance import Instance, Result, ServiceError, identifier
from .packets import _load_packet_state

WORKSPACE_CONFIG_SCHEMA = "workspace-config.schema.json"
MAX_SCAN_ENTRIES = 2000
MAX_REPORT_HEAD_BYTES = 8192
MAX_WORKTREES = 20
_UNSUPPORTED_GIT_CONFIG = (
    r"^include(if\..*)?\.path$"
    r"|^filter\..*\.(clean|smudge|process)$"
    r"|^extensions\.partialclone$"
    r"|^remote\..*\.promisor$"
    r"|^core\.(attributesfile|excludesfile|alternaterefscommand)$"
)
_FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---(?:\r?\n|$)", re.S)
_HEADING_RE = re.compile(r"^#\s+(.+?)\s*$", re.M)
_VERDICT_RE = re.compile(
    r"^(?:\*\*|__)?(?:verdict|вердикт|result|результат)(?:\*\*|__)?\s*[:\-]\s*(.+?)\s*$",
    re.I | re.M,
)


def _is_reparse_or_link(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return True
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _has_prohibited_part(parts: list[str] | tuple[str, ...]) -> bool:
    for part in parts:
        lowered = part.casefold()
        if (
            lowered in {"..", ".git", *session_cmd.SECRET_SOURCE_NAMES}
            or lowered.startswith(".env")
        ):
            return True
    return False


def _safe_location_label(target: Path, workspace_parent: Path) -> str:
    resolved = target.resolve()
    parent = workspace_parent.resolve()
    if resolved.is_relative_to(parent):
        return resolved.relative_to(parent).as_posix() or "."
    if resolved.anchor:
        tail = [part for part in resolved.relative_to(resolved.anchor).parts if part]
    else:
        tail = [part for part in resolved.parts if part not in {"/", "\\"}]
    snippet = "/".join(tail[-2:]) if tail else "root"
    return f"external/{snippet}"


def _run_bounded_git(
    repo_path: Path,
    args: list[str],
    *,
    timeout: int = 5,
) -> subprocess.CompletedProcess[bytes]:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.upper().startswith("GIT_")
    }
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_TERMINAL_PROMPT="0",
        GIT_NO_LAZY_FETCH="1",
    )
    cmd = [
        "git",
        "-C",
        str(repo_path),
        "--no-optional-locks",
        "--no-pager",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.untrackedCache=false",
        "-c",
        "core.hooksPath=" + os.devnull,
        *args,
    ]
    return subprocess.run(
        cmd,
        cwd=repo_path,
        capture_output=True,
        check=False,
        timeout=timeout,
        env=env,
    )


def _git_config_safe(repo_path: Path) -> bool:
    git_entry = repo_path / ".git"
    if not git_entry.exists() or _is_reparse_or_link(git_entry):
        return False
    try:
        configured = _run_bounded_git(
            repo_path,
            [
                "config",
                "--no-includes",
                "--local",
                "--name-only",
                "--get-regexp",
                _UNSUPPORTED_GIT_CONFIG,
            ],
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return configured.returncode == 1


def _parse_porcelain_status(raw: bytes) -> tuple[bool, int]:
    tokens = raw.split(b"\x00")
    changed = 0
    idx = 0
    while idx < len(tokens):
        token = tokens[idx]
        if not token:
            idx += 1
            continue
        changed += 1
        if len(token) >= 2 and token[0:1] in (b"R", b"C"):
            idx += 2
        else:
            idx += 1
    return changed > 0, changed


def _parse_worktrees(raw: bytes, workspace_parent: Path) -> list[dict[str, Any]]:
    text = raw.decode("utf-8", errors="replace")
    worktrees: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for line in text.splitlines():
        if not line.strip():
            if current is not None:
                worktrees.append(current)
                current = None
            continue
        if line.startswith("worktree "):
            if current is not None:
                worktrees.append(current)
            wt_path = Path(line[9:].strip())
            current = {
                "label": _safe_location_label(wt_path, workspace_parent),
                "head": None,
                "branch": None,
                "detached": False,
                "is_main": len(worktrees) == 0,
            }
        elif current is not None:
            if line.startswith("HEAD "):
                current["head"] = line[5:].strip()
            elif line.startswith("branch "):
                ref = line[7:].strip()
                current["branch"] = (
                    ref[len("refs/heads/") :] if ref.startswith("refs/heads/") else ref
                )
            elif line == "detached":
                current["detached"] = True
    if current is not None:
        worktrees.append(current)
    return worktrees[:MAX_WORKTREES]


def _git_repo_state(
    repo_path: Path,
    workspace_parent: Path,
    *,
    include_worktrees: bool = True,
) -> dict[str, Any]:
    base: dict[str, Any] = {
        "is_git_repo": False,
        "available": False,
        "reason": "not_git_repo",
        "branch": None,
        "head": None,
        "dirty": None,
        "changed_count": None,
    }
    if include_worktrees:
        base["worktrees"] = []
    if not repo_path.is_dir() or not (repo_path / ".git").exists():
        return base
    base["is_git_repo"] = True
    if not _git_config_safe(repo_path):
        base["reason"] = "unsafe_git_config"
        return base
    try:
        head_proc = _run_bounded_git(repo_path, ["rev-parse", "--verify", "HEAD"])
        branch_proc = _run_bounded_git(
            repo_path, ["symbolic-ref", "--quiet", "--short", "HEAD"]
        )
        status_proc = _run_bounded_git(
            repo_path,
            [
                "status",
                "--porcelain=v1",
                "-z",
                "--untracked-files=normal",
                "--ignore-submodules=all",
            ],
        )
        if status_proc.returncode != 0:
            base["reason"] = "git_status_failed"
            return base
        head = (
            head_proc.stdout.decode("utf-8", errors="replace").strip()
            if head_proc.returncode == 0
            else None
        )
        branch = (
            branch_proc.stdout.decode("utf-8", errors="replace").strip()
            if branch_proc.returncode == 0
            else None
        )
        dirty, changed_count = _parse_porcelain_status(status_proc.stdout)
        worktrees: list[dict[str, Any]] = []
        if include_worktrees:
            wt_proc = _run_bounded_git(repo_path, ["worktree", "list", "--porcelain"])
            if wt_proc.returncode != 0:
                base["reason"] = "git_worktree_failed"
                return base
            worktrees = _parse_worktrees(wt_proc.stdout, workspace_parent)
    except (OSError, subprocess.TimeoutExpired):
        base["reason"] = "git_timeout_or_error"
        return base

    result: dict[str, Any] = {
        "is_git_repo": True,
        "available": True,
        "reason": None,
        "branch": branch,
        "head": head,
        "dirty": dirty,
        "changed_count": changed_count,
    }
    if include_worktrees:
        result["worktrees"] = worktrees
    return result


def _registry_and_locations_paths(
    instance: Instance,
) -> tuple[Path, Path, str | None, bool]:
    ws_cfg_path = instance.safe(".eif/workspace.yaml")
    if ws_cfg_path.is_file():
        try:
            ws_cfg = read_yaml(ws_cfg_path, WORKSPACE_CONFIG_SCHEMA, "workspace config")
        except WorkspaceContractError:
            raise ServiceError("validation_failed", "Workspace config is invalid.") from None
        reg_rel = (ws_cfg.get("registry") or {}).get("path") or DEFAULT_REGISTRY.as_posix()
        loc_rel = (ws_cfg.get("registry") or {}).get("locations_path")
        reg_path = instance.safe(reg_rel)
        if loc_rel:
            loc_path = instance.safe(loc_rel)
        else:
            loc_path = instance.safe(
                default_locations_path(reg_path).relative_to(instance.root).as_posix()
            )
        ws_id = (ws_cfg.get("workspace") or {}).get("id")
        return reg_path, loc_path, ws_id, True

    reg_path = instance.safe(DEFAULT_REGISTRY.as_posix())
    loc_path = instance.safe(
        default_locations_path(reg_path).relative_to(instance.root).as_posix()
    )
    return reg_path, loc_path, None, reg_path.exists()


def _load_registry_and_locations(
    instance: Instance,
) -> tuple[dict[str, Any] | None, dict[str, str], bool, str | None, bool]:
    reg_path, loc_path, ws_id, has_ws = _registry_and_locations_paths(instance)
    if not reg_path.exists():
        return None, {}, False, ws_id, has_ws
    try:
        registry = projects_cmd.load_registry(reg_path)
    except projects_cmd.RegistryError:
        raise ServiceError("validation_failed", "Project registry is invalid.") from None
    ws_id = registry.get("workspace_id") or ws_id
    locations_present = loc_path.is_file()
    if locations_present:
        try:
            loc_data = projects_cmd.load_locations(loc_path)
        except projects_cmd.RegistryError:
            raise ServiceError("validation_failed", "Project locations metadata is invalid.") from None
        loc_map = {
            item["project_id"]: item["path"]
            for item in loc_data.get("locations", [])
        }
    else:
        loc_map = {}
    return registry, loc_map, locations_present, ws_id, True


def workspace_status(
    instance: Instance,
    include_detached: bool = False,
    project: str | None = None,
) -> Result:
    if project is not None:
        identifier(project)
    workspace_parent = instance.root.parent.resolve()
    ws_git = _git_repo_state(instance.root, workspace_parent, include_worktrees=True)
    registry, loc_map, locations_present, ws_id, _ = _load_registry_and_locations(instance)
    workspace_summary = {
        "id": instance.project["id"],
        "name": instance.project["name"],
        "workspace_id": ws_id,
        "git": ws_git,
    }
    if registry is None:
        return {
            "status": "unavailable",
            "data": {
                "reason": "registry_missing",
                "workspace": workspace_summary,
                "locations_present": locations_present,
                "detached_count": 0,
                "projects": [],
            },
        }

    entries = registry.get("projects", [])
    detached_count = sum(1 for entry in entries if entry.get("status") != "active")
    if project is not None:
        selected = [
            entry
            for entry in entries
            if entry.get("id") == project
            or str(entry.get("name", "")).casefold() == project.casefold()
        ]
        if not selected:
            raise ServiceError("not_found", "The requested project is not registered.")
    else:
        selected = [
            entry
            for entry in entries
            if include_detached or entry.get("status") == "active"
        ]

    partial = not locations_present or (ws_git["is_git_repo"] and not ws_git["available"])
    projects_out: list[dict[str, Any]] = []
    for entry in selected:
        raw_path = loc_map.get(entry["id"])
        if raw_path is None:
            partial = True
            projects_out.append(
                {
                    "id": entry["id"],
                    "name": entry["name"],
                    "profile": entry.get("profile", "default"),
                    "registration_status": entry["status"],
                    "resolved": False,
                    "reason": "location_missing",
                    "git": None,
                }
            )
            continue
        proj_path = Path(raw_path).expanduser().resolve()
        label = _safe_location_label(proj_path, workspace_parent)
        if not proj_path.is_dir():
            partial = True
            projects_out.append(
                {
                    "id": entry["id"],
                    "name": entry["name"],
                    "profile": entry.get("profile", "default"),
                    "registration_status": entry["status"],
                    "resolved": False,
                    "location_label": label,
                    "reason": "directory_missing",
                    "git": None,
                }
            )
            continue
        git_info = _git_repo_state(proj_path, workspace_parent, include_worktrees=True)
        if not git_info["available"]:
            partial = True
        projects_out.append(
            {
                "id": entry["id"],
                "name": entry["name"],
                "profile": entry.get("profile", "default"),
                "registration_status": entry["status"],
                "resolved": True,
                "location_label": label,
                "reason": None,
                "git": git_info,
            }
        )

    return {
        "status": "partial" if partial else "ok",
        "data": {
            "workspace": workspace_summary,
            "locations_present": locations_present,
            "detached_count": detached_count,
            "projects": projects_out,
        },
    }


def _scan_session_context(
    project_name: str,
    project_root: Path,
    cutoff_ts: float,
    *,
    strict_root: bool,
) -> tuple[list[tuple[float, str, Path, Path, str, int]], bool]:
    ctx_dir = project_root / ".session-context"
    if not ctx_dir.exists():
        return [], False
    resolved_root = project_root.resolve()
    resolved_ctx = ctx_dir.resolve()
    if (
        _is_reparse_or_link(ctx_dir)
        or not resolved_ctx.is_relative_to(resolved_root)
        or not ctx_dir.is_dir()
    ):
        if strict_root:
            raise ServiceError("source_unavailable", "Session context directory escapes the instance.")
        return [], True

    found: list[tuple[float, str, Path, Path, str, int]] = []
    budget = MAX_SCAN_ENTRIES
    partial = False
    try:
        with os.scandir(ctx_dir) as entries:
            for entry in entries:
                budget -= 1
                if budget < 0:
                    partial = True
                    break
                if _has_prohibited_part((entry.name,)):
                    continue
                entry_path = Path(entry.path)
                if _is_reparse_or_link(entry_path) or not entry_path.resolve().is_relative_to(resolved_ctx):
                    partial = True
                    continue
                if entry.is_file(follow_symlinks=False):
                    if not entry.name.casefold().endswith(".md"):
                        continue
                    stat_res = entry.stat(follow_symlinks=False)
                    if stat_res.st_mtime >= cutoff_ts:
                        kind = "report" if entry.name.casefold() == "report.md" else "checkpoint"
                        found.append((stat_res.st_mtime, project_name, project_root, entry_path, kind, stat_res.st_size))
                elif entry.is_dir(follow_symlinks=False):
                    try:
                        with os.scandir(entry_path) as subentries:
                            for sub in subentries:
                                budget -= 1
                                if budget < 0:
                                    partial = True
                                    break
                                if sub.name.casefold() != "report.md":
                                    continue
                                sub_path = Path(sub.path)
                                if (
                                    _is_reparse_or_link(sub_path)
                                    or not sub_path.resolve().is_relative_to(resolved_ctx)
                                    or not sub.is_file(follow_symlinks=False)
                                ):
                                    continue
                                stat_res = sub.stat(follow_symlinks=False)
                                if stat_res.st_mtime >= cutoff_ts:
                                    found.append((stat_res.st_mtime, project_name, project_root, sub_path, "report", stat_res.st_size))
                    except OSError:
                        partial = True
                if budget < 0:
                    break
    except OSError:
        if strict_root:
            raise ServiceError("source_unavailable", "Session context directory is unavailable.") from None
        return [], True
    return found, partial


def _digest_report_head(
    mtime: float,
    project_name: str,
    project_root: Path,
    file_path: Path,
    kind: str,
    file_size: int,
) -> dict[str, Any]:
    rel = file_path.relative_to(project_root).as_posix()
    try:
        with file_path.open("rb") as stream:
            raw = stream.read(MAX_REPORT_HEAD_BYTES)
        text = raw.decode("utf-8", errors="replace")
    except OSError:
        text = ""

    fm: dict[str, Any] = {}
    body = text
    match = _FRONTMATTER_RE.match(text)
    if match:
        body = text[match.end() :]
        try:
            parsed = yaml.safe_load(match.group(1))
            if isinstance(parsed, dict):
                fm = parsed
        except yaml.YAMLError:
            fm = {}

    heading_match = _HEADING_RE.search(body)
    raw_title = (
        heading_match.group(1)
        if heading_match
        else str(fm.get("title") or fm.get("session") or file_path.stem)
    )
    title = " ".join(raw_title.split())[:140]
    raw_status = fm.get("status")
    status = str(raw_status)[:40] if raw_status is not None else None
    raw_verdict = fm.get("verdict")
    if raw_verdict is not None:
        verdict = " ".join(str(raw_verdict).split())[:120]
    else:
        verdict_match = _VERDICT_RE.search(body)
        verdict = (
            " ".join(verdict_match.group(1).strip("*_` ").split())[:120]
            if verdict_match
            else None
        )
    raw_sid = fm.get("session") or fm.get("session_id") or fm.get("id")
    session_id = str(raw_sid)[:64] if raw_sid is not None else None
    raw_goal = fm.get("goal")
    goal = " ".join(str(raw_goal).split())[:140] if raw_goal is not None else None

    return {
        "project": project_name,
        "relative_path": rel,
        "kind": kind,
        "title": title,
        "session_id": session_id,
        "status": status,
        "verdict": verdict,
        "goal": goal,
        "modified_utc": dt.datetime.fromtimestamp(mtime, tz=dt.timezone.utc).isoformat(timespec="seconds"),
        "bytes": file_size,
    }


def recent_session_reports(
    instance: Instance,
    scope: str = "instance",
    project: str | None = None,
    days: int = 3,
    limit: int = 10,
) -> Result:
    if (
        scope not in {"instance", "workspace"}
        or type(days) is not int
        or not 1 <= days <= 90
        or type(limit) is not int
        or not 1 <= limit <= 20
    ):
        raise ServiceError("validation_failed", "Provide valid scope, days (1..90) and limit (1..20).")
    if project is not None:
        identifier(project)

    targets: list[tuple[str, Path, bool]] = []
    missing_projects: list[dict[str, str]] = []
    partial = False

    if project is not None:
        if project == instance.project["id"] or project.casefold() == instance.project["name"].casefold():
            targets.append((instance.project["name"], instance.root, True))
        else:
            registry, loc_map, locations_present, _, _ = _load_registry_and_locations(instance)
            if registry is None:
                raise ServiceError("not_found", "The requested project is not registered.")
            matches = [
                entry
                for entry in registry.get("projects", [])
                if entry.get("id") == project
                or str(entry.get("name", "")).casefold() == project.casefold()
            ]
            if not matches:
                raise ServiceError("not_found", "The requested project is not registered.")
            entry = matches[0]
            raw_path = loc_map.get(entry["id"])
            if not locations_present or raw_path is None:
                partial = True
                missing_projects.append({"name": entry["name"], "reason": "location_missing"})
            else:
                proj_path = Path(raw_path).expanduser().resolve()
                if not proj_path.is_dir():
                    partial = True
                    missing_projects.append({"name": entry["name"], "reason": "directory_missing"})
                else:
                    targets.append((entry["name"], proj_path, False))
    elif scope == "instance":
        targets.append((instance.project["name"], instance.root, True))
    else:
        targets.append((instance.project["name"], instance.root, True))
        seen = {instance.root.resolve()}
        registry, loc_map, locations_present, _, _ = _load_registry_and_locations(instance)
        if registry is None:
            partial = True
            missing_projects.append({"name": "workspace-registry", "reason": "registry_missing"})
        else:
            if not locations_present:
                partial = True
                missing_projects.append({"name": "project-locations", "reason": "locations_missing"})
            for entry in registry.get("projects", []):
                if entry.get("status") != "active":
                    continue
                raw_path = loc_map.get(entry["id"])
                if raw_path is None:
                    partial = True
                    missing_projects.append({"name": entry["name"], "reason": "location_missing"})
                    continue
                proj_path = Path(raw_path).expanduser().resolve()
                if not proj_path.is_dir():
                    partial = True
                    missing_projects.append({"name": entry["name"], "reason": "directory_missing"})
                    continue
                if proj_path not in seen:
                    seen.add(proj_path)
                    targets.append((entry["name"], proj_path, False))

    cutoff_ts = dt.datetime.now(dt.timezone.utc).timestamp() - days * 86400
    candidates: list[tuple[float, str, Path, Path, str, int]] = []
    for proj_name, proj_root, strict_root in targets:
        found, scan_partial = _scan_session_context(
            proj_name, proj_root, cutoff_ts, strict_root=strict_root
        )
        candidates.extend(found)
        if scan_partial:
            partial = True

    candidates.sort(key=lambda item: (-item[0], item[1], item[3].as_posix()))
    total_matched = len(candidates)
    digests = [_digest_report_head(*item) for item in candidates[:limit]]
    return {
        "status": "partial" if partial else "ok",
        "data": {
            "scope": scope,
            "days": days,
            "limit": limit,
            "total_matched": total_matched,
            "returned": len(digests),
            "projects_scanned": [name for name, _, _ in targets],
            "missing_projects": missing_projects,
            "reports": digests,
        },
    }


def _collect_worktree_roots(repo_path: Path) -> set[Path]:
    roots: set[Path] = set()
    if not repo_path.is_dir() or not (repo_path / ".git").exists():
        return roots
    if not _git_config_safe(repo_path):
        return roots
    try:
        wt_proc = _run_bounded_git(repo_path, ["worktree", "list", "--porcelain"])
    except (OSError, subprocess.TimeoutExpired):
        return roots
    if wt_proc.returncode != 0:
        return roots
    for line in wt_proc.stdout.decode("utf-8", errors="replace").splitlines():
        if line.startswith("worktree "):
            roots.add(Path(line[9:].strip()).resolve())
    return roots


def _allowed_worktree_roots(instance: Instance) -> tuple[set[Path], bool]:
    ws_parent = instance.root.parent.resolve()
    allowed: set[Path] = {instance.root.resolve()}
    allowed.update(_collect_worktree_roots(instance.root))
    _, loc_map, _, _, has_ws = _load_registry_and_locations(instance)
    if has_ws:
        allowed.add((ws_parent / "worktrees").resolve())
        allowed.add((ws_parent / "eif-worktrees").resolve())
        for raw_path in loc_map.values():
            proj_path = Path(raw_path).expanduser().resolve()
            allowed.add(proj_path)
            allowed.update(_collect_worktree_roots(proj_path))
    return allowed, has_ws


def _resolve_target_worktree(instance: Instance, raw: str) -> Path:
    if (
        not isinstance(raw, str)
        or not raw.strip()
        or len(raw) > 260
        or any(ord(ch) < 32 for ch in raw)
    ):
        raise ServiceError("validation_failed", "Target worktree path is invalid.")
    normalized = raw.replace("\\", "/")
    parts = [part for part in normalized.split("/") if part]
    win_parts = [part for part in PureWindowsPath(raw).parts if part not in {"/", "\\"}]
    if _has_prohibited_part(parts) or _has_prohibited_part(win_parts):
        raise ServiceError("validation_failed", "Target worktree path escapes permitted boundaries.")

    allowed, has_ws = _allowed_worktree_roots(instance)
    ws_parent = instance.root.parent.resolve()

    def is_allowed(path: Path) -> bool:
        return any(path == root or path.is_relative_to(root) for root in allowed)

    if Path(raw).is_absolute() or PureWindowsPath(raw).drive:
        candidate = Path(raw).expanduser().resolve()
        if not is_allowed(candidate):
            raise ServiceError("validation_failed", "Target worktree is outside permitted workspace roots.")
        return candidate

    raw_direct = instance.root / normalized
    if os.path.lexists(raw_direct):
        direct = raw_direct.resolve()
        if is_allowed(direct):
            return direct
        raise ServiceError("validation_failed", "Target worktree is outside permitted workspace roots.")

    if has_ws:
        raw_sibling = ws_parent / normalized
        if os.path.lexists(raw_sibling):
            sibling = raw_sibling.resolve()
            if is_allowed(sibling):
                return sibling
            raise ServiceError("validation_failed", "Target worktree is outside permitted workspace roots.")
        sibling = raw_sibling.resolve()
        if is_allowed(sibling):
            return sibling

    direct = raw_direct.resolve()
    if is_allowed(direct):
        return direct
    raise ServiceError("validation_failed", "Target worktree is outside permitted workspace roots.")


def packet_admission(
    instance: Instance,
    packet: str,
    session: str | None = None,
    target_worktree: str | None = None,
) -> Result:
    identifier(packet)
    if session is not None:
        identifier(session)
    ordered, launches, mode, reason, next_session, closeout = _load_packet_state(instance, packet)

    handoff: dict[str, Any] | None = None
    if mode == MODE:
        decision, handoff = read_admission(instance, packet, ordered, launches, reason, session)
        if session is None and handoff is None:
            focus_session = decision.get("blocker") or decision.get("next_session")
            if isinstance(focus_session, str) and focus_session in launches:
                _, handoff = read_admission(instance, packet, ordered, launches, reason, focus_session)
    elif mode != "single_agent":
        if session is not None and session not in launches:
            raise ServiceError("not_found", "The session identifier is not present in this packet.")
        decision = invalid_mode()
    else:
        if session is not None and session not in launches:
            raise ServiceError("not_found", "The session identifier is not present in this packet.")
        decision = {
            "mode": "single_agent",
            "next_session": next_session,
            "blocker": None,
            "reason": reason or "single_agent_mode",
            "next_action": "use_packet_status",
            "enforcement": "none",
            "review_authority": "none",
        }

    worktree_info: dict[str, Any] | None = None
    wt_partial = False
    if target_worktree is not None:
        wt_path = _resolve_target_worktree(instance, target_worktree)
        ws_parent = instance.root.parent.resolve()
        label = _safe_location_label(wt_path, ws_parent)
        if not wt_path.exists():
            wt_partial = True
            worktree_info = {
                "label": label,
                "exists": False,
                "is_git_repo": False,
                "available": False,
                "reason": "directory_missing",
                "clean": None,
                "changed_count": None,
                "branch": None,
                "head": None,
                "matches_base_revision": None,
                "matches_current_revision": None,
            }
        elif not wt_path.is_dir():
            raise ServiceError("validation_failed", "Target worktree must be a directory.")
        else:
            git_info = _git_repo_state(wt_path, ws_parent, include_worktrees=False)
            if not git_info["available"]:
                wt_partial = True
            head = git_info.get("head")
            expected_base = handoff.get("base_revision") if isinstance(handoff, dict) else None
            expected_curr = handoff.get("current_revision") if isinstance(handoff, dict) else None
            matches_base = (
                head == expected_base
                if (head and isinstance(expected_base, str) and not expected_base.startswith("sha256:"))
                else None
            )
            matches_curr = (
                head == expected_curr
                if (head and isinstance(expected_curr, str) and not expected_curr.startswith("sha256:"))
                else None
            )
            worktree_info = {
                "label": label,
                "exists": True,
                "is_git_repo": git_info["is_git_repo"],
                "available": git_info["available"],
                "reason": git_info.get("reason"),
                "clean": (not git_info["dirty"]) if git_info["dirty"] is not None else None,
                "changed_count": git_info["changed_count"],
                "branch": git_info["branch"],
                "head": head,
                "matches_base_revision": matches_base,
                "matches_current_revision": matches_curr,
            }

    base_partial = bool(reason and reason != "completed_or_no_ready_session")
    data: dict[str, Any] = {
        "packet": packet,
        "closeout": closeout,
        "next_session": next_session,
        "reason": reason,
        "admission": decision,
    }
    if handoff is not None:
        data["handoff"] = handoff
    if worktree_info is not None:
        data["target_worktree"] = worktree_info
    return {"status": "partial" if (base_partial or wt_partial) else "ok", "data": data}
