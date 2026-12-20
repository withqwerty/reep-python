"""Keep the SDK's local catalogue current.

The catalogue is a DuckDB file in the SDK cache directory. :func:`sync` downloads a
release from the public bucket and builds the catalogue from it. :func:`import_release`
builds the catalogue from release files that are already on disk.

Profiles:

* ``"slim"``: the ``bridges``, ``entities`` and ``redirects`` tables. These answer
  every lookup except alias search.
* ``"full"``: every CSV table in the release.

``with_aliases=True`` adds the ``aliases`` table to the slim profile, which improves
name search.
"""

from __future__ import annotations

import hashlib
import logging
import shutil
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from reep import _historical_v4, _layouts, _store, _v4, changelog
from reep._version import __version__
from reep.config import Settings
from reep.errors import (
    ChecksumMismatchError,
    ConfigError,
    NotFoundError,
    ReplayError,
    UnsupportedReleaseError,
)
from reep.release import (
    ReleaseClient,
    ReleaseManifest,
    bind_register_schema,
    sha256_file,
    validate_stamp,
    with_source_manifest,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping
    from pathlib import Path
    from typing import Any

    import duckdb

    from reep.release import ProgressCallback

__all__ = [
    "MAX_REPLAY_STEPS",
    "PROFILES",
    "CatalogState",
    "SyncResult",
    "import_release",
    "local_fingerprint",
    "profile_tables",
    "replay_change_feed",
    "state",
    "sync",
]

logger = logging.getLogger(__name__)

#: The catalogue profiles.
PROFILES: tuple[str, ...] = ("slim", "full")

#: The most releases that one sync replays before it downloads a snapshot.
MAX_REPLAY_STEPS = 30

_TABLE_ROLES = frozenset({"canonical_csv", "overlay"})
_METHODS = frozenset({"auto", "snapshot", "replay"})
_SDK_SOURCES = frozenset({"download", "import", "replay"})
_DERIVED_TABLES = frozenset({"entity_search", "release_metadata"})


@dataclass(frozen=True, slots=True)
class SyncResult:
    """What a catalogue sync or import did.

    Attributes:
        path: The catalogue file.
        profile: The catalogue profile.
        method: ``"snapshot"``, ``"replay"``, ``"up_to_date"`` or ``"import"``.
        stamp_before: The release stamp before the sync, if a catalogue existed.
        stamp_after: The release stamp after the sync.
        downloaded_bytes: The number of bytes downloaded.
        seconds: How long the sync took.
        notes: Information about the sync, for example why it did not replay the
            changelog.
    """

    path: Path
    profile: str
    method: str
    stamp_before: str | None
    stamp_after: str | None
    downloaded_bytes: int
    seconds: float
    notes: tuple[str, ...] = ()

    @property
    def changed(self) -> bool:
        """Return ``True`` when the sync changed the catalogue."""
        return self.method != "up_to_date"


@dataclass(frozen=True, slots=True)
class CatalogState:
    """The state of the local catalogue file.

    Attributes:
        path: The catalogue file.
        stamp: The release stamp.
        profile: The profile.
        source: How the catalogue was built.
        tables: The tables in the catalogue.
        built_at: When the catalogue was built.
        bridge_attributes_stamp: The release that the bridge ``rung`` and
            ``upstream_status`` values come from.
        import_fingerprint: For an imported catalogue, a digest of the source
            files' names, sizes and modification times.
    """

    path: Path
    stamp: str | None
    profile: str | None
    source: str | None
    tables: tuple[str, ...]
    built_at: str | None
    bridge_attributes_stamp: str | None
    import_fingerprint: str | None = None
    schema_version: str | None = None
    manifest_sha256: str | None = None
    layout: str | None = None


def state(settings: Settings | None = None) -> CatalogState | None:
    """Return the state of the local catalogue, or ``None`` if there is none.

    Args:
        settings: The settings; read from the environment when ``None``.

    Returns:
        The state, or ``None``.
    """
    settings = settings or Settings.from_env()
    path = settings.catalog_path
    if not path.is_file():
        return None
    con = _store.connect(path, read_only=True)
    try:
        meta = _store.read_metadata(con)
        tables = tuple(sorted(_store.table_names(con)))
    finally:
        con.close()
    return CatalogState(
        path=path,
        stamp=meta.get(_store.META_STAMP),
        profile=meta.get(_store.META_PROFILE),
        source=meta.get(_store.META_SOURCE),
        tables=tables,
        built_at=meta.get(_store.META_BUILT_AT),
        bridge_attributes_stamp=meta.get(_store.META_BRIDGE_ATTRS),
        import_fingerprint=meta.get(_store.META_IMPORT_FINGERPRINT),
        schema_version=meta.get(_store.META_SCHEMA),
        manifest_sha256=meta.get(_store.META_MANIFEST_HASH),
        layout=meta.get(_store.META_LAYOUT),
    )


def local_fingerprint(source: Path) -> str:
    """Return a digest of the release files in a directory.

    The digest covers each file's name, size and modification time. It changes
    when a file is added, removed or replaced.

    Args:
        source: The directory.

    Returns:
        The hex digest.
    """
    digest = hashlib.sha256()
    for directory in (source, source / "csv"):
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*.csv.gz")) + sorted(
            directory.glob("release.json")
        ):
            info = path.stat()
            digest.update(f"{path.name}:{info.st_size}:{info.st_mtime_ns};".encode())
    return digest.hexdigest()


def profile_tables(
    manifest: ReleaseManifest, profile: str, *, with_aliases: bool = False
) -> list[str]:
    """Return the tables of a profile that the release has.

    Args:
        manifest: The release manifest.
        profile: ``"slim"`` or ``"full"``.
        with_aliases: Add the ``aliases`` table to the slim profile.

    Returns:
        The table names.
    """
    _check_profile(profile)
    if profile == "full":
        return [
            name
            for name in manifest.tables
            if (entry := manifest.table_file(name)) is not None
            and (entry.role in _TABLE_ROLES or entry.role is None)
        ]
    tables = list(_store.SLIM_TABLES)
    # history() and current() read the ID history wherever the release has one.
    if manifest.table_file("id_history") is not None:
        tables.append("id_history")
    if with_aliases and manifest.unpublished_lifecycle:
        tables.extend(["provider_aliases", "overlay_aliases"])
    elif with_aliases and manifest.table_file("aliases") is not None:
        tables.append("aliases")
    return tables


