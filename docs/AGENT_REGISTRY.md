# Hold Court — Agent Capability Registry (Milestone 4)

This document describes the Milestone 4 **Agent Capability Registry** implemented in `backend/app/registry/` and `backend/app/schemas/registry.py`.

---

## 1. Architecture

The registry provides extensible infrastructure for registering agents, defining immutable versioned capabilities, enforcing permissions and schema validation, dispatching explicitly registered in-code handlers, and recording tamper-resistant execution snapshots:

- `models.py`: SQLAlchemy ORM models (`Agent`, `Capability`, `AgentCapability`, `CapabilityExecution`) with composite versioned keys and ORM immutability listeners.
- `repository.py`: Persistence gateway using atomic conditional SQL `UPDATE ... WHERE status = ...` transitions; exposes no delete methods for capabilities, associations, or executions.
- `permissions.py`: `ExecutionPrincipal` trusted internal context and `CapabilityPermissionService`.
- `validators.py`: `SchemaContractValidator` (JSON Schema keyword/type allowlist), `validate_payload_bounds` (size/depth/item caps), `CapabilityInputValidator`, and `CapabilityOutputValidator`.
- `handlers.py`: `CapabilityHandler` protocol, `ExecutionContext` (with cooperative `cancel_event`), explicit `CapabilityHandlerRegistry`, and safe M4 reference handlers (`EchoAnalysisHandler`, `M3ReferenceInspectorHandler`).
- `service.py`: `AgentRegistryService`, `CapabilityRegistryService`, `CapabilityExecutionService`, and `sanitize_error_message`.

M4 is registry infrastructure only: it contains no OpenRouter calls, no LLM agents, no AI courtroom workflow, and no M2 ledger mutation access.

---

## 2. Agent Lifecycle

`agents` stores agent identity (`agent_id`, unique `name`, `agent_type`, `version`, `config_json`, `metadata_json`) and `status`:
- `ACTIVE`: Eligible for capability execution and active discovery.
- `DISABLED`: Blocked from execution and active discovery; can be re-enabled to `ACTIVE`.
- `DEPRECATED`: Permanently retired; blocked from execution, new associations, and config updates, and cannot transition back to `ACTIVE` or `DISABLED`.

---

## 3. Capability Lifecycle & Contract Immutability

`capabilities` uses a **composite primary key `(capability_id, version)`** (strict `MAJOR.MINOR.PATCH` semantic versioning) and `UniqueConstraint("name", "version")`:
- Multiple versions of the same `capability_id` (e.g., `1.0.0`, `2.0.0`) coexist independently.
- **Contract immutability:** Once registered, `capability_id`, `version`, `name`, `description`, `input_schema_json`, `output_schema_json`, `execution_type`, `required_permissions_json`, `timeout_seconds`, `created_at`, and `metadata_json` are immutable. Any contract or permission change requires registering a new semantic version.
- Only `is_enabled` (and `updated_at`) may be toggled via `CapabilityRegistryService.enable_capability()` / `disable_capability()`.
- Enforced at repository/service level, ORM listeners, and SQLite `BEFORE UPDATE` / `BEFORE DELETE` triggers.

---

## 4. Agent-Capability Relationships (Soft-Disable Only)

`agent_capabilities` binds `(agent_id, capability_id, capability_version)` with `config_overrides_json`, `is_enabled`, and `disabled_at`:
- Historical associations are preserved via soft-disabling (`disable_agent_capability()` / `enable_agent_capability()`) rather than deletion, ensuring `capability_executions` foreign keys remain intact.
- ORM listeners and SQLite triggers forbid deleting `agent_capabilities` rows.
- `discover_agents_for_capability(..., only_active=True)` returns only `ACTIVE` agents with enabled associations and enabled capability versions.

---

## 5. Input / Output Schema Validation

