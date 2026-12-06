"""A register 5 bucket: the v4 exporter rows narrowed to the 2026-11-23.1 layout.

The table bytes are the v4 fixture's rows, projected to the register 5 columns. The
``schema.json`` is the real producer file from release 2026-11-23.1; the selector,
descriptor and object keys are synthetic contract input, as in ``V4Bucket``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import duckdb
import httpx

from reep import _layouts, _v4
from reep.release import ReleaseClient
from tests.support.v4_release import encode, sha, unpack

STAMP = "2026-11-23.1"
FIXTURES = Path(__file__).parents[1] / "fixtures"
#: The real descriptor of release 2026-11-23.1, as published.
REAL_DESCRIPTOR = FIXTURES / "register5-release.json"
#: The real schema.json of release 2026-11-23.1, as published.
REAL_SCHEMA = FIXTURES / "register5-schema.json"

OLD = "rt00000000000000"


class V5Bucket:
    descriptor: dict[str, Any]
    selected: dict[str, Any]
    #: The register layout this bucket publishes.
    layout: _layouts.RegisterLayout = _layouts.V5

    def __init__(self, root: Path, *, redirect_to: str | None = None) -> None:
        unpack(root)
        self.root = root
        self.calls: list[str] = []
        self.objects: dict[str, bytes] = {}
        self._narrow(redirect_to)
        self.rebuild()

    def _narrow(self, redirect_to: str | None) -> None:
        """Rewrite every table in the register 5 columns and drop the v4 extras."""
        for name in _v4.FILES - self.layout.files:
            (self.root / name).unlink(missing_ok=True)
        for table in _layouts.V5.tables:
            cols = ", ".join(_layouts.V5.columns[table])
            source = self.root / f"{table}.csv.gz"
            query = (
                f"SELECT {cols} FROM read_csv('{source}', header = true, "
                "all_varchar = true)"
            )
            if table == "redirects" and redirect_to is not None:
                query += f" UNION ALL SELECT '{OLD}', '{redirect_to}'"
            with duckdb.connect(":memory:") as con:
                con.execute(f"CREATE TABLE t AS {query}")
                con.execute(
                    f"COPY t TO '{self.root / f'{table}.parquet'}' (FORMAT PARQUET)"
                )
                con.execute(
                    f"COPY t TO '{source}' (FORMAT CSV, HEADER, COMPRESSION GZIP)"
                )
        (self.root / "schema.json").write_bytes(REAL_SCHEMA.read_bytes())
        (self.root / "LICENSE.txt").write_text("CC0-1.0\n")

    def table_names(self) -> list[str]:
        """Return every table that the bucket publishes."""
        return list(self.layout.tables)

    def write_duckdb(self, stamp: str) -> None:
        path = self.root / "reep-register.duckdb"
        path.unlink(missing_ok=True)
        with duckdb.connect(str(path)) as con:
            for table in self.table_names():
                con.execute(
                    f"CREATE TABLE {table} AS SELECT * FROM read_csv(?, "
                    "header = true, all_varchar = true)",
                    [str(self.root / f"{table}.csv.gz")],
                )
            con.execute("CREATE TABLE release_metadata (key VARCHAR, value VARCHAR)")
            con.executemany(
                "INSERT INTO release_metadata VALUES (?, ?)",
                [
                    ("generated_at", "2026-11-23T01:37:04+00:00"),
                    ("licence", "CC0-1.0"),
                    ("schema_version", self.layout.schema),
                    ("source_generation_id", "synthetic-sdk-fixture"),
                    ("source_stamp", stamp),
                ],
            )

    def rebuild(self, stamp: str = STAMP) -> None:
        self.stamp = stamp
        self.write_duckdb(stamp)
        source = json.loads((self.root / "manifest.json").read_text())
        source["release_tag"] = stamp
        source["release_date"] = stamp.split(".")[0]
        for table, key in self.layout.count_keys.items():
            with duckdb.connect(":memory:") as con:
                row = con.execute(
                    "SELECT count(*) FROM read_parquet(?)",
                    [str(self.root / f"{table}.parquet")],
                ).fetchone()
            assert row is not None
            source[key] = int(row[0])
        inventory = self.layout.files | {
            f"{t}.{ext}" for t in self.table_names() for ext in ("parquet", "csv.gz")
        }
        source["checksums_sha256"] = {
            name: sha((self.root / name).read_bytes())
            for name in sorted(
                inventory - {"manifest.json", "latest.json", "upkeep_ledger.json"}
            )
        }
        (self.root / "manifest.json").write_bytes(encode(source))
        files = {}
        for name in sorted(inventory):
            raw = (self.root / name).read_bytes()
            key = f"releases/{stamp}/objects/synthetic-contract/{name}"
            self.objects[key] = raw
            files[name] = {"key": key, "sha256": sha(raw), "bytes": len(raw)}
        self.descriptor = {
            "schema": _v4.SCHEMA,
            "channel": "downloads",
            "stamp": stamp,
            "candidate_sha256": "a" * 64,
            "policy_sha256": "b" * 64,
            "source": {
                "generation_id": "synthetic-sdk-fixture",
                "manifest_sha256": "c" * 64,
                "as_of": None,
            },
            "generated_at": "2026-11-23T04:36:19Z",
            "source_manifest_sha256": files["manifest.json"]["sha256"],
            "files": files,
        }
        self.publish_descriptor()

    def publish_descriptor(self) -> None:
        raw = encode(self.descriptor)
        key = f"releases/{self.stamp}/release.json"
        self.objects[key] = raw
        (self.root / "release.json").write_bytes(raw)
        self.selected = {
            "schema": _v4.SELECTOR,
            "channel": "downloads",
            "stamp": self.stamp,
            "candidate_sha256": self.descriptor["candidate_sha256"],
            "policy_sha256": self.descriptor["policy_sha256"],
            "generated_at": self.descriptor["generated_at"],
            "activation_requested_at": "2026-11-23T04:37:00Z",
            "predecessor_sha256": None,
            "release": {"key": key, "sha256": sha(raw), "bytes": len(raw)},
        }
        self.objects["releases/latest.json"] = encode(self.selected)

    def replace_object(self, name: str, raw: bytes) -> None:
        """Serve other bytes for one file without re-binding the descriptor."""
        self.objects[self.descriptor["files"][name]["key"]] = raw

    def transport(self, request: httpx.Request) -> httpx.Response:
        key = request.url.path.lstrip("/")
        self.calls.append(key)
        raw = self.objects.get(key)
        return httpx.Response(
            404 if raw is None else 200, content=raw or b"", request=request
        )

    def client(self) -> ReleaseClient:
        return ReleaseClient(
            "https://fixture",
            http=httpx.Client(transport=httpx.MockTransport(self.transport)),
            retries=0,
        )
