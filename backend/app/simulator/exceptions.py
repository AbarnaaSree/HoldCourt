"""Domain exceptions for the Hold Court synthetic transaction simulator."""


class SimulatorError(Exception):
    """Base exception for all synthetic transaction simulator errors."""


class InvalidSimulationConfigError(SimulatorError):
    """Raised when simulation parameters, ranges, counts, or dates are invalid."""


class SimulationNotFoundError(SimulatorError):
    """Raised when a requested simulation run, scenario, or transaction does not exist."""


class DuplicateSimulationRunError(SimulatorError):
    """Raised when attempting to reuse an already-existing simulation run_id."""


class SimulationIntegrityError(SimulatorError):
    """Raised when entity ownership, pricing, or synthetic invariants are violated."""


class SimulationLedgerError(SimulatorError):
    """Raised when M2 ledger integration fails during simulation persistence."""
