"""The fixes of the 2026-12-18 review of special orders, pinned.

Twelve reviewers and ten verifiers went over the uncommitted feature; the
defects they confirmed are fixed in the engine and each fix is held here
by a test that fails on the code as it was. Real reference data, a temp
state database per test, fair-value prices — the engine tests' fixtures.
"""

import dataclasses
import json
import re

import pytest

import golden_plans as g
from conftest import FairValuePrices
from magoo import config, costing, engine, holds, industry, orders, store, web
from test_special_orders_engine import add_order, carry, execute, stages
from test_special_orders_web import (
    _add, _flags, _line_figures, _open, _plan, _prebuild, _row, _state, _text,
)

MFG = config.ACTIVITY_MANUFACTURING
REACTION = config.ACTIVITY_REACTION


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    c = g.fresh_conn(tmp_path / "state.sqlite")
    yield c
    c.close()


def _to_bring(item) -> int:
    """What a plan still wants BROUGHT IN of a row: what its Buy list
    buys, and what the orders' build-ahead list brings (user ruling
    2026-12-20: an order's date-forced units are off the Buy list — the
    plan counts on them all the same)."""
    return item.recommended_buy_qty + item.order_ready_qty


def _packed_by_copies(conn) -> None:
    """A window long enough that Runs / BPC, not the job time, packs the
    hull jobs; no purchase margin, so a purchase is exactly a draw."""
    conn.execute(
        "UPDATE settings SET input_purchase_margin = 0, max_run_duration_hours = 720"
    )


def _job_draw(conn, ref, hull: str, runs: int, me: int) -> dict[int, int]:
    """What ONE job of `runs` runs of the hull draws at ME `me`, per
    material — from the game data and the facility, not through the
    planner's draw function."""
    hull_id = ref.type_id(hull)
    blueprint = ref.blueprint_for_product(hull_id)
    setting = store.get_class_settings(conn).get(
        industry.classify_item(ref, hull_id, blueprint.activity_id),
        industry.NPC_STATION,
    )
    mat_mult = industry.build_multiplier(
        ref, setting, blueprint.activity_id, "material",
        group_id=ref.type_info(hull_id).group_id,
    )
    return {
        material_id: industry.required_quantity(runs, base, me, mat_mult)
        for material_id, base in ref.materials(blueprint.blueprint_id, blueprint.activity_id)
    }


def _std_me(conn, ref, hull: str) -> int:
    blueprint = ref.blueprint_for_product(ref.type_id(hull))
    me, _te = store.me_te_resolver(conn)(blueprint.blueprint_id, blueprint.activity_id)
    return me


# --- the install check on a row an order shares with a pipeline ---------------


def test_a_pipelines_runs_on_a_shared_row_never_take_another_orders_stock(conn, ref):
    """Review 2026-12-18 (critical): two pipelines, Hulk and Mackinaw, and
    an order line on each hull, both due now. The two hulls are built
    from the same components, and what is bought is exactly what the two
    ORDERS draw. The install check served a shared row whole — so the
    first row's pipeline runs took the components bought for the other
    row's order, and ordered hulls did not install (on the user's data:
    3 of 10 Nidhoggurs). Only the order's runs go first; the pipelines'
    runs on both rows wait, as "no purchase for the pipelines' gap"
    rules."""
    _packed_by_copies(conn)
    g.add_pipeline(conn, ref, "Hulk", 8, runs_per_bpc=10)
    g.add_pipeline(conn, ref, "Mackinaw", 8, runs_per_bpc=10)
    copies = dict(blueprint_mode="bpc", runs_per_bpc=1, bpc_cost_isk=1.0, me=0, te=0)
    hulk_line = add_order(conn, ref, "Hulk", 3, 1, name="A", **copies)
    mack_line = add_order(conn, ref, "Mackinaw", 2, 1, name="B", **copies)
    # The T1 hulls are on hand, so only the shared components are scarce.
    hangar = {ref.type_id("Covetor"): 20, ref.type_id("Retriever"): 20}
    plan = engine.plan_index_run(conn, ref, g.snapshot(ref, on_hand=hangar), persist=False)

    hulk, mack = plan.items[ref.type_id("Hulk")], plan.items[ref.type_id("Mackinaw")]
    assert (hulk.order_qty, hulk.runs_allocated) == (3, 13)
    assert (mack.order_qty, mack.runs_allocated) == (2, 12)
    # Something both hulls draw was bought for the orders, and only for them.
    shared = {
        s.type_id for s in stages(plan, hulk_line, "buy")
    } & {s.type_id for s in stages(plan, mack_line, "buy")}
    assert shared
    # Every ordered hull installs; not one of the pipelines' does.
    assert (hulk.install_runs, hulk.install_jobs) == (3, 3)
    assert (mack.install_runs, mack.install_jobs) == (2, 2)
    assert hulk.install_limited_by in shared and mack.install_limited_by in shared
    # ... and what the order's jobs draw is there for them.
    draw_of = engine._draw_calculator(conn, ref)
    for row in (hulk, mack):
        for material_id, qty in engine.install_draw_of(draw_of, row).items():
            stock = plan.items[material_id]
            assert qty <= stock.on_hand_qty + stock.in_progress_qty + _to_bring(stock)


def test_an_orders_hull_jobs_keep_their_runs_on_a_shared_row(conn, ref):
    """Review 2026-12-18: a Hulk pipeline on ONE-run copies and an order
    for 6 Hulks on three-run copies. The order's two jobs hold six runs —
    the line's own Runs / BPC — but every job on the row was turned into
    runs at the row's window (the pipeline's one run a copy), so four
    ordered hulls were dropped with every job holding a slot."""
    _packed_by_copies(conn)
    g.add_pipeline(conn, ref, "Hulk", 8, runs_per_bpc=1)
    line = add_order(
        conn, ref, "Hulk", 6, 1, blueprint_mode="bpc", runs_per_bpc=3,
        bpc_cost_isk=1.0, me=0, te=0,
    )
    plan = engine.plan_index_run(conn, ref, g.snapshot(ref), persist=False)

    hull, = stages(plan, line, "hull")
    assert (hull.runs, hull.jobs) == (6, 2)
    row = plan.items[ref.type_id("Hulk")]
    assert row.order_groups == ((6, 2, 0),)
    assert row.bpc_runs_limit == 1  # the row's window is still the pipeline's
    assert (row.jobs_needed_unconstrained, row.jobs_allocated) == (8 + 2, 10)
    assert (row.total_runs_needed, row.runs_allocated) == (8 + 6, 14)
    assert not row.capacity_limited
    assert row.recommended_build_qty == 14
    # The helpers agree at every job count: the order's jobs first.
    assert [engine._runs_in_jobs(row, jobs) for jobs in (0, 1, 2, 3, 10, 11)] == [
        0, 3, 6, 7, 14, 14,
    ]


def test_a_part_installed_shared_row_draws_each_job_once(conn, ref):
    """Review 2026-12-18: the Hulk row holds the order's three one-run
    jobs at ME 0 and the pipeline's ten-run job at the blueprint's ME.
    The hangar feeds the order's three and EIGHT of the pipeline's ten.
    The check judged a partial install with two draws that each started
    from the order's jobs again — the order's runs counted twice, the
    pipeline's short. It installs 11 runs in 4 jobs, and what it says
    they draw is the hangar to the unit."""
    _packed_by_copies(conn)
    g.add_pipeline(conn, ref, "Hulk", 8, runs_per_bpc=10)
    std_me = _std_me(conn, ref, "Hulk")
    assert std_me != 0
    order_job = _job_draw(conn, ref, "Hulk", 1, 0)
    pipeline_job = _job_draw(conn, ref, "Hulk", 8, std_me)
    hangar = {
        material_id: 3 * order_job[material_id] + pipeline_job[material_id]
        for material_id in order_job
        if ref.blueprint_for_product(material_id) is not None
    }
    assert len(hangar) > 5
    line = add_order(
        conn, ref, "Hulk", 3, 1, blueprint_mode="bpc", runs_per_bpc=1,
        bpc_cost_isk=1.0, me=0, te=0,
    )
    plan = engine.plan_index_run(conn, ref, g.snapshot(ref, on_hand=dict(hangar)), persist=False)

    row = plan.items[ref.type_id("Hulk")]
    assert not stages(plan, line, "buy")  # the stock covers the order
    assert (row.runs_allocated, row.jobs_allocated) == (13, 4)
    assert (row.install_runs, row.install_jobs) == (11, 4)
    # (jobs of 1, 1, 1 and 8: the row has no "runs per job" to show —
    # third check 2026-12-19, engine._grouped_per_job)
    assert row.install_per_job == 0
    draw = engine.install_draw_of(engine._draw_calculator(conn, ref), row)
    assert {m: draw[m] for m in hangar} == hangar
    # One more run of the pipeline's would not fit — and the old packing
    # (full jobs of the row's average, then a remainder) is not this draw.
    packed = engine._packed_draw(engine._draw_calculator(conn, ref), row, 11, 4)
    assert any(packed[m] != hangar[m] for m in hangar)


def test_an_orders_stage_is_served_before_the_rows_own_refill(conn, ref):
    """Review 2026-12-18: two component rows draw the same scarce input.
    An order needs some of the first row's runs started this run; the
    rest of that row, and all of the second, are the pipeline's refill.
    Serving the first row whole let its refill take the input ahead of
    the second row. The order's runs go first; the refill of both rows
    shares what is left in proportion."""
    g.add_pipeline(conn, ref, "Hulk", 8)
    snap = g.snapshot(ref)
    plan = engine.plan_index_run(conn, ref, snap, persist=False)
    ion = plan.items[ref.type_id("Ion Thruster")]
    sensor = plan.items[ref.type_id("Magnetometric Sensor Cluster")]
    carbonide = ref.type_id("Crystalline Carbonide")
    draw_of = engine._draw_calculator(conn, ref)
    ion_full = draw_of(ion, ion.runs_allocated, ion.jobs_allocated)[carbonide]
    sensor_full = draw_of(sensor, sensor.runs_allocated, sensor.jobs_allocated)[carbonide]
    assert ion.runs_allocated >= 40 and sensor.runs_allocated >= 40

    order_runs = ion.runs_allocated // 4
    ordered = dataclasses.replace(ion, order_runs=order_runs)
    order_draw = ion_full * order_runs // ion.runs_allocated
    # Enough for the order's runs and for half of both rows' refill.
    scarce = order_draw + (ion_full - order_draw + sensor_full) // 2

    def ration(first_row):
        merged = {ion.type_id: first_row, sensor.type_id: sensor}
        return engine._ration(
            conn, ref, merged, snap,
            lambda m: scarce if m == carbonide else 10**18,
        )

    plain, served = ration(ion), ration(ordered)
    # With no order on it the two rows share alike ...
    assert plain.startable_runs[ion.type_id] / ion.runs_allocated == pytest.approx(
        plain.startable_runs[sensor.type_id] / sensor.runs_allocated, abs=0.05
    )
    # ... with one, its runs are on top, and the refill still shares alike.
    assert served.startable_runs[ion.type_id] >= order_runs
    refill = (served.startable_runs[ion.type_id] - order_runs) / (
        ion.runs_allocated - order_runs
    )
    other = served.startable_runs[sensor.type_id] / sensor.runs_allocated
    assert 0.3 < other < 0.7
    assert refill == pytest.approx(other, abs=0.05)
    assert served.limited_by[ion.type_id] == carbonide
    assert served.limited_by[sensor.type_id] == carbonide
    # Nothing is drawn that is not there.
    assert served.remaining[carbonide] >= 0


def test_a_row_only_an_order_builds_drops_the_jobs_already_started(conn, ref):
    """Review 2026-12-18: an order for 10 Hulks on one-run copies and NO
    Hulk pipeline, six of them installed this cycle. The row an order
    alone puts in the plan was trimmed before its installs were stamped
    on it, so it kept all ten jobs — ten slots for four runs. Four runs,
    four jobs, four slots."""
    _packed_by_copies(conn)
    g.add_pipeline(conn, ref, "Mackinaw", 8)  # some standard work, not on this hull
    line = add_order(
        conn, ref, "Hulk", 10, 1, blueprint_mode="bpc", runs_per_bpc=1,
        bpc_cost_isk=1.0, me=0, te=0,
    )
    hulk = ref.type_id("Hulk")
    snap = g.snapshot(ref)
    snap.in_progress[hulk] = 6
    snap.job_starts = {hulk: [["2026-01-01T06:00:00Z", 1]] * 6}
    plan = engine.plan_index_run(
        conn, ref, snap, persist=False, cycle_cut="2026-01-01 00:00:00"
    )

    row = plan.items[hulk]
    assert row.order_row and row.installed_qty == 6
    assert engine._order_wave(row) == (6, 4)
    assert row.order_groups == ((4, 4, 0),)
    assert (row.total_runs_needed, row.runs_allocated) == (4, 4)
    assert (row.jobs_needed_unconstrained, row.jobs_allocated) == (4, 4)
    assert engine._order_jobs(row) == 4
    assert plan.orders.figures[line] == (0, 0)


def test_a_shared_rows_standard_jobs_give_up_a_slot_in_their_own_class(conn, ref):
    """Second check (2026-12-19): when the startable jobs exceed a pool
    the install check gives slots up class by class, an order's jobs
    last. It held a row an order shares with a pipeline back WHOLE, so
    the pipeline's jobs on it outranked every other pipeline job. The
    row comes up twice: its standard jobs among the finals (keeping the
    order's), the order's own last of all."""
    def row(name, type_id, saving, **kw):
        return engine.PlanItem(
            type_id=type_id, name=name, item_class="x", depth=0,
            blueprint_id=1, activity_id=MFG, portion_size=1, max_runs_per_job=1,
            build_savings_per_unit=saving, **kw,
        )

    shared = row("Shared hull", 1, 50.0, install_jobs=5, order_runs=3,
                 order_groups=((3, 3, 0),), order_group_runs=3)
    final = row("Other hull", 2, 10.0, install_jobs=4)
    stage = row("Stage", 3, 99.0, install_jobs=6)
    refill = row("Backfilled", 4, 99.0, install_jobs=2, backfilled_jobs=2)
    turns = engine._trim_order([shared, final, stage, refill], finals={1, 2})
    assert [(item.name, keep) for item, keep in turns] == [
        ("Backfilled", 0),
        ("Stage", 0),
        ("Other hull", 0),   # the finals, least saving first ...
        ("Shared hull", 3),  # ... the shared row's standard jobs among them
        ("Shared hull", 0),  # and the order's own jobs last of all
    ]


# --- what is bought for an order ----------------------------------------------


def test_an_orders_purchase_comes_on_top_of_what_the_row_buys_for_itself(conn, ref):
    """Review 2026-12-18: a steady Hulk line whose Ion Thrusters the
    market beats building — the row BUYS its deficit — with none in the
    hangar, and an order for two more Hulks, due now. The schedule buys
    the order's thrusters too (the market beats them). Phase 7 netted
    the order's units against the row's own purchase, so one purchase
    was counted for both and the row ended the cycle below target by the
    order's draw (7.5B under-bought on the user's run). The order's
    units are bought on top."""
    snap, hulk = g._steady_hulk(conn, ref)
    ion = ref.type_id("Ion Thruster")
    prices = FairValuePrices(ref, overrides={ion: 1.0})
    snap = dataclasses.replace(snap, prices=prices, adjusted_prices=prices)
    snap.on_hand.pop(ion, None)
    standard = engine.plan_index_run(conn, ref, snap, persist=False)
    before = standard.items[ion]
    assert before.recommended_build_qty == 0 and before.recommended_buy_qty > 0
    need = engine._draw_calculator(conn, ref)(standard.items[hulk], 2, 2)[ion]

    line = add_order(conn, ref, "Hulk", 2, 1, blueprint_mode="bpo")
    plan = engine.plan_index_run(conn, ref, snap, persist=False)

    mine = {s.role: (s.qty, s.forced) for s in stages(plan, line) if s.type_id == ion}
    assert mine == {"buy": (need, False)}  # the market's price, not the date
    row = plan.items[ion]
    assert row.order_buy_qty == need and row.recommended_build_qty == 0
    # The row's own purchase, and the order's on top of it ...
    assert row.recommended_buy_qty == before.recommended_buy_qty + need
    # ... so the row still ends the cycle at its target.
    draw = engine._planned_consumption(conn, ref, plan.items)[ion]
    assert row.recommended_buy_qty - draw >= row.target_stock_qty
    assert not row.low_stock


# --- reactions ----------------------------------------------------------------


def test_a_reaction_only_an_order_needs_runs_no_full_window(conn, ref):
    """Review 2026-12-18: an order with no pipeline behind it. The
    reactions it needs are rows only the order builds — a full window's
    surplus would be bought and built for nobody. They run what the
    order asked for, in uniform jobs, and the schedule asked for exactly
    that."""
    conn.execute("UPDATE settings SET input_purchase_margin = 0")
    line = add_order(conn, ref, "Hulk", 3, 3)
    plan = engine.plan_index_run(conn, ref, g.snapshot(ref), persist=False)

    reactions = [
        i for i in plan.items.values()
        if i.activity_id == REACTION and i.runs_allocated
    ]
    assert reactions
    for row in reactions:
        asked = sum(
            s.runs for s in stages(plan, line, "build", run=1)
            if s.type_id == row.type_id
        )
        assert row.order_row and not engine._saturating_reaction(ref, row)
        # The plan runs what the schedule asked for, and all of it installs.
        assert row.order_runs == row.runs_allocated == asked > 0
        assert row.install_runs == row.runs_allocated
    # ... which is less than the slots' full windows.
    assert any(
        row.runs_allocated < row.jobs_allocated * row.max_runs_per_job
        for row in reactions
    )


def test_a_reaction_the_pipelines_share_keeps_its_full_window(conn, ref):
    """The same order beside a Hulk pipeline: the reactions are the
    pipeline's rows too, and they fill their slots' windows as they
    always do — that rounding is the row's. The line still asks only for
    the runs it needs (review 2026-12-18)."""
    conn.execute("UPDATE settings SET input_purchase_margin = 0")
    g.add_pipeline(conn, ref, "Hulk", 8)
    line = add_order(conn, ref, "Hulk", 3, 3)
    plan = engine.plan_index_run(conn, ref, g.snapshot(ref), persist=False)

    asked = {
        s.type_id: s.runs for s in stages(plan, line, "build", run=1)
        if s.activity_id == REACTION
    }
    assert asked
    for type_id, runs in asked.items():
        row = plan.items[type_id]
        assert not row.order_row and engine._saturating_reaction(ref, row)
        assert row.runs_allocated == row.jobs_allocated * row.max_runs_per_job
        assert row.order_runs == runs < row.runs_allocated
        # The order's runs install first; the pipeline's refill of the
        # window has nothing in the hangar to run on.
        assert row.install_runs == runs
    # ... and the line's ask is its own need, not rounded to windows.
    assert any(runs % plan.items[type_id].max_runs_per_job for type_id, runs in asked.items())


# --- the market beats building, as deep as the book is cheap -------------------


def _thruster_book(conn, ref, cheap_units: int):
    """A hub order book for the Ion Thruster alone: `cheap_units` at 1 ISK
    (far below what building one costs), everything behind them at the
    fair-value quote (dearer than building)."""
    ion = ref.type_id("Ion Thruster")
    quote = FairValuePrices(ref).get(ion)
    return ion, {store.BUY_VENUE_HUB: {ion: [(1.0, cheap_units), (quote, 10**12)]}}


def test_an_order_buys_the_cheap_rungs_and_builds_the_rest(conn, ref):
    """Review 2026-12-18: the book holds 100 Ion Thrusters cheaper than
    building; an order two runs out needs more. It buys the 100 in the
    run they are needed and BUILDS the rest a run earlier — it used to
    read the whole need as a purchase at the best quote, with no build
    scheduled and a cost the book could not deliver."""
    conn.execute("UPDATE settings SET input_purchase_margin = 0")
    ion, book = _thruster_book(conn, ref, 100)
    line = add_order(conn, ref, "Hulk", 3, 2, blueprint_mode="bpo")
    plan = engine.plan_index_run(
        conn, ref, g.snapshot(ref, sell_ladders=book), persist=False
    )
    mine = {(s.role, s.run): s for s in stages(plan, line) if s.type_id == ion}
    need = sum(s.qty for s in mine.values())
    assert need > 100
    assert set(mine) == {("buy", 2), ("build", 1)}
    assert (mine["buy", 2].qty, mine["buy", 2].forced_qty) == (100, 0)
    assert mine["build", 1].qty == need - 100
    # Nothing of the thruster is on the build-ahead list: none is date-forced
    # (what the date forces is a level down — the inputs of that build).
    assert not [row for row in plan.orders.prebuild["short"] if row["type_id"] == ion]


def test_the_orders_cheap_units_are_not_bought_twice_by_the_row(conn, ref):
    """Review 2026-12-18: a Hulk pipeline with an empty hangar and an
    order for two Hulks due now; the book holds 100 cheap Ion Thrusters.
    The order buys them (and, the date forcing the rest, the dearer ones
    it still needs). The row's own build-or-buy split walks the rungs
    BEHIND the order's — it used to count the same 100 for itself as
    well and buy their place dearer than building."""
    conn.execute("UPDATE settings SET input_purchase_margin = 0")
    ion, book = _thruster_book(conn, ref, 100)
    g.add_pipeline(conn, ref, "Hulk", 8)
    snap = g.snapshot(ref, sell_ladders=book)
    alone = engine.plan_index_run(conn, ref, snap, persist=False).items[ion]
    assert alone.market_buy_qty == 100  # with no order the row takes them

    line = add_order(conn, ref, "Hulk", 2, 1, blueprint_mode="bpo")
    plan = engine.plan_index_run(conn, ref, snap, persist=False)
    buy, = [s for s in stages(plan, line, "buy") if s.type_id == ion]
    assert buy.qty > 100 and buy.forced_qty == buy.qty - 100
    row = plan.items[ion]
    assert (row.order_buy_qty, row.order_market_qty) == (buy.qty, 100)
    assert row.market_buy_qty == 0  # the cheap rungs are the order's
    # ... and nothing is bought twice: the Buy list carries the order's
    # 100 cheap units, the build-ahead list the ones the date forces
    # (user ruling 2026-12-20) — and the plan counts on both.
    assert (row.recommended_buy_qty, row.order_ready_qty) == (100, buy.forced_qty)
    short, = [r for r in plan.orders.prebuild["short"] if r["type_id"] == ion]
    assert short["qty"] == buy.forced_qty


# --- what an order's purchases still ahead are priced at ------------------------


def _ahead(conn, ref, hull="Hulk", qty=3, target=5):
    """An order every stage of which is still ahead: scheduled, nothing
    planned. (line row, settings, the quote prices.)"""
    conn.execute("UPDATE settings SET input_purchase_margin = 0")
    line_id = add_order(conn, ref, hull, qty, target)
    engine.refresh_order_schedule(conn, ref, g.snapshot(ref))
    prices = FairValuePrices(ref)
    return store.special_order_line(conn, line_id), store.get_settings(conn), prices


def _biggest_raw_purchase(conn, ref):
    totals = costing.order_estimate_totals(conn)
    return max(
        ((key, units) for key, units in totals.items()
         if ref.blueprint_for_product(key[1]) is None),
        key=lambda entry: entry[1],
    )


def _unit_cost(cost, type_id, run):
    return next(
        l.cost.unit_cost for l in cost.lines
        if l.cost.type_id == type_id and l.run_number == run and l.role == "raw"
    )


def test_a_purchase_still_ahead_is_priced_at_the_fill_of_what_the_orders_buy(conn, ref):
    """Review 2026-12-18: an estimate priced every unit at the best
    quote, whatever the quantity — a large order of a thin item read
    billions cheaper than any plan could buy it (Zirnitra x100: a 12.7%
    margin on the page, 1% once the book is walked). The purchase is
    priced at the order book walked for the whole quantity the open
    orders buy of the type in that run, as the plan will price it."""
    row, settings, prices = _ahead(conn, ref)
    (run, raw), units = _biggest_raw_purchase(conn, ref)
    quote = prices.get(raw)
    at_quote = costing.order_line_cost(
        conn, ref, settings, row, costing.OrderPrices(prices, prices, {})
    )
    assert _unit_cost(at_quote, raw, run) == pytest.approx(quote)

    half = units // 2

    def book(type_id, qty):
        if type_id != raw:
            return None
        return costing.fill_merged(
            [(quote, half), (2 * quote, 10**12)], None, qty, 0.0, 0.0, 0.0
        )

    walked = costing.order_line_cost(
        conn, ref, settings, row,
        costing.OrderPrices(
            prices, prices, {}, fill=book,
            buy_totals=costing.order_estimate_totals(conn),
        ),
    )
    blended = (quote * half + 2 * quote * (units - half)) / units
    assert _unit_cost(walked, raw, run) == pytest.approx(blended)
    assert walked.total > at_quote.total and not walked.thin
    assert {l.status for l in walked.lines} == {costing.ORDER_ESTIMATE}


