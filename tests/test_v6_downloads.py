"""Register 6 downloads and the ID history (T19), with no live services.

Register 6 adds ``id_history(reep_id, outcome, successor_id, effective_date)``. The
reader is forward tolerant: an added table or a trailing column does not break it,
while a removed, renamed or retyped known column, or another register version,
still does.
"""

from __future__ import annotations

import datetime
import json
from pathlib import Path

import duckdb
import pytest

from reep import IdHistoryEntry, IdOutcome, Register, _layouts, _v6
from reep.backends.api import ApiBackend
from reep.backends.local import LocalBackend
from reep.catalog import import_release, sync
from reep.errors import (
    ApiError,
    ChecksumMismatchError,
    NotFoundError,
    ReplayError,
    UnsupportedReleaseError,
)
from reep.models import IdStatus, to_jsonable
from reep.release import ReleaseManifest
from tests.conftest import make_settings, no_sleep
from tests.support.fake_api import BASE, VALID_KEY, FakeApi
from tests.support.v4_release import encode, sha
from tests.support.v5_release import OLD, V5Bucket
from tests.support.v6_release import (
    ADDED_TABLE,
    HISTORY,
    OTHER_TEAM,
    RETIRED,
    STAMP,
    TEAM,
    V6Bucket,
)

UNKNOWN = "rt0123456789abcd"


def _entry(row: tuple[str, str, str | None, str]) -> tuple[object, ...]:
    return (row[0], IdOutcome(row[1]), row[2], datetime.date.fromisoformat(row[3]))


def _plain(entries: list[IdHistoryEntry]) -> list[tuple[object, ...]]:
    return [(e.reep_id, e.outcome, e.successor_id, e.effective_date) for e in entries]


def _check_history(reg: Register) -> None:
    for rid in (OLD, TEAM, RETIRED):
        expected = [_entry(r) for r in HISTORY if r[0] == rid]
        got = reg.history(rid)
        assert _plain(got) == expected
        assert all(e.release_stamp == reg.release.stamp for e in got)
    # A known ID with nothing to report has an empty history.
    assert reg.history(OTHER_TEAM) == []
    with pytest.raises(NotFoundError):
        reg.history(UNKNOWN)
    # current() is unchanged by the history: a retired ID with no entity row
    # stays unknown until WIT-4435 decides how a retirement maps.
    assert reg.current(RETIRED).status is IdStatus.UNKNOWN
    # The merge is still followed through redirects.
    assert reg.current(OLD).current_id == TEAM


@pytest.fixture
def v6(tmp_path: Path) -> V6Bucket:
    return V6Bucket(tmp_path / "release")


def test_descriptor_is_read_as_register_6(v6: V6Bucket) -> None:
    manifest = ReleaseManifest.from_json(v6.descriptor)
    assert manifest.stamp == STAMP
    assert manifest.schema_version == _v6.SCHEMA
    assert manifest.tables == tuple(sorted(_v6.TABLES))
    assert "id_history" in manifest.tables
    assert manifest.unpublished_lifecycle


@pytest.mark.parametrize("profile", ["slim", "full"])
def test_snapshot_sync_reads_the_history(
    v6: V6Bucket, tmp_path: Path, profile: str
) -> None:
    settings = make_settings(tmp_path / "cache")
    with v6.client() as client:
        result = sync(profile, client=client, settings=settings)
        assert result.method == "snapshot"
        with pytest.raises(ReplayError, match="unavailable"):
            sync(method="replay", client=client, settings=settings)
    with Register.local(settings=settings) as reg:
        assert reg.release.schema_version == _v6.SCHEMA
        assert "id_history" in reg.release.tables
        assert reg.resolve("opta:team:TH").reep_id == TEAM
        _check_history(reg)
    assert v6.descriptor["files"]["schema.json"]["key"] in v6.calls


def test_shipped_file_reads_the_history_without_writing(v6: V6Bucket) -> None:
    path = v6.root / "reep-register.duckdb"
    before = sha(path.read_bytes())
    with Register.local(path) as reg:
        assert reg.release.stamp == STAMP
        assert reg.release.extra["publication_identity"] == "unverified_local_file"
        _check_history(reg)
        assert reg.search("Home United")[0].reep_id == TEAM
    assert sha(path.read_bytes()) == before


def test_import_binds_schema_json(v6: V6Bucket, tmp_path: Path) -> None:
    settings = make_settings(tmp_path / "cache")
    import_release(v6.root, settings=settings)
    with Register.local(settings=settings) as reg:
        _check_history(reg)
    (v6.root / "schema.json").unlink()
    with pytest.raises(UnsupportedReleaseError, match=r"register 6.*schema\.json"):
        import_release(v6.root, settings=make_settings(tmp_path / "other"))


