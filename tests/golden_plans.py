"""Golden plans: the STANDARD engine's output, frozen.

`golden/standard_plans.json` was captured from the commit before Special
Orders touched the planner (v1.33.0, 18c23bc). test_special_orders_engine
replays every scenario below and compares it field for field, so "with no
special orders the standard engine's output is identical" is a test, not a
claim.

The figures depend on the imported game data: the file records the SDE
build it was taken on and the test skips, loudly, on any other build.
Regenerate after an SDE import (or a DELIBERATE change to standard
planning) with

    python tests/golden_plans.py

and read the diff before committing it — a regenerated file is the new
baseline, not a proof.
"""

import json
import math
import sqlite3
import sys
import tempfile
from dataclasses import MISSING, fields
from pathlib import Path

if __name__ == "__main__":  # run as a script: make `conftest` importable
    sys.path.insert(0, str(Path(__file__).parent))
    sys.path.insert(0, str(Path(__file__).parent.parent))

from magoo import config, engine, industry, store  # noqa: E402
from magoo.engine import Snapshot  # noqa: E402

from conftest import FairValuePrices  # noqa: E402

GOLDEN_PATH = Path(__file__).parent / "golden" / "standard_plans.json"

MFG = config.ACTIVITY_MANUFACTURING
REACTION = config.ACTIVITY_REACTION

# Columns that are a clock or a surrogate key, never a planning figure.
_ROW_SKIP = {"index_run_item_id", "index_run_id"}
_RUN_SKIP = {
    "index_run_id", "planned_start", "actual_start", "planned_end",
    "completed_at", "opened_at",
}


def fresh_conn(path) -> sqlite3.Connection:
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys = ON")
    store.ensure_schema(c)
    return c


def add_pipeline(conn, ref, name, qty, runs_per_bpc=None, bpc_cost=None) -> int:
    cur = conn.execute(
        "INSERT INTO pipeline (name, final_product_type_id, "
        "output_qty_per_run, runs_per_bpc, bpc_cost_isk) VALUES (?, ?, ?, ?, ?)",
        (name, ref.type_id(name), qty, runs_per_bpc, bpc_cost),
    )
    conn.commit()
    return cur.lastrowid


def snapshot(ref, mfg=500, reaction=500, **extra) -> Snapshot:
    prices = FairValuePrices(ref)
    return Snapshot(
        slots_available={MFG: mfg, REACTION: reaction},
        prices=prices,
        adjusted_prices=prices,
        **extra,
    )


def _plain(value):
    if isinstance(value, dict):
        return {
            str(k): _plain(v)
            for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))
        }
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if isinstance(value, float) and not math.isfinite(value):
        return repr(value)
    return value


def dump_plan(plan) -> dict:
    return {
        "run_number": plan.run_number,
        "compressed_saving_isk": plan.compressed_saving_isk,
        "invention": _plain(plan.invention),
        "alchemy_sale_candidates": _plain(plan.alchemy_sale_candidates),
        "items": {
            str(type_id): {
                f.name: _plain(getattr(item, f.name)) for f in fields(item)
            }
            for type_id, item in sorted(plan.items.items())
        },
    }


def dump_persisted(conn, index_run_id) -> dict:
    """Every persisted figure of one run: the run row, its item rows and
    their pipeline attribution — keyed by type id, ids and clocks left
    out."""
    run = conn.execute(
        "SELECT * FROM index_run WHERE index_run_id = ?", (index_run_id,)
    ).fetchone()
    rows = conn.execute(
        "SELECT * FROM index_run_item WHERE index_run_id = ? ORDER BY type_id",
        (index_run_id,),
    ).fetchall()
    shares = conn.execute(
        "SELECT i.type_id, a.pipeline_id, a.qty_attributable, a.depth "
        "FROM index_run_item_pipeline a JOIN index_run_item i "
        "USING (index_run_item_id) WHERE i.index_run_id = ? "
        "ORDER BY i.type_id, a.pipeline_id",
        (index_run_id,),
    ).fetchall()
    invention = conn.execute(
        "SELECT * FROM index_run_invention WHERE index_run_id = ? "
        "ORDER BY pipeline_id",
        (index_run_id,),
    ).fetchall()
    return {
        "run": {k: run[k] for k in run.keys() if k not in _RUN_SKIP},
        "items": {
            str(row["type_id"]): {
                k: row[k] for k in row.keys() if k not in _ROW_SKIP
            }
            for row in rows
        },
        "shares": [list(row) for row in shares],
        "invention": [
            {k: row[k] for k in row.keys() if k != "index_run_id"}
            for row in invention
        ],
    }


