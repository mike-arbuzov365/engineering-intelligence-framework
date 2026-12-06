#!/usr/bin/env python3
"""All reader tools through the actual SDK, plus limits and failure paths."""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import importlib.util
import io
import importlib.metadata
import json
import sys
import tempfile
import threading
import time
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "scripts/tests"), str(ROOT / "scripts/tests/fixtures/eif_mcp")]


def main() -> int:
    if importlib.util.find_spec("mcp") is None:
        print("SKIPPED: mcp extra not installed")
        print("EIF-RESULT: passed=0 total=0")
        return 0
    from mcp import Client
    from engineering_intelligence_framework.eif_mcp.server import CATALOG, compact, create_server, wire_bytes
    from engineering_intelligence_framework.service import operations
    from engineering_intelligence_framework import cli
    from seed import seed

    checks = []

    def check(name, value):
        checks.append(bool(value))
        print(f"{'PASS' if value else 'FAIL'} {name}")

    async def run(root):
        server = create_server(root)
        before = {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in root.rglob("*") if p.is_file()}
        try:
            async with Client(server) as client:
                listed = await client.list_tools()
                serialized = compact(listed.model_dump(by_alias=True, exclude_none=True))
                check("catalog has twelve tools", len(listed.tools) == 12)
                check("catalog budget", len(serialized.encode()) <= 14336)
                print(f"tools/list bytes={len(serialized.encode())}")
                for tool in listed.tools:
                    annotations = tool.annotations.model_dump(by_alias=True, exclude_none=True)
                    check(tool.name + " strict read schema", tool.input_schema.get("additionalProperties") is False and annotations == {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False})
                requests = [
                    ("eif_capabilities", {}), ("eif_brief", {"task_kind": "packet_run"}),
                    ("eif_artifact_get", {"kind": "skill", "name": "run-execution-packet"}),
                    ("eif_knowledge_search", {"query": "cobalt"}), ("eif_packet_status", {"packet": "demo"}),
                    ("eif_doctor", {"detail": True}), ("eif_session_validate", {"session_id": "demo"}),
                    ("eif_session_resume_audit", {"session_id": "demo"}),
                    ("eif_delivery_check", {"action": "package", "scope": "synthetic"}),
                    ("eif_workspace_status", {}),
                    ("eif_recent_session_reports", {}),
                    ("eif_packet_admission", {"packet": "demo"}),
                ]
                results = {}
                for name, args in requests:
                    value = await client.call_tool(name, args)
                    data = value.structured_content
                    results[name] = data
                    check(name + " structured roundtrip", isinstance(data, dict) and json.loads(value.content[0].text) == data and len(data["request_id"]) == 32 and not value.is_error)
                    check(name + " byte limit", wire_bytes(value) <= (4096 if name == "eif_brief" else 24576))
                check("pinned packet route", results["eif_brief"]["data"].get("route", {}).get("skill") == "run-execution-packet")
                light = await client.call_tool("eif_brief", {"task_kind": "light"})
                light_data = light.structured_content["data"]
                check("light route requires no plan or skill", not light.is_error and light_data["route"] is None and light_data["read_list"] == [])
                structured = await client.call_tool("eif_brief", {"task_kind": "structured"})
                structured_data = structured.structured_content["data"]
                check("structured route uses pinned preparation and one task-scope template",
                      not structured.is_error and wire_bytes(structured) <= 4096 and structured_data["route"] is None
                      and [row["path"] for row in structured_data["read_list"]] == [
                          ".eif/runtime/playbooks/session-preparation.md", ".eif/runtime/templates/task-scope.md",
                      ])
                check("search result grounded", len(results["eif_knowledge_search"]["data"]["results"]) == 1)
                empty = await client.call_tool("eif_knowledge_search", {"query": "unmatched-phrase"})
                empty_data = empty.structured_content["data"]
                check("managed no-match retains coverage", not empty.is_error
                      and empty_data["source"]["mode"] == "managed" and empty_data["coverage"]["indexed"] > 0
                      and empty_data["coverage"]["malformed"] == empty_data["coverage"]["schema_invalid"] == 0
                      and empty_data["results"] == [])
                malformed = root / "knowledge/malformed.md"
                malformed.write_text("---\n[unfinished: list\n---\n", encoding="utf-8")
                try:
                    partial = await client.call_tool("eif_knowledge_search", {"query": "unmatched-phrase"})
                    check("managed no-match discloses partial coverage", not partial.is_error
                          and partial.structured_content["status"] in {"partial", "stale"}
                          and partial.structured_content["data"]["coverage"]["malformed"] == 1)
                finally:
                    malformed.unlink()
                lesson = root / "knowledge/username-lesson.md"
                original_note = (ROOT / "scripts/tests/fixtures/eif_mcp/username-lesson.md").read_text(encoding="utf-8")
                lesson.write_text(original_note, encoding="utf-8")
                try:
                    args = {"query": "username normalization"}
                    initial = await client.call_tool("eif_knowledge_search", args)
                    initial_match = initial.structured_content["data"]["results"][0]
                    lesson.write_text(original_note.replace("K17", "K18"), encoding="utf-8")
                    reopened = await client.call_tool("eif_knowledge_search", args)
                    reopened_match = reopened.structured_content["data"]["results"][0]
                    check("repeating the scoped lookup observes a changed source",
                          initial_match["path"] == reopened_match["path"] == "knowledge/username-lesson.md"
                          and "K17" in initial_match["excerpt"] and "K18" in reopened_match["excerpt"])
                finally:
                    lesson.unlink()
                check("dependency-ready session", results["eif_packet_status"]["data"]["next_session"] == "SESSION-001")
                check("session validation pass", results["eif_session_validate"]["data"]["verdict"] == "pass")
                check("resume audit pass", results["eif_session_resume_audit"]["data"]["verdict"] == "pass")
                check("doctor partial coverage", results["eif_doctor"]["status"] == "partial")
                check("design guard unavailable for core", results["eif_delivery_check"]["status"] == "unavailable")
                from test_service_golden import capture
                other = root.parent / "other-instance"
                assert capture(["new", str(other), "--project-name", "synthetic-other", "--adapter", "claude-code"], root.parent)["rc"] == 0
                knowledge = other / "knowledge"
                knowledge.mkdir(exist_ok=True)
                (knowledge / "sentinel.md").write_text("external-only-sentinel", encoding="utf-8")
                foreign = await client.call_tool("eif_knowledge_search", {"query": "external-only-sentinel"})
                check("another EIF instance is not searched", not foreign.structured_content["data"]["results"])
                external_notes = other / "external-notes"
                external_notes.mkdir()
                index = external_notes / "project-index.md"
                index.write_text("[Private convention](note.md)\n", encoding="utf-8")
                (external_notes / "note.md").write_text("---\nproject_format: own\n---\nexternal-only-sentinel\n", encoding="utf-8")
                config_path = other / ".eif/config.yaml"
                config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
                config["knowledge"] = {"root": "external-notes", "index_path": "external-notes/project-index.md", "managed": False}
                config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
                external = create_server(other)
                try:
                    async with Client(external) as external_client:
                        external_search = await external_client.call_tool("eif_knowledge_search", {"query": "external-only-sentinel"})
                        external_data = external_search.structured_content["data"]
                        check("external source returns a contained pointer and no scan coverage",
                              not external_search.is_error and external_search.structured_content["status"] == "unavailable"
                              and external_data["source"] == {"mode": "external", "root": "external-notes",
                                                               "index_path": "external-notes/project-index.md"}
                              and external_data["coverage"] is None and external_data["results"] == []
                              and "external-only-sentinel" not in external_search.content[0].text)
                        config["knowledge"].update(root="unavailable", index_path="unavailable/index.md")
                        config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
                        absent = await external_client.call_tool("eif_knowledge_search", {"query": "lesson"})
                        check("unavailable external folder is distinguished",
                              absent.structured_content["data"]["reason"] == "source_unavailable")
                        config["knowledge"].pop("managed")
                        config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
                        missing_managed = await external_client.call_tool("eif_knowledge_search", {"query": "lesson"})
                        check("old managed config with missing folder has a typed error",
                              missing_managed.is_error and missing_managed.structured_content["error"]["code"] == "source_unavailable")
                finally:
                    external.close()
                switched = await client.call_tool("eif_capabilities", {"instance_path": str(other)})
                check("root cannot be switched by a tool", switched.structured_content["error"]["code"] == "validation_failed")
                import os
                old_git_dir = os.environ.get("GIT_DIR")
                os.environ["GIT_DIR"] = str(other / ".git")
                try:
                    bounded = await client.call_tool("eif_session_resume_audit", {"session_id": "demo"})
                    check("inherited Git root cannot redirect audit", not bounded.is_error and bounded.structured_content["data"]["verdict"] == "pass")
                finally:
                    if old_git_dir is None:
                        os.environ.pop("GIT_DIR", None)
                    else:
                        os.environ["GIT_DIR"] = old_git_dir
                git_config = root / ".git/config"
                original_config = git_config.read_bytes()
                git_config.write_bytes(original_config + b'\n[include]\n\tpath = ../../external-config\n')
                try:
                    included = await client.call_tool("eif_session_resume_audit", {"session_id": "demo"})
                    check("Git include refused before snapshot", included.is_error and included.structured_content["error"]["code"] == "source_unavailable" and "external-config" not in included.content[0].text)
                finally:
                    git_config.write_bytes(original_config)
                outline = results["eif_artifact_get"]["data"]["sections"]
                page = await client.call_tool("eif_artifact_get", {"kind": "skill", "name": "run-execution-packet", "section": outline[0]["slug"], "max_chars": 8})
                check("explicit pagination", page.structured_content["status"] == "truncated" and bool(page.structured_content.get("next_cursor")))
                for name, args in [("eif_capabilities", {"approved": True}), ("eif_artifact_get", {"kind": "skill", "name": "../other"}), ("eif_session_validate", {"session_id": "/other"}), ("eif_knowledge_search", {"query": "query", "top": 21})]:
                    error = await client.call_tool(name, args)
                    check(name + " invalid input typed", error.is_error and error.structured_content["error"]["code"] == "validation_failed")
                unknown = await client.call_tool("unregistered", {})
                check("unknown tool typed", unknown.structured_content["error"]["code"] == "not_found")
                missing = await client.call_tool("eif_session_validate", {"session_id": "missing"})
                check("missing object typed", missing.structured_content["error"]["code"] == "not_found")
                saved = importlib.metadata.version
                importlib.metadata.version = lambda name: "99.0.0" if name == "engineering-intelligence-framework" else saved(name)
                try:
                    stale = await client.call_tool("eif_capabilities", {})
                    check("version mismatch explicit", stale.structured_content["status"] == "stale")
                finally:
                    importlib.metadata.version = saved
                saved_search = operations.knowledge_search
                operations.knowledge_search = lambda *args, **kw: {"status": "ok", "data": {"results": ["\\\"😀" * 20000]}}
                try:
                    huge = await client.call_tool("eif_knowledge_search", {"query": "synthetic"})
                    check("oversized Unicode result explicit", huge.structured_content["status"] == "truncated" and huge.structured_content["error"]["code"] == "result_truncated" and wire_bytes(huge) <= 24576)
                finally:
                    operations.knowledge_search = saved_search
        finally:
            server.close()
        advertised = create_server(root)

        async def unused_elicitation(*args):
            raise AssertionError("Reader must never request approval")

        try:
            async with Client(advertised, mode="legacy", elicitation_callback=unused_elicitation) as client:
                capability = await client.call_tool("eif_capabilities", {})
                check("client-advertised elicitation is reported", capability.structured_content["data"]["elicitation"] is True)
        finally:
            advertised.close()
        after = {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in root.rglob("*") if p.is_file()}
        check("reader writes no instance files", before == after)
        slow = create_server(root, deadline=0.03)
        lock = threading.Lock()
        active = maximum = 0

        def sleeping(*args):
            nonlocal active, maximum
            with lock:
                active += 1
                maximum = max(maximum, active)
            time.sleep(0.15)
            with lock:
                active -= 1
            return {"status": "ok", "data": {}}

        slow._dispatch = sleeping
        try:
            values = await asyncio.gather(slow.call_tool("eif_capabilities", {}), slow.call_tool("eif_capabilities", {}))
            check("read deadlines typed", all(v.structured_content["error"]["code"] == "source_unavailable" for v in values))
            await asyncio.sleep(0.2)
            check("worker remains serialized after timeout", maximum == 1)
        finally:
            slow.close()

    with tempfile.TemporaryDirectory(prefix="eif-mcp-memory-") as tmp:
        root = seed(Path(tmp) / "project")
        asyncio.run(run(root))
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            rc = cli.main(["mcp", "serve"])
        check("no implicit cwd root", rc == 3 and not out.getvalue())
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            rc = cli.main(["mcp", "serve", "--instance-path", str(Path(tmp))])
        check("non-instance startup rejected", rc == 3 and not out.getvalue())
    print(f"EIF-RESULT: passed={sum(checks)} total={len(checks)}")
    return 0 if all(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
