# HOLD COURT

**Hold Court** is an autonomous settlement investigation and risk-management platform for creator-commerce transactions.

---

## Project Overview

Hold Court investigates simulated creator-commerce transactions using multiple AI agents, evaluates operational and fraud risks, enforces deterministic financial policies, executes approved settlement actions in a simulated append-only ledger, and maintains a verifiable, evidence-backed audit trail.

## Problem Statement

Creator-commerce platforms process high volumes of payouts, brand sponsorships, digital product sales, and marketplace settlements. When anomalous activity occurs—such as sudden volume spikes, chargeback signals, mismatched fulfillment, or suspicious account behavior—teams face two poor choices:

- **Blind automation**, which risks releasing fraudulent funds or violating compliance policies.
- **Manual review queues**, which slow down legitimate creator payouts and lack standardized, auditable decision trails.

Pure LLM automation is also unsafe for finance: language models are non-deterministic, prone to arithmetic errors, and cannot be trusted to execute monetary operations directly.

## Proposed Solution

Hold Court separates **investigation** from **financial execution**:

1. **Multi-Agent Investigation (Planned):** Specialized AI agents gather transaction context, inspect signals, and produce schema-validated risk findings with explicit evidence citations.
2. **Deterministic Policy Engine (Planned):** Pure Python rules evaluate agent findings and transaction metrics against strict, auditable policy thresholds using integer-cent math.
3. **Human-in-the-Loop Governance (Planned):** High-value or sensitive settlement actions automatically require explicit human approval before execution.
4. **Append-Only Simulated Ledger (Planned):** Approved actions (hold, release, partial hold, escalate, reverse) are recorded as immutable ledger entries with full evidence provenance.

## Main Features (Planned)

- Multi-agent simulated transaction investigation pipeline
- Strict Pydantic schema validation for all agent inputs and outputs
- Deterministic Python financial policy engine using integer-cent arithmetic
- Evidence-linked decision records and verifiable audit trail
- Append-only simulated settlement ledger
- Configurable human approval gates for high-value or sensitive actions
- Synthetic creator-commerce transaction simulator
- Interactive investigation & audit dashboard (future frontend milestone)

## Technology Stack

### Backend
- **Python**
- **FastAPI**
- **Pydantic**
- **SQLAlchemy**
- **Pytest**

### Frontend (Planned for Later Milestone)
- **React**
- **TypeScript**
- **Vite**

### AI (Planned for Later Milestone)
- **OpenRouter API**
- **Configurable AI models**

### Database
- **SQLite** for local development
- **PostgreSQL** for production deployment

## High-Level Architecture

```text
Simulated Transaction Event
        │
        ▼
┌───────────────────┐
│   Orchestration   │  Coordinates investigation workflow
└─────────┬─────────┘
          │
          ▼
┌───────────────────┐
│     AI Agents     │  Produce schema-validated findings + evidence citations
└─────────┬─────────┘
          │
          ▼
┌───────────────────┐
│  Policy Engine    │  Deterministic Python rules (integer cents only)
└─────────┬─────────┘
          │
          ├──► Human Approval Gate (if high-value / sensitive)
          │
          ▼
┌───────────────────┐
│ Append-Only Ledger│  Records approved settlement actions + audit trail
└───────────────────┘
```

## Development Roadmap

- **Milestone 1 — Project Foundation (Completed):** Repository structure, governance rules (`AGENTS.md`), documentation, environment configuration templates, backend package skeleton, and foundation sanity tests.
- **Milestone 2 — Financial Ledger (Completed):** Append-only SQLAlchemy ledger (`ledger_sales`, `ledger_events`, `ledger_evidence`, `ledger_approvals`, `ledger_event_evidence`), deterministic integer minor-unit 90/10 split calculator, seven-day UTC protected hold, DB-enforced idempotency, transactional rollback safety, and financial invariant test suite. See [DATABASE.md](docs/DATABASE.md) for architecture details.
- **Milestone 3 — Synthetic Transaction Simulator (Completed):** Seeded, deterministic creator-commerce simulator (`sim_runs`, `sim_creators`, `sim_buyers`, `sim_products`, `sim_scenarios`, `sim_transactions`, `sim_delivery_events`, `sim_refund_records`) supporting 5 normal and 8 suspicious scenarios, DB-enforced product ownership, and M2 integration strictly through `LedgerService.record_sale()` and `LedgerService.refund_funds()`. See [SIMULATOR.md](docs/SIMULATOR.md) for details.
- **Milestone 4 — Agent Capability Registry (Completed):** Versioned capability contracts (`capabilities`), agent lifecycle registry (`agents`), soft-disableable agent-capability associations (`agent_capabilities`), trusted internal `ExecutionPrincipal` permission checks, allowlist schema validation, explicit in-code handler dispatch with cooperative timeouts, scoped idempotency, and trigger-enforced immutable execution snapshots (`capability_executions`). See [AGENT_REGISTRY.md](docs/AGENT_REGISTRY.md) for details.
- **Milestone 5 — Autonomous Transaction Investigation Engine (Completed):** Deterministic, read-only transaction investigation orchestrator (`investigations`, `investigation_steps`, `investigation_step_attempts`, `investigation_recovery_events`, `investigation_evidence`, `investigation_findings`, `finding_execution_links`, `investigation_reports`), seven versioned M4 investigation capabilities (`buyer_velocity_analysis`, `delivery_evidence_analysis`, `refund_history_analysis`, `transaction_pattern_analysis`, `entity_relationship_analysis`, `evidence_summarization`, `risk_assessment`), run-scoped provenance verification, deterministic baseline sampling, integer-only risk & confidence scoring, lease-fenced crash recovery, and trigger-enforced attempt/audit immutability. See [INVESTIGATION_ENGINE.md](docs/INVESTIGATION_ENGINE.md) for details.
- **Milestone 6+ (Planned):** Deterministic policy engine, AI courtroom agents via OpenRouter, FastAPI endpoints, and React/TypeScript/Vite frontend.

## Current Project Status

**Milestone 5 — Autonomous Transaction Investigation Engine (Completed):** Deterministic, read-only multi-step investigation orchestration, seven versioned capability handlers, run-scoped M2/M3 provenance verification, deterministic comparable-product baseline sampling, integer-only risk scoring, crash recovery with M4 immutability, finding fingerprint deduplication, and full automated test coverage are implemented and verified. No AI courtroom agents, OpenRouter integration, HTTP endpoints, user authentication, or frontend code is implemented yet.