# --- scenarios ---------------------------------------------------------------


def _hulk_empty(conn, ref):
    add_pipeline(conn, ref, "Hulk", 8)
    return dump_plan(engine.plan_index_run(conn, ref, snapshot(ref), persist=False))


def _half_stocked(conn, ref, **slots) -> Snapshot:
    """A hangar holding half the target of every second stage and a
    third in flight on every third — deterministic, uneven stock."""
    empty = engine.plan_index_run(conn, ref, snapshot(ref), persist=False)
    snap = snapshot(ref, **slots)
    for type_id, item in sorted(empty.items.items()):
        if type_id % 2 == 0:
            snap.on_hand[type_id] = item.target_stock_qty // 2
        if type_id % 3 == 0:
            snap.in_progress[type_id] = item.target_stock_qty // 3
    return snap


def _three_lines_contended(conn, ref):
    add_pipeline(conn, ref, "Hulk", 8)
    add_pipeline(conn, ref, "Zealot", 2)
    add_pipeline(conn, ref, "Ishtar", 4)
    snap = _half_stocked(conn, ref, mfg=14, reaction=9)
    return dump_plan(engine.plan_index_run(conn, ref, snap, persist=False))


def _steady_hulk(conn, ref):
    add_pipeline(conn, ref, "Hulk", 8)
    hulk = ref.type_id("Hulk")
    empty = engine.plan_index_run(conn, ref, snapshot(ref), persist=False)
    snap = snapshot(ref)
    for type_id, item in empty.items.items():
        if type_id != hulk and item.target_stock_qty > 0:
            snap.on_hand[type_id] = item.target_stock_qty
    return snap, hulk


def _steady_state(conn, ref):
    snap, _hulk = _steady_hulk(conn, ref)
    return dump_plan(engine.plan_index_run(conn, ref, snap, persist=False))


def _installed_wave(conn, ref):
    """Half the wave installed inside the cycle, an older wave's job in
    the history (revision 7)."""
    snap, hulk = _steady_hulk(conn, ref)
    snap.in_progress[hulk] = 4
    snap.job_starts = {
        hulk: [["2026-01-01T06:00:00Z", 1]] * 4 + [["2025-12-31T20:00:00Z", 8]]
    }
    plan = engine.plan_index_run(
        conn, ref, snap, persist=False, cycle_cut="2026-01-01 00:00:00"
    )
    return dump_plan(plan)


def _alchemy_on(conn, ref):
    conn.execute(
        "UPDATE settings SET alchemy_enabled = 1, alchemy_reprocess_yield = 0.55, "
        "max_alchemy_jobs_per_type = 50, alchemy_for_profit = 1"
    )
    add_pipeline(conn, ref, "Hulk", 8)
    add_pipeline(conn, ref, "Zealot", 2)
    snap = _half_stocked(conn, ref, mfg=40, reaction=30)
    return dump_plan(engine.plan_index_run(conn, ref, snap, persist=False))


def _capitals(conn, ref):
    add_pipeline(conn, ref, "Archon", 6)
    add_pipeline(conn, ref, "Revelation", 3)
    return dump_plan(engine.plan_index_run(conn, ref, snapshot(ref), persist=False))


