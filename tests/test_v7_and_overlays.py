"""Tests for register 7 (2026-12-18.1), WIT-4609 overlays, and User-Agent headers."""

from __future__ import annotations

import hashlib
import json

import httpx

from reep import Register, _layouts
from reep._version import USER_AGENT
from reep.backends.api import ApiBackend
from reep.release import ReleaseClient, ReleaseManifest, bind_register_schema


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _v7_schema_bytes() -> bytes:
    doc = {
        "schema_version": "reep-public-register/7",
        "tables": {
            "entities": [
                {"name": c, "type": "VARCHAR"}
                for c in (
                    "reep_id",
                    "entity_type",
                    "canonical_name",
                    "gender",
                    "country",
                    "corroboration_status",
                )
            ],
            "bridges": [
                {"name": c, "type": "VARCHAR"}
                for c in (
                    "reep_id",
                    "provider",
                    "namespace",
                    "external_id",
                    "entity_type",
                )
            ],
            "redirects": [
                {"name": c, "type": "VARCHAR"} for c in ("from_id", "to_id")
            ],
            "overlay_links": [
                {"name": c, "type": "VARCHAR"}
                for c in ("reep_id", "qid", "entity_type")
            ],
            "overlay_aliases": [
                {"name": c, "type": "VARCHAR"}
                for c in ("reep_id", "qid", "alias", "language")
            ],
            "provider_aliases": [
                {"name": c, "type": "VARCHAR"}
                for c in ("reep_id", "alias", "alias_kind")
            ],
            "id_history": [
                {"name": c, "type": "VARCHAR"}
                for c in ("reep_id", "outcome", "successor_id", "effective_date")
            ],
            "release_metadata": [
                {"name": c, "type": "VARCHAR"} for c in ("key", "value")
            ],
        },
    }
    return json.dumps(doc).encode()


def test_bind_register_schema_resolves_v7_from_shared_v6_inventory() -> None:
    raw_schema = _v7_schema_bytes()
    files = {
        name: {
            "key": f"releases/2026-12-18.1/objects/x/{name}",
            "sha256": (
                _sha256(raw_schema)
                if name == "schema.json"
                else ("c" * 64 if name == "manifest.json" else "0" * 64)
            ),
            "bytes": len(raw_schema) if name == "schema.json" else 10,
        }
        for name in _layouts.V7.files
    }
    descriptor = {
        "schema": "reep-public-release/v4",
        "channel": "downloads",
        "stamp": "2026-12-18.1",
        "candidate_sha256": "a" * 64,
        "policy_sha256": "b" * 64,
        "generated_at": "2026-12-20T16:52:56+00:00",
        "source": {
            "generation_id": "gen-1",
            "manifest_sha256": "c" * 64,
            "as_of": "2026-12-20T16:52:56+00:00",
        },
        "source_manifest_sha256": "c" * 64,
        "files": files,
    }
    manifest = ReleaseManifest.from_json(descriptor)
    bound = bind_register_schema(manifest, raw_schema)
    assert bound.schema_version == "reep-public-register/7"
    assert _layouts.get(bound.schema_version) is _layouts.V7


def test_release_client_sends_user_agent_even_with_custom_http_client() -> None:
    seen_ua: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_ua.append(request.headers.get("user-agent"))
        return httpx.Response(200, content=b'{"ok": true}')

    custom_http = httpx.Client(transport=httpx.MockTransport(handler))
    with ReleaseClient(http=custom_http) as client:
        data = client.fetch_bytes("releases/latest.json")
    assert data == b'{"ok": true}'
    assert seen_ua == [USER_AGENT]


def test_api_backend_and_register_visible_providers_and_user_agent() -> None:
    seen_ua: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_ua.append(request.headers.get("user-agent"))
        if request.url.path.endswith("/key"):
            return httpx.Response(
                200,
                json={
                    "key": {
                        "plan": "production",
                        "organisation": "liverpool-fc",
                        "visible_providers": ["Opta", "impect", "opta", ""],
                    }
                },
            )
        return httpx.Response(404, json={"error": "not_found"})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    backend = ApiBackend("reep_test_key", http=http)
    assert backend.visible_providers() == ("impect", "opta")
    assert seen_ua == [USER_AGENT]

    with Register.api("reep_test_key", http=http) as reg:
        assert reg.visible_providers() == ("impect", "opta")


def test_api_backend_visible_providers_empty_for_public_key() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"key": {"plan": "evaluation"}})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    backend = ApiBackend("reep_test_key", http=http)
    assert backend.visible_providers() == ()
