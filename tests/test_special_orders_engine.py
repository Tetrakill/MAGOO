"""Special orders in the planner (user rulings 2026-12-17).

Real reference data, a temp state database per test, fair-value prices —
the engine tests' fixtures. test_orders.py pins the scheduling rules on a
synthetic chain; these pin what the planner does with the stages: the
rows an order touches, its slots, its stock, its purchases, and that an
order which asks nothing of a run leaves that run's plan exactly as it
was.
"""

import collections
import dataclasses
import json
import math

import pytest

import golden_plans as g
from magoo import config, engine, industry, orders, store

MFG = config.ACTIVITY_MANUFACTURING
REACTION = config.ACTIVITY_REACTION


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    c = g.fresh_conn(tmp_path / "state.sqlite")
    yield c
    c.close()


def add_order(conn, ref, hull, qty, target, name="Order", status=None, **fields) -> int:
    """One order — its target index `target` — with one line; the line id."""
    order_id = store.create_special_order(conn, name, target_run_number=target)
    line_id = store.add_special_order_line(
        conn, order_id, ref.type_id(hull), qty, **fields
    )
    if status:
        store.update_special_order(conn, order_id, status=status)
    conn.commit()
    return line_id


def stages(plan, line_id, role=None, run=None):
    return [
        s for s in plan.orders.schedule.lines[line_id].stages
        if (role is None or s.role == role) and (run is None or s.run == run)
    ]


def items_dump(plan) -> dict:
    return json.loads(json.dumps(g.dump_plan(plan)))


def execute(conn, plan) -> None:
    conn.execute(
        "UPDATE index_run SET status = 'complete', completed_at = datetime('now') "
        "WHERE index_run_id = ?",
        (plan.index_run_id,),
    )
    conn.commit()


def carry(conn, ref, hangar: dict, plan) -> None:
    """The hangar after the run was executed exactly as planned: every
    job installed and delivered, every purchase landed — and what the
    orders had to have ready brought in (user ruling 2026-12-20: it is
    on the build-ahead list, not in recommended_buy_qty)."""
    draw = engine._planned_consumption(conn, ref, plan.items)
    for item in plan.items.values():
        hangar[item.type_id] = (
            hangar.get(item.type_id, 0)
            + item.recommended_build_qty
            + item.recommended_buy_qty
            + item.order_ready_qty
            - draw.get(item.type_id, 0)
        )


def hull_inputs(conn, ref, hull: str, qty: int, me: int | None = None) -> dict[int, int]:
    """What `qty` hulls draw from the level below, per type — one run a
    job, at the blueprint's ME, or at `me` (an order line's own figure)."""
    probe = g.fresh_conn(":memory:")
    try:
        hull_id = ref.type_id(hull)
        g.add_pipeline(probe, ref, hull, qty)
        plan = engine.plan_index_run(probe, ref, g.snapshot(ref), persist=False)
        item = plan.items[hull_id]
        if me is not None:
            item = dataclasses.replace(item, order_groups=((qty, qty, me),))
        return engine._draw_calculator(probe, ref)(item, qty, qty)
    finally:
        probe.close()


def one_job_draw(conn, ref, hull: str, material: str, runs: int, me: int) -> int:
    """What ONE job of `runs` runs of the hull draws of a material at ME
    `me` — worked out from the game data and the facility, not through
    the planner's draw function."""
    blueprint = ref.blueprint_for_product(ref.type_id(hull))
    setting = store.get_class_settings(conn).get(
        industry.classify_item(ref, ref.type_id(hull), blueprint.activity_id),
        industry.NPC_STATION,
    )
    mat_mult = industry.build_multiplier(
        ref, setting, blueprint.activity_id, "material",
        group_id=ref.type_info(ref.type_id(hull)).group_id,
    )
    base = dict(ref.materials(blueprint.blueprint_id, blueprint.activity_id))[
        ref.type_id(material)
    ]
    return industry.required_quantity(runs, base, me, mat_mult)


# --- schema 16 ------------------------------------------------------------------


