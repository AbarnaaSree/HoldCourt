# AGENTS.md — Hold Court Permanent Project Rules

This file defines the non-negotiable engineering, financial-safety, and governance rules for the **Hold Court** project. All contributors and automated coding agents must follow these rules in every milestone.

## Permanent Rules

1. **All monetary values must use integer cents.**
   Represent every currency amount (balances, payouts, holds, fees, thresholds) as an integer in minor units (cents), never as floats.

2. **Never use floating-point arithmetic for financial calculations.**
   Do not use `float` for monetary math, comparisons, aggregations, or splits. Use integer arithmetic (and deterministic rounding rules when required).

3. **LLMs must never directly calculate or execute financial transactions.**
   AI agents may investigate context, gather evidence, and propose structured recommendations, but they must never compute ledger math or mutate balances/settlements directly.

4. **Financial policies must be enforced using deterministic Python code.**
   All risk thresholds, hold rules, release criteria, and settlement eligibility checks must be implemented in deterministic, testable Python policy modules.

5. **Every decision must cite supporting evidence.**
   Any investigation outcome, risk assessment, or settlement recommendation must reference explicit, verifiable evidence items recorded by the system.

6. **Ledger history must be append-only.**
   Simulated ledger entries are immutable once written. Corrections or reversals must be recorded as new offsetting entries, never by updating or deleting historical rows.

7. **All demonstration transactions must use synthetic data.**
   Never ingest, store, or display real customer PII, real creator payout credentials, or live payment data.

8. **Human approval is mandatory for configured high-value or sensitive actions.**
   Actions exceeding configured thresholds or flagged as sensitive by deterministic policy must halt in a pending-approval state until explicitly approved by a human reviewer.

9. **All agent inputs and outputs must use validated schemas.**
   Every payload entering or leaving an agent must be strictly validated with Pydantic schemas; malformed or unvalidated outputs must be rejected.

10. **Never expose API keys or secrets.**
    Store secrets only in untracked local `.env` files or secure secret managers. Never commit API keys, tokens, or credentials to source control, logs, or tests.

11. **Never copy existing project code or prompts.**
    All code, schemas, policies, and prompts in Hold Court must be authored cleanly for this repository without copying from other projects.

12. **Every milestone must have automated tests before completion.**
    Each milestone must include runnable automated `pytest` verification covering the functionality delivered in that milestone.

## Financial Invariants

Every ledger and settlement operation in Hold Court must satisfy these eight verifiable invariants:

1. **Platform fee + creator share equals the sale amount exactly.**
   The 90/10 revenue split uses deterministic integer minor-unit arithmetic with no remainder loss or creation.
2. **No release before the hold expires unless a recorded policy exception permits it.**
   The seven-day UTC protected hold must be enforced deterministically; early release is permitted only when a recorded, authorized, and evidenced policy exception exists.
3. **An idempotency key cannot produce duplicate events.**
   Idempotency is enforced by a database uniqueness constraint on `idempotency_key`, safely handling sequential and concurrent duplicate requests.
4. **Total released funds cannot exceed the sale amount.**
   Cumulative released funds are bounded by the creator share and never exceed the original sale amount.
5. **High-value actions require a recorded approval.**
   Actions meeting or exceeding the configured high-value threshold, early-release policy exceptions, and post-escalation settlements require a persisted approval record.
6. **Every decision and action references valid evidence.**
   Every ledger event must link to persisted, verifiable evidence records.
7. **Refunded and released amounts reconcile correctly.**
   For every sale, `total_released + total_refunded + held_balance == gross_amount`, with non-negative balances and no over-release or over-refund.
8. **Failed operations must not leave partially committed financial state.**
   Every ledger mutation runs within an atomic database transaction that rolls back completely on validation, policy, or persistence failure.

