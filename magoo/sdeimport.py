"""CCP JSONL SDE download and import into reference tables.

Implements the auto-pull protocol from PROJECT.md §4:

1. Fetch latest.jsonl; the record keyed "sde" holds the current build number
   ("_meta" carries lastBuildNumber for change detection).
2. Compare against ref_sde_build; skip if unchanged — unless --force, or
   the imported build predates this version's REF_SCHEMA (a table or
   column the code reads is missing: ref_schema_outdated), which the web
   app re-imports on its own at startup.
3. Download the versioned zip into data/sde/ (cached).
4. Extract and import; record the build number.

This module is the ONLY place that knows SDE file shapes. Everything else
reads through refdata.py. Reference tables are rebuilt wholesale on import;
state tables are never touched.

JSONL encoding note: JSON keys must be strings, so integer-keyed records are
encoded with `_key` (and sometimes `_value`) fields.

CLI:
    python -m magoo.sdeimport            # pull + import if build changed
    python -m magoo.sdeimport --force    # reimport even if build unchanged
    python -m magoo.sdeimport --probe    # dump first record of each dataset
"""

import argparse
import functools
import io
import json
import logging
import os
import sqlite3
import sys
import threading
import time
import zipfile
from pathlib import Path

import httpx

from . import config, logsetup, store

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Tolerant field access
#
# The JSONL export is documented but young; field-name fallbacks below let a
# first run against real data fail loudly in one place instead of importing
# garbage. --probe exists to inspect the real shapes.
# ---------------------------------------------------------------------------


def _localized(value):
    """SDE names may be plain strings or locale dicts ({"en": ...})."""
    if isinstance(value, dict):
        return value.get("en") or next(iter(value.values()), None)
    return value


def _first(record: dict, *keys, default=None):
    for key in keys:
        if key in record:
            return record[key]
    return default


def _record_id(record: dict, *fallback_keys) -> int:
    """Integer identity of a record: `_key`, else a named ID field."""
    value = _first(record, "_key", *fallback_keys)
    if value is None:
        raise KeyError(f"no record id in {list(record)[:8]}")
    return int(value)


def _iter_jsonl(lines):
    """Yield parsed records from an iterable of JSONL lines (bytes or str)."""
    for line in lines:
        line = line.strip()
        if line:
            yield json.loads(line)


# ---------------------------------------------------------------------------
# Progress reporting
#
# run_import takes an optional callback so the web UI can watch a background
# import; the CLI passes none and keeps its prints. Events are flat dicts
# keyed by "stage": check -> resolved -> download (repeating) -> import
# (per dataset group) -> finalize; or "current" when the build is already
# imported. The callback runs on the importing thread — keep it cheap.
# ---------------------------------------------------------------------------


def _report(progress, **event) -> None:
    if progress is not None:
        progress(event)


# ---------------------------------------------------------------------------
# Download
# ---------------------------------------------------------------------------


def fetch_latest_build(client: httpx.Client) -> int:
    """Current SDE build number from latest.jsonl."""
    resp = client.get(config.SDE_LATEST_URL)
    resp.raise_for_status()
    meta_build = None
    for record in _iter_jsonl(resp.content.splitlines()):
        key = record.get("_key")
        if key == "sde":
            build = _first(record, "buildNumber", "build", "_value")
            if isinstance(build, dict):
                build = _first(build, "buildNumber", "build")
            if build is not None:
                return int(build)
        if key == "_meta":
            meta_build = _first(record, "lastBuildNumber")
    if meta_build is not None:
        return int(meta_build)
    raise RuntimeError(
        "could not find a build number in latest.jsonl — run --probe and "
        "inspect the format"
    )


def stored_build(conn: sqlite3.Connection):
    row = conn.execute(
        "SELECT build_number FROM ref_sde_build ORDER BY imported_at DESC LIMIT 1"
    ).fetchone()
    return row["build_number"] if row else None


@functools.lru_cache(maxsize=1)
def _expected_ref_columns() -> dict[str, tuple[str, ...]]:
    """{table: columns} that REF_SCHEMA defines, read back from an
    in-memory database so the answer can never drift from the DDL."""
    mem = sqlite3.connect(":memory:")
    try:
        for statement in REF_SCHEMA.split(";"):
            if statement.strip():
                mem.execute(statement)
        return {
            table: tuple(
                row[1] for row in mem.execute(f"PRAGMA table_info({table})")
            )
            for table in REF_TABLES
        }
    finally:
        mem.close()