def sync(
    profile: str | None = None,
    *,
    stamp: str | None = None,
    with_aliases: bool | None = None,
    method: str = "auto",
    force: bool = False,
    keep_downloads: bool = False,
    max_replay_steps: int = MAX_REPLAY_STEPS,
    settings: Settings | None = None,
    client: ReleaseClient | None = None,
    progress: Callable[[str, int, int | None], None] | None = None,
) -> SyncResult:
    """Bring the local catalogue to a release.

    When a catalogue exists, the sync first tries to replay the changelog chain from
    the catalogue's release to the target release. The replay downloads the
    changelogs and the small tables again, and keeps the 158 MB bridges file off
    the network. When the replay is not possible, the sync downloads a snapshot;
    ``SyncResult.notes`` says why.

    Args:
        profile: ``"slim"`` or ``"full"``. ``None`` keeps the current catalogue's
            profile, or uses ``"slim"`` when there is no catalogue.
        stamp: The release to sync to; ``None`` means the current release.
        with_aliases: Add aliases to a slim catalogue. ``None`` keeps the current
            choice.
        method: ``"auto"`` (replay when possible, else snapshot), ``"snapshot"``
            or ``"replay"`` (replay or raise ``ReplayError``).
        force: Rebuild the catalogue from a snapshot even when it is current.
        keep_downloads: Keep the downloaded release files after the build.
        max_replay_steps: The most releases that one replay walks back.
        settings: The settings; read from the environment when ``None``.
        client: The release client to use.
        progress: Called with ``(file_name, bytes_done, bytes_total)``.

    Returns:
        What the sync did.

    Raises:
        ConfigError: If ``profile`` or ``method`` is not valid.
        NetworkError: If a download fails.
        ChecksumMismatchError: If a file does not match the manifest.
        ReplayError: If ``method`` is ``"replay"`` and the replay is not possible.
        UnsupportedReleaseError: If the release format is not supported.
    """
    started = time.monotonic()
    if method not in _METHODS:
        raise ConfigError(
            f"Unknown sync method {method!r}.",
            hint="Use 'auto', 'snapshot' or 'replay'.",
        )
    settings = settings or Settings.from_env()
    before = state(settings)
    chosen_profile = profile or (before.profile if before else None) or "slim"
    _check_profile(chosen_profile)
    aliases = (
        with_aliases
        if with_aliases is not None
        else bool(before and "aliases" in before.tables)
    )
    notes: list[str] = []
    downloaded = 0
    with _client(client, settings) as rc:
        manifest = rc.manifest(stamp)
        wanted = profile_tables(manifest, chosen_profile, with_aliases=aliases)
        _check_existing_identity(before, manifest)
        if (
            method == "replay"
            and manifest.unpublished_lifecycle
            and (
                before is None
                or before.stamp == manifest.stamp
                or manifest.schema_version != _v4.SCHEMA
            )
        ):
            raise ReplayError("v4 download replay is unavailable; use a snapshot.")
        if (
            not force
            and before is not None
            and before.stamp == manifest.stamp
            and (
                not manifest.unpublished_lifecycle
                or before.manifest_sha256 == manifest.identity_sha256
            )
            and before.profile == chosen_profile
            and set(wanted) <= set(before.tables)
        ):
            return SyncResult(
                path=settings.catalog_path,
                profile=chosen_profile,
                method="up_to_date",
                stamp_before=before.stamp,
                stamp_after=manifest.stamp,
                downloaded_bytes=0,
                seconds=time.monotonic() - started,
            )
        if method != "snapshot" and not force:
            blocker = _replay_blocker(before, manifest, chosen_profile, wanted)
            if blocker is not None and method == "replay":
                raise ReplayError(f"Cannot replay: {blocker}.")
            if blocker is None and before is not None:
                replay_cls = (
                    _V4Replay if manifest.schema_version == _v4.SCHEMA else _Replay
                )
                attempt = replay_cls(
                    rc,
                    manifest,
                    before,
                    wanted,
                    settings=settings,
                    profile=chosen_profile,
                    max_steps=max_replay_steps,
                    progress=progress,
                )
                try:
                    steps = attempt.run()
                except ReplayError as exc:
                    downloaded += attempt.downloaded
                    if method == "replay":
                        raise
                    logger.info("Replay not possible (%s); downloading a snapshot", exc)
                    notes.append(f"snapshot instead of replay: {exc.message}")
                else:
                    return SyncResult(
                        path=settings.catalog_path,
                        profile=chosen_profile,
                        method="replay",
                        stamp_before=before.stamp,
                        stamp_after=manifest.stamp,
                        downloaded_bytes=attempt.downloaded,
                        seconds=time.monotonic() - started,
                        notes=(f"replayed {steps} changelog(s)",),
                    )
                finally:
                    if not keep_downloads:
                        attempt.remove_downloads()
            elif blocker is not None and before is not None:
                notes.append(f"snapshot: {blocker}")
        downloaded += _snapshot(
            rc,
            manifest,
            wanted,
            settings=settings,
            profile=chosen_profile,
            keep_downloads=keep_downloads,
            progress=progress,
        )
    return SyncResult(
        path=settings.catalog_path,
        profile=chosen_profile,
        method="snapshot",
        stamp_before=before.stamp if before else None,
        stamp_after=manifest.stamp,
        downloaded_bytes=downloaded,
        seconds=time.monotonic() - started,
        notes=tuple(notes),
    )


def _check_existing_identity(
    before: CatalogState | None, manifest: ReleaseManifest
) -> None:
    """Preserve one immutable descriptor identity per observed release stamp."""
    if (
        before is not None
        and before.stamp == manifest.stamp
        and before.manifest_sha256 is not None
        and before.manifest_sha256 != manifest.identity_sha256
    ):
        raise UnsupportedReleaseError(
            "A release descriptor changed under the same stamp."
        )


def _replay_blocker(
    before: CatalogState | None,
    target: ReleaseManifest,
    profile: str,
    wanted: list[str],
) -> str | None:
    """Return why a replay is not possible, or ``None`` when it is."""
    if target.layout == _historical_v4.LAYOUT:
        return "v4 download replay is unavailable"
    if (layout := _layouts.get(target.schema_version)) is not None:
        return f"{layout.label} releases publish no change feed"
    if before is None:
        return "there is no local catalogue"
    if before.stamp is None:
        return "the local catalogue has no release stamp"
    if (
        before.schema_version != target.schema_version
        or before.layout == _historical_v4.LAYOUT
    ):
        return "replay cannot cross release schemas"
    if before.source not in _SDK_SOURCES:
        return "the local catalogue was not built by the SDK"
    if before.profile != profile:
        return "the profile changed"
    derived = _DERIVED_TABLES | ({"aliases"} if target.unpublished_lifecycle else set())
    data_tables = set(before.tables) - derived
    if set(wanted) != data_tables:
        return "the table set changed"
    if target.schema_version == _v4.SCHEMA:
        if _v4.stamp_order(target.stamp) <= _v4.stamp_order(before.stamp):
            return "the target release is not newer than the local catalogue"
    elif target.stamp <= before.stamp:
        return "the target release is not newer than the local catalogue"
    if target.table_file("bridges") is None:
        return "the release has no bridges table"
    return None


