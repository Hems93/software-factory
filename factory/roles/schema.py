"""A small, dependency-free validator for the JSON Schema subset the role contracts use.

Supported keywords: $ref (local "#/$defs/..."), type, const, enum, required,
properties, additionalProperties (false), items, minItems, maxItems,
uniqueItems, minLength, maxLength, pattern, minimum, maximum, and
discriminator (OpenAPI style: propertyName + mapping to local refs).
Anything outside this subset is deliberately not used by the contracts.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Mapping

_TYPES = {
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
    "string": lambda v: isinstance(v, str),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
    "null": lambda v: v is None,
}


def validate(instance: Any, schema: Mapping[str, Any], root: Mapping[str, Any] = None, path: str = "$") -> List[str]:
    """Return a list of human-readable errors; empty means valid."""
    root = root if root is not None else schema
    if "$ref" in schema:
        return validate(instance, _resolve(schema["$ref"], root), root, path)

    if "const" in schema and not _same(instance, schema["const"]):
        return [f"{path}: must be {schema['const']!r}"]
    if "enum" in schema and not any(_same(instance, option) for option in schema["enum"]):
        return [f"{path}: must be one of {schema['enum']}"]

    expected = schema.get("type")
    if expected is not None:
        options = expected if isinstance(expected, list) else [expected]
        if not any(_TYPES[name](instance) for name in options):
            return [f"{path}: expected {' or '.join(options)}"]

    errors: List[str] = []
    if isinstance(instance, str):
        if len(instance) < schema.get("minLength", 0):
            errors.append(f"{path}: shorter than {schema['minLength']} characters")
        if "maxLength" in schema and len(instance) > schema["maxLength"]:
            errors.append(f"{path}: longer than {schema['maxLength']} characters")
        if "pattern" in schema and not re.search(schema["pattern"], instance):
            errors.append(f"{path}: does not match {schema['pattern']}")
    if _TYPES["number"](instance):
        if "minimum" in schema and instance < schema["minimum"]:
            errors.append(f"{path}: below {schema['minimum']}")
        if "maximum" in schema and instance > schema["maximum"]:
            errors.append(f"{path}: above {schema['maximum']}")
    if isinstance(instance, list):
        if len(instance) < schema.get("minItems", 0):
            errors.append(f"{path}: needs at least {schema['minItems']} items")
        if "maxItems" in schema and len(instance) > schema["maxItems"]:
            errors.append(f"{path}: allows at most {schema['maxItems']} items")
        if schema.get("uniqueItems") and len({repr(item) for item in instance}) != len(instance):
            errors.append(f"{path}: items must be unique")
        if "items" in schema:
            for index, item in enumerate(instance):
                errors += validate(item, schema["items"], root, f"{path}[{index}]")
    if isinstance(instance, dict):
        for name in schema.get("required", []):
            if name not in instance:
                errors.append(f"{path}: missing required field {name!r}")
        properties: Dict[str, Any] = schema.get("properties", {})
        if schema.get("additionalProperties") is False:
            for name in sorted(set(instance) - set(properties)):
                errors.append(f"{path}: unexpected field {name!r}")
        for name, sub in properties.items():
            if name in instance:
                errors += validate(instance[name], sub, root, f"{path}.{name}")
        if "discriminator" in schema:
            key = schema["discriminator"]["propertyName"]
            target = schema["discriminator"]["mapping"].get(instance.get(key))
            if target is None:
                errors.append(f"{path}.{key}: unknown value {instance.get(key)!r}")
            else:
                errors += validate(instance, {"$ref": target}, root, path)
    return errors


def _resolve(ref: str, root: Mapping[str, Any]) -> Mapping[str, Any]:
    if not ref.startswith("#/"):
        raise ValueError(f"only local references are supported: {ref}")
    node: Any = root
    for part in ref[2:].split("/"):
        node = node[part]
    return node


def _same(a: Any, b: Any) -> bool:
    return type(a) is type(b) and a == b
