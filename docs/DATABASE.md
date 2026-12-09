# Hold Court — Ledger Database & Financial Architecture

This document describes the Milestone 2 append-only simulated financial ledger implemented in `backend/app/database/`, `backend/app/ledger/`, and `backend/app/schemas/ledger.py`.

---

## 1. Ledger Data Model

All timestamps are stored as timezone-aware UTC values (`UTCDateTime` decorator ensuring consistent UTC `datetime` behavior across SQLite and PostgreSQL). All monetary values are stored as integer minor units (INR **paise**).

### `ledger_sales`
Immutable sale anchor storing the initial gross amount and deterministic 90/10 split.

- `sale_id` (`VARCHAR(64)`, PK)
- `gross_amount` (`INTEGER`, `CHECK (gross_amount > 0)`)
- `platform_fee` (`INTEGER`, `CHECK (platform_fee >= 0)`)
- `creator_share` (`INTEGER`, `CHECK (creator_share > 0)`)
- Table check: `CHECK (platform_fee + creator_share = gross_amount)`
- `currency` (`VARCHAR(8)`, default `"INR"`)
- `created_at` (`DATETIME`, UTC)
- `initial_hold_until` (`DATETIME`, UTC = `created_at + 7 days`)

### `ledger_evidence`
Persisted, append-only evidence items backing ledger decisions and approvals.

- `evidence_id` (`VARCHAR(64)`, PK)
- `sale_id` (`VARCHAR(64)`, FK -> `ledger_sales.sale_id`, indexed)
- `source_type` (`VARCHAR(64)`, not null)
- `summary` (`TEXT`, not null)
- `reference_uri` (`VARCHAR(512)`, nullable)
- `metadata_json` (`JSON`, not null)
- `created_at` (`DATETIME`, UTC)

### `ledger_approvals`
Persisted, append-only human approval records for high-value, early-release, or post-escalation actions.

- `approval_id` (`VARCHAR(64)`, PK)
- `sale_id` (`VARCHAR(64)`, FK -> `ledger_sales.sale_id`, indexed)
- `action_type` (`VARCHAR(32)`, not null)
- `approved_by` (`VARCHAR(128)`, not null)
- `reason` (`TEXT`, not null)
- `max_approved_amount` (`INTEGER`, nullable, `CHECK (max_approved_amount IS NULL OR max_approved_amount > 0)`)
- `created_at` (`DATETIME`, UTC)

### `ledger_events`
Append-only event log representing every state transition on a sale.

- `event_id` (`VARCHAR(64)`, PK)
- `sale_id` (`VARCHAR(64)`, FK -> `ledger_sales.sale_id`, indexed)
- `event_type` (`VARCHAR(32)`, not null: `HELD`, `RELEASED`, `HOLD_EXTENDED`, `PARTIAL_RELEASE`, `REFUNDED`, `ESCALATED`)
- `amount` (`INTEGER`, `CHECK (amount >= 0)`, not null)
- `actor` (`VARCHAR(128)`, not null)
- `idempotency_key` (`VARCHAR(128)`, `UNIQUE` constraint `uq_ledger_events_idempotency_key`, not null)
- `created_at` (`DATETIME`, UTC, indexed)
- `previous_event_id` (`VARCHAR(64)`, nullable self-FK -> `ledger_events.event_id`)
- `approval_id` (`VARCHAR(64)`, nullable FK -> `ledger_approvals.approval_id`)
- `metadata_json` (`JSON`, not null)

### `ledger_event_evidence`
Relational join table enforcing that every ledger event references persisted evidence rows.

- `event_id` (`VARCHAR(64)`, FK -> `ledger_events.event_id`, PK)
- `evidence_id` (`VARCHAR(64)`, FK -> `ledger_evidence.evidence_id`, PK)

---

## 2. Event Lifecycle

