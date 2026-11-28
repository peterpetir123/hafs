"""Load and validate HAFS Harness Spec v1."""

from __future__ import annotations

import importlib.resources
import json
from pathlib import Path
from typing import Any

import jsonschema
import yaml

SCHEMA_PATH = Path(__file__).resolve().parents[2] / "spec" / "harness.schema.json"
_VALIDATOR: jsonschema.Draft202012Validator | None = None


class SpecError(ValueError):
    """Raised when a harness spec fails parsing or schema validation."""


def _load_schema_dict() -> dict[str, Any]:
    bundled = importlib.resources.files("hafs").joinpath("harness.schema.json")
    if bundled.is_file():
        return json.loads(bundled.read_text(encoding="utf-8"))
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


def _validator() -> jsonschema.Draft202012Validator:
    global _VALIDATOR
    if _VALIDATOR is None:
        _VALIDATOR = jsonschema.Draft202012Validator(_load_schema_dict())
    return _VALIDATOR


def validate_spec(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise SpecError("Harness spec must be a YAML/JSON mapping")
    errs = sorted(_validator().iter_errors(data), key=lambda e: list(e.path))
    if errs:
        details = "; ".join(
            f"{'.'.join(str(p) for p in e.path) or '<root>'}: {e.message}" for e in errs
        )
        raise SpecError(f"Invalid harness spec: {details}")
    return data


def load_spec(path: str | Path) -> dict[str, Any]:
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    return validate_spec(raw)
