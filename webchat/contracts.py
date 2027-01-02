"""Versioned JSON Schema contracts for persisted JSON blobs.

Schemas are versioned with the repository under ``webchat/schemas/``. A small
dependency-free evaluator covers the draft-07 subset used by those schemas
(no new runtime dependency, P8). Every write path calls :func:`validate_contract`
and lets :class:`ContractValidationError` propagate: invalid blobs are rejected
explicitly (P2), never swallowed with a warning.
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

SCHEMA_DIR = Path(__file__).resolve().parent / "schemas"
AUDIT_METADATA_SCHEMA_VERSION = 1


class ContractValidationError(ValueError):
    """Raised when a JSON blob violates its versioned contract schema."""


@lru_cache(maxsize=None)
def load_schema(name: str) -> dict[str, Any]:
    path = SCHEMA_DIR / f"{name}.schema.json"
    if not path.is_file():
        raise ContractValidationError(f"unknown contract schema: {name}")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ContractValidationError(f"cannot load contract schema {name}: {exc}") from exc


def _resolve(root: dict[str, Any], ref: str) -> dict[str, Any]:
    if not ref.startswith("#/"):
        raise ContractValidationError(f"unsupported $ref: {ref}")
    node: Any = root
    for part in ref[2:].split("/"):
        part = part.replace("~1", "/").replace("~0", "~")
        if not isinstance(node, dict) or part not in node:
            raise ContractValidationError(f"unresolved $ref: {ref}")
        node = node[part]
    if not isinstance(node, dict):
        raise ContractValidationError(f"unresolved $ref: {ref}")
    return node


def _matches_type(value: Any, expected: str) -> bool:
    if expected == "null":
        return value is None
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "integer":
        return isinstance(value, (int, float)) and not isinstance(value, bool) and (
            isinstance(value, int) or value.is_integer()
        )
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "string":
        return isinstance(value, str)
    if expected == "array":
        return isinstance(value, list)
    if expected == "object":
        return isinstance(value, dict)
    raise ContractValidationError(f"unsupported schema type: {expected}")


def _validate(
    schema: dict[str, Any], value: Any, path: str, root: dict[str, Any]
) -> None:
    def fail(reason: str) -> None:
        raise ContractValidationError(f"contract {root.get('title', path)}: {path or '$'}: {reason}")

    if "$ref" in schema:
        _validate(_resolve(root, schema["$ref"]), value, path, root)
        return
    if "anyOf" in schema:
        errors = []
        for branch in schema["anyOf"]:
            try:
                _validate(branch, value, path, root)
                break
            except ContractValidationError as exc:
                errors.append(str(exc))
        else:
            fail("does not match anyOf: " + "; ".join(errors))
        return
    if "const" in schema and value != schema["const"]:
        fail(f"must equal {schema['const']!r}")
    if "enum" in schema and value not in schema["enum"]:
        fail(f"must be one of {schema['enum']!r}")

    expected = schema.get("type")
    types = expected if isinstance(expected, list) else ([expected] if expected else [])
    if types and not any(_matches_type(value, t) for t in types):
        fail(f"expected type {expected}, got {type(value).__name__}")

    if isinstance(value, str):
        if "pattern" in schema and not re.search(schema["pattern"], value):
            fail(f"does not match pattern {schema['pattern']!r}")
        if "minLength" in schema and len(value) < schema["minLength"]:
            fail(f"shorter than minLength {schema['minLength']}")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            fail(f"longer than maxLength {schema['maxLength']}")
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            fail(f"less than minimum {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            fail(f"greater than maximum {schema['maximum']}")
    elif isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            fail(f"fewer than minItems {schema['minItems']}")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            fail(f"more than maxItems {schema['maxItems']}")
        if "uniqueItems" in schema and schema["uniqueItems"]:
            seen = [json.dumps(item, sort_keys=True, default=str) for item in value]
            if len(set(seen)) != len(seen):
                fail("must have unique items")
        if "items" in schema:
            for index, item in enumerate(value):
                _validate(schema["items"], item, f"{path}[{index}]", root)
    elif isinstance(value, dict):
        if "minProperties" in schema and len(value) < schema["minProperties"]:
            fail(f"fewer than minProperties {schema['minProperties']}")
        if "maxProperties" in schema and len(value) > schema["maxProperties"]:
            fail(f"more than maxProperties {schema['maxProperties']}")
        for key in schema.get("required", ()):
            if key not in value:
                fail(f"missing required property {key!r}")
        property_names = schema.get("propertyNames")
        properties = schema.get("properties", {})
        extra = schema.get("additionalProperties", True)
        for key, item in value.items():
            child = f"{path}.{key}" if path else key
            if property_names is not None:
                _validate(property_names, key, f"{path}#key", root)
            sub = properties.get(key)
            if sub is not None:
                _validate(sub, item, child, root)
            elif extra is False:
                fail(f"additional property {key!r} is not allowed")
            elif isinstance(extra, dict):
                _validate(extra, item, child, root)


def validate_contract(name: str, data: Any) -> Any:
    """Validate ``data`` against ``webchat/schemas/<name>.schema.json``.

    Returns ``data`` on success; raises :class:`ContractValidationError` on any
    violation so callers fail explicitly (P2).
    """
    schema = load_schema(name)
    _validate(schema, data, "", schema)
    return data


def audit_metadata(metadata: dict[str, Any] | None) -> dict[str, Any]:
    """Stamp J2 ``schema_ver`` and validate audit event metadata (P2)."""
    candidate = dict(metadata or {})
    candidate.setdefault("schema_ver", AUDIT_METADATA_SCHEMA_VERSION)
    return validate_contract("audit_metadata", candidate)