def ref_schema_outdated(conn: sqlite3.Connection) -> bool:
    """True when the imported reference build predates this version of
    the app: a table or column REF_SCHEMA now defines is missing, so the
    code would read data that was never imported (v1.25's
    ref_compressible and ref_type.portion_size on a v1.24 database —
    compressed sourcing silently had no candidates). run_import
    re-imports such a build even when CCP's build number is unchanged,
    and the web app starts that re-import itself on its first request.
    False on a fresh install: nothing is imported yet, and the first-run
    download covers it."""
    try:
        if stored_build(conn) is None:
            return False
    except sqlite3.OperationalError:
        return False
    for table, columns in _expected_ref_columns().items():
        have = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if not have or any(column not in have for column in columns):
            return True
    return False


def download_sde_zip(client: httpx.Client, build: int, progress=None) -> Path:
    """Download the versioned zip into the cache; reuse if already present."""
    config.SDE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    dest = config.SDE_CACHE_DIR / f"eve-online-static-data-{build}-jsonl.zip"
    if dest.exists() and zipfile.is_zipfile(dest):
        log.info("using cached %s", dest.name)
        return dest
    url = config.SDE_ZIP_URL_TEMPLATE.format(build=build)
    log.info("downloading %s", url)
    # Per-process temp name: the CLI importer and the dashboard button can
    # legitimately race on the same build, and on Windows a shared .part
    # means one writer truncates the other mid-stream.
    tmp = dest.with_suffix(f".{os.getpid()}.part")
    _sweep_stale_parts()
    # An interrupted download removes its own temp file (review
    # 2026-12-05): the name is per-process, so a retry after a restart
    # wrote a NEW .part and nothing ever deleted the old ~100 MB one.
    # BaseException so a KeyboardInterrupt at the CLI cleans up too; the
    # unlink runs after `with open` has closed the handle (Windows cannot
    # delete an open file).
    try:
        with client.stream("GET", url) as resp:
            resp.raise_for_status()
            total = int(resp.headers.get("content-length", 0))
            done = 0
            with open(tmp, "wb") as fh:
                for chunk in resp.iter_bytes(chunk_size=1 << 20):
                    fh.write(chunk)
                    done += len(chunk)
                    _report(progress, stage="download", done=done, total=total)
                    if total and logsetup.is_tty():
                        print(
                            f"\r  {done / 1e6:,.0f} / {total / 1e6:,.0f} MB",
                            end="",
                            flush=True,
                        )
            if logsetup.is_tty():
                print()
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    try:
        tmp.replace(dest)
    except OSError:
        # Lost the rename race to a concurrent importer holding dest open
        # (Windows sharing violation). If the winner's zip is whole, use
        # it; anything else is a real error.
        if not (dest.exists() and zipfile.is_zipfile(dest)):
            raise
        tmp.unlink(missing_ok=True)
    return dest


_SDE_PART_GLOB = "eve-online-static-data-*-jsonl.*.part"
_SDE_PART_MAX_AGE = 3600.0  # seconds


def _sweep_stale_parts() -> None:
    """Delete .part downloads a killed process left behind (review
    2026-12-05): it cannot run its own cleanup, and the per-process name
    means no later download overwrites the file. Age-gated by mtime so a
    download in flight in ANOTHER process (the CLI importer beside the
    dashboard button) is never removed — a live writer touches its file
    every chunk. Best-effort, never raises."""
    cutoff = time.time() - _SDE_PART_MAX_AGE
    try:
        found = list(config.SDE_CACHE_DIR.glob(_SDE_PART_GLOB))
    except OSError:
        return
    for part in found:
        try:
            if part.stat().st_mtime < cutoff:
                part.unlink()
                log.info("removed abandoned download %s", part.name)
        except OSError:
            pass


def _read_dataset(zf: zipfile.ZipFile, dataset: str):
    """Locate a dataset member by exact basename; return a record stream.

    Exact match matters: the archive also carries shipTreeGroups.jsonl,
    marketGroups.jsonl, metaGroups.jsonl, ... which a suffix match on
    "groups.jsonl" would wrongly hit.

    The member is decompressed and parsed line-by-line (never materialized
    in RAM — types.jsonl alone is ~150MB decompressed). Reading through
    zipfile still verifies the member's CRC: ZipExtFile checks it as the
    stream is consumed. The member is opened lazily on first iteration and
    closed when the stream is exhausted, so streams held in pairs (dogma,
    industry modifiers) that are consumed one after the other never hold
    two members open at once.
    """
    wanted = f"{dataset}.jsonl".lower()
    for name in zf.namelist():
        basename = name.rsplit("/", 1)[-1].lower()
        if basename == wanted:
            return _stream_member(zf, name)
    raise FileNotFoundError(f"{dataset}.jsonl not found in archive")


def _stream_member(zf: zipfile.ZipFile, name: str):
    with zf.open(name) as fh:
        yield from _iter_jsonl(io.TextIOWrapper(fh, encoding="utf-8"))


# ---------------------------------------------------------------------------
# Schema (reference tables only — rebuilt wholesale)
# ---------------------------------------------------------------------------

