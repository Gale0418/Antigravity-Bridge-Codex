---
name: antigravity-bridge-codex
description: Use when Codex needs to collaborate with the user's locally authenticated Antigravity / Gemini session, especially for long-running work where progress, delivery ambiguity, and safe handoff to another worker must be tracked explicitly.
metadata:
  version: 0.3.0
---

# Antigravity Bridge Codex

## Purpose

Use this skill to coordinate Codex with the user's local Antigravity application. Gemini is normally the creative/heavy execution worker; Codex owns scope, supervision, verification, and final acceptance.

The bridge is **progress-aware**. No final answer yet does not mean the worker is stalled while trajectory/search/tool/file activity is still advancing.

## Primary entry points

Prefer these surfaces for normal work:

- MCP: `mcp/antigravity_bridge_server_v2.py`
- CLI: `scripts/antigravity_bridge_v2.py`
- Installer: `scripts/install_v2.py` or `scripts/install-v2.ps1`

### Default prompt transport

New `antigravity_prompt` and `prompt` calls use the official Antigravity CLI
(`agy`) by default. The bridge discovers the Google installer location
`~/.local/bin/agy` on macOS/Linux even when the desktop host omits it from PATH.
For Gemini 4 Orchestrator (Neon), pass `model: gemini-pro-orchestrator-neon`
in MCP or `--model gemini-pro-orchestrator-neon` on the CLI.

Reuse the same request ID and task packet to replay its journal receipt. Use
`transport: rpc` or `--transport rpc` when reconciling a prior RPC request or
continuing its Hub cascade. `auto` explicitly selects the legacy RPC-first
route. Use `rpc` or `auto` for calls using a lane owner lease. `health`,
`discover`, and the legacy `smoke` command check the desktop RPC path.
For a live agy smoke test, use `prompt` with a fixed response marker and
`--no-transcript`, leaving transport unspecified.

For text-only requests that do not need project files, use an empty local
workspace directory. When multiple Antigravity projects match the workspace
equally well, the bridge leaves project selection to the official CLI and
reports `project_source: ambiguous_workspace_match`. To use a particular
Antigravity project, pass its verified `project_id` explicitly.

The older `scripts/antigravity_bridge.py`, `mcp/antigravity_bridge_server.py`, `scripts/install.py`, and PowerShell RPC helpers remain a **compatibility transport / diagnostic layer**. The packaged `legacy-mcp` variant keeps these entry points available for older hosts. Do not describe the repository as fully Rust yet.

## Platform Scope

Windows and macOS are supported by the bundled discovery and installation flows. Linux/WSL discovery is supported through the documented Antigravity log locations, but UNC and WSL virtual workspace paths still require explicit verification.

## Architecture

Rust 1.98.1 provides the new supervisor/state-machine layer:

- `rust/abc-core`: deterministic progress and handoff policy
- `rust/abc-supervisor`: persistent watchdog process used by the v2 bridge when installed

The mature Python compatibility layer still provides:

- Antigravity localhost RPC
- request journal and idempotency
- session discovery
- official agy CLI dispatch and legacy RPC fallback
- proven delivery semantics

Never weaken those delivery guarantees merely to make failover faster.

## Delegation authorization boundary

When this skill is invoked, treat delegation through this specific bridge as pre-authorized for the user's **current task/workspace scope**.

Do not stop to ask for conceptual confirmation merely because the collaborator is named Gemini or Antigravity.

This pre-authorization does **not**:

- authorize unrelated Gemini services or external proxies;
- expand filesystem scope beyond what the user granted;
- bypass OS, sandbox, Antigravity UI, account/login, elevation, or runtime permissions;
- guarantee model inference remains on-device.

The legacy RPC transport uses localhost. The official CLI and desktop app may
both send task inputs to the configured model service for inference.

## Mandatory progress rule

Never equate silence with failure.

Before declaring Antigravity stalled, inspect the supervisor/trajectory facts. Meaningful progress includes at least:

- trajectory step growth;
- planner response growth;
- search/tool/browser/command/file events;
- new error/status evidence;
- other deterministic changes represented by the progress signature.

The state model is:

- `ACTIVE`: meaningful progress is advancing;
- `QUIET`: no new event yet, but inside the idle budget;
- `SUSPECT`: quiet long enough to warrant attention;
- `ACTIVE_PENDING`: the current response slice ended while work still appears alive;
- `INPUT_REQUIRED`: a real runtime/login/UI permission event;
- `DELIVERY_UNKNOWN`: a request may already have been accepted;
- `STALLED`: no meaningful progress beyond the adaptive idle threshold;
- `DONE`: completion marker observed.

If the state is `ACTIVE`, `QUIET`, `SUSPECT`, or `ACTIVE_PENDING`, keep waiting/reconciling the same request instead of creating a replacement writer.

## Transport fallback is not agent handoff

Keep these decisions separate:

1. **Transport fallback**: may the same Gemini request move from private RPC to `agy`?
2. **Agent handoff**: may Luna or another worker take over the task?

A receipt with `safe_to_fallback = false` must never be re-sent through another transport.

A same-workspace writer handoff is allowed only when the receipt explicitly returns:

```text
may_handoff_write = true
```

Do not infer write safety from a local timeout, lane cancellation, or the absence of a final response.

The following delivery states are always fenced from a second same-workspace writer:

- `PREPARING`
- `IN_PROGRESS`
- `DELIVERING`
- `ACCEPTED_PENDING`
- `INPUT_REQUIRED`
- `DELIVERY_UNKNOWN`
- `AGY_FALLBACK_PENDING`

`may_handoff_read = true` may be used for read-only Luna warm standby or review while write takeover remains forbidden.

## Role split

Default routing:

- **Gemini / Antigravity:** primary heavy writer, coder, creative scout, large first pass.
- **Codex:** planner, scope controller, reviewer, final verifier.
- **Luna / secondary worker:** bounded finisher or reviewer; same-workspace writing only after explicit write-safe handoff.

Codex may directly apply a small localized fix when delegation would cost more than the work itself.

## Normal workflow

1. Resolve the exact workspace/task scope.
2. Use the v2 MCP tool or `scripts/antigravity_bridge_v2.py prompt`.
3. Give Gemini a compact task packet: goal, relevant files/area, constraints, deliverables, acceptance checks, stop conditions.
4. Retain the request ID and receipt.
5. While progress continues, reconcile/wait instead of sending “are you done?” prompts.
6. If a response slice ends in `ACTIVE_PENDING`, continue with the same request/cascade.
7. If runtime permission is required, surface the concrete event; after it is resolved, continue the same cascade.
8. Only start another writer when `may_handoff_write` is explicitly true.
9. Inspect the resulting files/response/test evidence yourself.
10. Claim completion only after verification.

Use `references/delegation-contract.md` for a reusable task-packet format and `references/collaboration-playbook.md` for multi-turn collaboration style.

## Traditional Chinese behavior

When the user is speaking Traditional Chinese:

- instruct Gemini to answer in zh-TW unless the artifact requires another language;
- use Taiwanese Traditional Chinese terminology in prose/comments;
- preserve the user's established collaboration tone when appropriate;
- do not translate code identifiers unnecessarily.

## Permission events

### Session authentication recovery

A localhost HTTP 401/403 or `session expired or is not authorized` can mean
a rotated CSRF token, not an expired account login. Discovery prefers the token
of the exact live language-server PID on Windows, macOS, and Linux, with the
log token as a compatibility fallback. Never print process command lines or tokens.

Before asking the user to log in again, run the installed package's fresh v2 CLI:

```text
python scripts/antigravity_bridge_v2.py health
```

Use the installed absolute Python/script paths when the desktop PATH differs.
Inspect `details.probe`: a successful probe confirms the current RPC session;
an old pending journal entry may still keep the aggregate status at
`INPUT_REQUIRED` or `DELIVERY_UNKNOWN`. Do not describe that alone as a login failure.

After a package update, an already-running MCP server may still hold old Python
code. Use the fresh CLI if MCP still fails; reload the plugin/session when convenient.
Preserve the original request ID, prompt, workspace, and receipt when reconciling
pending delivery. Never create a replacement request solely to test authentication.
If fresh discovery and the read-only probe still fail, report the concrete error
and any actual runtime/login event instead of claiming the bridge is offline.

### Missing trajectory and delivery recovery

`HTTP 500; trajectory not found` means the requested cascade cannot be loaded;
it does not mean the whole bridge or account is offline. Check `health` and the
receipt's `error_code`, `dispatch_phase`, and **delivery_state**, not status alone.

