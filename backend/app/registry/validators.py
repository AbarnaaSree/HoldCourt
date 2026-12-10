"""Allowlist-based schema contract, payload bounds, and Pydantic v2 validators."""

from __future__ import annotations

import json
import math
import re
from datetime import date, datetime, time
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ValidationError

from app.registry.exceptions import (
    CapabilityInputValidationError,
    CapabilityOutputValidationError,
    InvalidSchemaDefinitionError,
)

MAX_PAYLOAD_BYTES = 65_536
MAX_PAYLOAD_DEPTH = 16
MAX_COLLECTION_ITEMS = 1_000

_ALLOWED_SCHEMA_KEYWORDS = frozenset(
    {
        "type",
        "properties",
        "required",
        "additionalProperties",
        "items",
        "enum",
        "minLength",
        "maxLength",
        "minimum",
        "maximum",
        "minItems",
        "maxItems",
        "description",
        "title",
        "default",
        "format",
        "anyOf",
    }
)

_ALLOWED_JSON_TYPES = frozenset(
    {"string", "integer", "number", "boolean", "array", "object", "null"}
)

_ALLOWED_STRING_FORMATS = frozenset(
    {"date-time", "date", "time", "uuid", "email", "uri"}
)

_SIMPLE_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_SIMPLE_URI_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://\S+$")


def _is_non_negative_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _is_finite_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _format_pydantic_errors(exc: ValidationError) -> str:
    """Summarize Pydantic field locations and error categories without raw payload values."""
    parts: list[str] = []
    for err in exc.errors(include_url=False, include_context=False, include_input=False):
        loc = ".".join(str(item) for item in err.get("loc", ())) or "<root>"
        err_type = str(err.get("type", "validation_error"))
        parts.append(f"{loc} ({err_type})")
    return "; ".join(parts) or "validation_error"


def _measure_payload(value: Any, *, depth: int = 0) -> None:
    if depth > MAX_PAYLOAD_DEPTH:
        raise ValueError(f"Payload nesting depth exceeds maximum ({MAX_PAYLOAD_DEPTH}).")
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        raise ValueError("Non-finite float values (NaN/Infinity) are not permitted.")
    if isinstance(value, dict):
        if len(value) > MAX_COLLECTION_ITEMS:
            raise ValueError(
                f"Object key count exceeds maximum ({MAX_COLLECTION_ITEMS})."
            )
        for k, v in value.items():
            if not isinstance(k, str):
                raise ValueError("All JSON object keys must be strings.")
            _measure_payload(v, depth=depth + 1)
    elif isinstance(value, list):
        if len(value) > MAX_COLLECTION_ITEMS:
            raise ValueError(
                f"Array length exceeds maximum ({MAX_COLLECTION_ITEMS})."
            )
        for item in value:
            _measure_payload(item, depth=depth + 1)
    elif value is not None and not isinstance(value, (str, int, float, bool)):
        raise ValueError(
            f"Unsupported non-JSON value type '{type(value).__name__}' in payload."
        )