REF_SCHEMA = """
CREATE TABLE ref_category (
    category_id INTEGER PRIMARY KEY,
    name        TEXT NOT NULL
);
CREATE TABLE ref_group (
    group_id    INTEGER PRIMARY KEY,
    category_id INTEGER NOT NULL,
    name        TEXT NOT NULL
);
CREATE TABLE ref_type (
    type_id          INTEGER PRIMARY KEY,
    name             TEXT NOT NULL,
    group_id         INTEGER NOT NULL,
    category_id      INTEGER NOT NULL,
    volume           REAL,
    packaged_volume  REAL,
    published        INTEGER NOT NULL DEFAULT 0,
    -- v1.25: units per reprocessing batch (typeMaterials quantities are
    -- per this many input units: ore / moon ore 100, gas and ice 1)
    portion_size     INTEGER NOT NULL DEFAULT 1
);
-- Special orders (2026-12-17): the market group of every type CCP lists
-- on the market. A BLUEPRINT type in here is NPC-seeded — an original
-- can be bought — so a hull whose blueprint is absent and has no
-- invention source is built from bought copies only (navy and pirate
-- faction hulls, Triglavian and EDENCOM hulls, the special editions).
-- Its own table, not a ref_type column: every positional INSERT into
-- ref_type stays as it was.
CREATE TABLE ref_type_market_group (
    type_id         INTEGER PRIMARY KEY,
    market_group_id INTEGER NOT NULL
);
CREATE TABLE ref_blueprint (
    blueprint_id INTEGER NOT NULL,
    activity_id  INTEGER NOT NULL,
    product_id   INTEGER NOT NULL,
    portion_size INTEGER NOT NULL,
    base_time    INTEGER NOT NULL,
    max_runs     INTEGER,
    PRIMARY KEY (blueprint_id, activity_id)
);
CREATE INDEX idx_ref_blueprint_product ON ref_blueprint (product_id);
CREATE TABLE ref_blueprint_material (
    blueprint_id INTEGER NOT NULL,
    activity_id  INTEGER NOT NULL,
    material_id  INTEGER NOT NULL,
    quantity     INTEGER NOT NULL,
    consumed     INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (blueprint_id, activity_id, material_id)
);
-- Skill REQUIREMENTS (prerequisites, never demand). Needed for job-time
-- math: science/construction skills reduce time only on blueprints that
-- require them.
CREATE TABLE ref_blueprint_skill (
    blueprint_id  INTEGER NOT NULL,
    activity_id   INTEGER NOT NULL,
    skill_type_id INTEGER NOT NULL,
    level         INTEGER NOT NULL,
    PRIMARY KEY (blueprint_id, activity_id, skill_type_id)
);
-- Invention (activity 8, v1.22): which T1 blueprint invents which T2/T3
-- blueprint, at what base probability, and how many licensed runs each
-- invented copy carries. Datacores live in ref_blueprint_material and the
-- required skills in ref_blueprint_skill, both at activity_id 8. NEVER
-- merged into ref_blueprint: invention products are blueprint TYPES, one
-- source can carry several, and blueprint_for_product picks MIN(activity_id).
CREATE TABLE ref_invention (
    blueprint_id         INTEGER NOT NULL,  -- T1 source blueprint (or relic)
    product_blueprint_id INTEGER NOT NULL,  -- invented blueprint type
    probability          REAL NOT NULL,
    runs                 INTEGER NOT NULL,  -- base runs per invented copy
    time                 INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (blueprint_id, product_blueprint_id)
);
CREATE INDEX idx_ref_invention_product ON ref_invention (product_blueprint_id);
CREATE TABLE ref_type_attribute (
    type_id        INTEGER NOT NULL,
    attribute_id   INTEGER NOT NULL,
    attribute_name TEXT NOT NULL,
    value          REAL NOT NULL,
    PRIMARY KEY (type_id, attribute_id)
);
-- Attribute definitions (default_value kept for reference only —
-- industry.py consumes only multiplier-style structure attributes via
-- industryModifierSources).
CREATE TABLE ref_dogma_attribute (
    attribute_id  INTEGER PRIMARY KEY,
    name          TEXT NOT NULL,
    default_value REAL NOT NULL DEFAULT 0.0
);
-- Industry bonus applicability, straight from CCP data (no heuristics):
-- which dogma attribute carries a source type's bonus, per activity and
-- bonus kind, and which target filter limits what it applies to.
CREATE TABLE ref_industry_modifier (
    source_type_id     INTEGER NOT NULL,
    activity_id        INTEGER NOT NULL,
    kind               TEXT NOT NULL,      -- material / time / cost
    dogma_attribute_id INTEGER NOT NULL,
    filter_id          INTEGER,            -- NULL = applies to everything
    PRIMARY KEY (source_type_id, activity_id, kind, dogma_attribute_id)
);
CREATE TABLE ref_industry_target_filter (
    filter_id INTEGER NOT NULL,
    name      TEXT,
    kind      TEXT NOT NULL,               -- category / group
    ref_id    INTEGER NOT NULL,            -- category_id or group_id
    PRIMARY KEY (filter_id, kind, ref_id)
);
-- Reprocessing outputs (typeMaterials). Used for alchemy: an Unrefined
-- reaction product reprocesses into its composite plus recovered inputs.
-- Records with randomizedMaterials (mineral alchemy min/max ranges) are
-- skipped — only fixed-quantity outputs are planable.
CREATE TABLE ref_type_material (
    type_id     INTEGER NOT NULL,
    material_id INTEGER NOT NULL,
    quantity    INTEGER NOT NULL,
    PRIMARY KEY (type_id, material_id)
);
-- v1.25 compressed sourcing: compression targets (compressibleTypes) —
-- a raw ore / moon ore / gas and the compressed type it becomes. The
-- candidate set for buying compressed instead of raw (a compressed
-- type's reprocessing outputs live in ref_type_material). No semicolons
-- in these comments: the schema is split on them.
CREATE TABLE ref_compressible (
    type_id            INTEGER PRIMARY KEY,
    compressed_type_id INTEGER NOT NULL
);
CREATE INDEX idx_ref_compressible_target
    ON ref_compressible (compressed_type_id);
CREATE TABLE ref_solar_system (
    system_id INTEGER PRIMARY KEY,
    name      TEXT NOT NULL,
    security  REAL NOT NULL,
    region_id INTEGER
);
CREATE TABLE ref_sde_build (
    build_number INTEGER NOT NULL,
    imported_at  TEXT NOT NULL
);
"""