def test_schema_16_tables_columns_and_the_pinned_stamp(conn):
    """The one place the schema number is pinned."""
    assert conn.execute("PRAGMA user_version").fetchone()[0] == store.SCHEMA_VERSION == 16
    tables = {
        r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    assert {
        "special_order", "special_order_line", "special_order_commitment",
        "index_run_item_order", "special_order_bpc_default",
    } <= tables
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(index_run_item)")}
    assert {"order_hold_qty", "order_qty"} <= columns
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(special_order)")}
    assert {"name", "nickname", "target_run_number", "note", "status"} <= columns
    # The line's own blueprint figures, and which purchases the date
    # forces (user rulings 2026-12-18).
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(special_order_line)")}
    assert {"me", "te", "runs_per_bpc", "bpc_cost_isk", "decryptor_type_id"} <= columns
    for table in ("special_order_commitment", "index_run_item_order"):
        assert "forced" in {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
    # ... and the one-row build-ahead list.
    assert "special_order_prebuild" in tables


def test_a_line_table_from_an_earlier_build_gains_the_lines_own_figures(conn, ref):
    """me / te and the forced flag were added to schema 16 after
    development builds had made the tables: such a database gets them at
    its next open, its lines intact and reading the blueprint's figure
    until one is entered."""
    line_id = add_order(conn, ref, "Raven", 2, 3)
    conn.executescript(
        "ALTER TABLE special_order_line DROP COLUMN me;"
        "ALTER TABLE special_order_line DROP COLUMN te;"
        "ALTER TABLE special_order_commitment DROP COLUMN forced;"
    )
    conn.commit()
    store.ensure_schema(conn)
    line = store.special_order_line(conn, line_id)
    assert (line["quantity"], line["me"], line["te"]) == (2, None, None)
    assert engine.order_me_te(conn, ref, line) == engine.order_default_me_te(conn, ref, line)
    store.update_special_order_line(conn, line_id, me=7, te=14)
    assert engine.order_me_te(conn, ref, store.special_order_line(conn, line_id)) == (7, 14)
    for bad in ({"me": 11}, {"me": -1}, {"te": 21}):
        with pytest.raises(ValueError):
            store.update_special_order_line(conn, line_id, **bad)


def test_an_order_table_from_an_earlier_build_of_schema_16_gains_its_columns(conn, ref):
    """The nickname and the order's target index were added to schema 16
    after a development build had already created the table: such a
    database gets the two columns at its next open, rows intact."""
    conn.execute("INSERT INTO special_order (name) VALUES ('kept')")
    conn.execute("ALTER TABLE special_order DROP COLUMN nickname")
    conn.execute("ALTER TABLE special_order DROP COLUMN target_run_number")
    conn.commit()
    store.ensure_schema(conn)
    (order,) = store.special_orders(conn)
    assert (order["name"], order["nickname"], order["target_run_number"]) == ("kept", None, None)
    # ... and it takes no hulls until it is given a target index.
    hulk = ref.type_id("Hulk")
    with pytest.raises(ValueError, match="target index"):
        store.add_special_order_line(conn, order["order_id"], hulk, 1)
    store.update_special_order(conn, order["order_id"], target_run_number=3)
    line_id = store.add_special_order_line(conn, order["order_id"], hulk, 1)
    assert store.special_order_line(conn, line_id)["target_run_number"] == 3


def test_a_cost_per_run_from_an_earlier_build_becomes_the_cost_of_one_copy(conn, ref):
    """A development build of schema 16 stored a bought copy's cost per
    RUN. The figure is the cost of ONE copy now (user ruling 2026-12-17):
    such a database carries it over — times the copy's runs — and loses
    the old column."""
    line = add_order(conn, ref, "Machariel", 2, 3, runs_per_bpc=4)
    other = add_order(conn, ref, "Machariel", 1, 3, name="No runs")
    for table in ("special_order_line", "special_order_bpc_default"):
        conn.execute(f"ALTER TABLE {table} ADD COLUMN bpc_cost_per_run_isk REAL")
    conn.execute(
        "UPDATE special_order_line SET bpc_cost_per_run_isk = 25000000 WHERE line_id IN (?, ?)",
        (line, other),
    )
    conn.execute(
        "INSERT INTO special_order_bpc_default (type_id, bpc_cost_per_run_isk, runs_per_bpc) "
        "VALUES (?, 25000000, 4)", (ref.type_id("Machariel"),),
    )
    conn.commit()
    store.ensure_schema(conn)
    assert store.special_order_line(conn, line)["bpc_cost_isk"] == 100_000_000
    assert store.special_order_line(conn, other)["bpc_cost_isk"] == 25_000_000
    assert store.order_bpc_default(conn, ref.type_id("Machariel"))["bpc_cost_isk"] == 100_000_000
    for table in ("special_order_line", "special_order_bpc_default"):
        columns = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        assert "bpc_cost_isk" in columns and "bpc_cost_per_run_isk" not in columns
    # A second open changes nothing.
    store.ensure_schema(conn)
    assert store.special_order_line(conn, line)["bpc_cost_isk"] == 100_000_000


def test_the_target_index_is_the_orders_and_its_lines_follow(conn, ref):
    """User ruling 2026-12-17: an order is opened with a name, a nickname
    and a target index; its hulls are added afterwards and every one
    carries the order's target — set on the order, never on a line."""
    order_id = store.create_special_order(
        conn, "Doctrine restock for Bob", nickname=" DRB ", target_run_number=3
    )
    order = store.special_order(conn, order_id)
    assert (order["name"], order["nickname"], order["target_run_number"]) == (
        "Doctrine restock for Bob", "DRB", 3,
    )
    first = store.add_special_order_line(conn, order_id, ref.type_id("Hulk"), 2)
    second = store.add_special_order_line(conn, order_id, ref.type_id("Covetor"), 5)
    lines = store.special_order_lines(conn, order_id)
    assert [(l["line_id"], l["target_run_number"], l["order_tag"]) for l in lines] == [
        (first, 3, "DRB"), (second, 3, "DRB"),
    ]

    store.update_special_order(conn, order_id, target_run_number=6)
    assert store.special_order(conn, order_id)["target_run_number"] == 6
    assert [l["target_run_number"] for l in store.special_order_lines(conn, order_id)] == [6, 6]
    # Another order's lines stay where they are.
    other = add_order(conn, ref, "Zealot", 1, 2, name="Other")
    store.update_special_order(conn, order_id, target_run_number=9)
    assert store.special_order_line(conn, other)["target_run_number"] == 2
    assert store.special_order_line(conn, first)["target_run_number"] == 9

    # A line has no target of its own to set, and a target must be a run.
    with pytest.raises(ValueError, match="unknown order line field"):
        store.update_special_order_line(conn, first, target_run_number=4)
    for bad in (0, -1, "soon"):
        with pytest.raises(ValueError, match="target index"):
            store.update_special_order(conn, order_id, target_run_number=bad)
        with pytest.raises(ValueError, match="target index"):
            store.create_special_order(conn, "X", target_run_number=bad)

    # The tag is the nickname, or the name where there is none.
    store.update_special_order(conn, order_id, nickname="")
    assert store.special_order(conn, order_id)["nickname"] is None
    assert store.special_order_line(conn, first)["order_tag"] == "Doctrine restock for Bob"
    assert store.special_order_line(conn, other)["order_tag"] == "Other"

    # The plan schedules both hulls of the order in its target index.
    plan = engine.plan_index_run(conn, ref, g.snapshot(ref), persist=False)
    hull_runs = {
        s.line_id: s.run for s in plan.orders.schedule.stages() if s.role == "hull"
    }
    assert (hull_runs[first], hull_runs[second], hull_runs[other]) == (9, 9, 2)


def test_a_fifteen_stamped_database_upgrades_in_place_with_a_backup(tmp_path, monkeypatch):
    """A schema-15 database — runs planned, no order tables — opens
    under this build: its rows survive, the new tables and columns
    appear, the stamp moves, and the pre-upgrade backup is taken."""
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    c = g.fresh_conn(tmp_path / "old.sqlite")
    c.execute("INSERT INTO index_run (run_number, status) VALUES (7, 'complete')")
    c.execute(
        "INSERT INTO index_run_item (index_run_id, type_id, recommended_build_qty) "
        "VALUES (1, 34, 5)"
    )
    c.commit()
    c.executescript(
        "DROP TABLE index_run_item_order; DROP TABLE special_order_commitment;"
        "DROP TABLE special_order_bpc_default; DROP TABLE special_order_line;"
        "DROP TABLE special_order;"
        "ALTER TABLE index_run_item DROP COLUMN order_hold_qty;"
        "ALTER TABLE index_run_item DROP COLUMN order_qty;"
    )
    c.execute("PRAGMA user_version = 15")
    store.ensure_schema(c)
    assert c.execute("PRAGMA user_version").fetchone()[0] == 16
    row = c.execute("SELECT * FROM index_run_item").fetchone()
    assert (row["type_id"], row["recommended_build_qty"]) == (34, 5)
    assert (row["order_hold_qty"], row["order_qty"]) == (None, None)
    assert c.execute("SELECT COUNT(*) FROM special_order").fetchone()[0] == 0
    assert (tmp_path / "backups" / f"magoo-pre-{store.__version__}-s15.sqlite").exists()
    # ... and a plan on it is still the standard plan.
    assert store.has_open_special_orders(c) is False
    c.close()


def test_orders_are_deleted_with_everything_that_hangs_off_them(conn, ref):
    line = add_order(conn, ref, "Hulk", 3, 2)
    engine.plan_index_run(conn, ref, g.snapshot(ref))
    assert store.order_run_rows(conn, line_id=line) and store.order_commitments(conn, line)
    store.delete_special_order(conn, store.special_order_line(conn, line)["order_id"])
    conn.commit()
    for table in ("special_order_line", "special_order_commitment", "index_run_item_order"):
        assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0, table


# --- an order that asks nothing of a run changes nothing in it --------------


def test_closed_orders_leave_the_plan_identical(conn, ref):
    """Delivered and cancelled orders commit nothing: the plan is the
    standard plan, field for field."""
    g.add_pipeline(conn, ref, "Hulk", 8)
    g.add_pipeline(conn, ref, "Zealot", 2)
    snap = g.snapshot(ref, mfg=14, reaction=9)
    standard = engine.plan_index_run(conn, ref, snap, persist=False)
    add_order(conn, ref, "Hulk", 3, 1, name="Shipped", status="delivered")
    add_order(conn, ref, "Ishtar", 2, 1, name="Dropped", status="cancelled")
    plan = engine.plan_index_run(conn, ref, snap, persist=False)
    assert plan.orders is None
    assert g.differences(items_dump(standard), items_dump(plan)) == []
    assert g.differences(items_dump(plan), items_dump(standard)) == []


def test_an_order_not_yet_due_leaves_the_plan_identical(conn, ref):
    """An order scheduled for a later index reaches a run's lists only
    when its first stage comes due: until then the run's plan — rows,
    jobs, slots, purchases — is exactly the standard one, and the order
    lives in the forward ledger alone."""
    g.add_pipeline(conn, ref, "Hulk", 8)
    snap = g.snapshot(ref, mfg=14, reaction=9)
    standard = engine.plan_index_run(conn, ref, snap, persist=False)
    line = add_order(conn, ref, "Zealot", 3, 12)

    plan = engine.plan_index_run(conn, ref, snap, persist=False)
    assert plan.orders is not None and plan.orders.stages_now() == []
    assert min(s.run for s in stages(plan, line)) > 1
    assert g.differences(items_dump(standard), items_dump(plan)) == []
    assert g.differences(items_dump(plan), items_dump(standard)) == []

    persisted = engine.plan_index_run(conn, ref, snap)
    assert conn.execute("SELECT COUNT(*) FROM index_run_item_order").fetchone()[0] == 0
    assert conn.execute(
        "SELECT COUNT(*) FROM index_run_item WHERE index_run_id = ? "
        "AND (order_hold_qty IS NOT NULL OR order_qty IS NOT NULL)",
        (persisted.index_run_id,),
    ).fetchone()[0] == 0
    ledger = store.order_commitments(conn, line)
    assert ledger and min(row["run_number"] for row in ledger) > 1


def test_the_steady_state_plan_carries_no_orders(conn, ref):
    """Planning's what-if line is the standard line: one-off orders are
    not part of it."""
    g.add_pipeline(conn, ref, "Hulk", 8)
    snap = g.snapshot(ref)
    standard = engine.plan_steady_state(conn, ref, snap)
    add_order(conn, ref, "Hulk", 3, 1)
    steady = engine.plan_steady_state(conn, ref, snap)
    assert steady.orders is None
    assert g.differences(items_dump(standard), items_dump(steady)) == []
    assert g.differences(items_dump(steady), items_dump(standard)) == []


# --- as late as possible ----------------------------------------------------


def test_ample_lead_time_lands_every_stage_as_late_as_possible(conn, ref):
    """3 Hulks wanted in index 5, nothing in stock: the chain is four
    index runs deep, so the hull starts in 5 and every stage one run
    before the job that consumes it. Nothing is bought but raw inputs,
    and the run being planned holds only the deepest stages."""
    line = add_order(conn, ref, "Hulk", 3, 5)
    plan = engine.plan_index_run(conn, ref, g.snapshot(ref), persist=False)
    result = plan.orders.schedule.lines[line]

    assert result.earliest_run == 5 and result.warnings == []
    hull, = stages(plan, line, "hull")
    assert (hull.run, hull.qty, hull.runs) == (5, 3, 3)
    builds = stages(plan, line, "build")
    assert builds and all(s.run == s.need_run - 1 for s in builds)
    assert {s.run for s in builds} == {1, 2, 3, 4}
    assert {s.role for s in result.stages} == {"hull", "build", "raw"}

    # In the plan of run 1: the stages due now are built, their output
    # is held for the run after, and the hull has no job yet.
    due = {s.type_id: s for s in stages(plan, line, "build", run=1)}
    for type_id, stage in due.items():
        row = plan.items[type_id]
        assert row.order_runs == stage.runs and row.order_hold_qty == stage.qty
        assert row.runs_allocated >= stage.runs
        assert row.recommended_buy_qty == 0
    hulk = plan.items[ref.type_id("Hulk")]
    assert (hulk.order_qty, hulk.runs_allocated) == (0, 0)
    assert not any(
        i.recommended_build_qty for t, i in plan.items.items() if t not in due
    )


def test_an_order_executed_as_planned_is_built_from_what_was_made_for_it(conn, ref):
    """The whole life of an order with lead time, each run executed as
    planned: every stage installs from the stock the run before made for
    it (no intermediate is ever bought, no job is short), the hull's
    three jobs start in the target index, and from then on the order asks
    nothing more."""
    conn.execute("UPDATE settings SET input_purchase_margin = 0")
    line = add_order(conn, ref, "Hulk", 3, 5)
    hulk = ref.type_id("Hulk")
    hangar: dict[int, int] = {}
    for run in range(1, 6):
        snap = g.snapshot(ref)
        snap.on_hand = dict(hangar)
        plan = engine.plan_index_run(conn, ref, snap)
        assert plan.run_number == run
        assert [
            i.name for i in plan.items.values()
            if i.buildable and i.recommended_buy_qty
        ] == [], run
        assert [
            i.name for i in plan.items.values()
            if i.runs_allocated and (i.install_runs or 0) < i.runs_allocated
        ] == [], run
        if run < 5:
            assert plan.items[hulk].runs_allocated == 0
        carry(conn, ref, hangar, plan)
        assert min(hangar.values()) >= 0
        execute(conn, plan)
    assert (plan.items[hulk].order_qty, plan.items[hulk].install_runs) == (3, 3)
    assert hangar[hulk] == 3
    assert engine.order_started(conn) == {line: 3}
    assert engine.order_own_stock(conn).get(line, {}) == {}

    after = engine.plan_index_run(conn, ref, g.snapshot(ref), persist=False)
    assert after.orders is None and after.items == {}


# --- tight dates --------------------------------------------------------------


def test_a_hull_due_now_buys_its_components_and_builds_the_hull(conn, ref):
    """Target = the run being planned, nothing in stock: the date forces
    every component. They are on the build-ahead list — to buy, or to
    build ahead — and NOT on the run's Buy list (user ruling 2026-12-20),
    and the plan counts on them all the same: the hull builds its exact
    three; the line says the date is tight and what that costs over
    building."""
    line = add_order(conn, ref, "Hulk", 3, 1)
    plan = engine.plan_index_run(conn, ref, g.snapshot(ref), persist=False)
    result = plan.orders.schedule.lines[line]

    bought = stages(plan, line, "buy")
    assert bought and all(s.run == 1 for s in bought)
    assert not stages(plan, line, "build")
    for stage in bought:
        row = plan.items[stage.type_id]
        assert row.order_drawn and row.recommended_action is None
        assert (row.order_ready_qty, row.recommended_buy_qty) == (stage.qty, 0)
        assert row.recommended_build_qty == 0
    assert {s.type_id: s.qty for s in bought} == {
        r["type_id"]: r["qty"] for r in plan.orders.prebuild["short"]
    }
    hulk = plan.items[ref.type_id("Hulk")]
    assert (hulk.order_qty, hulk.total_runs_needed, hulk.runs_allocated) == (3, 3, 3)
    assert hulk.install_runs == 3  # what the list brings feeds the jobs
    assert hulk.recommended_buy_qty == 0
    assert result.earliest_run == 5
    assert result.forced_buys == len(bought) and result.forced_isk > 0
    assert [code for code, _text in result.warnings] == ["tight"]


def test_a_tight_date_builds_everything_that_still_fits(conn, ref):
    """One run of lead: the components are still BUILT (in the run being
    planned, the order's jobs first), and only what they need today —
    which could not be made in time — is bought."""
    line = add_order(conn, ref, "Hulk", 3, 2)
    plan = engine.plan_index_run(conn, ref, g.snapshot(ref), persist=False)

    built = stages(plan, line, "build", run=1)
    bought = stages(plan, line, "buy", run=1)
    assert built and bought
    assert {s.depth for s in built} == {1}
    assert {s.depth for s in bought} == {2}
    for stage in built:
        row = plan.items[stage.type_id]
        assert row.runs_allocated >= stage.runs and row.install_runs == row.runs_allocated
    assert stages(plan, line, "hull")[0].run == 2
    assert plan.items[ref.type_id("Hulk")].runs_allocated == 0


# --- stock --------------------------------------------------------------------


def test_the_order_takes_working_stock_and_the_pipelines_run_short(conn, ref):
    """A Hulk line in steady state (every stage at target) and an order
    for two more Hulks, due now. The date forces the components, so the
    order takes them from the line's working stock — and NOTHING is
    bought in their place (user ruling 2026-12-17: "treat it like
    spinning up"). The order's hulls start first, the pipeline starts
    the hulls the stock still feeds, every component is re-made to its
    target, and the line says it takes pipeline stock."""
    snap, hulk = g._steady_hulk(conn, ref)
    standard = engine.plan_index_run(conn, ref, snap, persist=False)
    assert standard.items[hulk].install_runs == 8
    line = add_order(conn, ref, "Hulk", 2, 1)
    plan = engine.plan_index_run(conn, ref, snap, persist=False)
    result = plan.orders.schedule.lines[line]

    assert result.earliest_run == 1  # nothing has to be BOUGHT to make it
    ((code, text),) = result.warnings
    assert code == orders.WARN_STOCK and "working stock" in text
    taken = stages(plan, line, "stock")
    assert taken and not stages(plan, line, "buy") and not stages(plan, line, "build")
    assert f"{len(taken)} intermediates are taken" in text

    # The hull row carries 8 + 2 jobs; the stock feeds fewer. The order's
    # two are served first, the pipeline starts what is left.
    row = plan.items[hulk]
    assert (row.requested_qty, row.order_qty, row.wave_qty) == (8, 2, 10)
    assert (row.total_runs_needed, row.runs_allocated) == (10, 10)
    assert 2 < row.install_runs < 10
    assert row.install_limited_by in {s.type_id for s in taken}

    draw = engine._planned_consumption(conn, ref, plan.items)
    for stage in taken:
        item, before = plan.items[stage.type_id], standard.items[stage.type_id]
        stock = item.on_hand_qty + item.in_progress_qty
        # No purchase for the gap — on a steady line nothing was bought
        # before, and nothing is now.
        assert before.recommended_buy_qty == 0
        assert (item.order_buy_qty, item.recommended_buy_qty) == (0, 0)
        # The row re-makes what the order took: it ends the cycle back at
        # the standard target, by the plain deficit rule.
        assert item.target_stock_qty == before.target_stock_qty
        assert item.deficit_qty == item.target_stock_qty + draw[stage.type_id] - stock
        assert item.recommended_build_qty >= item.deficit_qty > before.deficit_qty


def test_a_tight_order_buys_only_what_its_own_job_is_short_of(conn, ref):
    """The same line and order, but one component's stock is nearly gone:
    the order takes the unit that is there and BUYS the rest of its own
    need — its date still holds. Not one unit more is bought for the
    pipeline's jobs that draw the same component."""
    snap, hulk = g._steady_hulk(conn, ref)
    ion = ref.type_id("Ion Thruster")
    need = engine._draw_calculator(conn, ref)(
        engine.plan_index_run(conn, ref, snap, persist=False).items[hulk], 2, 2
    )[ion]
    snap.on_hand[ion] = 1
    # (an original at the pipeline's own ME: the line's draw is `need`)
    line = add_order(conn, ref, "Hulk", 2, 1, blueprint_mode="bpo")
    plan = engine.plan_index_run(conn, ref, snap, persist=False)

    mine = {s.role: s.qty for s in stages(plan, line) if s.type_id == ion}
    assert mine == {"stock": 1, "buy": need - 1}
    row = plan.items[ion]
    assert row.order_buy_qty == need - 1
    # ... the order's, and no more — which the date forces: on the
    # build-ahead list and counted on, not on the Buy list (user ruling
    # 2026-12-20), where nothing is bought for the pipeline's jobs either.
    assert (row.order_ready_qty, row.recommended_buy_qty) == (need - 1, 0)
    draw = engine._planned_consumption(conn, ref, plan.items)[ion]
    assert draw > need  # the pipeline's hulls draw it too
    codes = [code for code, _text in plan.orders.schedule.lines[line].warnings]
    assert orders.WARN_TIGHT in codes and orders.WARN_STOCK in codes
    # The order's two hulls still start; the pipeline's wait for thrusters.
    hull_row = plan.items[hulk]
    assert hull_row.install_runs == 2 and hull_row.install_limited_by == ion


def test_working_stock_is_left_alone_while_there_is_time(conn, ref):
    """The same line and order with the full chain depth of lead time:
    nothing is taken from the line's stock — the order's stages are built
    as late as possible instead."""
    snap, _hulk = g._steady_hulk(conn, ref)
    line = add_order(conn, ref, "Hulk", 2, 5)
    plan = engine.plan_index_run(conn, ref, snap, persist=False)
    assert not stages(plan, line, "stock") and not stages(plan, line, "buy")
    assert stages(plan, line, "build")


def test_spare_stock_covers_an_order_and_is_held_for_it(conn, ref):
    """No pipeline makes Zealots, and the hangar holds every component
    two of them need: that stock is nobody's working stock, so the order
    claims it — the hull can start now — and, wanted two runs out, the
    claim is held (the rows' targets carry it) with nothing built."""
    zealot = ref.type_id("Zealot")
    line = add_order(conn, ref, "Zealot", 2, 3)
    # (the line is invented: its hull jobs draw at the invented copy's ME)
    me, _te = engine.order_me_te(conn, ref, store.special_order_line(conn, line))
    inputs = hull_inputs(conn, ref, "Zealot", 2, me=me)
    snap = g.snapshot(ref)
    snap.on_hand = dict(inputs)

    plan = engine.plan_index_run(conn, ref, snap, persist=False)
    result = plan.orders.schedule.lines[line]
    assert result.earliest_run == 1
    claimed = {s.type_id: s.qty for s in stages(plan, line, "spare")}
    buildable = {
        t: q for t, q in inputs.items() if ref.blueprint_for_product(t) is not None
    }
    assert claimed == buildable
    assert not stages(plan, line, "build") and not stages(plan, line, "buy")
    for type_id, qty in buildable.items():
        row = plan.items[type_id]
        assert (row.order_hold_qty, row.target_stock_qty) == (qty, qty)
        assert (row.deficit_qty, row.recommended_build_qty, row.recommended_buy_qty) == (0, 0, 0)
    assert plan.items[zealot].runs_allocated == 0


# --- the build-ahead list (user rulings 2026-12-18) ------------------------------


def _probe(ref, type_id):
    blueprint = ref.blueprint_for_product(type_id)
    return engine.PlanItem(
        type_id=type_id, name=ref.type_info(type_id).name,
        item_class=industry.classify_item(ref, type_id, blueprint.activity_id),
        depth=0, blueprint_id=blueprint.blueprint_id,
        activity_id=blueprint.activity_id, portion_size=blueprint.portion_size,
    )


def test_the_build_ahead_list_adds_up(conn, ref):
    """Two orders due now. What the date forces them to buy is ONE list
    for both, at the index being planned; under it, every job that
    builds those items from raw materials — an item's units are what the
    short list and the jobs above it ask of it, each job is sized to
    exactly that, a step always comes after the steps under it, and what
    the jobs buy is exactly what they draw that is not built."""
    conn.execute("UPDATE settings SET input_purchase_margin = 0")
    first = add_order(conn, ref, "Zealot", 2, 1, name="First")
    second = add_order(conn, ref, "Zealot", 3, 1, name="Second")
    plan = engine.plan_index_run(conn, ref, g.snapshot(ref), persist=False)
    built = plan.orders.prebuild

    forced: dict = {}
    for stage in plan.orders.schedule.stages():
        assert not stage.forced or (stage.role, stage.run) == ("buy", 1)
        if stage.forced:
            split = forced.setdefault(stage.type_id, {})
            split[stage.line_id] = split.get(stage.line_id, 0) + stage.qty
    assert forced
    assert {row["type_id"]: row["lines"] for row in built["short"]} == {
        type_id: {str(line): qty for line, qty in sorted(split.items())}
        for type_id, split in forced.items()
    }
    assert all(set(row["lines"]) == {str(first), str(second)} for row in built["short"])
    assert all(
        (row["need_run"], row["qty"]) == (1, sum(row["lines"].values()))
        for row in built["short"]
    )
    assert built["run_number"] == 1

    jobs = {job["type_id"]: job for job in built["jobs"]}
    assert len(jobs) == len(built["jobs"]) and set(forced) <= set(jobs)
    draw_of = engine._draw_calculator(conn, ref)
    wanted = {type_id: sum(split.values()) for type_id, split in forced.items()}
    bought: dict = {}
    under: dict = {}
    for type_id, job in jobs.items():
        blueprint = ref.blueprint_for_product(type_id)
        portion = blueprint.portion_size
        assert job["runs"] == math.ceil(job["units"] / portion)
        assert job["made"] == job["runs"] * portion >= job["units"]
        assert job["jobs"] * job["runs_per_job"] >= job["runs"] > (job["jobs"] - 1) * job["runs_per_job"]
        assert job["job_hours"] == pytest.approx(job["runs_per_job"] * job["hours_per_run"])
        for material_id, qty in draw_of(_probe(ref, type_id), job["runs"], job["jobs"]).items():
            if material_id in jobs:
                wanted[material_id] = wanted.get(material_id, 0) + qty
                under.setdefault(type_id, []).append(material_id)
            else:
                bought[material_id] = bought.get(material_id, 0) + qty
    assert {type_id: job["units"] for type_id, job in jobs.items()} == wanted
    assert {buy["type_id"]: buy["qty"] for buy in built["buys"]} == bought
    assert all(buy["kind"] in ("raw", "market", "bought") for buy in built["buys"])
    assert not {buy["type_id"] for buy in built["buys"]} & set(jobs)

    for type_id, job in jobs.items():
        inputs = [jobs[m] for m in under.get(type_id, [])]
        assert job["step"] == 1 + max((j["step"] for j in inputs), default=0)
        assert job["ready_hours"] == pytest.approx(
            job["job_hours"] + max((j["ready_hours"] for j in inputs), default=0.0)
        )
    assert built["steps"] == max(job["step"] for job in jobs.values()) > 1
    assert [job["step"] for job in built["jobs"]] == sorted(job["step"] for job in built["jobs"])
    assert built["hours"] == pytest.approx(max(jobs[t]["ready_hours"] for t in forced))
    for row in built["short"]:
        assert row["ready_hours"] == pytest.approx(jobs[row["type_id"]]["ready_hours"])
        assert row["buy_isk"] > row["build_isk"] > 0  # forced: building is the cheaper
    assert built["buy_isk"] == pytest.approx(sum(row["buy_isk"] for row in built["short"]))

    # Stored with the forward ledger, and read back as it was worked out.
    engine.refresh_order_schedule(conn, ref, g.snapshot(ref))
    stored = store.order_prebuild(conn)
    assert stored.pop("computed_at")
    assert stored == json.loads(json.dumps(built))


def test_nothing_forced_leaves_no_build_ahead_list(conn, ref):
    """An order with the whole chain's lead time buys nothing for the
    date: the list is empty, and none is stored — also once an earlier
    one was."""
    tight = add_order(conn, ref, "Zealot", 2, 1, name="Tight")
    engine.refresh_order_schedule(conn, ref, g.snapshot(ref))
    assert store.order_prebuild(conn)["short"]
    order_id = store.special_order_line(conn, tight)["order_id"]
    store.update_special_order(conn, order_id, target_run_number=9)
    conn.commit()
    plan = engine.refresh_order_schedule(conn, ref, g.snapshot(ref))
    assert plan.prebuild["short"] == [] and plan.prebuild["jobs"] == []
    assert store.order_prebuild(conn) is None
    store.update_special_order(conn, order_id, status="cancelled")
    conn.commit()
    assert engine.refresh_order_schedule(conn, ref, g.snapshot(ref)) is None
    assert store.order_prebuild(conn) is None


# --- slots ---------------------------------------------------------------------


def test_order_jobs_take_their_slots_first(conn, ref):
    """A pool too small for the standard line alone. An order's hull due
    now gets its jobs in full; the standard work is allocated what is
    left, and a standard item that loses a slot to the order buys more."""
    g.add_pipeline(conn, ref, "Hulk", 8)
    snap = g.snapshot(ref, mfg=12, reaction=10)
    standard = engine.plan_index_run(conn, ref, snap, persist=False)
    line = add_order(conn, ref, "Zealot", 2, 1)
    plan = engine.plan_index_run(conn, ref, snap, persist=False)

    zealot = plan.items[ref.type_id("Zealot")]
    hull, = stages(plan, line, "hull")
    assert (zealot.order_runs, zealot.jobs_allocated, zealot.runs_allocated) == (
        hull.runs, hull.jobs, hull.runs
    )
    assert not zealot.capacity_limited and zealot.install_runs == hull.runs
    losers = [
        (item, standard.items[type_id])
        for type_id, item in plan.items.items()
        if type_id in standard.items
        and item.activity_id == MFG
        and item.jobs_allocated < standard.items[type_id].jobs_allocated
    ]
    assert losers
    assert all(
        item.recommended_buy_qty > before.recommended_buy_qty
        for item, before in losers
        if item.price_snapshot is not None and item.order_runs == 0
    )
    # The pool is still the pool: what can START never exceeds it.
    for activity, pool in ((MFG, 12), (REACTION, 10)):
        assert sum(
            i.install_jobs or 0 for i in plan.items.values()
            if i.activity_id == activity
        ) <= pool


# --- exact quantities, shared hulls ----------------------------------------------


def test_a_shared_hull_keeps_the_pipelines_copies_and_adds_the_order_exactly(conn, ref):
    """A Hulk pipeline of 8 on 10-run copies builds 10 (whole copies); an
    order for 3 more adds exactly 3 — 13 runs, not 20. The pipeline's
    copies stay as they are: the order's hulls are its own jobs."""
    g.add_pipeline(conn, ref, "Hulk", 8, runs_per_bpc=10)
    line = add_order(conn, ref, "Hulk", 3, 1, blueprint_mode="bpo")
    plan = engine.plan_index_run(conn, ref, g.snapshot(ref), persist=False)
    row = plan.items[ref.type_id("Hulk")]
    assert plan.orders.bpc_limits[line] is None  # an original: uncapped
    assert (row.requested_qty, row.order_qty, row.bpc_runs_limit) == (8, 3, 10)
    assert (row.total_runs_needed, row.runs_allocated) == (13, 13)
    assert row.wave_qty == 11  # 8 requested + 3 ordered until a job is in
    # The order's three runs are its own jobs, on top of the jobs the
    # pipeline's ten take at the row's window.
    hull, = stages(plan, line, "hull")
    assert hull.runs == 3
    assert row.jobs_needed_unconstrained == row.jobs_allocated == (
        math.ceil(10 / row.max_runs_per_job) + hull.jobs
    )


# --- every blueprint figure is the line's own (user ruling 2026-12-18) -----------


def test_an_orders_hull_jobs_run_at_the_lines_figures_on_a_shared_row(conn, ref):
    """A Hulk pipeline of 8 on 10-run copies at the blueprint's ME, and an
    order for 3 Hulks on bought one-run copies at ME 0 — entered on the
    order, never read from the pipeline. On the one Hulk row the order's
    three runs are three jobs drawn at ME 0; the pipeline's ten runs stay
    one job at the blueprint's ME and its own Runs / BPC."""
    # (a window long enough that Runs / BPC, not the job time, packs the jobs)
    conn.execute(
        "UPDATE settings SET input_purchase_margin = 0, max_run_duration_hours = 720"
    )
    g.add_pipeline(conn, ref, "Hulk", 8, runs_per_bpc=10)
    hulk = ref.type_id("Hulk")
    blueprint = ref.blueprint_for_product(hulk)
    std_me, _te = store.me_te_resolver(conn)(blueprint.blueprint_id, blueprint.activity_id)
    assert std_me != 0  # the two figures differ, or this proves nothing
    line = add_order(
        conn, ref, "Hulk", 3, 1, blueprint_mode="bpc", runs_per_bpc=1,
        bpc_cost_isk=5_000_000, me=0, te=0,
    )
    plan = engine.plan_index_run(conn, ref, g.snapshot(ref), persist=False)

    assert plan.orders.figures[line] == (0, 0)
    assert plan.orders.bpc_limits[line] == 1
    hull, = stages(plan, line, "hull")
    assert (hull.runs, hull.jobs) == (3, 3)
    row = plan.items[hulk]
    assert row.order_groups == ((3, 3, 0),)
    # The row's window is still the pipeline's: its copies, the
    # blueprint's TE.
    assert (row.bpc_runs_limit, row.te_override) == (10, None)
    assert (row.total_runs_needed, row.runs_allocated) == (13, 13)
    assert (row.jobs_needed_unconstrained, row.jobs_allocated) == (1 + 3, 4)

    # What the row draws: the order's jobs at the line's ME, the
    # pipeline's at the blueprint's — worked out from the game data.
    ion = "Ion Thruster"
    order_draw = 3 * one_job_draw(conn, ref, "Hulk", ion, 1, 0)
    std_draw = one_job_draw(conn, ref, "Hulk", ion, 10, std_me)
    assert order_draw > 3 * one_job_draw(conn, ref, "Hulk", ion, 1, std_me)
    draw_of = engine._draw_calculator(conn, ref)
    assert draw_of(row, 13, 4)[ref.type_id(ion)] == order_draw + std_draw
    assert engine._planned_consumption(conn, ref, plan.items)[ref.type_id(ion)] == (
        order_draw + std_draw
    )
    # ... the order's first: its three runs alone are its own draw.
    assert draw_of(row, 3, 3)[ref.type_id(ion)] == order_draw
    # The schedule asked for exactly that of the level below.
    wanted = sum(
        s.qty for s in stages(plan, line)
        if s.type_id == ref.type_id(ion) and s.run == 1 and s.role != "build"
    )
    assert wanted == order_draw

    # The blueprint's own setting moves the pipeline's draw, not the
    # order's; the line's ME moves the order's, not the pipeline's.
    store.set_blueprint_setting(conn, blueprint.blueprint_id, 5, 10)
    moved = engine.plan_index_run(conn, ref, g.snapshot(ref), persist=False)
    assert moved.items[hulk].order_groups == ((3, 3, 0),)
    assert engine._planned_consumption(conn, ref, moved.items)[ref.type_id(ion)] == (
        order_draw + one_job_draw(conn, ref, "Hulk", ion, 10, 5)
    )
    store.update_special_order_line(conn, line, me=10)
    moved = engine.plan_index_run(conn, ref, g.snapshot(ref), persist=False)
    assert engine._planned_consumption(conn, ref, moved.items)[ref.type_id(ion)] == (
        3 * one_job_draw(conn, ref, "Hulk", ion, 1, 10)
        + one_job_draw(conn, ref, "Hulk", ion, 10, 5)
    )
    # Planning wrote nothing on the blueprint.
    assert conn.execute(
        "SELECT me_level, te_level FROM blueprint_setting WHERE blueprint_id = ?",
        (blueprint.blueprint_id,),
    ).fetchone()[:] == (5, 10)


def test_a_row_only_an_order_builds_takes_the_lines_window(conn, ref):
    """No pipeline makes Zealots: the row is the order's alone, so the
    line's Runs / BPC and TE set its window as well as its ME its draw."""
    conn.execute("UPDATE settings SET max_run_duration_hours = 720")
    line = add_order(
        conn, ref, "Zealot", 5, 1, blueprint_mode="bpc", runs_per_bpc=2,
        bpc_cost_isk=1_000_000, me=4, te=8,
    )
    plan = engine.plan_index_run(conn, ref, g.snapshot(ref), persist=False)
    row = plan.items[ref.type_id("Zealot")]
    hull, = stages(plan, line, "hull")
    assert (hull.runs, hull.jobs) == (5, 3)  # two runs a copy
    assert row.order_groups == ((5, 3, 4),)
    assert (row.bpc_runs_limit, row.te_override, row.max_runs_per_job) == (2, 8, 2)
    assert (row.total_runs_needed, row.jobs_allocated, row.runs_allocated) == (5, 3, 5)
    tritanium_like = next(iter(hull_inputs(conn, ref, "Zealot", 1)))
    draw = engine._draw_calculator(conn, ref)(row, 5, 3)
    # 5 runs in 3 jobs — two of two runs, one of one — at the line's ME.
    name = ref.type_info(tritanium_like).name
    assert draw[tritanium_like] == (
        2 * one_job_draw(conn, ref, "Zealot", name, 2, 4)
        + one_job_draw(conn, ref, "Zealot", name, 1, 4)
    )
    # A slower blueprint (TE 0) takes longer a run than a researched one.
    store.update_special_order_line(conn, line, te=0)
    slower = engine.plan_index_run(conn, ref, g.snapshot(ref), persist=False)
    assert slower.items[ref.type_id("Zealot")].time_per_run > row.time_per_run


def test_hull_jobs_already_started_come_off_the_orders_own_jobs(conn, ref):
    """Two of an order's three Hulks are installed this cycle: one run of
    the order's is left to start, and only that one still draws at the
    line's ME — the rest of the row is the pipeline's."""
    g.add_pipeline(conn, ref, "Hulk", 8)
    line = add_order(
        conn, ref, "Hulk", 3, 1, blueprint_mode="bpc", runs_per_bpc=1,
        bpc_cost_isk=5_000_000, me=0, te=0,
    )
    hulk = ref.type_id("Hulk")
    snap = g.snapshot(ref)
    snap.in_progress[hulk] = 2
    snap.job_starts = {hulk: [["2026-01-01T06:00:00Z", 1]] * 2}
    plan = engine.plan_index_run(
        conn, ref, snap, persist=False, cycle_cut="2026-01-01 00:00:00"
    )
    row = plan.items[hulk]
    assert engine._order_wave(row) == (2, 1)
    assert row.order_groups == ((1, 1, 0),)
    assert plan.orders.figures[line] == (0, 0)
    # 8 of the pipeline's and 1 of the order's still to start.
    assert row.total_runs_needed == 9
    assert engine._order_jobs(row) == 1


def test_an_invented_line_runs_at_its_own_invention_choice(conn, ref):
    """A T2 hull is invented at the LINE's choice — whatever a pipeline
    of the same hull is set to: ME 2 / TE 4 with no decryptor, the
    decryptor's modifiers on top."""
    g.add_pipeline(conn, ref, "Hulk", 8)  # builds from an original
    plain = add_order(conn, ref, "Hulk", 1, 1)
    decryptor = next(d for d in ref.decryptors() if d.me_mod and d.run_mod)
    boosted = add_order(
        conn, ref, "Hulk", 1, 1, name="Boosted", blueprint_mode="invented",
        decryptor_type_id=decryptor.type_id,
    )
    line = lambda line_id: store.special_order_line(conn, line_id)  # noqa: E731
    assert engine.order_invention_choice(conn, ref, line(plain))[1] is None
    assert engine.order_me_te(conn, ref, line(plain)) == (
        config.INVENTED_BASE_ME, config.INVENTED_BASE_TE
    )
    assert engine.order_invention_choice(conn, ref, line(boosted))[1].type_id == decryptor.type_id
    assert engine.order_me_te(conn, ref, line(boosted)) == (
        config.INVENTED_BASE_ME + decryptor.me_mod,
        config.INVENTED_BASE_TE + decryptor.te_mod,
    )
    assert engine.order_bpc_runs(conn, ref, line(boosted)) == 1 + decryptor.run_mod
    plan = engine.plan_index_run(conn, ref, g.snapshot(ref), persist=False)
    assert [me for _runs, _jobs, me in plan.items[ref.type_id("Hulk")].order_groups] == [
        config.INVENTED_BASE_ME, config.INVENTED_BASE_ME + decryptor.me_mod,
    ]


def test_installs_count_to_the_order_first(conn, ref):
    """Five Hulks installed this cycle on a row carrying a pipeline's 8
    and an order's 3: the order's three are in, two of the pipeline's —
    six more to start."""
    g.add_pipeline(conn, ref, "Hulk", 8)
    add_order(conn, ref, "Hulk", 3, 1)
    hulk = ref.type_id("Hulk")
    snap = g.snapshot(ref)
    snap.in_progress[hulk] = 5
    snap.job_starts = {hulk: [["2026-01-01T06:00:00Z", 1]] * 5}
    plan = engine.plan_index_run(
        conn, ref, snap, persist=False, cycle_cut="2026-01-01 00:00:00"
    )
    row = plan.items[hulk]
    assert (row.installed_qty, row.wave_qty) == (5, 11)
    assert engine._order_wave(row) == (3, 0)
    assert engine._std_installed(row) == 2
    assert (row.deficit_qty, row.total_runs_needed, row.runs_allocated) == (6, 6, 6)


def test_an_order_hull_no_pipeline_makes_ignores_hulls_in_the_hangar(conn, ref):
    """An order always builds its hulls: finished ones on hand are not
    claimed (and not planned as chain stock either)."""
    add_order(conn, ref, "Zealot", 2, 1)
    zealot = ref.type_id("Zealot")
    snap = g.snapshot(ref)
    snap.on_hand[zealot] = 7
    plan = engine.plan_index_run(conn, ref, snap, persist=False)
    row = plan.items[zealot]
    assert (row.order_qty, row.deficit_qty, row.runs_allocated) == (2, 2, 2)
    assert row.recommended_buy_qty == 0


# --- persistence: the run's shares, the ledger, the lines' summaries --------------


def test_a_persisted_plan_records_the_shares_and_the_ledger(conn, ref):
    """The run's own stages become its order shares (one row per stage,
    on the plan row of its type); every stage of every run is the forward
    ledger; the line carries its earliest index, its scheduled index and
    its warnings. A re-plan in place replaces all three."""
    line = add_order(conn, ref, "Hulk", 3, 2)
    snap = g.snapshot(ref)
    plan = engine.plan_index_run(conn, ref, snap)

    shares = store.order_run_rows(conn, line_id=line)
    assert {row["run_number"] for row in shares} == {1}
    assert collections.Counter(row["role"] for row in shares) == collections.Counter(
        s.role for s in stages(plan, line, run=1)
    )
    by_type = {(row["type_id"], row["role"]): row for row in shares}
    for stage in stages(plan, line, run=1):
        row = by_type[(stage.type_id, stage.role)]
        assert (row["qty"], row["runs"], row["need_run"]) == (
            stage.qty, stage.runs, stage.need_run
        )
    ledger = store.order_commitments(conn, line)
    assert len(ledger) == len(stages(plan, line))
    assert {row["run_number"] for row in ledger} == {1, 2}
    stored = store.special_order_line(conn, line)
    assert stored["earliest_run_number"] == 5
    assert stored["scheduled_run_number"] == 2
    assert [w[0] for w in json.loads(stored["warnings"])] == ["tight"]
    held = conn.execute(
        "SELECT COUNT(*) FROM index_run_item WHERE index_run_id = ? "
        "AND order_hold_qty > 0",
        (plan.index_run_id,),
    ).fetchone()[0]
    assert held == len(stages(plan, line, "build", run=1))

    again = engine.plan_index_run(
        conn, ref, snap, replace_index_run_id=plan.index_run_id
    )
    assert again.index_run_id == plan.index_run_id
    assert len(store.order_run_rows(conn, line_id=line)) == len(shares)
    assert len(store.order_commitments(conn, line)) == len(ledger)


def test_closing_the_order_empties_the_ledger_at_the_next_plan(conn, ref):
    line = add_order(conn, ref, "Hulk", 3, 4)
    snap = g.snapshot(ref)
    plan = engine.plan_index_run(conn, ref, snap)
    assert store.order_commitments(conn, line)
    order_id = store.special_order_line(conn, line)["order_id"]
    store.update_special_order(conn, order_id, status="cancelled")
    conn.commit()
    again = engine.plan_index_run(
        conn, ref, snap, replace_index_run_id=plan.index_run_id
    )
    assert again.orders is None
    assert store.order_commitments(conn) == []
    assert store.order_run_rows(conn, line_id=line) == []
    assert not any(i.recommended_build_qty for i in again.items.values())


def test_order_schedule_is_the_plans_schedule(conn, ref):
    """engine.order_schedule — what the Special Orders tab recalculates
    from — works out exactly what a plan does, without planning."""
    snap, _hulk = g._steady_hulk(conn, ref)
    add_order(conn, ref, "Hulk", 2, 1, name="Rush")
    add_order(conn, ref, "Zealot", 3, 4, name="Later")
    plan = engine.plan_index_run(conn, ref, snap, persist=False)
    alone = engine.order_schedule(conn, ref, snap)
    assert [s.as_row() for s in alone.schedule.stages()] == [
        s.as_row() for s in plan.orders.schedule.stages()
    ]
    assert {k: v.summary() for k, v in alone.schedule.lines.items()} == {
        k: v.summary() for k, v in plan.orders.schedule.lines.items()
    }

    refreshed = engine.refresh_order_schedule(conn, ref, snap)
    assert len(store.order_commitments(conn)) == len(refreshed.schedule.stages())
    assert conn.execute("SELECT COUNT(*) FROM index_run").fetchone()[0] == 0


# --- the hull's jobs as ESI shows them ---------------------------------------------


def _window(conn, plan, opened, completed):
    conn.execute(
        "UPDATE index_run SET opened_at = ?, completed_at = ?, status = 'complete' "
        "WHERE index_run_id = ?",
        (opened, completed, plan.index_run_id),
    )
    conn.commit()


def test_a_hull_job_esi_never_saw_keeps_the_line_owed_and_late(conn, ref):
    """Three hulls due in run 1; the job record covers the run's cycle
    and shows two started. The line is still owed one: the next plan
    schedules it in the open run, and says the target has passed."""
    line = add_order(conn, ref, "Zealot", 3, 1)
    zealot = ref.type_id("Zealot")
    snap = g.snapshot(ref)
    first = engine.plan_index_run(conn, ref, snap)
    _window(conn, first, "2026-11-01 00:00:00", "2026-11-20 00:00:00")
    store.save_industry_jobs(
        conn,
        [
            {"job_id": n, "type_id": zealot, "activity_id": MFG,
             "start_date": "2026-11-19T10:00:00Z", "runs": 1, "units": 1,
             "status": "active"}
            for n in (1, 2)
        ],
        pulled_at="2026-11-21 00:00:00",
    )
    assert engine.order_started(conn) == {line: 2}

    plan = engine.plan_index_run(conn, ref, snap, persist=False)
    result = plan.orders.schedule.lines[line]
    assert plan.orders.outstanding[line] == 1
    assert result.scheduled_run == 2 == plan.orders.run_number
    assert "late" in [code for code, _text in result.warnings]
    assert plan.items[zealot].order_qty == 1


def test_a_hull_that_slips_keeps_its_components_and_is_costed_once(conn, ref):
    """Three Zealots due in run 2, their components built for them in
    run 1. Run 2 is executed with ONE hull job on ESI's record: a third
    of what the hull job was to draw counts as used, the rest is still
    the line's own — so run 3 starts the other two from it, takes no
    working stock and buys no component — and the line's cost stays the
    cost of three hulls."""
    from magoo import costing
    from conftest import FairValuePrices

    conn.execute("UPDATE settings SET input_purchase_margin = 0")
    line = add_order(conn, ref, "Zealot", 3, 2)
    zealot = ref.type_id("Zealot")
    prices = FairValuePrices(ref)
    today = costing.OrderPrices(prices, prices, {})

    def cost():
        return costing.order_line_cost(
            conn, ref, store.get_settings(conn),
            store.special_order_line(conn, line), today,
        ).total

    hangar: dict[int, int] = {}
    first = engine.plan_index_run(conn, ref, g.snapshot(ref))
    estimate = cost()
    carry(conn, ref, hangar, first)
    _window(conn, first, "2026-11-01 00:00:00", "2026-11-10 00:00:00")

    snap = g.snapshot(ref)
    snap.on_hand = dict(hangar)
    second = engine.plan_index_run(conn, ref, snap)
    drawn = {s.type_id: s.qty for s in stages(second, line, "own", run=2)}
    assert drawn and second.items[zealot].order_qty == 3
    _window(conn, second, "2026-11-10 00:00:00", "2026-11-20 00:00:00")
    store.save_industry_jobs(
        conn,
        [{"job_id": 1, "type_id": zealot, "activity_id": MFG,
          "start_date": "2026-11-19T10:00:00Z", "runs": 1, "units": 1,
          "status": "active"}],
        pulled_at="2026-11-21 00:00:00",
    )
    entry, = engine.order_hull_runs(conn)
    assert (entry["due"], entry["started"]) == (3, 1)
    own = engine.order_own_stock(conn)[line]
    assert own == {t: q - q // 3 for t, q in drawn.items()}

    # One hull's worth was used; the hangar still holds the rest.
    for type_id, qty in drawn.items():
        hangar[type_id] = hangar.get(type_id, 0) - qty // 3
    snap = g.snapshot(ref)
    snap.on_hand = dict(hangar)
    third = engine.plan_index_run(conn, ref, snap)
    assert third.orders.outstanding[line] == 2
    assert third.items[zealot].order_qty == 2
    assert not stages(third, line, "stock") and not stages(third, line, "buy")
    assert {s.type_id for s in stages(third, line, "own", run=3)} == set(drawn)
    assert cost() == pytest.approx(estimate, rel=0.02)


def test_without_job_coverage_the_plans_figure_stands(conn, ref):
    """No ESI pull covers the executed run's cycle: the hull jobs the
    plan listed count as started (the Profit tab's own fallback)."""
    line = add_order(conn, ref, "Zealot", 3, 1)
    first = engine.plan_index_run(conn, ref, g.snapshot(ref))
    execute(conn, first)
    assert engine.order_started(conn) == {line: 3}
    assert engine.plan_index_run(
        conn, ref, g.snapshot(ref), persist=False
    ).orders is None


# --- prices ---------------------------------------------------------------------------


def test_the_price_sets_cover_an_open_orders_chain(conn, ref):
    """What a plan must price for an order is pulled with everything
    else — and without an open order the sets are the pipelines' alone."""
    g.add_pipeline(conn, ref, "Hulk", 8)
    before = (
        engine.market_type_ids(conn, ref), engine.demand_type_ids(conn, ref),
    )
    line = add_order(conn, ref, "Zealot", 2, 3)
    chain = engine.order_type_ids(conn, ref)
    assert ref.type_id("Zealot") in chain and len(chain) > 20
    assert chain <= engine.market_type_ids(conn, ref)
    assert chain <= engine.demand_type_ids(conn, ref)
    # An invented hull's datacores are priced too.
    source = ref.invention_source_for_product(ref.type_id("Zealot"), None)
    datacores = {
        m for m, _q in ref.materials(source.t1_blueprint_id, config.ACTIVITY_INVENTION)
    }
    assert datacores <= engine.market_type_ids(conn, ref)

    order_id = store.special_order_line(conn, line)["order_id"]
    store.update_special_order(conn, order_id, status="delivered")
    conn.commit()
    assert (
        engine.market_type_ids(conn, ref), engine.demand_type_ids(conn, ref),
    ) == before


# --- blueprints ------------------------------------------------------------------------


def test_blueprint_mode_and_runs_per_copy(conn, ref):
    """Read from the game data: a T2 hull is invented (one run a copy),
    a T1 hull builds from an original (uncapped), a pirate hull from a
    bought copy (one run unless the line says otherwise). The line's own
    choice wins — also over a pipeline of the same hull (user ruling
    2026-12-18: nothing on an order is read from a pipeline)."""
    def line_of(hull, **fields):
        return store.special_order_line(
            conn, add_order(conn, ref, hull, 1, 1, **fields)
        )

    assert engine.order_blueprint_mode(ref, line_of("Zealot")) == orders.BLUEPRINT_INVENTED
    assert engine.order_blueprint_mode(ref, line_of("Covetor")) == orders.BLUEPRINT_BPO
    assert engine.order_blueprint_mode(ref, line_of("Machariel")) == orders.BLUEPRINT_BPC
    assert engine.order_blueprint_mode(ref, line_of("Raven Navy Issue")) == orders.BLUEPRINT_BPC
    assert engine.order_blueprint_mode(
        ref, line_of("Zealot", blueprint_mode="bpo")
    ) == orders.BLUEPRINT_BPO

    assert engine.order_bpc_runs(conn, ref, line_of("Zealot")) == 1
    assert engine.order_bpc_runs(conn, ref, line_of("Covetor")) is None
    assert engine.order_bpc_runs(conn, ref, line_of("Machariel")) == 1
    assert engine.order_bpc_runs(conn, ref, line_of("Machariel", runs_per_bpc=3)) == 3
    # Runs / BPC caps the runs per job whatever the blueprint costs — the
    # Pipelines page's rule (user ruling 2026-12-17): an original is
    # uncapped only while the figure is blank.
    assert engine.order_bpc_runs(conn, ref, line_of("Covetor")) is None
    assert engine.order_bpc_runs(conn, ref, line_of("Covetor", runs_per_bpc=4)) == 4
    g.add_pipeline(conn, ref, "Machariel", 4, runs_per_bpc=5)
    assert engine.order_bpc_runs(conn, ref, line_of("Machariel", runs_per_bpc=3)) == 3
    assert engine.order_bpc_runs(conn, ref, line_of("Machariel")) == 1
