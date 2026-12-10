# Hold Court — Autonomous Transaction Investigation Engine (Milestone 5)

This document describes the Milestone 5 **Autonomous Transaction Investigation Engine** implemented in `backend/app/investigation/` and `backend/app/schemas/investigation.py`.

---

## 1. Architecture & Strict Boundaries

The M5 engine orchestrates deterministic, read-only transaction investigations on top of the M4 Agent Capability Registry while reading M3 simulator entities and M2 append-only ledger records:

- `contracts.py`: Versioned M4 capability contracts (`1.0.0`) and strict allowlist-validated JSON Schemas / Pydantic v2 models for all seven investigation capabilities.
- `analyzers.py`: Pure, deterministic, integer-only analyzers operating solely on observable behavioral, delivery, refund, pricing, entity-link, and ledger signals. **Simulator scenario names (`scenario_type`), `is_suspicious_pattern` flags, and `expected_signals` are never read or trusted as investigation evidence.**
- `handlers.py`: Seven deterministic, read-only M4 `CapabilityHandler` implementations (`register_investigation_handlers()`).
- `provenance.py`: Canonical SHA-256 fingerprinting (`compute_finding_fingerprint`, `compute_evidence_fingerprint`) and read-only `ProvenanceVerifier` validating every cited M2/M3 evidence reference against the active `run_id`.
- `models.py`: SQLAlchemy ORM models (`Investigation`, `InvestigationStep`, `InvestigationStepAttempt`, `InvestigationRecoveryEvent`, `InvestigationEvidence`, `InvestigationFinding`, `FindingExecutionLink`, `InvestigationReport`) with ORM immutability and lifecycle guards.
- `repository.py`: Controlled persistence gateway using atomic lease/fencing transitions (`claim_step_lease`), write-once execution bindings, and read-only M4 `CapabilityExecution` inspection.
- `service.py`: `register_investigation_capabilities()` bootstrap and `InvestigationService` orchestrator handling idempotent investigation creation, lease-fenced execution, crash recovery, deduplication, and persisted risk reporting.

### Read-Only & Non-Execution Guarantees
- M5 **never** writes, releases, refunds, holds, or mutates M2 ledger tables.
- M5 **never** modifies M3 simulator transactions, deliveries, refunds, or scenarios.
- M5 **never** mutates, cancels, timeouts, or deletes M4 `CapabilityExecution` (`capability_executions`) rows.
- M5 uses **no LLM calls** and **never issues fraud verdicts**. Risk scores and recommended actions are advisory investigation outputs only.

---

## 2. Seven Deterministic Investigation Capabilities

| Order | `capability_id` | Required Permissions | Purpose |
|---:|---|---|---|
| 1 | `buyer_velocity_analysis` | `READ_TRANSACTION`, `READ_BUYER_HISTORY` | Buyer purchase cadence, declined attempt bursts, post-signup timing |
| 2 | `delivery_evidence_analysis` | `READ_TRANSACTION`, `READ_EVIDENCE`, `ANALYZE_DELIVERY` | Missing delivery on paid purchases, excessive download counts, delivery confirmation |
| 3 | `refund_history_analysis` | `READ_TRANSACTION`, `READ_EVIDENCE`, `READ_BUYER_HISTORY`, `ANALYZE_REFUNDS` | Buyer refund-to-purchase ratios, high-ratio refunds, M2 ledger escalation/approval posture |
| 4 | `transaction_pattern_analysis` | `READ_TRANSACTION`, `READ_CREATOR_HISTORY` | Creator velocity bursts and amount-outlier detection against deterministic bounded product baselines |
| 5 | `entity_relationship_analysis` | `READ_TRANSACTION`, `READ_EVIDENCE`, `READ_BUYER_HISTORY`, `READ_CREATOR_HISTORY` | Shared `device_id` and `synthetic_ip` overlap across distinct buyers in the run |
| 6 | `evidence_summarization` | `READ_TRANSACTION`, `READ_EVIDENCE` | Cross-source provenance verification and M3-to-M2 ledger linkage verification |
| 7 | `risk_assessment` | `READ_TRANSACTION`, `READ_EVIDENCE`, `ANALYZE_RISK`, `PROPOSE_DECISION` | Integer-only risk & confidence scoring, category caps, duplicate suppression, and `INDETERMINATE` evaluation |