REF_TABLES = (
    "ref_category",
    "ref_group",
    "ref_type",
    "ref_type_market_group",
    "ref_blueprint",
    "ref_blueprint_material",
    "ref_blueprint_skill",
    "ref_invention",
    "ref_type_attribute",
    "ref_dogma_attribute",
    "ref_industry_modifier",
    "ref_industry_target_filter",
    "ref_type_material",
    "ref_compressible",
    "ref_solar_system",
    "ref_sde_build",
)


def _rebuild_ref_schema(conn: sqlite3.Connection) -> None:
    """Drop and recreate every ref table INSIDE the caller's transaction.

    Statement-by-statement on purpose: executescript() force-COMMITs any
    open transaction before running, which used to durably commit the
    drops the moment this returned — a crash anywhere in the minutes of
    inserts that follow then left every ref table empty and the previous
    working build destroyed. SQLite DDL is fully transactional, so under
    one explicit transaction a failed import rolls back to the old build.
    """
    for table in REF_TABLES:
        conn.execute(f"DROP TABLE IF EXISTS {table}")
    for statement in REF_SCHEMA.split(";"):
        if statement.strip():
            conn.execute(statement)


# ---------------------------------------------------------------------------
# Dataset importers
# ---------------------------------------------------------------------------


def _import_categories(conn, records) -> int:
    rows = [
        (_record_id(r, "categoryID"), _localized(_first(r, "name", "categoryName")))
        for r in records
    ]
    conn.executemany("INSERT INTO ref_category VALUES (?, ?)", rows)
    return len(rows)


def _import_groups(conn, records) -> int:
    rows = [
        (
            _record_id(r, "groupID"),
            int(_first(r, "categoryID", "category_id")),
            _localized(_first(r, "name", "groupName")),
        )
        for r in records
    ]
    conn.executemany("INSERT INTO ref_group VALUES (?, ?, ?)", rows)
    return len(rows)


def _import_types(conn, records) -> int:
    group_to_category = dict(
        conn.execute("SELECT group_id, category_id FROM ref_group").fetchall()
    )
    rows = []
    market_groups = []
    for r in records:
        type_id = _record_id(r, "typeID")
        group_id = int(_first(r, "groupID", "group_id", default=0))
        market_group = _first(r, "marketGroupID", "market_group_id")
        if market_group is not None:
            market_groups.append((type_id, int(market_group)))
        rows.append(
            (
                type_id,
                _localized(_first(r, "name", "typeName")) or f"type {type_id}",
                group_id,
                group_to_category.get(group_id, 0),
                _first(r, "volume"),
                _first(r, "packagedVolume"),
                1 if _first(r, "published", default=False) else 0,
                max(1, int(_first(r, "portionSize", default=1) or 1)),
            )
        )
    conn.executemany(
        "INSERT INTO ref_type VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows
    )
    conn.executemany(
        "INSERT INTO ref_type_market_group VALUES (?, ?)", market_groups
    )
    return len(rows)


