"""Review 2026-12-05, the engine and hold findings: the saturating split's
skipped cheap rungs as purchase fallback, the ulp guard on every
unrefined -> composite conversion, the unpriced-input test on the alchemy
savings candidates, and the opt-in 'no open run' guard on a new run's
INSERT.

Same fixture pattern as test_alchemy / test_market_split: real reference
data, temp state DB, FairValuePrices.
"""

import copy
import math
import sqlite3
import threading
from datetime import timedelta
from fractions import Fraction

import pytest

from magoo import config, engine, holds, store

from test_alchemy import (  # noqa: F401 — conn is the fixture
    add_pipeline,
    alchemy_items,
    conn,
    enable_alchemy,
    reaction_candidates,
    snapshot,
)
from test_alchemy_hold import (
    _a_route,
    _hold_of,
    reaction_job,
    seed_hold,
    seed_run,
)
from test_market_split import HUB, _snapshot

# 55% less a 5% reprocessing tax folded in, as PROJECT.md tells the user
# to enter it: a yield whose products land an ulp below exact integers.
TAXED_YIELD = 0.5225


def _exact(units: int, base_qty: int, yield_: float = TAXED_YIELD) -> int:
    """floor(units x base x yield) in exact decimal arithmetic."""
    return math.floor(units * base_qty * Fraction(str(yield_)))


def _ulp_low_units(base_qty: int, yield_: float = TAXED_YIELD) -> int:
    """The first unrefined quantity whose float product floors one short
    of the exact figure — the case the guard exists for."""
    for n in range(1, 200_000):
        if math.floor(n * base_qty * yield_) != _exact(n, base_qty, yield_):
            return n
    raise AssertionError(f"no ulp-low product for base {base_qty}")


# --- #0: the saturating clamp's skipped cheap rungs are a fallback ------------

def _alloy_row(conn, ref):
    add_pipeline(conn, ref, "Hulk", 8)
    conn.execute(
        "UPDATE settings SET freight_in_isk_per_m3 = 0, "
        "structure_freight_in_isk_per_m3 = 0, alchemy_enabled = 0"
    )
    conn.commit()
    alloy = ref.type_id("Crystallite Alloy")
    base = engine.plan_index_run(conn, ref, _snapshot(ref), persist=False)
    item = base.items[alloy]
    assert item.recommended_action == "build" and item.jobs_allocated > 0
    return alloy, item


