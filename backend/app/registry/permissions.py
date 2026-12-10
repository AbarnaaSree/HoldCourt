"""Trusted internal ExecutionPrincipal and deterministic permission enforcement.

NOTE: ExecutionPrincipal represents a trusted internal/test-only execution context.
Milestone 4 intentionally does not implement user authentication, JWT/session parsing,
or external identity providers.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from app.registry.exceptions import PermissionDeniedError
from app.schemas.registry import Permission


@dataclass(frozen=True, slots=True)
class ExecutionPrincipal:
    """Trusted internal/test-only caller identity and server-held permission set."""

    principal_id: str
    principal_type: str
    permissions: frozenset[Permission]
    issued_by: str = "internal-test-context"

    def __post_init__(self) -> None:
        if not isinstance(self.principal_id, str) or not self.principal_id.strip():
            raise PermissionDeniedError("ExecutionPrincipal.principal_id must be non-empty.")
        if not isinstance(self.principal_type, str) or not self.principal_type.strip():
            raise PermissionDeniedError("ExecutionPrincipal.principal_type must be non-empty.")
        if not isinstance(self.issued_by, str) or not self.issued_by.strip():
            raise PermissionDeniedError("ExecutionPrincipal.issued_by must be non-empty.")
        if not isinstance(self.permissions, frozenset) or not all(
            isinstance(p, Permission) for p in self.permissions
        ):
            raise PermissionDeniedError(
                "ExecutionPrincipal.permissions must be a frozenset of Permission enums."
            )
        object.__setattr__(self, "principal_id", self.principal_id.strip())
        object.__setattr__(self, "principal_type", self.principal_type.strip())
        object.__setattr__(self, "issued_by", self.issued_by.strip())


class CapabilityPermissionService:
    """Deterministic authorization checks against trusted internal ExecutionPrincipals."""

    def __init__(
        self,
        *,
        principal_policy_ceilings: Mapping[str, frozenset[Permission]] | None = None,
        admin_principal_ids: Iterable[str] = (),
    ) -> None:
        self._ceilings = (
            dict(principal_policy_ceilings)
            if principal_policy_ceilings is not None
            else None
        )
        self._admin_principal_ids = frozenset(
            pid.strip() for pid in admin_principal_ids if isinstance(pid, str) and pid.strip()
        )

    def validate_principal(self, principal: object) -> ExecutionPrincipal:
        """Ensure principal is a valid trusted ExecutionPrincipal within policy ceilings."""
        if not isinstance(principal, ExecutionPrincipal):
            raise PermissionDeniedError(
                "Execution requires a trusted ExecutionPrincipal instance."
            )
        if self._ceilings is not None:
            allowed = self._ceilings.get(principal.principal_id)
            if allowed is None:
                raise PermissionDeniedError(
                    f"Principal '{principal.principal_id}' is not registered in policy ceilings."
                )
            excess = principal.permissions - allowed
            if excess:
                excess_names = sorted(p.value for p in excess)
                raise PermissionDeniedError(
                    f"Principal '{principal.principal_id}' exceeds configured policy ceiling: "
                    f"{excess_names}."
                )
        return principal

    def authorize_cancellation(
        self,
        principal: object,
        *,
        owner_principal_id: str,
    ) -> ExecutionPrincipal:
        """Authorize cancellation by either the owning principal or an explicit admin override."""
        validated = self.validate_principal(principal)
        if validated.principal_id == owner_principal_id:
            return validated
        if validated.principal_id in self._admin_principal_ids:
            return validated
        raise PermissionDeniedError(
            f"Principal '{validated.principal_id}' is not authorized to cancel execution "
            f"owned by '{owner_principal_id}'."
        )

    def authorize(
        self,
        principal: object,
        required_permissions: Iterable[Permission | str],
    ) -> frozenset[Permission]:
        """Verify principal possesses every required capability permission."""
        validated = self.validate_principal(principal)
        required_set: set[Permission] = set()
        for raw_perm in required_permissions:
            if isinstance(raw_perm, Permission):
                required_set.add(raw_perm)
            elif isinstance(raw_perm, str):
                try:
                    required_set.add(Permission(raw_perm))
                except ValueError as exc:
                    raise PermissionDeniedError(
                        f"Unknown capability permission '{raw_perm}'."
                    ) from exc
            else:
                raise PermissionDeniedError(
                    f"Unsupported permission entry type: {type(raw_perm).__name__}."
                )

        missing = required_set - validated.permissions
        if missing:
            missing_names = sorted(p.value for p in missing)
            raise PermissionDeniedError(
                f"Principal '{validated.principal_id}' lacks required permissions: "
                f"{missing_names}."
            )
        return validated.permissions