def _import_blueprints(conn, records) -> tuple[int, int, int]:
    """Import manufacturing and reaction activities (PROJECT.md §4), plus
    invention (v1.22) into its own ref_invention table.

    Skips: research/copying activities, activities with no products,
    materials in the skill category (16) — skills are prerequisites, not
    demand — and blueprints whose blueprint TYPE is unpublished (the SDE
    carries internal junk like "Test Reaction Blueprint" producing real
    products; picking it silently corrupts BOM quantities). Non-consumed
    materials are imported with consumed=0 so BOM expansion can exclude
    them from deficits while still knowing they must be on hand.

    Invention rows additionally skip products with no probability or an
    unpublished product blueprint type (both only occur together in the
    live data); a source whose products are all skipped contributes no
    material/skill rows either.
    """
    skill_type_ids = {
        row["type_id"]
        for row in conn.execute(
            "SELECT type_id FROM ref_type WHERE category_id = ?",
            (config.CATEGORY_SKILL,),
        )
    }
    unpublished = {
        row["type_id"]
        for row in conn.execute(
            "SELECT type_id FROM ref_type WHERE published = 0"
        )
    }
    bp_rows, mat_rows, skill_rows, inv_rows = [], [], [], []
    for r in records:
        bp_id = _record_id(r, "blueprintTypeID")
        if bp_id in unpublished:
            continue
        max_runs = _first(r, "maxProductionLimit")
        activities = _first(r, "activities", default={}) or {}

        invention = activities.get("invention")
        if invention:
            products = []
            for product in invention.get("products") or []:
                probability = _first(product, "probability")
                product_id = int(_first(product, "typeID", "typeId", "type_id"))
                if probability is None or product_id in unpublished:
                    continue
                products.append(
                    (
                        bp_id,
                        product_id,
                        float(probability),
                        int(_first(product, "quantity", default=1)),
                        int(_first(invention, "time", default=0)),
                    )
                )
            if products:
                inv_rows.extend(products)
                for skill in invention.get("skills") or []:
                    skill_rows.append(
                        (
                            bp_id,
                            config.ACTIVITY_INVENTION,
                            int(_first(skill, "typeID", "typeId", "type_id")),
                            int(_first(skill, "level", default=1)),
                        )
                    )
                for material in invention.get("materials") or []:
                    mat_id = int(_first(material, "typeID", "typeId", "type_id"))
                    if mat_id in skill_type_ids:
                        continue
                    consumed = _first(material, "consumed", default=True)
                    mat_rows.append(
                        (
                            bp_id,
                            config.ACTIVITY_INVENTION,
                            mat_id,
                            int(_first(material, "quantity", default=0)),
                            1 if consumed else 0,
                        )
                    )

        for act_name, act_id in config.SDE_ACTIVITY_IDS.items():
            activity = activities.get(act_name)
            if not activity:
                continue
            products = activity.get("products") or []
            if not products:
                continue
            product = products[0]
            for skill in activity.get("skills") or []:
                skill_rows.append(
                    (
                        bp_id,
                        act_id,
                        int(_first(skill, "typeID", "typeId", "type_id")),
                        int(_first(skill, "level", default=1)),
                    )
                )
            bp_rows.append(
                (
                    bp_id,
                    act_id,
                    int(_first(product, "typeID", "typeId", "type_id")),
                    int(_first(product, "quantity", default=1)),
                    int(_first(activity, "time", default=0)),
                    max_runs,
                )
            )
            for material in activity.get("materials") or []:
                mat_id = int(_first(material, "typeID", "typeId", "type_id"))
                if mat_id in skill_type_ids:
                    continue
                consumed = _first(material, "consumed", default=True)
                mat_rows.append(
                    (
                        bp_id,
                        act_id,
                        mat_id,
                        int(_first(material, "quantity", default=0)),
                        1 if consumed else 0,
                    )
                )
    conn.executemany(
        "INSERT INTO ref_blueprint VALUES (?, ?, ?, ?, ?, ?)", bp_rows
    )
    conn.executemany(
        "INSERT OR REPLACE INTO ref_blueprint_material VALUES (?, ?, ?, ?, ?)",
        mat_rows,
    )
    conn.executemany(
        "INSERT OR REPLACE INTO ref_blueprint_skill VALUES (?, ?, ?, ?)",
        skill_rows,
    )
    conn.executemany(
        "INSERT INTO ref_invention VALUES (?, ?, ?, ?, ?)", inv_rows
    )
    return len(bp_rows), len(mat_rows), len(inv_rows)