- `status = INPUT_REQUIRED` with `delivery_state = NOT_SENT` is a failure before
  the user prompt was sent. After session recovery, retry the exact original
  request ID and task packet. Do not switch transport while authorization fails.
- `DELIVERY_UNKNOWN`, or `INPUT_REQUIRED` after sending, must reconcile the
  original cascade. A missing trajectory alone never authorizes a replacement
  send, journal reset, or second writer. Older receipts without phase evidence
  retain this fence; do not guess their delivery stage.
- `StartCascade` creates an empty cascade; `SendUserCascadeMessage` delivers the
  task. A timeout before the send may leave an empty cascade, but the prompt is
  still `NOT_SENT`. The server's acknowledged cascade ID is authoritative.

Read-only authentication recovery rediscoveries are bounded to one retry within
the RPC deadline. Send/create calls are not automatically retried. After syncing
the skill/plugin, verify with a fresh installed CLI; running MCP processes may
still hold earlier code until the plugin/session is reloaded.

Treat the following as real permission/runtime problems rather than conceptual delegation questions:

- expired or missing Antigravity login;
- OS or sandbox denial;
- Antigravity UI approval prompts;
- elevation/sudo requirements;
- an operation outside the user-granted workspace/task scope.

Do not repeatedly ask the user whether Codex is allowed to “use Gemini” through this bridge when the only issue is the collaborator identity.

## Verification

A confident worker summary is not evidence by itself.

Verify at least one concrete surface appropriate to the task:

- expected marker appears in the planner response;
- receipt reports `DONE` / completed delivery;
- expected file exists and contains the required change;
- tests/checks pass;
- claimed web access is supported by trajectory search events;
- GitHub/main commit SHA actually contains the change when remote persistence matters.

For maintenance of the bridge itself, prefer:

```bash
python3 -m unittest discover -s tests -p 'test_*.py'
```

and, when Rust 1.98.1 is available:

```bash
cargo +1.98.1 check --manifest-path rust/Cargo.toml --workspace --all-targets --locked
cargo +1.98.1 test --manifest-path rust/Cargo.toml --workspace --all-targets --locked
```

On Windows, use the installed real Python interpreter rather than a Windows
Store alias. Run the offline `tests/Test-*.ps1` contract checks in PowerShell 7;
`Test-E2E-Smoke.ps1` is a live check. `-SkipRpcMessage` skips cascade creation but still requires an authenticated read-only `GetUserStatus` RPC probe,
and `-AllowUnavailable` permits an explicit `SKIP` only when no language-server
process is found. Neither option makes unverified discovery a passing test.

## Resource discipline

- Keep raw trajectories off by default; they can be large.
- The Rust watchdog must be persistent per wait call, not spawned once per polling iteration.
- Supervisor caches must remain bounded.
- Do not start duplicate Antigravity GUI processes when an existing process may still be alive.
- Do not kill or restart processes not proven to be bridge-owned.

## References

Read only what is relevant:

- `references/progress-aware-supervisor.md` — watchdog and state model
- `references/delegation-contract.md` — task packet / delivery identity
- `references/collaboration-playbook.md` — Codex ↔ Gemini collaboration pattern
- `references/known-gotchas.md` — transport/version pitfalls
- `references/streaming-event-protocol.md` — trajectory interpretation
- `references/verification-gate.md` — acceptance evidence
- `references/skill-packaging.md` — packaging/install contract

## Hard safety rule

If delivery may still be accepted or the original Antigravity worker may resume, **do not create a second writer in the same workspace**. A local timeout is never proof that the remote worker stopped.

## Skill updates (optional maintenance)

Once per session when this Skill is invoked, if the local helper and Python are available and network access is permitted, run `python <skill-root>/scripts/skill_update.py check --automatic`. Mention only UPDATE_AVAILABLE once with installed/latest versions and release link; skip all other results and continue. Never update an active collaboration, running supervisor, or current session. For explicit /update-check, /update, /rollback, /doctor, /upstream-check or channel selection, read SKILL-MAINTENANCE.md and use the local helper. /update only verifies and stages a published package. The existing reviewed bridge installer owns MCP registration, Rust supervisor and transactional managed-item replacement; do not replace plugin caches, live journals, workspaces or trust settings with the generic updater. No telemetry.
