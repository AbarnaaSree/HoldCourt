"""Deterministic, read-only M4 CapabilityHandler implementations for M5 investigation steps."""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from app.investigation.analyzers import (
    analyze_buyer_velocity,
    analyze_delivery_evidence,
    analyze_entity_relationships,
    analyze_refund_history,
    analyze_transaction_pattern,
    score_investigation_risk,
    summarize_and_verify_evidence,
)
from app.investigation.contracts import (
    INVESTIGATION_CAPABILITY_VERSION,
    BuyerVelocityAnalysisOutput,
    DeliveryEvidenceAnalysisOutput,
    EntityRelationshipAnalysisOutput,
    EvidenceSummarizationInput,
    EvidenceSummarizationOutput,
    RefundHistoryAnalysisOutput,
    RiskAssessmentInput,
    RiskAssessmentOutput,
    TransactionAnalysisInput,
    TransactionPatternAnalysisOutput,
)
from app.registry.handlers import CapabilityHandlerRegistry, ExecutionContext


class _CancelledExecutionError(RuntimeError):
    """Raised when cooperative cancellation is signaled before/during read-only analysis."""


class BuyerVelocityAnalysisHandler:
    handler_key = "m5_buyer_velocity_analysis"
    handler_version = "1.0.0"
    input_model = TransactionAnalysisInput
    output_model = BuyerVelocityAnalysisOutput

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory

    def execute(
        self, validated_input: dict[str, Any], context: ExecutionContext
    ) -> BuyerVelocityAnalysisOutput:
        if context.is_cancelled():
            raise _CancelledExecutionError("Buyer velocity analysis cancelled.")
        req = TransactionAnalysisInput.model_validate(validated_input)
        session = self._session_factory()
        try:
            return analyze_buyer_velocity(
                session,
                run_id=req.run_id,
                transaction_id=req.transaction_id,
                query_limit=req.query_limit,
            )
        finally:
            session.close()


class DeliveryEvidenceAnalysisHandler:
    handler_key = "m5_delivery_evidence_analysis"
    handler_version = "1.0.0"
    input_model = TransactionAnalysisInput
    output_model = DeliveryEvidenceAnalysisOutput

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory

    def execute(
        self, validated_input: dict[str, Any], context: ExecutionContext
    ) -> DeliveryEvidenceAnalysisOutput:
        if context.is_cancelled():
            raise _CancelledExecutionError("Delivery evidence analysis cancelled.")
        req = TransactionAnalysisInput.model_validate(validated_input)
        session = self._session_factory()
        try:
            return analyze_delivery_evidence(
                session,
                run_id=req.run_id,
                transaction_id=req.transaction_id,
                query_limit=req.query_limit,
            )
        finally:
            session.close()


class RefundHistoryAnalysisHandler:
    handler_key = "m5_refund_history_analysis"
    handler_version = "1.0.0"
    input_model = TransactionAnalysisInput
    output_model = RefundHistoryAnalysisOutput

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory

    def execute(
        self, validated_input: dict[str, Any], context: ExecutionContext
    ) -> RefundHistoryAnalysisOutput:
        if context.is_cancelled():
            raise _CancelledExecutionError("Refund history analysis cancelled.")
        req = TransactionAnalysisInput.model_validate(validated_input)
        session = self._session_factory()
        try:
            return analyze_refund_history(
                session,
                run_id=req.run_id,
                transaction_id=req.transaction_id,
                query_limit=req.query_limit,
            )
        finally:
            session.close()


class TransactionPatternAnalysisHandler:
    handler_key = "m5_transaction_pattern_analysis"
    handler_version = "1.0.0"
    input_model = TransactionAnalysisInput
    output_model = TransactionPatternAnalysisOutput

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory

    def execute(
        self, validated_input: dict[str, Any], context: ExecutionContext
    ) -> TransactionPatternAnalysisOutput:
        if context.is_cancelled():
            raise _CancelledExecutionError("Transaction pattern analysis cancelled.")
        req = TransactionAnalysisInput.model_validate(validated_input)
        session = self._session_factory()
        try:
            return analyze_transaction_pattern(
                session,
                run_id=req.run_id,
                transaction_id=req.transaction_id,
                query_limit=req.query_limit,
            )
        finally:
            session.close()


class EntityRelationshipAnalysisHandler:
    handler_key = "m5_entity_relationship_analysis"
    handler_version = "1.0.0"
    input_model = TransactionAnalysisInput
    output_model = EntityRelationshipAnalysisOutput

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory

    def execute(
        self, validated_input: dict[str, Any], context: ExecutionContext
    ) -> EntityRelationshipAnalysisOutput:
        if context.is_cancelled():
            raise _CancelledExecutionError("Entity relationship analysis cancelled.")
        req = TransactionAnalysisInput.model_validate(validated_input)
        session = self._session_factory()
        try:
            return analyze_entity_relationships(
                session,
                run_id=req.run_id,
                transaction_id=req.transaction_id,
                query_limit=req.query_limit,
            )
        finally:
            session.close()


class EvidenceSummarizationHandler:
    handler_key = "m5_evidence_summarization"
    handler_version = "1.0.0"
    input_model = EvidenceSummarizationInput
    output_model = EvidenceSummarizationOutput

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory

    def execute(
        self, validated_input: dict[str, Any], context: ExecutionContext
    ) -> EvidenceSummarizationOutput:
        if context.is_cancelled():
            raise _CancelledExecutionError("Evidence summarization cancelled.")
        req = EvidenceSummarizationInput.model_validate(validated_input)
        session = self._session_factory()
        try:
            return summarize_and_verify_evidence(
                session,
                run_id=req.run_id,
                transaction_id=req.transaction_id,
                query_limit=req.query_limit,
                collected_evidence_refs=req.collected_evidence_refs,
                collected_findings_count=req.collected_findings_count,
            )
        finally:
            session.close()


class RiskAssessmentHandler:
    handler_key = "m5_risk_assessment"
    handler_version = "1.0.0"
    input_model = RiskAssessmentInput
    output_model = RiskAssessmentOutput

    def execute(
        self, validated_input: dict[str, Any], context: ExecutionContext
    ) -> RiskAssessmentOutput:
        if context.is_cancelled():
            raise _CancelledExecutionError("Risk assessment cancelled.")
        req = RiskAssessmentInput.model_validate(validated_input)
        return score_investigation_risk(req)


def register_investigation_handlers(
    handler_registry: CapabilityHandlerRegistry,
    session_factory: sessionmaker[Session],
    *,
    replace: bool = False,
) -> None:
    """Register all 7 deterministic M5 investigation handlers in an M4 CapabilityHandlerRegistry."""
    handlers = {
        "buyer_velocity_analysis": BuyerVelocityAnalysisHandler(session_factory),
        "delivery_evidence_analysis": DeliveryEvidenceAnalysisHandler(session_factory),
        "refund_history_analysis": RefundHistoryAnalysisHandler(session_factory),
        "transaction_pattern_analysis": TransactionPatternAnalysisHandler(session_factory),
        "entity_relationship_analysis": EntityRelationshipAnalysisHandler(session_factory),
        "evidence_summarization": EvidenceSummarizationHandler(session_factory),
        "risk_assessment": RiskAssessmentHandler(),
    }
    for cap_id, handler in handlers.items():
        handler_registry.register(
            cap_id,
            INVESTIGATION_CAPABILITY_VERSION,
            handler,
            replace=replace,
        )
