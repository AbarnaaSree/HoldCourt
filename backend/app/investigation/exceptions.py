"""Domain exceptions for the Hold Court Autonomous Transaction Investigation Engine."""


class InvestigationError(Exception):
    """Base exception for all Milestone 5 investigation domain errors."""


class InvestigationNotFoundError(InvestigationError):
    """Raised when an investigation, step, attempt, or report cannot be found."""


class InvestigationValidationError(InvestigationError):
    """Raised when an investigation request, runtime identity, or payload is invalid."""


class InvestigationConflictError(InvestigationError):
    """Raised on duplicate investigation/step/attempt conflicts."""


class InvestigationIdempotencyConflictError(InvestigationError):
    """Raised when an idempotency key is reused with a different request or input fingerprint."""


class InvestigationStateError(InvestigationError):
    """Raised when an invalid lifecycle transition is attempted."""


class InvestigationImmutabilityError(InvestigationError):
    """Raised when code attempts to mutate or delete protected investigation/attempt/audit records."""


class InvestigationLeaseError(InvestigationError):
    """Raised when a stale or non-owning worker attempts a fenced step mutation or dispatch."""


class EvidenceProvenanceError(InvestigationError):
    """Raised when cited evidence fails run-scoped existence or integrity provenance checks."""
