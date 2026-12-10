"""Controlled in-code capability handler protocol, registry, and safe reference handlers."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel
from sqlalchemy.orm import Session, sessionmaker

from app.ledger.repository import LedgerRepository
from app.registry.exceptions import HandlerRegistrationError
from app.schemas.registry import (
    M3TransactionReferenceInput,
    M3TransactionReferenceOutput,
    parse_semver,
)
from app.simulator.repository import SimulatorRepository


@dataclass(frozen=True, slots=True)
class ExecutionContext:
    """Runtime execution context passed to deterministic, side-effect-free handlers."""

    execution_id: str
    agent_id: str
    agent_version: str
    capability_id: str
    capability_version: str
    correlation_id: str
    principal_id: str
    timeout_seconds: int
    cancel_event: threading.Event
    config_overrides: dict[str, Any]

    def is_cancelled(self) -> bool:
        """Return True if cooperative cancellation or timeout has been signaled."""
        return self.cancel_event.is_set()


@runtime_checkable
class CapabilityHandler(Protocol):
    """Protocol implemented by all deterministic M4 capability handlers."""

    handler_key: str
    handler_version: str
    input_model: type[BaseModel] | None
    output_model: type[BaseModel] | None

    def execute(
        self, validated_input: dict[str, Any], context: ExecutionContext
    ) -> dict[str, Any] | BaseModel:
        """Execute deterministic, side-effect-free capability logic."""


class CapabilityHandlerRegistry:
    """Explicit in-code registry binding (capability_id, version) to handler instances."""

    def __init__(self) -> None:
        self._handlers: dict[tuple[str, str], CapabilityHandler] = {}

    def register(
        self,
        capability_id: str,
        capability_version: str,
        handler: CapabilityHandler,
        *,
        replace: bool = False,
    ) -> None:
        cap_id = capability_id.strip() if isinstance(capability_id, str) else ""
        cap_ver = capability_version.strip() if isinstance(capability_version, str) else ""
        if not cap_id or not cap_ver:
            raise HandlerRegistrationError(
                "capability_id and capability_version must be non-empty strings."
            )
        try:
            parse_semver(cap_ver)
        except ValueError as exc:
            raise HandlerRegistrationError(str(exc)) from exc

        if isinstance(handler, str) or not isinstance(handler, CapabilityHandler):
            raise HandlerRegistrationError(
                "Handler must be an in-code CapabilityHandler instance; dynamic import strings are forbidden."
            )
        if not isinstance(handler.handler_key, str) or not handler.handler_key.strip():
            raise HandlerRegistrationError("Handler must declare a non-empty handler_key.")
        if not isinstance(handler.handler_version, str) or not handler.handler_version.strip():
            raise HandlerRegistrationError("Handler must declare a non-empty handler_version.")
        try:
            parse_semver(handler.handler_version.strip())
        except ValueError as exc:
            raise HandlerRegistrationError(f"Invalid handler_version: {exc}") from exc

        if handler.input_model is not None and not (
            isinstance(handler.input_model, type)
            and issubclass(handler.input_model, BaseModel)
        ):
            raise HandlerRegistrationError("handler.input_model must be a Pydantic BaseModel class.")
        if handler.output_model is not None and not (
            isinstance(handler.output_model, type)
            and issubclass(handler.output_model, BaseModel)
        ):
            raise HandlerRegistrationError("handler.output_model must be a Pydantic BaseModel class.")

        key = (cap_id, cap_ver)
        if key in self._handlers and not replace:
            raise HandlerRegistrationError(
                f"Handler already registered for capability '{cap_id}' version '{cap_ver}'."
            )
        self._handlers[key] = handler

    def get(self, capability_id: str, capability_version: str) -> CapabilityHandler | None:
        return self._handlers.get((capability_id.strip(), capability_version.strip()))

    def has_handler(self, capability_id: str, capability_version: str) -> bool:
        return (capability_id.strip(), capability_version.strip()) in self._handlers


class EchoAnalysisHandler:
    """Safe deterministic M4 demonstration handler that echoes validated metadata."""

    handler_key = "m4_echo_analysis"
    handler_version = "1.0.0"

    def __init__(
        self,
        *,
        input_model: type[BaseModel] | None = None,
        output_model: type[BaseModel] | None = None,
        handler_version: str = "1.0.0",
    ) -> None:
        self.input_model = input_model
        self.output_model = output_model
        self.handler_version = handler_version

    def execute(
        self, validated_input: dict[str, Any], context: ExecutionContext
    ) -> dict[str, Any]:
        if context.is_cancelled():
            return {"cancelled": True}
        return {
            "capability_id": context.capability_id,
            "capability_version": context.capability_version,
            "correlation_id": context.correlation_id,
            "echo": dict(validated_input),
        }


class M3ReferenceInspectorHandler:
    """Read-only handler inspecting M3 synthetic transaction and M2 evidence references."""

    handler_key = "m4_m3_reference_inspector"
    handler_version = "1.0.0"
    input_model = M3TransactionReferenceInput
    output_model = M3TransactionReferenceOutput

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory
        self._sim_repo = SimulatorRepository()
        self._ledger_repo = LedgerRepository()

    def execute(
        self, validated_input: dict[str, Any], context: ExecutionContext
    ) -> M3TransactionReferenceOutput:
        req = M3TransactionReferenceInput.model_validate(validated_input)
        session = self._session_factory()
        try:
            txn = self._sim_repo.get_transaction(session, req.transaction_id)
            if txn is None or txn.run_id != req.run_id:
                raise ValueError(
                    f"Synthetic transaction '{req.transaction_id}' not found in run '{req.run_id}'."
                )
            deliveries = self._sim_repo.list_delivery_events_for_transaction(
                session, txn.transaction_id
            )
            evidence_count = 0
            if txn.ledger_sale_id is not None:
                evidence_rows = self._ledger_repo.list_evidence_for_sale(
                    session, txn.ledger_sale_id
                )
                evidence_count = len(evidence_rows)
            return M3TransactionReferenceOutput(
                run_id=txn.run_id,
                transaction_id=txn.transaction_id,
                transaction_status=txn.status,
                gross_amount_minor_units=txn.gross_amount,
                currency=txn.currency,
                delivery_event_count=len(deliveries),
                evidence_count=evidence_count,
                is_synthetic=bool((txn.metadata_json or {}).get("is_synthetic", True)),
                summary=(
                    f"Inspected synthetic txn {txn.logical_id} in run {txn.run_id}: "
                    f"status={txn.status}, deliveries={len(deliveries)}, evidence={evidence_count}."
                ),
            )
        finally:
            session.close()


class CooperativeSleepHandler:
    """Deterministic test helper handler demonstrating cooperative cancellation on timeout."""

    handler_key = "m4_cooperative_sleep"
    handler_version = "1.0.0"
    input_model = None
    output_model = None

    def __init__(self, sleep_seconds: float, *, output: dict[str, Any] | None = None) -> None:
        self._sleep_seconds = sleep_seconds
        self._output = output or {"completed": True}

    def execute(
        self, validated_input: dict[str, Any], context: ExecutionContext
    ) -> dict[str, Any]:
        deadline = time.monotonic() + self._sleep_seconds
        while time.monotonic() < deadline:
            if context.is_cancelled():
                return {"aborted_on_cancel": True}
            time.sleep(0.02)
        return dict(self._output)