`Permission.ANALYZE_RISK` was added to the closed `Permission` vocabulary in `backend/app/schemas/registry.py`.

---

## 3. Bounded Queries & Deterministic Baseline Sampling

All M5 queries against M3 (`SimulatorRepository`) and M2 (`LedgerRepository`) are strictly run-scoped, deterministically ordered, and bounded via SQL `LIMIT` before materializing results.

For comparable-product baseline sampling (`sample_comparable_products_for_run` in `backend/app/simulator/repository.py`):
1. Applies explicit deterministic ordering (`ORDER BY sim_products.created_at ASC, sim_products.product_id ASC`) **before** `LIMIT`.
2. Executes an exact `SELECT COUNT(*)` over the identical filter predicate in the same read-only session.
3. Persists `baseline_sample_size`, `baseline_query_limit`, `baseline_total_comparable_count`, `baseline_truncated`, `baseline_coverage` (`COMPLETE` vs `INCOMPLETE`), `baseline_ordering`, `baseline_scope`, `confidence_penalty_applied`, and `confidence_adjustment_reason`.
4. Whenever `baseline_total_comparable_count > baseline_query_limit`, marks `baseline_coverage = INCOMPLETE`, prohibits population-wide claims in finding summaries, and deterministically penalizes and caps confidence (`<= 65` on outlier findings, `<= 70` on overall risk assessment).

---

## 4. Attempt Lifecycle, Runtime Identity, and Recovery Semantics

### M4 Execution Boundary & Accepted At-Least-Once Semantics
- M4 executes handlers via an in-process `ThreadPoolExecutor(max_workers=1)`, where `shutdown(wait=False)` cannot forcibly terminate an uncooperative Python thread.
- Therefore, M5 **does not promise exactly-once handler execution**. Instead, M5 guarantees **safe at-least-once execution** over deterministic, read-only handlers paired with deterministic finding/evidence deduplication.
- **M4 Immutability:** M5 inspects M4 `CapabilityExecution` rows read-only (`get_m4_execution` / `get_m4_execution_by_idempotency_scope`) and **never** updates, timeouts, cancels, or deletes them.
- **Reconciliation by M4 Status:**
  - `SUCCEEDED`: Reconcile attempt and step to `SUCCEEDED`, reuse stored `output_payload`, ingest/deduplicate findings, and never retry.
  - `FAILED` / `TIMED_OUT` / `CANCELLED`: Reconcile attempt to `FAILED` and consider a bounded new attempt (`attempt_number + 1`) up to `max_step_attempts`.
  - `PENDING` / `RUNNING`: **Defer recovery** (`DEFERRED_UNRESOLVED_EXECUTION`, step `-> AWAITING_RECOVERY`). An expired M4 timeout or expired M5 lease is **never** treated as proof that the Python worker thread stopped. Superseding an unresolved attempt to `UNRESOLVED_ORPHANED` is permitted only when prior runtime process termination is independently verified (`confirmed_exited_runtime_ids` or `verify_runtime_exited` callback in single-node in-process deployments).

### `investigation_step_attempts` Lifecycle & Write-Once Guarantees
Each attempt row enforces a strict mutable lifecycle protected by **both** SQLAlchemy ORM listeners (`backend/app/investigation/models.py`) and SQLite triggers (`backend/app/database/session.py`):

- **Allowed transitions only:**
  - `PLANNED -> DISPATCHED`
  - `DISPATCHED -> SUCCEEDED | FAILED | UNRESOLVED_ORPHANED`