def _import_type_attributes(conn, dogma_records, type_dogma_records) -> int:
    # dogma_records is fully consumed (building attr_names) before
    # type_dogma_records is first touched, so only one zip member stream
    # is open at a time.
    attr_names = {}
    def_rows = []
    for r in dogma_records:
        attr_id = _record_id(r, "attributeID")
        name = _first(r, "name", "attributeName")
        attr_names[attr_id] = name
        def_rows.append(
            (attr_id, name, float(_first(r, "defaultValue", default=0.0)))
        )
    conn.executemany(
        "INSERT OR REPLACE INTO ref_dogma_attribute VALUES (?, ?, ?)", def_rows
    )
    rows = []
    for r in type_dogma_records:
        type_id = _record_id(r, "typeID")
        attributes = _first(r, "dogmaAttributes", "attributes", default=[]) or []
        for attr in attributes:
            attr_id = int(_first(attr, "attributeID", "attributeId"))
            rows.append(
                (
                    type_id,
                    attr_id,
                    attr_names.get(attr_id, f"attr{attr_id}"),
                    float(_first(attr, "value", default=0.0)),
                )
            )
    conn.executemany(
        "INSERT OR REPLACE INTO ref_type_attribute VALUES (?, ?, ?, ?)", rows
    )
    return len(rows)


def _import_industry_modifiers(conn, sources_records, filters_records):
    """CCP's data-driven industry bonus system.

    industryModifierSources: per source type (structure or rig), per activity,
    per bonus kind, the dogma attribute holding the bonus value and optionally
    a target filter restricting which products it applies to.

    industryTargetFilters: filter_id -> category IDs and/or group IDs.

    Manufacturing, reaction, and (v1.22) the lab activities — invention and
    copying — are kept; their cost/time bonuses drive the invention job-fee
    math through the same structure_multiplier machinery.
    """
    mod_rows = []
    for r in sources_records:
        source_type_id = _record_id(r)
        for act_name, act_id in config.SDE_MODIFIER_ACTIVITY_IDS.items():
            activity = r.get(act_name)
            if not activity:
                continue
            for kind in ("material", "time", "cost"):
                for entry in activity.get(kind) or []:
                    mod_rows.append(
                        (
                            source_type_id,
                            act_id,
                            kind,
                            int(entry["dogmaAttributeID"]),
                            entry.get("filterID"),
                        )
                    )
    conn.executemany(
        "INSERT OR REPLACE INTO ref_industry_modifier VALUES (?, ?, ?, ?, ?)",
        mod_rows,
    )
    filter_rows = []
    for r in filters_records:
        filter_id = _record_id(r)
        name = _localized(r.get("name"))
        for category_id in r.get("categoryIDs") or []:
            filter_rows.append((filter_id, name, "category", int(category_id)))
        for group_id in r.get("groupIDs") or []:
            filter_rows.append((filter_id, name, "group", int(group_id)))
    conn.executemany(
        "INSERT OR REPLACE INTO ref_industry_target_filter VALUES (?, ?, ?, ?)",
        filter_rows,
    )
    return len(mod_rows), len(filter_rows)


def _import_type_materials(conn, records) -> int:
    """Reprocessing outputs. Records carrying only randomizedMaterials
    (mineral alchemy, min/max ranges) have no fixed yield and are skipped."""
    rows = []
    for r in records:
        type_id = _record_id(r, "typeID")
        for material in r.get("materials") or []:
            rows.append(
                (
                    type_id,
                    int(_first(material, "materialTypeID", "typeID")),
                    int(_first(material, "quantity", default=0)),
                )
            )
    conn.executemany(
        "INSERT OR REPLACE INTO ref_type_material VALUES (?, ?, ?)", rows
    )
    return len(rows)


def _import_compressible(conn, records) -> int:
    """Compression targets (v1.25): raw type -> its compressed type."""
    rows = []
    for r in records:
        target = _first(r, "compressedTypeID", "compressedTypeId")
        if target is None:
            continue
        rows.append((_record_id(r, "typeID"), int(target)))
    conn.executemany(
        "INSERT OR REPLACE INTO ref_compressible VALUES (?, ?)", rows
    )
    return len(rows)


