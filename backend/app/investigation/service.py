"""Autonomous Transaction Investigation Orchestrator, Recovery, and Reporting Service."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.investigation.contracts import (
    INVESTIGATION_AGENT_ID,
    INVESTIGATION_AGENT_VERSION,
    INVESTIGATION_CAPABILITY_SPECS,
    INVESTIGATION_CAPABILITY_VERSION,
)
from app.investigation.exceptions import (
    InvestigationIdempotencyConflictError,
    InvestigationLeaseError,
    InvestigationNotFoundError,
    InvestigationValidationError,
)
from app.investigation.handlers import register_investigation_handlers
from app.investigation.models import (
    FindingExecutionLink,
    Investigation,
    InvestigationEvidence,
    InvestigationFinding,
    InvestigationRecoveryEvent,
    InvestigationReport,
    InvestigationStep,
    InvestigationStepAttempt,
)
from app.investigation.provenance import (
    ProvenanceVerifier,
    build_evidence_key,
    compute_canonical_sha256,
    compute_evidence_fingerprint,
    compute_finding_fingerprint,
    normalize_evidence_identifiers,
    normalize_subject_identifiers,
)
from app.investigation.repository import InvestigationRepository
from app.registry.exceptions import (
    AgentNotFoundError,
    CapabilityAssociationError,
    CapabilityExecutionFailedError,
    CapabilityInputValidationError,
    CapabilityNotFoundError,
    CapabilityOutputValidationError,
    CapabilityTimeoutError,
    DuplicateAgentError,
    DuplicateCapabilityError,
    ExecutionIdempotencyTerminalError,
    ExecutionInProgressError,
    PermissionDeniedError,
)
from app.registry.handlers import CapabilityHandlerRegistry
from app.registry.models import CapabilityExecution
from app.registry.permissions import ExecutionPrincipal
from app.registry.service import (
    AgentRegistryService,
    CapabilityExecutionService,
    CapabilityRegistryService,
    sanitize_error_message,
)
from app.schemas.investigation import (
    AttemptStatus,
    EvidenceVerificationStatus,
    FindingExecutionLinkResponse,
    FindingSeverity,
    InvestigationDetailResponse,
    InvestigationEvidenceResponse,
    InvestigationFindingResponse,
    InvestigationRecoveryEventResponse,
    InvestigationReportResponse,
    InvestigationResponse,
    InvestigationStatus,
    InvestigationStepAttemptResponse,
    InvestigationStepResponse,
    RecommendedAction,
    RecoveryDisposition,
    RiskBand,
    ScoreBreakdownSchema,
    StartInvestigationRequest,
    StepStatus,
    TERMINAL_INVESTIGATION_STATUSES,
)
from app.schemas.registry import (
    AgentStatus,
    AssociateAgentCapabilityRequest,
    CapabilityExecutionRequest,
    ExecutionStatus,
    ExecutionType,
    RegisterAgentRequest,
    RegisterCapabilityRequest,
)
from app.simulator.repository import SimulatorRepository


def _step_id_for(investigation_id: str, step_order: int) -> str:
    digest = compute_canonical_sha256({"investigation_id": investigation_id})[:10]
    return f"stp-{step_order:02d}-{digest}"


def _attempt_idempotency_key(
    investigation_id: str, step_id: str, attempt_number: int
) -> str:
    return f"m5:{investigation_id}:{step_id}:att:{attempt_number}"


def _to_investigation_response(row: Investigation) -> InvestigationResponse:
    return InvestigationResponse(
        investigation_id=row.investigation_id,
        run_id=row.run_id,
        subject_transaction_id=row.subject_transaction_id,
        subject_creator_id=row.subject_creator_id,
        subject_buyer_id=row.subject_buyer_id,
        subject_sale_id=row.subject_sale_id,
        status=InvestigationStatus(row.status),
        correlation_id=row.correlation_id,
        idempotency_key=row.idempotency_key,
        request_fingerprint=row.request_fingerprint,
        caller_principal_id=row.caller_principal_id,
        created_by_runtime_instance_id=row.created_by_runtime_instance_id,
        max_step_attempts=row.max_step_attempts,
        query_limit=row.query_limit,
        error_code=row.error_code,
        error_message=row.error_message,
        created_at=row.created_at,
        started_at=row.started_at,
        completed_at=row.completed_at,
        updated_at=row.updated_at,
    )


def _to_step_response(row: InvestigationStep) -> InvestigationStepResponse:
    return InvestigationStepResponse(
        step_id=row.step_id,
        investigation_id=row.investigation_id,
        step_order=row.step_order,
        step_name=row.step_name,
        agent_id=row.agent_id,
        capability_id=row.capability_id,
        capability_version=row.capability_version,
        status=StepStatus(row.status),
        lease_owner=row.lease_owner,
        lease_token=row.lease_token,
        lease_expires_at=row.lease_expires_at,
        fencing_token=row.fencing_token,
        attempt_count=row.attempt_count,
        winning_attempt_id=row.winning_attempt_id,
        winning_execution_id=row.winning_execution_id,
        output_payload=(
            dict(row.output_payload_json) if row.output_payload_json is not None else None
        ),
        error_code=row.error_code,
        error_message=row.error_message,
        created_at=row.created_at,
        updated_at=row.updated_at,
        completed_at=row.completed_at,
    )


def _to_attempt_response(row: InvestigationStepAttempt) -> InvestigationStepAttemptResponse:
    return InvestigationStepAttemptResponse(
        attempt_id=row.attempt_id,
        investigation_id=row.investigation_id,
        step_id=row.step_id,
        attempt_number=row.attempt_number,
        idempotency_key=row.idempotency_key,
        input_fingerprint=row.input_fingerprint,
        normalized_input=dict(row.normalized_input_json),
        resolved_agent_id=row.resolved_agent_id,
        resolved_capability_id=row.resolved_capability_id,
        resolved_capability_version=row.resolved_capability_version,
        caller_principal_id=row.caller_principal_id,
        fencing_token=row.fencing_token,
        created_by_runtime_instance_id=row.created_by_runtime_instance_id,
        dispatch_worker_instance_id=row.dispatch_worker_instance_id,
        m4_execution_id=row.m4_execution_id,
        status=AttemptStatus(row.status),
        dispatched_at=row.dispatched_at,
        completed_at=row.completed_at,
        error_code=row.error_code,
        error_message=row.error_message,
        created_at=row.created_at,
    )


def _to_recovery_response(
    row: InvestigationRecoveryEvent,
) -> InvestigationRecoveryEventResponse:
    return InvestigationRecoveryEventResponse(
        recovery_event_id=row.recovery_event_id,
        investigation_id=row.investigation_id,
        step_id=row.step_id,
        attempt_id=row.attempt_id,
        attempt_number=row.attempt_number,
        m4_execution_id=row.m4_execution_id,
        observed_m4_status=row.observed_m4_status,
        observed_m4_started_at=row.observed_m4_started_at,
        prior_lease_token=row.prior_lease_token,
        recovery_runtime_instance_id=row.recovery_runtime_instance_id,
        disposition=RecoveryDisposition(row.disposition),
        reason=row.reason,
        recorded_at=row.recorded_at,
    )


def _to_evidence_response(row: InvestigationEvidence) -> InvestigationEvidenceResponse:
    return InvestigationEvidenceResponse(
        evidence_id=row.evidence_id,
        investigation_id=row.investigation_id,
        evidence_key=row.evidence_key,
        evidence_fingerprint=row.evidence_fingerprint,
        source_table=row.source_table,
        source_record_id=row.source_record_id,
        run_id=row.run_id,
        verification_status=EvidenceVerificationStatus(row.verification_status),
        summary=row.summary,
        payload_snapshot=dict(row.payload_snapshot_json),
        created_at=row.created_at,
    )


def _to_finding_response(row: InvestigationFinding) -> InvestigationFindingResponse:
    return InvestigationFindingResponse(
        finding_id=row.finding_id,
        investigation_id=row.investigation_id,
        capability_id=row.capability_id,
        finding_code=row.finding_code,
        category=row.category,
        severity=FindingSeverity(row.severity),
        is_benign_signal=row.is_benign_signal,
        score_contribution=row.score_contribution,
        confidence_score=row.confidence_score,
        finding_fingerprint=row.finding_fingerprint,
        subject_identifiers=dict(row.subject_identifiers_json),
        evidence_identifiers=list(row.evidence_identifiers_json),
        metrics=dict(row.metrics_json),
        summary=row.summary,
        first_step_id=row.first_step_id,
        first_execution_id=row.first_execution_id,
        created_at=row.created_at,
    )


def _to_link_response(row: FindingExecutionLink) -> FindingExecutionLinkResponse:
    return FindingExecutionLinkResponse(
        link_id=row.link_id,
        investigation_id=row.investigation_id,
        finding_id=row.finding_id,
        step_id=row.step_id,
        attempt_id=row.attempt_id,
        m4_execution_id=row.m4_execution_id,
        recorded_at=row.recorded_at,
    )


def _to_report_response(row: InvestigationReport) -> InvestigationReportResponse:
    return InvestigationReportResponse(
        report_id=row.report_id,
        investigation_id=row.investigation_id,
        risk_score=row.risk_score,
        confidence_score=row.confidence_score,
        risk_band=RiskBand(row.risk_band),
        recommended_action=RecommendedAction(row.recommended_action),
        is_indeterminate=row.is_indeterminate,
        indeterminate_reasons=list(row.indeterminate_reasons_json),
        score_breakdown=ScoreBreakdownSchema.model_validate(row.score_breakdown_json),
        baseline_coverage_summary=dict(row.baseline_coverage_summary_json),
        finding_count=row.finding_count,
        verified_evidence_count=row.verified_evidence_count,
        summary=row.summary,
        report_payload=dict(row.report_payload_json),
        created_at=row.created_at,
    )


def register_investigation_capabilities(
    session_factory: sessionmaker[Session],
    handler_registry: CapabilityHandlerRegistry,
    *,
    agent_service: AgentRegistryService | None = None,
    capability_service: CapabilityRegistryService | None = None,
) -> None:
    """Idempotently register the M5 investigation agent, 7 capability contracts, and handlers."""
    a_svc = agent_service or AgentRegistryService(session_factory)
    c_svc = capability_service or CapabilityRegistryService(session_factory)

    register_investigation_handlers(handler_registry, session_factory, replace=True)

    try:
        a_svc.register_agent(
            RegisterAgentRequest(
                agent_id=INVESTIGATION_AGENT_ID,
                name="Hold Court Autonomous Investigation Agent",
                description="Deterministic read-only transaction investigation agent.",
                agent_type="DETERMINISTIC_INVESTIGATOR",
                version=INVESTIGATION_AGENT_VERSION,
                status=AgentStatus.ACTIVE,
            )
        )
    except DuplicateAgentError:
        pass

    for spec in INVESTIGATION_CAPABILITY_SPECS:
        try:
            c_svc.register_capability(
                RegisterCapabilityRequest(
                    capability_id=spec.capability_id,
                    name=spec.name,
                    description=spec.description,
                    version=spec.version,
                    input_schema=spec.input_schema,
                    output_schema=spec.output_schema,
                    execution_type=ExecutionType.IN_PROCESS_HANDLER,
                    required_permissions=list(spec.required_permissions),
                    timeout_seconds=spec.timeout_seconds,
                    is_enabled=True,
                )
            )
        except DuplicateCapabilityError:
            pass

        try:
            c_svc.associate_agent_capability(
                AssociateAgentCapabilityRequest(
                    agent_id=INVESTIGATION_AGENT_ID,
                    capability_id=spec.capability_id,
                    capability_version=spec.version,
                    is_enabled=True,
                )
            )
        except CapabilityAssociationError:
            pass


class InvestigationService:
    """Autonomous M5 investigation orchestrator consuming M4 capabilities read-only over M2/M3."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        execution_service: CapabilityExecutionService,
        *,
        runtime_instance_id: str | None = None,
        confirmed_exited_runtime_ids: Iterable[str] = (),
        verify_runtime_exited: Callable[[str], bool] | None = None,
        repository: InvestigationRepository | None = None,
        sim_repository: SimulatorRepository | None = None,
        provenance_verifier: ProvenanceVerifier | None = None,
        lease_ttl_seconds: int = 60,
    ) -> None:
        self._session_factory = session_factory
        self._exec_service = execution_service
        resolved_rt = (
            runtime_instance_id.strip()
            if isinstance(runtime_instance_id, str) and runtime_instance_id.strip()
            else f"rt-{uuid4().hex[:16]}"
        )
        if len(resolved_rt) > 96:
            raise InvestigationValidationError("runtime_instance_id must be <= 96 characters.")
        self._runtime_instance_id = resolved_rt
        self._confirmed_exited_runtime_ids = frozenset(
            rid.strip()
            for rid in confirmed_exited_runtime_ids
            if isinstance(rid, str) and rid.strip()
        )
        self._verify_runtime_exited = verify_runtime_exited
        self._repo = repository or InvestigationRepository()
        self._sim_repo = sim_repository or SimulatorRepository()
        self._provenance = provenance_verifier or ProvenanceVerifier()
        self._default_lease_ttl = lease_ttl_seconds

    @property
    def runtime_instance_id(self) -> str:
        return self._runtime_instance_id

    def _is_runtime_verified_exited(self, worker_runtime_id: str | None) -> bool:
        """Determine whether there is reliable evidence a prior runtime process exited."""
        if not worker_runtime_id or worker_runtime_id == self._runtime_instance_id:
            return False
        if worker_runtime_id in self._confirmed_exited_runtime_ids:
            return True
        if self._verify_runtime_exited is not None:
            return bool(self._verify_runtime_exited(worker_runtime_id))
        return False

    def start_investigation(
        self,
        request: StartInvestigationRequest,
        *,
        principal: ExecutionPrincipal,
        execute_immediately: bool = True,
    ) -> InvestigationDetailResponse:
        """Create (or idempotently retrieve) an investigation and optionally run it."""
        validated_principal = self._exec_service._permissions.validate_principal(principal)
        req_fingerprint = compute_canonical_sha256(
            {
                "run_id": request.run_id,
                "transaction_id": request.transaction_id,
                "query_limit": request.query_limit,
                "max_step_attempts": request.max_step_attempts,
                "caller_principal_id": validated_principal.principal_id,
            }
        )

        session = self._session_factory()
        try:
            if request.idempotency_key is not None:
                existing = self._repo.get_investigation_by_idempotency_key(
                    session, request.idempotency_key
                )
                if existing is not None:
                    if existing.request_fingerprint != req_fingerprint:
                        raise InvestigationIdempotencyConflictError(
                            f"Investigation idempotency_key '{request.idempotency_key}' already used with different parameters."
                        )
                    inv_id = existing.investigation_id
                    if execute_immediately and InvestigationStatus(existing.status) not in TERMINAL_INVESTIGATION_STATUSES:
                        session.close()
                        return self.run_investigation(inv_id, principal=validated_principal)
                    return self._build_detail_response(session, existing)

            txn = self._sim_repo.get_transaction(session, request.transaction_id)
            if txn is None or txn.run_id != request.run_id:
                raise InvestigationNotFoundError(
                    f"Transaction '{request.transaction_id}' not found in run '{request.run_id}'."
                )

            now = datetime.now(timezone.utc)
            investigation_id = f"inv-{uuid4().hex[:16]}"
            correlation_id = request.correlation_id or f"corr-{uuid4().hex[:12]}"
            inv = Investigation(
                investigation_id=investigation_id,
                run_id=request.run_id,
                subject_transaction_id=txn.transaction_id,
                subject_creator_id=txn.creator_id,
                subject_buyer_id=txn.buyer_id,
                subject_sale_id=txn.ledger_sale_id,
                status=InvestigationStatus.PENDING.value,
                correlation_id=correlation_id,
                idempotency_key=request.idempotency_key,
                request_fingerprint=req_fingerprint,
                caller_principal_id=validated_principal.principal_id,
                created_by_runtime_instance_id=self._runtime_instance_id,
                max_step_attempts=request.max_step_attempts,
                query_limit=request.query_limit,
                created_at=now,
                started_at=None,
                completed_at=None,
                updated_at=now,
            )
            steps = [
                InvestigationStep(
                    step_id=_step_id_for(investigation_id, spec.step_order),
                    investigation_id=investigation_id,
                    step_order=spec.step_order,
                    step_name=spec.step_name,
                    agent_id=INVESTIGATION_AGENT_ID,
                    capability_id=spec.capability_id,
                    capability_version=INVESTIGATION_CAPABILITY_VERSION,
                    status=StepStatus.PENDING.value,
                    fencing_token=0,
                    attempt_count=0,
                    created_at=now,
                    updated_at=now,
                )
                for spec in INVESTIGATION_CAPABILITY_SPECS
            ]
            self._repo.add_investigation(session, inv)
            self._repo.add_steps(session, steps)
            session.commit()
        except IntegrityError as exc:
            session.rollback()
            if request.idempotency_key is not None:
                existing = self._repo.get_investigation_by_idempotency_key(
                    session, request.idempotency_key
                )
                if existing is not None:
                    if existing.request_fingerprint != req_fingerprint:
                        raise InvestigationIdempotencyConflictError(
                            f"Investigation idempotency_key '{request.idempotency_key}' conflicted."
                        ) from exc
                    inv_id = existing.investigation_id
                    if execute_immediately and InvestigationStatus(existing.status) not in TERMINAL_INVESTIGATION_STATUSES:
                        session.close()
                        return self.run_investigation(inv_id, principal=validated_principal)
                    return self._build_detail_response(session, existing)
            raise
        except Exception:
            session.rollback()
            raise
        finally:
            if session.is_active:
                session.close()

        if execute_immediately:
            return self.run_investigation(
                investigation_id,
                principal=validated_principal,
                lease_ttl_seconds=request.lease_ttl_seconds,
            )
        return self.get_investigation(investigation_id)

    def get_investigation(self, investigation_id: str) -> InvestigationDetailResponse:
        session = self._session_factory()
        try:
            inv = self._repo.get_investigation(session, investigation_id)
            if inv is None:
                raise InvestigationNotFoundError(
                    f"Investigation '{investigation_id}' not found."
                )
            return self._build_detail_response(session, inv)
        finally:
            session.close()

    def list_investigations(
        self,
        *,
        run_id: str | None = None,
        status: InvestigationStatus | None = None,
        limit: int = 100,
    ) -> list[InvestigationResponse]:
        session = self._session_factory()
        try:
            rows = self._repo.list_investigations(
                session, run_id=run_id, status=status, limit=limit
            )
            return [_to_investigation_response(r) for r in rows]
        finally:
            session.close()

    def recover_investigation(
        self,
        investigation_id: str,
        *,
        principal: ExecutionPrincipal,
        lease_ttl_seconds: int | None = None,
    ) -> InvestigationDetailResponse:
        """Resume and reconcile an incomplete or awaiting-recovery investigation."""
        return self.run_investigation(
            investigation_id,
            principal=principal,
            lease_ttl_seconds=lease_ttl_seconds,
        )

    def run_investigation(
        self,
        investigation_id: str,
        *,
        principal: ExecutionPrincipal,
        lease_ttl_seconds: int | None = None,
    ) -> InvestigationDetailResponse:
        """Orchestrate or recover all 7 deterministic steps and persist final report."""
        validated_principal = self._exec_service._permissions.validate_principal(principal)
        lease_ttl = lease_ttl_seconds or self._default_lease_ttl

        session = self._session_factory()
        try:
            inv = self._repo.get_investigation(session, investigation_id)
            if inv is None:
                raise InvestigationNotFoundError(
                    f"Investigation '{investigation_id}' not found."
                )
            if InvestigationStatus(inv.status) in TERMINAL_INVESTIGATION_STATUSES:
                return self._build_detail_response(session, inv)

            now = datetime.now(timezone.utc)
            self._repo.transition_investigation_status(
                session,
                investigation_id,
                allowed_from=(
                    InvestigationStatus.PENDING,
                    InvestigationStatus.AWAITING_RECOVERY,
                    InvestigationStatus.RUNNING,
                ),
                target_status=InvestigationStatus.RUNNING,
                now=now,
                started_at=inv.started_at or now,
            )
            session.commit()
            steps = self._repo.list_steps_for_investigation(session, investigation_id)
            inv_snapshot = _to_investigation_response(
                self._repo.get_investigation(session, investigation_id)  # type: ignore[arg-type]
            )
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

        # Phase 1: Execute/recover steps 1..5 (independent signal analyzers)
        deferred_any = False
        for step in steps:
            if step.step_order <= 5:
                step_outcome = self._execute_or_recover_step(
                    inv_snapshot,
                    step.step_id,
                    principal=validated_principal,
                    lease_ttl_seconds=lease_ttl,
                )
                if step_outcome == "DEFERRED":
                    deferred_any = True

        if deferred_any:
            self._mark_investigation_awaiting_recovery(investigation_id)
            return self.get_investigation(investigation_id)

        # Phase 2: Execute/recover step 6 (evidence_summarization)
        step6 = next(s for s in steps if s.step_order == 6)
        outcome6 = self._execute_or_recover_step(
            inv_snapshot,
            step6.step_id,
            principal=validated_principal,
            lease_ttl_seconds=lease_ttl,
        )
        if outcome6 == "DEFERRED":
            self._mark_investigation_awaiting_recovery(investigation_id)
            return self.get_investigation(investigation_id)

        # Phase 3: Execute/recover step 7 (risk_assessment)
        step7 = next(s for s in steps if s.step_order == 7)
        outcome7 = self._execute_or_recover_step(
            inv_snapshot,
            step7.step_id,
            principal=validated_principal,
            lease_ttl_seconds=lease_ttl,
        )
        if outcome7 == "DEFERRED":
            self._mark_investigation_awaiting_recovery(investigation_id)
            return self.get_investigation(investigation_id)

        return self._finalize_investigation(investigation_id)

    def _mark_investigation_awaiting_recovery(self, investigation_id: str) -> None:
        now = datetime.now(timezone.utc)
        session = self._session_factory()
        try:
            self._repo.transition_investigation_status(
                session,
                investigation_id,
                allowed_from=(
                    InvestigationStatus.RUNNING,
                    InvestigationStatus.AWAITING_RECOVERY,
                ),
                target_status=InvestigationStatus.AWAITING_RECOVERY,
                now=now,
            )
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def _build_step_input(
        self,
        session: Session,
        inv: InvestigationResponse,
        step: InvestigationStep,
    ) -> dict[str, Any]:
        if step.step_order <= 5:
            return {
                "run_id": inv.run_id,
                "transaction_id": inv.subject_transaction_id,
                "query_limit": inv.query_limit,
            }

        if step.step_order == 6:
            evidence_rows = self._repo.list_evidence_for_investigation(
                session, inv.investigation_id
            )
            finding_rows = self._repo.list_findings_for_investigation(
                session, inv.investigation_id
            )
            refs = [
                {
                    "source_table": ev.source_table,
                    "source_record_id": ev.source_record_id,
                }
                for ev in evidence_rows[:900]
            ]
            return {
                "run_id": inv.run_id,
                "transaction_id": inv.subject_transaction_id,
                "query_limit": inv.query_limit,
                "collected_evidence_refs": refs,
                "collected_findings_count": len(finding_rows),
            }

        # step_order == 7 (risk_assessment)
        all_steps = self._repo.list_steps_for_investigation(session, inv.investigation_id)
        finding_rows = self._repo.list_findings_for_investigation(
            session, inv.investigation_id
        )
        evidence_rows = self._repo.list_evidence_for_investigation(
            session, inv.investigation_id
        )

        verified_count = sum(
            1
            for e in evidence_rows
            if e.verification_status == EvidenceVerificationStatus.VERIFIED.value
        )
        missing_count = sum(
            1
            for e in evidence_rows
            if e.verification_status != EvidenceVerificationStatus.VERIFIED.value
        )
        upstream_failed = sum(
            1
            for s in all_steps
            if s.step_order <= 6 and s.status != StepStatus.SUCCEEDED.value
        )

        step6_row = next((s for s in all_steps if s.step_order == 6), None)
        if step6_row is not None and step6_row.output_payload_json is not None:
            s6_out = step6_row.output_payload_json
            verified_count = max(verified_count, int(s6_out.get("verified_count", 0)))
            missing_count += int(s6_out.get("missing_count", 0)) + int(
                s6_out.get("run_mismatch_count", 0)
            )

        baseline_sampling: dict[str, Any] | None = None
        any_truncated = False
        for s in all_steps:
            if s.step_order <= 5 and s.output_payload_json is not None:
                out = s.output_payload_json
                cov = out.get("coverage")
                if isinstance(cov, dict) and cov.get("truncated") is True:
                    any_truncated = True
                if s.step_order == 4 and isinstance(out.get("baseline_sampling"), dict):
                    baseline_sampling = dict(out["baseline_sampling"])

        finding_candidates: list[dict[str, Any]] = []
        for f in finding_rows:
            refs: list[dict[str, str]] = []
            for key_str in f.evidence_identifiers_json:
                if ":" in key_str:
                    tbl, rec = key_str.split(":", 1)
                    refs.append({"source_table": tbl, "source_record_id": rec})
            if not refs:
                refs.append(
                    {
                        "source_table": "sim_transactions",
                        "source_record_id": inv.subject_transaction_id,
                    }
                )
            finding_candidates.append(
                {
                    "finding_code": f.finding_code,
                    "category": f.category,
                    "severity": f.severity,
                    "is_benign_signal": f.is_benign_signal,
                    "score_contribution": f.score_contribution,
                    "confidence_score": f.confidence_score,
                    "subject_identifiers": dict(f.subject_identifiers_json),
                    "evidence_refs": refs,
                    "metrics": dict(f.metrics_json),
                    "summary": f.summary,
                }
            )

        return {
            "run_id": inv.run_id,
            "transaction_id": inv.subject_transaction_id,
            "findings": finding_candidates,
            "verified_evidence_count": verified_count,
            "missing_evidence_count": missing_count,
            "baseline_sampling": baseline_sampling,
            "any_query_truncated": any_truncated,
            "upstream_failed_steps": upstream_failed,
        }

    @staticmethod
    def _compute_normalized_input_fingerprint(
        *,
        caller_principal_id: str,
        agent_id: str,
        capability_id: str,
        capability_version: str,
        input_payload: dict[str, Any],
    ) -> str:
        return compute_canonical_sha256(
            {
                "caller_principal_id": caller_principal_id,
                "agent_id": agent_id,
                "capability_id": capability_id,
                "capability_version": capability_version,
                "input_payload": input_payload,
            }
        )

    def _inspect_m4_for_attempt(
        self,
        session: Session,
        attempt: InvestigationStepAttempt,
    ) -> CapabilityExecution | None:
        if attempt.m4_execution_id is not None:
            return self._repo.get_m4_execution(session, attempt.m4_execution_id)
        return self._repo.get_m4_execution_by_idempotency_scope(
            session,
            caller_principal_id=attempt.caller_principal_id,
            agent_id=attempt.resolved_agent_id,
            capability_id=attempt.resolved_capability_id,
            capability_version=attempt.resolved_capability_version,
            idempotency_key=attempt.idempotency_key,
        )

    def _record_recovery_event(
        self,
        session: Session,
        *,
        attempt: InvestigationStepAttempt,
        prior_lease_token: str | None,
        disposition: RecoveryDisposition,
        reason: str,
        m4_exec: CapabilityExecution | None = None,
    ) -> None:
        now = datetime.now(timezone.utc)
        ev = InvestigationRecoveryEvent(
            recovery_event_id=f"rec-{uuid4().hex[:16]}",
            investigation_id=attempt.investigation_id,
            step_id=attempt.step_id,
            attempt_id=attempt.attempt_id,
            attempt_number=attempt.attempt_number,
            m4_execution_id=m4_exec.execution_id if m4_exec is not None else attempt.m4_execution_id,
            observed_m4_status=m4_exec.status if m4_exec is not None else None,
            observed_m4_started_at=m4_exec.started_at if m4_exec is not None else None,
            prior_lease_token=prior_lease_token,
            recovery_runtime_instance_id=self._runtime_instance_id,
            disposition=disposition.value,
            reason=sanitize_error_message(reason),
            recorded_at=now,
        )
        self._repo.add_recovery_event(session, ev)

    def _ingest_step_outputs(
        self,
        session: Session,
        *,
        inv: InvestigationResponse,
        step: InvestigationStep,
        attempt_id: str,
        m4_execution_id: str,
        output_payload: dict[str, Any],
    ) -> None:
        """Verify provenance and persist deduplicated evidence, findings, and execution links."""
        now = datetime.now(timezone.utc)

        # 1. Persist explicit evidence items returned by the handler
        raw_evidence_items = output_payload.get("evidence_items", [])
        if isinstance(raw_evidence_items, list):
            for item in raw_evidence_items:
                if not isinstance(item, dict):
                    continue
                src_table = str(item.get("source_table", "")).strip()
                src_id = str(item.get("source_record_id", "")).strip()
                if not src_table or not src_id:
                    continue
                self._ensure_evidence_persisted(
                    session,
                    inv=inv,
                    source_table=src_table,
                    source_record_id=src_id,
                    summary_override=str(item.get("summary", "")).strip() or None,
                    now=now,
                )

        # 2. Persist deduplicated findings and execution provenance links
        raw_findings = output_payload.get("findings", [])
        if isinstance(raw_findings, list):
            for raw_f in raw_findings:
                if not isinstance(raw_f, dict):
                    continue
                refs = raw_f.get("evidence_refs", [])
                evidence_keys: list[str] = []
                for ref in refs:
                    if not isinstance(ref, dict):
                        continue
                    src_table = str(ref.get("source_table", "")).strip()
                    src_id = str(ref.get("source_record_id", "")).strip()
                    if not src_table or not src_id:
                        continue
                    persisted_ev = self._ensure_evidence_persisted(
                        session,
                        inv=inv,
                        source_table=src_table,
                        source_record_id=src_id,
                        summary_override=None,
                        now=now,
                    )
                    evidence_keys.append(persisted_ev.evidence_key)

                norm_subjects = normalize_subject_identifiers(
                    dict(raw_f.get("subject_identifiers", {}))
                )
                norm_ev_keys = normalize_evidence_identifiers(evidence_keys)
                finding_fp = compute_finding_fingerprint(
                    investigation_id=inv.investigation_id,
                    capability_id=step.capability_id,
                    finding_code=str(raw_f["finding_code"]),
                    category=str(raw_f["category"]),
                    subject_identifiers=norm_subjects,
                    evidence_identifiers=norm_ev_keys,
                )

                existing_finding = self._repo.get_finding_by_fingerprint(
                    session, inv.investigation_id, finding_fp
                )
                if existing_finding is None:
                    existing_finding = InvestigationFinding(
                        finding_id=f"fnd-{uuid4().hex[:16]}",
                        investigation_id=inv.investigation_id,
                        capability_id=step.capability_id,
                        finding_code=str(raw_f["finding_code"]),
                        category=str(raw_f["category"]),
                        severity=str(raw_f["severity"]),
                        is_benign_signal=bool(raw_f.get("is_benign_signal", False)),
                        score_contribution=int(raw_f["score_contribution"]),
                        confidence_score=int(raw_f["confidence_score"]),
                        finding_fingerprint=finding_fp,
                        subject_identifiers_json=norm_subjects,
                        evidence_identifiers_json=norm_ev_keys,
                        metrics_json=dict(raw_f.get("metrics", {})),
                        summary=str(raw_f["summary"]),
                        first_step_id=step.step_id,
                        first_execution_id=m4_execution_id,
                        created_at=now,
                    )
                    self._repo.add_finding(session, existing_finding)
                    session.flush()

                existing_link = self._repo.get_finding_execution_link(
                    session, existing_finding.finding_id, m4_execution_id
                )
                if existing_link is None:
                    self._repo.add_finding_execution_link(
                        session,
                        FindingExecutionLink(
                            link_id=f"lnk-{uuid4().hex[:16]}",
                            investigation_id=inv.investigation_id,
                            finding_id=existing_finding.finding_id,
                            step_id=step.step_id,
                            attempt_id=attempt_id,
                            m4_execution_id=m4_execution_id,
                            recorded_at=now,
                        ),
                    )

    def _ensure_evidence_persisted(
        self,
        session: Session,
        *,
        inv: InvestigationResponse,
        source_table: str,
        source_record_id: str,
        summary_override: str | None,
        now: datetime,
    ) -> InvestigationEvidence:
        key = build_evidence_key(source_table, source_record_id)
        existing = self._repo.get_evidence_by_key(session, inv.investigation_id, key)
        if existing is not None:
            return existing

        verified = self._provenance.verify_reference(
            session,
            run_id=inv.run_id,
            source_table=source_table,
            source_record_id=source_record_id,
        )
        ev_fp = compute_evidence_fingerprint(
            investigation_id=inv.investigation_id,
            run_id=inv.run_id,
            source_table=verified.source_table,
            source_record_id=verified.source_record_id,
        )
        row = InvestigationEvidence(
            evidence_id=f"evd-{uuid4().hex[:16]}",
            investigation_id=inv.investigation_id,
            evidence_key=verified.evidence_key,
            evidence_fingerprint=ev_fp,
            source_table=verified.source_table,
            source_record_id=verified.source_record_id,
            run_id=inv.run_id,
            verification_status=verified.verification_status.value,
            summary=summary_override or verified.default_summary,
            payload_snapshot_json=verified.payload_snapshot,
            created_at=now,
        )
        self._repo.add_evidence(session, row)
        session.flush()
        return row

    def _execute_or_recover_step(
        self,
        inv: InvestigationResponse,
        step_id: str,
        *,
        principal: ExecutionPrincipal,
        lease_ttl_seconds: int,
    ) -> str:
        """Execute or safely recover one fenced investigation step. Returns 'SUCCEEDED', 'FAILED', or 'DEFERRED'."""
        now = datetime.now(timezone.utc)
        lease_token = f"lease-{uuid4().hex[:12]}"
        lease_expires = now + timedelta(seconds=lease_ttl_seconds)

        # 1. Claim lease & increment fencing_token
        session = self._session_factory()
        try:
            step = self._repo.get_step(session, step_id)
            if step is None:
                raise InvestigationNotFoundError(f"Step '{step_id}' not found.")
            if step.status == StepStatus.SUCCEEDED.value:
                return "SUCCEEDED"
            if step.status in (StepStatus.FAILED.value, StepStatus.SKIPPED.value):
                return "FAILED"

            prior_lease_token = step.lease_token
            fencing_token = self._repo.claim_step_lease(
                session,
                step_id,
                allowed_statuses=(
                    StepStatus.PENDING,
                    StepStatus.RUNNING,
                    StepStatus.AWAITING_RECOVERY,
                ),
                now=now,
                lease_owner=self._runtime_instance_id,
                lease_token=lease_token,
                lease_expires_at=lease_expires,
            )
            if fencing_token is None:
                raise InvestigationLeaseError(
                    f"Could not acquire lease for step '{step_id}'; held by another active worker or already terminal."
                )
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

        # 2. Loop for bounded attempts / recovery reconciliation under this fencing_token
        while True:
            now = datetime.now(timezone.utc)
            session = self._session_factory()
            try:
                step = self._repo.get_step(session, step_id)
                if step is None:
                    raise InvestigationNotFoundError(f"Step '{step_id}' not found.")
                if step.fencing_token != fencing_token:
                    raise InvestigationLeaseError(
                        f"Stale fencing_token for step '{step_id}'."
                    )

                step_input = self._build_step_input(session, inv, step)
                cap_version = step.capability_version or INVESTIGATION_CAPABILITY_VERSION
                input_fp = self._compute_normalized_input_fingerprint(
                    caller_principal_id=principal.principal_id,
                    agent_id=step.agent_id,
                    capability_id=step.capability_id,
                    capability_version=cap_version,
                    input_payload=step_input,
                )

                latest_attempt = self._repo.get_latest_attempt_for_step(session, step_id)

                # --- Reconcile existing PLANNED attempt ---
                if (
                    latest_attempt is not None
                    and latest_attempt.status == AttemptStatus.PLANNED.value
                ):
                    if latest_attempt.input_fingerprint != input_fp:
                        raise InvestigationIdempotencyConflictError(
                            f"Attempt '{latest_attempt.attempt_id}' input fingerprint drifted during recovery."
                        )
                    m4_exec = self._inspect_m4_for_attempt(session, latest_attempt)
                    self._repo.transition_attempt_planned_to_dispatched(
                        session,
                        latest_attempt.attempt_id,
                        dispatch_worker_instance_id=self._runtime_instance_id,
                        dispatched_at=now,
                    )
                    if m4_exec is not None:
                        self._repo.bind_attempt_m4_execution_id(
                            session,
                            latest_attempt.attempt_id,
                            m4_execution_id=m4_exec.execution_id,
                        )
                        self._record_recovery_event(
                            session,
                            attempt=latest_attempt,
                            prior_lease_token=prior_lease_token,
                            disposition=RecoveryDisposition.RECONCILED_PLANNED_M4_EXISTS,
                            reason="PLANNED attempt already had a matching M4 execution; promoted to DISPATCHED.",
                            m4_exec=m4_exec,
                        )
                        session.commit()
                        # Loop to handle DISPATCHED reconciliation with the bound M4 execution
                        continue

                    self._record_recovery_event(
                        session,
                        attempt=latest_attempt,
                        prior_lease_token=prior_lease_token,
                        disposition=RecoveryDisposition.REUSED_PLANNED_ATTEMPT,
                        reason="Resumed PLANNED attempt reusing original idempotency_key.",
                    )
                    session.commit()
                    dispatch_attempt = self._repo.get_attempt(
                        session, latest_attempt.attempt_id
                    )
                    assert dispatch_attempt is not None
                    # Proceed directly to invoke M4 below with original idempotency_key
                    attempt_to_invoke = dispatch_attempt
                    step_snapshot = step
                    break_to_invoke = True

                # --- Reconcile existing DISPATCHED attempt ---
                elif (
                    latest_attempt is not None
                    and latest_attempt.status == AttemptStatus.DISPATCHED.value
                ):
                    if latest_attempt.input_fingerprint != input_fp:
                        raise InvestigationIdempotencyConflictError(
                            f"Attempt '{latest_attempt.attempt_id}' input fingerprint drifted during recovery."
                        )
                    m4_exec = self._inspect_m4_for_attempt(session, latest_attempt)

                    if m4_exec is None:
                        if not self._is_runtime_verified_exited(
                            latest_attempt.dispatch_worker_instance_id
                        ):
                            self._record_recovery_event(
                                session,
                                attempt=latest_attempt,
                                prior_lease_token=prior_lease_token,
                                disposition=RecoveryDisposition.DEFERRED_UNRESOLVED_EXECUTION,
                                reason="DISPATCHED attempt has no M4 row yet and prior runtime termination is not verified; deferring.",
                            )
                            self._repo.transition_step_to_awaiting_recovery(
                                session,
                                step_id,
                                fencing_token=fencing_token,
                                now=now,
                                error_code="DEFERRED_UNVERIFIED_DISPATCH",
                                error_message="Waiting for dispatch confirmation or verified runtime exit.",
                            )
                            session.commit()
                            return "DEFERRED"

                        self._record_recovery_event(
                            session,
                            attempt=latest_attempt,
                            prior_lease_token=prior_lease_token,
                            disposition=RecoveryDisposition.REUSED_PLANNED_ATTEMPT,
                            reason="Prior dispatch runtime verified exited before M4 row creation; invoking M4 with original idempotency_key.",
                        )
                        session.commit()
                        attempt_to_invoke = latest_attempt
                        step_snapshot = step
                        break_to_invoke = True
                    else:
                        if latest_attempt.m4_execution_id is None:
                            self._repo.bind_attempt_m4_execution_id(
                                session,
                                latest_attempt.attempt_id,
                                m4_execution_id=m4_exec.execution_id,
                            )

                        m4_status = ExecutionStatus(m4_exec.status)
                        if m4_status == ExecutionStatus.SUCCEEDED:
                            self._record_recovery_event(
                                session,
                                attempt=latest_attempt,
                                prior_lease_token=prior_lease_token,
                                disposition=RecoveryDisposition.RECONCILED_M4_SUCCEEDED,
                                reason="Reconciled completed M4 execution output without re-executing.",
                                m4_exec=m4_exec,
                            )
                            self._repo.transition_attempt_dispatched_to_succeeded(
                                session,
                                latest_attempt.attempt_id,
                                m4_execution_id=m4_exec.execution_id,
                                completed_at=now,
                            )
                            output_payload = dict(m4_exec.output_payload_json or {})
                            self._ingest_step_outputs(
                                session,
                                inv=inv,
                                step=step,
                                attempt_id=latest_attempt.attempt_id,
                                m4_execution_id=m4_exec.execution_id,
                                output_payload=output_payload,
                            )
                            won = self._repo.transition_step_to_succeeded(
                                session,
                                step_id,
                                fencing_token=fencing_token,
                                winning_attempt_id=latest_attempt.attempt_id,
                                winning_execution_id=m4_exec.execution_id,
                                output_payload_json=output_payload,
                                completed_at=now,
                            )
                            if not won:
                                raise InvestigationLeaseError(
                                    f"Lost fencing lease on step '{step_id}' during reconciliation."
                                )
                            session.commit()
                            return "SUCCEEDED"

                        if m4_status in (
                            ExecutionStatus.FAILED,
                            ExecutionStatus.TIMED_OUT,
                            ExecutionStatus.CANCELLED,
                        ):
                            self._record_recovery_event(
                                session,
                                attempt=latest_attempt,
                                prior_lease_token=prior_lease_token,
                                disposition=RecoveryDisposition.RECONCILED_M4_TERMINAL_FAILURE,
                                reason=f"Reconciled M4 terminal {m4_status.value} outcome ({m4_exec.error_code}).",
                                m4_exec=m4_exec,
                            )
                            self._repo.transition_attempt_dispatched_to_terminal_failure(
                                session,
                                latest_attempt.attempt_id,
                                target_status=AttemptStatus.FAILED,
                                error_code=m4_exec.error_code or f"M4_{m4_status.value}",
                                error_message=sanitize_error_message(
                                    m4_exec.error_message or f"M4 ended in {m4_status.value}."
                                ),
                                completed_at=now,
                                m4_execution_id=m4_exec.execution_id,
                            )
                            session.commit()
                            continue

                        # M4 is still PENDING or RUNNING:
                        # Do NOT mutate M4, and do NOT assume worker exited on timeout/lease expiry.
                        if self._is_runtime_verified_exited(
                            latest_attempt.dispatch_worker_instance_id
                        ):
                            self._record_recovery_event(
                                session,
                                attempt=latest_attempt,
                                prior_lease_token=prior_lease_token,
                                disposition=RecoveryDisposition.SUPERSEDED_VERIFIED_DEAD_RUNTIME,
                                reason=(
                                    f"Dispatch runtime '{latest_attempt.dispatch_worker_instance_id}' "
                                    "verified exited while M4 remained non-terminal; superseding attempt in M5 only."
                                ),
                                m4_exec=m4_exec,
                            )
                            self._repo.transition_attempt_dispatched_to_terminal_failure(
                                session,
                                latest_attempt.attempt_id,
                                target_status=AttemptStatus.UNRESOLVED_ORPHANED,
                                error_code="VERIFIED_DEAD_RUNTIME",
                                error_message="Dispatching runtime verified exited before M4 terminal persistence.",
                                completed_at=now,
                                m4_execution_id=m4_exec.execution_id,
                            )
                            session.commit()
                            continue

                        self._record_recovery_event(
                            session,
                            attempt=latest_attempt,
                            prior_lease_token=prior_lease_token,
                            disposition=RecoveryDisposition.DEFERRED_UNRESOLVED_EXECUTION,
                            reason=(
                                f"M4 execution '{m4_exec.execution_id}' is still {m4_status.value}; "
                                "deferring recovery without mutating M4."
                            ),
                            m4_exec=m4_exec,
                        )
                        self._repo.transition_step_to_awaiting_recovery(
                            session,
                            step_id,
                            fencing_token=fencing_token,
                            now=now,
                            error_code=f"M4_STILL_{m4_status.value}",
                            error_message="Deferred recovery because M4 execution remains non-terminal.",
                        )
                        session.commit()
                        return "DEFERRED"

                # --- Reconcile SUCCEEDED attempt not yet reflected on step ---
                elif (
                    latest_attempt is not None
                    and latest_attempt.status == AttemptStatus.SUCCEEDED.value
                ):
                    m4_exec = self._inspect_m4_for_attempt(session, latest_attempt)
                    if m4_exec is None or m4_exec.status != ExecutionStatus.SUCCEEDED.value:
                        raise InvestigationLeaseError(
                            f"SUCCEEDED attempt '{latest_attempt.attempt_id}' missing matching M4 SUCCEEDED record."
                        )
                    output_payload = dict(m4_exec.output_payload_json or {})
                    self._ingest_step_outputs(
                        session,
                        inv=inv,
                        step=step,
                        attempt_id=latest_attempt.attempt_id,
                        m4_execution_id=m4_exec.execution_id,
                        output_payload=output_payload,
                    )
                    won = self._repo.transition_step_to_succeeded(
                        session,
                        step_id,
                        fencing_token=fencing_token,
                        winning_attempt_id=latest_attempt.attempt_id,
                        winning_execution_id=m4_exec.execution_id,
                        output_payload_json=output_payload,
                        completed_at=now,
                    )
                    if not won:
                        raise InvestigationLeaseError(
                            f"Lost fencing lease on step '{step_id}'."
                        )
                    session.commit()
                    return "SUCCEEDED"

                # --- Allocate new attempt (attempt 1 or retry after terminal attempt) ---
                else:
                    next_num = 1 if latest_attempt is None else latest_attempt.attempt_number + 1
                    if next_num > inv.max_step_attempts:
                        assert latest_attempt is not None
                        self._record_recovery_event(
                            session,
                            attempt=latest_attempt,
                            prior_lease_token=prior_lease_token,
                            disposition=RecoveryDisposition.ATTEMPT_RETRY_LIMIT_EXCEEDED,
                            reason=f"Step exceeded max_step_attempts ({inv.max_step_attempts}).",
                        )
                        self._repo.transition_step_to_failed(
                            session,
                            step_id,
                            fencing_token=fencing_token,
                            error_code=latest_attempt.error_code or "MAX_ATTEMPTS_EXCEEDED",
                            error_message=sanitize_error_message(
                                latest_attempt.error_message
                                or f"Exceeded max_step_attempts ({inv.max_step_attempts})."
                            ),
                            completed_at=now,
                        )
                        session.commit()
                        return "FAILED"

                    idem_key = _attempt_idempotency_key(
                        inv.investigation_id, step.step_id, next_num
                    )
                    attempt_id = f"att-{uuid4().hex[:16]}"
                    new_attempt = InvestigationStepAttempt(
                        attempt_id=attempt_id,
                        investigation_id=inv.investigation_id,
                        step_id=step.step_id,
                        attempt_number=next_num,
                        idempotency_key=idem_key,
                        input_fingerprint=input_fp,
                        normalized_input_json=step_input,
                        resolved_agent_id=step.agent_id,
                        resolved_capability_id=step.capability_id,
                        resolved_capability_version=cap_version,
                        caller_principal_id=principal.principal_id,
                        fencing_token=fencing_token,
                        created_by_runtime_instance_id=self._runtime_instance_id,
                        dispatch_worker_instance_id=None,
                        m4_execution_id=None,
                        status=AttemptStatus.PLANNED.value,
                        dispatched_at=None,
                        completed_at=None,
                        error_code=None,
                        error_message=None,
                        created_at=now,
                    )
                    self._repo.add_attempt(session, new_attempt)
                    if not self._repo.increment_step_attempt_count(
                        session, step_id, fencing_token=fencing_token, now=now
                    ):
                        raise InvestigationLeaseError(
                            f"Lost fencing lease on step '{step_id}' while planning attempt."
                        )
                    session.flush()
                    self._repo.transition_attempt_planned_to_dispatched(
                        session,
                        attempt_id,
                        dispatch_worker_instance_id=self._runtime_instance_id,
                        dispatched_at=now,
                    )
                    session.commit()
                    attempt_to_invoke = self._repo.get_attempt(session, attempt_id)
                    assert attempt_to_invoke is not None
                    step_snapshot = step
                    break_to_invoke = True
            except Exception:
                session.rollback()
                raise
            finally:
                session.close()

            if break_to_invoke:
                outcome = self._invoke_m4_and_record(
                    inv=inv,
                    step=step_snapshot,
                    attempt=attempt_to_invoke,
                    fencing_token=fencing_token,
                    principal=principal,
                )
                if outcome in ("SUCCEEDED", "FAILED", "DEFERRED"):
                    return outcome
                # outcome == "RETRY_ELIGIBLE" -> loop to evaluate bounded next attempt

    def _invoke_m4_and_record(
        self,
        *,
        inv: InvestigationResponse,
        step: InvestigationStep,
        attempt: InvestigationStepAttempt,
        fencing_token: int,
        principal: ExecutionPrincipal,
    ) -> str:
        """Call M4 CapabilityExecutionService.execute() and reconcile attempt/step outcome."""
        exec_req = CapabilityExecutionRequest(
            agent_id=attempt.resolved_agent_id,
            capability_id=attempt.resolved_capability_id,
            capability_version=attempt.resolved_capability_version,
            input_payload=dict(attempt.normalized_input_json),
            correlation_id=inv.correlation_id,
            idempotency_key=attempt.idempotency_key,
        )

        try:
            m4_resp = self._exec_service.execute(exec_req, principal=principal)
        except ExecutionInProgressError as exc:
            now = datetime.now(timezone.utc)
            session = self._session_factory()
            try:
                if exc.execution_id:
                    self._repo.bind_attempt_m4_execution_id(
                        session, attempt.attempt_id, m4_execution_id=exc.execution_id
                    )
                self._record_recovery_event(
                    session,
                    attempt=attempt,
                    prior_lease_token=None,
                    disposition=RecoveryDisposition.DEFERRED_UNRESOLVED_EXECUTION,
                    reason=f"M4 reported ExecutionInProgressError for '{exc.execution_id}'; deferring.",
                )
                self._repo.transition_step_to_awaiting_recovery(
                    session,
                    step.step_id,
                    fencing_token=fencing_token,
                    now=now,
                    error_code="M4_IN_PROGRESS",
                    error_message=sanitize_error_message(exc),
                )
                session.commit()
                return "DEFERRED"
            except Exception:
                session.rollback()
                raise
            finally:
                session.close()
        except ExecutionIdempotencyTerminalError as exc:
            now = datetime.now(timezone.utc)
            session = self._session_factory()
            try:
                self._repo.transition_attempt_dispatched_to_terminal_failure(
                    session,
                    attempt.attempt_id,
                    target_status=AttemptStatus.FAILED,
                    error_code=f"M4_{exc.status}",
                    error_message=sanitize_error_message(exc),
                    completed_at=now,
                    m4_execution_id=exc.execution_id,
                )
                session.commit()
                return "RETRY_ELIGIBLE"
            except Exception:
                session.rollback()
                raise
            finally:
                session.close()
        except (
            CapabilityTimeoutError,
            CapabilityExecutionFailedError,
            CapabilityOutputValidationError,
        ) as exc:
            now = datetime.now(timezone.utc)
            session = self._session_factory()
            try:
                self._repo.transition_attempt_dispatched_to_terminal_failure(
                    session,
                    attempt.attempt_id,
                    target_status=AttemptStatus.FAILED,
                    error_code=type(exc).__name__.upper(),
                    error_message=sanitize_error_message(exc),
                    completed_at=now,
                    m4_execution_id=exc.execution_id,
                )
                session.commit()
                return "RETRY_ELIGIBLE"
            except Exception:
                session.rollback()
                raise
            finally:
                session.close()
        except (
            PermissionDeniedError,
            CapabilityInputValidationError,
            AgentNotFoundError,
            CapabilityNotFoundError,
        ) as exc:
            now = datetime.now(timezone.utc)
            session = self._session_factory()
            try:
                self._repo.transition_attempt_dispatched_to_terminal_failure(
                    session,
                    attempt.attempt_id,
                    target_status=AttemptStatus.FAILED,
                    error_code=type(exc).__name__.upper(),
                    error_message=sanitize_error_message(exc),
                    completed_at=now,
                )
                self._repo.transition_step_to_failed(
                    session,
                    step.step_id,
                    fencing_token=fencing_token,
                    error_code=type(exc).__name__.upper(),
                    error_message=sanitize_error_message(exc),
                    completed_at=now,
                )
                session.commit()
                return "FAILED"
            except Exception:
                session.rollback()
                raise
            finally:
                session.close()

        # M4 succeeded
        now = datetime.now(timezone.utc)
        output_payload = dict(m4_resp.output_payload or {})
        session = self._session_factory()
        try:
            # Verify fencing token still owns the step before committing step completion
            current_step = self._repo.get_step(session, step.step_id)
            if current_step is None or current_step.fencing_token != fencing_token:
                raise InvestigationLeaseError(
                    f"Stale fencing token ({fencing_token}) on step '{step.step_id}'; discarding late dispatch."
                )

            self._repo.transition_attempt_dispatched_to_succeeded(
                session,
                attempt.attempt_id,
                m4_execution_id=m4_resp.execution_id,
                completed_at=now,
            )
            self._ingest_step_outputs(
                session,
                inv=inv,
                step=step,
                attempt_id=attempt.attempt_id,
                m4_execution_id=m4_resp.execution_id,
                output_payload=output_payload,
            )
            won = self._repo.transition_step_to_succeeded(
                session,
                step.step_id,
                fencing_token=fencing_token,
                winning_attempt_id=attempt.attempt_id,
                winning_execution_id=m4_resp.execution_id,
                output_payload_json=output_payload,
                completed_at=now,
            )
            if not won:
                raise InvestigationLeaseError(
                    f"Failed fenced transition to SUCCEEDED for step '{step.step_id}'."
                )
            session.commit()
            return "SUCCEEDED"
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def _finalize_investigation(self, investigation_id: str) -> InvestigationDetailResponse:
        now = datetime.now(timezone.utc)
        session = self._session_factory()
        try:
            inv = self._repo.get_investigation(session, investigation_id)
            if inv is None:
                raise InvestigationNotFoundError(
                    f"Investigation '{investigation_id}' not found."
                )
            if InvestigationStatus(inv.status) in TERMINAL_INVESTIGATION_STATUSES:
                return self._build_detail_response(session, inv)

            steps = self._repo.list_steps_for_investigation(session, investigation_id)
            step7 = next((s for s in steps if s.step_order == 7), None)
            if step7 is None or step7.status != StepStatus.SUCCEEDED.value or step7.output_payload_json is None:
                self._repo.transition_investigation_status(
                    session,
                    investigation_id,
                    allowed_from=(
                        InvestigationStatus.RUNNING,
                        InvestigationStatus.AWAITING_RECOVERY,
                    ),
                    target_status=InvestigationStatus.FAILED,
                    now=now,
                    completed_at=now,
                    error_code=(step7.error_code if step7 else None) or "RISK_ASSESSMENT_FAILED",
                    error_message=(
                        (step7.error_message if step7 else None)
                        or "Risk assessment step did not succeed."
                    ),
                )
                session.commit()
                return self._build_detail_response(
                    session, self._repo.get_investigation(session, investigation_id)  # type: ignore[arg-type]
                )

            existing_report = self._repo.get_report_for_investigation(session, investigation_id)
            out = step7.output_payload_json
            is_indeterminate = bool(out["is_indeterminate"])
            target_status = (
                InvestigationStatus.INDETERMINATE
                if is_indeterminate
                else InvestigationStatus.COMPLETED
            )

            if existing_report is None:
                findings = self._repo.list_findings_for_investigation(
                    session, investigation_id
                )
                evidence = self._repo.list_evidence_for_investigation(
                    session, investigation_id
                )
                verified_cnt = sum(
                    1
                    for e in evidence
                    if e.verification_status == EvidenceVerificationStatus.VERIFIED.value
                )
                breakdown = ScoreBreakdownSchema(
                    raw_risk_points=int(out["raw_risk_points"]),
                    capped_category_points=dict(out["capped_category_points"]),
                    category_caps=dict(out["category_caps"]),
                    duplicate_suppressed_points=int(out["duplicate_suppressed_points"]),
                    benign_deduction_points=int(out["benign_deduction_points"]),
                    final_risk_score=int(out["risk_score"]),
                    base_confidence_score=int(out["base_confidence_score"]),
                    confidence_penalties=dict(out["confidence_penalties"]),
                    final_confidence_score=int(out["confidence_score"]),
                    is_indeterminate=is_indeterminate,
                    indeterminate_reasons=list(out["indeterminate_reasons"]),
                    risk_band=RiskBand(out["risk_band"]),
                    recommended_action=RecommendedAction(out["recommended_action"]),
                    interpretation_notice=str(out["interpretation_notice"]),
                )
                report = InvestigationReport(
                    report_id=f"rep-{uuid4().hex[:16]}",
                    investigation_id=investigation_id,
                    risk_score=int(out["risk_score"]),
                    confidence_score=int(out["confidence_score"]),
                    risk_band=str(out["risk_band"]),
                    recommended_action=str(out["recommended_action"]),
                    is_indeterminate=is_indeterminate,
                    indeterminate_reasons_json=list(out["indeterminate_reasons"]),
                    score_breakdown_json=breakdown.model_dump(mode="json"),
                    baseline_coverage_summary_json=dict(out["baseline_coverage_summary"]),
                    finding_count=len(findings),
                    verified_evidence_count=verified_cnt,
                    summary=str(out["summary"]),
                    report_payload_json={
                        "investigation_id": investigation_id,
                        "run_id": inv.run_id,
                        "subject_transaction_id": inv.subject_transaction_id,
                        "subject_sale_id": inv.subject_sale_id,
                        "risk_score": int(out["risk_score"]),
                        "confidence_score": int(out["confidence_score"]),
                        "risk_band": str(out["risk_band"]),
                        "recommended_action": str(out["recommended_action"]),
                        "is_indeterminate": is_indeterminate,
                        "indeterminate_reasons": list(out["indeterminate_reasons"]),
                        "finding_fingerprints": [f.finding_fingerprint for f in findings],
                        "evidence_keys": [e.evidence_key for e in evidence],
                        "interpretation_notice": str(out["interpretation_notice"]),
                    },
                    created_at=now,
                )
                self._repo.add_report(session, report)

            self._repo.transition_investigation_status(
                session,
                investigation_id,
                allowed_from=(
                    InvestigationStatus.RUNNING,
                    InvestigationStatus.AWAITING_RECOVERY,
                ),
                target_status=target_status,
                now=now,
                completed_at=now,
            )
            session.commit()
            return self._build_detail_response(
                session, self._repo.get_investigation(session, investigation_id)  # type: ignore[arg-type]
            )
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def _build_detail_response(
        self, session: Session, inv: Investigation
    ) -> InvestigationDetailResponse:
        steps = self._repo.list_steps_for_investigation(session, inv.investigation_id)
        attempts = self._repo.list_attempts_for_investigation(session, inv.investigation_id)
        recovery_events = self._repo.list_recovery_events_for_investigation(
            session, inv.investigation_id
        )
        evidence = self._repo.list_evidence_for_investigation(session, inv.investigation_id)
        findings = self._repo.list_findings_for_investigation(session, inv.investigation_id)
        links = self._repo.list_finding_links_for_investigation(session, inv.investigation_id)
        report = self._repo.get_report_for_investigation(session, inv.investigation_id)

        return InvestigationDetailResponse(
            investigation=_to_investigation_response(inv),
            steps=[_to_step_response(s) for s in steps],
            attempts=[_to_attempt_response(a) for a in attempts],
            recovery_events=[_to_recovery_response(r) for r in recovery_events],
            evidence=[_to_evidence_response(e) for e in evidence],
            findings=[_to_finding_response(f) for f in findings],
            finding_links=[_to_link_response(lnk) for lnk in links],
            report=_to_report_response(report) if report is not None else None,
        )
