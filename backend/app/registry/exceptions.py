"""Domain exceptions for the Hold Court Agent Capability Registry."""


class RegistryError(Exception):
    """Base exception for all Agent Capability Registry errors."""


class AgentNotFoundError(RegistryError):
    """Raised when a requested agent does not exist."""


class DuplicateAgentError(RegistryError):
    """Raised when registering an agent with an existing agent_id or name."""


class AgentInactiveError(RegistryError):
    """Raised when attempting execution or association with a DISABLED or DEPRECATED agent."""


class InvalidLifecycleTransitionError(RegistryError):
    """Raised when an agent or execution lifecycle transition is prohibited."""


class CapabilityNotFoundError(RegistryError):
    """Raised when a requested capability or version does not exist."""


class DuplicateCapabilityError(RegistryError):
    """Raised when registering an already-existing (capability_id, version) or (name, version)."""


class CapabilityDisabledError(RegistryError):
    """Raised when invoking a disabled capability version."""


class CapabilityImmutabilityError(RegistryError):
    """Raised when attempting to modify or delete an immutable capability contract."""


class CapabilityAssociationError(RegistryError):
    """Raised when an agent-capability association is missing, disabled, or invalid."""


class InvalidSchemaDefinitionError(RegistryError):
    """Raised when a capability input/output schema violates the safe schema allowlist."""


class PermissionDeniedError(RegistryError):
    """Raised when an ExecutionPrincipal lacks required capability permissions."""


class HandlerRegistrationError(RegistryError):
    """Raised when registering an invalid, duplicate, or unsafe capability handler."""


class HandlerNotRegisteredError(RegistryError):
    """Raised when no compatible in-code handler is bound for a capability version."""


class CapabilityInputValidationError(RegistryError):
    """Raised when input payload fails size/depth limits, schema validation, or Pydantic rules."""


class CapabilityOutputValidationError(RegistryError):
    """Raised when handler output fails schema or Pydantic validation."""

    def __init__(self, message: str, *, execution_id: str | None = None) -> None:
        super().__init__(message)
        self.execution_id = execution_id


class CapabilityExecutionFailedError(RegistryError):
    """Raised when a capability handler fails during execution."""

    def __init__(self, message: str, *, execution_id: str | None = None) -> None:
        super().__init__(message)
        self.execution_id = execution_id


class CapabilityTimeoutError(RegistryError):
    """Raised when a capability execution exceeds its configured timeout."""

    def __init__(self, message: str, *, execution_id: str | None = None) -> None:
        super().__init__(message)
        self.execution_id = execution_id


class ExecutionNotFoundError(RegistryError):
    """Raised when a requested capability execution record does not exist."""


class ExecutionAlreadyTerminalError(RegistryError):
    """Raised when attempting to transition or cancel an already-terminal execution."""


class ExecutionImmutabilityError(RegistryError):
    """Raised when code attempts to mutate snapshot fields, terminal rows, or delete executions."""


class ExecutionPersistenceError(RegistryError):
    """Raised when recording a terminal execution outcome fails at persistence time."""

    def __init__(
        self,
        message: str,
        *,
        execution_id: str | None = None,
        original_error: Exception | None = None,
        persistence_error: str | None = None,
    ) -> None:
        super().__init__(message)
        self.execution_id = execution_id
        self.original_error = original_error
        self.persistence_error = persistence_error


class ExecutionIdempotencyConflictError(RegistryError):
    """Raised when a scoped idempotency_key is reused with mismatched request parameters."""


class ExecutionInProgressError(RegistryError):
    """Raised when a concurrent request hits an in-flight execution for the same idempotency scope."""

    def __init__(self, message: str, *, execution_id: str | None = None) -> None:
        super().__init__(message)
        self.execution_id = execution_id


class ExecutionIdempotencyTerminalError(RegistryError):
    """Raised when retrying a scoped idempotency_key whose prior execution ended non-successfully."""

    def __init__(
        self, message: str, *, execution_id: str | None = None, status: str | None = None
    ) -> None:
        super().__init__(message)
        self.execution_id = execution_id
        self.status = status