def test_units_the_book_does_not_hold_are_flagged(conn, ref):
    """... and where the book holds fewer units than the orders need, the
    rest is priced at the last order walked and the line says so: the
    estimate is a floor."""
    row, settings, prices = _ahead(conn, ref)
    (run, raw), units = _biggest_raw_purchase(conn, ref)
    quote = prices.get(raw)
    held = units // 3

    def book(type_id, qty):
        if type_id != raw:
            return None
        return costing.fill_merged([(quote, held)], None, qty, 0.0, 0.0, 0.0)

    cost = costing.order_line_cost(
        conn, ref, settings, row,
        costing.OrderPrices(
            prices, prices, {}, fill=book,
            buy_totals=costing.order_estimate_totals(conn),
        ),
    )
    assert cost.thin == {raw: units - held}
    assert _unit_cost(cost, raw, run) == pytest.approx(quote)


def test_one_purchase_of_a_type_is_one_walk_whichever_lines_it_is_for(conn, ref):
    """Two lines buy the same raw in the same run: the book is walked for
    the two together — each line's units cost the blend, not the cheap
    rung twice."""
    row, settings, prices = _ahead(conn, ref)
    other = add_order(conn, ref, "Hulk", 3, 5, name="Second")
    engine.refresh_order_schedule(conn, ref, g.snapshot(ref))
    (run, raw), units = _biggest_raw_purchase(conn, ref)
    mine = sum(
        r["qty"] for r in store.order_commitments(conn)
        if r["type_id"] == raw and r["run_number"] == run and r["role"] == "raw"
    )
    assert units == mine  # both lines' purchases, summed
    one = sum(
        r["qty"] for r in store.order_commitments(conn, row["line_id"])
        if r["type_id"] == raw and r["run_number"] == run and r["role"] == "raw"
    )
    assert 0 < one < units and other != row["line_id"]


def test_a_stage_no_plan_carried_is_an_estimate_whatever_became_of_its_run(conn, ref):
    """Review 2026-12-18: run 1 is planned, THEN an order due in it is
    saved (saving an order never re-plans a run), and the run is marked
    executed as it stood. The ledger still dates stages of the line in
    run 1 — stages that never ran. They were costed ACTUAL at the
    executed run's prices; no plan carried them, so they are estimates."""
    conn.execute("UPDATE settings SET input_purchase_margin = 0")
    g.add_pipeline(conn, ref, "Hulk", 8)
    snap = g.snapshot(ref)
    plan = engine.plan_index_run(conn, ref, snap)
    line_id = add_order(conn, ref, "Hulk", 3, 1)
    engine.refresh_order_schedule(conn, ref, snap)
    assert not store.order_run_rows(conn, line_id=line_id)
    assert {r["run_number"] for r in store.order_commitments(conn, line_id)} == {1}
    conn.execute(
        "UPDATE index_run SET status = 'complete', completed_at = datetime('now') "
        "WHERE index_run_id = ?", (plan.index_run_id,),
    )
    conn.commit()

    prices = FairValuePrices(ref)
    cost = costing.order_line_cost(
        conn, ref, store.get_settings(conn),
        store.special_order_line(conn, line_id),
        costing.OrderPrices(prices, prices, {}),
    )
    staged = [l for l in cost.lines if l.run_number == 1]
    assert staged and {l.status for l in staged} == {costing.ORDER_ESTIMATE}
    assert cost.actual == 0 and cost.is_estimate


def test_the_ready_lists_cost_to_buy_walks_the_book(conn, ref):
    """Review 2026-12-18: the build-ahead list priced buying an item at
    its best quote times the quantity. With 10 Ion Thrusters on the book
    at the quote and everything behind them three times dearer, buying
    the date-forced quantity costs what the book charges for all of it —
    and with only those 10 on the book, the rest is flagged as beyond
    it."""
    conn.execute("UPDATE settings SET input_purchase_margin = 0")
    ion = ref.type_id("Ion Thruster")
    quote = FairValuePrices(ref).get(ion)
    line = add_order(conn, ref, "Hulk", 3, 1, blueprint_mode="bpo")

    def short_row(ladder):
        snap = g.snapshot(ref, sell_ladders={store.BUY_VENUE_HUB: {ion: ladder}})
        plan = engine.plan_index_run(conn, ref, snap, persist=False)
        row, = [r for r in plan.orders.prebuild["short"] if r["type_id"] == ion]
        buy, = [s for s in stages(plan, line, "buy") if s.type_id == ion]
        assert row["qty"] == buy.forced_qty == buy.qty > 10
        return row

    deep = short_row([(quote, 10), (3 * quote, 10**12)])
    raw_cost = quote * 10 + 3 * quote * (deep["qty"] - 10)
    assert deep["buy_isk"] >= raw_cost > 2 * quote * deep["qty"]
    assert deep["buy_isk"] < raw_cost * 1.5  # the freight leg, not another price
    assert deep["beyond_book"] == 0
    thin = short_row([(quote, 10)])
    assert thin["beyond_book"] == thin["qty"] - 10


def _hub_book(c, type_id, ladder) -> None:
    """The cached Jita book of one type, as a price refresh stores it."""
    region = store.get_settings(c).price_region_id
    c.execute("DELETE FROM hub_sell_order WHERE type_id = ?", (type_id,))
    c.executemany(
        "INSERT INTO hub_sell_order (region_id, type_id, price, volume_remain) "
        "VALUES (?, ?, ?, ?)",
        [(region, type_id, price, volume) for price, volume in ladder],
    )
    c.commit()


def test_the_page_walks_the_cached_book_for_a_purchase_still_ahead(seeded_client, ref):
    """The seam the costing tests above do not reach: the PAGE hands the
    cached order books and the open orders' purchase totals to the
    estimate (web._order_prices). With the book of the line's largest
    raw purchase half as deep as the orders need and everything behind
    it twice as dear, the line's cost on the page is higher by exactly
    that; with nothing behind the first rung the cost is the floor and
    the line is flagged thin market."""
    line = _add(seeded_client, ref, "Hulk", 3, target=5)
    c = _state()
    (run, raw), units = _biggest_raw_purchase(c, ref)
    used = sum(
        row["cost_qty"] for row in store.order_commitments(c, line)
        if row["type_id"] == raw and row["run_number"] == run and row["role"] == "raw"
    )
    quote = FairValuePrices(ref).get(raw)

    def shown(ladder):
        _hub_book(c, raw, ladder)
        page = _text(seeded_client.get("/orders"))
        return _line_figures(_row(page, line))[1], _flags(page, line)

    at_quote, flags = shown([])
    assert "thin market" not in flags
    half = units // 2
    walked, flags = shown([(quote, half), (2 * quote, 10**12)])
    blended = (quote * half + 2 * quote * (units - half)) / units
    assert walked - at_quote == pytest.approx((blended - quote) * used, rel=1e-4)
    assert walked > at_quote and "thin market" not in flags
    floor, flags = shown([(quote, half)])
    assert floor == pytest.approx(at_quote, rel=1e-9) and "thin market" in flags
    c.close()


def test_the_ready_list_says_when_the_book_is_thinner_than_the_quantity(
    seeded_client, ref
):
    """... and the build-ahead list's cost to buy carries the same sign:
    a date-forced item the books hold fewer units of than the orders
    need is marked thin beside its cost to buy."""
    _add(seeded_client, ref, "Hulk", 3, target=1)
    c = _state()
    ion = ref.type_id("Ion Thruster")

    def cost_to_buy():
        assert seeded_client.post("/orders/recalculate").status_code == 302
        section = _prebuild(_text(seeded_client.get("/orders")))
        assert section["short_headers"][4] == "Cost to buy"
        row, = [r for r in section["short"] if r[0] == "Ion Thruster"]
        return row[4]

    assert "thin" not in cost_to_buy()
    _hub_book(c, ion, [(FairValuePrices(ref).get(ion), 10)])
    assert "thin" in cost_to_buy()
    c.close()


def test_an_estimate_is_walked_on_top_of_what_the_row_already_buys(conn, ref):
    """Second check (2026-12-19): the estimate walked the book for the
    orders' units alone. In the open run the row already buys the
    pipelines' units (and the lines the run carries) from the same book;
    in a run not planned yet the pipelines will buy a cycle's worth of
    every raw input again. One thin input the pipelines also buy read
    199M a unit where the plans paid 244M and more — a line shown at a
    profit planned at a loss. The orders' units are walked on top."""
    conn.execute("UPDATE settings SET input_purchase_margin = 0")
    g.add_pipeline(conn, ref, "Hulk", 8)
    snap = g.snapshot(ref)
    plan = engine.plan_index_run(conn, ref, snap)  # run 1: the pipelines' own buys
    add_order(conn, ref, "Hulk", 3, 3)  # stages in runs 1, 2 and 3; not taken in
    engine.refresh_order_schedule(conn, ref, snap)
    ledger: dict[tuple[int, int], int] = {}
    for row in store.order_commitments(conn):
        if row["role"] in ("buy", "raw"):
            key = (row["run_number"], row["type_id"])
            ledger[key] = ledger.get(key, 0) + row["qty"]
    rows = {
        row["type_id"]: row for row in conn.execute(
            "SELECT type_id, blueprint_id, recommended_buy_qty, cycle_need_qty "
            "FROM index_run_item WHERE index_run_id = ?", (plan.index_run_id,),
        )
    }
    totals = costing.order_estimate_totals(conn)
    assert set(totals) == set(ledger)
    open_run = [k for k in ledger if k[0] == 1 and rows[k[1]]["recommended_buy_qty"]]
    later_raw = [
        k for k in ledger
        if k[0] > 1 and k[1] in rows and rows[k[1]]["blueprint_id"] is None
        and rows[k[1]]["cycle_need_qty"]
    ]
    assert open_run and later_raw
    for key in open_run:  # on top of what the open run's row already buys
        assert totals[key] == ledger[key] + rows[key[1]]["recommended_buy_qty"]
    for key in later_raw:  # on top of one cycle of the pipelines' own need
        assert totals[key] == ledger[key] + rows[key[1]]["cycle_need_qty"]
    for key in ledger:  # an item the pipelines build: the orders' units alone
        if key[0] > 1 and key[1] in rows and rows[key[1]]["blueprint_id"] is not None:
            assert totals[key] == ledger[key]