def test_added_table_and_trailing_column_are_tolerated(tmp_path: Path) -> None:
    bucket = V6Bucket(tmp_path / "release", added_table=True, added_column=True)
    manifest = ReleaseManifest.from_json(bucket.descriptor)
    assert manifest.schema_version == _v6.SCHEMA
    assert ADDED_TABLE not in manifest.tables
    assert f"{ADDED_TABLE}.csv.gz" in manifest.files
    settings = make_settings(tmp_path / "cache")
    with bucket.client() as client:
        sync("full", client=client, settings=settings)
    shipped = bucket.root / "reep-register.duckdb"
    for reg in (Register.local(settings=settings), Register.local(shipped)):
        with reg:
            assert ADDED_TABLE not in reg.release.tables
            resolved = reg.resolve("opta:team:TH")
            assert resolved.reep_id == TEAM
            assert resolved.bridge is not None
            assert resolved.bridge.upstream_status is None
            _check_history(reg)


def _schema_ref(raw: bytes) -> dict[str, object]:
    return {"key": "x/schema.json", "sha256": sha(raw), "bytes": len(raw)}


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda t: t["bridges"].pop(), "bridges schema columns"),
        (lambda t: t["id_history"].reverse(), "id_history schema columns"),
        (lambda t: t["id_history"][1].update(name="result"), "id_history schema"),
        (lambda t: t["id_history"][3].update(type="DATE"), "id_history column type"),
        (lambda t: t.pop("id_history"), "register schema tables"),
        (
            lambda t: t["redirects"].insert(0, {"name": "x", "type": "VARCHAR"}),
            "redirects schema columns",
        ),
    ],
)
def test_schema_still_refuses_a_changed_known_column(
    v6: V6Bucket, change: object, message: str
) -> None:
    document = json.loads((v6.root / "schema.json").read_bytes())
    _v6.LAYOUT.schema_document(
        raw := encode(document), _schema_ref(raw)
    )  # the fixture is valid
    change(document["tables"])  # type: ignore[operator]
    raw = encode(document)
    with pytest.raises(UnsupportedReleaseError, match=message):
        _v6.LAYOUT.schema_document(raw, _schema_ref(raw))


def test_another_register_version_is_refused(v6: V6Bucket) -> None:
    document = json.loads((v6.root / "schema.json").read_bytes())
    document["schema_version"] = "reep-public-register/7"
    raw = encode(document)
    with pytest.raises(UnsupportedReleaseError, match="not supported") as caught:
        _v6.LAYOUT.schema_document(raw, _schema_ref(raw))
    assert caught.value.hint is not None
    assert "upgrade" in caught.value.hint
    path = v6.root / "reep-register.duckdb"
    with duckdb.connect(str(path)) as con:
        con.execute(
            "UPDATE release_metadata SET value = 'reep-public-register/7' "
            "WHERE key = 'schema_version'"
        )
    with pytest.raises(UnsupportedReleaseError, match="cannot read"):
        LocalBackend(path)


def test_inventory_tolerance_has_limits(v6: V6Bucket) -> None:
    files = frozenset(v6.descriptor["files"])
    v6_layout = _layouts.V6
    assert v6_layout.accepts_inventory(files)
    # A table must ship in both formats; a stray document is not a table.
    assert not v6_layout.accepts_inventory(files | {"later.parquet"})
    assert v6_layout.accepts_inventory(files | {"later.parquet", "later.csv.gz"})
    assert not v6_layout.accepts_inventory(files | {"notes.txt"})
    # Register 5 stays exact, and a known table cannot go missing.
    assert not _layouts.V5.accepts_inventory(
        _layouts.V5.files | {"later.parquet", "later.csv.gz"}
    )
    assert not v6_layout.accepts_inventory(files - {"id_history.csv.gz"})


def test_shipped_file_still_refuses_a_changed_known_column(v6: V6Bucket) -> None:
    path = v6.root / "reep-register.duckdb"
    with duckdb.connect(str(path)) as con:
        con.execute("ALTER TABLE id_history RENAME COLUMN outcome TO result")
    with pytest.raises(UnsupportedReleaseError, match="id_history column layout"):
        LocalBackend(path)
    with duckdb.connect(str(path)) as con:
        con.execute("DROP TABLE id_history")
    with pytest.raises(UnsupportedReleaseError, match="inventory"):
        LocalBackend(path)