def import_release(
    source: Path,
    *,
    profile: str = "slim",
    with_aliases: bool = False,
    stamp: str | None = None,
    settings: Settings | None = None,
    client: ReleaseClient | None = None,
) -> SyncResult:
    """Build the local catalogue from release files that are already on disk.

    The directory can hold the files flat (``bridges.csv.gz``) or in a ``csv/``
    subdirectory, as in the release. The import checks the files against a
    manifest:

    * a ``release.json`` in the directory, when there is one; otherwise
    * the manifest of ``stamp`` from the release bucket, when ``stamp`` is given.

    Without a manifest, the files are not checked and the catalogue has no stamp,
    so a later :func:`sync` downloads a full snapshot.

    Args:
        source: The directory with the release files.
        profile: ``"slim"`` or ``"full"``.
        with_aliases: Add the aliases table to a slim catalogue.
        stamp: The release the files come from, used to fetch its manifest.
        settings: The settings; read from the environment when ``None``.
        client: The release client to use when ``stamp`` is given.

    Returns:
        What the import did.

    Raises:
        ConfigError: If the directory lacks a required table.
        ChecksumMismatchError: If a file does not match the manifest.
        UnsupportedReleaseError: If the release format is not supported.
    """
    started = time.monotonic()
    _check_profile(profile)
    settings = settings or Settings.from_env()
    if not source.is_dir():
        raise ConfigError(f"{source} is not a directory.")
    before = state(settings)
    manifest: ReleaseManifest | None = None
    local_manifest = source / "release.json"
    if local_manifest.is_file():
        if local_manifest.stat().st_size > _v4.METADATA_LIMIT:
            raise UnsupportedReleaseError("Release descriptor exceeds metadata bound.")
        body = local_manifest.read_bytes()
        manifest = ReleaseManifest.from_json(_v4.loads(body, "release.json"))
        manifest = replace(manifest, identity_sha256=hashlib.sha256(body).hexdigest())
        if manifest.unpublished_lifecycle:
            if len(body) > _v4.METADATA_LIMIT:
                raise UnsupportedReleaseError(
                    "Release descriptor exceeds metadata bound."
                )
            raw_manifest = source / "manifest.json"
            if (
                not raw_manifest.is_file()
                or raw_manifest.stat().st_size > _v4.METADATA_LIMIT
            ):
                raise UnsupportedReleaseError(
                    "v4 import requires the bound manifest.json."
                )
            manifest = with_source_manifest(manifest, raw_manifest.read_bytes())
            if (layout := _layouts.get(manifest.schema_version)) is not None:
                schema = source / "schema.json"
                if not schema.is_file() or schema.stat().st_size > _v4.METADATA_LIMIT:
                    raise UnsupportedReleaseError(
                        f"A {layout.label} import requires the bound schema.json."
                    )
                manifest = bind_register_schema(manifest, schema.read_bytes())
        if stamp is not None and manifest.stamp != stamp:
            raise ConfigError(
                f"{local_manifest} is for release {manifest.stamp}, not {stamp}."
            )
    elif stamp is not None:
        validate_stamp(stamp)
        with _client(client, settings) as rc:
            manifest = rc.manifest(stamp)
    if manifest is not None:
        _check_existing_identity(before, manifest)
    files = _local_tables(source)
    if manifest is not None:
        wanted = [
            t
            for t in profile_tables(manifest, profile, with_aliases=with_aliases)
            if manifest.unpublished_lifecycle or t in files or t in _store.SLIM_TABLES
        ]
    else:
        wanted = list(_store.SLIM_TABLES)
        if profile == "full":
            wanted = sorted(files)
        elif with_aliases and "aliases" in files:
            wanted.append("aliases")
    missing = [t for t in wanted if t not in files]
    if missing:
        raise ConfigError(
            f"{source} lacks {', '.join(f'{t}.csv.gz' for t in missing)}.",
            hint="Download the tables from https://reep.football/downloads.",
        )
    tables = {t: files[t] for t in wanted}
    expected_rows: dict[str, int] = {}
    if manifest is not None:
        for table, path in tables.items():
            entry = manifest.table_file(table)
            if entry is None:
                raise UnsupportedReleaseError(
                    f"Release {manifest.stamp} does not list {table}.csv.gz."
                )
            actual = sha256_file(path)
            if actual != entry.sha256 or path.stat().st_size != entry.size:
                raise ChecksumMismatchError(
                    f"{path} does not match release {manifest.stamp} "
                    f"(SHA-256 {actual}, expected {entry.sha256}).",
                    hint="Check that every file comes from the same release.",
                )
            if entry.rows is not None:
                expected_rows[table] = entry.rows
        if manifest.layout == _historical_v4.LAYOUT:
            for alias in _historical_v4.ALIASES:
                if alias in files:
                    entry = manifest.file(f"csv/{alias}.csv.gz")
                    alias_path = files[alias]
                    actual = sha256_file(alias_path)
                    if (
                        actual != entry.sha256
                        or alias_path.stat().st_size != entry.size
                    ):
                        raise ChecksumMismatchError(
                            f"{alias_path} does not match release {manifest.stamp} "
                            f"(SHA-256 {actual}, expected {entry.sha256}).",
                            hint="Check that every file comes from the same release.",
                        )
    else:
        logger.warning(
            "No release manifest for %s; the files are not checked and the "
            "catalogue has no release stamp.",
            source,
        )
    _store.build_store(
        _store.StoreSpec(
            tables=tables,
            stamp=manifest.stamp if manifest else None,
            schema_version=manifest.schema_version if manifest else None,
            layout=manifest.layout if manifest else None,
            profile=profile,
            source="import",
            generated_at=manifest.generated_at if manifest else None,
            tier=manifest.tier if manifest else None,
            expected_rows=expected_rows,
            extra_meta={
                _store.META_IMPORT_FINGERPRINT: local_fingerprint(source),
                **_manifest_metadata(manifest),
            },
        ),
        settings.catalog_path,
    )
    notes = () if manifest else ("files not checked: no release manifest",)
    return SyncResult(
        path=settings.catalog_path,
        profile=profile,
        method="import",
        stamp_before=before.stamp if before else None,
        stamp_after=manifest.stamp if manifest else None,
        downloaded_bytes=0,
        seconds=time.monotonic() - started,
        notes=notes,
    )