- **JSON Schema Allowlist (`SchemaContractValidator`):** Root must declare `"type": "object"` and `"properties"`. Only approved JSON Schema keywords (`type`, `properties`, `required`, `additionalProperties`, `items`, `enum`, `minLength`, `maxLength`, `minimum`, `maximum`, `minItems`, `maxItems`, `description`, `title`, `default`, `format`, `anyOf`) and JSON types (`string`, `integer`, `number`, `boolean`, `array`, `object`, `null`) are permitted. `$ref` and unknown keywords are rejected. Ordinary JSON field names (such as `postal_code` or `eval_notes`) are never blocked by substring filtering.
- **Keyword & Combination Validation:** `minLength`/`maxLength`/`minItems`/`maxItems` require non-negative integers (excluding `bool`); `minimum`/`maximum` require finite numbers (excluding `bool`); `enum` must be non-empty and compatible with any declared `type`; `format` accepts only `date-time`, `date`, `time`, `uuid`, `email`, and `uri`; `default` is validated against its declared schema node; malformed keyword combinations (`minLength > maxLength`, `minimum > maximum`, string/numeric/array/object keywords mismatched against declared `type`) raise `InvalidSchemaDefinitionError`.
- **`anyOf` Sibling Enforcement:** Matching an `anyOf` branch does not skip sibling constraints; all applicable sibling constraints on the schema node are enforced after branch matching.
- **Payload Resource Limits & Serialization Safety:** Enforces `MAX_PAYLOAD_BYTES = 65,536`, `MAX_PAYLOAD_DEPTH = 16`, `MAX_COLLECTION_ITEMS = 1,000`, and rejects `NaN`/`Infinity` and `bool` values passed for integer/number fields. `BaseModel` output serialization runs inside the protected `CapabilityOutputValidator.validate()` flow so serialization failures transition the execution cleanly to `FAILED` (`INVALID_OUTPUT`) rather than leaving it `RUNNING`.
- **Strict Pydantic v2 Validation:** Handlers may bind `input_model` and `output_model` `BaseModel` subclasses (`extra="forbid"`). Invalid inputs never reach the handler; invalid outputs transition the execution to `FAILED` (`INVALID_OUTPUT`) and are never recorded as `SUCCEEDED`. Pydantic validation errors report field locations and error categories without raw payload values.

---

## 6. Permission Model & `ExecutionPrincipal` Boundaries

Closed `Permission` vocabulary:
- `READ_TRANSACTION`
- `READ_EVIDENCE`
- `READ_BUYER_HISTORY`
- `READ_CREATOR_HISTORY`
- `ANALYZE_DELIVERY`
- `ANALYZE_REFUNDS`
- `PROPOSE_DECISION`
- `REQUEST_LEDGER_ACTION` *(declarative future permission only; grants zero ledger write access in M4)*

`CapabilityExecutionRequest` does **not** accept caller-supplied permissions. Every `execute()` call requires a trusted internal `ExecutionPrincipal` (`principal_id`, `principal_type`, `permissions: frozenset[Permission]`, `issued_by`), checked against optional server-side `principal_policy_ceilings`.

`cancel_execution()` authorizes the supplied `ExecutionPrincipal` against the execution record before signaling cancellation or mutating state: only the owning `caller_principal_id` or an explicitly configured trusted override in `admin_principal_ids` may cancel an execution; unrelated principals receive `PermissionDeniedError` without modifying the execution or setting its `cancel_event`.

> **Authentication Boundary:** `ExecutionPrincipal` is a **trusted internal/test-only context**. Milestone 4 does not implement real user authentication, session/JWT verification, or external identity providers.

---

## 7. Execution Lifecycle, Version Resolution & Timeouts

### Deterministic Version Resolution
- **Explicit `capability_version`:** Resolves that exact version; fails if disabled, unassociated, or missing a compatible registered handler.
- **Omitted `capability_version`:** Deterministically selects the highest semantic version `(major, minor, patch)` of `capability_id` that is simultaneously enabled, enabled-associated with `agent_id`, and registered in `CapabilityHandlerRegistry`.
- **No fallback:** Once resolved, execution binds strictly to that version and never falls back to older versions upon error or timeout.

### 10-Step Pipeline & State Machine
Valid transitions:
- `PENDING -> RUNNING | CANCELLED`
- `RUNNING -> SUCCEEDED | FAILED | TIMED_OUT | CANCELLED`

Before handler invocation, the service validates the `ExecutionPrincipal`, active agent, capability enablement, association enablement, permissions, registered handler, input bounds/schema/model, and scoped idempotency.

