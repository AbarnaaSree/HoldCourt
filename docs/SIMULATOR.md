# Hold Court — Synthetic Transaction Simulator (Milestone 3)

This document describes the Milestone 3 deterministic synthetic transaction simulator implemented in `backend/app/simulator/` and `backend/app/schemas/simulator.py`.

---

## 1. Architecture

The simulator separates deterministic generation, scenario specification, persistence, and M2 ledger integration:

- `generator.py`: `DeterministicGenerator` wraps an isolated `random.Random(seed)` instance and never mutates Python's global `random` module.
- `scenarios.py`: Defines all 5 normal and 8 suspicious scenario types (`ScenarioSpec`), deterministic intensity profiles (`low`, `medium`, `high`), and exact attempt allocation (`allocate_scenario_counts`).
- `factory.py`: `SimFactory.build_blueprint` produces validated, deterministic in-memory entity blueprints decoupled from database run IDs.
- `models.py`: SQLAlchemy ORM models (`SimRun`, `SimCreator`, `SimBuyer`, `SimProduct`, `SimScenario`, `SimTransaction`, `SimDeliveryEvent`, `SimRefundRecord`) with database-level foreign keys and ownership constraints.
- `repository.py`: Persistence queries and inserts for simulator entities.
- `service.py`: `SimulatorService` orchestrates simulation runs, invokes M2 `LedgerService.record_sale()` and `LedgerService.refund_funds()`, handles failure cleanup and reconciliation, and provides query helpers.

---

## 2. Synthetic Domain Entities & Relationships

All entities are explicitly synthetic (`is_synthetic=True`, `@synthetic.holdcourt.local` emails, RFC 5737 test-net IPv4 addresses `198.51.100.x` / `203.0.113.x`, `sim-dev-*` device IDs):

- **`SimRun` (`sim_runs`)**: Persists `run_id`, `seed`, `config_json`, `status` (`RUNNING` / `COMPLETED` / `FAILED`), `created_at`, `completed_at`.
- **`SimCreator` (`sim_creators`)**: Synthetic creator profile (`creator_id`, `run_id`, `logical_id`, `display_name`, `synthetic_email`, `account_created_at`, `account_status`, `category`).
- **`SimBuyer` (`sim_buyers`)**: Synthetic buyer profile (`buyer_id`, `run_id`, `logical_id`, `display_name`, `synthetic_email`, `account_created_at`, `account_status`).
- **`SimProduct` (`sim_products`)**: Creator-owned synthetic product (`price_minor_units > 0`, `currency`, `UniqueConstraint("product_id", "creator_id")`, and `UniqueConstraint("product_id", "creator_id", "price_minor_units", "currency")`).
- **`SimScenario` (`sim_scenarios`)**: Scenario metadata (`scenario_id`, `scenario_type`, `is_suspicious_pattern`, `description`, `config_json`, `expected_signals`, `seed`, `created_at`).
- **`SimTransaction` (`sim_transactions`)**: Transaction attempt (`gross_amount == product.price_minor_units`, `status`: `PENDING_LEDGER` / `RECORDED` / `FAILED_ATTEMPT` / `FAILED_LEDGER`, `idempotency_key`, nullable `ledger_sale_id -> ledger_sales.sale_id`, nullable `ledger_event_id -> ledger_events.event_id`). Enforces DB-level composite foreign keys `ForeignKeyConstraint(["product_id", "creator_id"], ["sim_products.product_id", "sim_products.creator_id"])` and `ForeignKeyConstraint(["product_id", "creator_id", "gross_amount", "currency"], ["sim_products.product_id", "sim_products.creator_id", "sim_products.price_minor_units", "sim_products.currency"])` so a transaction can never mismatch product ownership, price, or currency at the database level.
- **`SimDeliveryEvent` (`sim_delivery_events`)**: Delivery/download signal (`event_type`, `occurred_at`, `delivery_status`, `download_count >= 0`, `synthetic_ip`, `device_id`).
- **`SimRefundRecord` (`sim_refund_records`)**: Simulated refund request (`refund_amount > 0`, `reason`, `status`: `REQUESTED` / `PENDING_APPROVAL` / `REJECTED` / `RECORDED`, nullable `ledger_event_id -> ledger_events.event_id`).

---

## 3. Scenario Definitions

### Normal Scenarios
1. `NORMAL_SINGLE_PURCHASE` — Regular buyer purchases a single product with normal delivery.
2. `NORMAL_RETURNING_BUYER` — Established buyer completes multiple spaced purchases across products.
3. `NORMAL_SUCCESSFUL_DOWNLOAD` — Buyer purchases and completes digital download (`DOWNLOAD_COMPLETED`).
4. `NORMAL_CREATOR_STEADY_SALES` — Creator receives steady legitimate purchases across distinct buyers.
5. `NORMAL_LEGITIMATE_PARTIAL_REFUND` — Purchase + delivery + partial refund request routed to M2 `LedgerService.refund_funds()`.