def _import_solar_systems(conn, records) -> int:
    rows = []
    for r in records:
        system_id = _record_id(r, "solarSystemID")
        name = _localized(_first(r, "name", "solarSystemName"))
        security = _first(r, "securityStatus", "security", default=0.0)
        rows.append(
            (
                system_id,
                name or f"system {system_id}",
                float(security),
                _first(r, "regionID", "region_id"),
            )
        )
    conn.executemany("INSERT INTO ref_solar_system VALUES (?, ?, ?, ?)", rows)
    return len(rows)


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def run_import(force: bool = False, progress=None) -> bool:
    """Pull-and-import if the SDE build changed. Returns True if imported."""
    conn = store.connect()
    try:
        _report(progress, stage="check")
        with httpx.Client(
            follow_redirects=True,
            timeout=60.0,
            headers={"User-Agent": config.USER_AGENT},
        ) as client:
            build = fetch_latest_build(client)
            current = None
            try:
                current = stored_build(conn)
            except sqlite3.OperationalError:
                pass  # first run, no ref tables yet
            if current == build and not force:
                if not ref_schema_outdated(conn):
                    log.info(
                        "SDE build %s already imported; nothing to do", build
                    )
                    _report(progress, stage="current", build=build)
                    return False
                # Same CCP build, but the tables on disk predate this
                # version of the app: the cached archive (or a fresh
                # download) must be imported again.
                log.info(
                    "SDE build %s already imported, but its tables predate "
                    "this version of Magoo; importing it again",
                    build,
                )
                _report(
                    progress, stage="resolved", build=build, had=current,
                    outdated=True,
                )
            else:
                log.info("importing SDE build %s (had: %s)", build, current)
                _report(progress, stage="resolved", build=build, had=current)
            archive = download_sde_zip(client, build, progress)

        with zipfile.ZipFile(archive) as zf:
            t0 = time.monotonic()

            def step(i: int, dataset: str):
                _report(progress, stage="import", dataset=dataset, step=i, steps=9)

            # One transaction spans the whole rebuild + import: a failure
            # anywhere (CCP schema drift, power loss) rolls back to the
            # previous working build instead of leaving committed-empty
            # ref tables. BEGIN IMMEDIATE takes the write lock up front —
            # a concurrently running app keeps reading the old build via
            # WAL until the single commit below.
            conn.execute("BEGIN IMMEDIATE")
            _rebuild_ref_schema(conn)
            step(1, "categories")
            n = _import_categories(conn, _read_dataset(zf, "categories"))
            log.info(f"  ref_category            {n:>9,}")
            step(2, "groups")
            n = _import_groups(conn, _read_dataset(zf, "groups"))
            log.info(f"  ref_group               {n:>9,}")
            step(3, "types")
            n = _import_types(conn, _read_dataset(zf, "types"))
            log.info(f"  ref_type                {n:>9,}")
            step(4, "blueprints")
            n_bp, n_mat, n_inv = _import_blueprints(
                conn, _read_dataset(zf, "blueprints")
            )
            log.info(f"  ref_blueprint           {n_bp:>9,}")
            log.info(f"  ref_blueprint_material  {n_mat:>9,}")
            log.info(f"  ref_invention           {n_inv:>9,}")
            step(5, "dogma attributes")
            n = _import_type_attributes(
                conn,
                _read_dataset(zf, "dogmaAttributes"),
                _read_dataset(zf, "typeDogma"),
            )
            log.info(f"  ref_type_attribute      {n:>9,}")
            step(6, "industry modifiers")
            n_mod, n_filt = _import_industry_modifiers(
                conn,
                _read_dataset(zf, "industryModifierSources"),
                _read_dataset(zf, "industryTargetFilters"),
            )
            log.info(f"  ref_industry_modifier   {n_mod:>9,}")
            log.info(f"  ref_industry_target_f.  {n_filt:>9,}")
            step(7, "reprocessing yields")
            n = _import_type_materials(conn, _read_dataset(zf, "typeMaterials"))
            log.info(f"  ref_type_material       {n:>9,}")
            step(8, "compression targets")
            # compressibleTypes is OPTIONAL (review 2026-09-05): an
            # archive without the member imports everything else and
            # leaves compressed sourcing inert (empty ref_compressible,
            # refdata.compressed_sources() -> {}) rather than failing the
            # whole build. Every other dataset stays required.
            try:
                n = _import_compressible(
                    conn, _read_dataset(zf, "compressibleTypes")
                )
            except FileNotFoundError as exc:
                n = 0
                log.warning(
                    "%s — compressed sourcing will have no candidates "
                    "until an archive that ships it is imported",
                    exc,
                )
            log.info(f"  ref_compressible        {n:>9,}")
            step(9, "solar systems")
            n = _import_solar_systems(conn, _read_dataset(zf, "mapSolarSystems"))
            log.info(f"  ref_solar_system        {n:>9,}")
            _report(progress, stage="finalize", build=build)
            conn.execute(
                "INSERT INTO ref_sde_build VALUES (?, datetime('now'))", (build,)
            )
            conn.commit()
            log.info("done in %.1fs", time.monotonic() - t0)
        # Only after the commit: a failed import keeps every archive, so
        # the previous build can still be re-imported offline.
        _prune_sde_cache(build)
        return True
    finally:
        conn.close()


_SDE_ARCHIVE_GLOB = "eve-online-static-data-*-jsonl.zip"


def _archive_build(path: Path) -> int | None:
    """The build number in a cached archive's name, None for anything
    else (a .part download in flight is not matched by the glob)."""
    stem = path.name[len("eve-online-static-data-"):-len("-jsonl.zip")]
    return int(stem) if stem.isdigit() else None


