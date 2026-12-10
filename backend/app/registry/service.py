"""Services for Agent Registration, Capability Contracts, and Controlled Execution."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.registry.exceptions import (
    AgentInactiveError,
    AgentNotFoundError,
    CapabilityAssociationError,
    CapabilityDisabledError,
    CapabilityExecutionFailedError,
    CapabilityNotFoundError,
    CapabilityOutputValidationError,
    CapabilityTimeoutError,
    DuplicateAgentError,
    DuplicateCapabilityError,
    ExecutionAlreadyTerminalError,
    ExecutionIdempotencyConflictError,
    ExecutionIdempotencyTerminalError,
    ExecutionInProgressError,
    ExecutionNotFoundError,
    ExecutionPersistenceError,
    HandlerNotRegisteredError,
    InvalidLifecycleTransitionError,
)
from app.registry.handlers import (
    CapabilityHandler,
    CapabilityHandlerRegistry,
    ExecutionContext,
)
from app.registry.models import Agent, AgentCapability, Capability, CapabilityExecution
from app.registry.permissions import CapabilityPermissionService, ExecutionPrincipal
from app.registry.repository import RegistryRepository
from app.registry.validators import (
    CapabilityInputValidator,
    CapabilityOutputValidator,
    SchemaContractValidator,
)
from app.schemas.registry import (
    AgentCapabilityResponse,
    AgentResponse,
    AgentStatus,
    AssociateAgentCapabilityRequest,
    CapabilityExecutionRequest,
    CapabilityExecutionResponse,
    CapabilityResponse,
    ExecutionStatus,
    ExecutionType,
    Permission,
    RegisterAgentRequest,
    RegisterCapabilityRequest,
    UpdateAgentConfigRequest,
    UpdateAgentStatusRequest,
    parse_semver,
)

_WINDOWS_PATH_RE = re.compile(r"[A-Za-z]:\\[^\s\"']+")
_POSIX_PATH_RE = re.compile(r"(?:/[^\s\"'/]+){2,}")
_MAX_SANITIZED_ERROR_LEN = 500
_LOGGER = logging.getLogger(__name__)


def sanitize_error_message(exc: Exception | str) -> str:
    """Produce a bounded, path-free, traceback-free error summary safe for audit storage."""
    if isinstance(exc, Exception):
        raw = f"{type(exc).__name__}: {exc}"
    else:
        raw = str(exc)
    collapsed = " ".join(raw.replace("\r", " ").replace("\n", " ").split())
    stripped = _WINDOWS_PATH_RE.sub("<path>", collapsed)
    stripped = _POSIX_PATH_RE.sub("<path>", stripped)
    if len(stripped) > _MAX_SANITIZED_ERROR_LEN:
        return stripped[: _MAX_SANITIZED_ERROR_LEN - 3] + "..."
    return stripped or "Execution error"


def _compute_fingerprint(payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _to_agent_response(agent: Agent) -> AgentResponse:
    return AgentResponse(
        agent_id=agent.agent_id,
        name=agent.name,
        description=agent.description,
        agent_type=agent.agent_type,
        version=agent.version,
        status=AgentStatus(agent.status),
        registered_at=agent.registered_at,
        updated_at=agent.updated_at,
        config=dict(agent.config_json or {}),
        metadata=dict(agent.metadata_json or {}),
    )


def _to_capability_response(cap: Capability) -> CapabilityResponse:
    return CapabilityResponse(
        capability_id=cap.capability_id,
        version=cap.version,
        name=cap.name,
        description=cap.description,
        input_schema=dict(cap.input_schema_json),
        output_schema=dict(cap.output_schema_json),
        execution_type=ExecutionType(cap.execution_type),
        required_permissions=[Permission(p) for p in (cap.required_permissions_json or [])],
        timeout_seconds=cap.timeout_seconds,
        is_enabled=cap.is_enabled,
        created_at=cap.created_at,
        updated_at=cap.updated_at,
        metadata=dict(cap.metadata_json or {}),
    )


def _to_association_response(assoc: AgentCapability) -> AgentCapabilityResponse:
    return AgentCapabilityResponse(
        agent_id=assoc.agent_id,
        capability_id=assoc.capability_id,
        capability_version=assoc.capability_version,
        is_enabled=assoc.is_enabled,
        disabled_at=assoc.disabled_at,
        config_overrides=dict(assoc.config_overrides_json or {}),
        registered_at=assoc.registered_at,
        updated_at=assoc.updated_at,
    )


def _to_execution_response(record: CapabilityExecution) -> CapabilityExecutionResponse:
    return CapabilityExecutionResponse(
        execution_id=record.execution_id,
        agent_id=record.agent_id,
        agent_version=record.agent_version,
        capability_id=record.capability_id,
        capability_version=record.capability_version,
        handler_key=record.handler_key,
        handler_version=record.handler_version,
        input_payload=dict(record.input_payload_json),
        output_payload=(
            dict(record.output_payload_json)
            if record.output_payload_json is not None
            else None
        ),
        status=ExecutionStatus(record.status),
        started_at=record.started_at,
        completed_at=record.completed_at,
        duration_ms=record.duration_ms,
        error_code=record.error_code,
        error_message=record.error_message,
        correlation_id=record.correlation_id,
        idempotency_key=record.idempotency_key,
        request_fingerprint=record.request_fingerprint,
        caller_principal_id=record.caller_principal_id,
        caller_principal_type=record.caller_principal_type,
        caller_issued_by=record.caller_issued_by,
        granted_permissions=[Permission(p) for p in (record.granted_permissions_json or [])],
        required_permissions=[Permission(p) for p in (record.required_permissions_json or [])],
        created_at=record.created_at,
    )


class AgentRegistryService:
    """Manages agent identities, versions, configuration, and lifecycle transitions."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        *,
        repository: RegistryRepository | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._repo = repository or RegistryRepository()

    def register_agent(self, request: RegisterAgentRequest) -> AgentResponse:
        now = datetime.now(timezone.utc)
        session = self._session_factory()
        try:
            if self._repo.get_agent(session, request.agent_id) is not None:
                raise DuplicateAgentError(
                    f"Agent ID '{request.agent_id}' is already registered."
                )
            if self._repo.get_agent_by_name(session, request.name) is not None:
                raise DuplicateAgentError(
                    f"Agent name '{request.name}' is already registered."
                )
            agent = Agent(
                agent_id=request.agent_id,
                name=request.name,
                description=request.description,
                agent_type=request.agent_type,
                version=request.version,
                status=request.status.value,
                registered_at=now,
                updated_at=now,
                config_json=dict(request.config),
                metadata_json=dict(request.metadata),
            )
            self._repo.add_agent(session, agent)
            session.commit()
            session.refresh(agent)
            return _to_agent_response(agent)
        except IntegrityError as exc:
            session.rollback()
            raise DuplicateAgentError(
                f"Agent '{request.agent_id}' / '{request.name}' conflicts with an existing agent."
            ) from exc
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def get_agent(self, agent_id: str) -> AgentResponse:
        session = self._session_factory()
        try:
            agent = self._repo.get_agent(session, agent_id)
            if agent is None:
                raise AgentNotFoundError(f"Agent '{agent_id}' not found.")
            return _to_agent_response(agent)
        finally:
            session.close()

    def list_agents(
        self,
        *,
        status: AgentStatus | None = None,
        agent_type: str | None = None,
    ) -> list[AgentResponse]:
        session = self._session_factory()
        try:
            return [
                _to_agent_response(a)
                for a in self._repo.list_agents(
                    session, status=status, agent_type=agent_type
                )
            ]
        finally:
            session.close()

    def update_agent_status(
        self, agent_id: str, request: UpdateAgentStatusRequest
    ) -> AgentResponse:
        session = self._session_factory()
        try:
            agent = self._repo.get_agent(session, agent_id)
            if agent is None:
                raise AgentNotFoundError(f"Agent '{agent_id}' not found.")
            current = AgentStatus(agent.status)
            if current == AgentStatus.DEPRECATED and request.status != AgentStatus.DEPRECATED:
                raise InvalidLifecycleTransitionError(
                    f"Deprecated agent '{agent_id}' cannot transition back to '{request.status.value}'."
                )
            agent.status = request.status.value
            agent.updated_at = datetime.now(timezone.utc)
            if request.reason is not None:
                meta = dict(agent.metadata_json or {})
                meta["last_status_reason"] = request.reason
                agent.metadata_json = meta
            session.commit()
            session.refresh(agent)
            return _to_agent_response(agent)
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def disable_agent(self, agent_id: str, *, reason: str | None = None) -> AgentResponse:
        return self.update_agent_status(
            agent_id, UpdateAgentStatusRequest(status=AgentStatus.DISABLED, reason=reason)
        )

    def enable_agent(self, agent_id: str, *, reason: str | None = None) -> AgentResponse:
        return self.update_agent_status(
            agent_id, UpdateAgentStatusRequest(status=AgentStatus.ACTIVE, reason=reason)
        )

    def update_agent_config(
        self, agent_id: str, request: UpdateAgentConfigRequest
    ) -> AgentResponse:
        session = self._session_factory()
        try:
            agent = self._repo.get_agent(session, agent_id)
            if agent is None:
                raise AgentNotFoundError(f"Agent '{agent_id}' not found.")
            if AgentStatus(agent.status) == AgentStatus.DEPRECATED:
                raise InvalidLifecycleTransitionError(
                    f"Cannot update configuration of deprecated agent '{agent_id}'."
                )
            if request.config is not None:
                agent.config_json = dict(request.config)
            if request.metadata is not None:
                agent.metadata_json = dict(request.metadata)
            agent.updated_at = datetime.now(timezone.utc)
            session.commit()
            session.refresh(agent)
            return _to_agent_response(agent)
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()