1. **Sale Recorded (`HELD`)**: `record_sale` validates the positive integer amount, computes the 90/10 split, sets `initial_hold_until = created_at + 7 days`, persists evidence, and appends a `HELD` event (`previous_event_id = None`).
2. **Hold Extended (`HOLD_EXTENDED`)**: `extend_hold` advances the effective hold deadline (`max(current_hold_until, occurred_at) + extension_days`) as a new `amount = 0` event linked to the previous event.
3. **Escalated (`ESCALATED`)**: `escalate_sale` appends an `amount = 0` escalation event. Any subsequent `RELEASED`, `PARTIAL_RELEASE`, or `REFUNDED` action requires a newly recorded `ApprovalRecord` created at or after the latest escalation timestamp.
4. **Partial or Full Release (`PARTIAL_RELEASE` / `RELEASED`)**: `release_funds` checks that `occurred_at >= effective_hold_until` (unless both a `PolicyExceptionInput` and a valid persisted `ApprovalRecord` are supplied), verifies bounds against `remaining_releasable`, and appends `PARTIAL_RELEASE` (when partial) or `RELEASED` (when settling the remaining releasable share).
5. **Compensating Refund (`REFUNDED`)**: `refund_funds` records a compensating refund event against unreleased held funds (`held_balance`), provided the creator share has not already been fully released. Post-payout refunds/clawbacks are unsupported in Milestone 2 and rejected cleanly without mutating history.

---

## 3. Financial Calculation & Accounting Semantics

- **Integer Minor Units Only**: All money values use strict Python `int` (INR paise). `float`, `bool`, `Decimal`, strings, zero, and negative values are rejected with `InvalidAmountError` or Pydantic `ValidationError`.
- **90/10 Split & Rounding Policy**:
  - `platform_fee = (sale_amount * 10) // 100` (integer floor division of 10%).
  - `creator_share = sale_amount - platform_fee` (exact remainder allocated to the creator).
  - Guarantees `platform_fee + creator_share == sale_amount` for every positive integer amount.
- **Reconciliation Semantics for Releases, Partial Releases, and Refunds (Net-Sale Accounting)**:
  - `total_released`: sum of `amount` across `RELEASED` and `PARTIAL_RELEASE` events.
  - `total_refunded`: sum of `amount` across `REFUNDED` events.
  - `held_balance = gross_amount - total_released - total_refunded` (always `>= 0`).
  - `net_gross = gross_amount - total_refunded`.
  - Net 90/10 allocation is recalculated deterministically via `calculate_revenue_split(net_gross)` when `net_gross > 0` (`net_platform_fee = 0`, `net_creator_share = 0` when `net_gross == 0`).
  - `remaining_releasable = max(0, net_creator_share - total_released)`.
  - **Refund Bounds**: Any `REFUNDED` event must satisfy both `refund_amount <= held_balance` and `new_net_creator_share >= total_released` (a refund cannot drop the net creator share below already-released payouts).
  - **Identity**: `total_released + total_refunded + held_balance == gross_amount` and `total_released + remaining_releasable + net_platform_fee + total_refunded == gross_amount` hold after every operation.
- **Platform-Fee Reversal Treatment**:
  - Original `ledger_sales` and `HELD` records are never mutated.
  - Pre-payout refunds (and refunds against held funds after partial releases) proportionally reverse the platform fee against `net_gross`. Each `REFUNDED` event explicitly records `platform_fee_reversed` (delta for this refund), `total_platform_fee_reversed` (cumulative), `net_gross_after_refund`, `net_platform_fee_after_refund`, and `net_creator_share_after_refund` in `metadata_json`.
  - Example (`1,000` paise gross = `100` fee + `900` creator):
    - Pre-payout refund `200` paise → `net_gross = 800`, `net_platform_fee = 80` (`platform_fee_reversed = 20`), `net_creator_share = 720`, `remaining_releasable = 720`.
    - Partial release `400` + refund `250` → `net_gross = 750`, `net_platform_fee = 75` (`platform_fee_reversed = 25`), `net_creator_share = 675`, `remaining_releasable = 275`.
    - Partial release `400` + attempted refund `600` → `net_gross = 400`, `net_creator_share = 360 < 400` → rejected (`InvalidRefundError`), ledger unchanged.
