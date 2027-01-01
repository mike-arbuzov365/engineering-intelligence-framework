#!/usr/bin/env python3
"""Opt-in compact routing: real upgrades, fallback, drift and exact rollback."""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "scripts/tests")]
from engineering_intelligence_framework._impl.eif_init import _managed_block
from engineering_intelligence_framework.resources import framework_root
from engineering_intelligence_framework.service import Instance, ServiceError, workspace_tools
from test_service_golden import capture


def _git(root: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return proc.stdout.strip()


def _commit_all(root: Path, msg: str = "Synthetic commit") -> str:
    _git(root, "add", "-A")
    _git(
        root,
        "-c", "user.name=Synthetic Test",
        "-c", "user.email=synthetic@example.invalid",
        "-c", "core.hooksPath=" + os.devnull,
        "commit", "-m", msg,
    )
    return _git(root, "rev-parse", "HEAD")


def _make_junction_or_symlink(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        if os.name != "nt":
            raise
        proc = subprocess.run(
            [
                "powershell", "-NoProfile", "-NonInteractive", "-Command",
                "New-Item -ItemType Junction -Path $env:EIF_LINK -Target $env:EIF_TARGET | Out-Null",
            ],
            env=dict(os.environ, EIF_LINK=str(link), EIF_TARGET=str(target)),
            capture_output=True,
        )
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr.decode("utf-8", "replace"))


def _remove_junction_or_symlink(link: Path) -> None:
    if link.is_symlink():
        link.unlink()
    elif link.exists():
        os.rmdir(link)


def _check_cross_repo_tools(check) -> None:
    catalog_path = ROOT / "src/engineering_intelligence_framework/eif_mcp/catalog.json"
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    check("catalog exposes exactly 12 tools", len(catalog) == 12)
    catalog_bytes = len(json.dumps(catalog, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    check("catalog raw JSON within 14336 bytes", catalog_bytes <= 14336, f"bytes={catalog_bytes}")

    with tempfile.TemporaryDirectory(prefix="eif-w0-tools-") as tmp:
        base = Path(tmp).resolve()
        ws = base / "workspace"
        proj_a = base / "proj-a"
        proj_b = base / "proj-b"
        worktrees_dir = base / "worktrees"
        worktrees_dir.mkdir()
        outside = base / "outside-dir"
        outside.mkdir()
        (outside / "marker.txt").write_text("external\n", encoding="utf-8")

        ws_res = capture(["workspace", "new", str(ws), "--workspace-name", "synthetic-ws", "--adapter", "codex"], base)
        check("workspace created", ws_res["rc"] == 0, ws_res["stdout"] + ws_res["stderr"])
        pa_res = capture(["new", str(proj_a), "--project-name", "proj-a", "--adapter", "codex"], base)
        check("project a created", pa_res["rc"] == 0, pa_res["stdout"] + pa_res["stderr"])
        pb_res = capture(["new", str(proj_b), "--project-name", "proj-b", "--adapter", "codex"], base)
        check("project b created", pb_res["rc"] == 0, pb_res["stdout"] + pb_res["stderr"])

        _commit_all(ws, "Init workspace")
        sha_a = _commit_all(proj_a, "Init proj-a")
        _commit_all(proj_b, "Init proj-b")

        reg_a = capture(["projects", "add", str(proj_a), "--registry", str(ws / ".eif/projects.yaml")], ws)
        check("register proj-a", reg_a["rc"] == 0, reg_a["stdout"] + reg_a["stderr"])
        reg_b = capture(["projects", "add", str(proj_b), "--registry", str(ws / ".eif/projects.yaml")], ws)
        check("register proj-b", reg_b["rc"] == 0, reg_b["stdout"] + reg_b["stderr"])
        # Mark proj-b as detached in committed registry to verify active/detached filtering.
        reg_path = ws / ".eif/projects.yaml"
        reg_data = yaml.safe_load(reg_path.read_text(encoding="utf-8"))
        for entry in reg_data["projects"]:
            if entry["name"] == "proj-b":
                entry["status"] = "detached"
        reg_path.write_text("# Committed logical registry.\n" + yaml.safe_dump(reg_data, sort_keys=False), encoding="utf-8")

        wt_a = worktrees_dir / "wt-a"
        _git(proj_a, "worktree", "add", "-b", "feat/s001", str(wt_a), sha_a)
        (wt_a / "dirty.txt").write_text("pending change\n", encoding="utf-8")

        # Packet + orchestrated sequential handoff on workspace.
        pkt = ws / "planning/packets/PKT-DEMO"
        (pkt / "sessions").mkdir(parents=True)
        (pkt / "04-ROADMAP-demo.md").write_text(
            "---\norchestration_mode: orchestrated_sequential\n---\n## Session 001\n",
            encoding="utf-8",
        )
        (pkt / "sessions/SESSION-001-demo.md").write_text(
            "---\n"
            "id: SESSION-001\n"
            "status: completed\n"
            "depends_on: []\n"
            "orchestration:\n"
            "  attempt: 1\n"
            f"  base_revision: {sha_a}\n"
            f"  current_revision: {sha_a}\n"
            '  goal: "Verify cross-repo admission"\n'
            "  scope: [src]\n"
            "  no_touch: [other]\n"
            "  criteria:\n"
            '    AC-01: "Worktree matches base revision"\n'
            "---\n",
            encoding="utf-8",
        )

        # Recent and old session reports / checkpoints.
        ws_ctx = ws / ".session-context"
        ws_ctx.mkdir()
        cp = ws_ctx / "w0-session-001.md"
        cp.write_text(
            "---\nsession: SESSION-001\nstatus: in_progress\ngoal: Verify MCP reader\n---\n"
            "# Session 001 Checkpoint\nVerdict: PASS\n",
            encoding="utf-8",
        )
        sub_dir = ws_ctx / "run-01"
        sub_dir.mkdir()
        big_report = sub_dir / "REPORT.md"
        big_report.write_text(
            "# Live Run Report\nVerdict: OK\n\n" + ("log line\n" * 4000),
            encoding="utf-8",
        )
        old_cp = ws_ctx / "stale-old.md"
        old_cp.write_text("# Old Checkpoint\n", encoding="utf-8")
        old_ts = time.time() - 10 * 86400
        os.utime(old_cp, (old_ts, old_ts))

        proj_a_ctx = proj_a / ".session-context"
        proj_a_ctx.mkdir()
        (proj_a_ctx / "proj-a-note.md").write_text("# Project A Note\nResult: READY\n", encoding="utf-8")

        instance = Instance(ws)

        # 1. eif_workspace_status
        ws_res = workspace_tools.workspace_status(instance)
        ws_data = ws_res["data"]
        serialized_ws = json.dumps(ws_res, ensure_ascii=False, separators=(",", ":"))
        check(
            "workspace_status active projects and linked worktree",
            ws_res["status"] == "ok"
            and ws_data["detached_count"] == 1
            and len(ws_data["projects"]) == 1
            and ws_data["projects"][0]["name"] == "proj-a"
            and ws_data["projects"][0]["resolved"] is True
            and any(wt["label"] == "worktrees/wt-a" for wt in ws_data["projects"][0]["git"]["worktrees"])
            and not re.search(r'"(?:[A-Za-z]:[\\/]|/)', serialized_ws),
            serialized_ws[:600],
        )
        ws_all = workspace_tools.workspace_status(instance, include_detached=True)
        check("workspace_status include_detached=True", len(ws_all["data"]["projects"]) == 2)

        loc_path = ws / ".eif/local-state/project-locations.yaml"
        saved_loc = loc_path.read_bytes()
        loc_path.unlink()
        try:
            missing_loc = workspace_tools.workspace_status(instance)
            check(
                "workspace_status missing project-locations returns partial",
                missing_loc["status"] == "partial"
                and missing_loc["data"]["locations_present"] is False
                and missing_loc["data"]["projects"][0]["resolved"] is False
                and missing_loc["data"]["projects"][0]["reason"] == "location_missing",
            )
        finally:
            loc_path.write_bytes(saved_loc)

        # 2. eif_recent_session_reports
        rep_inst = workspace_tools.recent_session_reports(instance, scope="instance", days=3, limit=10)
        check(
            "recent_session_reports filters age and reads large report head",
            rep_inst["status"] == "ok"
            and rep_inst["data"]["total_matched"] == 2
            and rep_inst["data"]["returned"] == 2
            and any(r["kind"] == "report" and r["verdict"] == "OK" for r in rep_inst["data"]["reports"])
            and all("stale-old" not in r["relative_path"] for r in rep_inst["data"]["reports"]),
        )
        rep_ws = workspace_tools.recent_session_reports(instance, scope="workspace", days=3, limit=2)
        check(
            "recent_session_reports workspace scope + limit",
            rep_ws["status"] == "ok"
            and rep_ws["data"]["total_matched"] == 3
            and rep_ws["data"]["returned"] == 2
            and "proj-a" in rep_ws["data"]["projects_scanned"],
        )

        # 3. eif_packet_admission + containment
        adm = workspace_tools.packet_admission(instance, "PKT-DEMO", target_worktree="worktrees/wt-a")
        adm_data = adm["data"]
        check(
            "packet_admission reuses read_admission and inspects permitted worktree",
            adm_data["admission"]["reason"] == "review_missing"
            and adm_data["admission"]["blocker"] == "SESSION-001"
            and adm_data["target_worktree"]["exists"] is True
            and adm_data["target_worktree"]["clean"] is False
            and adm_data["target_worktree"]["matches_base_revision"] is True
            and adm_data["target_worktree"]["matches_current_revision"] is True
            and adm_data["target_worktree"]["label"] == "worktrees/wt-a",
        )

        missing_wt = workspace_tools.packet_admission(instance, "PKT-DEMO", target_worktree="worktrees/not-created-yet")
        check(
            "packet_admission missing permitted worktree returns partial",
            missing_wt["status"] == "partial"
            and missing_wt["data"]["target_worktree"]["exists"] is False
            and missing_wt["data"]["target_worktree"]["label"] == "worktrees/not-created-yet",
        )

        for bad_target in ("../outside-dir", str(outside), "outside-dir", "worktrees/../../outside-dir"):
            try:
                workspace_tools.packet_admission(instance, "PKT-DEMO", target_worktree=bad_target)
            except ServiceError as exc:
                check(f"packet_admission rejects escape ({bad_target[:12]})", exc.code == "validation_failed")
            else:
                check(f"packet_admission rejects escape ({bad_target[:12]})", False)

        escape_link = worktrees_dir / "escape-link"
        _make_junction_or_symlink(escape_link, outside)
        try:
            try:
                workspace_tools.packet_admission(instance, "PKT-DEMO", target_worktree="worktrees/escape-link")
            except ServiceError as exc:
                check("packet_admission rejects junction/symlink outside workspace", exc.code == "validation_failed")
            else:
                check("packet_admission rejects junction/symlink outside workspace", False)
        finally:
            _remove_junction_or_symlink(escape_link)

        if importlib.util.find_spec("mcp") is not None:
            from mcp import Client
            from engineering_intelligence_framework.eif_mcp.server import compact, create_server, wire_bytes

            async def check_mcp() -> None:
                server = create_server(ws)
                try:
                    async with Client(server) as client:
                        listed = await client.list_tools()
                        serialized = compact(listed.model_dump(by_alias=True, exclude_none=True))
                        list_bytes = len(serialized.encode("utf-8"))
                        print(f"tools/list bytes (12 tools)={list_bytes}")
                        check("MCP tools/list has 12 tools", len(listed.tools) == 12)
                        check(
                            "MCP tools/list budget <= 14336 bytes (<= 14 KiB)",
                            list_bytes <= 14336,
                            f"measured={list_bytes}",
                        )
                        bad_call = await client.call_tool(
                            "eif_packet_admission",
                            {"packet": "PKT-DEMO", "target_worktree": "../outside-dir"},
                        )
                        check(
                            "MCP rejects path escape with validation_failed",
                            bad_call.is_error and bad_call.structured_content["error"]["code"] == "validation_failed",
                        )
                        orig_ws_fn = workspace_tools.workspace_status
                        workspace_tools.workspace_status = lambda *a, **kw: {
                            "status": "ok",
                            "data": {"projects": ["x" * 20000]},
                        }
                        try:
                            oversized = await client.call_tool("eif_workspace_status", {})
                            check(
                                "MCP enforces 24576 byte limit on new tools",
                                oversized.structured_content["status"] == "truncated"
                                and oversized.structured_content["error"]["code"] == "result_truncated"
                                and wire_bytes(oversized) <= 24576,
                            )
                        finally:
                            workspace_tools.workspace_status = orig_ws_fn
                finally:
                    server.close()

            asyncio.run(check_mcp())

        _git(proj_a, "worktree", "remove", "--force", str(wt_a))

ADAPTERS = {"claude-code": "CLAUDE.md", "codex": "AGENTS.md", "cursor": ".cursor/rules/eif/governance.mdc", "hermes": ".hermes.md"}


def main() -> int:
    checks = []

    def check(name, value, detail=""):
        checks.append(bool(value))
        print(f"{'PASS' if value else 'FAIL'} {name}" + (": " + detail[-1000:] if not value else ""), flush=True)

    expected = json.loads((ROOT / "scripts/tests/fixtures/eif_mcp/legacy-blocks.json").read_text(encoding="utf-8"))
    with framework_root() as resources:
        for adapter, entry in ADAPTERS.items():
            for mode in ("greenfield", "coexist"):
                check(f"{adapter} {mode} legacy bytes unchanged", _managed_block(resources, "knowledge", "knowledge/index.md", mode, entry, True) == expected[adapter][mode] and _managed_block(resources, "knowledge", "knowledge/index.md", mode, entry, True, eif_mcp=False) == expected[adapter][mode])
                compact = _managed_block(resources, "knowledge", "knowledge/index.md", mode, entry, True, eif_mcp=True)
                check(f"{adapter} {mode} compact block budget", len(compact.encode("utf-8")) <= 2400)
    with tempfile.TemporaryDirectory(prefix="eif-mcp-compact-") as tmp:
        base = Path(tmp).resolve()
        for adapter, entry in ADAPTERS.items():
            for locale in ("en", "uk"):
                label = f"{adapter}/{locale}"
                project = base / f"{adapter}-{locale}"
                created = capture(["new", str(project), "--project-name", "synthetic-compact", "--adapter", adapter, "--locale", locale], base)
                check(label + " instance created", created["rc"] == 0, created["stdout"] + created["stderr"])
                path = project / entry
                legacy = path.read_bytes()
                config_path = project / ".eif/config.yaml"
                config = yaml.safe_load(config_path.read_text(encoding="utf-8"))

                def configure(enabled):
                    config.setdefault("integrations", {})["eif_mcp"] = {"enabled": enabled}
                    config_path.write_text(yaml.safe_dump(config, sort_keys=False, allow_unicode=True), encoding="utf-8", newline="\n")

                upgrade = ["upgrade", "--instance-path", str(project), "--allow-dirty-project"]
                configure(False)
                disabled = capture(upgrade, base)
                check(label + " explicit disabled preserves bytes", disabled["rc"] == 0 and path.read_bytes() == legacy, disabled["stdout"] + disabled["stderr"])
                configure(True)
                chosen_config = config_path.read_bytes()
                enabled = capture(upgrade, base)
                compact = path.read_text(encoding="utf-8")
                check(label + " real opt-in upgrade", enabled["rc"] == 0 and "<!-- EIF:MCP reader -->" in compact, enabled["stdout"] + enabled["stderr"])
                check(label + " config preserved by upgrade", config_path.read_bytes() == chosen_config)
                check(label + " fallback and markers", compact.count("<!-- EIF:BEGIN") == compact.count("<!-- EIF:END -->") == 1 and all(token in compact for token in ("eif_brief(task_kind)", "eifctl doctor --instance-path .", 'eifctl search "<query>" --knowledge-root "knowledge"', "operating-protocol.md")))
                fallback_policy = ".eif/runtime/playbooks/engineering-intelligence-operating-protocol.md"
                check(label + " compact fallback points to installed routing policy",
                      fallback_policy in compact and (project / fallback_policy).is_file())
                health = capture(["doctor", "--instance-path", str(project)], base)
                check(label + " configured never healthy", health["rc"] == 0 and "integration eif_mcp" in health["stdout"] and "state=configured" in health["stdout"], health["stdout"] + health["stderr"])
                path.write_text(compact.replace("eif_brief(task_kind)", "missing-route"), encoding="utf-8", newline="\n")
                drift = capture(["doctor", "--instance-path", str(project)], base)
                check(label + " missing route detected", drift["rc"] == 1 and "compact MCP block" in drift["stdout"])
                path.write_text(compact, encoding="utf-8", newline="\n")
                configure(False)
                rolled_back = capture(upgrade, base)
                check(label + " rollback restores exact legacy bytes", rolled_back["rc"] == 0 and path.read_bytes() == legacy, rolled_back["stdout"] + rolled_back["stderr"])
        # The lightweight path must also respect an unmanaged/coexisting
        # project's retrieval ownership and canonical authority markers.
        with framework_root() as resources:
            text = _managed_block(resources, "external-notes", "external-notes/index.md", "coexist", "AGENTS.md", False, eif_mcp=True)
        check("unmanaged/coexist authority preserved", "knowledge is not managed by EIF" in text and "EIF is NOT this project's sole or" in text)
        check("unmanaged compact fallback uses the project's retrieval policy",
              "existing retrieval policy" in text and "eifctl search" not in text and "--knowledge-root" not in text)
    schema = json.loads((ROOT / "core/schemas/integration-health-result.schema.json").read_text(encoding="utf-8"))
    fixture = json.loads((ROOT / "scripts/tests/fixtures/integrations/health-disabled.valid.json").read_text(encoding="utf-8"))
    fixture.update(integration="eif_mcp", provider="eif-mcp", state="configured")
    check("configured reader health schema", Draft202012Validator(schema).is_valid(fixture))
    fixture["integration"] = "other-provider"
    check("configured cannot certify another integration", not Draft202012Validator(schema).is_valid(fixture))
    _check_cross_repo_tools(check)
    print(f"EIF-RESULT: passed={sum(checks)} total={len(checks)}")
    return 0 if all(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
