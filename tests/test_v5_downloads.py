"""Register 5 downloads (release 2026-11-23.1 onwards), with no live services.

Issue #15: reep 0.3.0 refused the 2026-11-23.1 file inventory during ``catalog
sync``, and failed with a raw SQL error on the shipped ``reep-register.duckdb``.
"""

from __future__ import annotations

import json
from pathlib import Path

import duckdb
import pytest

from reep import Register, _v5
from reep.backends.local import LocalBackend
from reep.catalog import import_release, sync
from reep.errors import ChecksumMismatchError, ReplayError, UnsupportedReleaseError
from reep.models import IdStatus
from reep.release import ReleaseManifest
from tests.conftest import make_settings
from tests.support.v4_release import encode, sha
from tests.support.v5_release import (
    OLD,
    REAL_DESCRIPTOR,
    REAL_SCHEMA,
    STAMP,
    V5Bucket,
)

TEAM = "rt8df038ffeaed40"


@pytest.fixture
def v5(tmp_path: Path) -> V5Bucket:
    return V5Bucket(tmp_path / "release")


def test_real_descriptor_is_read_as_register_5() -> None:
    # The descriptor that 0.3.0 rejected with "public file inventory schema".
    manifest = ReleaseManifest.from_json(json.loads(REAL_DESCRIPTOR.read_bytes()))
    assert manifest.stamp == STAMP
    assert manifest.schema_version == _v5.SCHEMA
    assert manifest.tables == tuple(sorted(_v5.TABLES))
    assert manifest.unpublished_lifecycle
    entry = manifest.table_file("bridges")
    assert entry is not None
    assert entry.name == "bridges.csv.gz"
    assert manifest.table_file("matches") is None


def test_real_schema_document_binds_and_refuses_changes() -> None:
    descriptor = json.loads(REAL_DESCRIPTOR.read_bytes())
    ref = descriptor["files"]["schema.json"]
    raw = REAL_SCHEMA.read_bytes()
    _v5.schema_document(raw, ref)
    with pytest.raises(ChecksumMismatchError):
        _v5.schema_document(raw + b" ", ref)
    changed = json.loads(raw)
    changed["tables"]["bridges"].append({"name": "rung", "type": "VARCHAR"})
    changed_raw = encode(changed)
    changed_ref = {**ref, "sha256": sha(changed_raw), "bytes": len(changed_raw)}
    with pytest.raises(UnsupportedReleaseError, match="bridges schema columns"):
        _v5.schema_document(changed_raw, changed_ref)
    newer = json.loads(raw)
    newer["schema_version"] = "reep-public-register/6"
    newer_raw = encode(newer)
    newer_ref = {**ref, "sha256": sha(newer_raw), "bytes": len(newer_raw)}
    with pytest.raises(UnsupportedReleaseError, match="not supported"):
        _v5.schema_document(newer_raw, newer_ref)


def test_unknown_inventory_asks_for_an_upgrade() -> None:
    descriptor = json.loads(REAL_DESCRIPTOR.read_bytes())
    extra = dict(descriptor["files"]["LICENSE.txt"])
    extra["key"] = extra["key"].replace("LICENSE.txt", "future.parquet")
    descriptor["files"]["future.parquet"] = extra
    with pytest.raises(UnsupportedReleaseError, match="cannot read") as caught:
        ReleaseManifest.from_json(descriptor)
    assert caught.value.hint is not None
    assert "--stamp" in caught.value.hint


@pytest.mark.parametrize("profile", ["slim", "full"])
def test_snapshot_sync_resolves_and_searches(
    v5: V5Bucket, tmp_path: Path, profile: str
) -> None:
    settings = make_settings(tmp_path / "cache")
    with v5.client() as client:
        manifest = client.manifest()
        assert manifest.schema_version == _v5.SCHEMA
        result = sync(profile, client=client, settings=settings)
        assert result.method == "snapshot"
        assert sync(profile, client=client, settings=settings).method == "up_to_date"
        with pytest.raises(ReplayError, match="unavailable"):
            sync(method="replay", client=client, settings=settings)
    with Register.local(settings=settings) as reg:
        resolved = reg.resolve("opta:team:TH")
        assert resolved.found
        assert resolved.reep_id == TEAM
        assert resolved.bridge is not None
        assert resolved.bridge.rung is None
        assert resolved.bridge.upstream_status is None
        assert reg.current(TEAM).status is IdStatus.PUBLISHED
        entity = reg.entity(TEAM)
        assert entity is not None
        assert entity.label == "Home United"
        assert entity.status is None
        assert entity.corroboration_grade is None
        assert reg.search("Home United")[0].reep_id == TEAM
        assert reg.release.stamp == STAMP
        assert reg.release.schema_version == _v5.SCHEMA
    schema_key = v5.descriptor["files"]["schema.json"]["key"]
    assert schema_key in v5.calls
    assert all("changelog" not in call for call in v5.calls)


