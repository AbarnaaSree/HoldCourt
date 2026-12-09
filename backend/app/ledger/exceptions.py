"""Domain exceptions for the Hold Court append-only financial ledger."""


class LedgerError(Exception):
    """Base exception for all ledger domain errors."""


class ConfigurationError(LedgerError):
    """Raised when required ledger policy configuration is missing or invalid."""


class InvalidAmountError(LedgerError):
    """Raised when a monetary amount is non-integer, zero, negative, or invalid."""


class InvalidTimestampError(LedgerError):
    """Raised when a timestamp is missing timezone info or violates temporal ordering."""


class SaleNotFoundError(LedgerError):
    """Raised when an operation targets a non-existent sale."""


class DuplicateSaleError(LedgerError):
    """Raised when attempting to record a sale with an already-existing sale_id."""


class IdempotencyConflictError(LedgerError):
    """Raised when an idempotency key is reused with incompatible request parameters."""


class HoldActiveError(LedgerError):
    """Raised when attempting to release funds before the protected hold expires without exception."""


class OverReleaseError(LedgerError):
    """Raised when a release would exceed creator share or available unreleased balance."""


class InvalidRefundError(LedgerError):
    """Raised when a refund exceeds remaining refundable balance or violates reconciliation."""


class ApprovalRequiredError(LedgerError):
    """Raised when an action requires a valid, persisted approval record."""


class EvidenceRequiredError(LedgerError):
    """Raised when an action lacks valid, persisted supporting evidence."""


class PolicyExceptionRequiredError(LedgerError):
    """Raised when an early release lacks an authorized, evidenced policy exception."""


class AppendOnlyViolationError(LedgerError):
    """Raised when code attempts to update or delete immutable ledger records."""
