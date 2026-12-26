"""Load the pinned Today v1 schema packaged with the producer."""

import hashlib
import json
from collections.abc import Callable
from importlib.resources import files

from jsonschema import Draft202012Validator

SCHEMA_SHA256 = "264db4053eb8b6472aba99d54cf64360eb035fd9cd34db281c7479c8859c5e5c"


def document_validator() -> Callable[[dict[str, object]], None]:
    raw = files(__package__).joinpath("today.schema.json").read_bytes()
    if hashlib.sha256(raw).hexdigest() != SCHEMA_SHA256:
        raise ValueError("Today schema does not match the pinned contract")
    checker = Draft202012Validator.FORMAT_CHECKER
    if checker.conforms("2026-02-29T00:00:00Z", "date-time"):
        raise RuntimeError("Today requires active date-time format validation")
    schema = json.loads(raw)
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema, format_checker=checker).validate