def _split(conn, ref, item, alloy, units, ladder):
    """_market_split on a copy of the row needing `units`, denied every
    job; (row, the units the plan then buys)."""
    row = copy.copy(item)
    row.total_runs_needed = units // row.portion_size
    row.jobs_needed_unconstrained = -(-row.total_runs_needed // row.max_runs_per_job)
    row.jobs_allocated = 0
    row.market_buy_qty = 0
    row.market_fallback_qty = None
    row.alchemy_output_qty = row.alchemy_buy_qty = 0
    snap = _snapshot(ref, {HUB: {alloy: ladder}})
    ladders = engine._LadderLookup(snap, store.get_settings(conn), ref)
    engine._market_split(ref, row, ladders)
    return row, row.market_buy_qty + engine._fallback_buy_of(ref, set(), row)


def test_a_saturating_row_denied_its_job_buys_the_cheap_rungs_the_clamp_skipped(conn, ref):
    """Crystallite Alloy's whole-window job overshoots a small need, so
    the split buys none of a cheap book — but those rungs are still on the
    market: a row that then loses its job buys them instead of going unmet
    beside them. The MILP weight is untouched: None with no dearer rung
    (never the skipped rungs' non-positive figure)."""
    alloy, item = _alloy_row(conn, ref)
    chain = item.unit_chain_cost
    per_job = item.max_runs_per_job * item.portion_size
    assert per_job > 1000

    # The clamp declines the whole cheap book; nothing dearer exists.
    row, bought = _split(conn, ref, item, alloy, 1000, [(chain * 0.9, 900)])
    assert row.market_buy_qty == 0
    assert row.market_fallback_qty == 900
    assert row.build_savings_per_unit is None
    assert bought == 900

    # A partial clamp beside a deep dearer book: every walked rung the
    # split did not buy is fallback, and the weight is the dearer rungs'.
    units = 2 * per_job + 1000
    cheap = units - 100
    row, bought = _split(
        conn, ref, item, alloy, units, [(chain * 0.9, cheap), (chain * 1.5, 10**6)]
    )
    assert 0 < row.market_buy_qty < cheap
    assert row.market_fallback_qty == 100 + (cheap - row.market_buy_qty)
    assert row.build_savings_per_unit == pytest.approx(chain * 0.5)
    assert bought == units


def test_a_non_saturating_split_keeps_the_dearer_rungs_as_its_only_fallback(conn, ref):
    """Where every cheaper rung IS bought nothing was skipped: the
    fallback stays the dearer rungs alone."""
    add_pipeline(conn, ref, "Hulk", 8)
    conn.execute(
        "UPDATE settings SET freight_in_isk_per_m3 = 0, structure_freight_in_isk_per_m3 = 0"
    )
    conn.commit()
    thruster = ref.type_id("Ion Thruster")
    base = engine.plan_index_run(conn, ref, _snapshot(ref), persist=False)
    item = base.items[thruster]
    units, chain = item.total_runs_needed * item.portion_size, item.unit_chain_cost
    cheap, dear = units // 2, 7
    ladders = {HUB: {thruster: [(chain * 0.9, cheap), (chain * 1.5, dear)]}}
    plan = engine.plan_index_run(conn, ref, _snapshot(ref, ladders), persist=False)
    row = plan.items[thruster]
    assert (row.market_buy_qty, row.market_fallback_qty) == (cheap, dear)


# --- #1: one ulp guard on every unrefined -> composite conversion -------------

def test_floor_guard_is_what_the_conversions_need():
    """The reviewed example: 100 x 36 x 0.5225 is 1881 exactly and
    1880.99... in binary floats."""
    assert math.floor(100 * 36 * TAXED_YIELD) == 1880
    assert engine._floor(100 * 36 * TAXED_YIELD) == 1881
    assert holds._composite_units(100, 36, TAXED_YIELD) == 1881


def test_unrefined_stock_credit_survives_an_ulp_low_yield_product(conn, ref):
    add_pipeline(conn, ref, "Hulk", 8)
    baseline = engine.plan_index_run(conn, ref, snapshot(ref), persist=False)
    target = reaction_candidates(ref, baseline)[0]
    route = ref.alchemy_routes()[target.type_id]
    enable_alchemy(conn, yield_=TAXED_YIELD)
    units = _ulp_low_units(route.composite_qty)

    snap = snapshot(ref)
    snap.on_hand[route.unrefined_id] = units
    plan = engine.plan_index_run(conn, ref, snap, persist=False)
    composite = plan.items[route.composite_id]
    assert composite.alchemy_credit_qty == _exact(units, route.composite_qty)
    assert composite.alchemy_credit_qty == math.floor(
        units * route.composite_qty * TAXED_YIELD
    ) + 1


def test_the_hold_converts_its_for_sale_pile_with_the_same_guard(conn, ref):
    """holds._derive's for-sale and delivered figures floor like the
    plan's credit, so the hide never sits one unit under the credit."""
    route = _a_route(ref)
    units = _ulp_low_units(route.composite_qty)
    opened = store._utc_datetime("2026-11-01 00:00:00")
    run_id = seed_run(conn, 1, opened)
    seed_hold(conn, run_id, route.composite_id, yield_=TAXED_YIELD)
    settings = store.get_settings(conn)
    start = opened + timedelta(seconds=1)
    end = start + timedelta(hours=720)
    store.save_industry_jobs(
        conn,
        [reaction_job(90000, route.unrefined_id, start, units, "delivered",
                      end_date=end, completed_date=end)],
        pulled_at=end + timedelta(seconds=1),
    )
    hold = _hold_of(conn, ref, settings, run_id, route.composite_id)
    expected = _exact(units, route.composite_qty)
    assert hold.for_sale_unrefined == hold.delivered_units == units
    assert hold.for_sale_qty == expected
    assert hold.delivered_qty == expected


# --- #2: a savings candidate with an unpriced bought input is no route --------

def test_no_savings_alchemy_on_a_route_whose_own_goo_has_no_price(conn, ref):
    """The route-only goo (drawn by no direct formula in the chain) with
    no quote was costed at 0: the route 'beat' a fully priced direct
    build, displaced its jobs, and asked for jobs whose main input the
    plan could not price. Now such a route stamps no comparison and gets
    no jobs; priced, the comparison is back."""
    add_pipeline(conn, ref, "Hulk", 8)
    enable_alchemy(conn)
    base = engine.plan_index_run(conn, ref, snapshot(ref), persist=False)
    routes = ref.alchemy_routes()
    cands = reaction_candidates(ref, base)
    assert cands
    rare, route_only = {}, {}
    for item in cands:
        route = routes[item.type_id]
        direct = {m for m, _q in ref.materials(item.blueprint_id, item.activity_id)}
        alch = {
            m for m, _q in ref.materials(route.formula.blueprint_id, route.formula.activity_id)
        }
        rare.update({m: 1000.0 for m in direct - alch})
        route_only.update({m: 1000.0 for m in alch - direct})
    route_only = {m: p for m, p in route_only.items() if m not in rare}
    assert route_only

    priced = engine.plan_index_run(
        conn, ref, snapshot(ref, overrides={**rare, **route_only}), persist=False
    )
    assert not alchemy_items(priced)
    assert any(priced.items[c.type_id].alchemy_unit_cost is not None for c in cands)

    unpriced = engine.plan_index_run(
        conn, ref, snapshot(ref, overrides={**rare, **{m: None for m in route_only}}),
        persist=False,
    )
    assert not alchemy_items(unpriced)
    blind = 0
    for c in cands:
        route = routes[c.type_id]
        inputs = {
            m for m, _q in ref.materials(route.formula.blueprint_id, route.formula.activity_id)
        }
        row = unpriced.items[c.type_id]
        # Unpriced and not a row the chain builds (a fuel block is exempt).
        bought_blind = [
            m for m in inputs & set(route_only)
            if not (
                m in unpriced.items and unpriced.items[m].buildable
                and unpriced.items[m].recommended_action != "buy"
            )
        ]
        if bought_blind:
            blind += 1
            assert row.alchemy_unit_cost is None and row.alchemy_output_qty == 0
            # The direct jobs the fictitious saving displaced are kept.
            assert row.jobs_allocated == priced.items[c.type_id].jobs_allocated > 0
    assert blind


def test_route_has_unpriced_buy_exempts_an_input_the_chain_builds(conn, ref):
    """The shared test: an unpriced input is a blocker unless the plan
    BUILDS it (a fuel block with a build row)."""
    add_pipeline(conn, ref, "Hulk", 8)
    plan = engine.plan_index_run(conn, ref, snapshot(ref), persist=False)
    route = ref.alchemy_routes()[reaction_candidates(ref, plan)[0].type_id]
    inputs = [
        m for m, _q in ref.materials(route.formula.blueprint_id, route.formula.activity_id)
    ]
    assert not engine._route_has_unpriced_buy(ref, plan.items, route, lambda m: 10.0)
    assert engine._route_has_unpriced_buy(ref, {}, route, lambda m: None)
    built = [
        m for m in inputs
        if m in plan.items and plan.items[m].buildable
        and plan.items[m].recommended_action != "buy"
    ]
    assert built  # the fuel block
    only_built_unpriced = lambda m: None if m in built else 10.0  # noqa: E731
    assert not engine._route_has_unpriced_buy(ref, plan.items, route, only_built_unpriced)
    assert engine._route_has_unpriced_buy(ref, {}, route, only_built_unpriced)


# --- #3: a new run is refused while one is open (opt-in) ----------------------

def _runs(c):
    return [
        tuple(r) for r in c.execute(
            "SELECT run_number, status FROM index_run ORDER BY index_run_id"
        )
    ]


def test_a_new_run_is_refused_inside_the_insert_while_one_is_open(conn, ref, tmp_path):
    """Two /run requests that both read 'no open run' before ~1.6 s of
    planning each inserted a run. With require_no_open_run the INSERT
    itself tests it: the second writer — here a second connection that
    never looked — inserts nothing, raises, and leaves no half-written
    run behind."""
    add_pipeline(conn, ref, "Hulk", 8)
    first = engine.plan_index_run(conn, ref, snapshot(ref), require_no_open_run=True)
    assert (first.run_number, _runs(conn)) == (1, [(1, "planned")])
    items = conn.execute("SELECT COUNT(*) FROM index_run_item").fetchone()[0]
    assert items > 0

    other = sqlite3.connect(tmp_path / "state.sqlite")
    other.row_factory = sqlite3.Row
    other.execute("PRAGMA foreign_keys = ON")
    try:
        with pytest.raises(ValueError, match="a run was planned meanwhile"):
            engine.plan_index_run(other, ref, snapshot(ref), require_no_open_run=True)
        assert not other.in_transaction
        assert _runs(other) == [(1, "planned")]
        assert other.execute("SELECT COUNT(*) FROM index_run_item").fetchone()[0] == items
    finally:
        other.close()

    # Executed: the next cycle's run is created, numbered on.
    conn.execute(
        "UPDATE index_run SET status = 'complete', completed_at = datetime('now')"
    )
    conn.commit()
    second = engine.plan_index_run(conn, ref, snapshot(ref), require_no_open_run=True)
    assert second.run_number == 2
    assert _runs(conn) == [(1, "complete"), (2, "planned")]


def test_two_new_run_plans_at_once_leave_exactly_one_run(conn, tmp_path):
    """The race itself, in the production journal mode (store.connect:
    WAL + a busy timeout): two connections that both found no open run
    plan at the same time. Whichever INSERT lands second waits for the
    first writer's commit, then tests the table as it is NOW — one run,
    one refusal, whatever the interleaving."""
    from magoo.refdata import Refdata

    def connect():
        c = sqlite3.connect(tmp_path / "state.sqlite", timeout=60.0)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA foreign_keys = ON")
        c.execute("PRAGMA busy_timeout = 60000")
        return c

    conn.execute("PRAGMA journal_mode = WAL")
    start = threading.Barrier(2)
    outcomes: list = []

    def press():
        c = r = None
        try:
            # Each thread its own state and reference connections, as
            # each request has (sqlite3 connections are per thread).
            c = connect()
            r = Refdata(
                sqlite3.connect(f"file:{config.DB_PATH.as_posix()}?mode=ro", uri=True)
            )
            r.conn.row_factory = sqlite3.Row
            assert c.execute("SELECT COUNT(*) FROM index_run").fetchone()[0] == 0
            start.wait(timeout=120)
            try:
                plan = engine.plan_index_run(c, r, snapshot(r), require_no_open_run=True)
                outcomes.append(("planned", plan.run_number))
            except ValueError as exc:
                outcomes.append(("refused", str(exc)))
        except BaseException as exc:  # noqa: BLE001 — surfaced by the assert
            outcomes.append(("error", repr(exc)))
        finally:
            for closing in (r, c):
                if closing is not None:
                    closing.close()

    setup = Refdata(
        sqlite3.connect(f"file:{config.DB_PATH.as_posix()}?mode=ro", uri=True)
    )
    setup.conn.row_factory = sqlite3.Row
    try:
        add_pipeline(conn, setup, "Hulk", 8)
    finally:
        setup.close()
    threads = [threading.Thread(target=press) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=300)
    assert not any(t.is_alive() for t in threads)
    assert sorted(outcomes) == [
        ("planned", 1), ("refused", "a run was planned meanwhile"),
    ]
    assert _runs(conn) == [(1, "planned")]
    assert conn.execute(
        "SELECT COUNT(DISTINCT index_run_id) FROM index_run_item"
    ).fetchone()[0] == 1


def test_stacking_planned_runs_stays_the_engine_default(conn, ref):
    """The guard is opt-in: without it plan_index_run stacks planned runs
    as it always has, with the run number still assigned in the INSERT."""
    add_pipeline(conn, ref, "Hulk", 8)
    a = engine.plan_index_run(conn, ref, snapshot(ref))
    b = engine.plan_index_run(conn, ref, snapshot(ref))
    assert (a.run_number, b.run_number) == (1, 2)
    assert _runs(conn) == [(1, "planned"), (2, "planned")]
    # An open run that is not the newest does not block (a superseded
    # legacy plan under an executed newest run).
    conn.execute(
        "UPDATE index_run SET status = 'complete', completed_at = datetime('now') "
        "WHERE run_number = 2"
    )
    conn.commit()
    c = engine.plan_index_run(conn, ref, snapshot(ref), require_no_open_run=True)
    assert c.run_number == 3