def _whole_copies(conn, ref):
    add_pipeline(conn, ref, "Hulk", 5, runs_per_bpc=8, bpc_cost=4.0e8)
    return dump_plan(engine.plan_index_run(conn, ref, snapshot(ref), persist=False))


def _invention(conn, ref):
    pipeline_id = add_pipeline(conn, ref, "Zealot", 2)
    source = ref.invention_source_for_product(ref.type_id("Zealot"), None)
    me, te, runs = industry.invented_bpc(source.runs, 0, 0, 0)
    conn.execute(
        "UPDATE pipeline SET use_invention = 1, runs_per_bpc = ? "
        "WHERE pipeline_id = ?",
        (runs, pipeline_id),
    )
    store.set_blueprint_setting(conn, source.product_blueprint_id, me, te)
    conn.commit()
    return dump_plan(engine.plan_index_run(conn, ref, snapshot(ref), persist=False))


def _laddered(conn, ref):
    """Fill pricing (Phase 7.5): every demanded type carries a two-rung
    hub ladder whose cheap rung is shallow."""
    add_pipeline(conn, ref, "Hulk", 8)
    prices = FairValuePrices(ref)
    ladders = {
        type_id: [(prices.get(type_id), 5_000), (prices.get(type_id) * 1.2, 10**12)]
        for type_id in sorted(engine.market_type_ids(conn, ref))
    }
    snap = snapshot(ref, sell_ladders={store.BUY_VENUE_HUB: ladders})
    return dump_plan(engine.plan_index_run(conn, ref, snap, persist=False))


def _persisted(conn, ref):
    """The persist path: a new run, then the same run re-planned in place
    from a part-stocked hangar."""
    add_pipeline(conn, ref, "Hulk", 8)
    add_pipeline(conn, ref, "Zealot", 2)
    first = engine.plan_index_run(conn, ref, snapshot(ref, mfg=14, reaction=9))
    opened = dump_persisted(conn, first.index_run_id)
    snap = _half_stocked(conn, ref, mfg=14, reaction=9)
    again = engine.plan_index_run(
        conn, ref, snap, replace_index_run_id=first.index_run_id
    )
    return {
        "opened": opened,
        "replanned": dump_persisted(conn, again.index_run_id),
    }


SCENARIOS = {
    "hulk_empty": _hulk_empty,
    "three_lines_contended": _three_lines_contended,
    "steady_state": _steady_state,
    "installed_wave": _installed_wave,
    "alchemy_on": _alchemy_on,
    "capitals": _capitals,
    "whole_copies": _whole_copies,
    "invention": _invention,
    "laddered": _laddered,
    "persisted": _persisted,
}


def run_scenario(name, ref, tmp_dir) -> dict:
    conn = fresh_conn(Path(tmp_dir) / f"{name}.sqlite")
    try:
        return SCENARIOS[name](conn, ref)
    finally:
        conn.close()


def differences(golden, actual, path="") -> list[str]:
    """Every place `actual` departs from `golden`, by path. Keys the
    golden does not hold are ignored (columns and fields added since);
    a key it holds that `actual` lacks is a difference."""
    if isinstance(golden, dict):
        if not isinstance(actual, dict):
            return [f"{path}: {golden!r} != {actual!r}"]
        out = []
        for key, value in golden.items():
            if key not in actual:
                out.append(f"{path}/{key}: missing")
            else:
                out.extend(differences(value, actual[key], f"{path}/{key}"))
        return out
    if isinstance(golden, list):
        if not isinstance(actual, list) or len(golden) != len(actual):
            return [f"{path}: {golden!r} != {actual!r}"]
        out = []
        for index, (a, b) in enumerate(zip(golden, actual)):
            out.extend(differences(a, b, f"{path}[{index}]"))
        return out
    if isinstance(golden, float) and isinstance(actual, (int, float)):
        if math.isclose(golden, actual, rel_tol=1e-12, abs_tol=1e-12):
            return []
    elif golden == actual:
        return []
    return [f"{path}: {golden!r} != {actual!r}"]