class CapabilityRegistryService:
    """Manages immutable versioned capabilities, soft-disable associations, and discovery."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        *,
        repository: RegistryRepository | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._repo = repository or RegistryRepository()

    def register_capability(
        self, request: RegisterCapabilityRequest
    ) -> CapabilityResponse:
        SchemaContractValidator.validate_schema(
            request.input_schema, schema_name="input_schema"
        )
        SchemaContractValidator.validate_schema(
            request.output_schema, schema_name="output_schema"
        )
        now = datetime.now(timezone.utc)
        session = self._session_factory()
        try:
            if (
                self._repo.get_capability(session, request.capability_id, request.version)
                is not None
            ):
                raise DuplicateCapabilityError(
                    f"Capability '{request.capability_id}' version '{request.version}' already exists."
                )
            if (
                self._repo.get_capability_by_name_version(
                    session, request.name, request.version
                )
                is not None
            ):
                raise DuplicateCapabilityError(
                    f"Capability name '{request.name}' version '{request.version}' already exists."
                )
            cap = Capability(
                capability_id=request.capability_id,
                version=request.version,
                name=request.name,
                description=request.description,
                input_schema_json=dict(request.input_schema),
                output_schema_json=dict(request.output_schema),
                execution_type=request.execution_type.value,
                required_permissions_json=[p.value for p in request.required_permissions],
                timeout_seconds=request.timeout_seconds,
                is_enabled=request.is_enabled,
                created_at=now,
                updated_at=now,
                metadata_json=dict(request.metadata),
            )
            self._repo.add_capability(session, cap)
            session.commit()
            session.refresh(cap)
            return _to_capability_response(cap)
        except IntegrityError as exc:
            session.rollback()
            raise DuplicateCapabilityError(
                f"Capability '{request.capability_id}' v{request.version} conflicts with an existing contract."
            ) from exc
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def get_capability(self, capability_id: str, version: str) -> CapabilityResponse:
        session = self._session_factory()
        try:
            cap = self._repo.get_capability(session, capability_id, version)
            if cap is None:
                raise CapabilityNotFoundError(
                    f"Capability '{capability_id}' version '{version}' not found."
                )
            return _to_capability_response(cap)
        finally:
            session.close()

    def list_capabilities(
        self, *, capability_id: str | None = None, only_enabled: bool = False
    ) -> list[CapabilityResponse]:
        session = self._session_factory()
        try:
            caps = self._repo.list_capabilities(
                session, capability_id=capability_id, only_enabled=only_enabled
            )
            return [_to_capability_response(c) for c in caps]
        finally:
            session.close()

    def enable_capability(
        self, capability_id: str, version: str
    ) -> CapabilityResponse:
        return self._set_capability_enabled(capability_id, version, enabled=True)

    def disable_capability(
        self, capability_id: str, version: str
    ) -> CapabilityResponse:
        return self._set_capability_enabled(capability_id, version, enabled=False)

    def _set_capability_enabled(
        self, capability_id: str, version: str, *, enabled: bool
    ) -> CapabilityResponse:
        session = self._session_factory()
        try:
            cap = self._repo.get_capability(session, capability_id, version)
            if cap is None:
                raise CapabilityNotFoundError(
                    f"Capability '{capability_id}' version '{version}' not found."
                )
            cap.is_enabled = enabled
            cap.updated_at = datetime.now(timezone.utc)
            session.commit()
            session.refresh(cap)
            return _to_capability_response(cap)
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def associate_agent_capability(
        self, request: AssociateAgentCapabilityRequest
    ) -> AgentCapabilityResponse:
        now = datetime.now(timezone.utc)
        session = self._session_factory()
        try:
            agent = self._repo.get_agent(session, request.agent_id)
            if agent is None:
                raise AgentNotFoundError(f"Agent '{request.agent_id}' not found.")
            if AgentStatus(agent.status) == AgentStatus.DEPRECATED:
                raise AgentInactiveError(
                    f"Cannot associate capability with deprecated agent '{request.agent_id}'."
                )
            cap = self._repo.get_capability(
                session, request.capability_id, request.capability_version
            )
            if cap is None:
                raise CapabilityNotFoundError(
                    f"Capability '{request.capability_id}' version '{request.capability_version}' not found."
                )
            existing = self._repo.get_association(
                session,
                request.agent_id,
                request.capability_id,
                request.capability_version,
            )
            if existing is not None:
                raise CapabilityAssociationError(
                    f"Agent '{request.agent_id}' is already associated with "
                    f"'{request.capability_id}' v{request.capability_version}."
                )
            assoc = AgentCapability(
                agent_id=request.agent_id,
                capability_id=request.capability_id,
                capability_version=request.capability_version,
                is_enabled=request.is_enabled,
                disabled_at=None if request.is_enabled else now,
                config_overrides_json=dict(request.config_overrides),
                registered_at=now,
                updated_at=now,
            )
            self._repo.add_association(session, assoc)
            session.commit()
            session.refresh(assoc)
            return _to_association_response(assoc)
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def disable_agent_capability(
        self, agent_id: str, capability_id: str, capability_version: str
    ) -> AgentCapabilityResponse:
        return self._set_association_enabled(
            agent_id, capability_id, capability_version, enabled=False
        )

    def enable_agent_capability(
        self, agent_id: str, capability_id: str, capability_version: str
    ) -> AgentCapabilityResponse:
        return self._set_association_enabled(
            agent_id, capability_id, capability_version, enabled=True
        )

    def _set_association_enabled(
        self,
        agent_id: str,
        capability_id: str,
        capability_version: str,
        *,
        enabled: bool,
    ) -> AgentCapabilityResponse:
        now = datetime.now(timezone.utc)
        session = self._session_factory()
        try:
            assoc = self._repo.get_association(
                session, agent_id, capability_id, capability_version
            )
            if assoc is None:
                raise CapabilityAssociationError(
                    f"Association ({agent_id}, {capability_id}, v{capability_version}) not found."
                )
            assoc.is_enabled = enabled
            assoc.disabled_at = None if enabled else now
            assoc.updated_at = now
            session.commit()
            session.refresh(assoc)
            return _to_association_response(assoc)
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def list_agent_capabilities(self, agent_id: str) -> list[AgentCapabilityResponse]:
        session = self._session_factory()
        try:
            if self._repo.get_agent(session, agent_id) is None:
                raise AgentNotFoundError(f"Agent '{agent_id}' not found.")
            assocs = self._repo.list_associations_for_agent(session, agent_id)
            return [_to_association_response(a) for a in assocs]
        finally:
            session.close()

    def discover_agents_for_capability(
        self,
        capability_id: str,
        *,
        capability_version: str | None = None,
        only_active: bool = True,
    ) -> list[AgentResponse]:
        session = self._session_factory()
        try:
            if capability_version is not None:
                cap = self._repo.get_capability(session, capability_id, capability_version)
                if cap is None:
                    raise CapabilityNotFoundError(
                        f"Capability '{capability_id}' version '{capability_version}' not found."
                    )
                if only_active and not cap.is_enabled:
                    return []
            else:
                caps = self._repo.list_capabilities(
                    session, capability_id=capability_id, only_enabled=only_active
                )
                if not caps:
                    all_caps = self._repo.list_capabilities(
                        session, capability_id=capability_id, only_enabled=False
                    )
                    if not all_caps:
                        raise CapabilityNotFoundError(
                            f"Capability '{capability_id}' not found."
                        )
                    return []

            assocs = self._repo.list_associations_for_capability(
                session,
                capability_id,
                capability_version=capability_version,
                only_enabled=only_active,
            )
            seen_ids: set[str] = set()
            result: list[AgentResponse] = []
            for assoc in assocs:
                if assoc.agent_id in seen_ids:
                    continue
                if only_active:
                    cap_row = self._repo.get_capability(
                        session, assoc.capability_id, assoc.capability_version
                    )
                    if cap_row is None or not cap_row.is_enabled:
                        continue
                agent = self._repo.get_agent(session, assoc.agent_id)
                if agent is None:
                    continue
                if only_active and AgentStatus(agent.status) != AgentStatus.ACTIVE:
                    continue
                seen_ids.add(agent.agent_id)
                result.append(_to_agent_response(agent))
            return result
        finally:
            session.close()


class CapabilityExecutionService:
    """Controlled 10-step capability execution engine with immutable audit snapshots."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        handler_registry: CapabilityHandlerRegistry,
        *,
        permission_service: CapabilityPermissionService | None = None,
        input_validator: CapabilityInputValidator | None = None,
        output_validator: CapabilityOutputValidator | None = None,
        repository: RegistryRepository | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._handlers = handler_registry
        self._permissions = permission_service or CapabilityPermissionService()
        self._input_validator = input_validator or CapabilityInputValidator()
        self._output_validator = output_validator or CapabilityOutputValidator()
        self._repo = repository or RegistryRepository()
        self._cancel_lock = threading.Lock()
        self._active_cancel_events: dict[str, threading.Event] = {}

    def execute(
        self,
        request: CapabilityExecutionRequest,
        *,
        principal: ExecutionPrincipal,
    ) -> CapabilityExecutionResponse:
        """Resolve, authorize, validate, invoke with cooperative timeout, and audit."""
        validated_principal = self._permissions.validate_principal(principal)

        (
            agent,
            capability,
            association,
            handler,
        ) = self._resolve_execution_targets(
            agent_id=request.agent_id,
            capability_id=request.capability_id,
            requested_version=request.capability_version,
        )

        granted_perms = self._permissions.authorize(
            validated_principal, capability.required_permissions_json
        )

        validated_input = self._input_validator.validate(
            request.input_payload,
            input_schema=capability.input_schema_json,
            input_model=handler.input_model,
        )

        fingerprint = _compute_fingerprint(
            {
                "caller_principal_id": validated_principal.principal_id,
                "caller_principal_type": validated_principal.principal_type,
                "caller_issued_by": validated_principal.issued_by,
                "agent_id": agent.agent_id,
                "agent_version": agent.version,
                "capability_id": capability.capability_id,
                "capability_version": capability.version,
                "handler_key": handler.handler_key,
                "handler_version": handler.handler_version,
                "input_payload": validated_input,
            }
        )

        if request.idempotency_key is not None:
            replayed = self._handle_existing_idempotency(
                caller_principal_id=validated_principal.principal_id,
                agent_id=agent.agent_id,
                capability_id=capability.capability_id,
                capability_version=capability.version,
                idempotency_key=request.idempotency_key,
                expected_fingerprint=fingerprint,
            )
            if replayed is not None:
                return replayed

        execution_id = f"exec-{uuid4().hex[:16]}"
        correlation_id = request.correlation_id or f"corr-{uuid4().hex[:12]}"
        created_at = datetime.now(timezone.utc)

        inserted_row = self._insert_pending_execution(
            execution_id=execution_id,
            agent=agent,
            capability=capability,
            handler=handler,
            validated_input=validated_input,
            correlation_id=correlation_id,
            idempotency_key=request.idempotency_key,
            fingerprint=fingerprint,
            principal=validated_principal,
            granted_perms=granted_perms,
            created_at=created_at,
        )
        if inserted_row is not None:
            return inserted_row

        # Transition PENDING -> RUNNING atomically
        started_at = datetime.now(timezone.utc)
        started_monotonic = time.monotonic()
        session = self._session_factory()
        try:
            moved = self._repo.transition_pending_to_running(
                session, execution_id, started_at=started_at
            )
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

        if not moved:
            current = self.get_execution(execution_id)
            raise ExecutionAlreadyTerminalError(
                f"Execution '{execution_id}' reached '{current.status.value}' before starting."
            )

        cancel_event = threading.Event()
        with self._cancel_lock:
            self._active_cancel_events[execution_id] = cancel_event

        context = ExecutionContext(
            execution_id=execution_id,
            agent_id=agent.agent_id,
            agent_version=agent.version,
            capability_id=capability.capability_id,
            capability_version=capability.version,
            correlation_id=correlation_id,
            principal_id=validated_principal.principal_id,
            timeout_seconds=capability.timeout_seconds,
            cancel_event=cancel_event,
            config_overrides=dict(association.config_overrides_json or {}),
        )

        executor = ThreadPoolExecutor(max_workers=1)
        future = executor.submit(handler.execute, dict(validated_input), context)
        try:
            raw_output = future.result(timeout=capability.timeout_seconds)
        except FuturesTimeoutError as exc:
            cancel_event.set()
            executor.shutdown(wait=False, cancel_futures=True)
            with self._cancel_lock:
                self._active_cancel_events.pop(execution_id, None)
            duration_ms = max(0, int((time.monotonic() - started_monotonic) * 1000))
            msg = f"Execution exceeded timeout of {capability.timeout_seconds}s."
            recorded_status = self._record_running_failure(
                execution_id,
                target_status=ExecutionStatus.TIMED_OUT,
                error_code="EXECUTION_TIMEOUT",
                error_message=msg,
                duration_ms=duration_ms,
                original_error=exc,
            )
            if recorded_status != ExecutionStatus.TIMED_OUT:
                raise ExecutionAlreadyTerminalError(
                    f"Execution '{execution_id}' transitioned to '{recorded_status.value}' concurrently; "
                    "timeout status was not recorded."
                ) from exc
            raise CapabilityTimeoutError(msg, execution_id=execution_id) from exc
        except Exception as exc:
            cancel_event.set()
            executor.shutdown(wait=False, cancel_futures=True)
            with self._cancel_lock:
                self._active_cancel_events.pop(execution_id, None)
            duration_ms = max(0, int((time.monotonic() - started_monotonic) * 1000))
            msg = sanitize_error_message(exc)
            recorded_status = self._record_running_failure(
                execution_id,
                target_status=ExecutionStatus.FAILED,
                error_code="HANDLER_EXCEPTION",
                error_message=msg,
                duration_ms=duration_ms,
                original_error=exc,
            )
            if recorded_status != ExecutionStatus.FAILED:
                raise ExecutionAlreadyTerminalError(
                    f"Execution '{execution_id}' transitioned to '{recorded_status.value}' concurrently; "
                    "handler failure status was not recorded."
                ) from exc
            raise CapabilityExecutionFailedError(msg, execution_id=execution_id) from exc

        executor.shutdown(wait=False, cancel_futures=False)
        with self._cancel_lock:
            self._active_cancel_events.pop(execution_id, None)

        if cancel_event.is_set():
            duration_ms = max(0, int((time.monotonic() - started_monotonic) * 1000))
            self._record_running_failure(
                execution_id,
                target_status=ExecutionStatus.CANCELLED,
                error_code="CANCELLED_BY_CALLER",
                error_message="Execution was cancelled before completion.",
                duration_ms=duration_ms,
            )
            raise ExecutionAlreadyTerminalError(
                f"Execution '{execution_id}' was cancelled before completion."
            )

        try:
            validated_output = self._output_validator.validate(
                raw_output,
                output_schema=capability.output_schema_json,
                output_model=handler.output_model,
                execution_id=execution_id,
            )
        except CapabilityOutputValidationError as exc:
            duration_ms = max(0, int((time.monotonic() - started_monotonic) * 1000))
            msg = sanitize_error_message(exc)
            recorded_status = self._record_running_failure(
                execution_id,
                target_status=ExecutionStatus.FAILED,
                error_code="INVALID_OUTPUT",
                error_message=msg,
                duration_ms=duration_ms,
                original_error=exc,
            )
            if recorded_status != ExecutionStatus.FAILED:
                raise ExecutionAlreadyTerminalError(
                    f"Execution '{execution_id}' transitioned to '{recorded_status.value}' concurrently; "
                    "output validation failure was not recorded."
                ) from exc
            raise CapabilityOutputValidationError(msg, execution_id=execution_id) from exc

        completed_at = datetime.now(timezone.utc)
        duration_ms = max(0, int((time.monotonic() - started_monotonic) * 1000))

        session = self._session_factory()
        try:
            won = self._repo.transition_running_to_succeeded(
                session,
                execution_id,
                output_payload_json=validated_output,
                completed_at=completed_at,
                duration_ms=duration_ms,
            )
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

        if not won:
            current = self.get_execution(execution_id)
            raise ExecutionAlreadyTerminalError(
                f"Execution '{execution_id}' transitioned to '{current.status.value}' concurrently; "
                "completion result was discarded."
            )

        return self.get_execution(execution_id)

    def cancel_execution(
        self,
        execution_id: str,
        *,
        principal: ExecutionPrincipal,
        reason: str = "Cancelled by caller",
    ) -> CapabilityExecutionResponse:
        """Authorize caller, atomically cancel PENDING/RUNNING execution, and signal cancel_event."""
        validated_principal = self._permissions.validate_principal(principal)
        sanitized_reason = sanitize_error_message(reason)
        now = datetime.now(timezone.utc)

        session = self._session_factory()
        try:
            record = self._repo.get_execution(session, execution_id)
            if record is None:
                raise ExecutionNotFoundError(f"Execution '{execution_id}' not found.")

            self._permissions.authorize_cancellation(
                validated_principal, owner_principal_id=record.caller_principal_id
            )

            current_status = ExecutionStatus(record.status)
            if current_status == ExecutionStatus.PENDING:
                won = self._repo.transition_pending_to_cancelled(
                    session,
                    execution_id,
                    completed_at=now,
                    duration_ms=0,
                    error_code="CANCELLED_BY_CALLER",
                    error_message=sanitized_reason,
                )
            elif current_status == ExecutionStatus.RUNNING:
                started = record.started_at or record.created_at
                duration_ms = max(0, int((now - started).total_seconds() * 1000))
                won = self._repo.transition_running_to_terminal_failure(
                    session,
                    execution_id,
                    target_status=ExecutionStatus.CANCELLED,
                    error_code="CANCELLED_BY_CALLER",
                    error_message=sanitized_reason,
                    completed_at=now,
                    duration_ms=duration_ms,
                )
            else:
                raise ExecutionAlreadyTerminalError(
                    f"Execution '{execution_id}' is already terminal ({current_status.value})."
                )
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

        if not won:
            fresh = self.get_execution(execution_id)
            raise ExecutionAlreadyTerminalError(
                f"Execution '{execution_id}' reached terminal status '{fresh.status.value}' concurrently."
            )

        with self._cancel_lock:
            ev = self._active_cancel_events.get(execution_id)
            if ev is not None:
                ev.set()

        return self.get_execution(execution_id)

    def get_execution(self, execution_id: str) -> CapabilityExecutionResponse:
        session = self._session_factory()
        try:
            record = self._repo.get_execution(session, execution_id)
            if record is None:
                raise ExecutionNotFoundError(f"Execution '{execution_id}' not found.")
            return _to_execution_response(record)
        finally:
            session.close()

    def list_executions(
        self,
        *,
        agent_id: str | None = None,
        capability_id: str | None = None,
        status: ExecutionStatus | None = None,
        correlation_id: str | None = None,
    ) -> list[CapabilityExecutionResponse]:
        session = self._session_factory()
        try:
            records = self._repo.list_executions(
                session,
                agent_id=agent_id,
                capability_id=capability_id,
                status=status,
                correlation_id=correlation_id,
            )
            return [_to_execution_response(r) for r in records]
        finally:
            session.close()

    def _resolve_execution_targets(
        self,
        *,
        agent_id: str,
        capability_id: str,
        requested_version: str | None,
    ) -> tuple[Agent, Capability, AgentCapability, CapabilityHandler]:
        session = self._session_factory()
        try:
            agent = self._repo.get_agent(session, agent_id)
            if agent is None:
                raise AgentNotFoundError(f"Agent '{agent_id}' not found.")
            if AgentStatus(agent.status) != AgentStatus.ACTIVE:
                raise AgentInactiveError(
                    f"Agent '{agent_id}' has status '{agent.status}' and cannot execute capabilities."
                )

            if requested_version is not None:
                cap = self._repo.get_capability(session, capability_id, requested_version)
                if cap is None:
                    raise CapabilityNotFoundError(
                        f"Capability '{capability_id}' version '{requested_version}' not found."
                    )
                if not cap.is_enabled:
                    raise CapabilityDisabledError(
                        f"Capability '{capability_id}' version '{requested_version}' is disabled."
                    )
                assoc = self._repo.get_association(
                    session, agent_id, capability_id, requested_version
                )
                if assoc is None or not assoc.is_enabled:
                    raise CapabilityAssociationError(
                        f"Agent '{agent_id}' does not have an enabled association for "
                        f"'{capability_id}' v{requested_version}."
                    )
                handler = self._handlers.get(capability_id, requested_version)
                if handler is None:
                    raise HandlerNotRegisteredError(
                        f"No in-code handler registered for '{capability_id}' v{requested_version}."
                    )
                return agent, cap, assoc, handler

            # Omitted capability_version: select highest semver that is simultaneously
            # enabled, enabled-associated with agent, and has a registered handler.
            all_versions = self._repo.list_capabilities(
                session, capability_id=capability_id, only_enabled=False
            )
            if not all_versions:
                raise CapabilityNotFoundError(
                    f"Capability '{capability_id}' not found."
                )

            enabled_versions = [c for c in all_versions if c.is_enabled]
            if not enabled_versions:
                raise CapabilityDisabledError(
                    f"All registered versions of capability '{capability_id}' are disabled."
                )

            associated_candidates: list[tuple[Capability, AgentCapability]] = []
            for cap in enabled_versions:
                assoc = self._repo.get_association(
                    session, agent_id, capability_id, cap.version
                )
                if assoc is not None and assoc.is_enabled:
                    associated_candidates.append((cap, assoc))
            if not associated_candidates:
                raise CapabilityAssociationError(
                    f"Agent '{agent_id}' has no enabled association for any enabled version of '{capability_id}'."
                )

            compatible_candidates: list[
                tuple[tuple[int, int, int], Capability, AgentCapability, CapabilityHandler]
            ] = []
            for cap, assoc in associated_candidates:
                handler = self._handlers.get(capability_id, cap.version)
                if handler is not None:
                    compatible_candidates.append(
                        (parse_semver(cap.version), cap, assoc, handler)
                    )
            if not compatible_candidates:
                raise HandlerNotRegisteredError(
                    f"No in-code handler is registered for any enabled/associated version of '{capability_id}'."
                )

            compatible_candidates.sort(key=lambda item: item[0], reverse=True)
            _, best_cap, best_assoc, best_handler = compatible_candidates[0]
            return agent, best_cap, best_assoc, best_handler
        finally:
            session.close()

    def _handle_existing_idempotency(
        self,
        *,
        caller_principal_id: str,
        agent_id: str,
        capability_id: str,
        capability_version: str,
        idempotency_key: str,
        expected_fingerprint: str,
    ) -> CapabilityExecutionResponse | None:
        session = self._session_factory()
        try:
            existing = self._repo.get_execution_by_idempotency_scope(
                session,
                caller_principal_id=caller_principal_id,
                agent_id=agent_id,
                capability_id=capability_id,
                capability_version=capability_version,
                idempotency_key=idempotency_key,
            )
            if existing is None:
                return None
            return self._resolve_idempotency_match(existing, expected_fingerprint)
        finally:
            session.close()

    def _resolve_idempotency_match(
        self, existing: CapabilityExecution, expected_fingerprint: str
    ) -> CapabilityExecutionResponse:
        if existing.request_fingerprint != expected_fingerprint:
            raise ExecutionIdempotencyConflictError(
                f"Scoped idempotency_key '{existing.idempotency_key}' was already used "
                "with different execution parameters."
            )
        status = ExecutionStatus(existing.status)
        if status in (ExecutionStatus.PENDING, ExecutionStatus.RUNNING):
            raise ExecutionInProgressError(
                f"Execution '{existing.execution_id}' for this idempotency scope is currently {status.value}.",
                execution_id=existing.execution_id,
            )
        if status == ExecutionStatus.SUCCEEDED:
            return _to_execution_response(existing)
        raise ExecutionIdempotencyTerminalError(
            f"Prior execution '{existing.execution_id}' for this idempotency scope ended in {status.value}; "
            "use a new idempotency_key to retry.",
            execution_id=existing.execution_id,
            status=status.value,
        )

    def _insert_pending_execution(
        self,
        *,
        execution_id: str,
        agent: Agent,
        capability: Capability,
        handler: CapabilityHandler,
        validated_input: dict[str, Any],
        correlation_id: str,
        idempotency_key: str | None,
        fingerprint: str,
        principal: ExecutionPrincipal,
        granted_perms: frozenset[Permission],
        created_at: datetime,
    ) -> CapabilityExecutionResponse | None:
        session = self._session_factory()
        try:
            record = CapabilityExecution(
                execution_id=execution_id,
                agent_id=agent.agent_id,
                agent_version=agent.version,
                capability_id=capability.capability_id,
                capability_version=capability.version,
                handler_key=handler.handler_key,
                handler_version=handler.handler_version,
                input_payload_json=dict(validated_input),
                output_payload_json=None,
                status=ExecutionStatus.PENDING.value,
                started_at=None,
                completed_at=None,
                duration_ms=None,
                error_code=None,
                error_message=None,
                correlation_id=correlation_id,
                idempotency_key=idempotency_key,
                request_fingerprint=fingerprint,
                caller_principal_id=principal.principal_id,
                caller_principal_type=principal.principal_type,
                caller_issued_by=principal.issued_by,
                granted_permissions_json=sorted(p.value for p in granted_perms),
                required_permissions_json=sorted(
                    str(p) for p in (capability.required_permissions_json or [])
                ),
                created_at=created_at,
            )
            self._repo.add_execution(session, record)
            session.commit()
            return None
        except IntegrityError:
            session.rollback()
            if idempotency_key is not None:
                replayed = self._handle_existing_idempotency(
                    caller_principal_id=principal.principal_id,
                    agent_id=agent.agent_id,
                    capability_id=capability.capability_id,
                    capability_version=capability.version,
                    idempotency_key=idempotency_key,
                    expected_fingerprint=fingerprint,
                )
                if replayed is not None:
                    return replayed
            raise
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def _record_running_failure(
        self,
        execution_id: str,
        *,
        target_status: ExecutionStatus,
        error_code: str,
        error_message: str,
        duration_ms: int,
        original_error: Exception | None = None,
    ) -> ExecutionStatus:
        completed_at = datetime.now(timezone.utc)
        sanitized_msg = sanitize_error_message(error_message)
        session = self._session_factory()
        try:
            won = self._repo.transition_running_to_terminal_failure(
                session,
                execution_id,
                target_status=target_status,
                error_code=error_code,
                error_message=sanitized_msg,
                completed_at=completed_at,
                duration_ms=duration_ms,
            )
            session.commit()
            if won:
                return target_status
            existing = self._repo.get_execution(session, execution_id)
            if existing is not None:
                return ExecutionStatus(existing.status)
            raise ExecutionPersistenceError(
                f"Execution '{execution_id}' was not found while recording '{target_status.value}' "
                f"({error_code}: {sanitized_msg}).",
                execution_id=execution_id,
                original_error=original_error,
                persistence_error="Execution row missing during failure transition.",
            )
        except ExecutionPersistenceError:
            session.rollback()
            raise
        except Exception as db_exc:
            session.rollback()
            sanitized_db = sanitize_error_message(db_exc)
            _LOGGER.error(
                "Failed to persist terminal failure for execution %s (%s): %s",
                execution_id,
                error_code,
                sanitized_db,
            )
            raise ExecutionPersistenceError(
                f"Failed to persist terminal status '{target_status.value}' for execution "
                f"'{execution_id}' after {error_code} ({sanitized_msg}); database error: {sanitized_db}",
                execution_id=execution_id,
                original_error=original_error,
                persistence_error=sanitized_db,
            ) from (original_error or db_exc)
        finally:
            session.close()