def _manifest_metadata(manifest: ReleaseManifest | None) -> dict[str, str]:
    if manifest is None:
        return {}
    result = (
        {_store.META_MANIFEST_HASH: manifest.identity_sha256}
        if manifest.identity_sha256
        else {}
    )
    if manifest.schema_version == _v4.SCHEMA or _layouts.get(manifest.schema_version):
        source = manifest.raw["source"]
        result.update(
            {
                "publication_channel": "downloads",
                "source_generation_id": source["generation_id"],
                "source_generation_manifest_sha256": source["manifest_sha256"],
                "candidate_sha256": manifest.raw["candidate_sha256"],
                "policy_sha256": manifest.raw["policy_sha256"],
            }
        )
    return result


def _snapshot(
    rc: ReleaseClient,
    manifest: ReleaseManifest,
    tables: list[str],
    *,
    settings: Settings,
    profile: str,
    keep_downloads: bool,
    progress: Callable[[str, int, int | None], None] | None,
) -> int:
    download_dir = settings.downloads_dir / manifest.stamp
    paths: dict[str, Path] = {}
    expected_rows: dict[str, int] = {}
    downloaded = 0
    for table in tables:
        entry = manifest.table_file(table)
        if entry is None:
            raise UnsupportedReleaseError(
                f"Release {manifest.stamp} has no {table} table."
            )
        paths[table] = rc.download(
            entry,
            download_dir / entry.name,
            progress=_named(progress, entry.name),
        )
        downloaded += entry.size
        if entry.rows is not None:
            expected_rows[table] = entry.rows
    _store.build_store(
        _store.StoreSpec(
            tables=paths,
            stamp=manifest.stamp,
            schema_version=manifest.schema_version,
            layout=manifest.layout,
            profile=profile,
            source="download",
            generated_at=manifest.generated_at,
            tier=manifest.tier,
            expected_rows=expected_rows,
            extra_meta=_manifest_metadata(manifest),
        ),
        settings.catalog_path,
    )
    if not keep_downloads:
        shutil.rmtree(download_dir, ignore_errors=True)
    return downloaded


_PROVIDER_BUCKET_FALLBACK: dict[str, str] = {
    "opta": "OPTA",
    "whoscored": "OPTA",
    "espn": "OPTA",
    "fotmob": "OPTA",
    "fpl": "OPTA",
    "second_spectrum": "OPTA",
    "kicker": "OPTA",
    "fbref": "OPTA",
    "transfermarkt": "TM",
    "soccerdonna": "TM",
    "sportmonks": "SPORTMONKS",
    "sofifa": "SPORTMONKS",
    "wyscout": "WYSCOUT",
    "statsbomb": "STATSBOMB",
    "jleague": "JLEAGUE",
    "worldfootball": "WORLDFOOTBALL",
}


