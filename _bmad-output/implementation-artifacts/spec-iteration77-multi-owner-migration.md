---
title: 'Iteration 77 Multi-owner Migration'
type: 'refactor'
created: '2026-11-30'
status: 'in-progress'
route: 'dispatch'
review_loop_iteration: 0
baseline_commit: 'adefd2bd9c0ba75e0f5937a6c85c3a0a17c6f43d'
context:
  - '{project-root}/AGENTS.md'
  - '{project-root}/docs/source/developer-guide/repository-responsibilities_zh.md'
  - '{project-root}/docs/_internal/opts/requirements/迭代77-实盘代码分层收敛/多组件迁移方案.md'
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** Iteration 77 has consolidated framework workflows, but factor coordination, journal composition, notification persistence, and managed sessions still sit in broad legacy packages. Their placement obscures ownership and creates cross-repository coupling.

**Approach:** Move each verified implementation to its actual owner while preserving framework projections and durable behavior. Keep neutral SDK/Execution/Runtime code independent of Backtrader object implementations; do not force local strategy state into an unsuitable package.

## Boundaries & Constraints

**Always:** Preserve order states, exception `.code`, UNKNOWN handling, source/scope binding, fail-closed behavior, existing public names and object identity during compatible migration. Preserve local pending/snapshot state, callback-before-ACK ordering, journal schema/digests/locks, and one-shot runtime cleanup. Preserve ordinary backtest/direct operation without optional components. Use existing dev checkouts; do not push, mutate accounts, or rewrite unrelated user changes.

**Never:** Do not put Backtrader Order/Position/Trade/Feed types in SDK or professional packages; do not make Cerebro import SDK/Runtime; do not replace notification persistence with Execution's unrelated order outbox; do not create a second dispatch authority; do not merge Runtime's isolated supervisor into the trading process; do not remove legacy compatibility entries during these intermediate units; do not claim structure/fake evidence proves account readiness.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Local factor facts | Broker/Strategy/targets with local orders and positions | Same snapshots, decision scope, errors, and SDK delegation | Original error codes and owner/freshness checks |
| Journal composition | Explicit ports and optional provider authority | Same SDK ports, exact type binding, and default registration behavior | Duplicate/conflicting authority remains refused |
| Notification persistence | Opaque canonical payloads, scoped journal, restart | Same durable schema, ordered redelivery, fee index atomicity | No automatic resend, empty reset, or resync without explicit policy |
| Managed sessions | Explicit SDK assembly/composition and Cerebro | Same preflight, owner-thread maintenance, Broker/Store callbacks and cleanup | No silent direct fallback or retry after uncertain close |
| Optional imports | Backtest, direct, Runtime root, isolated supervision | No new eager SDK/provider/Runtime imports | Missing optional dependency retains finite failure |

</frozen-after-approval>

## Code Map

- `backtrader/factor_execution/` -- BT-local facts and ContextVar coordinator; SDK query/claim/correlation implementations are already reused, not moved again.
- `backtrader/brokers/btapibroker/_broker_account_reads.py` -- Broker snapshot call surface; target package for factor adapters, with lazy imports to avoid cycles.
- `backtrader/execution/_journal_ports.py` -- BT error/facts injection and authority binding; schema and neutral operations already belong to Execution/SDK.
- `backtrader/execution/strategy_notification_outbox.py` -- two distinct durable formats: checkpoint Outbox v1 and notification Journal v2/v3; no equivalent generic Execution outbox exists.
- `backtrader/brokers/btapibroker/_btapi_strategy_events.py` -- BT payload/callback/ACK consumer remains in Broker after neutral storage migration.
- `backtrader/brokers/btapibroker/_broker_lifecycle.py` -- currently imports concrete Session classes; replace with BT-owned runtime-checkable protocols before moving owners.
- `backtrader/service/service_execution_session.py`, `managed_runtime_host.py` -- managed composition to relocate only after Broker no longer imports concrete legacy types.
- `backtrader/service/service_observation.py` -- explicit read-only composition; Runtime migration must preserve one close coordinator and retained uncertain resources.
- `/Users/yunjinqi/Documents/new_projects/bt_api_execution/src/bt_api_execution/` -- neutral notification storage owner; existing execution order journal is not a substitute.
- `/Users/yunjinqi/Documents/new_projects/bt_api_py/bt_api_py/` -- unified public facade for optional neutral storage; no BT imports.
- `/Users/yunjinqi/Documents/new_projects/bt_api_runtime/runtime/src/bt_api_runtime/` -- opt-in live composition owner; root and supervision stay lazy/isolated.