def validate_payload_bounds(payload: Any) -> dict[str, Any]:
    """Validate payload is a JSON-serializable object within size, depth, and item bounds."""
    if not isinstance(payload, dict):
        raise ValueError("Payload must be a JSON object (dict).")
    _measure_payload(payload, depth=0)
    try:
        encoded = json.dumps(payload, allow_nan=False, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Payload is not valid strict JSON: {type(exc).__name__}") from exc
    if len(encoded) > MAX_PAYLOAD_BYTES:
        raise ValueError(
            f"Serialized payload size ({len(encoded)} bytes) exceeds limit ({MAX_PAYLOAD_BYTES} bytes)."
        )
    return payload


class SchemaContractValidator:
    """Validates capability JSON Schema contracts against an explicit keyword allowlist."""

    @classmethod
    def validate_schema(cls, schema: Any, *, schema_name: str = "schema") -> dict[str, Any]:
        if not isinstance(schema, dict):
            raise InvalidSchemaDefinitionError(f"{schema_name} must be a JSON object.")
        if schema.get("type") != "object":
            raise InvalidSchemaDefinitionError(
                f"{schema_name} root must declare '\"type\": \"object\"'."
            )
        if not isinstance(schema.get("properties"), dict):
            raise InvalidSchemaDefinitionError(
                f"{schema_name} root must declare a 'properties' object."
            )
        cls._validate_node(schema, path=schema_name, depth=0, enclosing_props=None)
        return schema

    @classmethod
    def _validate_node(
        cls,
        node: dict[str, Any],
        *,
        path: str,
        depth: int,
        enclosing_props: dict[str, Any] | None,
    ) -> None:
        if depth > MAX_PAYLOAD_DEPTH:
            raise InvalidSchemaDefinitionError(
                f"Schema '{path}' exceeds maximum depth ({MAX_PAYLOAD_DEPTH})."
            )
        unknown = set(node.keys()) - _ALLOWED_SCHEMA_KEYWORDS
        if unknown:
            raise InvalidSchemaDefinitionError(
                f"Schema '{path}' contains unsupported keywords: {sorted(unknown)}."
            )

        schema_type = node.get("type")
        if "type" in node and schema_type not in _ALLOWED_JSON_TYPES:
            raise InvalidSchemaDefinitionError(
                f"Schema '{path}' has unsupported type '{schema_type}'."
            )

        for meta_key in ("title", "description"):
            if meta_key in node and not isinstance(node[meta_key], str):
                raise InvalidSchemaDefinitionError(
                    f"Schema '{path}.{meta_key}' must be a string."
                )

        # String constraints
        if "minLength" in node or "maxLength" in node:
            if schema_type is not None and schema_type != "string":
                raise InvalidSchemaDefinitionError(
                    f"Schema '{path}' declares string length bounds for non-string type '{schema_type}'."
                )
            if "minLength" in node and not _is_non_negative_int(node["minLength"]):
                raise InvalidSchemaDefinitionError(
                    f"Schema '{path}.minLength' must be a non-negative integer (not bool)."
                )
            if "maxLength" in node and not _is_non_negative_int(node["maxLength"]):
                raise InvalidSchemaDefinitionError(
                    f"Schema '{path}.maxLength' must be a non-negative integer (not bool)."
                )
            if (
                "minLength" in node
                and "maxLength" in node
                and node["minLength"] > node["maxLength"]
            ):
                raise InvalidSchemaDefinitionError(
                    f"Schema '{path}' has minLength > maxLength."
                )

        if "format" in node:
            fmt = node["format"]
            if schema_type is not None and schema_type != "string":
                raise InvalidSchemaDefinitionError(
                    f"Schema '{path}.format' is only permitted on 'string' schemas."
                )
            if not isinstance(fmt, str) or fmt not in _ALLOWED_STRING_FORMATS:
                raise InvalidSchemaDefinitionError(
                    f"Schema '{path}.format' '{fmt}' is unsupported; allowed: {sorted(_ALLOWED_STRING_FORMATS)}."
                )

        # Numeric constraints
        if "minimum" in node or "maximum" in node:
            if schema_type is not None and schema_type not in ("integer", "number"):
                raise InvalidSchemaDefinitionError(
                    f"Schema '{path}' declares numeric bounds for non-numeric type '{schema_type}'."
                )
            if "minimum" in node and not _is_finite_number(node["minimum"]):
                raise InvalidSchemaDefinitionError(
                    f"Schema '{path}.minimum' must be a finite number (not bool)."
                )
            if "maximum" in node and not _is_finite_number(node["maximum"]):
                raise InvalidSchemaDefinitionError(
                    f"Schema '{path}.maximum' must be a finite number (not bool)."
                )
            if (
                "minimum" in node
                and "maximum" in node
                and node["minimum"] > node["maximum"]
            ):
                raise InvalidSchemaDefinitionError(
                    f"Schema '{path}' has minimum > maximum."
                )

        # Array constraints
        if "minItems" in node or "maxItems" in node:
            if schema_type is not None and schema_type != "array":
                raise InvalidSchemaDefinitionError(
                    f"Schema '{path}' declares array item bounds for non-array type '{schema_type}'."
                )
            if "minItems" in node and not _is_non_negative_int(node["minItems"]):
                raise InvalidSchemaDefinitionError(
                    f"Schema '{path}.minItems' must be a non-negative integer (not bool)."
                )
            if "maxItems" in node and not _is_non_negative_int(node["maxItems"]):
                raise InvalidSchemaDefinitionError(
                    f"Schema '{path}.maxItems' must be a non-negative integer (not bool)."
                )
            if (
                "minItems" in node
                and "maxItems" in node
                and node["minItems"] > node["maxItems"]
            ):
                raise InvalidSchemaDefinitionError(
                    f"Schema '{path}' has minItems > maxItems."
                )

        if "items" in node:
            if schema_type is not None and schema_type != "array":
                raise InvalidSchemaDefinitionError(
                    f"Schema '{path}.items' is only permitted on 'array' schemas."
                )
            items = node["items"]
            if not isinstance(items, dict):
                raise InvalidSchemaDefinitionError(
                    f"Schema '{path}.items' must be an object."
                )
            cls._validate_node(
                items, path=f"{path}.items", depth=depth + 1, enclosing_props=None
            )

        # Object constraints
        if "properties" in node or "required" in node or "additionalProperties" in node:
            if schema_type is not None and schema_type != "object":
                raise InvalidSchemaDefinitionError(
                    f"Schema '{path}' declares object keywords for non-object type '{schema_type}'."
                )

        current_props: dict[str, Any] | None = None
        if "properties" in node:
            props = node["properties"]
            if not isinstance(props, dict):
                raise InvalidSchemaDefinitionError(
                    f"Schema '{path}.properties' must be an object."
                )
            current_props = props
            for prop_name, prop_schema in props.items():
                if not isinstance(prop_name, str) or not prop_name:
                    raise InvalidSchemaDefinitionError(
                        f"Schema '{path}.properties' contains an empty or non-string property key."
                    )
                if not isinstance(prop_schema, dict):
                    raise InvalidSchemaDefinitionError(
                        f"Schema '{path}.properties.{prop_name}' must be an object."
                    )
                cls._validate_node(
                    prop_schema,
                    path=f"{path}.properties.{prop_name}",
                    depth=depth + 1,
                    enclosing_props=None,
                )

        if "required" in node:
            req = node["required"]
            if not isinstance(req, list) or not all(isinstance(item, str) for item in req):
                raise InvalidSchemaDefinitionError(
                    f"Schema '{path}.required' must be a list of property names."
                )
            available_props = current_props if current_props is not None else enclosing_props
            if available_props is None:
                raise InvalidSchemaDefinitionError(
                    f"Schema '{path}.required' cannot be declared without 'properties'."
                )
            missing_props = [item for item in req if item not in available_props]
            if missing_props:
                raise InvalidSchemaDefinitionError(
                    f"Schema '{path}.required' references undeclared properties: {missing_props}."
                )

        if "additionalProperties" in node and not isinstance(
            node["additionalProperties"], bool
        ):
            raise InvalidSchemaDefinitionError(
                f"Schema '{path}.additionalProperties' must be a boolean."
            )

        # Enum constraints
        if "enum" in node:
            enum_vals = node["enum"]
            if not isinstance(enum_vals, list) or not enum_vals:
                raise InvalidSchemaDefinitionError(
                    f"Schema '{path}.enum' must be a non-empty list."
                )
            try:
                _measure_payload({"enum": enum_vals}, depth=0)
            except ValueError as exc:
                raise InvalidSchemaDefinitionError(
                    f"Schema '{path}.enum' contains invalid JSON value: {exc}"
                ) from exc
            if schema_type is not None:
                for idx, item in enumerate(enum_vals):
                    if not _matches_json_type(item, schema_type):
                        raise InvalidSchemaDefinitionError(
                            f"Schema '{path}.enum[{idx}]' is incompatible with declared type '{schema_type}'."
                        )

        # anyOf branches (preserving enclosing_props for object-level branch constraints)
        if "anyOf" in node:
            branches = node["anyOf"]
            if not isinstance(branches, list) or not branches:
                raise InvalidSchemaDefinitionError(
                    f"Schema '{path}.anyOf' must be a non-empty list."
                )
            branch_enclosing = current_props if current_props is not None else enclosing_props
            for idx, branch in enumerate(branches):
                if not isinstance(branch, dict):
                    raise InvalidSchemaDefinitionError(
                        f"Schema '{path}.anyOf[{idx}]' must be an object."
                    )
                cls._validate_node(
                    branch,
                    path=f"{path}.anyOf[{idx}]",
                    depth=depth + 1,
                    enclosing_props=branch_enclosing,
                )

        # Validate default value against this schema node
        if "default" in node:
            default_val = node["default"]
            try:
                _measure_payload({"default": default_val}, depth=0)
                _validate_against_json_schema(default_val, node, path=f"{path}.default")
            except ValueError as exc:
                raise InvalidSchemaDefinitionError(
                    f"Schema '{path}.default' is invalid for declared schema: {exc}"
                ) from exc


def _matches_json_type(value: Any, expected_type: str) -> bool:
    if expected_type == "null":
        return value is None
    if expected_type == "boolean":
        return isinstance(value, bool)
    if expected_type == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected_type == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected_type == "string":
        return isinstance(value, str)
    if expected_type == "array":
        return isinstance(value, list)
    if expected_type == "object":
        return isinstance(value, dict)
    return False


def _validate_string_format(value: str, fmt: str, *, path: str) -> None:
    if fmt == "uuid":
        try:
            UUID(value)
        except ValueError as exc:
            raise ValueError(f"String at '{path}' failed format 'uuid'.") from exc
    elif fmt == "date-time":
        normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
        try:
            dt = datetime.fromisoformat(normalized)
        except ValueError as exc:
            raise ValueError(f"String at '{path}' failed format 'date-time'.") from exc
        if dt.tzinfo is None:
            raise ValueError(f"String at '{path}' format 'date-time' requires timezone.")
    elif fmt == "date":
        try:
            date.fromisoformat(value)
        except ValueError as exc:
            raise ValueError(f"String at '{path}' failed format 'date'.") from exc
    elif fmt == "time":
        try:
            time.fromisoformat(value)
        except ValueError as exc:
            raise ValueError(f"String at '{path}' failed format 'time'.") from exc
    elif fmt == "email":
        if not _SIMPLE_EMAIL_RE.match(value):
            raise ValueError(f"String at '{path}' failed format 'email'.")
    elif fmt == "uri":
        if not _SIMPLE_URI_RE.match(value):
            raise ValueError(f"String at '{path}' failed format 'uri'.")


def _validate_against_json_schema(
    value: Any, schema: dict[str, Any], *, path: str = "$"
) -> None:
    # 1. Verify at least one anyOf branch matches, then continue checking all sibling constraints
    if "anyOf" in schema:
        matched = False
        for branch in schema["anyOf"]:
            try:
                _validate_against_json_schema(value, branch, path=path)
                matched = True
                break
            except ValueError:
                continue
        if not matched:
            raise ValueError(f"Value at '{path}' did not satisfy anyOf schema branches.")

    # 2. Enforce all applicable constraints on this schema node (including siblings of anyOf)
    expected_type = schema.get("type")
    if expected_type is not None and not _matches_json_type(value, expected_type):
        raise ValueError(
            f"Value at '{path}' expected type '{expected_type}', got '{type(value).__name__}'."
        )

    if "enum" in schema and value not in schema["enum"]:
        raise ValueError(f"Value at '{path}' is not in allowed enum set.")

    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            raise ValueError(
                f"String at '{path}' length {len(value)} < minLength {schema['minLength']}."
            )
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            raise ValueError(
                f"String at '{path}' length {len(value)} > maxLength {schema['maxLength']}."
            )
        if "format" in schema:
            _validate_string_format(value, schema["format"], path=path)

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            raise ValueError(
                f"Number at '{path}' is below minimum {schema['minimum']}."
            )
        if "maximum" in schema and value > schema["maximum"]:
            raise ValueError(
                f"Number at '{path}' exceeds maximum {schema['maximum']}."
            )

    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            raise ValueError(
                f"Array at '{path}' length {len(value)} < minItems {schema['minItems']}."
            )
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            raise ValueError(
                f"Array at '{path}' length {len(value)} > maxItems {schema['maxItems']}."
            )
        if "items" in schema:
            for idx, item in enumerate(value):
                _validate_against_json_schema(
                    item, schema["items"], path=f"{path}[{idx}]"
                )

    if isinstance(value, dict):
        props = schema.get("properties", {})
        for req_key in schema.get("required", []):
            if req_key not in value:
                raise ValueError(f"Missing required field '{path}.{req_key}'.")
        enforce_closed = schema.get("additionalProperties") is False or (
            "properties" in schema and schema.get("additionalProperties") is not True
        )
        if enforce_closed:
            extra_keys = set(value.keys()) - set(props.keys())
            if extra_keys:
                raise ValueError(
                    f"Unexpected fields at '{path}': {sorted(extra_keys)}."
                )
        for key, item_val in value.items():
            if key in props:
                _validate_against_json_schema(
                    item_val, props[key], path=f"{path}.{key}"
                )


class CapabilityInputValidator:
    """Validates capability input payloads against bounds, JSON Schema, and Pydantic v2 models."""

    def validate(
        self,
        payload: Any,
        *,
        input_schema: dict[str, Any],
        input_model: type[BaseModel] | None = None,
    ) -> dict[str, Any]:
        try:
            bounded = validate_payload_bounds(payload)
            _validate_against_json_schema(bounded, input_schema, path="$input")
        except ValueError as exc:
            raise CapabilityInputValidationError(str(exc)) from exc

        if input_model is not None:
            try:
                model_obj = input_model.model_validate(bounded)
                return model_obj.model_dump(mode="json")
            except ValidationError as exc:
                raise CapabilityInputValidationError(
                    f"Pydantic input validation failed: {_format_pydantic_errors(exc)}"
                ) from exc
            except Exception as exc:
                raise CapabilityInputValidationError(
                    f"Input serialization failed: {type(exc).__name__}"
                ) from exc
        return dict(bounded)


class CapabilityOutputValidator:
    """Validates capability handler outputs against bounds, JSON Schema, and Pydantic v2 models."""

    def validate(
        self,
        output: Any,
        *,
        output_schema: dict[str, Any],
        output_model: type[BaseModel] | None = None,
        execution_id: str | None = None,
    ) -> dict[str, Any]:
        if isinstance(output, BaseModel):
            try:
                raw_dict: Any = output.model_dump(mode="json")
            except Exception as exc:
                raise CapabilityOutputValidationError(
                    f"Output serialization failed ({type(exc).__name__}).",
                    execution_id=execution_id,
                ) from exc
        else:
            raw_dict = output

        try:
            bounded = validate_payload_bounds(raw_dict)
            _validate_against_json_schema(bounded, output_schema, path="$output")
        except ValueError as exc:
            raise CapabilityOutputValidationError(
                str(exc),
                execution_id=execution_id,
            ) from exc
        except Exception as exc:
            raise CapabilityOutputValidationError(
                f"Output validation failed ({type(exc).__name__}).",
                execution_id=execution_id,
            ) from exc

        if output_model is not None:
            try:
                model_obj = output_model.model_validate(bounded)
                return model_obj.model_dump(mode="json")
            except ValidationError as exc:
                raise CapabilityOutputValidationError(
                    f"Pydantic output validation failed: {_format_pydantic_errors(exc)}",
                    execution_id=execution_id,
                ) from exc
            except Exception as exc:
                raise CapabilityOutputValidationError(
                    f"Output serialization failed: {type(exc).__name__}",
                    execution_id=execution_id,
                ) from exc
        return dict(bounded)