### Cooperative Timeout Semantics & Limitation
Handlers execute via `ThreadPoolExecutor(max_workers=1)` with `future.result(timeout=capability.timeout_seconds)`. On timeout:
1. `context.cancel_event.set()` signals cooperative cancellation.
2. `executor.shutdown(wait=False, cancel_futures=True)` prevents caller blocking.
3. An atomic `UPDATE ... WHERE status = 'RUNNING'` marks the execution `TIMED_OUT` and discards any late return value.

**Limitation:** `shutdown(wait=False)` cannot forcibly terminate an uncooperative CPU-bound Python thread already executing in-process. M4 handlers must remain deterministic, side-effect-free, and cancellation-aware (`context.is_cancelled()`). Hard OS-level process/sandbox isolation is deferred to a later milestone.

---

## 8. Failure Handling & Error Sanitization

`sanitize_error_message()` normalizes whitespace, strips Windows/POSIX file paths and internal tracebacks, and truncates messages to 500 characters before storing `error_code` and `error_message` on `capability_executions`. Pydantic validation error summaries omit raw input/output values while retaining field locations and error types.

If persisting a terminal failure transition (`FAILED`, `TIMED_OUT`, `CANCELLED`) encounters a database error, `_record_running_failure()` rolls back and raises an observable `ExecutionPersistenceError` preserving the original cause (`original_error`) and `persistence_error` without claiming the terminal state was persisted. If a concurrent cancellation already transitioned the row to `CANCELLED`, `ExecutionAlreadyTerminalError` is raised instead of overwriting `CANCELLED`.

---

## 9. Scoped Idempotency

`capability_executions` enforces:
```text
UNIQUE (caller_principal_id, agent_id, capability_id, capability_version, idempotency_key)
```
`request_fingerprint` hashes `caller_principal_id`, `caller_principal_type`, `caller_issued_by`, `agent_id`, `agent_version`, `capability_id`, `capability_version`, `handler_key`, `handler_version`, and canonical `input_payload`.

When a scoped `idempotency_key` already exists:
- Fingerprint mismatch -> `ExecutionIdempotencyConflictError`
- `PENDING` or `RUNNING` -> `ExecutionInProgressError` (blocks concurrent duplicate invocation)
- `SUCCEEDED` -> replays persisted `CapabilityExecutionResponse` without re-invoking the handler
- `FAILED`, `TIMED_OUT`, `CANCELLED` -> `ExecutionIdempotencyTerminalError` (caller must issue a new `idempotency_key` to retry)

---

## 10. Security Boundaries & Database Safeguards

- **No dynamic code execution:** Handlers must be in-code `CapabilityHandler` instances registered in `CapabilityHandlerRegistry`; module-path strings, `eval`, `exec`, and DB-loaded code are rejected.
- **Database triggers (`init_db()` on SQLite) + ORM listeners:**
  - `enforce_insert_pending_capability_executions`: requires new rows to start in `PENDING` with `started_at`, `completed_at`, `duration_ms`, `output_payload_json`, `error_code`, and `error_message` all `NULL`.
  - `prevent_snapshot_mutation_capability_executions`: locks `execution_id`, `agent_id`, `agent_version`, `capability_id`, `capability_version`, `handler_key`, `handler_version`, `input_payload_json`, caller principal identity/issued_by, `granted_permissions_json`, `required_permissions_json`, `correlation_id`, `idempotency_key`, `request_fingerprint`, and `created_at` from creation onward.
  - `enforce_lifecycle_transition_capability_executions`: restricts which lifecycle fields may be populated or preserved on each allowed state transition.
  - `prevent_terminal_update_capability_executions` & `prevent_delete_capability_executions`: make terminal records immutable and forbid deletion.
- **Future integration:** M5+ investigation agents (`buyer_velocity_analysis`, `delivery_evidence_analysis`, `refund_history_analysis`, `transaction_pattern_analysis`, `entity_relationship_analysis`, `evidence_summarization`) will register versioned contracts and deterministic/AI handlers through this registry while reading M3/M2 data without bypassing M2 ledger invariants.