def test_served_schema_must_match_the_descriptor(v5: V5Bucket, tmp_path: Path) -> None:
    v5.replace_object("schema.json", REAL_SCHEMA.read_bytes() + b"\n")
    with v5.client() as client, pytest.raises(ChecksumMismatchError):
        sync(client=client, settings=make_settings(tmp_path / "cache"))


def test_shipped_file_reads_without_writing(v5: V5Bucket) -> None:
    # The shipped file that 0.3.0 failed on with "does not have a column named rung".
    path = v5.root / "reep-register.duckdb"
    before = sha(path.read_bytes())
    with Register.local(path) as reg:
        resolved = reg.resolve("opta:team:TH")
        assert resolved.reep_id == TEAM
        assert resolved.bridge is not None
        assert resolved.bridge.rung is None
        # 0.3.0: "Table with name entity_search does not exist".
        assert reg.search("Home United")[0].reep_id == TEAM
        assert reg.entity(TEAM).label == "Home United"
        assert reg.release.stamp == STAMP
        assert reg.release.extra["publication_identity"] == "unverified_local_file"
    assert sha(path.read_bytes()) == before
    assert not path.with_name(path.name + ".wal").exists()
    backend = LocalBackend(path)
    try:
        with pytest.raises(UnsupportedReleaseError, match="matches"):
            backend.matches()
    finally:
        backend.close()


def test_redirect_without_a_published_reason(tmp_path: Path) -> None:
    bucket = V5Bucket(tmp_path / "release", redirect_to=TEAM)
    settings = make_settings(tmp_path / "cache")
    import_release(bucket.root, settings=settings)
    for source in (None, bucket.root / "reep-register.duckdb"):
        with (
            Register.local(settings=settings)
            if source is None
            else Register.local(source)
        ) as reg:
            current = reg.current(OLD)
            assert current.status is IdStatus.REDIRECTED
            assert current.current_id == TEAM
            assert current.reason is None
            entity = reg.entity(OLD)
            assert entity is not None
            assert entity.reep_id == TEAM


def test_import_binds_schema_json(v5: V5Bucket, tmp_path: Path) -> None:
    settings = make_settings(tmp_path / "cache")
    import_release(v5.root, profile="full", settings=settings)
    with Register.local(settings=settings) as reg:
        assert reg.resolve("opta:team:TH").reep_id == TEAM
    assert v5.calls == []
    (v5.root / "schema.json").write_bytes(REAL_SCHEMA.read_bytes() + b"\n")
    with pytest.raises(ChecksumMismatchError):
        import_release(v5.root, settings=make_settings(tmp_path / "other"))
    (v5.root / "schema.json").unlink()
    with pytest.raises(UnsupportedReleaseError, match=r"schema\.json"):
        import_release(v5.root, settings=make_settings(tmp_path / "third"))


def test_shipped_file_with_an_unknown_register_version_is_refused(
    v5: V5Bucket,
) -> None:
    path = v5.root / "reep-register.duckdb"
    with duckdb.connect(str(path)) as con:
        con.execute(
            "UPDATE release_metadata SET value = 'reep-public-register/7' "
            "WHERE key = 'schema_version'"
        )
    with pytest.raises(UnsupportedReleaseError, match="cannot read") as caught:
        LocalBackend(path)
    assert caught.value.hint is not None
    assert "upgrade" in caught.value.hint


def test_shipped_file_with_another_layout_is_refused(v5: V5Bucket) -> None:
    path = v5.root / "reep-register.duckdb"
    with duckdb.connect(str(path)) as con:
        con.execute("ALTER TABLE bridges ADD COLUMN rung VARCHAR")
    with pytest.raises(UnsupportedReleaseError, match="bridges column layout"):
        LocalBackend(path)
    with duckdb.connect(str(path)) as con:
        con.execute("ALTER TABLE bridges DROP COLUMN rung")
        con.execute("CREATE TABLE matches (reep_id VARCHAR)")
    with pytest.raises(UnsupportedReleaseError, match="inventory"):
        LocalBackend(path)