def item_defaults() -> dict:
    """PlanItem's field defaults — what a sparse golden item leaves out."""
    out = {}
    for f in fields(engine.PlanItem):
        if f.default is not MISSING:
            out[f.name] = _plain(f.default)
        elif f.default_factory is not MISSING:
            out[f.name] = _plain(f.default_factory())
    return out


def _sparse(row: dict, defaults: dict) -> dict:
    return {
        k: v for k, v in row.items() if k not in defaults or defaults[k] != v
    }


def _is_plan(payload: dict) -> bool:
    return "items" in payload and "shares" not in payload


def _map_items(payload: dict, plan_fn, row_fn) -> dict:
    """Apply plan_fn to every PlanItem dict and row_fn to every persisted
    index_run_item dict of one scenario's payload."""
    if _is_plan(payload):
        return {
            **payload,
            "items": {t: plan_fn(i) for t, i in payload["items"].items()},
        }
    if "shares" in payload:
        return {
            **payload,
            "items": {t: row_fn(i) for t, i in payload["items"].items()},
        }
    return {k: _map_items(v, plan_fn, row_fn) for k, v in payload.items()}


def expand(golden: dict) -> dict:
    """The golden file's scenarios with every left-out default restored:
    {scenario: payload} in the shape run_scenario returns."""
    items, rows = golden["item_defaults"], golden["row_defaults"]
    return {
        name: _map_items(
            payload, lambda i: {**items, **i}, lambda r: {**rows, **r}
        )
        for name, payload in golden["scenarios"].items()
    }


def generate(ref) -> dict:
    """Run every scenario and pack the result sparsely: a PlanItem field
    at its dataclass default and a persisted column that is NULL are left
    out, and the defaults they are restored from are stored once — so a
    field that moves OFF its default later is still caught."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        # ensure_schema snapshots a database before migrating it; keep
        # that inside the temp dir.
        config.DATA_DIR = tmp_path
        full = {
            name: json.loads(json.dumps(run_scenario(name, ref, tmp_path)))
            for name in SCENARIOS
        }
        conn = fresh_conn(tmp_path / "columns.sqlite")
        row_defaults = {
            row["name"]: None
            for row in conn.execute("PRAGMA table_info(index_run_item)")
            if row["name"] not in _ROW_SKIP
        }
        conn.close()
    items = json.loads(json.dumps(item_defaults()))
    return {
        "sde_build": ref.sde_build(),
        "item_defaults": items,
        "row_defaults": row_defaults,
        "scenarios": {
            name: _map_items(
                payload,
                lambda i: _sparse(i, items),
                lambda r: _sparse(r, row_defaults),
            )
            for name, payload in full.items()
        },
    }


def write(data: dict) -> None:
    """One scenario per line: a regenerated file diffs per scenario."""
    head = {k: v for k, v in data.items() if k != "scenarios"}
    names = sorted(data["scenarios"])
    lines = [json.dumps(head, sort_keys=True, separators=(",", ":"))[:-1] + ',"scenarios":{']
    for index, name in enumerate(names):
        lines.append(
            json.dumps(name) + ":"
            + json.dumps(data["scenarios"][name], sort_keys=True, separators=(",", ":"))
            + ("," if index < len(names) - 1 else "")
        )
    lines.append("}}")
    GOLDEN_PATH.parent.mkdir(exist_ok=True)
    GOLDEN_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")


if __name__ == "__main__":
    from magoo.refdata import Refdata

    ro = sqlite3.connect(f"file:{config.DB_PATH.as_posix()}?mode=ro", uri=True)
    ro.row_factory = sqlite3.Row
    data = generate(Refdata(ro))
    write(data)
    assert json.loads(GOLDEN_PATH.read_text(encoding="utf-8")) == data
    print(f"wrote {GOLDEN_PATH} (SDE build {data['sde_build']}, "
          f"{len(data['scenarios'])} scenarios, "
          f"{GOLDEN_PATH.stat().st_size:,} bytes)")