### Suspicious Scenarios (Observable Signals Only — No Fraud Verdicts)
1. `SUSPICIOUS_CARD_TESTING` — Rapid repeated purchase attempts from one buyer, including `FAILED_ATTEMPT` declines plus small probe purchase(s).
2. `SUSPICIOUS_VELOCITY_SPIKE` — Burst of transactions concentrated on one creator within a compressed time window.
3. `SUSPICIOUS_REFUND_ABUSE` — Buyer repeatedly purchases and submits refund requests.
4. `SUSPICIOUS_DELIVERY_ANOMALY` — Paid `RECORDED` transaction with zero `sim_delivery_events`.
5. `SUSPICIOUS_REPEATED_DOWNLOADS` — Excessive `download_count` on delivery event(s).
6. `SUSPICIOUS_SHARED_BUYER_SIGNALS` — Distinct synthetic buyers sharing identical `device_id` and `synthetic_ip`.
7. `SUSPICIOUS_NEW_ACCOUNT_SPIKE` — Newly created buyer account executing rapid consecutive purchases shortly after registration.
8. `SUSPICIOUS_UNUSUAL_AMOUNT` — Generates dedicated outlier-priced products (`max_amount_minor_units * multiplier`) and matching transactions (`gross_amount == product.price_minor_units`).

Transactions are **never** labeled as confirmed fraud; scenarios emit observable signals for investigation agents in later milestones.

---

## 4. Configuration & Transaction Count Semantics

`SimulationConfig` validates:
- `seed` (`StrictInt`)
- `num_creators`, `num_buyers`, `products_per_creator`, `num_transactions` (`StrictInt > 0`)
- `scenario_distribution` (optional mapping of `ScenarioType -> StrictInt >= 0`, total `1..num_transactions`)
- `start_date`, `end_date` (timezone-aware UTC, `end_date > start_date`)
- `currency` (`"INR"` supported)
- `min_amount_minor_units`, `max_amount_minor_units` (`StrictInt > 0`, `max >= min`)
- `suspicious_intensity` (`"low"`, `"medium"`, `"high"`)

`num_transactions` represents the **total number of transaction attempts**, including failed attempts (e.g., card-testing declines). `SimulationSummary` reports:
- `seed`, `num_creators`, `num_buyers`, `num_products`, `num_scenarios`
- `total_transaction_attempts` (`== num_transactions`)
- `successful_purchases`
- `failed_attempts`
- `ledger_recorded_sales` (matches `successful_purchases`)
- `pending_refund_requests`, `rejected_refund_requests`, `recorded_refunds`
- `refund_requests_by_status` (`REQUESTED`, `PENDING_APPROVAL`, `REJECTED`, `RECORDED`)
- `scenario_distribution` (attempt counts per `ScenarioType`)

---

## 5. Reproducibility vs. Database Record Identity

- **Logical Reproducibility:** `SimFactory` drives all RNG decisions exclusively from `(config.seed, config)`. Every entity carries a deterministic `logical_id` (e.g., `creator-0001`, `txn-00001`). Re-running the same `(seed, config)` reproduces the exact same logical entities, timestamps, prices, amounts, signals, and outcomes.
- **Unique Persisted Run Identity:** Each persisted execution receives a unique `run_id` (validated `<= 48` characters so derived IDs fit inside `ledger_sales.sale_id`). Database primary keys (`{run_id}:{logical_id}`), `synthetic_email`, and `idempotency_key` (`sim:{run_id}:{logical_id}`) are scoped by `run_id`, preventing PK or unique-constraint collisions when re-running the same configuration multiple times.

---

## 6. M2 Ledger Integration & Data Integrity

1. **No Direct Ledger Writes or Split Math:** M3 never inserts directly into `ledger_sales`, `ledger_events`, or `ledger_evidence` and never calculates 90/10 splits.
2. **Sale Ingestion:** Only successful purchases (`status != FAILED_ATTEMPT`) are staged as `PENDING_LEDGER`, submitted through `LedgerService.record_sale(RecordSaleRequest(...))` with persisted `EvidenceInput`, and linked via `ledger_sale_id` and `ledger_event_id` (`RECORDED`).
3. **Seven-Day Hold Preservation:** M3 never invokes early releases or bypasses M2 hold rules.
4. **Failure & Recovery:** If `LedgerService.record_sale()` fails, M2 rolls back its own transaction and `SimulatorService` removes the unlinked `PENDING_LEDGER` transaction row and marks the `SimRun` as `FAILED`. `reconcile_transaction()` can safely link an unlinked `PENDING_LEDGER` transaction if a crash occurred after `record_sale()` committed.
5. **Refund Routing:** Refund requests are persisted as `REQUESTED` and submitted via `LedgerService.refund_funds()`. Outcomes map faithfully to `RECORDED` (when M2 accepts), `PENDING_APPROVAL` (on `ApprovalRequiredError` or `ConfigurationError`), or `REJECTED` (on `InvalidRefundError`).

---

## 7. Synthetic-Data Limitations

- All data is purely synthetic and generated for deterministic testing; it does not reflect real-world user behavior, payment networks, or Zyrelyx production data.
- Automatic M2 refund recording during simulation requires `LedgerService` to have a configured high-value threshold (`high_value_threshold_minor_units` or `HUMAN_APPROVAL_THRESHOLD_MINOR_UNITS`); refunds at or above threshold remain `PENDING_APPROVAL` until human signoff.
- Because `LedgerService` manages its own transaction boundary, a process crash strictly between `LedgerService.record_sale()` commit and `SimTransaction` update requires calling `reconcile_transaction()` to complete linkage.
