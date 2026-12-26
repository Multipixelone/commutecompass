"""Bounded upstream reads; OAuth refresh is kept in memory, never written."""

import json
from pathlib import Path
from typing import Any

import httpx

MAX_FILE_BYTES = 1_000_000
MAX_RESPONSE_BYTES = 2_000_000


def read_json(path: Path) -> Any:
    with path.open("rb") as stream:
        payload = stream.read(MAX_FILE_BYTES + 1)
    if len(payload) > MAX_FILE_BYTES:
        raise ValueError("upstream file exceeds size limit")
    return decode_json(payload)


def decode_json(payload: str | bytes | bytearray) -> Any:
    def strict_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON member")
            result[key] = value
        return result

    return json.loads(payload, object_pairs_hook=strict_object)


def request_json(client: httpx.Client, method: str, url: str, **kwargs: Any) -> Any:
    with client.stream(method, url, **kwargs) as response:
        response.raise_for_status()
        payload = bytearray()
        for chunk in response.iter_bytes(chunk_size=8192):
            if len(payload) + len(chunk) > MAX_RESPONSE_BYTES:
                raise ValueError("upstream response exceeds size limit")
            payload.extend(chunk)
    return decode_json(payload)


def calendar_token(client: httpx.Client, path: Path) -> str:
    token = read_json(path)
    if not isinstance(token, dict):
        raise TypeError("invalid calendar authorization")
    names = ("refresh_token", "client_id", "client_secret")
    fields = {name: token.get(name) for name in names}
    if not all(isinstance(value, str) and value for value in fields.values()):
        raise ValueError("incomplete calendar authorization")
    result = request_json(
        client, "POST", "https://oauth2.googleapis.com/token",
        data={**fields, "grant_type": "refresh_token"},
    )
    access = result.get("access_token") if isinstance(result, dict) else None
    if not isinstance(access, str) or not access:
        raise ValueError("invalid refreshed calendar authorization")
    return access