def _prune_sde_cache(current_build: int, keep_previous: int = 1) -> None:
    """Delete stale SDE archives from config.SDE_CACHE_DIR after a
    successful import (review 2026-09-05: each is ~100 MB and nothing
    ever removed them). Keeps the CURRENT build's archive plus the
    ``keep_previous`` highest OTHER builds — ordered by build number,
    not mtime, because a cached re-download never touches the file and
    a build number is the thing that identifies a rollback target.
    Mirrors store._prune_backups: best-effort, never raises."""
    try:
        found = [
            (build, path)
            for path in config.SDE_CACHE_DIR.glob(_SDE_ARCHIVE_GLOB)
            if (build := _archive_build(path)) is not None
        ]
    except OSError:
        return
    others = sorted(
        (build, path) for build, path in found if build != current_build
    )
    for _build, stale in others[: max(0, len(others) - keep_previous)]:
        try:
            stale.unlink()
            log.info("pruned cached %s", stale.name)
        except OSError:
            pass
    # An import served from the cached archive never downloads, so the
    # abandoned-download sweep runs here as well (review 2026-12-05).
    _sweep_stale_parts()


# ---------------------------------------------------------------------------
# Background import (web UI)
# ---------------------------------------------------------------------------


class ImportJob:
    """One in-process background SDE import, polled by the dashboard.

    The worker thread owns its own DB connection (run_import opens one), so
    no sqlite objects cross threads. daemon=True: the import is one
    transaction, so a process exit mid-run rolls back to the previous
    build. status() returns a snapshot dict — "state" is idle/running/
    done/error; while running the run_import progress events above are
    merged in; "done" carries "changed", "error" carries "error"."""

    def __init__(self, runner=None, on_imported=None):
        # None = late-bind to this module's run_import at start time, so
        # tests that monkeypatch sdeimport.run_import are honored.
        # on_imported: called on the worker thread after a build actually
        # changed (the web app re-derives invention pipelines' materialised
        # runs/ME/TE from the new data — review 2026-09-01).
        self._runner = runner
        self._on_imported = on_imported
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._status: dict = {"state": "idle"}

    def status(self) -> dict:
        with self._lock:
            return dict(self._status)

    def start(self, force: bool = False) -> bool:
        """Spawn the worker; False (and no effect) if one is running."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            self._status = {"state": "running", "stage": "check"}
            self._thread = threading.Thread(
                target=self._run, args=(force,), daemon=True
            )
            try:
                self._thread.start()
            except RuntimeError as exc:
                # Spawn failure (thread exhaustion) must not wedge the
                # status at "running" — nothing would ever clear it and
                # the UI keeps its button disabled forever.
                self._thread = None
                self._status = {
                    "state": "error",
                    "error": str(exc) or "could not start the import thread",
                }
        return True

    def wait(self, timeout: float | None = None) -> bool:
        """Join the worker (tests, mainly); True when none is running."""
        with self._lock:
            thread = self._thread
        if thread is None:
            return True
        thread.join(timeout)
        return not thread.is_alive()

    def _emit(self, event: dict) -> None:
        with self._lock:
            self._status.update(event)

    def _run(self, force: bool) -> None:
        runner = self._runner or run_import
        try:
            changed = runner(force=force, progress=self._emit)
            if changed and self._on_imported is not None:
                self._on_imported()
            self._emit({"state": "done", "changed": bool(changed)})
        except Exception as exc:  # shown in the UI, never a raw 500
            self._emit(
                {"state": "error", "error": str(exc) or type(exc).__name__}
            )


def probe() -> None:
    """Dump latest.jsonl and the first record of each dataset, for inspecting
    the real field shapes before trusting the importer."""
    with httpx.Client(follow_redirects=True, timeout=60.0) as client:
        resp = client.get(config.SDE_LATEST_URL)
        resp.raise_for_status()
        print("--- latest.jsonl ---")
        print(resp.text.strip())
        build = fetch_latest_build(client)
        print(f"\nresolved build: {build}")
        archive = download_sde_zip(client, build)
    with zipfile.ZipFile(archive) as zf:
        for dataset in config.SDE_DATASETS:
            records = _read_dataset(zf, dataset)
            first = next(records)
            records.close()  # release the member stream mid-file
            print(f"\n--- {dataset} (first record) ---")
            print(json.dumps(first, indent=2)[:2000])


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--force", action="store_true", help="reimport same build")
    parser.add_argument("--probe", action="store_true", help="dump raw shapes")
    args = parser.parse_args(argv)
    if args.probe:
        probe()
        return 0
    run_import(force=args.force)
    return 0


if __name__ == "__main__":
    sys.exit(main())