def test_a_planned_purchase_the_book_cannot_fill_keeps_the_thin_sign(conn, ref):
    """Second check (2026-12-19): the "thin market" sign was raised by
    estimates only — it vanished the moment the open run took the stage
    in, although the run's own row was left with units no order on the
    book covers and the cost was still a floor."""
    conn.execute("UPDATE settings SET input_purchase_margin = 0")
    line = add_order(conn, ref, "Hulk", 3, 1, blueprint_mode="bpo")
    probe = engine.plan_index_run(conn, ref, g.snapshot(ref), persist=False)
    raw = max(
        (i for i in probe.items.values() if not i.buildable),
        key=lambda i: i.recommended_buy_qty,
    )
    quote = FairValuePrices(ref).get(raw.type_id)
    book = {store.BUY_VENUE_HUB: {raw.type_id: [(quote, raw.recommended_buy_qty // 2)]}}
    plan = engine.plan_index_run(conn, ref, g.snapshot(ref, sell_ladders=book))
    unfilled = plan.items[raw.type_id].unfilled_qty
    assert unfilled > 0
    prices = FairValuePrices(ref)
    cost = costing.order_line_cost(
        conn, ref, store.get_settings(conn), store.special_order_line(conn, line),
        costing.OrderPrices(prices, prices, {}),
    )
    assert {l.status for l in cost.lines if l.cost.type_id == raw.type_id} == {
        costing.ORDER_PLANNED
    }
    assert cost.thin == {raw.type_id: unfilled}


def test_a_deleted_orders_hulls_come_back_to_the_pipelines_count(conn, ref):
    """Second check (2026-12-19): an order deleted while the open run
    listed it, and the run then marked executed as it stood. The row
    keeps the order's units (order_qty) but no line is left to credit:
    of the 11 Hulks ESI shows installed the pipeline counted 8 — three
    hulls lost from its Units and its profit for good. With the line
    gone they are the pipeline's."""
    pipeline_id = g.add_pipeline(conn, ref, "Hulk", 8)
    line = add_order(conn, ref, "Hulk", 3, 1)
    hulk = ref.type_id("Hulk")
    plan = engine.plan_index_run(conn, ref, g.snapshot(ref))
    assert plan.items[hulk].order_qty == 3
    store.delete_special_order_line(conn, line)  # deleted while the run lists it ...
    conn.execute(
        "UPDATE index_run SET opened_at = '2026-11-01 00:00:00', "
        "completed_at = '2026-11-20 00:00:00', status = 'complete' "
        "WHERE index_run_id = ?",
        (plan.index_run_id,),
    )
    conn.commit()  # ... and the run executed as it stood: all 11 installed
    store.save_industry_jobs(
        conn,
        [
            {"job_id": 100 + n, "type_id": hulk, "activity_id": MFG,
             "start_date": "2026-11-19T10:00:00Z", "runs": 1, "units": 1,
             "status": "active"}
            for n in range(11)
        ],
        pulled_at="2026-11-21 00:00:00",
    )
    assert conn.execute(
        "SELECT order_qty FROM index_run_item WHERE index_run_id = ? AND type_id = ?",
        (plan.index_run_id, hulk),
    ).fetchone()[0] == 3
    cost = costing.hull_cost(
        conn, ref, store.get_settings(conn), plan.index_run_id, pipeline_id
    )
    assert cost.hulls_from_esi and cost.hulls_per_cycle == 11


def test_a_stage_built_of_a_pipelines_final_is_no_hull_of_the_pipelines(conn, ref):
    """Seventh check (2026-12-20). The Covetor pipeline builds three a
    run; an order's two Hulks, due the run after, need two Covetors
    built now, on the same row. ESI cannot tell the stage's jobs from
    the pipeline's — and the Profit tab counted every Covetor job as the
    pipeline's hull (the user's run 5: 18 Archons for an order's
    Salvations read as built by a pipeline that had started none, 18
    hulls and their profit too many). The run's stage share comes off
    first, as the settlement takes it."""
    pipeline_id = g.add_pipeline(conn, ref, "Covetor", 3)
    add_order(conn, ref, "Hulk", 2, 2)
    covetor = ref.type_id("Covetor")
    plan = engine.plan_index_run(conn, ref, g.snapshot(ref))
    assert not plan.items[covetor].order_qty  # (no order's hull is due on the row)
    assert conn.execute(
        "SELECT SUM(a.qty) FROM index_run_item_order a "
        "JOIN index_run_item i USING (index_run_item_id) "
        "WHERE i.index_run_id = ? AND i.type_id = ? AND a.role = 'build'",
        (plan.index_run_id, covetor),
    ).fetchone()[0] == 2
    conn.execute(
        "UPDATE index_run SET opened_at = '2026-11-01 00:00:00', "
        "completed_at = '2026-11-20 00:00:00', status = 'complete' "
        "WHERE index_run_id = ?",
        (plan.index_run_id,),
    )
    conn.commit()

    def units(jobs):
        store.save_industry_jobs(
            conn,
            [
                {"job_id": 100 + n, "type_id": covetor, "activity_id": MFG,
                 "start_date": "2026-11-19T10:00:00Z", "runs": 1, "units": 1,
                 "status": "active"}
                for n in range(jobs)
            ],
            pulled_at="2026-11-21 00:00:00",
        )
        cost = costing.hull_cost(
            conn, ref, store.get_settings(conn), plan.index_run_id, pipeline_id
        )
        assert cost.hulls_from_esi
        return cost.hulls_per_cycle, cost.hulls_planned

    # Two jobs went in: the stage's (taken to be whole) — none of the
    # pipeline's three.
    assert units(2) == (0, 3)
    # All five: three are the pipeline's.
    assert units(5) == (3, 3)
    # User ruling 2026-12-20 (question I, "books only") hands a
    # cancelled order's HULLS to the pipeline — not what a run built as
    # its stage (independent check of the ruling's build): those two
    # Covetors may already be inside the order's own Hulk jobs. Released
    # with the hulls, the user's run 5 gained 28 hulls and 14.4B of
    # profit at the cancel — hulls two orders' jobs had consumed. The
    # stage stays off the pipeline's count.
    order_id = conn.execute("SELECT order_id FROM special_order").fetchone()[0]
    store.update_special_order(conn, order_id, status="cancelled")
    conn.commit()
    assert units(5) == (3, 3)


def test_a_cancelled_orders_hulls_are_the_pipelines_on_the_books(conn, ref):
    """User ruling 2026-12-20 (question I: "Yes, books only"). Eight
    Hulks a run for the pipeline, three for an order, all eleven
    installed and the run executed. Cancelled after that, the order kept
    its three exactly as a delivered order does: the Profit tab and the
    Index Runs list counted eight, although the three stand in the
    hangar and are sold as the pipeline's output (on the user's run 4:
    80 hulls and 52.4B of profit in nobody's figures). Cancelled, they
    are the pipeline's on the books — and only there: the line's record
    of what was started stands, so no plan moves. Delivered keeps them
    with the order; reopened, the order nets them again."""
    pipeline_id = g.add_pipeline(conn, ref, "Hulk", 8)
    line = add_order(conn, ref, "Hulk", 3, 1)
    hulk = ref.type_id("Hulk")
    plan = engine.plan_index_run(conn, ref, g.snapshot(ref))
    assert plan.items[hulk].order_qty == 3
    conn.execute(
        "UPDATE index_run SET opened_at = '2026-11-01 00:00:00', "
        "completed_at = '2026-11-20 00:00:00', status = 'complete' "
        "WHERE index_run_id = ?",
        (plan.index_run_id,),
    )
    conn.commit()
    store.save_industry_jobs(
        conn,
        [
            {"job_id": 100 + n, "type_id": hulk, "activity_id": MFG,
             "start_date": "2026-11-19T10:00:00Z", "runs": 1, "units": 1,
             "status": "active"}
            for n in range(11)
        ],
        pulled_at="2026-11-21 00:00:00",
    )
    order_id = store.special_order_line(conn, line)["order_id"]

    def units(status=None):
        if status:
            store.update_special_order(conn, order_id, status=status)
            conn.commit()
        cost = costing.hull_cost(
            conn, ref, store.get_settings(conn), plan.index_run_id, pipeline_id
        )
        assert cost.hulls_from_esi
        return cost.hulls_per_cycle

    assert units() == 8               # open: three of the eleven are the order's
    assert units("delivered") == 8    # delivered: they stay on the order's books
    assert units("cancelled") == 11   # cancelled: the pipeline's
    assert engine.order_started(conn) == {line: 3}  # (the books only)
    assert units("open") == 8         # reopened: the order nets them again


@pytest.mark.parametrize("status", [None, "delivered", "cancelled"])
def test_a_deleted_orders_hulls_are_the_pipelines_whatever_it_was(conn, ref, status):
    """User ruling 2026-12-21 ("What it does today is good"). Deleting an
    order takes its lines with it, and the hulls runs started for it
    are the pipeline's on the books from then on — open, cancelled or
    DELIVERED (hulls that were handed over: a delivered order deleted to
    tidy the list adds 80 hulls and 52.4B to the user's run 4). The
    other way — a delivered order's hulls staying off the books after
    the delete — was put to the user and not taken."""
    pipeline_id = g.add_pipeline(conn, ref, "Hulk", 8)
    line = add_order(conn, ref, "Hulk", 3, 1)
    hulk = ref.type_id("Hulk")
    plan = engine.plan_index_run(conn, ref, g.snapshot(ref))
    _executed_with_jobs(conn, plan, hulk, 11, record=True)
    order_id = store.special_order_line(conn, line)["order_id"]
    if status:
        store.update_special_order(conn, order_id, status=status)
        conn.commit()

    def units() -> int:
        cost = costing.hull_cost(
            conn, ref, store.get_settings(conn), plan.index_run_id, pipeline_id
        )
        assert cost.hulls_from_esi
        return cost.hulls_per_cycle

    assert units() == (11 if status == "cancelled" else 8)
    store.delete_special_order(conn, order_id)
    conn.commit()
    assert units() == 11


# --- a stage is counted as far as the row built it -------------------------------


def _executed_with_jobs(conn, plan, type_id: int, jobs: int, record: bool = False) -> None:
    """The run executed, and the job record of its cycle: `jobs` one-unit
    jobs of the type, started inside it. `record`: as the Mark executed
    button does it — what the run built as the orders' stages is kept
    with the run (store.stamp_run_stages)."""
    if record:
        store.stamp_run_stages(conn, plan.index_run_id)
    conn.execute(
        "UPDATE index_run SET opened_at = '2026-11-01 00:00:00', "
        "completed_at = '2026-11-20 00:00:00', status = 'complete' "
        "WHERE index_run_id = ?",
        (plan.index_run_id,),
    )
    conn.commit()
    store.save_industry_jobs(
        conn,
        [
            {"job_id": 100 + n, "type_id": type_id, "activity_id": MFG,
             "start_date": "2026-11-19T10:00:00Z", "runs": 1, "units": 1,
             "status": "active"}
            for n in range(jobs)
        ],
        pulled_at="2026-11-21 00:00:00",
    )


def _stage_shares(conn, plan, type_id: int) -> dict[str, int]:
    """{role: units} the orders hold on the run's row of the type."""
    return {
        row["role"]: row["units"]
        for row in conn.execute(
            "SELECT a.role, SUM(a.qty) AS units FROM index_run_item_order a "
            "JOIN index_run_item i USING (index_run_item_id) "
            "WHERE i.index_run_id = ? AND i.type_id = ? GROUP BY a.role",
            (plan.index_run_id, type_id),
        )
    }


def _stage_row(conn, plan, type_id: int) -> tuple[int, int, int]:
    """(installed, deficit, wave) as the run's row of the type saved them."""
    return tuple(
        conn.execute(
            "SELECT installed_qty, deficit_qty, wave_qty FROM index_run_item "
            "WHERE index_run_id = ? AND type_id = ?",
            (plan.index_run_id, type_id),
        ).fetchone()
    )


@pytest.mark.parametrize(
    "staged, installed, deficit, wave, built",
    [
        (18, 0, 24, 6, 18),   # nothing covered: the wave and the whole stage to build
        (18, 0, 12, 6, 6),    # twelve in the hangar: six of the stage built
        (18, 0, 6, 6, 0),     # the hangar covers it all: the wave alone
        (18, 12, 0, 6, 6),    # ... the same row once its twelve jobs are in
        (18, 18, 6, 6, 18),   # a sitting six short of 24: the stage first
        (10, 94, 6, 90, 10),  # 84 order hulls inside the wave, the stage whole
        (2, 0, 4, 2, 2),      # an order-only row: its hull units are the wave
        (2, 0, 3, None, 2),   # a row with no wave takes nothing off
        (2, 0, 1, None, 1),
        (5, 0, 3, 6, 0),      # never below nothing
        (0, 9, 9, 3, 0),      # no stage, none built
        (None, None, None, None, 0),
    ],
)
def test_stage_built_is_what_the_row_built_past_its_wave(
    staged, installed, deficit, wave, built
):
    assert store.stage_built(staged, installed, deficit, wave) == built


@pytest.mark.parametrize(
    "hangar, jobs, expected",
    [
        (0, 5, (3, 3)),  # nothing covered: five jobs, three of them the pipeline's
        (0, 2, (0, 3)),  # ... a sitting three short: the stage first
        (1, 4, (3, 3)),  # one Covetor covers one of the stage's two
        (1, 3, (2, 3)),  # ... a sitting one short: the stage's one first
        (2, 3, (3, 3)),  # the hangar covers the stage: three jobs, all the pipeline's
        (5, 3, (3, 3)),
    ],
)
def test_a_stage_the_hangar_covered_takes_no_hull_from_the_pipeline(
    conn, ref, hangar, jobs, expected
):
    """Independent check of ruling I's build (2026-12-20). The schedule
    dates an order's stage on the pipeline's row whether or not stock
    covers it; the row nets it against its free stock — unsold hulls of
    an earlier wave, a closed order's hulls — and builds only the rest.
    The Profit tab took the whole share off the pipeline's count all the
    same: with twelve unsold Archons in the hangar the user's run 5
    built twelve — six of them the pipeline's wave — and counted none
    (six hulls and 3.2B of profit missing from the run). Only what the
    row built of the stage comes off; a short sitting still fills the
    stage first."""
    pipeline_id = g.add_pipeline(conn, ref, "Covetor", 3)
    add_order(conn, ref, "Hulk", 2, 2)
    covetor = ref.type_id("Covetor")
    plan = engine.plan_index_run(conn, ref, g.snapshot(ref, on_hand={covetor: hangar}))
    # The schedule's share is the whole stage either way ...
    assert _stage_shares(conn, plan, covetor) == {"build": 2}
    # ... and the row builds the wave and what the hangar does not cover.
    covered = min(2, hangar)
    assert _stage_row(conn, plan, covetor) == (0, 3 + 2 - covered, 3)
    _executed_with_jobs(conn, plan, covetor, jobs)
    assert (
        store.order_stage_built(conn).get((plan.index_run_id, covetor), 0)
        == 2 - covered
    )
    cost = costing.hull_cost(
        conn, ref, store.get_settings(conn), plan.index_run_id, pipeline_id
    )
    assert cost.hulls_from_esi
    assert (cost.hulls_per_cycle, cost.hulls_planned) == expected


def test_the_stage_figure_stands_as_the_jobs_go_in(conn, ref):
    """The figure is read from the row as it was last planned — and a
    press after the sitting plans it afresh: the jobs that went in are
    installed, nothing is left to build, and the stage unit that was
    built now stands in the free stock. One Covetor in the hangar covers
    one of the stage's two; the row builds four. One stage unit before
    the sitting, part-way through it and after it."""
    pipeline_id = g.add_pipeline(conn, ref, "Covetor", 3)
    add_order(conn, ref, "Hulk", 2, 2)
    covetor = ref.type_id("Covetor")
    snap = g.snapshot(ref, on_hand={covetor: 1})
    plan = engine.plan_index_run(conn, ref, snap)
    assert _stage_row(conn, plan, covetor) == (0, 4, 3)

    def press(jobs: int) -> tuple[int, int, int]:
        snap.in_progress[covetor] = jobs
        snap.job_starts = {covetor: [["2026-11-19T10:00:00Z", 1]] * jobs}
        engine.plan_index_run(
            conn, ref, snap, replace_index_run_id=plan.index_run_id,
            cycle_cut="2026-11-01 00:00:00",
        )
        assert _stage_shares(conn, plan, covetor) == {"build": 2}
        return _stage_row(conn, plan, covetor)

    assert press(2) == (2, 2, 3)   # two of the four are in
    assert store.stage_built(2, 2, 2, 3) == 1
    assert press(4) == (4, 0, 3)   # all four
    assert store.stage_built(2, 4, 0, 3) == 1
    _executed_with_jobs(conn, plan, covetor, 4)
    assert store.order_stage_built(conn)[plan.index_run_id, covetor] == 1
    cost = costing.hull_cost(
        conn, ref, store.get_settings(conn), plan.index_run_id, pipeline_id
    )
    assert cost.hulls_from_esi
    assert (cost.hulls_per_cycle, cost.hulls_planned) == (3, 3)


def _recorded(conn, plan, type_id: int):
    """What Mark executed recorded for the run's row of the type (None:
    nothing)."""
    row_id = conn.execute(
        "SELECT index_run_item_id FROM index_run_item "
        "WHERE index_run_id = ? AND type_id = ?",
        (plan.index_run_id, type_id),
    ).fetchone()[0]
    return store.run_stage_stamp(conn, row_id)


def test_the_rest_of_a_whole_copy_reads_as_the_stage_after_a_press(conn, ref):
    """A known limit, pinned (§11 Special orders (9); second check of
    ruling I's build, 2026-12-21). Covetors come in 10-run copies; the
    pipeline asks six, an order's Hulks need eighteen built now and
    twelve stand in the hangar: twelve to build, two whole copies —
    twenty — go in. Six of them are the stage. A press after the sitting
    re-rounds the wave to one copy, and the row then reads ten of the
    twenty as built past its wave: marked executed before that press
    the pipeline counts fourteen hulls, after it ten."""
    pipeline_id = g.add_pipeline(conn, ref, "Covetor", 6, runs_per_bpc=10)
    add_order(conn, ref, "Hulk", 18, 2)
    covetor = ref.type_id("Covetor")
    snap = g.snapshot(ref, on_hand={covetor: 12})
    plan = engine.plan_index_run(conn, ref, snap)
    assert _stage_shares(conn, plan, covetor) == {"build": 18}
    assert _stage_row(conn, plan, covetor) == (0, 12, 6)
    assert plan.items[covetor].runs_allocated == 20
    assert store.stage_built(18, 0, 12, 6) == 6
    snap.in_progress[covetor] = 20
    snap.job_starts = {covetor: [["2026-11-19T10:00:00Z", 1]] * 20}
    engine.plan_index_run(
        conn, ref, snap, replace_index_run_id=plan.index_run_id,
        cycle_cut="2026-11-01 00:00:00",
    )
    assert _stage_row(conn, plan, covetor) == (20, 0, 10)
    _executed_with_jobs(conn, plan, covetor, 20, record=True)
    assert _recorded(conn, plan, covetor) == 10  # (6 is exact)
    cost = costing.hull_cost(
        conn, ref, store.get_settings(conn), plan.index_run_id, pipeline_id
    )
    assert cost.hulls_from_esi and cost.hulls_per_cycle == 10  # (14 is exact)


def test_an_orders_own_draw_of_the_row_is_no_free_stock(conn, ref):
    """Two orders need Covetors for their Hulks in consecutive runs. In
    run 2 the hangar holds the two built for Ann in run 1 — her Hulk
    jobs take them at this sitting — and the row builds the pipeline's
    three and Bob's three. All three of Bob's are the stage: the two in
    the hangar cover nothing (a bound on the figure by the stock the
    cycle found, tried for the whole-copy case above, read 1 here)."""
    g.add_pipeline(conn, ref, "Covetor", 3)
    add_order(conn, ref, "Hulk", 2, 2, name="Ann")
    add_order(conn, ref, "Hulk", 3, 3, name="Bob")
    covetor = ref.type_id("Covetor")
    hangar: dict[int, int] = {}
    first = engine.plan_index_run(conn, ref, g.snapshot(ref))
    carry(conn, ref, hangar, first)
    execute(conn, first)
    hangar[covetor] -= 3  # (the pipeline's own three of run 1 are sold)
    assert hangar[covetor] == 2
    plan = engine.plan_index_run(conn, ref, g.snapshot(ref, on_hand=dict(hangar)))
    assert _stage_shares(conn, plan, covetor) == {"own": 2, "build": 3}
    assert _stage_row(conn, plan, covetor) == (0, 6, 3)
    row = conn.execute(
        "SELECT * FROM index_run_item WHERE index_run_id = ? AND type_id = ?",
        (plan.index_run_id, covetor),
    ).fetchone()
    assert store.row_stage_built(row, 3) == 3


def _stage_units(conn, ref, plan, pipeline_id, covetor):
    cost = costing.hull_cost(
        conn, ref, store.get_settings(conn), plan.index_run_id, pipeline_id
    )
    assert cost.hulls_from_esi
    return (
        cost.hulls_per_cycle,
        cost.hulls_planned,
        store.order_stage_built(conn).get((plan.index_run_id, covetor), 0),
    )


@pytest.mark.parametrize("whole_order", [False, True])
def test_a_stage_the_run_recorded_outlives_the_order(conn, ref, whole_order):
    """Second check of ruling I's build (2026-12-21). What a run built as
    an order's stage was read from the order's shares on the run's rows
    — and those go with the line when the order, or the line, is
    deleted. Removing Beyond 3's Salvation line after its Salvation
    jobs had drawn the 18 Archons put those 18 back on the Archon
    pipeline's Units (943 hulls / 46.5B on run 5, where 925 / 36.9B was
    right); deleting the order to tidy the list did the same. Mark
    executed records the figure with the run, and it stands."""
    pipeline_id = g.add_pipeline(conn, ref, "Covetor", 3)
    line = add_order(conn, ref, "Hulk", 2, 2)
    covetor = ref.type_id("Covetor")
    plan = engine.plan_index_run(conn, ref, g.snapshot(ref))
    _executed_with_jobs(conn, plan, covetor, 5, record=True)
    assert _recorded(conn, plan, covetor) == 2
    assert _stage_units(conn, ref, plan, pipeline_id, covetor) == (3, 3, 2)
    if whole_order:
        store.delete_special_order(conn, store.special_order_line(conn, line)["order_id"])
    else:
        store.delete_special_order_line(conn, line)
    conn.commit()
    assert not _stage_shares(conn, plan, covetor)  # (the shares went with the line)
    assert _stage_units(conn, ref, plan, pipeline_id, covetor) == (3, 3, 2)
    # Executed again as it stands (a run reopened and marked executed
    # without a new plan): the row keeps the record it was given.
    store.stamp_run_stages(conn, plan.index_run_id)
    conn.commit()
    assert _stage_units(conn, ref, plan, pipeline_id, covetor) == (3, 3, 2)


def test_two_stages_on_one_row_keep_what_was_recorded(conn, ref):
    """A plan row's record is written once. Ann's two Hulks and Bob's
    three both need their Covetors built now, on the one row: five
    recorded. Ann's line is deleted and the run executed again as it
    stands (reopened, Mark executed, no new plan): worked out afresh
    from the shares still there the record would drop to Bob's three —
    and Ann's two Covetors, long inside her Hulks, would be the
    pipeline's."""
    pipeline_id = g.add_pipeline(conn, ref, "Covetor", 3)
    ann = add_order(conn, ref, "Hulk", 2, 2, name="Ann")
    add_order(conn, ref, "Hulk", 3, 2, name="Bob")
    covetor = ref.type_id("Covetor")
    plan = engine.plan_index_run(conn, ref, g.snapshot(ref))
    assert _stage_shares(conn, plan, covetor) == {"build": 5}
    _executed_with_jobs(conn, plan, covetor, 8, record=True)
    assert _stage_units(conn, ref, plan, pipeline_id, covetor) == (3, 3, 5)
    store.delete_special_order_line(conn, ann)
    conn.commit()
    assert _stage_shares(conn, plan, covetor) == {"build": 3}
    assert _stage_units(conn, ref, plan, pipeline_id, covetor) == (3, 3, 5)
    store.stamp_run_stages(conn, plan.index_run_id)
    conn.commit()
    assert _recorded(conn, plan, covetor) == 5
    assert _stage_units(conn, ref, plan, pipeline_id, covetor) == (3, 3, 5)


def test_a_run_with_no_record_is_read_from_its_shares(conn, ref):
    """A run executed before the record existed has none: its stage is
    read from the shares, as before — and goes with them."""
    pipeline_id = g.add_pipeline(conn, ref, "Covetor", 3)
    line = add_order(conn, ref, "Hulk", 2, 2)
    covetor = ref.type_id("Covetor")
    plan = engine.plan_index_run(conn, ref, g.snapshot(ref))
    _executed_with_jobs(conn, plan, covetor, 5)
    assert _recorded(conn, plan, covetor) is None
    assert _stage_units(conn, ref, plan, pipeline_id, covetor) == (3, 3, 2)
    store.delete_special_order_line(conn, line)
    conn.commit()
    assert _stage_units(conn, ref, plan, pipeline_id, covetor) == (5, 3, 0)


def test_a_stage_built_for_an_order_deleted_before_the_sitting_is_the_pipelines(conn, ref):
    """The order is deleted while the run still lists it, and the run is
    executed as it stood: five Covetor jobs go in, two of them for
    nobody. Nothing is recorded for an order that is gone — the five
    are the pipeline's (as its hulls are: second check 2026-12-19)."""
    pipeline_id = g.add_pipeline(conn, ref, "Covetor", 3)
    line = add_order(conn, ref, "Hulk", 2, 2)
    covetor = ref.type_id("Covetor")
    plan = engine.plan_index_run(conn, ref, g.snapshot(ref))
    store.delete_special_order_line(conn, line)
    conn.commit()
    _executed_with_jobs(conn, plan, covetor, 5, record=True)
    assert _recorded(conn, plan, covetor) is None
    assert _stage_units(conn, ref, plan, pipeline_id, covetor) == (5, 3, 0)


def test_mark_executed_records_the_stages_and_a_delete_keeps_them(seeded_client, ref):
    """The same through the pages: Mark executed writes the record, the
    order's delete button leaves it, and a run that is reopened is read
    afresh when it is executed again."""
    line = _add(seeded_client, ref, "Hulk", 2, target=2)
    run_id = _plan(seeded_client)
    c = _state()
    assert c.execute("SELECT COUNT(*) FROM run_stage_built").fetchone()[0] == 0
    assert seeded_client.post(f"/runs/{run_id}/complete").status_code == 302
    recorded = {
        (row["index_run_id"], row["type_id"]): row["units"]
        for row in c.execute(
            "SELECT i.index_run_id, i.type_id, b.units FROM run_stage_built b "
            "JOIN index_run_item i USING (index_run_item_id)"
        )
    }
    # (two Hulks next run: this run builds their components)
    assert recorded and {run for run, _type in recorded} == {run_id}
    assert store.order_stage_built(c) == recorded
    order_id = c.execute(
        "SELECT order_id FROM special_order_line WHERE line_id = ?", (line,)
    ).fetchone()[0]
    assert seeded_client.post(f"/orders/{order_id}/delete").status_code == 302
    assert c.execute("SELECT COUNT(*) FROM index_run_item_order").fetchone()[0] == 0
    assert store.order_stage_built(c) == recorded
    # Reopened, the run is no executed run: nothing of it is read ...
    assert seeded_client.post(f"/runs/{run_id}/reopen").status_code == 302
    assert store.order_stage_built(c) == {}
    # ... executed again as it stands, its rows keep their record ...
    assert seeded_client.post(f"/runs/{run_id}/complete").status_code == 302
    assert store.order_stage_built(c) == recorded
    # ... and planned again it has new rows, and no record of an order
    # that is gone.
    assert seeded_client.post(f"/runs/{run_id}/reopen").status_code == 302
    assert _plan(seeded_client, mode="stock") == run_id
    assert c.execute("SELECT COUNT(*) FROM run_stage_built").fetchone()[0] == 0
    c.close()


@pytest.mark.parametrize("hangar, started", [(2, 2), (0, 0)])
def test_a_stage_the_hangar_covered_takes_no_job_from_a_due_hull_line(
    conn, ref, hangar, started
):
    """The same figure in the hull settlement, which takes the run's
    stage off the jobs it credits to the hull lines due on the row
    (third check 2026-12-19) — the whole share, built or not. Ann's two
    Covetors are due now, on the row that also dates two for Bob's
    Hulks; only Ann's two jobs go in. With two Covetors in the hangar
    the row never built Bob's stage, and Ann's line was credited none of
    her own two jobs all the same: the next plan built them again. A
    stage the row did build still comes first on a short sitting (§11
    Special orders (9))."""
    g.add_pipeline(conn, ref, "Covetor", 3)
    ann = add_order(conn, ref, "Covetor", 2, 1, name="Ann")
    add_order(conn, ref, "Hulk", 2, 2, name="Bob")
    covetor = ref.type_id("Covetor")
    plan = engine.plan_index_run(conn, ref, g.snapshot(ref, on_hand={covetor: hangar}))
    assert _stage_shares(conn, plan, covetor) == {"hull": 2, "build": 2}
    assert _stage_row(conn, plan, covetor) == (0, 5 + 2 - hangar, 5)
    _executed_with_jobs(conn, plan, covetor, 2)
    assert engine.order_started(conn).get(ann, 0) == started


def _two_orders_of_one_hull(conn, ref, jobs: int):
    """The Hulk pipeline's eight a run, three for Ann's order and two for
    Bob's, all due in the one run; `jobs` of the thirteen go in and the
    run is executed. -> (Ann's line, Bob's line, units(**status))."""
    pipeline_id = g.add_pipeline(conn, ref, "Hulk", 8)
    ann = add_order(conn, ref, "Hulk", 3, 1, name="Ann")
    bob = add_order(conn, ref, "Hulk", 2, 1, name="Bob")
    hulk = ref.type_id("Hulk")
    plan = engine.plan_index_run(conn, ref, g.snapshot(ref))
    assert plan.items[hulk].order_qty == 5
    _executed_with_jobs(conn, plan, hulk, jobs)
    order = {
        "ann": store.special_order_line(conn, ann)["order_id"],
        "bob": store.special_order_line(conn, bob)["order_id"],
    }

    def units(**status) -> int:
        for name, value in status.items():
            store.update_special_order(conn, order[name], status=value)
        conn.commit()
        cost = costing.hull_cost(
            conn, ref, store.get_settings(conn), plan.index_run_id, pipeline_id
        )
        assert cost.hulls_from_esi
        return cost.hulls_per_cycle

    return ann, bob, units


def test_only_the_cancelled_orders_hulls_go_to_the_pipeline(conn, ref):
    """Ruling I with two orders of one hull in one run: each order's
    hulls move to the pipeline's books as it is cancelled, and back as
    it is reopened — the other order's stay netted throughout."""
    ann, bob, units = _two_orders_of_one_hull(conn, ref, 13)
    assert units() == 8
    assert units(ann="cancelled") == 11
    assert units(bob="cancelled") == 13
    assert units(ann="open") == 10
    assert units(bob="delivered") == 8  # (delivered keeps them, as open does)
    assert engine.order_started(conn) == {ann: 3, bob: 2}  # (the books only)


def test_a_short_sitting_of_two_orders_never_counts_a_hull_twice(conn, ref):
    """A known limit, pinned (§11 Special orders (36); independent check
    of ruling I's build). Four of the thirteen jobs went in: the record
    credits Ann's three and one of Bob's two. Ann cancelled, her three
    are the pipeline's — but the count nets Bob's PLANNED two, not the
    one credited to him, so one hull stays out of that run's figures
    for good (Bob's second is built in a later run and counted there).
    Never more than the jobs that went in."""
    ann, bob, units = _two_orders_of_one_hull(conn, ref, 4)
    assert engine.order_started(conn) == {ann: 3, bob: 1}
    assert units() == 0
    assert units(ann="cancelled") == 2  # (3 is exact: 4 jobs less Bob's one)
    assert units(ann="cancelled") + engine.order_started(conn)[bob] <= 4
    assert units(bob="cancelled") == 4  # both cancelled: every job is the pipeline's


# --- the page and the runs stay in step -----------------------------------------


def _ledger_runs(c) -> set[int]:
    return {row["run_number"] for row in store.order_commitments(c)}


def test_deleting_an_order_the_open_run_carries_is_said_on_the_run(seeded_client, ref):
    """Review 2026-12-18: the open run carries an order; the order is
    deleted. The delete cascades away the very shares the "not on the
    run yet" check compares, so the page said nothing while the run went
    on listing the order's jobs and purchases (254B on the user's run).
    The delete marks the run, the banner says an order was removed, and
    the run's next plan clears both."""
    run_id = _plan(seeded_client)
    line = _add(seeded_client, ref, "Covetor", 2, target=1)
    assert _plan(seeded_client, mode="stock") == run_id
    assert "not on the run yet" not in _text(seeded_client.get("/orders"))
    c = _state()
    listed = "SELECT COUNT(*) FROM index_run_item WHERE index_run_id = ? AND COALESCE(order_qty, 0) > 0"
    mark = "SELECT orders_removed FROM index_run WHERE index_run_id = ?"
    assert c.execute(listed, (run_id,)).fetchone()[0] == 1
    assert c.execute(mark, (run_id,)).fetchone()[0] == 0
    order_id = c.execute(
        "SELECT order_id FROM special_order_line WHERE line_id = ?", (line,)
    ).fetchone()[0]

    assert seeded_client.post(f"/orders/{order_id}/delete").status_code == 302
    page = _text(seeded_client.get("/orders"))
    assert "still lists its jobs and purchases" in page  # the delete's own message
    assert "not on the run yet" in page and "removed" in page
    assert c.execute(mark, (run_id,)).fetchone()[0] == 1
    # Saving an order never re-plans a run: its lists are as they were ...
    assert c.execute(listed, (run_id,)).fetchone()[0] == 1
    # ... until the run's own button, which takes the order off and clears the mark.
    assert _plan(seeded_client, mode="stock") == run_id
    assert c.execute(listed, (run_id,)).fetchone()[0] == 0
    assert c.execute(mark, (run_id,)).fetchone()[0] == 0
    assert "not on the run yet" not in _text(seeded_client.get("/orders"))
    c.close()


def test_deleting_a_hull_the_open_run_carries_is_said_too(seeded_client, ref):
    run_id = _plan(seeded_client)
    line = _add(seeded_client, ref, "Covetor", 2, target=1)
    assert _plan(seeded_client, mode="stock") == run_id
    assert seeded_client.post(f"/orders/lines/{line}/delete").status_code == 302
    page = _text(seeded_client.get("/orders"))
    assert "not on the run yet" in page and "removed" in page
    c = _state()
    assert c.execute(
        "SELECT orders_removed FROM index_run WHERE index_run_id = ?", (run_id,)
    ).fetchone()[0] == 1
    c.close()


def test_an_order_deleted_with_no_run_open_is_said_when_the_run_is_reopened(
    seeded_client, ref
):
    """Second check (2026-12-19): the mark was set on the OPEN run only.
    An order deleted after Mark executed left none — and the run, once
    reopened, went on listing the order's jobs and purchases with no
    banner. The newest run that still lists it is marked, open or not."""
    run_id = _plan(seeded_client)
    line = _add(seeded_client, ref, "Covetor", 2, target=1)
    assert _plan(seeded_client, mode="stock") == run_id
    assert seeded_client.post(f"/runs/{run_id}/complete").status_code == 302
    c = _state()
    order_id = c.execute(
        "SELECT order_id FROM special_order_line WHERE line_id = ?", (line,)
    ).fetchone()[0]
    assert seeded_client.post(f"/orders/{order_id}/delete").status_code == 302
    assert "still lists its jobs and purchases" not in _text(seeded_client.get("/orders"))
    assert seeded_client.post(f"/runs/{run_id}/reopen").status_code == 302
    page = _text(seeded_client.get("/orders"))
    assert "not on the run yet" in page and "removed" in page
    assert _plan(seeded_client, mode="stock") == run_id  # the run's button clears it
    assert "not on the run yet" not in _text(seeded_client.get("/orders"))
    c.close()


def test_with_no_hull_left_to_schedule_nothing_is_out_of_date(
    seeded_client, ref, monkeypatch
):
    """Second check (2026-12-19): once every open line's hulls have
    started there is no schedule to work out — nothing is stamped — and
    the panel nagged for good after the next ESI update, with a
    Recalculate that could not clear it."""
    line = _add(seeded_client, ref, "Covetor", 2, target=1)
    c = _state()
    c.execute("UPDATE special_order_line SET scheduled_at = '2000-01-01 00:00:00'")
    c.commit()
    assert "schedule out of date" in _text(seeded_client.get("/orders"))
    monkeypatch.setattr(engine, "order_started", lambda conn: {line: 2})
    assert "schedule out of date" not in _text(seeded_client.get("/orders"))
    c.close()


def test_a_deleted_hull_whose_schedule_failed_leaves_the_sign(
    seeded_client, ref, monkeypatch
):
    """... and a hull deleted (or an order cancelled) while the schedule
    could not be worked out left the old one shown as current: the
    delete counts as a change to the order."""
    order = _open(seeded_client, name="Two", target=1)
    _add(seeded_client, ref, "Covetor", 2, order_id=order)
    second = _add(seeded_client, ref, "Hulk", 1, order_id=order)
    c = _state()
    c.execute("UPDATE special_order_line SET scheduled_at = '2000-01-01 00:00:00'")
    c.execute("UPDATE special_order SET modified_at = '2000-01-01 00:00:00'")
    c.execute("UPDATE esi_snapshot SET fetched_at = '1999-01-01 00:00:00'")
    c.commit()
    assert "schedule out of date" not in _text(seeded_client.get("/orders"))

    def fail(*_args, **_kwargs):
        raise RuntimeError("no schedule today")

    monkeypatch.setattr(engine, "refresh_order_schedule", fail)
    assert seeded_client.post(f"/orders/lines/{second}/delete").status_code == 302
    page = _text(seeded_client.get("/orders"))
    assert "schedule out of date" in page
    assert "an order was saved since it was worked out" in page
    c.close()


def test_what_an_order_buys_of_a_buildable_is_a_purchase_of_the_plan(seeded_client, ref):
    """Second check (2026-12-19): the Buy tab counts a purchase on a row
    the plan can build as "outside the plan" — realized costing prices a
    built row from its own inputs. Not where an order BUYS on the row:
    that purchase is the order's cost, and belongs in Purchased. (Since
    the ruling of 2026-12-20 the units the date forces are asked for on
    the Special Orders tab, not on the Buy list: bought, they are this
    run's purchase all the same.)"""
    run_id = _plan(seeded_client)
    _add(seeded_client, ref, "Hulk", 3, target=1)
    assert _plan(seeded_client, mode="stock") == run_id
    c = _state()
    row = c.execute(
        "SELECT i.type_id, i.order_ready_qty, i.price_snapshot FROM index_run_item i "
        "WHERE i.index_run_id = ? AND i.blueprint_id IS NOT NULL "
        "AND i.order_ready_qty > 0 AND EXISTS (SELECT 1 FROM index_run_item_order a "
        "WHERE a.index_run_item_id = i.index_run_item_id AND a.role = 'buy') "
        "ORDER BY i.order_ready_qty * i.price_snapshot DESC LIMIT 1",
        (run_id,),
    ).fetchone()
    store.add_purchase(
        c, run_id, row["type_id"], store.BUY_VENUE_HUB,
        row["order_ready_qty"], row["price_snapshot"],
    )
    c.commit()
    page = _text(seeded_client.get(f"/runs/{run_id}?view=buy"))
    outside = re.search(r"not costed into this run \(([^)]*)\)", page)
    assert outside is None or ref.type_info(row["type_id"]).name not in outside.group(1)
    c.close()


def test_deleting_an_order_no_run_carries_marks_nothing(seeded_client, ref):
    run_id = _plan(seeded_client)
    line = _add(seeded_client, ref, "Covetor", 2, target=1)  # not taken in yet
    assert seeded_client.post(f"/orders/lines/{line}/delete").status_code == 302
    c = _state()
    assert c.execute(
        "SELECT orders_removed FROM index_run WHERE index_run_id = ?", (run_id,)
    ).fetchone()[0] == 0
    c.close()
    page = _text(seeded_client.get("/orders"))
    assert "still lists" not in page and "not on the run yet" not in page


def test_the_schedule_follows_a_run_that_is_executed_or_reopened(seeded_client, ref):
    """Review 2026-12-18: Mark executed, Reopen and Discard left the
    stored schedule describing the run as it was — a line's cost counted
    slipped hulls nowhere (or twice, after a reopen) and the build-ahead
    list named an index already executed, until someone pressed
    Recalculate. The schedule is worked out again with the run."""
    run_id = _plan(seeded_client)
    _add(seeded_client, ref, "Hulk", 2, target=3)  # stages in runs 1, 2 and 3
    assert _plan(seeded_client, mode="stock") == run_id
    c = _state()
    assert min(_ledger_runs(c)) == 1

    assert seeded_client.post(f"/runs/{run_id}/complete").status_code == 302
    assert min(_ledger_runs(c)) == 2  # the index a plan is made for now
    # It was worked out from the hangar as the last ESI update saw it —
    # before the sitting's installs — and the page says so until the next
    # update (second check 2026-12-19) ...
    c.execute("UPDATE esi_snapshot SET fetched_at = '2000-01-01 00:00:00'")
    c.commit()
    page = _text(seeded_client.get("/orders"))
    assert "schedule out of date" in page
    assert "no ESI update has come in since index 1 was executed" in page
    assert "⟳ Update from ESI" in page
    # ... and no longer once one has come in and the schedule followed it.
    c.execute("UPDATE esi_snapshot SET fetched_at = datetime('now', '+1 hour')")
    c.execute("UPDATE special_order_line SET scheduled_at = datetime('now', '+2 hours')")
    c.commit()
    assert "schedule out of date" not in _text(seeded_client.get("/orders"))

    assert seeded_client.post(f"/runs/{run_id}/reopen").status_code == 302
    assert min(_ledger_runs(c)) == 1
    c.close()


def test_discarding_the_open_run_works_the_schedule_out_again(seeded_client, ref):
    """... and so does Discard: with the open run gone, the schedule is
    the one a plan made now would be for."""
    first = _plan(seeded_client)
    assert seeded_client.post(f"/runs/{first}/complete").status_code == 302
    second = _plan(seeded_client)
    _add(seeded_client, ref, "Hulk", 2, target=4)  # stages in runs 2, 3 and 4
    assert _plan(seeded_client, mode="stock") == second
    c = _state()
    planned = _ledger(c)
    c.execute("UPDATE special_order_commitment SET qty = qty + 1")  # a stale ledger
    c.commit()
    assert seeded_client.post(f"/runs/{second}/delete").status_code == 302
    assert _ledger(c) == planned  # worked out again: run 2 is still the one to plan
    c.close()


def test_a_run_change_never_fails_on_the_orders_schedule(seeded_client, ref, monkeypatch):
    """The run's own change is committed before the schedule is worked
    out again: whatever goes wrong there is said in the message — Mark
    executed must not end in an error page with the run already
    executed."""
    run_id = _plan(seeded_client)
    _add(seeded_client, ref, "Hulk", 2, target=3)
    assert _plan(seeded_client, mode="stock") == run_id

    def broken(*_args, **_kwargs):
        raise RuntimeError("no lines today")

    monkeypatch.setattr(engine, "order_plan_lines", broken)
    resp = seeded_client.post(f"/runs/{run_id}/complete")
    assert resp.status_code == 302
    c = _state()
    assert c.execute(
        "SELECT status FROM index_run WHERE index_run_id = ?", (run_id,)
    ).fetchone()[0] == "complete"
    c.close()


def test_the_page_says_when_the_schedule_is_older_than_the_last_esi_update(
    seeded_client, ref
):
    """Review 2026-12-18: the page promised the build-ahead list
    "shortens by itself" at the next ESI update. An update never works
    the schedule out again (it never plans — user ruling 2026-12-04), so
    the page now says the schedule is older than the update and that
    Recalculate takes it in."""
    _add(seeded_client, ref, "Covetor", 2, target=1)
    page = _text(seeded_client.get("/orders"))
    assert "schedule out of date" not in page
    assert "shortens by itself" not in page and "↻ Recalculate" in page
    c = _state()
    # (the schedule as if worked out before the snapshot on record)
    c.execute("UPDATE special_order_line SET scheduled_at = '2000-01-01 00:00:00'")
    c.commit()
    page = _text(seeded_client.get("/orders"))
    assert "schedule out of date" in page
    assert "an ESI update has come in since it was worked out" in page

    assert seeded_client.post("/orders/recalculate").status_code == 302
    assert "schedule out of date" not in _text(seeded_client.get("/orders"))
    c.close()


def test_a_save_whose_schedule_failed_leaves_a_lasting_sign(seeded_client, ref, monkeypatch):
    """Review 2026-12-18: an order saved while the schedule could not be
    worked out was committed with only a one-off message; afterwards the
    page showed the new quantity against the old schedule and said
    nothing. It says the schedule is out of date until it is worked out
    again."""
    line = _add(seeded_client, ref, "Covetor", 2, target=1)
    c = _state()
    c.execute("UPDATE special_order_line SET scheduled_at = '2000-01-01 00:00:00'")
    c.execute("UPDATE special_order SET modified_at = '2000-01-01 00:00:00'")
    c.execute("UPDATE esi_snapshot SET fetched_at = '1999-01-01 00:00:00'")
    c.commit()
    assert "schedule out of date" not in _text(seeded_client.get("/orders"))

    def fail(*_args, **_kwargs):
        raise RuntimeError("no schedule today")

    monkeypatch.setattr(engine, "refresh_order_schedule", fail)
    resp = seeded_client.post(f"/orders/lines/{line}", data={"quantity": "5"})
    assert resp.status_code == 302
    assert c.execute(
        "SELECT quantity FROM special_order_line WHERE line_id = ?", (line,)
    ).fetchone()[0] == 5
    page = _text(seeded_client.get("/orders"))
    assert "schedule out of date" in page
    assert "an order was saved since it was worked out" in page
    c.close()


def _ledger(c) -> list[tuple]:
    return sorted(
        (r["line_id"], r["run_number"], r["type_id"], r["role"], r["need_run"],
         r["qty"], r["runs"], r["jobs"])
        for r in store.order_commitments(c)
    )


def test_recalculate_works_the_schedule_out_at_the_open_runs_prices(seeded_client, ref):
    """Second check of the fixes (2026-12-19): ▶ Update stock decides at
    the prices the run was last decided at; Recalculate and an order
    save worked the schedule out at TODAY's. Once "the market beats
    building" counted book depth, the two disagreed on the user's own
    data with no price move at all, and the "not on the run yet" banner
    came back after every save. While a run is open they all work the
    schedule out at that run's prices; Re-Plan @ Today's $$$ alone moves
    it to today's."""
    run_id = _plan(seeded_client)  # decided now: no book for the thruster
    line = _add(seeded_client, ref, "Hulk", 2, target=3)  # stages in runs 1, 2 and 3
    assert _plan(seeded_client, mode="stock") == run_id
    c = _state()
    planned = _ledger(c)
    assert "not on the run yet" not in _text(seeded_client.get("/orders"))

    def whole():
        """Every column of the ledger, the build-ahead list and the
        line's own scheduler columns (third check 2026-12-19: the
        ledger's identity columns alone were compared)."""
        ledger = sorted(
            tuple(row[k] for k in row.keys() if k != "commitment_id")
            for row in c.execute("SELECT * FROM special_order_commitment")
        )
        ahead = store.order_prebuild(c)
        if ahead:
            ahead.pop("computed_at", None)
        scheduled = tuple(c.execute(
            "SELECT earliest_run_number, scheduled_run_number, warnings "
            "FROM special_order_line WHERE line_id = ?", (line,),
        ).fetchone())
        return ledger, ahead, scheduled

    # Nothing moved: Recalculate is what ▶ Update stock wrote, to the column.
    as_planned = whole()
    assert seeded_client.post("/orders/recalculate").status_code == 302
    assert whole() == as_planned

    # Today's book moves: Ion Thrusters are now far cheaper to buy than
    # to build, in any quantity.
    ion = ref.type_id("Ion Thruster")
    _hub_book(c, ion, [(1.0, 10**9)])
    assert seeded_client.post("/orders/recalculate").status_code == 302
    assert _ledger(c) == planned
    assert whole() == as_planned
    assert "not on the run yet" not in _text(seeded_client.get("/orders"))
    # ... and so does saving the line.
    resp = seeded_client.post(
        f"/orders/lines/{line}", data={"hull": "Hulk", "quantity": "2"}
    )
    assert resp.status_code == 302
    assert whole() == as_planned

    # Re-Plan @ Today's $$$ takes the new book in — and from then on the
    # schedule is worked out at it.
    assert _plan(seeded_client, mode="prices") == run_id
    replanned = _ledger(c)
    assert replanned != planned
    assert [row for row in replanned if row[2] == ion and row[3] == "buy"]
    assert not [row for row in planned if row[2] == ion and row[3] == "buy"]
    assert seeded_client.post("/orders/recalculate").status_code == 302
    assert _ledger(c) == replanned
    assert "not on the run yet" not in _text(seeded_client.get("/orders"))
    c.close()


# --- hull jobs already started this cycle ---------------------------------------


def test_hull_jobs_already_started_do_not_ask_for_their_components_again(conn, ref):
    """Review 2026-12-18: two lines due now, built from the same
    components. The first line's three Hulks are installed this cycle —
    their components are inside the jobs. The hangar holds exactly what
    the second line's two Mackinaws draw. Re-planned, the first line
    asked for all of its components again: it took the second line's
    stock (it is served first) and both lines' needs went on the Buy
    list — tens of billions on the user's data. It asks for nothing:
    it is scheduled against the hangar as it stood BEFORE its jobs took
    their components, and what is inside the jobs is marked so."""
    _packed_by_copies(conn)
    copies = dict(blueprint_mode="bpc", runs_per_bpc=1, bpc_cost_isk=1.0, me=0, te=0)
    first = add_order(conn, ref, "Hulk", 3, 1, name="A", **copies)
    second = add_order(conn, ref, "Mackinaw", 2, 1, name="B", **copies)
    hulk, mack = ref.type_id("Hulk"), ref.type_id("Mackinaw")
    job = _job_draw(conn, ref, "Mackinaw", 1, 0)
    hangar = {
        material_id: 2 * qty for material_id, qty in job.items()
        if ref.blueprint_for_product(material_id) is not None
    }
    snap = g.snapshot(ref, on_hand=dict(hangar))
    snap.in_progress[hulk] = 3
    snap.job_starts = {hulk: [["2026-01-01T06:00:00Z", 1]] * 3}
    plan = engine.plan_index_run(
        conn, ref, snap, persist=False, cycle_cut="2026-01-01 00:00:00"
    )

    # The started line: nothing bought — its components were in the
    # hangar before the jobs took them (spare stock: no pipeline needs
    # it), and every unit of them is marked as inside the jobs.
    assert not stages(plan, first, "buy")
    drawn = [s for s in stages(plan, first) if s.role in ("spare", "stock")]
    assert drawn and all(s.started_qty == s.qty for s in drawn)
    hull_stage, = stages(plan, first, "hull")
    assert (hull_stage.qty, hull_stage.started_qty) == (3, 3)
    assert {s.type_id: s.qty for s in drawn} == {
        material_id: 3 * qty
        for material_id, qty in _job_draw(conn, ref, "Hulk", 1, 0).items()
        if ref.blueprint_for_product(material_id) is not None
    }
    assert plan.items[hulk].order_groups == ()  # no hull job left to start
    # The second line finds its stock where it was (no pipeline needs it:
    # spare stock).
    assert not stages(plan, second, "buy")
    taken = [s for s in stages(plan, second) if s.role in ("spare", "stock")]
    assert {s.type_id: s.qty for s in taken} == hangar
    assert not any(s.started_qty for s in taken)
    assert plan.items[mack].install_runs == 2
    # Nothing is date-forced, so nothing is on the build-ahead list or bought.
    assert plan.orders.prebuild["short"] == []
    assert not [
        i.name for i in plan.items.values() if i.buildable and _to_bring(i)
    ]
    # The started line takes no pipeline stock, and does not say it does.
    codes = [c for c, _t in plan.orders.schedule.lines[first].warnings]
    assert "stock" not in codes and "tight" not in codes


def _buy_the_list(conn, plan, snap, deliver=True) -> dict[int, int]:
    """Buy every buildable the plan lists — on its Buy list, and on the
    orders' build-ahead list (_to_bring) — a purchase line on the run at
    the plan's own price, as ESI's wallet would show it — and, with
    `deliver`, put the units in the snapshot's hangar. {type_id: units}."""
    bought = {}
    for item in plan.items.values():
        units = _to_bring(item)
        if item.buildable and units > 0:
            store.add_purchase(
                conn, plan.index_run_id, item.type_id, store.BUY_VENUE_HUB,
                units, item.price_snapshot,
            )
            bought[item.type_id] = units
            if deliver:
                snap.on_hand[item.type_id] = snap.on_hand.get(item.type_id, 0) + units
    conn.commit()
    return bought


def test_installing_an_orders_hulls_does_not_move_its_cost(conn, ref):
    """... and the record of what the started jobs drew is the record the
    run already has: three Hulks planned with nothing in stock (their
    components bought — the run's purchase record shows it), then
    installed and the run re-planned in place. The shares and the cost
    per hull are what they were — recorded as stock at its vintage
    instead, the line's cost fell by two thirds."""
    _packed_by_copies(conn)
    line = add_order(
        conn, ref, "Hulk", 3, 1, blueprint_mode="bpc", runs_per_bpc=1,
        bpc_cost_isk=1.0, me=0, te=0,
    )
    hulk = ref.type_id("Hulk")
    plan = engine.plan_index_run(conn, ref, g.snapshot(ref))
    prices = FairValuePrices(ref)

    def cost():
        return costing.order_line_cost(
            conn, ref, store.get_settings(conn), store.special_order_line(conn, line),
            costing.OrderPrices(prices, prices, {}),
        ).total

    def record():
        return sorted(
            (r["type_id"], r["role"], r["qty"])
            for r in store.order_run_rows(conn, line_id=line)
        )

    before_record = record()
    assert any(role == "buy" for _t, role, _q in before_record)

    snap = g.snapshot(ref)
    _buy_the_list(conn, plan, snap, deliver=False)  # bought, landed and used
    before_cost = cost()
    snap.in_progress[hulk] = 3
    snap.job_starts = {hulk: [["2026-01-01T06:00:00Z", 1]] * 3}
    again = engine.plan_index_run(
        conn, ref, snap, replace_index_run_id=plan.index_run_id,
        cycle_cut="2026-01-01 00:00:00",
    )
    assert record() == before_record
    assert cost() == pytest.approx(before_cost)
    # ... while the plan buys none of it again.
    assert not [
        i.name for i in again.items.values() if i.buildable and _to_bring(i)
    ]
    assert again.orders.prebuild["short"] == []


def test_installing_part_of_a_line_moves_neither_its_record_nor_its_cost(conn, ref):
    """Second check (2026-12-19): with part of a line in build, every
    ▶ Update stock shared the started jobs' draw out of the LAST plan's
    record — its own output — so the record drifted with each press and
    the line's cost with it (+364M over seven presses on the user's
    data), and a line's own stock was handed out twice. Two of four
    Hulks go in: the record, the cost and the Buy list are what they
    were, press after press, and the rest of the line is still to start."""
    _packed_by_copies(conn)
    line = add_order(
        conn, ref, "Hulk", 4, 1, blueprint_mode="bpc", runs_per_bpc=1,
        bpc_cost_isk=1.0, me=0, te=0,
    )
    hulk = ref.type_id("Hulk")
    snap = g.snapshot(ref)
    plan = engine.plan_index_run(conn, ref, snap)
    record = _run_record(conn, line)
    _buy_the_list(conn, plan, snap)  # bought, and landed
    engine.plan_index_run(conn, ref, snap, replace_index_run_id=plan.index_run_id)
    assert _run_record(conn, line) == record
    cost = _line_cost(conn, ref, line)

    # Two of the four hull jobs go in: their components leave the hangar.
    for material_id, qty in _job_draw(conn, ref, "Hulk", 1, 0).items():
        if material_id in snap.on_hand:
            snap.on_hand[material_id] -= 2 * qty
            assert snap.on_hand[material_id] >= 0
    snap.in_progress[hulk] = 2
    snap.job_starts = {hulk: [["2026-01-01T06:00:00Z", 1]] * 2}
    for _press in range(3):
        again = engine.plan_index_run(
            conn, ref, snap, replace_index_run_id=plan.index_run_id,
            cycle_cut="2026-01-01 00:00:00",
        )
        assert _run_record(conn, line) == record
        assert _line_cost(conn, ref, line) == pytest.approx(cost)
        assert not [
            i.name for i in again.items.values() if i.buildable and _to_bring(i)
        ]
        assert again.items[hulk].order_groups == ((2, 2, 0),)
        assert again.items[hulk].install_runs == 2
        hull_share, = [
            r for r in store.order_run_rows(conn, line_id=line) if r["role"] == "hull"
        ]
        assert (hull_share["qty"], hull_share["started_qty"]) == (4, 2)
    # ... and the run's lists say what is already in build, on the hull
    # and on what its jobs hold.
    tags = web._order_tags(conn, plan.index_run_id)
    assert "2 already in build" in tags[hulk][0]["words"]
    assert any(
        "inside its hull jobs already in build" in tag["words"]
        for type_id, row_tags in tags.items() if type_id != hulk for tag in row_tags
    )


# --- once a purchase has landed ---------------------------------------------------


def _steady_order(conn, ref, hulls=20):
    """A steady Hulk line (8 a cycle) and an order for many more Hulks,
    due now: its components are date-forced — the line's working stock
    is taken, and it does not go round, so the rest is bought.
    (snapshot, line id)."""
    conn.execute("UPDATE settings SET input_purchase_margin = 0")
    snap, _hulk = g._steady_hulk(conn, ref)
    return snap, add_order(conn, ref, "Hulk", hulls, 1, blueprint_mode="bpo")


def _run_record(conn, line):
    return sorted(
        (r["type_id"], r["role"], r["need_run"], r["qty"])
        for r in store.order_run_rows(conn, line_id=line)
    )


def _line_cost(conn, ref, line):
    prices = FairValuePrices(ref)
    return costing.order_line_cost(
        conn, ref, store.get_settings(conn), store.special_order_line(conn, line),
        costing.OrderPrices(prices, prices, {}),
    ).total


def _order_buys(plan) -> dict[int, int]:
    """What the plan wants brought in on the buildable rows an order buys
    on: from its Buy list, and from the orders' build-ahead list."""
    return {
        t: _to_bring(i)
        for t, i in plan.items.items() if i.order_buy_total_qty > 0
    }


def test_an_orders_purchase_is_not_asked_for_again_once_it_has_landed(conn, ref):
    """Second check (2026-12-19), the user's normal cycle: buy what the
    list says, ESI update, ▶ Update stock. The purchase in the hangar
    read as the pipelines' stock: the line's record turned from "bought"
    into "taken from stock" (its cost fell by the whole premium of the
    date-forced purchase — 116B of 981B on the user's three orders), and
    the pipelines' own gap came onto the Buy list in the order's place
    (5 to 10B more to buy after buying everything). Bought and landed,
    it is neither asked for again nor forgotten."""
    snap, line = _steady_order(conn, ref)
    plan = engine.plan_index_run(conn, ref, snap)
    asked = _order_buys(plan)
    assert asked and all(asked.values())
    record, cost = _run_record(conn, line), _line_cost(conn, ref, line)
    assert any(role == "buy" for _t, role, _n, _q in record)
    assert any(role == "stock" for _t, role, _n, _q in record)
    assert plan.orders.prebuild["short"]

    _buy_the_list(conn, plan, snap)
    for _press in range(2):
        again = engine.plan_index_run(
            conn, ref, snap, replace_index_run_id=plan.index_run_id
        )
        # Nothing more to buy — not the order's units, not the gap the
        # order's stock take left the pipelines with.
        assert not [
            i.name for i in again.items.values() if i.buildable and _to_bring(i)
        ]
        assert _run_record(conn, line) == record  # what it bought stays bought
        assert _line_cost(conn, ref, line) == pytest.approx(cost)
        assert again.orders.prebuild["short"] == []  # on hand: nothing to have ready


def test_a_purchase_still_on_its_way_stays_listed_and_moves_nothing(conn, ref):
    """... while a purchase the record shows but the hangar does not hold
    yet (bought in Jita, on its way) is still to arrive: it stays on the
    Buy list like every other purchase on its way, the record is the
    same, and the pipelines' rows are not asked to re-make it."""
    snap, line = _steady_order(conn, ref)
    plan = engine.plan_index_run(conn, ref, snap)
    asked, record = _order_buys(plan), _run_record(conn, line)
    builds = {t: i.recommended_build_qty for t, i in plan.items.items()}
    _buy_the_list(conn, plan, snap, deliver=False)
    again = engine.plan_index_run(conn, ref, snap, replace_index_run_id=plan.index_run_id)
    assert _order_buys(again) == asked
    assert _run_record(conn, line) == record
    assert {t: i.recommended_build_qty for t, i in again.items.items()} == builds
    assert again.orders.prebuild["short"] == plan.orders.prebuild["short"]


def test_stock_that_arrives_with_no_purchase_behind_it_is_stock(conn, ref):
    """What was built ahead, outside the cycle (the "To have ready" list's
    other way), is in no purchase record: it is stock like any other —
    the order takes it, buys that much less, and the item leaves the
    list."""
    snap, line = _steady_order(conn, ref)
    plan = engine.plan_index_run(conn, ref, snap)
    short = {row["type_id"]: row["qty"] for row in plan.orders.prebuild["short"]}
    type_id, qty = max(short.items(), key=lambda entry: entry[1])
    before = _to_bring(plan.items[type_id])
    snap.on_hand[type_id] = snap.on_hand.get(type_id, 0) + qty  # built ahead
    again = engine.plan_index_run(conn, ref, snap, replace_index_run_id=plan.index_run_id)
    assert type_id not in {row["type_id"] for row in again.orders.prebuild["short"]}
    assert _to_bring(again.items[type_id]) == before - qty
    mine = {s.role for s in stages(again, line) if s.type_id == type_id and s.need_run == 1}
    assert "buy" not in mine and mine


def test_what_was_bought_before_the_order_came_is_not_the_orders(conn, ref):
    """Only what the run's purchase record shows bought SINCE the run
    first carried an order counts toward the orders' purchases. A
    purchase made for the pipelines before that, landing afterwards, is
    their stock arriving: the order may take it (it is in the hangar),
    but it is not a purchase the order has made."""
    conn.execute("UPDATE settings SET input_purchase_margin = 0")
    snap, _hulk = g._steady_hulk(conn, ref)
    first = engine.plan_index_run(conn, ref, snap)  # the run, no order yet
    ion = ref.type_id("Ion Thruster")
    conn.execute(
        "INSERT INTO run_purchase (index_run_id, type_id, venue, quantity, unit_price, date) "
        "VALUES (?, ?, 'hub', 5000, 1.0, '2000-01-01T00:00:00Z')",
        (first.index_run_id, ion),
    )
    conn.commit()
    line = add_order(conn, ref, "Hulk", 20, 1, blueprint_mode="bpo")
    plan = engine.plan_index_run(conn, ref, snap, replace_index_run_id=first.index_run_id)
    bought = sum(s.qty for s in stages(plan, line, "buy") if s.type_id == ion)
    assert bought > 0 and plan.items[ion].order_landed_qty == 0

    snap.on_hand[ion] = snap.on_hand.get(ion, 0) + 5000  # ... and now it lands
    again = engine.plan_index_run(conn, ref, snap, replace_index_run_id=first.index_run_id)
    # Not "the order's purchase has landed" — stock, which the order takes.
    assert again.items[ion].order_landed_qty == 0
    assert not [s for s in stages(again, line, "buy") if s.type_id == ion]


def test_an_orders_purchase_on_a_row_the_pipelines_build_is_costed_at_what_was_paid(
    conn, ref
):
    """Second check (2026-12-19): the Hulk line BUILDS its Ion Thrusters;
    an order's date-forced purchase of them was blended over the
    pipelines' own cycle need as well — units nobody bought, priced at
    the plan's price, which is the best quote once the purchase has
    landed and nothing is left to buy. Bought at three times the quote,
    the order's thrusters read far cheaper (176M -> 152M on one item of
    the user's data). They cost what was paid."""
    conn.execute("UPDATE settings SET input_purchase_margin = 0")
    snap, _hulk = g._steady_hulk(conn, ref)
    ion = ref.type_id("Ion Thruster")
    quote = FairValuePrices(ref).get(ion)
    snap = dataclasses.replace(
        snap, sell_ladders={store.BUY_VENUE_HUB: {ion: [(quote, 1), (3 * quote, 10**12)]}}
    )
    snap.on_hand[ion] = 0  # nothing to take: the order buys every thruster it draws
    line = add_order(conn, ref, "Hulk", 2, 1, blueprint_mode="bpo")
    plan = engine.plan_index_run(conn, ref, snap)
    row = plan.items[ion]
    assert row.cycle_need_qty > 0 and row.order_buy_total_qty > 1
    assert row.price_snapshot > 2 * quote

    def paid():
        cost = costing.order_line_cost(
            conn, ref, store.get_settings(conn), store.special_order_line(conn, line),
            costing.OrderPrices(FairValuePrices(ref), FairValuePrices(ref), {}),
        )
        entry, = [l for l in cost.lines if l.cost.type_id == ion and l.role == "buy"]
        return entry.cost.unit_cost

    planned = paid()
    assert planned == pytest.approx(row.price_snapshot)
    _buy_the_list(conn, plan, snap)
    again = engine.plan_index_run(conn, ref, snap, replace_index_run_id=plan.index_run_id)
    assert _to_bring(again.items[ion]) == 0
    assert again.items[ion].price_snapshot == pytest.approx(quote)  # nothing left to buy
    assert paid() == pytest.approx(planned)


def test_the_ready_list_prices_date_forced_units_behind_the_cheap_ones(conn, ref):
    """Second check (2026-12-19): the build-ahead list walked the book
    from the top for the date-forced quantity — but the cheap units at
    the top are the market-beaten part of the same purchase. With 100
    Ion Thrusters at 1 ISK and everything behind them at the quote, the
    date-forced thrusters cost the quote each, not an average pulled
    down by units they do not get."""
    conn.execute("UPDATE settings SET input_purchase_margin = 0")
    ion, book = _thruster_book(conn, ref, 100)
    quote = FairValuePrices(ref).get(ion)
    line = add_order(conn, ref, "Hulk", 3, 1, blueprint_mode="bpo")
    plan = engine.plan_index_run(
        conn, ref, g.snapshot(ref, sell_ladders=book), persist=False
    )
    buy, = [s for s in stages(plan, line, "buy") if s.type_id == ion]
    short, = [r for r in plan.orders.prebuild["short"] if r["type_id"] == ion]
    assert short["qty"] == buy.forced_qty == buy.qty - 100 > 0
    assert short["buy_isk"] >= quote * short["qty"]
    assert short["beyond_book"] == 0


# --- spare stock ---------------------------------------------------------------


def test_stock_the_pipelines_are_about_to_use_is_not_spare(conn, ref):
    """Review 2026-12-18: a Hulk line whose Ion Thrusters are gone — the
    thruster row is catching up and draws far more Crystalline Carbonide
    this run than one steady cycle's worth. The Carbonide in the hangar
    is above its target plus ONE cycle's draw, so it read as spare: an
    order runs away claimed it, the claim was held, and the row rebuilt
    those units at once (1.07B of purchases on one run of the user's
    data, for orders targeted at index 40). Measured against what this
    run's standard jobs really draw there is nothing spare: the order
    claims nothing, and the run plans exactly as it does without it."""
    snap, hulk = g._steady_hulk(conn, ref)
    ion = ref.type_id("Ion Thruster")
    carbonide = ref.type_id("Crystalline Carbonide")
    snap.on_hand.pop(ion, None)
    first = engine.plan_index_run(conn, ref, snap, persist=False)
    row = first.items[carbonide]
    draw = engine._planned_consumption(conn, ref, first.items)[carbonide]
    assert draw > row.cycle_need_qty  # the thrusters are catching up
    over = (draw - row.cycle_need_qty) // 2
    assert over > 0
    snap.on_hand[carbonide] = row.target_stock_qty + row.cycle_need_qty + over
    alone = engine.plan_index_run(conn, ref, snap, persist=False)
    ample = g.snapshot(ref)
    ample.on_hand = dict(snap.on_hand)
    ample.on_hand[carbonide] = row.target_stock_qty + draw + 3 * over
    alone_ample = engine.plan_index_run(conn, ref, ample, persist=False)

    line = add_order(conn, ref, "Hulk", 2, 8, blueprint_mode="bpo")
    plan = engine.plan_index_run(conn, ref, snap, persist=False)
    assert not [s for s in stages(plan, line) if s.run == 1 or s.role == "spare"]
    assert plan.orders.schedule.holds_after(1) == {}
    figures = lambda p: {  # noqa: E731
        t: (i.target_stock_qty, i.deficit_qty, i.recommended_build_qty, i.recommended_buy_qty)
        for t, i in p.items.items()
    }
    assert figures(plan) == figures(alone)
    # Stock above what the run draws IS spare — and an order this far
    # out leaves it alone all the same (user ruling 2026-12-20, review
    # question H: claimed now, it was held run after run and the
    # pipelines re-made it at once). The run plans as without the order.
    far = engine.plan_index_run(conn, ref, ample, persist=False)
    assert not [s for s in stages(far, line) if s.run == 1 or s.role == "spare"]
    assert far.orders.schedule.holds_after(1) == {}
    assert figures(far) == figures(alone_ample)
    # Within reach it is claimed and held: the Carbonide goes into a
    # thruster job one run before the hull, and its own chain is two
    # runs deep (its intermediates, their fuel blocks) — so from index 5
    # back, not from index 6.
    order_id = store.special_order_line(conn, line)["order_id"]
    store.update_special_order(conn, order_id, target_run_number=6)
    conn.commit()
    out = engine.plan_index_run(conn, ref, ample, persist=False)
    assert not stages(out, line, "spare")
    store.update_special_order(conn, order_id, target_run_number=5)
    conn.commit()
    near = engine.plan_index_run(conn, ref, ample, persist=False)
    claimed = [s for s in stages(near, line, "spare") if s.type_id == carbonide]
    assert claimed and 0 < claimed[0].qty <= 3 * over
    assert near.orders.schedule.holds_after(1)[carbonide] >= claimed[0].qty
    assert near.items[carbonide].order_hold_qty >= claimed[0].qty


# --- the Invention tab ----------------------------------------------------------


def test_the_invention_tab_counts_a_lines_copies_at_the_lines_own_choice(conn, ref):
    """Review 2026-12-18: a Zealot pipeline invents with a decryptor that
    adds runs to each copy; an order line for Zealots is set to invent
    with no decryptor. Folded into the pipeline's section, the line's
    copies were counted at the pipeline's runs per copy and its
    datacores and decryptors bought for the pipeline's choice — while
    the plan drew the hull at the line's. The line stands alone at its
    own choice; a line that invents the same way shares the section."""
    pipeline_id = g.add_pipeline(conn, ref, "Zealot", 2)
    zealot = ref.type_id("Zealot")
    source = ref.invention_source_for_product(zealot, None)
    decryptor = max(ref.decryptors(), key=lambda d: d.run_mod)
    assert decryptor.run_mod > 0
    _me, _te, runs = industry.invented_bpc(
        source.runs, decryptor.me_mod, decryptor.te_mod, decryptor.run_mod
    )
    conn.execute(
        "UPDATE pipeline SET use_invention = 1, runs_per_bpc = ?, decryptor_type_id = ? "
        "WHERE pipeline_id = ?",
        (runs, decryptor.type_id, pipeline_id),
    )
    conn.commit()
    plain = add_order(conn, ref, "Zealot", 6, 3, name="Plain", blueprint_mode="invented")
    same = add_order(
        conn, ref, "Zealot", 6, 3, name="Same", blueprint_mode="invented",
        decryptor_type_id=decryptor.type_id,
    )
    plain_runs = engine.order_bpc_runs(conn, ref, store.special_order_line(conn, plain))
    same_runs = engine.order_bpc_runs(conn, ref, store.special_order_line(conn, same))
    assert plain_runs < same_runs == runs

    data = engine.invention_stockpile(conn, ref, g.snapshot(ref))
    rows = {row["line_id"]: row for row in data["orders"]}
    # The line with its own choice: its own section, its own copies.
    assert rows[plain]["pipeline_id"] is None
    assert rows[plain]["runs_per_copy"] == plain_runs
    assert rows[plain]["copies"] == -(-6 // plain_runs)
    # The line that invents as the pipeline does shares the pipeline's.
    assert rows[same]["pipeline_id"] == pipeline_id
    assert rows[same]["runs_per_copy"] == runs
    assert rows[same]["copies"] == -(-6 // runs)
    assert rows[plain]["copies"] > rows[same]["copies"]


# --- a pipeline's realized cost beside an order ---------------------------------


def test_a_pipelines_bought_hull_stays_bought_beside_an_order_for_it(conn, ref):
    """Review 2026-12-18: T1 hulls are on the production blacklist — the
    Hulk line BUYS its Covetors — and an order for two Covetors is due
    in the same run. The row is buildable for the order's two alone and
    carries the order's blueprint; the pipeline's realized cost read it
    as BUILT and charged an install fee in place of the Covetor's price
    (a Hulk's cost fell 27% on the Profit tab and the Ledger). With the
    order or without, the pipeline's Covetors cost what was paid."""
    conn.execute("UPDATE settings SET input_purchase_margin = 0")
    store.set_blacklist_categories(conn, store.blacklist_categories(conn) | {"t1_hulls"})
    conn.commit()
    snap, hulk = g._steady_hulk(conn, ref)
    covetor = ref.type_id("Covetor")
    snap.on_hand[covetor] = 0  # bought just in time
    pipeline_id = store.active_pipelines(conn)[0]["pipeline_id"]
    settings = store.get_settings(conn)

    def covetor_line(with_order: bool):
        if with_order:
            add_order(conn, ref, "Covetor", 2, 1)
        plan = engine.plan_index_run(conn, ref, snap)
        row = plan.items[covetor]
        assert row.order_std_bought is with_order
        conn.execute(
            "UPDATE index_run SET status = 'complete', completed_at = datetime('now') "
            "WHERE index_run_id = ?", (plan.index_run_id,),
        )
        conn.commit()
        cost = costing.hull_cost(conn, ref, settings, plan.index_run_id, pipeline_id)
        line, = [l for l in cost.lines if l.type_id == covetor]
        stored = conn.execute(
            "SELECT blueprint_id, order_std_bought FROM index_run_item "
            "WHERE index_run_id = ? AND type_id = ?", (plan.index_run_id, covetor),
        ).fetchone()
        conn.execute("UPDATE index_run SET status = 'planned', completed_at = NULL")
        conn.commit()
        return line, stored, cost.total

    alone, stored_alone, total_alone = covetor_line(False)
    assert (alone.kind, stored_alone["blueprint_id"]) == ("material", None)
    conn.execute("DELETE FROM index_run_item_pipeline")
    conn.execute("DELETE FROM index_run_item")
    conn.execute("DELETE FROM index_run")
    conn.commit()
    beside, stored_beside, total_beside = covetor_line(True)
    assert stored_beside["blueprint_id"] is not None and stored_beside["order_std_bought"] == 1
    assert (beside.kind, beside.unit_cost) == ("material", alone.unit_cost)
    assert total_beside == pytest.approx(total_alone)


# --- third check (2026-12-19): the sitting ----------------------------------------

CUT = "2026-01-01 00:00:00"
STARTED = "2026-01-01T06:00:00Z"


def _open_since(conn, when=CUT) -> None:
    """The open run as first planned at `when` (the cut of a first
    cycle is the run's own opening — web._cycle_cut)."""
    conn.execute("UPDATE index_run SET opened_at = ?", (when,))
    conn.commit()


def _buy_everything(conn, plan, snap) -> None:
    """Every purchase the plan lists — raws as well — bought at the
    plan's own price: on the run's purchase record and in the hangar."""
    for item in plan.items.values():
        # (what the orders' build-ahead list brings is bought too)
        units = _to_bring(item)
        if units > 0:
            store.add_purchase(
                conn, plan.index_run_id, item.type_id, store.BUY_VENUE_HUB,
                units, item.price_snapshot or 0.0,
            )
            snap.on_hand[item.type_id] = snap.on_hand.get(item.type_id, 0) + units
    conn.commit()


def _sit(conn, ref, plan, snap):
    """The sitting: what was in flight is delivered, then every job the
    plan's install check lets start is installed — each job's own draw
    leaves the hangar (it must be there), its output is in flight and
    ESI shows the job started. (the snapshot after it, {type: units
    installed})."""
    draw_of = engine._draw_calculator(conn, ref)
    after = dataclasses.replace(
        snap, on_hand=dict(snap.on_hand), in_progress={},
        job_starts={t: list(v) for t, v in (snap.job_starts or {}).items()},
    )
    for type_id, units in snap.in_progress.items():
        after.on_hand[type_id] = after.on_hand.get(type_id, 0) + units
    installed = {}
    for item in plan.items.values():
        runs, jobs = item.install_runs or 0, item.install_jobs or 0
        if runs <= 0 or jobs <= 0:
            continue
        assert not item.order_groups, "no order hull is due in this sitting"
        each = item.install_per_job or -(-runs // jobs)
        lengths = [each] * (jobs - 1) + [runs - each * (jobs - 1)]
        assert all(n > 0 for n in lengths), (item.name, lengths)
        for length in lengths:
            for material_id, qty in draw_of(item, length, 1).items():
                assert after.on_hand.get(material_id, 0) >= qty, (
                    item.name, ref.type_info(material_id).name,
                )
                after.on_hand[material_id] -= qty
            after.job_starts.setdefault(item.type_id, []).append(
                [STARTED, length * item.portion_size]
            )
        units = runs * item.portion_size
        after.in_progress[item.type_id] = after.in_progress.get(item.type_id, 0) + units
        installed[item.type_id] = units
    return after, installed


def _forward(conn, line):
    return sorted(
        (r["run_number"], r["type_id"], r["role"], r["need_run"], r["qty"])
        for r in store.order_commitments(conn) if r["line_id"] == line
    )


def test_the_sitting_moves_neither_an_orders_record_nor_the_buy_list(conn, ref):
    """Third check (2026-12-19) — the critical one. A Hulk line and an
    order for more Hulks due NEXT index: this run builds the order's
    components for it. Everything is bought and lands; at the sitting
    every job that can start goes in; ESI is updated and ▶ Update stock
    pressed. The schedule read the hangar as it stood then — the stages
    just installed were "in flight" stock an earlier need could take and
    their inputs were gone — so it scheduled them again and bought their
    inputs a second time (on the user's three orders: Buy list 4.3B to
    54.7B, 509 shares moved, the build-ahead list back for the index
    just installed). It reads the hangar as the cycle found it: what the
    jobs drew added back, what they make left out."""
    conn.execute(
        "UPDATE settings SET input_purchase_margin = 0, "
        "compressed_minerals_enabled = 0, compressed_moon_enabled = 0, "
        "compressed_gas_enabled = 0"
    )
    snap, _hulk = g._steady_hulk(conn, ref)
    line = add_order(conn, ref, "Hulk", 12, 2, blueprint_mode="bpo")
    plan = engine.plan_index_run(conn, ref, snap)
    _open_since(conn)
    built_now = {s.type_id for s in stages(plan, line, "build", run=1)}
    assert built_now, "the order's components are built in this run"

    _buy_everything(conn, plan, snap)
    bought = engine.plan_index_run(
        conn, ref, snap, replace_index_run_id=plan.index_run_id, cycle_cut=CUT
    )
    record, forward = _run_record(conn, line), _forward(conn, line)
    cost = _line_cost(conn, ref, line)
    listed = {t: _to_bring(i) for t, i in bought.items.items()}
    short = bought.orders.prebuild["short"]

    after, installed = _sit(conn, ref, bought, snap)
    assert built_now & set(installed), "a stage built for the order went in"
    for _press in range(2):
        again = engine.plan_index_run(
            conn, ref, after, replace_index_run_id=plan.index_run_id, cycle_cut=CUT
        )
        assert _run_record(conn, line) == record
        assert _forward(conn, line) == forward
        assert _line_cost(conn, ref, line) == pytest.approx(cost)
        assert again.orders.prebuild["short"] == short
        # Nothing is bought a second time: no row lists more than before.
        more = {
            i.name: (listed.get(t, 0), _to_bring(i))
            for t, i in again.items.items()
            if _to_bring(i) > listed.get(t, 0)
        }
        assert more == {}
        # ... and the stages that went in are not planned again.
        for type_id in built_now & set(installed):
            row = again.items[type_id]
            assert row.runs_allocated * row.portion_size + installed[type_id] <= (
                bought.items[type_id].runs_allocated * bought.items[type_id].portion_size
                + row.portion_size * row.max_runs_per_job
            )


def test_this_cycles_jobs_are_read_one_by_one():
    """The cut's rules are _installed_this_cycle's: strictly after it,
    a pair that does not parse counts nothing."""
    starts = {
        7: [[STARTED, 5], ["2025-12-31T20:00:00Z", 9], [STARTED, 3], ["soon", 2], [STARTED, 0],
            {"start": STARTED, "units": 4}, "ab", 12],
        8: [["2025-12-31T20:00:00Z", 4]],
        9: [[CUT.replace(" ", "T") + "Z", 6]],  # in the cut's own second
    }
    assert engine._jobs_this_cycle(starts, CUT) == {7: [5, 3]}
    assert engine._installed_this_cycle(starts, CUT) == {7: 8}
    assert engine._jobs_this_cycle(starts, None) == {}
    assert engine._jobs_this_cycle(None, CUT) == {}


def test_purchases_ESI_does_not_show_settle_at_the_first_press(conn, ref):
    """Third check (2026-12-19): a purchase the wallet record does not
    hold (an owner whose buys are not counted) is inferred from the hull
    jobs it went into. The figure was read afresh from the run's record
    at every press — the record it had just shaped — so with part of a
    line in build the record and the cost crept on for four to six
    presses with nothing changing. It is kept on the run: the first
    press after the install is where the record stays."""
    _packed_by_copies(conn)
    line = add_order(
        conn, ref, "Hulk", 4, 1, blueprint_mode="bpc", runs_per_bpc=1,
        bpc_cost_isk=1.0, me=0, te=0,
    )
    hulk = ref.type_id("Hulk")
    snap = g.snapshot(ref)
    plan = engine.plan_index_run(conn, ref, snap)
    # The list is bought by an owner ESI does not count, and lands ...
    for item in plan.items.values():
        if item.buildable and _to_bring(item) > 0:
            snap.on_hand[item.type_id] = (
                snap.on_hand.get(item.type_id, 0) + _to_bring(item)
            )
    # ... and two of the four hull jobs go in before the next press.
    for material_id, qty in _job_draw(conn, ref, "Hulk", 1, 0).items():
        if material_id in snap.on_hand:
            snap.on_hand[material_id] -= 2 * qty
            assert snap.on_hand[material_id] >= 0
    snap.in_progress[hulk] = 2
    snap.job_starts = {hulk: [[STARTED, 1]] * 2}
    seen = []
    for _press in range(4):
        engine.plan_index_run(
            conn, ref, snap, replace_index_run_id=plan.index_run_id, cycle_cut=CUT
        )
        seen.append((_run_record(conn, line), round(_line_cost(conn, ref, line), 2)))
    assert seen[1:] == seen[:-1]


# --- third check: the rest of a partly started line, the slot trim, mixed jobs ----


def _hull_row(**values) -> engine.PlanItem:
    return engine.PlanItem(
        type_id=1, name="Hull", item_class="x", depth=0, blueprint_id=1,
        activity_id=MFG, portion_size=1, max_runs_per_job=10, **values,
    )


def test_the_rest_of_a_partly_started_line_is_packed_as_the_schedule_packs_it():
    """Third check (2026-12-19): ten hulls on 6-run copies are two jobs;
    with four in build the schedule places the six left in ONE job
    (orders.job_sizing of what is not in build). The row packed them at
    the whole line's runs per job — five — and kept two: a slot more,
    and a unit more of every input than the order's share held."""
    row = _hull_row(
        order_qty=10, order_runs=10, installed_qty=4,
        order_groups=((10, 2, 0),), order_group_limits=(6,), order_group_runs=10,
    )
    engine._trim_order_groups({1: row})
    assert row.order_groups == ((6, 1, 0),)
    assert row.order_group_limits == (6,)
    node = orders.Node(1, "Hull", 0, True, MFG, 1, max_runs_per_job=6)
    assert orders.job_sizing(node, 10 - 4) == (6, 1)
    # A group with no limit on record packs as before.
    old = _hull_row(
        order_qty=10, order_runs=10, installed_qty=4,
        order_groups=((10, 2, 0),), order_group_runs=10,
    )
    engine._trim_order_groups({1: old})
    assert old.order_groups == ((6, 2, 0),)


def test_an_orders_stage_keeps_its_jobs_at_the_length_they_install_at():
    """Third check (2026-12-19): a stage built for an order on a row the
    install check packs in uniform jobs. The jobs it keeps when the pool
    is short were counted at the row's WINDOW (10 runs: one job for the
    order's 8), so the standard turn cut the row to one 3-run job —
    fewer runs than the order's part. They are counted at the length
    the jobs install at: three."""
    stage = _hull_row(
        order_runs=8, install_runs=12, install_jobs=4, install_per_job=3,
        build_savings_per_unit=5.0,
    )
    (first, keep), (_again, last) = engine._trim_order([stage], finals=set())
    assert (keep, last) == (3, 0)


def test_a_row_says_mixed_only_where_its_jobs_differ():
    """Third check (2026-12-19): 'mixed' was inferred on the page from
    the row's average runs per job — missed where the average happened
    to divide the runs, and said of rows whose jobs were all alike. The
    install check says what it packed."""
    alike = _hull_row(order_groups=((6, 2, 0),), order_group_runs=6)
    # two order jobs of 3 and two standard jobs of 3: one length
    assert engine._grouped_per_job(alike, 12, 12, 4) == 3
    # ... cut to the order's two jobs and one standard run: 3, 3, 1
    assert engine._grouped_per_job(alike, 7, 12, 4) == 3
    differ = _hull_row(order_groups=((6, 2, 0),), order_group_runs=6)
    # order jobs of 3 beside standard jobs of 5 — though 16 runs in 4
    # jobs average exactly 4
    assert engine._grouped_per_job(differ, 16, 16, 4) == 0
    # a line's short last job in the middle of the row
    uneven = _hull_row(order_groups=((7, 3, 0),), order_group_runs=7)
    assert engine._grouped_per_job(uneven, 10, 10, 4) == 0
    assert engine._grouped_per_job(uneven, 7, 10, 4) == 3   # 3, 3, 1 alone


def test_the_job_cells_print_no_last_job_for_a_mixed_row(seeded_client):
    """... and then no cell prints a 'last job' figure: the Jobs cell's
    tooltip still read 'the last is short at −7 runs'."""
    macros = seeded_client.application.jinja_env.get_template("_macros.html").module
    row = {
        "runs_allocated": 20, "jobs_allocated": 4, "install_runs": 9,
        "install_jobs": 4, "install_per_job": 0, "install_limited_by": None,
        "order_qty": 6, "portion_size": 1, "recommended_build_qty": 20,
        "time_per_run": 3600.0, "installed_qty": 0, "type_id": 1,
        "max_runs_per_job": 10,
    }
    cells = str(macros.job_cells(row))
    assert ">mixed</td>" in cells and "of different lengths" in cells
    assert "last" not in cells and "-" not in re.sub(r"<[^>]*>", "", cells)
    assert "every planned job runs, 9 of the 20 planned runs" in cells
    # The same row with one length is spelled out as ever.
    uniform = dict(row, install_per_job=3, install_runs=12)
    cells = str(macros.job_cells(uniform))
    assert "mixed" not in cells and "4 jobs of 3" in cells
    # ... and quotes no "plan's N per job": the plan held jobs of
    # different lengths (fourth check 2026-12-19).
    assert "the plan's" not in cells
    assert "an order's hull jobs among them at their own length" in cells
    plain = dict(uniform, order_qty=None)
    assert "the plan's 5 per job" in str(macros.job_cells(plain))
    # Once the order's hulls are all installed the jobs left are the
    # pipelines' alone, and the plan's figure is theirs again (fifth
    # check 2026-12-20: the row went on saying "an order's hull jobs
    # among them").
    done = dict(uniform, installed_qty=6)
    cells = str(macros.job_cells(done))
    assert "the plan's 5 per job" in cells and "an order's hull jobs" not in cells
    part = dict(uniform, installed_qty=5)
    assert "an order's hull jobs among them at their own length" in str(macros.job_cells(part))


# --- third check: the Buy tab --------------------------------------------------


def test_a_row_an_order_buys_part_of_keeps_its_build_out_of_required_isk(
    seeded_client, ref, monkeypatch
):
    """Third check (2026-12-19): the purchases on a buildable row an
    order buys on are the plan's (Purchased, costed) — but the row is
    still BUILT. Folded into one test, a row an order bought a unit of
    priced its whole build at the ladder (Required 1,848B for 1,214B
    over 38 rows of the user's orders) and its own purchases read as
    "beyond what the cycle consumes"."""
    seen = {}
    real = web._buy_tab_context

    def spy(*args, **kwargs):
        seen.update(real(*args, **kwargs))
        return seen

    monkeypatch.setattr(web, "_buy_tab_context", spy)
    run_id = _plan(seeded_client)
    _add(seeded_client, ref, "Hulk", 3, target=1)
    assert _plan(seeded_client, mode="stock") == run_id
    c = _state()
    # (the order's units of it are date-forced: asked for on the Special
    # Orders tab since the ruling of 2026-12-20, not on this tab)
    bought = c.execute(
        "SELECT i.type_id, i.order_ready_qty, i.price_snapshot FROM index_run_item i "
        "WHERE i.index_run_id = ? AND i.blueprint_id IS NOT NULL "
        "AND i.order_ready_qty > 0 AND EXISTS (SELECT 1 FROM index_run_item_order a "
        "WHERE a.index_run_item_id = i.index_run_item_id AND a.role = 'buy') "
        "ORDER BY i.order_ready_qty * i.price_snapshot DESC LIMIT 1",
        (run_id,),
    ).fetchone()
    store.add_purchase(
        c, run_id, bought["type_id"], store.BUY_VENUE_HUB,
        bought["order_ready_qty"] * 2, bought["price_snapshot"],
    )
    c.commit()
    c.close()
    assert seeded_client.get(f"/runs/{run_id}?view=buy").status_code == 200
    row, = [
        r for group in seen["buy_groups"] for r in group["rows"]
        if r["type_id"] == bought["type_id"]
    ]
    assert row["built"] and row["priced"]
    held = min(row["on_hand"], row["required"])
    assert row["required_isk"] == pytest.approx(
        row["ladder_unit"] * min(row["required"], held + row["remaining"])
    )
    # (what the build-ahead list brings is neither built nor bought here)
    assert row["ready"] == bought["order_ready_qty"] > 0
    assert row["built_share"] == max(
        0, row["required"] - held - row["remaining"] - row["ready"]
    )
    assert row["over_bought"] == 0
    # Twice the order's units were bought: the half past them is the
    # pipelines' purchase on a row the plan builds — recorded, priced
    # for nobody, and so not in the Purchased total (which holds what
    # realized costing carries).
    cell = row["cell"]
    assert row["uncosted"] == cell.bought_qty - costing.purchase_basis(row["item"]) > 0
    costed = cell.bought_landed * (cell.bought_qty - row["uncosted"]) / cell.bought_qty
    assert 0 < costed < cell.bought_landed
    assert seen["buy_summary"]["purchased_total"] == pytest.approx(costed)
    page = _text(seeded_client.get(f"/runs/{run_id}?view=buy"))
    assert "recorded, not costed, and not in the Purchased total" in page


# --- third check: what the page says about the schedule ------------------------------


def test_opening_an_order_with_no_hull_puts_nothing_out_of_date(seeded_client, ref):
    """Third check (2026-12-19): a new order has no hull yet — it has
    changed no schedule, and the panel nagged until one was added."""
    _add(seeded_client, ref, "Covetor", 2, target=1)
    c = _state()
    c.execute("UPDATE special_order_line SET scheduled_at = '2001-01-01 00:00:00'")
    c.execute(
        "UPDATE special_order SET modified_at = '2000-01-01 00:00:00', "
        "created_at = '2000-01-01 00:00:00'"
    )
    c.execute("UPDATE esi_snapshot SET fetched_at = '1999-01-01 00:00:00'")
    c.commit()
    assert "schedule out of date" not in _text(seeded_client.get("/orders"))
    _open(seeded_client, name="Empty", target=3)
    assert "schedule out of date" not in _text(seeded_client.get("/orders"))
    c.close()


def test_a_deleted_order_whose_schedule_failed_leaves_the_sign(
    seeded_client, ref, monkeypatch
):
    """Third check (2026-12-19): the reasons are read from the orders
    that remain, so a WHOLE order deleted while the schedule could not
    be worked out left the old schedule and build-ahead list shown as
    current. The failure leaves a mark of its own, cleared by the next
    schedule that is written."""
    first = _open(seeded_client, name="One", target=1)
    _add(seeded_client, ref, "Covetor", 2, order_id=first)
    second = _open(seeded_client, name="Two", target=1)
    _add(seeded_client, ref, "Hulk", 1, order_id=second)
    c = _state()
    c.execute("UPDATE special_order_line SET scheduled_at = '2001-01-01 00:00:00'")
    c.execute("UPDATE special_order SET modified_at = '2000-01-01 00:00:00'")
    c.execute("UPDATE esi_snapshot SET fetched_at = '1999-01-01 00:00:00'")
    c.commit()
    assert "schedule out of date" not in _text(seeded_client.get("/orders"))

    def fail(*_args, **_kwargs):
        raise RuntimeError("no schedule today")

    with monkeypatch.context() as patch:
        patch.setattr(engine, "refresh_order_schedule", fail)
        assert seeded_client.post(f"/orders/{second}/delete").status_code == 302
    page = _text(seeded_client.get("/orders"))
    assert "schedule out of date" in page
    assert "a change since could not be worked into it" in page
    assert store.orders_dirty(c)
    assert seeded_client.post("/orders/recalculate").status_code == 302
    assert "schedule out of date" not in _text(seeded_client.get("/orders"))
    assert not store.orders_dirty(c)
    c.close()


def test_an_update_that_saw_the_sitting_raises_no_reason_once_executed(seeded_client, ref):
    """Third check (2026-12-19): 'no ESI update has come in since index
    N was executed — it still counts the stock that sitting's jobs
    used' was stated as fact whenever no update followed Mark executed.
    Where the last update already shows jobs started in that cycle, the
    schedule was worked out after them."""
    run_id = _plan(seeded_client)
    _add(seeded_client, ref, "Covetor", 2, target=3)
    c = _state()
    c.execute("UPDATE index_run SET opened_at = '2026-01-01 00:00:00'")
    c.execute("UPDATE index_run_price_set SET run_opened = '2026-01-01 00:00:00'")
    c.commit()
    assert seeded_client.post(f"/runs/{run_id}/complete").status_code == 302
    c.execute("UPDATE esi_snapshot SET fetched_at = '2026-01-02 00:00:00'")
    c.execute("UPDATE special_order_line SET scheduled_at = datetime('now')")
    c.commit()
    page = _text(seeded_client.get("/orders"))
    assert "shows none of that sitting's jobs" in page and "⟳ Update from ESI" in page
    # The same update, showing a job started inside the executed cycle.
    c.execute(
        "UPDATE esi_snapshot SET job_starts = ?",
        (json.dumps({str(ref.type_id("Hulk")): [["2026-01-01T12:00:00Z", 1]]}),),
    )
    c.commit()
    page = _text(seeded_client.get("/orders"))
    assert "shows none of that sitting's jobs" not in page
    assert "schedule out of date" not in page
    c.close()


def test_a_removed_order_marks_every_run_that_carries_it(seeded_client, ref):
    """Third check (2026-12-19): with the next run already planned, the
    executed run before it holds the order's shares too. Only the newest
    was marked — discard it and reopen the other, and that run's lists
    carried the deleted order with no banner."""
    first = _plan(seeded_client)
    line = _add(seeded_client, ref, "Hulk", 3, target=2)
    assert _plan(seeded_client, mode="stock") == first
    assert seeded_client.post(f"/runs/{first}/complete").status_code == 302
    second = _plan(seeded_client)
    assert second != first
    c = _state()
    carried = [
        run_id for run_id in (first, second)
        if store.run_carries_lines(c, run_id, [line])
    ]
    assert carried == [first, second]
    order_id = c.execute(
        "SELECT order_id FROM special_order_line WHERE line_id = ?", (line,)
    ).fetchone()[0]
    assert seeded_client.post(f"/orders/{order_id}/delete").status_code == 302
    marks = dict(c.execute("SELECT index_run_id, orders_removed FROM index_run").fetchall())
    assert marks == {first: 1, second: 1}
    c.close()


def test_the_page_says_whose_prices_the_schedule_was_worked_out_at(seeded_client, ref):
    """Third check (2026-12-19): while a run is open the schedule and
    the build-ahead list are worked out at the prices that run was
    decided at; the Recalculate button, its message and the list still
    said "today's prices" — and nothing said that the cost estimates
    beside them use another price set once the cache has moved on."""
    _add(seeded_client, ref, "Covetor", 2, target=1)
    page = _text(seeded_client.get("/orders"))
    assert "today's cached prices" in page and "'s prices</span>" not in page
    resp = seeded_client.post("/orders/recalculate", follow_redirects=True)
    assert "and today's prices" in _text(resp)

    run_id = _plan(seeded_client)
    c = _state()
    number = c.execute(
        "SELECT run_number FROM index_run WHERE index_run_id = ?", (run_id,)
    ).fetchone()[0]
    resp = seeded_client.post("/orders/recalculate", follow_redirects=True)
    page = _text(resp)
    assert f"and the prices index {number} was decided at" in page
    assert "today's cached prices" not in page
    assert f"the prices index {number} was decided at (" in page  # the button
    context = web._schedule_prices(
        c, c.execute("SELECT * FROM index_run WHERE index_run_id = ?", (run_id,)).fetchone()
    )
    assert context["run_number"] == number and context["moved"] is False
    # The price cache is refreshed after the run was decided.
    c.execute("UPDATE index_run_price_set SET priced_at = '2000-01-01 00:00:00'")
    c.commit()
    context = web._schedule_prices(
        c, c.execute("SELECT * FROM index_run WHERE index_run_id = ?", (run_id,)).fetchone()
    )
    assert context["moved"] is True
    assert web._schedule_prices(c, None) is None
    # A set of another format is refused by the plan — the schedule is
    # then worked out at today's prices, and nothing says otherwise.
    c.execute("UPDATE index_run_price_set SET payload = '{\"v\": 2}'")
    c.commit()
    assert web._schedule_prices(
        c, c.execute("SELECT * FROM index_run WHERE index_run_id = ?", (run_id,)).fetchone()
    ) is None
    resp = seeded_client.post("/orders/recalculate", follow_redirects=True)
    assert "and today's prices" in _text(resp)
    # ... and so is a document of the right format and the wrong shape:
    # the page reads the set on every load, and must not fall over one
    # (fifth check 2026-12-20: an infinity where a whole number belongs
    # escaped as OverflowError — a 500).
    for payload in ('{"v": 1, "prices": 5}', '{"v": 1, "splits": {"34": [Infinity, 1, 0]}}'):
        c.execute("UPDATE index_run_price_set SET payload = ?", (payload,))
        c.commit()
        with pytest.raises(ValueError):
            engine.with_price_inputs(
                engine.Snapshot(on_hand={}, in_progress={}, slots_available={}, prices={}),
                json.loads(payload),
            )
        assert web._schedule_prices(
            c, c.execute("SELECT * FROM index_run WHERE index_run_id = ?", (run_id,)).fetchone()
        ) is None
        page = seeded_client.get("/orders")
        assert page.status_code == 200 and "today's cached prices" in _text(page)
        resp = seeded_client.post("/orders/recalculate", follow_redirects=True)
        assert "and today's prices" in _text(resp)
    c.close()


def test_the_mark_of_a_failed_refresh_is_read_with_nothing_left_to_schedule(
    seeded_client, ref, monkeypatch
):
    """Third check (2026-12-19): with every open line's hulls started
    there is nothing to schedule — but a schedule and a build-ahead list
    can still be on record (a delivered order the open run carries).
    Where a change could not be worked into them, the page says so."""
    line = _add(seeded_client, ref, "Hulk", 2, target=1)
    c = _state()
    assert c.execute("SELECT COUNT(*) FROM special_order_commitment").fetchone()[0] > 0
    monkeypatch.setattr(engine, "order_started", lambda conn: {line: 2})
    assert "schedule out of date" not in _text(seeded_client.get("/orders"))
    store.set_orders_dirty(c)
    c.commit()
    page = _text(seeded_client.get("/orders"))
    assert "schedule out of date" in page
    assert "a change since could not be worked into it" in page
    c.close()


# --- third check: the purchase record ------------------------------------------


def test_a_runs_purchases_are_counted_from_the_moment_given(conn, ref):
    """Dated lines, as ESI's wallet gives them: bought as itself after
    the moment counts; before it, or as the output of a refined ore,
    does not; a line with no date does."""
    plan = engine.plan_index_run(conn, ref, g.snapshot(ref))
    hulk, ore = ref.type_id("Hulk"), ref.type_id("Tritanium")
    for date, type_id, qty, via in (
        ("2026-01-01T05:00:00Z", hulk, 3, None),
        ("2026-01-01T07:00:00Z", hulk, 5, None),
        (None, hulk, 2, None),
        ("2026-01-01T08:00:00Z", ore, 40, hulk),
        ("2026-01-01T09:00:00Z", ore, 7, None),
    ):
        conn.execute(
            "INSERT INTO run_purchase (index_run_id, type_id, venue, quantity, "
            "unit_price, date, via_type_id) VALUES (?, ?, ?, ?, 1.0, ?, ?)",
            (plan.index_run_id, type_id, store.BUY_VENUE_HUB, qty, date, via),
        )
    conn.commit()
    counted = store.run_purchased_units(conn, plan.index_run_id, "2026-01-01 06:00:00")
    assert counted == {hulk: 7, ore: 7}
    assert store.run_purchased_units(conn, plan.index_run_id, None) == {}
    assert store.run_purchased_units(conn, None, "2026-01-01 06:00:00") == {}


def test_a_split_made_since_joins_the_runs_price_set_and_none_is_replaced(conn, ref):
    plan = engine.plan_index_run(conn, ref, g.snapshot(ref))
    run_id = plan.index_run_id
    store.add_run_price_splits(conn, run_id, {"5": [1, 2, 0]})  # no set: nothing
    assert store.run_price_set(conn, run_id) is None
    store.write_run_price_set(conn, run_id, {"v": 1, "splits": {"5": [10, 20, 0]}})
    store.add_run_price_splits(conn, run_id, {"5": [1, 2, 0], 6: (3, 4, 1)})
    conn.commit()
    assert store.run_price_set(conn, run_id)["payload"]["splits"] == {
        "5": [10, 20, 0], "6": [3, 4, 1],
    }


def test_stock_that_leaves_and_comes_back_is_no_purchase_arriving(conn, ref):
    """Third check (2026-12-19): with the order's purchases on their
    way, every rise of the stock counted as so much of them landing —
    also a rise that only made good a dip (units lent out, moved to
    another hangar and back). The record then moved from "stock" to
    "bought" and stayed wrong until the haul came in. Only growth past
    the highest the stock has stood counts."""
    snap, line = _steady_order(conn, ref)
    plan = engine.plan_index_run(conn, ref, snap)
    _buy_the_list(conn, plan, snap, deliver=False)  # bought, on its way
    steady = engine.plan_index_run(conn, ref, snap, replace_index_run_id=plan.index_run_id)
    asked, record = _order_buys(steady), _run_record(conn, line)
    # A type the order both takes from stock and buys: half its stock
    # leaves the hangar, and comes back.
    type_id = next(
        t for t, _role, _need, _qty in record
        if steady.items[t].order_buy_total_qty > 0 and snap.on_hand.get(t, 0) >= 2
    )
    held = snap.on_hand[type_id]
    snap.on_hand[type_id] = held // 2
    engine.plan_index_run(conn, ref, snap, replace_index_run_id=plan.index_run_id)
    snap.on_hand[type_id] = held
    back = engine.plan_index_run(conn, ref, snap, replace_index_run_id=plan.index_run_id)
    assert back.orders.landed == {}
    assert _order_buys(back) == asked
    assert _run_record(conn, line) == record


def test_the_ready_list_walks_todays_book_from_where_it_stands(conn, ref):
    """Third check (2026-12-19): the build-ahead list prices what is
    left to have ready BEHIND the units bought ahead of it. On the
    run's saved book that is right — it still holds the rungs of what
    was bought since. On today's book (Re-Plan @ Today's $$$) those
    rungs are gone already, and skipping the bought units again walked
    the cost to buy down a book they had left."""
    conn.execute("UPDATE settings SET input_purchase_margin = 0")
    ion, book = _thruster_book(conn, ref, 100)
    quote = FairValuePrices(ref).get(ion)
    line = add_order(conn, ref, "Hulk", 3, 1, blueprint_mode="bpo")
    snap = g.snapshot(ref, sell_ladders=book)
    plan = engine.plan_index_run(conn, ref, snap)
    buy, = [s for s in stages(plan, line, "buy") if s.type_id == ion]
    landing = 100 + (buy.qty - 100) // 2  # the cheap units and half the rest
    assert 100 < landing < buy.qty
    store.add_purchase(conn, plan.index_run_id, ion, store.BUY_VENUE_HUB, landing, quote)
    conn.commit()
    snap.on_hand[ion] = snap.on_hand.get(ion, 0) + landing

    def short(snapshot):
        again = engine.plan_index_run(
            conn, ref, snapshot, replace_index_run_id=plan.index_run_id
        )
        row, = [r for r in again.orders.prebuild["short"] if r["type_id"] == ion]
        return row

    # Decided at the run's saved book, which predates the purchase: the
    # units left are behind everything bought — at the quote.
    saved = short(dataclasses.replace(snap, priced_at="2000-01-01 00:00:00"))
    assert saved["qty"] == buy.qty - landing
    assert saved["buy_isk"] >= quote * saved["qty"]
    # Decided at today's book: it is walked from the top — its hundred
    # cheap units first.
    today = short(snap)
    assert today["qty"] == saved["qty"]
    assert today["buy_isk"] < saved["buy_isk"]
    assert today["buy_isk"] < quote * today["qty"]
    # A set saved AFTER that purchase no longer holds its rungs either
    # — and a further purchase, made after the set and still on its
    # way, does not change that: what has landed is taken to be the
    # earlier purchases (third check 2026-12-19: counted the other way
    # round, the units on their way pushed the landed ones back onto
    # the book and the cost to buy jumped).
    conn.execute(
        "UPDATE run_purchase SET date = '2030-05-01T00:00:00Z' WHERE index_run_id = ?",
        (plan.index_run_id,),
    )
    conn.commit()
    later_set = dataclasses.replace(snap, priced_at="2030-06-01 00:00:00")
    assert short(later_set)["buy_isk"] == pytest.approx(today["buy_isk"])
    conn.execute(
        "INSERT INTO run_purchase (index_run_id, type_id, venue, quantity, unit_price, date) "
        "VALUES (?, ?, ?, ?, ?, '2030-07-01T00:00:00Z')",
        (plan.index_run_id, ion, store.BUY_VENUE_HUB, 90, quote),
    )
    conn.commit()
    # (90 units: skipped as well, they would push most of what is left
    # past the book's hundred cheap units)
    on_its_way = short(later_set)
    assert on_its_way["qty"] == today["qty"]
    assert on_its_way["buy_isk"] == pytest.approx(today["buy_isk"])


def test_what_the_pipelines_draw_is_measured_against_the_hangar_as_found(conn, ref):
    """Third check (2026-12-19): what is spare is what the hangar holds
    beyond the pipelines' target and what their jobs of this run draw —
    and that draw is estimated against the hangar as the CYCLE found it.
    Phase 4's own deficit, which reads the hangar as it stands, was kept
    as a floor: after the sitting it read the stock the jobs had drawn
    as missing, a stage looked a cycle behind, and its inputs' draw —
    and with it what the orders could call spare — moved."""
    snap, _hulk = g._steady_hulk(conn, ref)
    plan = engine.plan_index_run(conn, ref, snap, persist=False)
    window = engine._job_windower(conn, ref)
    found = {t: i.on_hand_qty + i.in_progress_qty for t, i in plan.items.items()}
    before = engine._standard_draw(
        conn, ref, plan.items, window, lambda type_id, _units: found[type_id]
    )
    assert before
    # The sitting drew a stage's stock down, and Phase 4 sees it short.
    ion = plan.items[ref.type_id("Ion Thruster")]
    assert ion.target_stock_qty > 0
    ion.on_hand_qty = 0
    ion.deficit_qty = ion.target_stock_qty + ion.cycle_need_qty
    after = engine._standard_draw(
        conn, ref, plan.items, window, lambda type_id, _units: found[type_id]
    )
    assert after == before


def test_an_alchemy_formula_started_this_cycle_is_no_stock_of_the_run(conn, ref):
    """Third check (2026-12-19): the units an alchemy formula in flight
    is credited as (its reprocess outputs, counted as in progress) are
    this cycle's output where the formula was started this cycle —
    delivered at the next sitting like every other job's, so no stock
    the orders' schedule may hand to a need of this run."""
    conn.execute(
        "UPDATE settings SET alchemy_enabled = 1, alchemy_reprocess_yield = 0.55, "
        "input_purchase_margin = 0"
    )
    snap, _hulk = g._steady_hulk(conn, ref)
    # (hulls in index 3: its reactions go in now, and what THEY draw —
    # the moon materials an alchemy formula also makes — is needed now)
    line = add_order(conn, ref, "Hulk", 12, 3, blueprint_mode="bpo")
    base = engine.plan_index_run(conn, ref, snap)
    _open_since(conn)
    record = lambda plan: sorted(  # noqa: E731
        (s.type_id, s.role, s.run, s.need_run, s.qty) for s in stages(plan, line)
    )
    taken = {s.type_id for s in stages(base, line) if s.role in ("stock", "buy")}
    route = next(
        r for r in ref.alchemy_routes().values() if r.composite_id in taken
    )

    def replan(snapshot):
        return engine.plan_index_run(
            conn, ref, snapshot, replace_index_run_id=base.index_run_id, cycle_cut=CUT
        )

    in_flight, drawn, units = _formula_in_flight(conn, ref, snap, route, 20)
    read = [t for t in drawn if t in base.orders.stock_track]
    assert all(snap.on_hand.get(t, 0) >= drawn[t] for t in read), "a physical sitting"
    this_cycle = replan(in_flight)
    assert this_cycle.items[route.composite_id].alchemy_credit_qty > 0
    assert record(this_cycle) == record(base)
    # Started before the cycle opened it is delivered at this sitting:
    # stock like any other, and the order takes it.
    earlier = dataclasses.replace(
        in_flight, job_starts={route.unrefined_id: [["2025-12-31T20:00:00Z", units]]}
    )
    assert record(replan(earlier)) != record(base)


# --- fourth round (2026-12-19): what the third check found ------------------------


def test_an_item_built_ahead_in_the_cycle_is_stock_once_it_is_delivered(conn, ref):
    """Third check (2026-12-19): the build-ahead list invites the user
    to build what is short "outside the index" — which can only be
    inside the open run's cycle. Round three set EVERY job of the cycle
    aside (its output "is delivered at the next sitting"), so an item
    built ahead and already in the hangar was taken back out of the
    stock: it stayed on the list and on the Buy list. A job ESI shows
    delivered is history; one still in flight is on its way.

    Check of 2026-12-20: on its way, its output counts against what the
    list asks for — off the list, named as in build, and counted ONCE on
    the run's row. Left on the list while the row also held it as stock
    in flight, the same units were counted twice: the row built less,
    the install check read jobs installable the hangar could not feed,
    and the Buy list jumped the day the job was delivered. The row plans
    the same in flight and delivered."""
    snap, line = _steady_order(conn, ref)
    plan = engine.plan_index_run(conn, ref, snap)
    _open_since(conn)
    short = {row["type_id"]: row["qty"] for row in plan.orders.prebuild["short"]}
    type_id, qty = max(short.items(), key=lambda entry: entry[1])
    before = _to_bring(plan.items[type_id])
    assert plan.orders.prebuild["in_build"] == []

    # Still in flight: on its way — off the list, and named.
    building = dataclasses.replace(
        snap, in_progress={**snap.in_progress, type_id: qty},
        job_starts={type_id: [[STARTED, qty]]},
    )
    waiting = engine.plan_index_run(
        conn, ref, building, replace_index_run_id=plan.index_run_id, cycle_cut=CUT
    )
    rest = {t: units for t, units in short.items() if t != type_id}
    assert rest == {r["type_id"]: r["qty"] for r in waiting.orders.prebuild["short"]}
    assert waiting.orders.prebuild["in_build"] == [{"type_id": type_id, "qty": qty}]
    row = waiting.items[type_id]
    assert (row.order_in_flight_qty, row.order_ready_qty) == (qty, 0)
    assert _to_bring(row) == before - qty
    in_flight = (
        row.deficit_qty, row.recommended_build_qty, row.recommended_buy_qty,
        row.order_ready_qty, row.install_short_qty,
    )
    # Half of it in build: the other half is still to be had ready.
    half = qty // 2
    partly = engine.plan_index_run(
        conn, ref,
        dataclasses.replace(
            snap, in_progress={**snap.in_progress, type_id: half},
            job_starts={type_id: [[STARTED, half]]},
        ),
        replace_index_run_id=plan.index_run_id, cycle_cut=CUT,
    )
    assert {r["type_id"]: r["qty"] for r in partly.orders.prebuild["short"]} == {
        **rest, type_id: qty - half
    }
    assert partly.orders.prebuild["in_build"] == [{"type_id": type_id, "qty": half}]
    assert partly.items[type_id].order_ready_qty == qty - half

    # Delivered: stock like any other — the order takes it, buys that
    # much less, and the item leaves the list.
    built = dataclasses.replace(
        snap, on_hand={**snap.on_hand, type_id: snap.on_hand.get(type_id, 0) + qty},
        job_starts={type_id: [[STARTED, qty, 1]]},
    )
    again = engine.plan_index_run(
        conn, ref, built, replace_index_run_id=plan.index_run_id, cycle_cut=CUT
    )
    assert type_id not in {row["type_id"] for row in again.orders.prebuild["short"]}
    assert again.orders.prebuild["in_build"] == []
    assert _to_bring(again.items[type_id]) == before - qty
    mine = {s.role for s in stages(again, line) if s.type_id == type_id and s.need_run == 1}
    assert "buy" not in mine and mine
    # ... and the row plans exactly as it did while the job was running.
    row = again.items[type_id]
    assert in_flight == (
        row.deficit_qty, row.recommended_build_qty, row.recommended_buy_qty,
        row.order_ready_qty, row.install_short_qty,
    )
    # ↻ Recalculate and every order save read the same hangar
    # (engine.order_schedule): delivered or still in flight, the item
    # is off the list — in flight it is named as in build.
    recalculated = engine.refresh_order_schedule(conn, ref, built, cycle_cut=CUT)
    assert type_id not in {row["type_id"] for row in recalculated.prebuild["short"]}
    assert recalculated.prebuild["in_build"] == []
    recalculated = engine.refresh_order_schedule(conn, ref, building, cycle_cut=CUT)
    assert rest == {r["type_id"]: r["qty"] for r in recalculated.prebuild["short"]}
    assert recalculated.prebuild["in_build"] == [{"type_id": type_id, "qty": qty}]


def _job_draw_of(conn, ref, plan, type_id, units) -> dict[int, int]:
    """What ONE job making `units` of the plan's row draws, by the
    engine's own draw function."""
    item = plan.items[type_id]
    probe = engine.PlanItem(
        type_id=type_id, name=item.name, item_class=item.item_class,
        depth=item.depth, blueprint_id=item.blueprint_id,
        activity_id=item.activity_id, portion_size=item.portion_size,
    )
    return engine._draw_calculator(conn, ref)(
        probe, units // max(1, item.portion_size), 1
    )


def _row_figures(plan) -> dict:
    return {
        type_id: (
            row.deficit_qty, row.recommended_build_qty, row.recommended_buy_qty,
            row.order_ready_qty, row.install_short_qty,
        )
        for type_id, row in plan.items.items()
    }


@pytest.mark.parametrize("fed", ["moved in", "from the hangar"])
def test_what_a_job_building_ahead_drew_is_gone_like_a_delivered_jobs(conn, ref, fed):
    """Second check (2026-12-20), of the first check's own fix. An
    outside job building a list item ahead counts against the list
    while it runs — but the schedule went on adding back what the job
    DREW ("the hangar as the cycle found it"), so its output and its
    inputs were both counted. Where the inputs are list items themselves
    — a line due now needs Ion Thrusters on hand, and a line due next
    run builds its own in this run from the same three materials — those
    dropped off the list while the job ran, and their rows set out to
    make the orders' share in-cycle (on the user's orders the Buy list
    stood 30B higher until the job was delivered).

    Physically: the job's inputs are brought in for it (or come out of
    the pipelines' stock) and LEAVE the hangar when it starts. In flight
    and delivered, every row of the run plans the same."""
    snap, _line = _steady_order(conn, ref)
    add_order(conn, ref, "Hulk", 20, 2, blueprint_mode="bpo")
    plan = engine.plan_index_run(conn, ref, snap)
    _open_since(conn)

    def listed(of):
        return {row["type_id"]: row["qty"] for row in of.orders.prebuild["short"]}

    def press(snapshot):
        return engine.plan_index_run(
            conn, ref, snapshot, replace_index_run_id=plan.index_run_id, cycle_cut=CUT
        )

    ion = ref.type_id("Ion Thruster")
    start = listed(plan)
    qty = start[ion]
    draw = _job_draw_of(conn, ref, plan, ion, qty)
    assert len(draw) >= 2 and set(draw) <= set(start)  # its inputs are on the list too

    hangar = dict(snap.on_hand)
    if fed == "from the hangar":
        for material_id, units in draw.items():
            assert hangar.get(material_id, 0) >= units
            hangar[material_id] -= units
    flying = press(
        dataclasses.replace(
            snap, on_hand=hangar, in_progress={**snap.in_progress, ion: qty},
            job_starts={ion: [[STARTED, qty]]},
        )
    )
    done = press(
        dataclasses.replace(
            snap, on_hand={**hangar, ion: hangar.get(ion, 0) + qty},
            job_starts={ion: [[STARTED, qty, 1]]},
        )
    )
    assert flying.orders.prebuild["in_build"] == [{"type_id": ion, "qty": qty}]
    assert done.orders.prebuild["in_build"] == []
    # The inputs are asked for exactly as they are once the job is in ...
    assert {m: listed(flying).get(m, 0) for m in draw} == {
        m: listed(done).get(m, 0) for m in draw
    }
    # ... and every row of the run plans the same.
    assert _row_figures(flying) == _row_figures(done)
    if fed == "moved in":
        # Brought in for the job and used by it: what the list asked of
        # them before is what it asks now.
        assert {m: listed(flying)[m] for m in draw} == {m: start[m] for m in draw}
    else:
        # Taken out of the pipelines' stock: that much more is to be had.
        assert all(listed(flying)[m] > start[m] for m in draw)


def test_part_of_a_job_built_ahead_keeps_the_rest_of_its_draw(conn, ref):
    """... and a job only partly ahead — it makes more than the list
    asks for — keeps the rest of its draw as the plan's own job: the
    schedule reads the hangar as the cycle found it for those runs."""
    snap, _line = _steady_order(conn, ref)
    add_order(conn, ref, "Hulk", 20, 2, blueprint_mode="bpo")
    plan = engine.plan_index_run(conn, ref, snap)
    _open_since(conn)
    ion = ref.type_id("Ion Thruster")
    qty = {r["type_id"]: r["qty"] for r in plan.orders.prebuild["short"]}[ion]
    more = qty + 40
    whole = _job_draw_of(conn, ref, plan, ion, more)
    ahead = _job_draw_of(conn, ref, plan, ion, qty)
    seen = {}
    real = engine._standard_draw

    def spy(conn_, ref_, merged, window, stock_of=None, ships=None):
        for material_id in whole:
            seen[material_id] = stock_of(material_id, snap.on_hand.get(material_id, 0))
        return real(conn_, ref_, merged, window, stock_of, ships)

    engine._standard_draw, kept = spy, engine._standard_draw
    try:
        waiting = engine.plan_index_run(
            conn, ref,
            dataclasses.replace(
                snap, in_progress={**snap.in_progress, ion: more},
                job_starts={ion: [[STARTED, more]]},
            ),
            replace_index_run_id=plan.index_run_id, cycle_cut=CUT,
        )
    finally:
        engine._standard_draw = kept
    assert waiting.orders.prebuild["in_build"] == [{"type_id": ion, "qty": qty}]
    # The last pass read each input with the draw of the 40 runs that are
    # the plan's own added back — not the whole job's, and not nothing.
    for material_id, units in whole.items():
        rest = units - ahead[material_id]
        assert 0 < rest < units
        assert seen[material_id] == snap.on_hand.get(material_id, 0) + rest


def test_an_item_and_its_input_both_built_ahead_settle_in_three_workings(conn, ref):
    """Third check (2026-12-20). An Ion Thruster job and a Ferrogel job
    — an input of it — both in flight, both for the list. The first
    working of the schedule still adds back the Ferrogel the thruster
    job drew, so it sees less Ferrogel forced than there is; the second
    knows better, and with it MORE of the Ferrogel in flight counts as
    built ahead; the third finds nothing more. The loop runs until it
    stands still — on the user's own data a sitting without the list
    takes four workings — and the plan is the delivered plan."""
    snap, _line = _steady_order(conn, ref)
    add_order(conn, ref, "Hulk", 20, 2, blueprint_mode="bpo")
    plan = engine.plan_index_run(conn, ref, snap)
    _open_since(conn)
    listed = {row["type_id"]: row["qty"] for row in plan.orders.prebuild["short"]}
    ion, gel = ref.type_id("Ion Thruster"), ref.type_id("Ferrogel")
    ions = listed[ion]
    portion = plan.items[gel].portion_size
    gels = -(-listed[gel] // portion) * portion  # whole runs, at least the list's
    assert _job_draw_of(conn, ref, plan, ion, ions)[gel] > 0

    passes = []
    real = orders.schedule

    def counting(*args, **kwargs):
        passes.append(1)
        return real(*args, **kwargs)

    def press(snapshot):
        del passes[:]
        orders.schedule = counting
        try:
            return engine.plan_index_run(
                conn, ref, snapshot, replace_index_run_id=plan.index_run_id,
                cycle_cut=CUT,
            )
        finally:
            orders.schedule = real

    flying = press(
        dataclasses.replace(
            snap, in_progress={**snap.in_progress, ion: ions, gel: gels},
            job_starts={ion: [[STARTED, ions]], gel: [[STARTED, gels]]},
        )
    )
    assert len(passes) == 3
    assert flying.orders.prebuild["in_build"] == sorted(
        [{"type_id": ion, "qty": ions}, {"type_id": gel, "qty": listed[gel]}],
        key=lambda row: row["type_id"],
    )
    done = press(
        dataclasses.replace(
            snap,
            on_hand={
                **snap.on_hand, ion: snap.on_hand.get(ion, 0) + ions,
                gel: snap.on_hand.get(gel, 0) + gels,
            },
            job_starts={ion: [[STARTED, ions, 1]], gel: [[STARTED, gels, 1]]},
        )
    )
    assert len(passes) == 1
    assert _row_figures(flying) == _row_figures(done)


def test_the_list_prices_what_is_left_from_the_top_with_part_of_it_in_build(conn, ref):
    """Second check (2026-12-20). What a job is bringing of a list item
    was built, never bought: it takes no place in the order book.
    Counted as bought ahead of them, the units still to be had were
    priced further down the book than they will be bought at (1.24B, 3%,
    on one item of the user's list). Here the book's second rung holds
    exactly what is left once half the item is in build."""
    conn.execute("UPDATE settings SET input_purchase_margin = 0")
    ion, book = _thruster_book(conn, ref, 100)
    quote = FairValuePrices(ref).get(ion)
    line = add_order(conn, ref, "Hulk", 3, 1, blueprint_mode="bpo")
    probe = engine.plan_index_run(
        conn, ref, g.snapshot(ref, sell_ladders=book), persist=False
    )
    buy, = [s for s in stages(probe, line, "buy") if s.type_id == ion]
    forced = buy.forced_qty
    assert forced == buy.qty - 100 and forced >= 6
    half = forced // 2
    left = forced - half
    rungs = {store.BUY_VENUE_HUB: {ion: [(1.0, 100), (quote, left), (3 * quote, 10**12)]}}
    snap = g.snapshot(ref, sell_ladders=rungs)
    plan = engine.plan_index_run(conn, ref, snap)
    _open_since(conn)
    row, = [r for r in plan.orders.prebuild["short"] if r["type_id"] == ion]
    # Nothing in build: half of it falls on the dear rung behind.
    assert row["qty"] == forced and row["buy_isk"] > 2 * quote * left

    again = engine.plan_index_run(
        conn, ref,
        dataclasses.replace(
            snap, in_progress={**snap.in_progress, ion: half},
            job_starts={ion: [[STARTED, half]]},
        ),
        replace_index_run_id=plan.index_run_id, cycle_cut=CUT,
    )
    row, = [r for r in again.orders.prebuild["short"] if r["type_id"] == ion]
    assert row["qty"] == left
    # The second rung, whole — none of them at the dear one behind it.
    assert quote * left <= row["buy_isk"] < 2 * quote * left


def test_a_delivered_job_still_counts_toward_its_wave():
    """... while the wave rule goes on counting a delivered final of
    this cycle, as it always did."""
    starts = {7: [[STARTED, 5], [STARTED, 3, 1], [STARTED, 2, 0], [STARTED, 4, 1, 9]]}
    assert engine._installed_this_cycle(starts, CUT) == {7: 10}
    assert engine._jobs_this_cycle(starts, CUT) == {7: [5, 3, 2]}
    assert engine._jobs_this_cycle(starts, CUT, in_flight=True) == {7: [5, 2]}


def _discard(conn, index_run_id) -> None:
    """Discard a run as the route does (web.run_delete)."""
    store.delete_run_purchases(conn, index_run_id)
    conn.execute(
        "DELETE FROM index_run_item_pipeline WHERE index_run_item_id IN "
        "(SELECT index_run_item_id FROM index_run_item WHERE index_run_id = ?)",
        (index_run_id,),
    )
    store.delete_run_order_rows(conn, index_run_id)
    conn.execute("DELETE FROM index_run_item WHERE index_run_id = ?", (index_run_id,))
    conn.execute("DELETE FROM index_run_invention WHERE index_run_id = ?", (index_run_id,))
    conn.execute("DELETE FROM index_run WHERE index_run_id = ?", (index_run_id,))
    store.delete_run_price_set(conn, index_run_id)
    conn.commit()


def test_the_orders_cycle_begins_when_the_run_was_first_planned(conn, ref):
    """Third, fourth and fifth check (2026-12-19/20). The orders' cycle
    begins when the run was FIRST planned. Not at the last Mark executed:
    a run marked executed BEFORE its jobs went in has its sitting after
    it, and those jobs are stock of the next run, not its own. Not at
    the run row's opened_at alone: a Discard deletes the row, and a run
    planned again after the sitting lost its jobs — the first plan of
    the NUMBER is kept apart. And not by what ESI shows of the executed
    run's cycle (the fifth round's rule): one stray, build-ahead or
    cancelled job in those weeks switched the first case off."""
    assert engine._order_cycle_cut(conn, 1) is None            # no plan made yet
    snap, _hulk = g._steady_hulk(conn, ref)
    first = engine.plan_index_run(conn, ref, snap)
    _open_since(conn, "2025-12-01 00:00:00")
    assert engine._order_cycle_cut(conn, 1) == "2025-12-01 00:00:00"   # the first cycle
    execute(conn, first)
    conn.execute("UPDATE index_run SET completed_at = ?", (CUT,))
    conn.commit()
    # Run 1 is executed: with no run open, no job is this cycle's ...
    assert engine._order_cycle_cut(conn, 2) is None
    add_order(conn, ref, "Hulk", 20, 2, blueprint_mode="bpo")
    second = engine.plan_index_run(conn, ref, snap)
    assert second.index_run_id != first.index_run_id
    # ... and with run 2 open, the cycle begins at its first plan.
    conn.execute(
        "UPDATE index_run SET opened_at = '2026-01-02 00:00:00' WHERE index_run_id = ?",
        (second.index_run_id,),
    )
    conn.commit()
    assert engine._order_cycle_cut(conn, 2) == "2026-01-02 00:00:00"
    assert engine._order_cycle_cut(conn, 3) is None   # another run's plan
    # The plan and the schedule's own refresh (↻ Recalculate, an order
    # save) both read it so: a stage that went in after Mark executed
    # but before run 2 was first planned is in flight, and stock of the
    # run all the same; one that went in after it is this sitting's.
    type_id = next(
        t for t, i in second.items.items()
        if i.buildable and t in second.orders.stock_track and snap.on_hand.get(t, 0) > 0
    )
    held = snap.on_hand[type_id]
    late = dataclasses.replace(
        snap, in_progress={**snap.in_progress, type_id: 50},
        job_starts={type_id: [["2026-01-02T12:00:00Z", 50]]},
    )
    early = dataclasses.replace(
        late, job_starts={type_id: [["2026-01-01T12:00:00Z", 50]]}
    )
    assert engine.order_schedule(conn, ref, late, cycle_cut=CUT).stock_track[type_id][0] == held
    replanned = engine.plan_index_run(
        conn, ref, late, replace_index_run_id=second.index_run_id, cycle_cut=CUT
    )
    assert replanned.orders.stock_track[type_id][0] == held
    assert (
        engine.order_schedule(conn, ref, early, cycle_cut=CUT).stock_track[type_id][0]
        == held + 50
    )
    replanned = engine.plan_index_run(
        conn, ref, early, replace_index_run_id=second.index_run_id, cycle_cut=CUT
    )
    assert replanned.orders.stock_track[type_id][0] == held + 50
    # A job on record inside run 1's own cycle — one the user built
    # ahead, a stray one, a cancelled one the durable record keeps —
    # says nothing about when run 1's sitting was: the late sitting is
    # stock of run 2 all the same (fifth check 2026-12-20).
    conn.execute(
        "INSERT INTO industry_job (job_id, type_id, activity_id, start_date, runs, units, "
        "status, seen_at) VALUES (1, 8, 1, '2025-12-15 00:00:00', 2, 2, 'cancelled', "
        "'2025-12-16 00:00:00')"
    )
    conn.commit()
    seen = dataclasses.replace(
        early, job_starts={**early.job_starts, 8: [["2025-12-15T00:00:00Z", 2, 1]]}
    )
    assert engine._order_cycle_cut(conn, 2) == "2026-01-02 00:00:00"
    assert (
        engine.order_schedule(conn, ref, seen, cycle_cut=CUT).stock_track[type_id][0]
        == held + 50
    )
    # A Discard does not move it — the number's first plan is kept apart
    # from the run row — and neither does planning the run again.
    assert store.run_opening(conn, 2) == "2026-01-02 00:00:00"
    _discard(conn, second.index_run_id)
    assert engine._order_cycle_cut(conn, 2) == "2026-01-02 00:00:00"
    third = engine.plan_index_run(conn, ref, early, cycle_cut=CUT)
    assert third.run_number == 2
    assert engine._order_cycle_cut(conn, 2) == "2026-01-02 00:00:00"
    assert third.orders.stock_track[type_id][0] == held + 50
    # ... until the cycle itself is another one: run 1 reopened and
    # executed again later, the number starts afresh.
    _discard(conn, third.index_run_id)
    conn.execute("UPDATE index_run SET completed_at = '2026-02-01 00:00:00'")
    conn.commit()
    assert engine._order_cycle_cut(conn, 2) is None
    fourth = engine.plan_index_run(conn, ref, snap)
    opened = conn.execute(
        "SELECT opened_at FROM index_run WHERE index_run_id = ?", (fourth.index_run_id,)
    ).fetchone()[0]
    assert engine._order_cycle_cut(conn, 2) == opened == store.run_opening(conn, 2)
    # A first plan at or before the last Mark executed (runs stacked by
    # hand) never reaches behind it.
    conn.execute(
        "UPDATE index_run SET opened_at = '2026-01-15 00:00:00' WHERE index_run_id = ?",
        (fourth.index_run_id,),
    )
    conn.commit()
    assert engine._order_cycle_cut(conn, 2) == "2026-02-01 00:00:00"


def test_the_first_plan_of_a_number_is_kept_for_the_runs_that_can_be_planned_again(conn, ref):
    """The record behind it (store.run_opening): written by every plan
    that is persisted — with an order or without — and pruned to the
    numbers a plan can still be made for: the open run's and the newest
    executed run's (it may be reopened)."""
    snap, _hulk = g._steady_hulk(conn, ref)
    plans = []
    for _run in range(3):
        plan = engine.plan_index_run(conn, ref, snap)
        opened = conn.execute(
            "SELECT opened_at FROM index_run WHERE index_run_id = ?", (plan.index_run_id,)
        ).fetchone()[0]
        assert store.run_opening(conn, plan.run_number) == opened
        plans.append(plan)
        execute(conn, plan)
    assert store.run_opening(conn, 1) is None
    assert store.run_opening(conn, 2) is not None
    assert store.run_opening(conn, 3) is not None
    # A re-plan in place keeps the first plan: the earlier of the two.
    fourth = engine.plan_index_run(conn, ref, snap)
    conn.execute(
        "UPDATE index_run SET opened_at = '2030-01-01 00:00:00' WHERE index_run_id = ?",
        (fourth.index_run_id,),
    )
    conn.commit()
    kept = store.run_opening(conn, 4)
    engine.plan_index_run(conn, ref, snap, replace_index_run_id=fourth.index_run_id)
    assert store.run_opening(conn, 4) == kept < "2030-01-01 00:00:00"


def test_a_run_discarded_and_planned_again_after_the_sitting_keeps_its_jobs(
    conn, ref, tmp_path
):
    """Fourth check (2026-12-19): the orders' cycle had been made to
    begin at the open run's first plan. A run discarded and planned
    again AFTER the sitting was first planned after every job of that
    sitting — none was "this cycle's" any more, their output read as
    stock and what they drew as missing, and the stages just installed
    were scheduled and bought a second time (54B on the user's orders).
    Discarded after the sitting or before it, the run that is planned
    again reads the same hangar the same way — whether or not ESI shows
    a job inside the executed run's own cycle (fifth check 2026-12-20:
    with none on record, the fifth round's rule fell back to the new
    row's opened_at and the same 54B came back)."""

    def cycle(c, discard_first: bool, on_record: bool = True):
        c.execute(
            "UPDATE settings SET input_purchase_margin = 0, "
            "compressed_minerals_enabled = 0, compressed_moon_enabled = 0, "
            "compressed_gas_enabled = 0"
        )
        snap, hulk = g._steady_hulk(c, ref)
        # Run 1 is executed, its sitting on record (a job started in its cycle).
        first = engine.plan_index_run(c, ref, snap)
        execute(c, first)
        c.execute(
            "UPDATE index_run SET opened_at = '2025-12-01 00:00:00', completed_at = ?",
            (CUT,),
        )
        c.commit()
        if on_record:
            snap.job_starts = {hulk: [["2025-12-15T00:00:00Z", 8, 1]]}
        line = add_order(c, ref, "Hulk", 12, 3, blueprint_mode="bpo")

        def planned(snapshot, **kwargs):
            return engine.plan_index_run(c, ref, snapshot, cycle_cut=CUT, **kwargs)

        def again(snapshot, opened_at):
            """Discard the open run and plan it again, first planned at
            `opened_at`."""
            open_id = c.execute(
                "SELECT index_run_id FROM index_run ORDER BY index_run_id DESC LIMIT 1"
            ).fetchone()[0]
            _discard(c, open_id)
            plan = planned(snapshot)
            c.execute(
                "UPDATE index_run SET opened_at = ? WHERE index_run_id = ?",
                (opened_at, plan.index_run_id),
            )
            c.commit()
            return planned(snapshot, replace_index_run_id=plan.index_run_id)

        second = planned(snap)
        # (first planned an hour after run 1 was marked executed — before
        # the sitting; the re-plan below puts it on the number's record)
        c.execute(
            "UPDATE index_run SET opened_at = '2026-01-01 01:00:00' WHERE index_run_id = ?",
            (second.index_run_id,),
        )
        c.commit()
        _buy_everything(c, second, snap)
        bought = planned(snap, replace_index_run_id=second.index_run_id)
        if discard_first:
            # (the control) discarded before the sitting: the jobs go in
            # after the new run was first planned
            bought = again(snap, "2026-01-01 03:00:00")
        after, installed = _sit(c, ref, bought, snap)
        assert installed
        open_id = c.execute(
            "SELECT index_run_id FROM index_run ORDER BY index_run_id DESC LIMIT 1"
        ).fetchone()[0]
        final = planned(after, replace_index_run_id=open_id)
        if not discard_first:
            # discarded after the sitting: first planned after its jobs
            final = again(after, "2026-01-01 09:00:00")
        shares = sorted(
            (r["run_number"], r["type_id"], r["role"], r["need_run"], r["qty"])
            for r in store.order_commitments(c) if r["line_id"] == line
        )
        buys = {t: _to_bring(i) for t, i in final.items.items() if i.buildable}
        return shares, buys, final.orders.prebuild["short"]

    other = g.fresh_conn(tmp_path / "other.sqlite")
    try:
        control = cycle(other, discard_first=True)
    finally:
        other.close()
    assert cycle(conn, discard_first=False) == control
    # ... and with run 1 marked executed before any job of its own went
    # in (ESI shows none inside its cycle).
    third = g.fresh_conn(tmp_path / "third.sqlite")
    try:
        assert cycle(third, discard_first=False, on_record=False) == control
    finally:
        third.close()


def test_delivered_order_hulls_leave_the_pipelines_jobs_their_draw(conn, ref, monkeypatch):
    """Fourth check (2026-12-19): the hulls credited to a due line come
    out of the wave's count, delivered jobs included; the jobs the
    schedule sets aside are only the ones in flight. Skipping the whole
    credit among those, a line whose hull jobs were already DELIVERED
    made the plan skip the PIPELINE's in-flight jobs of the same hull —
    what they drew was never added back, and the hangar "as the cycle
    found it" read short of their components."""
    _packed_by_copies(conn)
    g.add_pipeline(conn, ref, "Hulk", 8, runs_per_bpc=10)
    std_me = _std_me(conn, ref, "Hulk")
    order_job = _job_draw(conn, ref, "Hulk", 1, 0)
    pipeline_job = _job_draw(conn, ref, "Hulk", 8, std_me)
    hangar = {
        material_id: 3 * order_job[material_id] + pipeline_job[material_id]
        for material_id in order_job
        if ref.blueprint_for_product(material_id) is not None
    }
    add_order(
        conn, ref, "Hulk", 3, 1, blueprint_mode="bpc", runs_per_bpc=1,
        bpc_cost_isk=1.0, me=0, te=0,
    )
    hulk = ref.type_id("Hulk")
    snap = g.snapshot(ref, on_hand=dict(hangar))
    plan = engine.plan_index_run(conn, ref, snap)
    _open_since(conn)
    assert {t: plan.orders.stock_track[t][0] for t in hangar} == hangar

    # The order's three hulls were built early and are delivered; the
    # pipeline's eight go in at the sitting. Every component is used.
    after = g.snapshot(
        ref, on_hand={**{t: 0 for t in hangar}, hulk: 3}, in_progress={hulk: 8},
    )
    after.job_starts = {hulk: [[STARTED, 1, 1]] * 3 + [[STARTED, 8]]}
    # (the stock the schedule reads, as it reads it: the mark kept on
    # the run is the HIGHEST it has stood, which an under-read hides)
    seen = {}
    real = engine._standard_draw

    def spy(conn_, ref_, merged, window, stock_of=None, ships=None):
        seen["stock_of"] = stock_of
        return real(conn_, ref_, merged, window, stock_of, ships)

    monkeypatch.setattr(engine, "_standard_draw", spy)
    again = engine.plan_index_run(
        conn, ref, after, replace_index_run_id=plan.index_run_id, cycle_cut=CUT
    )
    assert again.items[hulk].installed_qty == 11
    assert {t: seen["stock_of"](t, 0) for t in hangar} == hangar


def test_recalculate_after_the_sitting_writes_what_the_plan_wrote(conn, ref):
    """Third check (2026-12-19): ↻ Recalculate and every order save go
    through engine.order_schedule, not the plan. It reads the hangar as
    the cycle found it as well — or the stages just installed came back
    on the forward ledger and the build-ahead list at the first save."""
    conn.execute(
        "UPDATE settings SET input_purchase_margin = 0, "
        "compressed_minerals_enabled = 0, compressed_moon_enabled = 0, "
        "compressed_gas_enabled = 0"
    )
    snap, _hulk = g._steady_hulk(conn, ref)
    line = add_order(conn, ref, "Hulk", 12, 2, blueprint_mode="bpo")
    plan = engine.plan_index_run(conn, ref, snap)
    _open_since(conn)
    _buy_everything(conn, plan, snap)
    bought = engine.plan_index_run(
        conn, ref, snap, replace_index_run_id=plan.index_run_id, cycle_cut=CUT
    )
    forward = _forward(conn, line)
    after, installed = _sit(conn, ref, bought, snap)
    assert installed
    schedule = engine.refresh_order_schedule(conn, ref, after, cycle_cut=CUT)
    assert _forward(conn, line) == forward
    assert schedule.prebuild["short"] == bought.orders.prebuild["short"]


def test_a_for_sale_hold_takes_no_older_credit_off_the_stock():
    """Third and fifth check (2026-12-19/20): of a composite's alchemy
    credit, the part a formula started this cycle accounts for and the
    row still counts. The OPEN run's hold has hidden its units already;
    an older hold hides none of it, wherever its hide was taken from."""
    # 100 unrefined on hand and in flight, 40 of them this cycle's;
    # 10 composite a unit at 55%: 550 credit in all, 220 this cycle's.
    assert engine._cycle_gross(100, 40, 10, 0.55) == 220
    assert engine._cycle_credit(100, 40, 10, 0.55, credited=550, hidden=0) == 220
    # The open run's hold hid this cycle's 220 ...
    assert engine._cycle_credit(100, 40, 10, 0.55, credited=550, hidden=220) == 0
    # ... or part of them.
    assert engine._cycle_credit(100, 40, 10, 0.55, credited=550, hidden=100) == 120
    # (a hold that reaches further than this cycle's units)
    assert engine._cycle_credit(100, 40, 10, 0.55, credited=550, hidden=400) == 0
    # Never more than the row was credited.
    assert engine._cycle_credit(100, 100, 10, 0.55, credited=90, hidden=0) == 90
    assert engine._cycle_credit(100, 100, 10, 0.55, credited=0, hidden=0) == 0


def _formula_world(conn, ref):
    """A Hulk line with alchemy on, an order three runs out and the run
    planned: (snapshot, plan, a route whose composite the order takes,
    replan)."""
    conn.execute(
        "UPDATE settings SET alchemy_enabled = 1, alchemy_reprocess_yield = 0.55, "
        "input_purchase_margin = 0"
    )
    snap, _hulk = g._steady_hulk(conn, ref)
    line = add_order(conn, ref, "Hulk", 12, 3, blueprint_mode="bpo")
    base = engine.plan_index_run(conn, ref, snap)
    _open_since(conn)
    taken = {s.type_id for s in stages(base, line) if s.role in ("stock", "buy")}
    route = next(r for r in ref.alchemy_routes().values() if r.composite_id in taken)

    def replan(snapshot):
        return engine.plan_index_run(
            conn, ref, snapshot, replace_index_run_id=base.index_run_id, cycle_cut=CUT
        )

    return snap, base, route, replan


def _formula_in_flight(conn, ref, snap, route, runs: int):
    """`runs` runs of the route's alchemy formula installed as one job
    this cycle: what it draws leaves the hangar, its unrefined output is
    in flight and ESI shows the job. (the snapshot, {material: units
    drawn}, the units in flight)"""
    formula = route.formula
    probe = engine.PlanItem(
        type_id=route.unrefined_id, name="formula", item_class="reactions", depth=0,
        blueprint_id=formula.blueprint_id, activity_id=REACTION,
        portion_size=formula.portion_size,
    )
    drawn = engine._draw_calculator(conn, ref)(probe, runs, 1)
    units = runs * formula.portion_size
    after = dataclasses.replace(
        snap,
        on_hand={
            **snap.on_hand,
            **{t: max(0, snap.on_hand.get(t, 0) - qty) for t, qty in drawn.items()},
        },
        in_progress={route.unrefined_id: units},
        job_starts={route.unrefined_id: [[STARTED, units]]},
    )
    return after, drawn, units


def _stock_spy(monkeypatch) -> dict:
    """The stock the orders' schedule reads, as it reads it
    (_order_plan's stock_of, through _standard_draw)."""
    seen = {}
    real = engine._standard_draw

    def spy(conn_, ref_, merged, window, stock_of=None, ships=None):
        seen["stock_of"] = stock_of
        return real(conn_, ref_, merged, window, stock_of, ships)

    monkeypatch.setattr(engine, "_standard_draw", spy)
    return seen


def test_an_older_for_sale_pile_hides_none_of_this_cycles_formulas(conn, ref, monkeypatch):
    """Fifth check (2026-12-20). A live hold's hide comes out of the
    unrefined pool first (engine._apply_targets). Once an OLDER run's
    for-sale pile is delivered and reprocessed it sits in the hangar as
    the composite, the pool is this cycle's chain formulas alone, and
    the hide lands on THEIR credit. What was left of the credit was all
    the orders' schedule set aside as this cycle's output — so the
    formulas in flight read as stock, by the size of the pile (316,703
    Promethium Mercurite on the user's data). The open run's own hold
    is another matter: its formulas are in the pool, and what it hides
    is off the row already."""
    snap, _base, route, replan = _formula_world(conn, ref)
    seen = _stock_spy(monkeypatch)
    composite, units = route.composite_id, 2000
    credit = engine._floor(units * route.composite_qty * 0.55)
    held, pile, sale = 5000, credit // 4, credit // 5
    assert 0 < sale < pile < credit

    def bite(older: int, open_: int, delivered: int = 0):
        # (`older`: an executed run's pile; `open_`: the open run's
        # for-sale formulas in flight; `delivered`: the open run's own
        # pile, its formula delivered before the run is executed)
        monkeypatch.setattr(
            holds, "bites",
            lambda *_a, **_k: {
                composite: holds.Bite(
                    remaining=older + open_ + delivered, listed=0,
                    unrefined_type_id=route.unrefined_id,
                    composite_qty=route.composite_qty, open_in_flight=open_,
                )
            } if older + open_ + delivered else {},
        )

    def read(hangar: int, in_flight: bool = True):
        snapshot = dataclasses.replace(
            snap, on_hand={**snap.on_hand, composite: hangar},
            in_progress={route.unrefined_id: units} if in_flight else {},
            job_starts={route.unrefined_id: [[STARTED, units]]} if in_flight else {},
        )
        plan = replan(snapshot)
        row = plan.items[composite]
        counted = row.on_hand_qty + row.in_progress_qty
        found = seen["stock_of"](composite, counted)
        # ↻ Recalculate and every order save read the same stock
        # (engine.order_schedule), with the same holds.
        seen.clear()
        engine.order_schedule(conn, ref, snapshot, cycle_cut=CUT)
        assert seen["stock_of"](composite, counted) == found
        return row, found

    # No hold: the chain's own units, none of the formula's output.
    bite(0, 0)
    assert read(held, in_flight=False)[1] == held
    row, found = read(held)
    assert row.alchemy_credit_qty == credit and found == held
    # An older pile in the hangar: its hide lands on this cycle's credit.
    bite(pile, 0)
    row, found = read(held + pile)
    assert (row.held_from_credit_qty, row.on_hand_qty) == (pile, held + pile)
    assert found == held
    # The open run's hold: this cycle's for-sale formulas, hidden already.
    bite(0, sale)
    row, found = read(held)
    assert row.held_from_credit_qty == sale and found == held
    # Both at once.
    bite(pile, sale)
    row, found = read(held + pile)
    assert row.held_from_credit_qty == pile + sale and found == held
    # The open run's OWN pile — its for-sale formula delivered and
    # reprocessed before the run is executed — is a pile like the older
    # one: no formula of this cycle any more (sixth check 2026-12-20:
    # still taken for one, its hide came off the chain formulas in
    # flight and the orders read that much stock too many).
    bite(0, 0, delivered=pile)
    row, found = read(held + pile)
    assert row.held_from_credit_qty == pile and found == held


def test_an_alchemy_formula_in_flight_gives_back_what_it_drew(conn, ref, monkeypatch):
    """Fifth check (2026-12-20): an alchemy formula's row is added after
    the pass the orders are scheduled against, so its jobs had no row to
    work their draw out from — the output was set aside as this cycle's,
    what the jobs drew (fuel blocks) was not added back, and after every
    sitting with a formula in it the orders read those inputs low."""
    snap, base, route, replan = _formula_world(conn, ref)
    seen = _stock_spy(monkeypatch)
    sitting, drawn, _units = _formula_in_flight(conn, ref, snap, route, 20)
    fed = sorted(
        t for t in drawn
        if t in base.orders.stock_track and snap.on_hand.get(t, 0) >= drawn[t]
    )
    assert fed, "the orders' chains build an input of the formula"

    def read(snapshot):
        plan = replan(snapshot)
        return {
            t: seen["stock_of"](t, plan.items[t].on_hand_qty + plan.items[t].in_progress_qty)
            for t in fed
        }

    before = read(snap)
    assert read(sitting) == before


def test_a_pool_cut_stamps_the_jobs_that_are_left():
    """Third check (2026-12-19): two order jobs of 3 beside standard
    jobs of 1 are 'mixed'. Cut by the pool down to the order's two, the
    row kept that stamp — and the page said 'jobs of different
    lengths' of two jobs of 3."""
    row = _hull_row(
        order_groups=((6, 2, 0),), order_group_runs=6, runs_allocated=14,
        jobs_allocated=10, install_runs=8, install_jobs=4, install_per_job=0,
    )
    assert engine._grouped_per_job(row, 8, 14, 10) == 0   # 3, 3, 1 and 1
    engine._cut_group_job(row)                            # 3, 3 and a last of 1
    assert (row.install_runs, row.install_jobs, row.install_per_job) == (7, 3, 3)
    engine._cut_group_job(row)
    assert (row.install_runs, row.install_jobs, row.install_per_job) == (6, 2, 3)
    engine._cut_group_job(row)
    assert (row.install_runs, row.install_jobs, row.install_per_job) == (3, 1, 3)


def test_the_hull_job_size_of_a_line_reaches_its_row(conn, ref):
    """The most runs one hull job of a line holds (its Runs / BPC) rides
    from the schedule to the row, so the rest of a partly started line
    is packed as the schedule packs it."""
    _packed_by_copies(conn)
    line = add_order(
        conn, ref, "Hulk", 10, 1, blueprint_mode="bpc", runs_per_bpc=6,
        bpc_cost_isk=1.0, me=0, te=0,
    )
    hulk = ref.type_id("Hulk")
    plan = engine.plan_index_run(conn, ref, g.snapshot(ref), persist=False)
    assert plan.orders.hull_job_runs[line] == 6
    assert plan.items[hulk].order_groups == ((10, 2, 0),)
    assert plan.items[hulk].order_group_limits == (6,)
    snap = g.snapshot(ref)
    snap.in_progress[hulk] = 4
    snap.job_starts = {hulk: [[STARTED, 4]]}
    started = engine.plan_index_run(conn, ref, snap, persist=False, cycle_cut=CUT)
    assert started.items[hulk].order_groups == ((6, 1, 0),)


def test_the_saved_sets_time_reaches_the_schedule(seeded_client, ref, monkeypatch):
    """Third check (2026-12-19): the build-ahead list's cost to buy
    depends on WHEN the prices it is decided at were saved
    (Snapshot.priced_at). Both routes that load a run's saved set —
    ▶ Update stock and the schedule's own refresh — hand it over."""
    run_id = _plan(seeded_client)
    _add(seeded_client, ref, "Covetor", 2, target=1)
    c = _state()
    priced_at = c.execute(
        "SELECT priced_at FROM index_run_price_set WHERE index_run_id = ?", (run_id,)
    ).fetchone()[0]
    c.close()
    seen = []
    real = engine.with_price_inputs

    def spy(snapshot, saved, priced_at=None):
        if snapshot.prices:  # (not the page's "is this set readable" probe)
            seen.append(priced_at)
        return real(snapshot, saved, priced_at=priced_at)

    monkeypatch.setattr(engine, "with_price_inputs", spy)
    assert _plan(seeded_client, mode="stock") == run_id
    assert seeded_client.post("/orders/recalculate").status_code == 302
    assert seen and set(seen) == {priced_at}
    snap = engine.Snapshot(on_hand={}, in_progress={}, slots_available={}, prices={})
    assert snap.priced_at is None
    decision, _gaps = real(snap, {"v": 1}, priced_at="2026-06-01 00:00:00")
    assert decision.priced_at == "2026-06-01 00:00:00"


# --- fifth round (2026-12-19): what the fourth check found -------------------------


def test_a_bought_hull_beside_an_order_keeps_its_over_buy_in_purchased(
    seeded_client, ref, monkeypatch
):
    """Fourth check (2026-12-19): T1 hulls are blacklisted — the Hulk
    line BUYS its Covetors — and an order builds two more. The row is
    buildable only for the order's hulls (order_std_bought): what the
    pipelines buy on it IS costed, and what is bought past the cycle's
    need is ordinary over-buying — in Purchased, "stock for the next
    cycle". It was labelled as an uncosted purchase on a built row and
    taken out of the total."""
    c = _state()
    store.set_blacklist_categories(c, store.blacklist_categories(c) | {"t1_hulls"})
    c.commit()
    seen = {}
    real = web._buy_tab_context

    def spy(*args, **kwargs):
        seen.update(real(*args, **kwargs))
        return seen

    monkeypatch.setattr(web, "_buy_tab_context", spy)
    run_id = _plan(seeded_client)
    _add(seeded_client, ref, "Covetor", 2, target=1)
    assert _plan(seeded_client, mode="stock") == run_id
    covetor = ref.type_id("Covetor")
    item = c.execute(
        "SELECT * FROM index_run_item WHERE index_run_id = ? AND type_id = ?",
        (run_id, covetor),
    ).fetchone()
    assert item["order_std_bought"] == 1 and item["recommended_buy_qty"] > 0
    assert seeded_client.get(f"/runs/{run_id}?view=buy").status_code == 200
    basis = costing.purchase_basis(
        next(r["item"] for grp in seen["buy_groups"] for r in grp["rows"]
             if r["type_id"] == covetor)
    )
    store.add_purchase(
        c, run_id, covetor, store.BUY_VENUE_HUB, basis + 5, item["price_snapshot"]
    )
    c.commit()
    c.close()
    page = _text(seeded_client.get(f"/runs/{run_id}?view=buy"))
    row, = [
        r for grp in seen["buy_groups"] for r in grp["rows"] if r["type_id"] == covetor
    ]
    assert row["built"] and row["priced"]
    assert (row["uncosted"], row["over_bought"]) == (0, 5)
    assert seen["buy_summary"]["purchased_total"] == pytest.approx(row["cell"].bought_landed)
    assert "5 beyond what the cycle consumes" in page
    assert "recorded, not costed, and not in the Purchased total" not in page
    # Required is the pipelines' need plus the order's hulls — read as a
    # built row's it was the order's two alone, and the pipelines' 79
    # hulls left Required and Required ISK (fifth check 2026-12-20) —
    # and the row says whose purchase it is.
    assert row["std_bought"] and row["order_units"] == 2
    assert row["required"] == item["target_stock_qty"] + 2 > 2
    assert row["built_share"] == 2
    assert row["required_isk"] == pytest.approx(
        (row["ladder_unit"] or 0.0) * (row["required"] - 2)
    )
    assert "the pipelines buy this item and a special order builds its own hulls" in page
    assert "prices the pipelines' units" in page
    assert "a special order buys part of it" not in page
    assert "plus the 2 a special order builds on this row" in page


def test_the_build_ahead_tile_needs_an_open_order(seeded_client, ref):
    """Third check (2026-12-19): the "To have ready" tile linked to a
    section the page draws only with an open order. An order marked
    delivered while the open run still carries it keeps its schedule —
    and its build-ahead list — on record until the run is executed; with
    no order open the page shows no tile for it."""
    run_id = _plan(seeded_client)
    order = _open(seeded_client, name="Tight", target=1)
    _add(seeded_client, ref, "Hulk", 3, order_id=order)
    assert _plan(seeded_client, mode="stock") == run_id
    page = _text(seeded_client.get("/orders"))
    assert _prebuild(page) is not None and "see below" in page
    resp = seeded_client.post(
        f"/orders/{order}", data={"name": "Tight", "target": "1", "status": "delivered"}
    )
    assert resp.status_code == 302
    c = _state()
    assert store.order_prebuild(c) is not None  # the run still carries the order
    c.close()
    page = _text(seeded_client.get("/orders"))
    assert "see below" not in page