- **Compensating Events & Post-Payout Scope Boundary**:
  - Existing ledger rows are never updated or deleted. Pre-payout refunds (and refunds against remaining held funds after a partial release, where `refund_amount <= held_balance` and `total_released < creator_share`) append `REFUNDED` events.
  - **Post-payout refunds are unsupported in Milestone 2.** Once `total_released >= creator_share` (full creator payout completed) or when a requested refund after a partial release exceeds `held_balance`, `refund_funds` rejects the request with `InvalidRefundError` and leaves existing ledger entries unchanged.
  - **Future Compensating-Event Approach:** In a later milestone, post-payout reversals will be modeled by appending new compensating events (e.g., `CLAWBACK_REQUESTED`, creator-balance offset / `CREATOR_DEBIT`, and `PLATFORM_FEE_REVERSAL` linked via `previous_event_id`) rather than modifying or deleting historical `RELEASED` rows.

---

## 4. Idempotency Strategy

- Enforced by a database `UNIQUE` constraint (`uq_ledger_events_idempotency_key`) on `ledger_events.idempotency_key`.
- Each request derives a deterministic SHA-256 `_request_fingerprint` over the operation type, `sale_id`, and canonical financial parameters.
- Sequential replays with the same key and matching fingerprint return the already-committed event without creating a duplicate row.
- Reusing an existing `idempotency_key` with different parameters raises `IdempotencyConflictError`.
- Under concurrent threads hitting the unique constraint, `sqlalchemy.exc.IntegrityError` triggers a clean `session.rollback()`, after which the service fetches and returns the winning committed event (or raises `IdempotencyConflictError` / `DuplicateSaleError` on mismatch).

---

## 5. Transaction Safety & Append-Only Enforcement

- **Atomic Transactions**: Each service method executes within an explicit SQLAlchemy transaction (`commit()` on success, `rollback()` on any domain or database error) so partial writes (`LedgerSale` without `LedgerEvent`, or orphaned evidence/links) are rolled back completely.
- **Append-Only Enforcement**:
  1. `LedgerRepository` defines only insert and select operations—no update or delete methods exist.
  2. SQLAlchemy ORM `before_update` and `before_delete` event listeners on all ledger tables raise `AppendOnlyViolationError`.
  3. On SQLite, `init_db()` installs `BEFORE UPDATE` and `BEFORE DELETE` triggers raising `ABORT` on every ledger table.
- **Known Limitations of Append-Only Enforcement**:
  - SQLAlchemy ORM listeners do not intercept raw Core bulk `update()`/`delete()` statements executed outside ORM unit-of-work tracking.
  - SQLite `CREATE TRIGGER` protection is SQLite-specific; production PostgreSQL deployments will require equivalent PostgreSQL triggers and database role permissions (`REVOKE UPDATE, DELETE`) in a later deployment milestone.

---

## 6. Invariant Enforcement & Milestone 2 Boundaries

| # | Financial Invariant | Enforcement Mechanism |
|---|---|---|
| 1 | `platform_fee + creator_share == sale_amount` | `calculator.py` integer math + `ck_ledger_sales_split_exact` DB check constraint |
| 2 | No release before 7-day hold unless recorded policy exception | Deterministic UTC comparison (`occurred_at < hold_until`) + required `PolicyExceptionInput` & `ApprovalRecord` |
| 3 | Idempotency key cannot produce duplicate events | DB `UniqueConstraint` + fingerprint verification + `IntegrityError` race recovery |
| 4 | Total released funds cannot exceed sale amount | `release_amount <= remaining_releasable` and `total_released + release_amount <= gross_amount` |
| 5 | High-value actions require recorded approval | Fail-closed configuration (`high_value_threshold_minor_units` or `HUMAN_APPROVAL_THRESHOLD_MINOR_UNITS`, positive integer minor units in INR paise; `ConfigurationError` if missing, invalid, or legacy `HUMAN_APPROVAL_THRESHOLD_CENTS`) + early/post-escalation checks against `ledger_approvals` |
| 6 | Every decision and action references valid evidence | Mandatory `EvidenceInput` resolved to persisted `ledger_evidence` + FK-backed `ledger_event_evidence` |
| 7 | Refunded and released amounts reconcile correctly | `held_balance = gross_amount - total_released - total_refunded >= 0`; over-refunds raise `InvalidRefundError` |
| 8 | Failed operations leave no partial state | Single transaction per service operation with unconditional `rollback()` on exception |