- **No deletions:** `BEFORE DELETE` aborts unconditionally.
- **Terminal immutability:** `SUCCEEDED`, `FAILED`, and `UNRESOLVED_ORPHANED` rows reject all updates.
- **Immutable creation snapshot:** `attempt_id`, `investigation_id`, `step_id`, `attempt_number`, `idempotency_key` (`m5:{investigation_id}:{step_id}:att:{attempt_number}`), `input_fingerprint`, `normalized_input_json`, `resolved_*`, `caller_principal_id`, `fencing_token`, `created_by_runtime_instance_id`, and `created_at` are locked from `INSERT` onward.
- **Write-once runtime & M4 execution bindings:**
  - `created_by_runtime_instance_id` is populated at `PLANNED` creation and immutable.
  - `dispatch_worker_instance_id` starts `NULL` and is populated **once** during `PLANNED -> DISPATCHED` by the runtime performing dispatch; subsequent modification or clearing aborts.
  - `m4_execution_id` starts `NULL` and may be bound **at most once** (`NULL -> execution_id`); subsequent modification or clearing aborts.
- **Crash recovery of `PLANNED` rows:** Reuses the existing `PLANNED` row, validates `input_fingerprint`, preserves `created_by_runtime_instance_id` and the original `idempotency_key`, and records the recovering dispatcher in `dispatch_worker_instance_id` on `PLANNED -> DISPATCHED`.
- **Append-only recovery history:** All recovery/reconciliation decisions are recorded in `investigation_recovery_events` (protected by ORM and SQLite `BEFORE UPDATE` / `BEFORE DELETE` triggers).

---

## 5. Finding Deduplication & Provenance

- `investigation_findings` enforces `UNIQUE (investigation_id, finding_fingerprint)` (rather than collapsing by `(investigation_id, capability_id, finding_code)`).
- `finding_fingerprint` is a canonical SHA-256 digest over `(investigation_id, capability_id, finding_code, category, normalized_subject_identifiers, normalized_evidence_identifiers)`, omitting volatile execution IDs and timestamps.
- Distinct observations sharing the same `finding_code` remain independently persisted, while equivalent observations across at-least-once executions deduplicate cleanly and record execution provenance in append-only `finding_execution_links` (`UNIQUE (finding_id, m4_execution_id)`).

---

## 6. Integer-Only Risk & Confidence Scoring

All risk and confidence math uses integer arithmetic (`0..100`):
- **Category Caps:** `velocity: 35`, `delivery: 30`, `refund: 30`, `amount_pattern: 30`, `entity_link: 35`, `ledger_integrity: 20`.
- **Duplicate-Signal Suppression:** Repeated non-benign findings sharing `(category, finding_code)` contribute `100%` on the 1st occurrence, `50%` (`// 2`) on the 2nd, and `0` on subsequent occurrences before category capping.
- **Benign Deductions:** Verified benign counterweights deduct up to `15` points when `HIGH`/`CRITICAL` findings exist (or `20` otherwise), clamped to `[0, 100]`.
- **Risk Bands & Advisory Actions:**
  - `0..14` -> `MINIMAL` (`NO_ACTION_MONITOR`)
  - `15..34` -> `LOW` (`STANDARD_HOLD_REVIEW`)
  - `35..59` -> `MODERATE` (`EXTEND_HOLD_RECOMMENDED`)
  - `60..79` -> `ELEVATED` (`EXTEND_HOLD_RECOMMENDED`)
  - `80..100` -> `HIGH` (`HUMAN_ESCALATION_RECOMMENDED`)
  - `INDETERMINATE` (`MANUAL_REVIEW_INDETERMINATE`) when any upstream step failed/unresolved, referenced evidence failed provenance verification, or zero verified evidence exists.
- **Confidence Penalties:** Starts at `95` and subtracts deterministic integer penalties for incomplete baseline coverage (`-25` and capped `<= 70`), truncated queries (`-10`), missing/unverified evidence (`-15` each up to `-40`), upstream step failures (`-25` each up to `-50`), and conflicting risk/benign signals (`-10`).