def _apply_v4_change_feed_to_con(
    con: duckdb.DuckDBPyConnection, feed: Mapping[str, Any]
) -> None:
    """Apply a v4 replayable change feed onto an open DuckDB store."""
    status = str(feed.get("status") or "")
    if status == "unavailable":
        reason = str(feed.get("reason") or "missing_prior_baseline")
        raise ReplayError(f"v4 download replay is unavailable: {reason}")
    if status not in {"ready", "available"}:
        raise ReplayError(f"Unsupported v4 change feed status: {status!r}")

    tables = _store.table_names(con)
    alias_has_is_primary = False
    if "aliases" in tables:
        alias_cols = {str(r[0]) for r in con.execute("DESCRIBE aliases").fetchall()}
        alias_has_is_primary = "is_primary" in alias_cols
    pages_raw = feed.get("pages")
    if isinstance(pages_raw, list) and pages_raw:
        pages: list[Mapping[str, Any]] = [p for p in pages_raw if isinstance(p, dict)]
    else:
        events_raw = feed.get("events")
        events_list = (
            [e for e in events_raw if isinstance(e, dict)]
            if isinstance(events_raw, list)
            else []
        )
        if not events_list:
            for key, mapped_type in (
                ("minted_entities", "entity_added"),
                ("bridge_attachments", "bridge_added"),
                ("bridge_detachments", "bridge_removed"),
                ("redirects", "redirect_added"),
                ("dob_updates", "dob_updates"),
                ("scoreline_updates", "scoreline_updates"),
            ):
                section = feed.get(key)
                if isinstance(section, list):
                    for item in section:
                        if isinstance(item, dict):
                            events_list.append(
                                {
                                    "type": item.get("type")
                                    or item.get("op")
                                    or mapped_type,
                                    **item,
                                }
                            )
        pages = [
            {
                "page_index": 0,
                "cursor": "page:0000",
                "next_cursor": None,
                "has_more": False,
                "events": events_list,
            }
        ]

    expected_cursor: str | None = None
    last_seq = 0
    for idx, page in enumerate(pages):
        cursor = page.get("cursor")
        if (
            idx > 0
            and expected_cursor is not None
            and isinstance(cursor, str)
            and cursor != expected_cursor
        ):
            raise ReplayError(
                f"v4 change feed cursor discontinuity at page {idx}: "
                f"expected {expected_cursor}, got {cursor}"
            )
        events = page.get("events")
        if not isinstance(events, list):
            raise ReplayError("v4 change feed page has no events list")
        for ev in events:
            if not isinstance(ev, dict):
                raise ReplayError("v4 change feed event is not an object")
            seq = ev.get("seq")
            if isinstance(seq, int):
                if seq <= last_seq:
                    raise ReplayError(
                        f"v4 change feed sequence out of order: {seq} <= {last_seq}"
                    )
                last_seq = seq
            etype = str(ev.get("type") or ev.get("op") or "")
            if etype in {"entity_added", "minted_entities"}:
                raw_ent = ev.get("entity")
                ent: Mapping[str, Any] = raw_ent if isinstance(raw_ent, dict) else ev
                rid = str(
                    ent.get("reep_id")
                    or ent.get("entity_id")
                    or ev.get("reep_id")
                    or ev.get("entity_id")
                    or ""
                )
                entity_type = str(
                    ent.get("entity_type") or ev.get("entity_type") or "person"
                )
                canonical_name = str(
                    ent.get("canonical_name")
                    or ent.get("label")
                    or ev.get("canonical_name")
                    or ev.get("label")
                    or rid
                )
                gender = ent.get("gender") or None
                country = ent.get("country") or None
                birth_date = ent.get("birth_date") or None
                birth_date_iso = ent.get("birth_date_iso") or None
                dob_precision = ent.get("dob_precision") or None
                grade = str(ent.get("grade") or "A")
                bucket_count = str(ent.get("bucket_count") or "2")
                corroboration_buckets = ent.get("corroboration_buckets") or None
                metadata_json = ent.get("metadata_json") or None
                updated_at = ent.get("updated_at") or None
                con.execute("DELETE FROM entities WHERE reep_id = ?", [rid])
                ent_sql = (
                    "INSERT INTO entities VALUES "
                    "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, NULL)"
                )
                con.execute(
                    ent_sql,
                    [
                        rid,
                        entity_type,
                        canonical_name,
                        gender,
                        country,
                        birth_date,
                        birth_date_iso,
                        dob_precision,
                        grade,
                        bucket_count,
                        corroboration_buckets,
                        metadata_json,
                        updated_at,
                        canonical_name,
                        grade,
                        bucket_count,
                    ],
                )
            elif etype == "entity_withdrawn":
                rid = str(ev.get("reep_id") or ev.get("entity_id") or "")
                con.execute("DELETE FROM entities WHERE reep_id = ?", [rid])
                if "bridges" in tables and rid:
                    con.execute("DELETE FROM bridges WHERE reep_id = ?", [rid])
                if "redirects" in tables and rid:
                    con.execute(
                        "DELETE FROM redirects WHERE from_id = ? OR to_id = ?",
                        [rid, rid],
                    )
                if "overlay_links" in tables:
                    con.execute("DELETE FROM overlay_links WHERE reep_id = ?", [rid])
                if "overlay_aliases" in tables:
                    con.execute("DELETE FROM overlay_aliases WHERE reep_id = ?", [rid])
                if "provider_aliases" in tables:
                    con.execute("DELETE FROM provider_aliases WHERE reep_id = ?", [rid])
                if "aliases" in tables:
                    con.execute("DELETE FROM aliases WHERE reep_id = ?", [rid])
            elif etype == "label_changed":
                rid = str(ev.get("reep_id") or ev.get("entity_id") or "")
                raw_after = ev.get("after")
                after: Mapping[str, Any] | None = (
                    raw_after if isinstance(raw_after, dict) else None
                )
                new_label = str(
                    (after.get("canonical_name") if after else None)
                    or (after.get("label") if after else None)
                    or ev.get("current_label")
                    or ev.get("new_label")
                    or ev.get("canonical_name")
                    or ""
                )
                lbl_sql = (
                    "UPDATE entities SET canonical_name = ?, label = ? "
                    "WHERE reep_id = ?"
                )
                con.execute(lbl_sql, [new_label, new_label, rid])
                if "aliases" in tables:
                    if alias_has_is_primary:
                        alias_sql = (
                            "UPDATE aliases SET alias = ? "
                            "WHERE reep_id = ? AND is_primary = true"
                        )
                        con.execute(alias_sql, [new_label, rid])
                    else:
                        raw_before = ev.get("before")
                        before_map: Mapping[str, Any] | None = (
                            raw_before if isinstance(raw_before, dict) else None
                        )
                        old_label = str(
                            (before_map.get("canonical_name") if before_map else None)
                            or (before_map.get("label") if before_map else None)
                            or ev.get("previous_label")
                            or ""
                        )
                        if old_label:
                            alias_upd_sql = (
                                "UPDATE aliases SET alias = ? "
                                "WHERE reep_id = ? AND alias = ?"
                            )
                            con.execute(alias_upd_sql, [new_label, rid, old_label])
            elif etype in {"bridge_added", "bridge_repointed", "bridge_attachments"}:
                raw_after_br = ev.get("after")
                raw_br = ev.get("bridge")
                br: Mapping[str, Any] = (
                    raw_after_br
                    if isinstance(raw_after_br, dict)
                    else (raw_br if isinstance(raw_br, dict) else ev)
                )
                provider = str(br.get("provider") or ev.get("provider") or "")
                namespace = str(br.get("namespace") or ev.get("namespace") or "default")
                external_id = str(br.get("external_id") or ev.get("external_id") or "")
                reep_id = str(
                    br.get("reep_id")
                    or br.get("entity_id")
                    or ev.get("to_reep_id")
                    or ev.get("new_reep_id")
                    or ev.get("reep_id")
                    or ev.get("entity_id")
                    or ""
                )
                existing_br = con.execute(
                    "SELECT entity_type, independence_bucket, route_scope, rule_id, "
                    "confidence, attached_at, rung, upstream_status FROM bridges "
                    "WHERE provider = ? AND namespace = ? AND external_id = ? LIMIT 1",
                    [provider, namespace, external_id],
                ).fetchone()
                entity_type = str(
                    br.get("entity_type")
                    or ev.get("entity_type")
                    or (existing_br[0] if existing_br and existing_br[0] else None)
                    or "person"
                )
                raw_bucket = (
                    br.get("independence_bucket")
                    if br.get("independence_bucket") is not None
                    else (
                        ev.get("independence_bucket")
                        if ev.get("independence_bucket") is not None
                        else (existing_br[1] if existing_br else None)
                    )
                )
                ind_bucket = (
                    str(raw_bucket)
                    if raw_bucket is not None
                    else _PROVIDER_BUCKET_FALLBACK.get(provider.lower())
                )
                raw_route = (
                    br.get("route_scope")
                    if br.get("route_scope") is not None
                    else (
                        ev.get("route_scope")
                        if ev.get("route_scope") is not None
                        else (existing_br[2] if existing_br else None)
                    )
                )
                route_scope = str(raw_route) if raw_route is not None else None
                raw_rule = (
                    br.get("rule_id")
                    if br.get("rule_id") is not None
                    else (
                        ev.get("rule_id")
                        if ev.get("rule_id") is not None
                        else (existing_br[3] if existing_br else None)
                    )
                )
                rule_id = str(raw_rule) if raw_rule is not None else None
                raw_conf = (
                    br.get("confidence")
                    if br.get("confidence") is not None
                    else (
                        br.get("confidence_tier")
                        if br.get("confidence_tier") is not None
                        else (
                            ev.get("confidence")
                            if ev.get("confidence") is not None
                            else (
                                ev.get("confidence_tier")
                                if ev.get("confidence_tier") is not None
                                else (existing_br[4] if existing_br else None)
                            )
                        )
                    )
                )
                confidence = str(raw_conf) if raw_conf is not None else None
                attached_at = (
                    br.get("attached_at")
                    or br.get("last_confirmed_release")
                    or br.get("first_seen_release")
                    or ev.get("attached_at")
                    or (existing_br[5] if existing_br else None)
                )
                rung = (
                    br.get("rung")
                    or ev.get("rung")
                    or (existing_br[6] if existing_br else None)
                )
                upstream_status = (
                    br.get("upstream_status")
                    or ev.get("upstream_status")
                    or (existing_br[7] if existing_br else None)
                )
                br_del_sql = (
                    "DELETE FROM bridges "
                    "WHERE provider = ? AND namespace = ? AND external_id = ?"
                )
                br_ins_sql = (
                    "INSERT INTO bridges VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                )
                con.execute(br_del_sql, [provider, namespace, external_id])
                con.execute(
                    br_ins_sql,
                    [
                        reep_id,
                        provider,
                        namespace,
                        external_id,
                        entity_type,
                        ind_bucket,
                        route_scope,
                        rule_id,
                        confidence,
                        attached_at,
                        rung,
                        upstream_status,
                    ],
                )
            elif etype in {"bridge_removed", "bridge_detachments"}:
                provider = str(ev.get("provider") or "")
                namespace = str(ev.get("namespace") or "default")
                external_id = str(ev.get("external_id") or "")
                br_del_sql = (
                    "DELETE FROM bridges "
                    "WHERE provider = ? AND namespace = ? AND external_id = ?"
                )
                con.execute(br_del_sql, [provider, namespace, external_id])
            elif etype in {"redirect_added", "redirects"}:
                raw_red = ev.get("redirect")
                red: Mapping[str, Any] = raw_red if isinstance(raw_red, dict) else ev
                from_id = str(
                    red.get("from_id")
                    or red.get("from_reep_id")
                    or red.get("old_reep_id")
                    or ev.get("from_id")
                    or ev.get("from_reep_id")
                    or ev.get("old_reep_id")
                    or ""
                )
                to_id = str(
                    red.get("to_id")
                    or red.get("to_reep_id")
                    or red.get("new_reep_id")
                    or ev.get("to_id")
                    or ev.get("to_reep_id")
                    or ev.get("new_reep_id")
                    or ""
                )
                reason = str(red.get("reason") or ev.get("reason") or "merged")
                created_at = (
                    red.get("created_at")
                    or red.get("redirected_at")
                    or ev.get("redirected_at")
                    or None
                )
                con.execute("DELETE FROM redirects WHERE from_id = ?", [from_id])
                con.execute(
                    "INSERT INTO redirects VALUES (?, ?, ?, ?)",
                    [from_id, to_id, reason, created_at],
                )
            elif etype in {"redirect_withdrawn", "redirect_removed"}:
                raw_red_w = ev.get("redirect")
                red_w: Mapping[str, Any] = (
                    raw_red_w if isinstance(raw_red_w, dict) else ev
                )
                from_id = str(
                    red_w.get("from_id")
                    or red_w.get("from_reep_id")
                    or red_w.get("old_reep_id")
                    or ev.get("from_id")
                    or ev.get("from_reep_id")
                    or ev.get("old_reep_id")
                    or ""
                )
                if "redirects" in tables and from_id:
                    con.execute("DELETE FROM redirects WHERE from_id = ?", [from_id])
            elif etype in {"dob_updates", "dob_changed"}:
                rid = str(ev.get("reep_id") or "")
                new_dob = (
                    ev.get("new_birth_date_iso")
                    or ev.get("birth_date_iso")
                    or ev.get("birth_date")
                )
                new_prec = ev.get("dob_precision")
                if rid:
                    con.execute(
                        "UPDATE entities SET birth_date = ?, birth_date_iso = ?, "
                        "dob_precision = COALESCE(?, dob_precision) "
                        "WHERE reep_id = ?",
                        [new_dob, new_dob, new_prec, rid],
                    )
            elif etype in {"scoreline_updates", "scoreline_changed"}:
                mid = str(ev.get("match_id") or ev.get("reep_id") or "")
                h_score = ev.get("new_home_score", ev.get("home_score"))
                a_score = ev.get("new_away_score", ev.get("away_score"))
                if "matches" in tables and mid:
                    con.execute(
                        "UPDATE matches SET home_score = ?, away_score = ? "
                        "WHERE reep_id = ?",
                        [
                            str(h_score) if h_score is not None else None,
                            str(a_score) if a_score is not None else None,
                            mid,
                        ],
                    )
            else:
                raise ReplayError(f"Unsupported v4 change feed event type: {etype!r}")
        next_cursor = page.get("next_cursor")
        expected_cursor = next_cursor if isinstance(next_cursor, str) else None
        has_more = bool(page.get("has_more", expected_cursor is not None))
        if not has_more and idx + 1 < len(pages):
            raise ReplayError("v4 change feed has trailing pages after final page")


def replay_change_feed(
    feed: Mapping[str, Any],
    *,
    settings: Settings | None = None,
) -> SyncResult:
    """Replay a parsed v4 ``reep-change-feed/v1`` document onto the local catalogue."""
    started = time.monotonic()
    settings = settings or Settings.from_env()
    before = state(settings)
    if before is None or before.stamp is None:
        raise ReplayError("Cannot replay: there is no local catalogue.")
    if before.schema_version != _v4.SCHEMA:
        raise ReplayError("v4 change feed replay requires a v4 local catalogue.")

    status = str(feed.get("status") or "")
    if status == "unavailable":
        reason = str(feed.get("reason") or "missing_prior_baseline")
        raise ReplayError(f"v4 download replay is unavailable: {reason}")

    from_stamp = str(feed.get("previous_release") or feed.get("from_release") or "")
    to_stamp = str(feed.get("current_release") or feed.get("to_release") or "")
    if from_stamp != before.stamp:
        raise ReplayError(
            f"v4 change feed starts at {from_stamp!r}, expected {before.stamp!r}."
        )
    validate_stamp(to_stamp)
    if _v4.stamp_order(to_stamp) <= _v4.stamp_order(before.stamp):
        raise ReplayError("The target release is not newer than the local catalogue.")

    target_manifest_hash = (
        feed.get("manifest_sha256")
        or feed.get("target_manifest_sha256")
        or feed.get("identity_sha256")
    )
    resolved_manifest_hash = (
        str(target_manifest_hash)
        if isinstance(target_manifest_hash, str) and target_manifest_hash
        else None
    )

    dest = settings.catalog_path
    tmp = dest.with_name(f".{dest.name}.{uuid.uuid4().hex}.tmp")
    try:
        shutil.copyfile(dest, tmp)
        con = _store.connect(tmp, read_only=False)
        try:
            _apply_v4_change_feed_to_con(con, feed)
            _store.check_store(con, {}, schema_version=_v4.SCHEMA)
            _store.build_entity_search(con)
            _store.write_metadata(
                con,
                {
                    _store.META_STAMP: to_stamp,
                    _store.META_SOURCE: "replay",
                    _store.META_BUILT_AT: _store.now_utc(),
                    _store.META_REPLAYED_FROM: before.stamp,
                    _store.META_REPLAY_STEPS: "1",
                    _store.META_MANIFEST_HASH: resolved_manifest_hash,
                },
            )
            con.execute("CHECKPOINT")
        finally:
            con.close()
        _store.replace_file(tmp, dest)
    finally:
        _store.remove_db_files(tmp)
    return SyncResult(
        path=dest,
        profile=before.profile or "slim",
        method="replay",
        stamp_before=before.stamp,
        stamp_after=to_stamp,
        downloaded_bytes=0,
        seconds=time.monotonic() - started,
        notes=("replayed 1 changelog(s)",),
    )


class _V4Replay:
    """Replay a v4 change feed from the release bucket onto a local v4 catalogue."""

    def __init__(
        self,
        rc: ReleaseClient,
        target: ReleaseManifest,
        before: CatalogState,
        wanted: list[str],
        *,
        settings: Settings,
        profile: str,
        max_steps: int,
        progress: Callable[[str, int, int | None], None] | None,
    ) -> None:
        self.rc = rc
        self.target = target
        self.before = before
        self.wanted = wanted
        self.settings = settings
        self.profile = profile
        self.max_steps = max_steps
        self.progress = progress
        self.downloaded = 0
        self._download_dirs: set[Path] = set()

    def remove_downloads(self) -> None:
        for directory in self._download_dirs:
            shutil.rmtree(directory, ignore_errors=True)

    def run(self) -> int:
        before_stamp = self.before.stamp
        if before_stamp is None:
            raise ReplayError("The local catalogue has no release stamp.")
        try:
            raw = self.rc.fetch_bytes(f"releases/{self.target.stamp}/change_feed.json")
        except NotFoundError as exc:
            raise ReplayError("v4 download replay is unavailable") from exc
        self.downloaded += len(raw)
        feed = _v4.loads(raw, "change_feed.json")
        if not isinstance(feed, dict):
            raise ReplayError("change_feed.json is not a JSON object.")
        if feed.get("status") == "unavailable":
            reason = str(feed.get("reason") or "missing_prior_baseline")
            raise ReplayError(f"v4 download replay is unavailable: {reason}")
        from_stamp = str(feed.get("previous_release") or feed.get("from_release") or "")
        to_stamp = str(feed.get("current_release") or feed.get("to_release") or "")
        if to_stamp != self.target.stamp:
            raise ReplayError(
                f"The change feed of {self.target.stamp} names release {to_stamp}."
            )
        if from_stamp != before_stamp:
            raise ReplayError(
                f"The change feed of {self.target.stamp} starts from {from_stamp}, "
                f"not {before_stamp}."
            )
        dest = self.settings.catalog_path
        tmp = dest.with_name(f".{dest.name}.{uuid.uuid4().hex}.tmp")
        try:
            shutil.copyfile(dest, tmp)
            con = _store.connect(tmp, read_only=False)
            try:
                _apply_v4_change_feed_to_con(con, feed)
                directory = self.settings.downloads_dir / self.target.stamp
                self._download_dirs.add(directory)
                for table in self.wanted:
                    if table in {"entities", "bridges", "redirects"}:
                        continue
                    entry = self.target.table_file(table)
                    if entry is None:
                        raise ReplayError(
                            f"Release {self.target.stamp} has no {table} table."
                        )
                    path = self.rc.download(
                        entry,
                        directory / entry.name,
                        progress=_named(self.progress, entry.name),
                    )
                    self.downloaded += entry.size
                    con.execute(f"DROP TABLE IF EXISTS {table}")
                    _store.load_table(
                        con,
                        table,
                        path,
                        schema_version=self.target.schema_version,
                        layout=self.target.layout,
                    )
                expected_rows = {
                    table: entry.rows
                    for table in self.wanted
                    if (entry := self.target.table_file(table)) is not None
                    and entry.rows is not None
                }
                try:
                    _store.check_store(
                        con,
                        expected_rows,
                        schema_version=self.target.schema_version,
                        layout=self.target.layout,
                    )
                except UnsupportedReleaseError as exc:
                    raise ReplayError(
                        f"The replayed catalogue does not match release "
                        f"{self.target.stamp}: {exc.message}"
                    ) from exc
                _store.build_entity_search(con)
                _store.write_metadata(
                    con,
                    {
                        _store.META_STAMP: self.target.stamp,
                        _store.META_SCHEMA: self.target.schema_version,
                        _store.META_LAYOUT: self.target.layout,
                        _store.META_TIER: self.target.tier,
                        _store.META_GENERATED_AT: self.target.generated_at,
                        _store.META_SDK_VERSION: __version__,
                        _store.META_STORE_VERSION: _store.STORE_VERSION,
                        _store.META_PROFILE: self.profile,
                        _store.META_SOURCE: "replay",
                        _store.META_BUILT_AT: _store.now_utc(),
                        _store.META_BRIDGE_ATTRS: None,
                        _store.META_REPLAYED_FROM: before_stamp,
                        _store.META_REPLAY_STEPS: "1",
                        **_manifest_metadata(self.target),
                    },
                )
                con.execute("CHECKPOINT")
            finally:
                con.close()
            _store.replace_file(tmp, dest)
        finally:
            _store.remove_db_files(tmp)
        return 1


class _Replay:
    """One replay of the changelog chain onto the local catalogue."""

    def __init__(
        self,
        rc: ReleaseClient,
        target: ReleaseManifest,
        before: CatalogState,
        wanted: list[str],
        *,
        settings: Settings,
        profile: str,
        max_steps: int,
        progress: Callable[[str, int, int | None], None] | None,
    ) -> None:
        self.rc = rc
        self.target = target
        self.before = before
        self.wanted = wanted
        self.settings = settings
        self.profile = profile
        self.max_steps = max_steps
        self.progress = progress
        self.downloaded = 0
        self._download_dirs: set[Path] = set()

    def run(self) -> int:
        """Replay the chain and swap the new catalogue in; return the step count."""
        before_stamp = self.before.stamp
        if before_stamp is None:  # pragma: no cover - _replay_blocker checks this
            raise ReplayError("The local catalogue has no release stamp.")
        dest = self.settings.catalog_path
        tmp = dest.with_name(f".{dest.name}.{uuid.uuid4().hex}.tmp")
        try:
            con = _store.connect(tmp, read_only=False)
            try:
                steps = self._build(con, dest, before_stamp)
                con.execute("CHECKPOINT")
            finally:
                con.close()
            _store.replace_file(tmp, dest)
        finally:
            _store.remove_db_files(tmp)
        return steps

    def remove_downloads(self) -> None:
        """Remove the files that the replay downloaded."""
        for directory in self._download_dirs:
            shutil.rmtree(directory, ignore_errors=True)

    def _build(
        self, con: duckdb.DuckDBPyConnection, dest: Path, before_stamp: str
    ) -> int:
        con.execute(f"SET temp_directory = '{_sql_text(str(dest.parent))}'")
        con.execute(f"ATTACH '{_sql_text(str(dest))}' AS old (READ_ONLY)")
        con.execute("CREATE TABLE reep_bridges_work AS SELECT * FROM old.bridges")
        prior_redirects = {
            str(src): str(dst)
            for src, dst in con.execute(
                "SELECT from_id, to_id FROM old.redirects "
                "WHERE reason = 'merged' AND coalesce(to_id, '') <> ''"
            ).fetchall()
        }
        con.execute("DETACH old")
        redirect_steps = self._stage_chain(con, before_stamp)
        for index in reversed(range(len(redirect_steps))):
            changelog.apply_staged_bridge_changes(
                con, "reep_bridges_work", f"reep_step_{index}"
            )
        replayed = prior_redirects
        for events in reversed(redirect_steps):
            replayed = changelog.replay_redirects(replayed, events)
        self._reload_tables(con)
        con.execute(
            "CREATE TABLE bridges AS SELECT * FROM reep_bridges_work "
            "ORDER BY provider, namespace, external_id"
        )
        con.execute("DROP TABLE reep_bridges_work")
        self._check(con, replayed)
        _store.build_entity_search(con)
        _store.write_metadata(
            con,
            {
                _store.META_STAMP: self.target.stamp,
                _store.META_SCHEMA: self.target.schema_version,
                _store.META_TIER: self.target.tier,
                _store.META_GENERATED_AT: self.target.generated_at,
                _store.META_SDK_VERSION: __version__,
                _store.META_STORE_VERSION: _store.STORE_VERSION,
                _store.META_PROFILE: self.profile,
                _store.META_SOURCE: "replay",
                _store.META_BUILT_AT: _store.now_utc(),
                _store.META_BRIDGE_ATTRS: self.before.bridge_attributes_stamp,
                _store.META_REPLAYED_FROM: before_stamp,
                _store.META_REPLAY_STEPS: str(len(redirect_steps)),
            },
        )
        return len(redirect_steps)

    def _stage_chain(
        self, con: duckdb.DuckDBPyConnection, before_stamp: str
    ) -> list[list[dict[str, str]]]:
        """Walk back from the target to the local release; stage each changelog.

        Returns:
            The redirect events of each changelog, newest first.
        """
        bridges = self.target.table_file("bridges")
        budget = bridges.size if bridges is not None else 0
        manifest = self.target
        spent = 0
        redirect_steps: list[list[dict[str, str]]] = []
        while True:
            if len(redirect_steps) >= self.max_steps:
                raise ReplayError(
                    f"The local catalogue is more than {self.max_steps} releases "
                    "behind."
                )
            entry = manifest.files.get("changelog.json.gz")
            if entry is None:
                raise ReplayError(f"Release {manifest.stamp} has no changelog.")
            spent += entry.size
            if spent >= budget:
                raise ReplayError(
                    "The changelog chain is larger than the bridges snapshot."
                )
            directory = self.settings.downloads_dir / manifest.stamp
            self._download_dirs.add(directory)
            path = self.rc.download(
                entry,
                directory / entry.name,
                progress=_named(self.progress, f"{manifest.stamp}/{entry.name}"),
            )
            self.downloaded += entry.size
            log = changelog.Changelog.read(path)
            if log.stamp != manifest.stamp:
                raise ReplayError(
                    f"The changelog of {manifest.stamp} names release {log.stamp}."
                )
            if log.prior_stamp is None:
                raise ReplayError(f"The changelog of {manifest.stamp} has no prior.")
            changelog.stage_bridge_changes(con, log, f"reep_step_{len(redirect_steps)}")
            redirect_steps.append(log.redirect_events)
            if log.prior_stamp == before_stamp:
                return redirect_steps
            if log.prior_stamp < before_stamp:
                raise ReplayError(f"The changelog chain skips release {before_stamp}.")
            try:
                manifest = self.rc.manifest(log.prior_stamp)
            except NotFoundError as exc:
                raise ReplayError(
                    f"Release {log.prior_stamp} is no longer on the release bucket."
                ) from exc

    def _reload_tables(self, con: duckdb.DuckDBPyConnection) -> None:
        directory = self.settings.downloads_dir / self.target.stamp
        self._download_dirs.add(directory)
        for table in self.wanted:
            if table == "bridges":
                continue
            entry = self.target.table_file(table)
            if entry is None:
                raise ReplayError(f"Release {self.target.stamp} has no {table} table.")
            path = self.rc.download(
                entry,
                directory / entry.name,
                progress=_named(self.progress, entry.name),
            )
            self.downloaded += entry.size
            _store.load_table(con, table, path)

    def _check(
        self, con: duckdb.DuckDBPyConnection, replayed_redirects: dict[str, str]
    ) -> None:
        expected_rows = {
            table: entry.rows
            for table in self.wanted
            if (entry := self.target.table_file(table)) is not None
            and entry.rows is not None
        }
        try:
            _store.check_store(con, expected_rows)
        except UnsupportedReleaseError as exc:
            raise ReplayError(
                f"The replayed catalogue does not match release "
                f"{self.target.stamp}: {exc.message}"
            ) from exc
        actual = {
            str(src): str(dst)
            for src, dst in con.execute(
                "SELECT from_id, to_id FROM redirects "
                "WHERE reason = 'merged' AND coalesce(to_id, '') <> ''"
            ).fetchall()
        }
        if actual != replayed_redirects:
            raise ReplayError(
                "The replayed merge redirects do not match the release's redirects."
            )
        orphans = _store.scalar_int(
            con,
            "SELECT count(*) FROM bridges b ANTI JOIN entities e USING (reep_id)",
        )
        if orphans:
            raise ReplayError(
                f"{orphans} replayed bridge(s) name entities that the release lacks."
            )


def _local_tables(source: Path) -> dict[str, Path]:
    found: dict[str, Path] = {}
    for directory in (source, source / "csv"):
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*.csv.gz")):
            name = path.name.removesuffix(".csv.gz")
            if _store.known_tables([name]):
                found.setdefault(name, path)
    return found


def _named(
    progress: Callable[[str, int, int | None], None] | None, name: str
) -> ProgressCallback | None:
    if progress is None:
        return None

    def callback(done: int, total: int | None) -> None:
        progress(name, done, total)

    return callback


def _check_profile(profile: str) -> None:
    if profile not in PROFILES:
        raise ConfigError(
            f"Unknown catalogue profile {profile!r}.",
            hint="Use 'slim' or 'full'.",
        )


@contextmanager
def _client(
    client: ReleaseClient | None, settings: Settings
) -> Iterator[ReleaseClient]:
    """Use the caller's client, or create one and close it afterwards."""
    if client is not None:
        yield client
        return
    with ReleaseClient(settings.releases_url) as owned:
        yield owned


def _sql_text(value: str) -> str:
    return value.replace("'", "''")