### High-Value Approval Threshold Configuration & Validation
- The high-value threshold is **not hardcoded**. Callers must either pass `high_value_threshold_minor_units` to `LedgerService` or set the `HUMAN_APPROVAL_THRESHOLD_MINOR_UNITS` environment variable in integer minor units (for INR, paise — e.g. `100000` paise = INR 1,000.00; `bool`, `float`, `<= 0`, and non-numeric values raise `ConfigurationError` at initialization).
- The legacy `HUMAN_APPROVAL_THRESHOLD_CENTS` environment variable is explicitly rejected with `ConfigurationError` to prevent currency/unit ambiguity.
- If neither is configured, `LedgerService` fails safely (`ConfigurationError`) whenever evaluating `release_funds` or `refund_funds`, preventing unguarded payouts or refunds.

### Milestone 2 Scope Limitations
- **Post-payout refunds unsupported:** Refunds are supported only against held unreleased funds (`total_released < creator_share` and `refund_amount <= held_balance`). Complete post-payout refund reconciliation and creator clawbacks are deferred to a later milestone.
- Milestone 2 provides structural `LedgerEvidence` and `ApprovalRecord` persistence without external artifact storage, FastAPI HTTP routes, AI agent orchestration, or real payment processor integration (planned for later milestones).

---

## 7. Milestone 3 Simulator Relationships

The M3 synthetic transaction simulator (`backend/app/simulator/models.py`) shares `Base.metadata` with the M2 ledger while keeping M2 tables strictly authoritative and append-only:

- `sim_products` enforces `UNIQUE (product_id, creator_id)` (`uq_sim_products_product_creator`), `UNIQUE (product_id, creator_id, price_minor_units, currency)` (`uq_sim_products_owner_price_currency`), `UNIQUE (run_id, product_id, creator_id, price_minor_units, currency)` (`uq_sim_products_run_owner_price_currency`), and `FOREIGN KEY (run_id, creator_id) REFERENCES sim_creators(run_id, creator_id)` (`fk_sim_products_run_creator`).
- `sim_transactions` enforces composite FKs against `sim_products`, `sim_buyers`, `sim_creators`, and `sim_scenarios` including `run_id`, ensuring same-run isolation, product ownership, gross amount matching product price, and currency consistency at the database level.
- `sim_delivery_events` and `sim_refund_records` enforce composite `run_id`-scoped FKs (`fk_sim_delivery_run_transaction`, `fk_sim_refund_run_transaction`, `fk_sim_refund_run_scenario`) preventing cross-run references.
- `sim_transactions.ledger_sale_id` (nullable `UNIQUE` FK -> `ledger_sales.sale_id`) and `sim_transactions.ledger_event_id` (nullable FK -> `ledger_events.event_id`) link successful simulated purchases to M2 ledger records created via `LedgerService.record_sale()`. Failed attempts (`FAILED_ATTEMPT`) carry `NULL` ledger references.
- `sim_refund_records.ledger_event_id` (nullable FK -> `ledger_events.event_id`) links only refunds actually accepted by `LedgerService.refund_funds()`; gated or rejected requests remain `PENDING_APPROVAL` or `REJECTED` with `NULL` `ledger_event_id`.
- Simulator tables are excluded from `_APPEND_ONLY_TABLES` triggers so `SimulatorService` can transition `SimTransaction` from `PENDING_LEDGER` to `RECORDED` and `SimRun` from `RUNNING` to `COMPLETED`/`FAILED`. All M2 ledger tables remain strictly append-only. See [SIMULATOR.md](SIMULATOR.md) for full details.
