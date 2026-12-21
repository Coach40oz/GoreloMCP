"""Golden client records for the rollback of saved logins (release 2.0.0).

Three things are frozen here, all with invented ids and secrets:

* `MCP_130_CLIENT_RECORD_MODEL`: a minimal copy of what mcp 1.30 required to load a client record from the state file, that
  is, `mcp.shared.auth.OAuthClientMetadata` and `OAuthClientInformationFull` of mcp 1.30.0 reduced to their field names, types
  and required-ness, and `client_secret_expires_at_rule`, the one decision mcp 1.30 took on it (`mcp/server/auth/middleware/
  client_auth.py`: `if client.client_secret_expires_at and client.client_secret_expires_at < int(time.time())`, so 0 and None
  both mean "does not expire"). Copied by reading the old package, never imported from it. Unknown keys are ignored, as the
  old models did (pydantic's default).
* `GOLDEN_MCP_24_CLIENT_RECORD`: a client record as the registration endpoint of mcp 2.4.0 writes it into the state file, through
  this server's real app and store (`tests/test_personal_auth_tokens.py` registers a client the same way and compares).
  It differs from what 1.30 wrote in `application_type` ("native", a key 1.30 does not know), `client_secret_expires_at` (0, not
  None) and a scope with its duplicates removed.
* `MCP_130_WRITTEN_CLIENT_RECORD`: a client record as mcp 1.30 wrote it (every field of its model, `issuer` included, no
  `application_type`, `client_secret_expires_at` None), which this release must still load and sign in.
"""

from __future__ import annotations

import time
from typing import Any, Literal

from pydantic import AnyHttpUrl, AnyUrl, BaseModel, Field


class _Mcp130ClientRecord(BaseModel):
    """The fields of mcp 1.30's OAuthClientInformationFull and what each required."""

    redirect_uris: list[AnyUrl] | None = Field(..., min_length=1)  # the key is required; a list must hold at least one address
    token_endpoint_auth_method: Literal["none", "client_secret_post", "client_secret_basic", "private_key_jwt"] | None = None
    grant_types: list[str] = ["authorization_code", "refresh_token"]
    response_types: list[str] = ["code"]
    scope: str | None = None
    client_name: str | None = None
    client_uri: AnyHttpUrl | None = None
    logo_uri: AnyHttpUrl | None = None
    contacts: list[str] | None = None
    tos_uri: AnyHttpUrl | None = None
    policy_uri: AnyHttpUrl | None = None
    jwks_uri: AnyHttpUrl | None = None
    jwks: Any | None = None
    software_id: str | None = None
    software_version: str | None = None
    client_id: str | None = None
    client_secret: str | None = None
    client_id_issued_at: int | None = None
    client_secret_expires_at: int | None = None
    issuer: str | None = None


MCP_130_CLIENT_RECORD_MODEL = _Mcp130ClientRecord


def client_secret_expires_at_rule(record: _Mcp130ClientRecord, now: float | None = None) -> bool:
    """True if mcp 1.30 would refuse this client's secret as expired at `now`."""
    moment = int(time.time() if now is None else now)
    return bool(record.client_secret_expires_at and record.client_secret_expires_at < moment)


GOLDEN_MCP_24_CLIENT_RECORD: dict[str, Any] = {
    "response_types": ["code"],
    "scope": "mcp",
    "client_name": "Claude",
    "client_uri": None,
    "logo_uri": None,
    "contacts": None,
    "tos_uri": None,
    "policy_uri": None,
    "jwks_uri": None,
    "jwks": None,
    "software_id": None,
    "software_version": None,
    "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
    "token_endpoint_auth_method": "client_secret_post",
    "grant_types": ["authorization_code", "refresh_token"],
    "application_type": "native",
    "client_id": "ca5e126a-b953-4c1a-aaa3-b9dc8d85d215",
    "client_secret": "fake-secret-for-the-legacy-record-shape-one",
    "client_id_issued_at": 1797817986,
    "client_secret_expires_at": 0,
    "issuer": None,
}

MCP_130_WRITTEN_CLIENT_RECORD: dict[str, Any] = {
    "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
    "token_endpoint_auth_method": "client_secret_post",
    "grant_types": ["authorization_code", "refresh_token"],
    "response_types": ["code"],
    "scope": None,
    "client_name": "Claude",
    "client_uri": None,
    "logo_uri": None,
    "contacts": None,
    "tos_uri": None,
    "policy_uri": None,
    "jwks_uri": None,
    "jwks": None,
    "software_id": None,
    "software_version": None,
    "client_id": "b130b130-0000-4000-8000-000000000130",
    "client_secret": "fake-secret-for-the-legacy-record-shape-two",
    "client_id_issued_at": 1790000000,
    "client_secret_expires_at": None,
    "issuer": None,
}

# What the registration of the golden client asked for; the "scope" has a duplicate that mcp 2.4 removes.
GOLDEN_REGISTRATION_REQUEST: dict[str, Any] = {
    "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
    "client_name": "Claude",
    "token_endpoint_auth_method": "client_secret_post",
    "grant_types": ["authorization_code", "refresh_token"],
    "response_types": ["code"],
    "scope": "mcp mcp",
}