@pytest.mark.parametrize(
    "row",
    [
        (OLD, "renamed", TEAM, "2026-11-30"),
        (RETIRED, "retired", TEAM, "2026-12-02"),
        (OLD, "merged", None, "2026-11-30"),
        (OLD, "merged", TEAM, "2026-11-31"),
        (OLD, "merged", TEAM, "30/11/2026"),
        ("", "retired", None, "2026-12-02"),
    ],
)
def test_bad_history_rows_are_refused(
    tmp_path: Path, row: tuple[str, str, str | None, str]
) -> None:
    bucket = V6Bucket(tmp_path / "release", history=[row])
    with pytest.raises(UnsupportedReleaseError, match="id_history"):
        LocalBackend(bucket.root / "reep-register.duckdb")
    with (
        bucket.client() as client,
        pytest.raises(UnsupportedReleaseError, match="id_history"),
    ):
        sync(client=client, settings=make_settings(tmp_path / "cache"))


def test_a_repeated_history_key_is_refused(tmp_path: Path) -> None:
    bucket = V6Bucket(tmp_path / "release", history=[HISTORY[0], HISTORY[0]])
    with pytest.raises(UnsupportedReleaseError, match="repeated key"):
        LocalBackend(bucket.root / "reep-register.duckdb")


def test_register_5_has_no_history(tmp_path: Path) -> None:
    bucket = V5Bucket(tmp_path / "release")
    with (
        Register.local(bucket.root / "reep-register.duckdb") as reg,
        pytest.raises(UnsupportedReleaseError, match="no ID history") as caught,
    ):
        reg.history(TEAM)
    assert caught.value.hint is not None
    assert "register 6" in caught.value.hint


def _api(fake: FakeApi) -> Register:
    return Register(
        ApiBackend(VALID_KEY, base_url=BASE, http=fake.client(), sleep=no_sleep)
    )


def _api_rows() -> list[dict[str, str | None]]:
    keys = ("reep_id", "outcome", "successor_id", "effective_date")
    return [dict(zip(keys, row, strict=True)) for row in reversed(HISTORY)]


def test_api_returns_the_same_history_as_the_download(v6: V6Bucket) -> None:
    fake = FakeApi(history=_api_rows())
    fake.redirects[OLD] = TEAM
    with (
        _api(fake) as api,
        Register.local(v6.root / "reep-register.duckdb") as local,
    ):
        for rid in (OLD, TEAM, RETIRED):
            assert _plain(api.history(rid)) == _plain(local.history(rid))
        assert ("GET", f"/entities/{OLD}/history") in fake.calls
        with pytest.raises(NotFoundError):
            api.history(UNKNOWN)
        entry = api.history(OLD)[0]
        assert to_jsonable(entry) == {
            "reep_id": OLD,
            "outcome": "merged",
            "successor_id": TEAM,
            "effective_date": "2026-11-30",
            "release_stamp": fake.stamp,
        }


def test_api_without_the_history_route(v6: V6Bucket) -> None:
    del v6
    with (
        _api(FakeApi(history_route=False)) as api,
        pytest.raises(UnsupportedReleaseError, match="no ID history"),
    ):
        api.history(TEAM)


@pytest.mark.parametrize(
    "row",
    [
        {"outcome": "renamed", "successor_id": TEAM, "effective_date": "2026-11-30"},
        {"outcome": "retired", "successor_id": TEAM, "effective_date": "2026-11-30"},
        {"outcome": "merged", "successor_id": TEAM, "effective_date": "2026-11"},
        {"outcome": "merged", "successor_id": TEAM, "effective_date": "2026-W49-1"},
        {"outcome": "merged", "successor_id": TEAM},
    ],
)
def test_api_refuses_a_history_row_it_cannot_read(row: dict[str, str]) -> None:
    with (
        _api(FakeApi(history=[{"reep_id": TEAM, **row}])) as api,
        pytest.raises(ApiError, match="history row"),
    ):
        api.history(TEAM)


def test_checksum_still_binds_schema_json(v6: V6Bucket, tmp_path: Path) -> None:
    v6.replace_object("schema.json", (v6.root / "schema.json").read_bytes() + b"\n")
    with v6.client() as client, pytest.raises(ChecksumMismatchError):
        sync(client=client, settings=make_settings(tmp_path / "cache"))


def test_a_typed_history_column_in_a_shipped_file_is_a_reep_error(
    v6: V6Bucket,
) -> None:
    path = v6.root / "reep-register.duckdb"
    with duckdb.connect(str(path)) as con:
        con.execute(
            "ALTER TABLE id_history ALTER effective_date TYPE DATE "
            "USING effective_date::DATE"
        )
    with pytest.raises(UnsupportedReleaseError, match="id_history"):
        LocalBackend(path)


def test_api_refuses_a_history_for_another_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeApi(history=_api_rows())
    original = fake._history
    monkeypatch.setattr(fake, "_history", lambda _rid: original(OLD))
    with _api(fake) as api, pytest.raises(ApiError, match="unexpected history"):
        api.history(TEAM)