## Tasks & Acceptance

**Execution:**
- [ ] `backtrader/brokers/btapibroker/` and `backtrader/factor_execution/` -- move BT factor snapshots/coordination/facts with lazy compatible exports; preserve SDK delegation and decision-scope identity.
- [ ] `backtrader/brokers/btapibroker/` and `backtrader/execution/_journal_ports.py` -- move the complete BT journal adapter, preserving errors, provider authority, process defaults, and stable facts loader.
- [ ] `bt_api_execution` notification storage modules and tests -- extract opaque DTOs and both existing stores without schema/digest/DDL changes; prove independent import and persistence compatibility.
- [ ] `bt_api_py` facade, BT notification consumer, and legacy execution entry -- expose the same Execution objects and keep payload/callback association in BT.
- [ ] `backtrader/brokers/btapibroker/session_ports.py` and lifecycle tests -- replace concrete Session imports with exact BT protocols covering bind/start/poll/stop/cleanup hooks used by Broker.
- [ ] `bt_api_runtime` session/observation modules and tests -- move existing Session implementations behind lazy exports, consuming public BT adapters/ports only; retain distinct error/report contracts.
- [ ] Iteration 77 plan, owner matrix, responsibilities, and evidence -- mark actual completed units and remaining blocked/retained work without rewriting earlier acceptance records.

**Acceptance Criteria:**
- Given existing factor/journal callers, when canonical imports switch owners, then legacy exports resolve to the same objects and focused behavior tests pass.
- Given existing notification DB goldens/copies, when old/new readers process them, then schemas, digests, ACK/replay, v2 upgrade, scope mismatch, and rollback behavior remain compatible.
- Given managed Session fake lifecycles, when Runtime owns the session, then Broker/Store callback order, error codes, cleanup uncertainty, and single close remain unchanged.
- Given a runtime without Backtrader, when neutral Execution/SDK notification modules import, then they succeed without framework objects; Runtime root/supervision imports do not load Backtrader/SDK/providers.
- Given optional components are not selected, when backtest/direct run, then behavior and lazy import baselines do not regress.

## Implementation Notes

## Spec Change Log

## Review Triage Log

## Design Notes

Implement as three compatible units: BT factor/journal ownership; neutral notification persistence; Runtime sessions after protocol decoupling. No Cerebro hook is required for the initial Session move. Existing D5 no-shim intent conflicts with the current compatibility layer: this unit retains compatibility during migration and records final retirement separately rather than silently deleting public entries. Local pending/UNKNOWN, position snapshots, identity, and waiting-order state are retained unless a separate symbol-level proof establishes another safe owner.

## Verification

**Commands:**
- Managed Python: focused `pytest` suites for factors, journal ports, notification outbox/journal, Broker/Store/Feed, Runtime assembly/direct/supervision and new fake lifecycle tests.
- Managed Python: Ruff and compileall limited to changed files; AST/import probes proving SDK/Execution/Runtime boundaries.
- `git diff --check` in each affected repository; record commit/dirty state and leave unrelated files untouched.
- Package/source checks and any unavailable isolated installation or SimNow evidence must be explicitly marked `BLOCKED`/`NOT_RUN`, never inferred as passing.
