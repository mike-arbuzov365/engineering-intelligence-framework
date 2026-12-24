# EIF Framework Release Proposal: Native 4-Role Subagent Bundle, T3 Code Orchestration Adapter & Fast Cross-Harness Hooks

- **Date:** 2026-12-24
- **Status:** Proposed (ready for next EIF release packet)
- **Originating Workspace Evidence:** `eif-control/workspace/harness/` (live production telemetry across 57+ multi-agent threads, 300+ runs, 3,000+ RTK-routed commands across Claude Code, Codex CLI `0.179.0`, and Antigravity inside T3 Code `v0.1.16`)
- **Governance Alignment:** Implements the owner-ratified 6-condition `subagent-delegation` policy (`eif-control/workspace/rules/subagent-delegation.md`) without weakening single-accountable-agent auditability.

---

## 1. Problem Statement

Production EIF packet execution with multi-provider orchestrators (such as T3 Code running Claude Opus/Sonnet, Codex Astra/Sol, and Antigravity Neon) revealed four concrete framework-level gaps:

1. **Context pollution in accountable agents:** Accountable orchestrators and session executors spent thousands of turns on raw log inspection, wide codebase sweeps, verbose test runs, and pre-review diff reads directly inside their primary context window—causing avoidable auto-compactions and 5-hour rate-limit hits.
2. **No portable native subagent definitions in EIF adapters:** EIF already defines *when* bounded delegation is legal (`subagent-delegation.md`), yet `adapters/claude-code/`, `adapters/codex/`, and Antigravity integrations do not ship ready-to-install, read-only/bounded subagent definitions with an enforceable `evidence-to-verify` output contract.
3. **Orchestration drift in multi-provider hosts (T3 Code):** Cross-thread launches without explicit `effort`/`reasoningEffort` or `projectId` silently degraded to `low` effort or `No project` (losing project-scoped MCP/config disables); repeated review failures lacked a circuit-breaker rule; full `t3_thread_read` polling pulled megabytes of child transcripts into the orchestrator.
4. **Windows hook latency & RTK/JEV friction:** Chaining stock hooks with PowerShell scripts added ~1.3s per tool call plus `HOOK-LAUNCHER` telemetry noise; stock `grep`/`cat`/`docker` rewrites failed on heredocs, MSYS `/c/...` paths, `$var` quoting, positional globs, GNU `grep --include`, `docker --format/--filter/--tail`, and withheld non-zero `rg` stderr; deferred MCP tool lists caused Claude to skip `jev_*` unless nudged via fast lifecycle hooks (`SessionStart` / `UserPromptSubmit`).

---

## 2. Proposed Additions for the Next EIF Version

### A. Canonical 4-Role Native Subagent Bundle (adapter-generated via `eifctl init` / `adapters/`)

Ship four narrow, non-recursive, non-mutating subagent templates aligned with `subagent-delegation.md`:

| Role | Purpose | Write / Remote Authority | Output Contract (`evidence-to-verify`) |
|---|---|---|---|
| `eif-explorer` (`eif_explorer`) | Broad read-only codebase, Graphify, and EIF packet search | Read-only; no writes, no remote calls, no recursion | `<= 35` lines: summary, exact `file:line` citations, checked-not-found paths, open gaps |
| `eif-log-analyst` (`eif_log_analyst`) | Heavy log, container output, read-only diagnostics, and transcript digestion | Strict read-only (Condition #5: zero remote mutations/budgeted polls); JEV-enabled | `<= 35` lines: counts, verbatim timestamped timeline, source pointers/`evidence_id`s |
| `eif-test-runner` (`eif_test_runner`) | Local build, test, lint, and `eif_verify_runtime` execution | Local execution only; no source edits (`Edit`/`Write`/`apply_patch` disallowed), no git commits | PASS: `<= 8` lines; FAIL: `<= 35` lines with exact command, exit code, top 3–5 unique failures |
| `eif-diff-critic` (`eif_diff_critic`) | Adversarial read-only second read of `git diff` *before* mandatory cross-family review | Strict read-only; JEV-enabled; never replaces cross-family review | `<= 40` lines: checked scope + findings ranked `BLOCKER` / `MAJOR` / `MINOR` with `file:line` |

**Per-adapter generation targets:**
- **Claude Code (`adapters/claude-code/`):** `.claude/agents/eif-*.md` (`model: sonnet`, `disallowedTools: Write, Edit, NotebookEdit, Agent, Task`, `maxTurns: 20–25`).
- **Codex (`adapters/codex/`, CLI `>= 0.179`):** `.codex/agents/eif_*.toml` (`sandbox_mode = "read-only"` except `workspace-write` for `eif_test_runner`) + `[features] multi_agent_v2 = true` + `[agents] max_threads = 2`, `max_depth = 1`.
- **Antigravity (`adapters/antigravity/`):** Routing section in `GEMINI.md` / `AGENTS.md` mapping the 4 roles onto built-in `research` and dynamic `define_subagent` / `invoke_subagent`.
- **Tier-1 Playbook & Skill alignment (replaces legacy blanket ban):** Update `playbooks/execution-packet-execution.md` (Step 4: `"One active agent, no delegation"`) and `skills/run-execution-packet/SKILL.md` (Clause 4: `"no delegation/spawn/team tools"`) so the framework itself codifies:
  1. Sequential single-accountable-agent packet sessions remain mandatory;
  2. Bounded read-only/local-verify delegation via the 4 canonical `eif-*` subagents is explicitly allowed;
  3. Hard anti-burn guardrails preserve the original limit-protection goal: **max 1–2 concurrent narrow subagents**, `max_depth = 1`, no parallel expensive `opus`/`xhigh` write-workers, and zero blind retries on limit/empty return (inline fallback).

### B. T3 Code Multi-Provider Orchestration Adapter (`adapters/t3-code/`)

Standardize proven multi-provider orchestration guardrails for EIF packet execution:
1. **Explicit launch contract:** Every child launch (`t3_thread_launch` / `delegate_task`) MUST pass explicit `projectId` (never `scratch` for repo work) and explicit effort (`reasoningEffort: "xhigh"` for Codex, `effort: "high"/"xhigh"` for Claude, `thought_level: "high"/"xhigh"` for Antigravity).
2. **Handoff-first coordination:** Session executors and reviewers write a compact `<= 35`-line structured handoff block (status, `commit_sha`, checks run, open findings) into the packet artifact; orchestrators read the handoff first and call `t3_thread_read` only on failure or discrepancy.
3. **Review circuit breaker:** After 2 failed review attempts on the same session, require a concise root-cause note before launching attempt 3.
4. **Context window economics:** Document and template Codex `model_auto_compact_token_limit = 240000` (empirically `0.0%` `>272k` calls across 3,000+ calls) alongside Claude's native 1M / ~367k auto-compact window.
5. **Zero-token automation guards:** Recommend `gate_script` on T3 Code `scheduled_tasks` so wakeup checks never burn LLM turns or fail silently on 5-hour rate limits.

### C. Fast Cross-Platform Python Hooks & Windows RTK 0.43+ Fixes (`integrations/rtk/` & `integrations/jev/`)

1. **Unified Python PreToolUse hook for Claude Code** (`~60ms` vs `~1.3s` double hook + PowerShell):
   - Eliminates `HOOK-LAUNCHER` telemetry noise and replaces PowerShell `PostToolUse`/`Stop` hooks with ~70ms Python equivalents.
   - Fixes empirically observed Windows RTK defects:
     - Exempts shell heredocs (`<<`), PowerShell here-strings (`@'`/`@"`), redirections (`>`, `<`), pipes (`|`), multi-file `cat`, and positional globs (`tests/*.dpr`).
     - Preserves `$var` expansion in double quotes when translating GNU `grep` → `rtk rg`.
     - Translates GNU `grep` flags (`-r`/`-R`/`-E` dropped so `-r` does not trigger `rg --replace`; `--include`/`--exclude`/`--exclude-dir` → `--glob`).
     - Normalizes Git Bash MSYS `/c/...` paths to `C:/...` in `rtk-runtime-guard.py`.
     - Routes `docker` with `--format`/`--filter`/`--tail`/`--since`/`--until`/`-q` and non-native whitespace commands to `direct-bounded` (`0` parse failures).
     - Surfaces bounded `stderr` on non-zero `bounded-rg` exit codes instead of withholding it.
     - Allows native PowerShell syntax (`Verb-Noun` cmdlets/functions, `$var = ...`, `[Type]::...`, `{`/`}` scriptblocks) in Codex's PowerShell PreToolUse hook.
2. **Fast `JEV-first` lifecycle hook for Claude Code** (`SessionStart`, `UserPromptSubmit`, `PostToolUse`):
   - Brings Claude to parity with Codex's `jev-first.py` by providing exact `ToolSearch` `select:` syntax for deferred `mcp__jev__jev_*` tools and writing metadata-only receipts to `~/.claude/logs/jev-first.jsonl`.

### D. Per-Project MCP Diet Convention (`docs/guides/` & `eifctl doctor`)

- Keep global user MCP config restricted to the small daily core (`eif-mcp`, `jev`, `noctisyn-mcp`, `context7`).
- Scope heavy domain/infra MCPs (`railway`, `commserver`, deployment plugins) strictly to the projects that use them (via `~/.claude.json` per-project entries—which automatically propagate to Git worktrees—`.codex/config.toml` per repo, and Antigravity workspace `.agents/plugins/`).
- Add a `eifctl doctor` advisory check flagging duplicate/conflicting local vs global `eif-mcp` scopes and unused `needs-auth` plugins.

---

## 3. Acceptance Criteria for Next EIF Release Implementation

- [ ] `eifctl init --adapter claude-code|codex|antigravity` can emit (opt-in or template) the 4 `eif-*` subagent definitions without mutating user-global files automatically.
- [ ] Unit tests cover all Windows RTK edge cases (heredoc, MSYS path, `$var` grep, positional glob, GNU `--include`, `docker --format`, non-zero `rg` stderr, PowerShell `Verb-Noun`/braces).
- [ ] Parity matrix (`adapters/parity-matrix.json`) records native subagent capabilities and `max_depth = 1` enforcement for Claude Code, Codex (`>= 0.179`), and Antigravity.
- [ ] Zero private workspace paths, credentials, emails, or host identifiers appear in any framework template.
