"""The user's rulings of 2026-12-20 on the special orders' open questions,
pinned.

Nine questions were put to the user after the review's fixes; these are
the ones that changed the code. Real reference data, a temp state
database per test, fair-value prices — the engine tests' fixtures.
"""

import json
import re
from types import SimpleNamespace

import pytest

import golden_plans as g
import test_orders as sched
from conftest import FairValuePrices
from magoo import config, costing, engine, orders, store, web
from test_costing import add_pipeline, plan_completed_run
from test_special_orders_costing import cost_of, snapshot as order_snapshot
from test_special_orders_engine import _window, add_order, carry, execute, stages
from test_special_orders_fixes import _buy_the_list, _steady_order, _thruster_book
from test_special_orders_review import _early_zealots, created, jobs
from test_special_orders_web import _add, _line, _plan, _state, _text

MFG = config.ACTIVITY_MANUFACTURING


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    c = g.fresh_conn(tmp_path / "state.sqlite")
    yield c
    c.close()


COPIES = dict(blueprint_mode="bpc", runs_per_bpc=1, bpc_cost_isk=1.0, me=0, te=0)


def _takes(plan, line_id, type_id) -> dict[str, int]:
    """{role: units} of one type in a line's schedule."""
    out: dict[str, int] = {}
    for stage in stages(plan, line_id):
        if stage.type_id == type_id:
            out[stage.role] = out.get(stage.role, 0) + stage.qty
    return out


def _warnings(plan, line_id) -> dict[str, str]:
    return dict(plan.orders.schedule.lines[line_id].warnings)


# --- E: a pipeline's finished hulls may serve, another order's ships never ----


def test_another_orders_ships_are_never_an_input(conn, ref):
    """User ruling 2026-12-20. A Hulk is built from a Covetor. Order A's
    four Covetors were started by the run just executed and are still in
    build — A is open, they are its ships. Order B wants two Hulks NOW,
    so the Covetor level is forced by the date: counted as stock, A's
    ships were taken for B (as spare, where no pipeline's chain holds the
    hull; as working stock where one does). They are off the pools; B
    buys its Covetors. Once A is delivered its ships are gone and what
    stands in the hangar is stock again."""
    covetor = ref.type_id("Covetor")
    a = add_order(conn, ref, "Covetor", 4, 1, name="A")
    first = engine.plan_index_run(conn, ref, g.snapshot(ref), persist=True)
    execute(conn, first)
    assert engine.order_started(conn) == {a: 4}

    b = add_order(conn, ref, "Hulk", 2, 2, name="B", **COPIES)
    hangar = g.snapshot(ref, in_progress={covetor: 4})
    plan = engine.plan_index_run(conn, ref, hangar, persist=False)
    assert plan.orders.run_number == 2
    assert _takes(plan, b, covetor) == {orders.ROLE_BUY: 2}
    (bought,) = [s for s in stages(plan, b, orders.ROLE_BUY) if s.type_id == covetor]
    assert bought.forced_qty == 2 and bought.run == 2
    assert orders.WARN_HULLS not in _warnings(plan, b)
    # The run's rows do not offer A's ships to B's jobs either: the two
    # Covetors B has to get are counted on from the build-ahead list (the
    # install check handed A's four to B's Hulks, and counted on nothing).
    row = plan.items[covetor]
    assert (row.in_progress_qty, row.order_ships_qty) == (4, 4)
    assert engine._job_stock(row) == 0
    assert (row.order_ready_qty, row.recommended_buy_qty) == (2, 0)
    assert plan.items[ref.type_id("Hulk")].install_runs == 2
    # The same through the schedule's own refresh (↻ Recalculate).
    again = engine.order_schedule(conn, ref, hangar)
    assert {
        s.role: s.qty for s in again.schedule.lines[b].stages if s.type_id == covetor
    } == {orders.ROLE_BUY: 2}

    # A is handed over and marked delivered: what is left is plain stock.
    order_a = store.special_order_line(conn, a)["order_id"]
    store.update_special_order(conn, order_a, status="delivered")
    conn.commit()
    plan = engine.plan_index_run(conn, ref, hangar, persist=False)
    assert _takes(plan, b, covetor) == {orders.ROLE_SPARE: 2}
    assert (plan.items[covetor].order_ships_qty, plan.items[covetor].order_ready_qty) == (0, 0)


def test_a_pipelines_finished_hulls_may_serve_and_the_line_says_so(conn, ref):
    """User ruling 2026-12-20. A Covetor pipeline's finished hulls stand
    in the hangar; an order for two Hulks is due now. The date leaves no
    time to build Covetors, so the line takes the pipeline's — and says
    in so many words that they are hulls built to sell ("takes pipeline
    stock" alone did not)."""
    covetor = ref.type_id("Covetor")
    g.add_pipeline(conn, ref, "Covetor", 6)
    b = add_order(conn, ref, "Hulk", 2, 1, name="B", **COPIES)
    plan = engine.plan_index_run(
        conn, ref, g.snapshot(ref, on_hand={covetor: 5}), persist=False
    )
    assert _takes(plan, b, covetor) == {orders.ROLE_STOCK: 2}
    warnings = _warnings(plan, b)
    assert "2 Covetor" in warnings[orders.WARN_HULLS]
    assert "built to sell" in warnings[orders.WARN_HULLS]
    assert orders.WARN_STOCK in warnings
    # Nothing but hulls is named: with none in the hangar there is no flag.
    plan = engine.plan_index_run(conn, ref, g.snapshot(ref), persist=False)
    assert orders.WARN_HULLS not in _warnings(plan, b)


def test_a_pipelines_hulls_serve_beside_another_orders_ships(conn, ref):
    """Both at once: the Covetor pipeline has ONE finished hull in the
    hangar and order A's four are in build. Order B (two Hulks, due now)
    takes the pipeline's one and buys the other — not one of A's."""
    covetor = ref.type_id("Covetor")
    g.add_pipeline(conn, ref, "Covetor", 6)
    a = add_order(conn, ref, "Covetor", 4, 1, name="A")
    first = engine.plan_index_run(conn, ref, g.snapshot(ref), persist=True)
    execute(conn, first)
    assert engine.order_started(conn) == {a: 4}

    b = add_order(conn, ref, "Hulk", 2, 2, name="B", **COPIES)
    plan = engine.plan_index_run(
        conn, ref,
        g.snapshot(ref, on_hand={covetor: 1}, in_progress={covetor: 4}),
        persist=False,
    )
    assert _takes(plan, b, covetor) == {orders.ROLE_STOCK: 1, orders.ROLE_BUY: 1}
    assert "1 Covetor" in _warnings(plan, b)[orders.WARN_HULLS]


# --- F: bought stock stays costed as built; a missing fee is filled -----------


def _fees(conn, run_id) -> dict[int, float]:
    return {
        row["type_id"]: row["unit_install_fee"]
        for row in conn.execute(
            "SELECT type_id, unit_install_fee FROM index_run_item "
            "WHERE index_run_id = ? AND blueprint_id IS NOT NULL",
            (run_id,),
        )
    }


def _drop_fees(conn, *run_ids) -> None:
    conn.execute(
        "UPDATE index_run_item SET unit_install_fee = NULL "
        "WHERE blueprint_id IS NOT NULL AND index_run_id IN (%s)"
        % ",".join("?" * len(run_ids)),
        run_ids,
    )
    conn.commit()


def test_a_missing_install_fee_is_filled_from_the_nearest_later_run(conn, ref):
    """User ruling 2026-12-20. The lag rule costs a stage as the run it
    lags to built it; run 1 bought its fuel blocks and left no fee on
    record, so every hull drawing that stock counted the fee as 0 and
    was badged "unpriced" for good. The missing fee is the one the
    item's NEXT run stamped — up to the run being costed, never a run
    after it — and where no run has one the badge stands."""
    pid = add_pipeline(conn, ref, "Hulk", 8)
    settings = store.get_settings(conn)
    first = plan_completed_run(conn, ref, 10.0)
    second = plan_completed_run(conn, ref, 20.0)
    third = plan_completed_run(conn, ref, 40.0)
    second_fees, third_fees = _fees(conn, second), _fees(conn, third)
    _drop_fees(conn, first)

    cost = costing.hull_cost(conn, ref, settings, second, pid)
    drawn = [l for l in cost.lines if l.kind == "install" and l.depth >= 1]
    assert drawn and cost.missing_prices == 0
    for line in drawn:
        assert line.lag_runs == 1  # still read off run 1's row
        assert not line.missing_price
        assert line.unit_cost == pytest.approx(second_fees[line.type_id])

    # Costing run 3: a depth-1 stage lags to run 2 (its own fee); a
    # deeper one lags to run 1 and takes run 2's — the NEAREST later run.
    cost = costing.hull_cost(conn, ref, settings, third, pid)
    deep = [l for l in cost.lines if l.kind == "install" and l.depth >= 2]
    assert deep and cost.missing_prices == 0
    for line in deep:
        assert line.lag_runs == 2
        assert line.unit_cost == pytest.approx(second_fees[line.type_id])
        assert line.unit_cost != pytest.approx(third_fees[line.type_id])

    # Run 1 costed on its own has no later run inside its history ...
    alone = costing.hull_cost(conn, ref, settings, first, pid)
    assert alone.missing_prices == len(
        [l for l in alone.lines if l.kind == "install"]
    ) > 0
    # ... and with no fee on any run the badge stands, costed at 0.
    _drop_fees(conn, second, third)
    cost = costing.hull_cost(conn, ref, settings, third, pid)
    installs = [l for l in cost.lines if l.kind == "install"]
    assert installs and all(l.missing_price and l.unit_cost == 0.0 for l in installs)


def test_an_orders_stock_takes_the_missing_fee_from_the_next_run_too(conn, ref):
    """The same fill in the special orders' own walk (order_line_cost's
    vintage): a Hulk order takes components out of stock made in run 1,
    whose rows carry no fee — every stock line read "unpriced". They
    take run 2's fee."""
    snap, _hulk = g._steady_hulk(conn, ref)
    first = engine.plan_index_run(conn, ref, snap)
    execute(conn, first)
    line = add_order(conn, ref, "Hulk", 2, 2)
    dear = order_snapshot(ref, base=20.0)
    dear.on_hand = dict(snap.on_hand)
    second = engine.plan_index_run(conn, ref, dear)
    assert stages(second, line, orders.ROLE_STOCK)
    execute(conn, second)

    def stock_fees():
        cost = cost_of(conn, ref, line, base=20.0)
        return [
            l.cost for l in cost.lines
            if l.role == orders.ROLE_STOCK and l.cost.kind == "install"
        ]

    before = stock_fees()
    assert before and not any(l.missing_price for l in before)
    _drop_fees(conn, first.index_run_id)
    second_fees = _fees(conn, second.index_run_id)
    after = stock_fees()
    assert len(after) == len(before)
    for cost_line in after:
        assert cost_line.lag_runs >= 1
        assert not cost_line.missing_price
        assert cost_line.unit_cost == pytest.approx(second_fees[cost_line.type_id])


# --- C: the "To have ready" items are off the Buy list, and counted on --------


def _ready_rows(plan):
    return [i for i in plan.items.values() if i.order_ready_qty > 0]


def _run_rows(conn, ref, index_run_id) -> list[dict]:
    """A run's plan rows as the run pages read them (the name and group
    come from the game data, which a test's state database does not hold)."""
    rows = []
    for row in conn.execute(
        f"SELECT i.*, {costing.order_buy_qty_sql('i')} FROM index_run_item i "
        "WHERE i.index_run_id = ?",
        (index_run_id,),
    ):
        info = ref.type_info(row["type_id"])
        rows.append(
            {
                **dict(row), "name": info.name, "group_id": info.group_id,
                "category_id": info.category_id, "category": "",
            }
        )
    return rows


def test_what_the_date_forces_is_on_the_build_ahead_list_not_the_buy_list(conn, ref):
    """User ruling 2026-12-20. A steady Hulk line and an order for many
    more Hulks, due now: the line's working stock does not go round, so
    the rest of the order's components is date-forced. Those units are
    the build-ahead list ("To have ready by index N") — to buy, or to
    build ahead outside the cycle — and NOT a purchase of the run's Buy
    list. The plan counts on them all the same: every order hull is
    listed to start, the rows they arrive on are not read as short of
    stock, and the fill prices the row over them."""
    snap, line = _steady_order(conn, ref)
    first = engine.plan_index_run(conn, ref, snap)
    execute(conn, first)  # the line has a run behind it: low stock is judged
    second_line = add_order(conn, ref, "Hulk", 20, 2, name="Second", blueprint_mode="bpo")
    plan = engine.plan_index_run(conn, ref, snap, persist=False)

    short = {r["type_id"]: r["qty"] for r in plan.orders.prebuild["short"]}
    ready = {i.type_id: i.order_ready_qty for i in _ready_rows(plan)}
    assert ready and ready == short  # the list, unit for unit
    forced = {}
    for stage in stages(plan, second_line, orders.ROLE_BUY):
        forced[stage.type_id] = forced.get(stage.type_id, 0) + stage.forced_qty
    assert ready == {t: q for t, q in forced.items() if q}
    consumption = engine._planned_consumption(conn, ref, plan.items)
    decided = 0
    for type_id, units in ready.items():
        row = plan.items[type_id]
        # Not one of them is on the Buy list ...
        assert row.recommended_buy_qty == row.order_buy_qty - units
        # ... and each is counted where the plan asks what will be there.
        stock = row.on_hand_qty + row.in_progress_qty
        projected = (
            stock + row.recommended_build_qty + row.recommended_buy_qty
            + units + row.alchemy_output_qty - consumption.get(type_id, 0)
        )
        floor = min(row.cycle_need_qty, row.target_stock_qty)
        assert row.low_stock is (projected < floor)
        decided += projected - units < floor <= projected
    assert decided, "no row where the list's units decide the low-stock test"
    hull = plan.items[ref.type_id("Hulk")]
    assert hull.order_qty == 20
    assert hull.install_runs >= 20  # every order hull starts: its inputs are counted on
    draw_of = engine._draw_calculator(conn, ref)
    for material_id, qty in engine.install_draw_of(draw_of, hull).items():
        row = plan.items[material_id]
        assert qty <= (
            row.on_hand_qty + row.in_progress_qty + row.recommended_buy_qty
            + row.order_ready_qty
            - max(0, row.unfilled_qty - row.order_ready_unfilled_qty)
            + row.compressed_covered_qty
        )
    # Brought in — bought, with ESI seeing it — they leave the list and
    # nothing asks for them again.
    again = engine.plan_index_run(conn, ref, snap)
    _buy_the_list(conn, again, snap)
    landed = engine.plan_index_run(
        conn, ref, snap, replace_index_run_id=again.index_run_id
    )
    assert _ready_rows(landed) == [] and landed.orders.prebuild["short"] == []
    assert not [i.name for i in landed.items.values() if i.buildable and i.recommended_buy_qty]


def test_a_row_only_the_list_brings_is_priced_over_its_units(conn, ref):
    """The trap the exploration found: taken off the purchase and nothing
    else, a row only an order's date-forced units arrive on was no longer
    walked down the order book — it kept its best quote, the thin-book
    flag went, and the orders' cost read 32.5B low on the user's three
    orders. The row is priced over what the list brings, as before, and
    the order's cost with it."""
    conn.execute("UPDATE settings SET input_purchase_margin = 0")
    ion = ref.type_id("Ion Thruster")
    quote = FairValuePrices(ref).get(ion)
    book = {store.BUY_VENUE_HUB: {ion: [(quote, 10), (3 * quote, 20)]}}
    line = add_order(conn, ref, "Hulk", 2, 1, blueprint_mode="bpo")
    plan = engine.plan_index_run(conn, ref, g.snapshot(ref, sell_ladders=book))
    row = plan.items[ion]
    buy, = [s for s in stages(plan, line, orders.ROLE_BUY) if s.type_id == ion]
    assert buy.forced_qty == buy.qty > 30
    assert (row.recommended_buy_qty, row.order_ready_qty) == (0, buy.qty)
    # The whole quantity walked: 10 at the quote, 20 at three times it,
    # and the rest no order on the book holds.
    assert (row.hub_buy_qty, row.structure_buy_qty, row.unfilled_qty) == (30, 0, buy.qty - 30)
    assert row.price_snapshot == pytest.approx(
        (10 * quote + 20 * 3 * quote + (buy.qty - 30) * 3 * quote) / buy.qty
    )
    # ... all of it the list's part of the fill: nothing of it is a line
    # of the Buy list's Multibuy.
    assert (
        row.order_ready_hub_qty, row.order_ready_structure_qty, row.order_ready_unfilled_qty
    ) == (30, 0, buy.qty - 30)
    cost = costing.order_line_cost(
        conn, ref, store.get_settings(conn), store.special_order_line(conn, line),
        costing.OrderPrices(FairValuePrices(ref), FairValuePrices(ref), {}),
    )
    entry, = [l for l in cost.lines if l.cost.type_id == ion and l.role == orders.ROLE_BUY]
    assert entry.cost.unit_cost == pytest.approx(row.price_snapshot)
    # The stored row carries the same figures (the pages read them).
    stored = conn.execute(
        "SELECT recommended_buy_qty, order_ready_qty, order_ready_hub_qty, "
        "order_ready_structure_qty, order_ready_unfilled_qty, hub_buy_qty, unfilled_qty "
        "FROM index_run_item WHERE index_run_id = ? AND type_id = ?",
        (plan.index_run_id, ion),
    ).fetchone()
    assert tuple(stored) == (0, buy.qty, 30, None, buy.qty - 30, 30, buy.qty - 30)


def test_a_row_the_buy_list_shares_walks_the_book_first(conn, ref):
    """A row both lists bring units on: the book holds 100 Ion Thrusters
    cheaper than building, so the order BUYS those (the Buy list), and
    the date forces the rest (the build-ahead list). The Buy list's units
    take the book's first rungs; what the list brings is the tail of the
    same walk — its Multibuy line is the 100, at Jita."""
    conn.execute("UPDATE settings SET input_purchase_margin = 0")
    ion, book = _thruster_book(conn, ref, 100)
    g.add_pipeline(conn, ref, "Hulk", 8)
    line = add_order(conn, ref, "Hulk", 2, 1, blueprint_mode="bpo")
    plan = engine.plan_index_run(conn, ref, g.snapshot(ref, sell_ladders=book))
    buy, = [s for s in stages(plan, line, orders.ROLE_BUY) if s.type_id == ion]
    row = plan.items[ion]
    assert (row.recommended_buy_qty, row.order_ready_qty) == (100, buy.forced_qty)
    assert buy.forced_qty > 0
    # The row's fill is of everything arriving ...
    assert row.hub_buy_qty + row.structure_buy_qty + row.unfilled_qty == buy.qty
    # ... and the list's part is behind the Buy list's 100.
    assert (
        row.order_ready_hub_qty + row.order_ready_structure_qty
        + row.order_ready_unfilled_qty
    ) == buy.forced_qty
    rows = _run_rows(conn, ref, plan.index_run_id)
    context = web._buy_context(rows, ref)
    assert context["venue_qty"][ion] == (100, 0)
    assert "Ion Thruster 100" in context["multibuy_hub"].splitlines()
    assert ion not in context["unsourced"]
    assert ion in {i["type_id"] for i in context["order_ready"]}
    # The Buy total is the Buy list's alone.
    assert context["buy_total"] == pytest.approx(
        sum((i["recommended_buy_qty"] or 0) * (i["price_snapshot"] or 0) for i in rows)
    )
    opening = conn.execute(
        "SELECT opening_buy_total_isk FROM index_run WHERE index_run_id = ?",
        (plan.index_run_id,),
    ).fetchone()[0]
    assert opening == pytest.approx(context["buy_total"])


def test_a_built_fuel_block_the_date_forces_is_not_bought_twice(conn, ref):
    """A fuel block is bought just in time for whatever this cycle's
    reactions draw beyond its stock. Where an order's reaction is the
    one drawing it and the date forces it, those units are the
    build-ahead list's: the just-in-time purchase is for the rest only —
    the two together are exactly the shortfall."""
    conn.execute("UPDATE settings SET input_purchase_margin = 0")
    g.add_pipeline(conn, ref, "Hulk", 8)  # its reactions draw fuel too
    line = add_order(conn, ref, "Zealot", 3, 3)  # the order's reactions run now
    plan = engine.plan_index_run(conn, ref, g.snapshot(ref), persist=False)
    fuel = [
        i for i in _ready_rows(plan)
        if ref.type_info(i.type_id).group_id in config.FUEL_BLOCK_GROUPS
    ]
    assert fuel, "no fuel block is date-forced here — the test proves nothing"
    forced = {
        s.type_id: s.forced_qty for s in stages(plan, line, orders.ROLE_BUY)
    }
    consumption = engine._planned_consumption(conn, ref, plan.items)
    both = 0
    for row in fuel:
        assert row.order_ready_qty == forced[row.type_id]
        short = consumption[row.type_id] - row.on_hand_qty - row.in_progress_qty
        assert row.recommended_buy_qty + row.order_ready_qty == short
        both += row.recommended_buy_qty > 0
    assert both, "no fuel block the pipeline's reactions also buy"


def test_a_pipelines_final_on_the_list_is_counted_on_too(conn, ref):
    """The Covetor pipeline has one finished hull and order A's four are
    its ships (ruling E): order B's two Hulks take the one and the date
    forces the other. A pipeline's final is never BOUGHT by the plan —
    but the list brings this one, and the plan counts on it like every
    other item on the list: both Hulks are listed to start."""
    covetor, hulk = ref.type_id("Covetor"), ref.type_id("Hulk")
    g.add_pipeline(conn, ref, "Covetor", 6)
    add_order(conn, ref, "Covetor", 4, 1, name="A")
    first = engine.plan_index_run(conn, ref, g.snapshot(ref), persist=True)
    execute(conn, first)
    b = add_order(conn, ref, "Hulk", 2, 2, name="B", **COPIES)
    plan = engine.plan_index_run(
        conn, ref,
        g.snapshot(ref, on_hand={covetor: 1}, in_progress={covetor: 4}),
        persist=False,
    )
    row = plan.items[covetor]
    assert (row.order_ready_qty, row.recommended_buy_qty) == (1, 0)
    assert covetor in {r["type_id"] for r in plan.orders.prebuild["short"]}
    assert plan.items[hulk].install_runs == 2
    assert _takes(plan, b, covetor) == {orders.ROLE_STOCK: 1, orders.ROLE_BUY: 1}
    # ... and the Covetor row does not make that hull as well (check of
    # 2026-12-20: counted on by the install check and re-made by its own
    # row all the same): it builds what it builds with the hull already
    # in the hangar — the pipeline's wave, nothing for the order's draw.
    there = engine.plan_index_run(
        conn, ref,
        g.snapshot(ref, on_hand={covetor: 2}, in_progress={covetor: 4}),
        persist=False,
    )
    assert _takes(there, b, covetor) == {orders.ROLE_STOCK: 2}
    assert (row.deficit_qty, row.recommended_build_qty) == (
        there.items[covetor].deficit_qty, there.items[covetor].recommended_build_qty,
    )
    assert row.deficit_qty == row.requested_qty == 6


def test_the_units_the_list_brings_stay_in_what_a_purchase_is_priced_against(conn, ref):
    """Two readers of "what the row buys" that must go on counting the
    list's units: the basis a row's purchase lines are blended against,
    and the place in the order book an estimate for a line the run has
    not taken in yet starts from."""
    row = {
        "cycle_need_qty": 0, "merged_min_qty": 0, "blueprint_id": 1,
        "order_std_bought": None, "order_buy_qty": 3,
        "recommended_buy_qty": 5, "order_ready_qty": 7, "compressed_covered_qty": 0,
    }
    assert costing.purchase_basis(row) == 12
    assert costing.purchase_basis({**row, "order_ready_qty": None}) == 5

    conn.execute("UPDATE settings SET input_purchase_margin = 0")
    snap = g.snapshot(ref)
    add_order(conn, ref, "Hulk", 2, 1, name="Taken in", blueprint_mode="bpo")
    plan = engine.plan_index_run(conn, ref, snap)  # run 1 carries the first line
    later = add_order(conn, ref, "Hulk", 1, 1, name="Not yet", blueprint_mode="bpo")
    engine.refresh_order_schedule(conn, ref, snap)
    ledger: dict[int, int] = {}
    for stage in store.order_commitments(conn):
        if stage["line_id"] == later and stage["role"] == "buy" and stage["run_number"] == 1:
            ledger[stage["type_id"]] = ledger.get(stage["type_id"], 0) + stage["qty"]
    totals = costing.order_estimate_totals(conn)
    checked = 0
    for type_id, units in ledger.items():
        row = plan.items[type_id]
        assert totals[1, type_id] == units + row.recommended_buy_qty + row.order_ready_qty
        checked += row.order_ready_qty > 0
    assert checked, "no shared item the list brings — the test proves nothing"


def test_the_pages_say_where_the_items_to_have_ready_are(seeded_client, ref):
    """The Buy tab lists none of them — no row, no Multibuy line, no
    total — and says so with a link to the list; the run page counts
    them beside its Buy total; a row's tag says where its units are
    asked for."""
    run_id = _plan(seeded_client)
    _add(seeded_client, ref, "Hulk", 3, target=1)
    assert _plan(seeded_client, mode="stock") == run_id
    c = _state()
    rows = _run_rows(c, ref, run_id)
    short = store.order_prebuild(c)["short"]
    c.close()
    ready = [r for r in rows if r["order_ready_qty"]]
    assert ready and {r["type_id"] for r in ready} == {r["type_id"] for r in short}
    only = [r for r in ready if not r["recommended_buy_qty"]]
    assert only

    page = _text(seeded_client.get(f"/runs/{run_id}?view=buy"))
    note = re.search(r'<p class="muted" id="order-ready">(.*?)</p>', page, re.S).group(1)
    note = " ".join(re.sub(r"<[^>]+>", " ", note).split())
    assert f"{len(ready)} item{'s' if len(ready) != 1 else ''} for special orders" in note
    assert "not on this list" in note and "To have ready by index 1" in note
    blocks = re.findall(r'<textarea[^>]*class="multibuy"[^>]*>(.*?)</textarea>', page, re.S)
    assert blocks
    listed = {line.rsplit(" ", 1)[0] for block in blocks for line in block.strip().splitlines()}
    for r in only:
        assert r["name"] not in listed
        assert f'id="t{r["type_id"]}"' not in page  # no row of the tab
    total = sum((r["recommended_buy_qty"] or 0) * (r["price_snapshot"] or 0) for r in rows)
    assert total > 0

    plan_page = _text(seeded_client.get(f"/runs/{run_id}"))
    stat = re.search(
        r'<span class="label">To have ready</span>\s*<span class="value warn"[^>]*>'
        r'<a href="[^"]*#prebuild">(\d+)</a>', plan_page,
    )
    assert stat and int(stat.group(1)) == len(ready)
    c = _state()
    tags = web._order_tags(c, run_id)
    c.close()
    words = tags[only[0]["type_id"]][0]["words"]
    assert "to have ready for it" in words and "not on this run's Buy list" in words
    assert "bought for it" not in words


# --- D: the rule stays; the advice says what each target would force ----------


def test_the_tight_warning_never_names_an_earlier_index_as_the_earliest():
    """User ruling 2026-12-20. The plan builds late and takes stock only
    at the level the date forces — so a LATER target can force a purchase
    an earlier one would not: at OPEN the components come out of the
    pipelines' stock, at OPEN + 1 they are built and their material,
    which the hangar does not hold, is date-forced. The warning said
    "index 21 is sooner than the chain allows (earliest without buying:
    20)". It says what is so; and with the date-forced items on the
    build-ahead list it no longer says they are bought."""
    stocked = sched.pools(free={sched.COMP: 100})
    late = sched.plan([sched.line(sched.OPEN + 1)], stocked).lines[1]
    assert late.earliest_run == sched.OPEN  # an earlier index buys nothing
    assert [s.type_id for s in sched.by_role(late, "buy")] == [sched.MAT]
    (code, text), = late.warnings
    assert code == orders.WARN_TIGHT
    assert text.startswith(
        f"index {sched.OPEN + 1} forces purchases that index {sched.OPEN} would not"
    )
    assert "sooner than the chain allows" not in text
    assert "earliest without buying" not in text
    assert "1 intermediate has to be bought or built ahead to make it" in text
    assert "1,260 ISK over building if bought" in text  # 18 × (100 − 30)

    # The ordinary case keeps its wording: nothing in stock, due now.
    tight = sched.plan([sched.line(sched.OPEN)]).lines[1]
    text = dict(tight.warnings)[orders.WARN_TIGHT]
    assert text.startswith(
        f"index {sched.OPEN} is sooner than the chain allows "
        f"(earliest without buying: {sched.OPEN + 2})"
    )
    assert "to be bought or built ahead to make it" in text


def test_what_a_target_would_force_is_worked_out_for_the_whole_schedule():
    """orders.premiums: what the date-forced purchases cost over building
    and the pipelines' stock taken, per line, of the lines as given. The
    hangar holds exactly one line's components. With line 2 due now and
    line 1 a run later, line 2 takes them and line 1's material is
    forced; with BOTH due now the older line takes the stock and line 2
    has to buy its components — a cost on another line, which a probe
    of line 1 alone cannot see."""
    def lines(first_target):
        return sorted(
            [sched.line(first_target, line_id=1), sched.line(sched.OPEN, line_id=2)],
            key=lambda entry: (entry.target_run, entry.line_id),
        )

    def run(first_target):
        return orders.premiums(
            lines(first_target), sched.OPEN, sched.pools(free={sched.COMP: 6}),
            sched.PRICES.get, sched.CHAIN.get,
        )

    apart = run(sched.OPEN + 1)
    assert apart == {2: (0.0, 6 * 400.0), 1: (18 * (100.0 - 30.0), 0.0)}
    together = run(sched.OPEN)
    assert together == {1: (0.0, 6 * 400.0), 2: (6 * (1000.0 - 400.0), 0.0)}
    # ... exactly what schedule() itself comes to, line by line.
    for first_target, totals in ((sched.OPEN + 1, apart), (sched.OPEN, together)):
        real = orders.schedule(
            lines(first_target), sched.OPEN, sched.pools(free={sched.COMP: 6}),
            sched.PRICES.get, sched.CHAIN.get,
        )
        assert {l: r.forced_isk for l, r in real.lines.items()} == {
            l: premium for l, (premium, _stock) in totals.items()
        }
    # The pools handed in are consumed, as schedule()'s are — and nothing
    # is probed: no line of the result carries a warning or an earliest index.
    pool = sched.pools(free={sched.COMP: 6})
    orders.premiums(lines(sched.OPEN), sched.OPEN, pool, sched.PRICES.get, sched.CHAIN.get)
    assert pool.free[sched.COMP] == 0


def test_an_orders_target_options_are_what_the_schedule_then_does(conn, ref):
    """Each open order carries what every index it could be moved to
    would force — its own lines and all open orders. The row of its own
    index IS the schedule; and moved to another row's index, the
    schedule comes to that row's figures."""
    snap, line = _steady_order(conn, ref)
    other = add_order(conn, ref, "Hulk", 6, 2, name="Later", blueprint_mode="bpo")
    order_id = store.special_order_line(conn, line)["order_id"]
    plan = engine.plan_index_run(conn, ref, snap, persist=False)
    options = plan.orders.target_options
    assert set(options) == {
        order_id, store.special_order_line(conn, other)["order_id"]
    }
    mine = {row["target"]: row for row in options[order_id]}
    assert list(mine)[:2] == [1, 2] and len(mine) >= 3

    def forced(result):
        return {l: r.forced_isk for l, r in result.orders.schedule.lines.items()}

    now = forced(plan)
    assert now[line] > 0
    assert mine[1]["own"] == pytest.approx(now[line])
    assert mine[1]["all"] == pytest.approx(sum(now.values()))
    assert mine[1]["stock"] > 0  # due now: it takes the line's working stock
    assert any(row["all"] != mine[1]["all"] for row in mine.values())
    for target in (2, 3):
        store.update_special_order(conn, order_id, target_run_number=target)
        conn.commit()
        moved = forced(engine.plan_index_run(conn, ref, snap, persist=False))
        assert mine[target]["own"] == pytest.approx(moved[line])
        assert mine[target]["all"] == pytest.approx(sum(moved.values()))
    # A delivered order cannot move: it has no options.
    store.update_special_order(conn, order_id, target_run_number=1)
    conn.commit()
    engine.plan_index_run(conn, ref, snap)  # run 1 carries the order
    store.update_special_order(conn, order_id, status="delivered")
    conn.commit()
    carried = engine.plan_index_run(conn, ref, snap, persist=False)
    assert order_id not in carried.orders.target_options


def test_the_order_shows_what_each_target_index_would_force(seeded_client, ref):
    """The Special Orders page: under an open order's hulls, one row an
    index — the order's own index marked — read from what the schedule
    stored; a closed order shows none, and a schedule written again
    replaces the figures."""
    line_id = _add(seeded_client, ref, "Zealot", 2, target=1)
    order_id = _line(line_id)["order_id"]
    c = _state()
    stored = json.loads(store.special_order(c, order_id)["target_options"])
    c.close()
    assert [row["target"] for row in stored][:3] == [1, 2, 3]
    assert stored[0]["own"] > 0 and stored[-1]["own"] == 0  # tight now, free later

    page = _text(seeded_client.get("/orders"))
    block = page[page.index(f'data-key="order-{order_id}-targets"'):]
    block = block[:block.index("</details>")]
    rows = re.findall(r"<tr>(.*?)</tr>", block.split("</thead>", 1)[1], re.S)
    assert len(rows) == len(stored)
    cells = [
        [" ".join(re.sub(r"<[^>]+>", " ", cell).split()) for cell in re.findall(r"<td.*?</td>", row, re.S)]
        for row in rows
    ]
    assert cells[0][0] == "1 now" and cells[1][0] == "2"
    assert cells[0][3] == "—"  # the order's own index: nothing to compare
    assert cells[-1][3].startswith("-") or cells[-1][3].startswith("−")  # later: less to get

    # Cancelled: no what-if; reopened and worked out again: back.
    form = {"name": "Bob", "nickname": "", "note": "", "target": "1"}
    seeded_client.post(f"/orders/{order_id}", data={**form, "status": "cancelled"})
    page = _text(seeded_client.get("/orders"))
    assert f'data-key="order-{order_id}-targets"' not in page
    c = _state()
    assert store.special_order(c, order_id)["target_options"] is None
    c.close()
    seeded_client.post(f"/orders/{order_id}", data={**form, "status": "open"})
    assert f'data-key="order-{order_id}-targets"' in _text(seeded_client.get("/orders"))


# --- the corners of E and C --------------------------------------------------


def test_ships_started_this_cycle_are_the_orders_too(conn, ref):
    """Ruling E inside one cycle. Order A's four Covetors are due NOW and
    their jobs went in at this sitting; order B's two Hulks are due now
    as well. In flight, A's hulls are this cycle's output — off the
    schedule's stock already — but the run's ROWS hold them (in flight
    counts as stock): no job of B may draw them. Delivered before the
    run is marked executed they stand in the hangar, and are A's ships
    there too: the schedule keeps them out of B's stock."""
    covetor, hulk = ref.type_id("Covetor"), ref.type_id("Hulk")
    add_order(conn, ref, "Covetor", 4, 1, name="A")
    b = add_order(conn, ref, "Hulk", 2, 1, name="B", **COPIES)
    first = engine.plan_index_run(conn, ref, g.snapshot(ref))
    conn.execute("UPDATE index_run SET opened_at = '2026-01-01 00:00:00'")
    conn.commit()
    started = "2026-01-01T06:00:00Z"

    def replan(snap):
        return engine.plan_index_run(
            conn, ref, snap, replace_index_run_id=first.index_run_id,
            cycle_cut="2026-01-01 00:00:00",
        )

    in_flight = replan(
        g.snapshot(ref, in_progress={covetor: 4}, job_starts={covetor: [[started, 4]]})
    )
    row = in_flight.items[covetor]
    assert (row.installed_qty, row.order_ships_qty) == (4, 4)
    assert engine._job_stock(row) == 0
    assert _takes(in_flight, b, covetor) == {orders.ROLE_BUY: 2}
    assert (row.order_ready_qty, in_flight.items[hulk].install_runs) == (2, 2)

    delivered = replan(
        g.snapshot(ref, on_hand={covetor: 4}, job_starts={covetor: [[started, 4, 1]]})
    )
    row = delivered.items[covetor]
    assert (row.on_hand_qty, row.order_ships_qty) == (4, 4)
    assert _takes(delivered, b, covetor) == {orders.ROLE_BUY: 2}
    assert (row.order_ready_qty, delivered.items[hulk].install_runs) == (2, 2)


def test_the_lists_unsourced_units_are_not_the_buy_lists(conn, ref):
    """A row both lists bring units on, with a thin book: 100 cheap Ion
    Thrusters (the Buy list's), five more at the quote and nothing behind
    them. The units no order on the book holds are all in the build-ahead
    list's part of the fill — the Buy tab does not badge its own 100
    "unsourced". The short-on-stock panel takes only the Buy list's own
    unsourced units off what it counts on: the list is to be bought OR
    built ahead, so the plan counts on all of it (check of 2026-12-20 —
    less the part the books do not hold, the panel read an order's jobs
    short of units the list itself tells the user to have ready)."""
    conn.execute("UPDATE settings SET input_purchase_margin = 0")
    ion = ref.type_id("Ion Thruster")
    quote = FairValuePrices(ref).get(ion)
    book = {store.BUY_VENUE_HUB: {ion: [(1.0, 100), (quote, 5)]}}
    g.add_pipeline(conn, ref, "Hulk", 8)
    line = add_order(conn, ref, "Hulk", 2, 1, blueprint_mode="bpo")
    plan = engine.plan_index_run(conn, ref, g.snapshot(ref, sell_ladders=book))
    buy, = [s for s in stages(plan, line, orders.ROLE_BUY) if s.type_id == ion]
    row = plan.items[ion]
    assert (row.recommended_buy_qty, row.order_ready_qty) == (100, buy.qty - 100)
    assert row.unfilled_qty == row.order_ready_unfilled_qty == buy.qty - 105
    assert (row.order_ready_hub_qty, row.hub_buy_qty) == (5, 105)
    rows = _run_rows(conn, ref, plan.index_run_id)
    context = web._buy_context(rows, ref)
    assert context["venue_qty"][ion] == (100, 0)
    assert ion not in context["unsourced"]
    # ... the tab's row and strip say the same: 100 to buy, none of them
    # unsourced, the rest named as the list's — and priced in the note.
    run = conn.execute(
        "SELECT * FROM index_run WHERE index_run_id = ?", (plan.index_run_id,)
    ).fetchone()
    tab = web._buy_tab_context(run, rows, ref, store.get_settings(conn), conn, context)
    shown, = [r for grp in tab["buy_groups"] for r in grp["rows"] if r["type_id"] == ion]
    assert (shown["remaining"], shown["ready"]) == (100, buy.qty - 100)
    assert (shown["unsourced"], shown["unfilled_qty"], shown["unsourced_qty"]) == (False, 0, 0)
    summary = tab["buy_summary"]
    ready_rows = [r for r in rows if r["order_ready_qty"]]
    assert summary["ready_rows"] == len(ready_rows) >= 1
    assert summary["ready_units"] == sum(r["order_ready_qty"] for r in ready_rows)
    assert summary["ready_isk"] == pytest.approx(
        sum(r["order_ready_qty"] * r["price_snapshot"] for r in ready_rows)
    )
    assert summary["ready_isk"] > 0

    # The short-on-stock panel, on a row of its own: 10 on the Buy list
    # (3 of them unsourced), 6 from the build-ahead list (4 unsourced).
    short = {
        "type_id": ion, "name": "Ion Thruster", "install_short_qty": 5,
        "install_draw_qty": 20, "on_hand_qty": 1, "in_progress_qty": 2,
        "recommended_buy_qty": 10, "unfilled_qty": 7, "compressed_covered_qty": 0,
        "order_ready_qty": 6, "order_ready_unfilled_qty": 4,
    }
    panel, = web._install_context(ref, store.get_settings(conn), [short])["install_short"]
    assert (panel["bought"], panel["unsourced"], panel["ready"]) == (7, 3, 6)
    assert panel["available"] == 1 + 2 + 7 + 6
    # ... as the install check itself counts: every Ion Thruster the
    # order's hulls draw is counted on, thin book or not.
    assert row.install_short_qty == max(
        0,
        row.install_draw_qty - row.on_hand_qty - row.in_progress_qty
        - row.recommended_buy_qty - row.order_ready_qty,
    )
    assert plan.items[ref.type_id("Hulk")].install_runs >= 2


# --- what the mutation checks asked for ---------------------------------------


def test_a_delivered_order_the_open_run_still_carries_reserves_no_ships(conn, ref):
    """Ruling E's other edge: order A's four Covetors were due in run 1,
    which started two (the job record says so); the open run 2 carries
    the two still owed. A is then marked DELIVERED — handed over — and
    stays on run 2's lists until it is executed. Its ships are gone: the
    two Covetors in the hangar are stock, and order B's Hulks take them."""
    covetor = ref.type_id("Covetor")
    a = add_order(conn, ref, "Covetor", 4, 1, name="A")
    first = engine.plan_index_run(conn, ref, g.snapshot(ref))
    _window(conn, first, "2026-11-01 00:00:00", "2026-11-20 00:00:00")
    store.save_industry_jobs(
        conn,
        [
            {"job_id": n, "type_id": covetor, "activity_id": MFG,
             "start_date": "2026-11-19T10:00:00Z", "runs": 1, "units": 1,
             "status": "active"}
            for n in (1, 2)
        ],
        pulled_at="2026-11-21 00:00:00",
    )
    assert engine.order_started(conn) == {a: 2}
    hangar = g.snapshot(ref, on_hand={covetor: 2})
    second = engine.plan_index_run(conn, ref, hangar)  # run 2 carries A's last two
    assert second.orders.outstanding[a] == 2
    b = add_order(conn, ref, "Hulk", 2, 2, name="B", **COPIES)

    def replan():
        return engine.plan_index_run(
            conn, ref, hangar, replace_index_run_id=second.index_run_id
        )

    # While A is open the two it has built are its ships.
    plan = replan()
    assert plan.items[covetor].order_ships_qty == 2
    assert _takes(plan, b, covetor) == {orders.ROLE_BUY: 2}
    # Delivered, and still on the run's lists: they are no longer there.
    store.update_special_order(
        conn, store.special_order_line(conn, a)["order_id"], status="delivered"
    )
    conn.commit()
    plan = replan()
    assert a in plan.orders.outstanding  # the run keeps what it lists for A
    assert plan.items[covetor].order_ships_qty == 0
    assert _takes(plan, b, covetor) == {orders.ROLE_SPARE: 2}


def test_the_buy_lists_units_take_their_own_rungs_of_the_book(conn, ref):
    """The Buy list's units walk the book FIRST and the build-ahead
    list's are the tail of the same walk — also where the two fall at
    different markets: ten cheap Ion Thrusters at the structure (the
    order buys them: the Buy list), the rest date-forced at Jita. The
    Buy tab's Multibuy is the ten at the structure, not a share of
    Jita's."""
    conn.execute("UPDATE settings SET input_purchase_margin = 0")
    ion = ref.type_id("Ion Thruster")
    quote = FairValuePrices(ref).get(ion)
    book = {
        store.BUY_VENUE_STRUCTURE: {ion: [(1.0, 10)]},
        store.BUY_VENUE_HUB: {ion: [(quote, 10**12)]},
    }
    g.add_pipeline(conn, ref, "Hulk", 8)
    line = add_order(conn, ref, "Hulk", 2, 1, blueprint_mode="bpo")
    plan = engine.plan_index_run(conn, ref, g.snapshot(ref, sell_ladders=book))
    buy, = [s for s in stages(plan, line, orders.ROLE_BUY) if s.type_id == ion]
    row = plan.items[ion]
    assert (buy.qty - buy.forced_qty, buy.forced_qty) == (10, buy.qty - 10)
    assert (row.recommended_buy_qty, row.order_ready_qty) == (10, buy.qty - 10)
    assert (row.hub_buy_qty, row.structure_buy_qty) == (buy.qty - 10, 10)
    assert (
        row.order_ready_hub_qty, row.order_ready_structure_qty, row.order_ready_unfilled_qty
    ) == (buy.qty - 10, 0, 0)
    context = web._buy_context(_run_rows(conn, ref, plan.index_run_id), ref)
    assert context["venue_qty"][ion] == (0, 10)
    assert context["multibuy_structure"].splitlines() == ["Ion Thruster 10"]
    assert "Ion Thruster" not in context["multibuy_hub"]


def test_a_what_if_moves_every_line_of_the_order_and_puts_the_lines_in_their_new_order():
    """engine._order_target_options on a synthetic chain: order 1 has
    two lines a run out, order 2 one line due now, and the hangar holds
    exactly the bigger line's components. Moved to "now", order 1 is the
    older order at the same index: BOTH its lines move, it goes first
    and takes the stock, and order 2 has to buy — the row says so for
    the order itself and for all orders. The pools handed in are left
    as they were."""
    big = sched.line(sched.OPEN + 1, line_id=1)
    small = sched.line(sched.OPEN + 1, qty=1, line_id=3)
    other = sched.line(sched.OPEN, line_id=2)
    ctx = SimpleNamespace(
        run_number=sched.OPEN,
        lines=[
            {"line_id": 2, "order_id": 2, "order_status": "open"},
            {"line_id": 1, "order_id": 1, "order_status": "open"},
            {"line_id": 3, "order_id": 1, "order_status": "open"},
        ],
    )
    pool = sched.pools(free={sched.COMP: 6})
    options = engine._order_target_options(
        ctx, [other, big, small], lambda standing: pool.copy(), {},
        sched.PRICES.get, sched.CHAIN.get,
    )
    assert pool.free == {sched.COMP: 6}
    mine = {row["target"]: row for row in options[1]}
    assert list(mine) == [sched.OPEN + n for n in range(4)]  # to one past the chain
    comp, mat = 1000.0 - 400.0, 100.0 - 30.0  # what buying costs over building
    # Where it is: order 2 takes the stock; both lines' material is forced.
    assert mine[sched.OPEN + 1] == {
        "target": sched.OPEN + 1, "own": (18 + 6) * mat, "all": (18 + 6) * mat,
        "stock": 0.0, "stock_all": 6 * 400.0,
    }
    # Moved to now: the big line takes the stock, the small one and
    # order 2 buy their components.
    assert mine[sched.OPEN] == {
        "target": sched.OPEN, "own": 2 * comp, "all": (2 + 6) * comp,
        "stock": 6 * 400.0, "stock_all": 6 * 400.0,
    }
    # Far enough out, nothing is forced on it and order 2 keeps the stock.
    assert (mine[sched.OPEN + 3]["own"], mine[sched.OPEN + 3]["all"]) == (0.0, 0.0)
    # ... and order 2's own what-if is worked out the same way.
    theirs = {row["target"]: row for row in options[2]}
    assert theirs[sched.OPEN]["all"] == mine[sched.OPEN + 1]["all"]


# --- what the independent check of 2026-12-20 found -----------------------------


def _plan_figures(plan) -> dict:
    return {
        type_id: (
            item.target_stock_qty, item.deficit_qty, item.recommended_build_qty,
            item.recommended_buy_qty, item.low_stock, item.install_runs,
        )
        for type_id, item in plan.items.items()
    }


@pytest.mark.parametrize("starved, far", [(False, True), (True, True), (False, False)])
def test_an_orders_ships_are_no_chain_stock_of_the_row_that_holds_them(
    conn, ref, starved, far, monkeypatch
):
    """Ruling E, checked. A Hulk line's chain draws Covetors. Order A's
    four Covetors were started by run 1, which is executed, and now
    stand in the hangar beside the line's own. No job may draw them
    (they are A's ships) — and they are not the Covetor row's stock
    either: the run plans exactly as it does with the four handed over
    and gone. Counted as the row's stock while nothing could draw them,
    the Hulk line neither used them nor re-made what they stood in for,
    and the row never read low — `starved`: with eight slots, all taken
    by the Hulk jobs, and no market to fall back on, no Covetor is made
    this run, and the row reads low where the line's own stock is; the
    four ships do not hide it.

    `far`: whether another order line is still owed a hull. It makes no
    difference (second check 2026-12-20): with every line started there
    is no order context, and the ships went back to being the row's
    stock until the order was marked delivered."""
    conn.execute("UPDATE settings SET input_purchase_margin = 0")
    snap, hulk = g._steady_hulk(conn, ref)
    covetor = ref.type_id("Covetor")
    a = add_order(conn, ref, "Covetor", 4, 1, name="A", blueprint_mode="bpo")
    if far:
        add_order(conn, ref, "Zealot", 1, 9, name="Far")  # (a line still owed a hull)
    first = engine.plan_index_run(conn, ref, snap)
    _window(conn, first, "2026-11-01 00:00:00", "2026-11-20 00:00:00")
    store.save_industry_jobs(
        conn,
        [
            {"job_id": n, "type_id": covetor, "activity_id": MFG,
             "start_date": "2026-11-19T10:00:00Z", "runs": 1, "units": 1,
             "status": "active"}
            for n in (1, 2, 3, 4)
        ],
        pulled_at="2026-11-21 00:00:00",
    )
    assert engine.order_started(conn) == {a: 4}
    need = first.items[covetor].cycle_need_qty
    # The Hulk line's own Covetor stock: at target — or, starved, so
    # much that it ends the run below one cycle's need by itself and
    # would not with four more.
    own = 2 * need - 4 if starved else snap.on_hand.get(covetor, 0)
    assert own > 0 and need > 4

    def second(extra):
        s = g.snapshot(ref, mfg=8) if starved else g.snapshot(ref)
        if starved:
            s.prices = s.adjusted_prices = FairValuePrices(ref, {covetor: None})
        s.on_hand = {**snap.on_hand, covetor: own + extra}
        return engine.plan_index_run(conn, ref, s, persist=False)

    # (the schedule hands the ships to its spare estimate as well)
    handed = []
    estimate = engine._standard_draw

    def spy(conn_, ref_, merged, window, stock_of=None, ships=None):
        handed.append(ships)
        return estimate(conn_, ref_, merged, window, stock_of, ships)

    monkeypatch.setattr(engine, "_standard_draw", spy)
    held = second(4)
    assert (held.orders is not None) is far
    assert handed == ([{covetor: 4}] if far else [])
    row = held.items[covetor]
    assert row.order_ships_qty == 4
    assert (engine._job_stock(row), engine._chain_stock(row)) == (own, own)
    # Handed over: A is delivered, its four hulls have left the hangar.
    store.update_special_order(
        conn, store.special_order_line(conn, a)["order_id"], status="delivered"
    )
    conn.commit()
    gone = second(0)
    assert gone.items[covetor].order_ships_qty == 0
    assert _plan_figures(held) == _plan_figures(gone)
    if starved:
        assert held.items[hulk].runs_allocated == need == 8
        assert (row.recommended_build_qty, row.recommended_buy_qty) == (0, 0)
        assert row.low_stock is True
    else:
        assert held.items[hulk].install_runs == held.items[hulk].runs_allocated > 0


def test_a_finals_free_stock_leaves_out_the_orders_ships(ref):
    """... and on a pipeline's FINAL that another line's chain draws:
    the free stock its component share is netted against — and its
    low-stock test reads — is without the open orders' ships from
    executed runs. The hulls credited to a due line this cycle are in
    the wave's own credit already, and are not taken off twice."""
    final = engine.PlanItem(
        type_id=1, name="Hull", item_class="t1_hulls", depth=0,
        blueprint_id=1, activity_id=MFG, portion_size=1,
    )
    final.requested_qty = 8
    final.on_hand_qty, final.in_progress_qty = 10, 0
    assert engine._final_wave(ref, final) == (0, 8, 10)
    final.order_ships_qty = 4  # an open order's, from an executed run
    assert engine._final_wave(ref, final) == (0, 8, 6)
    # An order due on the row with two of its hulls installed this
    # cycle (in flight): ships = the four from before + the two credited.
    final.order_qty, final.installed_qty = 3, 2
    final.in_progress_qty, final.order_ships_qty = 2, 6
    credit, left, free = engine._final_wave(ref, final)
    assert (credit, left, free) == (2, 9, 12 - 2 - 4)


def test_hulls_started_early_for_a_line_not_yet_due_are_its_orders_ships(conn, ref):
    """Ruling E, checked. Two Zealot jobs went in during run 1 for a line
    due in run 3. Run 2 cannot settle them (the line says so) — but they
    are that order's ships all the same: off the pools, and no job may
    draw them. Once the line is due they are credited as installed, and
    reserved there — once."""
    line, zealot, snap = _early_zealots(conn, ref, target=3)
    ctx = engine._order_context(conn, ref, 2)
    assert (ctx.ships, ctx.early) == ({zealot: 2}, {})
    plan = engine.plan_index_run(
        conn, ref, snap, persist=False, cycle_cut="2026-11-10 00:00:00"
    )
    assert plan.orders.ships == {zealot: 2}
    row = plan.items[zealot]
    assert (row.in_progress_qty, row.order_ships_qty, engine._job_stock(row)) == (2, 2, 0)

    store.update_special_order(
        conn, store.special_order_line(conn, line)["order_id"], target_run_number=2
    )
    conn.commit()
    ctx = engine._order_context(conn, ref, 2)
    assert (ctx.ships, ctx.early) == ({}, {zealot: 2})
    plan = engine.plan_index_run(
        conn, ref, snap, persist=False, cycle_cut="2026-11-10 00:00:00"
    )
    row = plan.items[zealot]
    assert (row.installed_qty, row.order_ships_qty, engine._job_stock(row)) == (2, 2, 0)


def test_a_late_orders_own_index_is_the_schedule_as_it_stands():
    """Ruling D, checked. An order whose target has passed is scheduled
    in the run being planned — AHEAD of that run's own lines, whatever
    its age. Its what-if row for that index is the schedule as it
    stands: re-targeted to the open run it queued behind the older
    order there, lost the stock to it, and the row the page marks "now"
    read 3,600 ISK forced where the schedule forces nothing on it."""
    late = sched.line(sched.OPEN - 1, line_id=2)   # order 2, newer, late
    older = sched.line(sched.OPEN, line_id=1)      # order 1, due now
    ctx = SimpleNamespace(
        run_number=sched.OPEN,
        lines=[
            {"line_id": 2, "order_id": 2, "order_status": "open"},
            {"line_id": 1, "order_id": 1, "order_status": "open"},
        ],
    )
    pool = sched.pools(free={sched.COMP: 6})
    real = orders.schedule(
        [late, older], sched.OPEN, pool.copy(), sched.PRICES.get, sched.CHAIN.get
    )
    assert (real.lines[2].forced_isk, real.lines[1].forced_isk) == (0.0, 6 * 600.0)
    options = engine._order_target_options(
        ctx, [late, older], lambda standing: pool.copy(), {},
        sched.PRICES.get, sched.CHAIN.get,
    )
    now = {row["target"]: row for row in options[2]}[sched.OPEN]
    assert (now["own"], now["all"], now["stock"]) == (0.0, 6 * 600.0, 6 * 400.0)
    # ... and the older order's row for the same index is that schedule too.
    theirs = {row["target"]: row for row in options[1]}[sched.OPEN]
    assert (theirs["own"], theirs["all"], theirs["stock"]) == (6 * 600.0, 6 * 600.0, 0.0)
    # Moved on from the open run, the late order does queue by its index.
    later = {row["target"]: row for row in options[2]}[sched.OPEN + 1]
    assert later["stock"] == 0.0


def test_the_what_if_marks_a_late_orders_row_and_measures_from_it():
    """The page side of the same: an order at index 3 with run 4 open is
    scheduled in run 4 — that row is "now", and every Change is against
    it."""
    rows = [
        {"target": 4, "own": 5.0, "all": 50.0, "stock": 1.0, "stock_all": 2.0},
        {"target": 5, "own": 2.0, "all": 30.0, "stock": 0.0, "stock_all": 0.0},
    ]
    order = {"status": "open", "target_run_number": 3, "target_options": json.dumps(rows)}
    view = web._target_options_view(order)
    assert [(r["target"], r["current"], r["change"]) for r in view] == [
        (4, True, 0.0), (5, False, -20.0),
    ]
    on_time = web._target_options_view({**order, "target_run_number": 5})
    assert [(r["target"], r["current"], r["change"]) for r in on_time] == [
        (4, False, 20.0), (5, True, 0.0),
    ]
    assert web._target_options_view({**order, "status": "delivered"}) == []


def _ready_run(client, ref):
    """An open run whose plan counts on build-ahead items: (run id, its
    rows, the rows the list brings units on)."""
    run_id = _plan(client)
    _add(client, ref, "Hulk", 3, target=1)
    assert _plan(client, mode="stock") == run_id
    c = _state()
    rows = _run_rows(c, ref, run_id)
    c.close()
    ready = [r for r in rows if r["order_ready_qty"]]
    assert ready
    return run_id, rows, ready


def _buy_row(page, type_id) -> str:
    start = page.index(f'id="t{type_id}"')
    return page[start:page.index("</tr>", start)]


def test_an_executed_run_says_what_its_plan_counted_on(seeded_client, ref):
    """Check of 2026-12-20. Once the run is executed the list has moved
    on to the next index: the Buy tab's line, its row badges and the run
    page's tile are a record — what the plan counted on, in the past
    tense, with nothing to do and no link."""
    run_id, _rows, ready = _ready_run(seeded_client, ref)
    # (a purchase on a row only the list brings puts that row on the tab)
    only = next(r for r in ready if not r["recommended_buy_qty"])
    c = _state()
    store.add_purchase(c, run_id, only["type_id"], "hub", 1, only["price_snapshot"] or 1.0)
    c.commit()
    c.close()
    live = _text(seeded_client.get(f"/runs/{run_id}?view=buy"))
    badge, = re.findall(
        r'title="([^"]*)">\+[\d,]+ to have ready</span>', _buy_row(live, only["type_id"])
    )
    assert "are needed for special orders" in badge and "buy them from that list" in badge
    note = re.search(r'<p class="muted" id="order-ready">(.*?)</p>', live, re.S).group(1)
    assert "#prebuild" in note and "buy them from that list" in " ".join(note.split())
    figure = seeded_client.application.jinja_env.filters["isk_short"](
        sum(r["order_ready_qty"] * (r["price_snapshot"] or 0.0) for r in ready)
    )
    assert f"about {figure} ISK at this plan's prices" in " ".join(
        re.sub(r"<[^>]+>", " ", note).split()
    )
    panel = " ".join(_text(seeded_client.get(f"/runs/{run_id}")).split())
    assert 'data-key="short-on-stock"' in panel
    assert "with what the special orders have to have ready" in panel
    assert "together with the Special Orders tab's To have ready list" in panel
    assert "the special orders have to have ready (the Special Orders tab's list)" in panel

    assert seeded_client.post(f"/runs/{run_id}/complete").status_code == 302
    done = _text(seeded_client.get(f"/runs/{run_id}?view=buy"))
    note = re.search(r'<p class="muted" id="order-ready">(.*?)</p>', done, re.S).group(1)
    words = " ".join(re.sub(r"<[^>]+>", " ", note).split())
    count = f"{len(ready)} item{'s' if len(ready) != 1 else ''} for special orders"
    assert count in words and "not on this list" in words
    assert ("were" if len(ready) != 1 else "was") in words
    assert "This plan counted on them" in words
    assert "href" not in note and "buy them from that list" not in words
    # ... the row badges are a record too,
    badge, = re.findall(
        r'title="([^"]*)">\+[\d,]+ to have ready</span>', _buy_row(done, only["type_id"])
    )
    assert "were needed for special orders" in badge and "buy them" not in badge
    built = re.search(
        r'<span class="badge" title="([^"]*)">built</span>', _buy_row(done, only["type_id"])
    ).group(1)
    assert "a special order needed beyond that were on" in built

    page = _text(seeded_client.get(f"/runs/{run_id}"))
    # ... and so is the short-on-stock panel, where the run has one.
    words = " ".join(page.split())
    assert 'data-key="short-on-stock"' in words
    assert "with what the special orders had to have ready" in words
    assert "together with what the special orders had on their To have ready list" in words
    assert "have to have ready —" not in words
    assert "the special orders had to have ready (their To have ready list for this index)" in words
    assert "have to have ready (the Special Orders tab" not in words
    stat = re.search(
        r'<span class="label">To have ready</span>\s*<span class="value"\s+title="([^"]*)">'
        r"(\d+)</span>", page,
    )
    assert stat and int(stat.group(2)) == len(ready)
    assert "counted on them" in stat.group(1) and "build them ahead" not in stat.group(1)
    assert "special orders had to have ready" in page


def test_the_buy_tabs_note_stands_where_the_tab_has_no_row(seeded_client, ref):
    """Check of 2026-12-20: with nothing of its own to list — every other
    input in stock, nothing bought yet — the Buy tab said "Nothing to
    buy on this run" and not a word about the items the plan counts on
    from the build-ahead list."""
    run_id, _rows, ready = _ready_run(seeded_client, ref)
    c = _state()
    store.delete_run_purchases(c, run_id)
    c.execute(
        "UPDATE index_run_item SET recommended_buy_qty = 0, compressed_covered_qty = 0 "
        "WHERE index_run_id = ?", (run_id,),
    )
    c.commit()
    c.close()
    page = _text(seeded_client.get(f"/runs/{run_id}?view=buy"))
    assert "Nothing to buy on this run" in page
    note = re.search(r'<p class="muted" id="order-ready">(.*?)</p>', page, re.S)
    assert note and f"{len(ready)} item" in " ".join(note.group(1).split())


def test_a_row_whose_order_units_are_all_on_the_list_says_so(seeded_client, ref):
    """Check of 2026-12-20. A row the Buy list buys nothing on, with a
    purchase on record, is on the tab: its badges said "the plan builds
    N of this item and buys the rest — a special order buys part of it"
    beside "the plan no longer buys this item". The order's units of it
    are on the build-ahead list: the row says that, and names them."""
    run_id, _rows, ready = _ready_run(seeded_client, ref)
    only = next(r for r in ready if not r["recommended_buy_qty"])
    c = _state()
    store.add_purchase(c, run_id, only["type_id"], "hub", 1, only["price_snapshot"] or 1.0)
    c.commit()
    c.close()
    row = _buy_row(_text(seeded_client.get(f"/runs/{run_id}?view=buy")), only["type_id"])
    assert f"+{only['order_ready_qty']:,} to have ready" in row
    assert "not on the buy list" in row
    built = re.search(r'<span class="badge" title="([^"]*)">built</span>', row).group(1)
    assert "buys the rest" not in built and "buys part of it" not in built
    assert f"the {only['order_ready_qty']:,} a special order needs beyond that are on" in built
    assert "To have ready list, not bought here" in built
    assert "bought or built ahead" in built
    assert "is in the Purchased total" in built


def test_the_list_names_what_is_already_in_build(seeded_client, ref):
    """Check of 2026-12-20. What a job started this cycle is bringing is
    off the build-ahead list (engine: _order_prebuild's `in_build`) — and
    named under it, or an item being built ahead would vanish from the
    page the moment its job went in."""
    run_id, _rows, ready = _ready_run(seeded_client, ref)
    page = _text(seeded_client.get("/orders"))
    assert 'id="prebuild-in-build"' not in page
    c = _state()
    plan = store.order_prebuild(c)
    item = plan["short"][0]
    plan["in_build"] = [{"type_id": item["type_id"], "qty": 7}]
    plan.pop("computed_at")
    store.write_order_prebuild(c, plan)
    c.commit()
    assert web._order_in_build_view(c, ref) == [
        {"name": ref.type_info(item["type_id"]).name, "qty": 7}
    ]
    c.close()
    page = _text(seeded_client.get("/orders"))
    note = re.search(r'<p class="muted" id="prebuild-in-build">(.*?)</p>', page, re.S).group(1)
    words = " ".join(re.sub(r"<[^>]+>", " ", note).split())
    assert f"7 {ref.type_info(item['type_id']).name}" in words
    assert "already on the way" in words
    # A list with nothing left short but items in build is kept. It says
    # there is nothing left to GET — never that the index runs can make
    # everything in time, right above the items being built ahead
    # because they cannot (second check 2026-12-20) — and names them, in
    # name order.
    # (two items whose order by name is not their order by type id, by
    # the stored list's order, or by the length of the name)
    names = {
        row["type_id"]: ref.type_info(row["type_id"]).name for row in plan["short"]
    }
    early, late = next(
        (a, b) for a in names for b in names
        if names[a] < names[b] and len(names[a]) < len(names[b]) and a > b
    )
    c = _state()
    store.write_order_prebuild(
        c, {**plan, "short": [], "in_build": [
            {"type_id": late, "qty": 7}, {"type_id": early, "qty": 3},
        ]},
    )
    c.commit()
    assert web._order_prebuild_view(c, ref, {}) is None
    assert web._order_in_build_view(c, ref) == [
        {"name": names[early], "qty": 3}, {"name": names[late], "qty": 7},
    ]
    c.close()
    page = " ".join(_text(seeded_client.get("/orders")).split())
    assert "nothing left to get: 2 items the index runs cannot make in time are already in build" in page
    assert "is being built ahead already" in page
    assert "nothing has to be bought or built ahead" not in page
    assert "can be built or drawn from stock in time" not in page
    assert 'id="prebuild-in-build"' in page


# --- what the second check of 2026-12-20 found ---------------------------------


def test_a_stage_the_pipelines_also_make_is_sized_as_their_row_installs_it(conn, ref):
    """A Hulk is built from a Covetor, and a Covetor pipeline builds on
    one-run copies (Runs / BPC 1). An order for six Hulks two runs out
    has a Covetor stage on that pipeline's row: the row installs it as
    six one-run jobs, so the schedule sizes it that way — the jobs it
    asks slots for, and what those jobs draw with the game's once-per-job
    rounding. Sized at the time window alone (one job of six runs) the
    schedule built fewer of a Covetor's inputs than the jobs then drew:
    on the user's orders one Nidhoggur of 60 and one Zirnitra of 100
    started a run late for want of three components."""
    covetor = ref.type_id("Covetor")
    g.add_pipeline(conn, ref, "Covetor", 6, runs_per_bpc=1)
    line = add_order(conn, ref, "Hulk", 6, 3, **COPIES)
    plan = engine.plan_index_run(conn, ref, g.snapshot(ref), persist=False)
    stage, = [s for s in stages(plan, line, orders.ROLE_BUILD) if s.type_id == covetor]
    assert (stage.run, stage.need_run, stage.qty) == (2, 3, 6)
    assert (stage.runs, stage.jobs) == (6, 6)
    assert plan.items[covetor].bpc_runs_limit == 1
    # ... and the six jobs are the slots the orders take in that run.
    assert plan.orders.schedule.jobs_by_run()[(2, MFG)] >= 6
    # Without a pipeline's row the stage is the order's alone: the window.
    conn.execute("DELETE FROM pipeline")
    conn.commit()
    alone = engine.plan_index_run(conn, ref, g.snapshot(ref), persist=False)
    stage, = [s for s in stages(alone, line, orders.ROLE_BUILD) if s.type_id == covetor]
    assert (stage.runs, stage.jobs) == (6, 1)


def test_the_spare_estimate_leaves_the_orders_ships_out_too(conn, ref):
    """What is SPARE is what the run's standard jobs leave (_standard_draw).
    A stage a pipeline's chain makes — the Covetor under the Hulk line —
    is sized there without the open orders' ships standing in its stock,
    as the plan itself now sizes it: with them in, the estimate built four
    Covetors fewer than the plan does, and the minerals of those four read
    spare."""
    snap, _hulk = g._steady_hulk(conn, ref)
    plan = engine.plan_index_run(conn, ref, snap, persist=False)
    covetor = ref.type_id("Covetor")
    window = engine._job_windower(conn, ref)
    found = {t: i.on_hand_qty + i.in_progress_qty for t, i in plan.items.items()}
    stock_of = lambda type_id, _units: found[type_id]  # noqa: E731
    plain = engine._standard_draw(conn, ref, plan.items, window, stock_of)
    assert engine._standard_draw(conn, ref, plan.items, window, stock_of, {}) == plain
    reserved = engine._standard_draw(conn, ref, plan.items, window, stock_of, {covetor: 4})
    row = plan.items[covetor]
    draw_of = engine._draw_calculator(conn, ref)
    need = row.target_stock_qty + row.cycle_need_qty - found[covetor]
    more = {
        t: q - draw_of(row, need, 1).get(t, 0)
        for t, q in draw_of(row, need + 4, 1).items()
    }
    assert more and all(q > 0 for q in more.values())
    assert {t: reserved[t] - plain.get(t, 0) for t in more} == more
    assert {t: q for t, q in reserved.items() if t not in more} == {
        t: q for t, q in plain.items() if t not in more
    }


@pytest.mark.parametrize("due", [False, True])
def test_a_bought_hull_types_purchase_leaves_the_orders_ships_out(conn, ref, due):
    """T1 hulls are on the production blacklist: the Hulk line BUYS its
    Covetors. Order A's four Covetors were started by run 1, which is
    executed, and stand in the hangar. No job may draw them (they are
    A's ships), so the purchase that feeds the Hulk jobs is sized
    without them — as it is with the four handed over and gone. Counted
    as stock the Buy list was four Covetors short, and the Hulk line
    with it. `due`: with another order's Covetors due in this run the
    row is the one that order builds on (order_std_bought): the same."""
    conn.execute("UPDATE settings SET input_purchase_margin = 0")
    store.set_blacklist_categories(
        conn, store.blacklist_categories(conn) | {"t1_hulls"}
    )
    conn.commit()
    snap, hulk = g._steady_hulk(conn, ref)
    covetor = ref.type_id("Covetor")
    snap.on_hand[covetor] = 0  # bought just in time: none at plan time
    a = add_order(conn, ref, "Covetor", 4, 1, name="A", blueprint_mode="bpo")
    add_order(conn, ref, "Zealot", 1, 9, name="Far")  # (an open line still owed a hull)
    if due:
        add_order(conn, ref, "Covetor", 2, 2, name="Next", blueprint_mode="bpo")
    first = engine.plan_index_run(conn, ref, snap)
    _window(conn, first, "2026-11-01 00:00:00", "2026-11-20 00:00:00")
    store.save_industry_jobs(
        conn,
        [
            {"job_id": n, "type_id": covetor, "activity_id": MFG,
             "start_date": "2026-11-19T10:00:00Z", "runs": 1, "units": 1,
             "status": "active"}
            for n in (1, 2, 3, 4)
        ],
        pulled_at="2026-11-21 00:00:00",
    )
    assert engine.order_started(conn) == {a: 4}

    def second(extra):
        s = g.snapshot(ref)
        s.on_hand = {**snap.on_hand, covetor: extra}
        return engine.plan_index_run(conn, ref, s, persist=False)

    held = second(4)
    row = held.items[covetor]
    assert row.order_ships_qty == 4 and row.order_std_bought is due
    # Eight Hulks draw eight Covetors: all of them bought, none taken
    # from the four in the hangar.
    assert row.recommended_buy_qty == 8
    assert held.items[hulk].install_runs == held.items[hulk].runs_allocated == 8
    store.update_special_order(
        conn, store.special_order_line(conn, a)["order_id"], status="delivered"
    )
    conn.commit()
    gone = second(0)
    assert gone.items[covetor].order_ships_qty == 0
    assert _plan_figures(held) == _plan_figures(gone)


def test_a_delivered_orders_early_hulls_are_no_ships(conn, ref):
    """Ruling E's guard on the early hulls, the other way round: the
    line is not yet due, its order is marked DELIVERED and the open run
    still carries it. Nothing of a delivered order is a ship — the two
    Zealots are stock a job may draw."""
    line, zealot, snap = _early_zealots(conn, ref, target=3)
    plan = engine.plan_index_run(conn, ref, snap, cycle_cut="2026-11-10 00:00:00")
    assert plan.orders.ships == {zealot: 2}
    store.update_special_order(
        conn, store.special_order_line(conn, line)["order_id"], status="delivered"
    )
    conn.commit()
    ctx = engine._order_context(conn, ref, 2)
    assert line in ctx.outstanding  # the open run keeps what it lists for it
    assert (ctx.ships, ctx.early, ctx.early_lines) == ({}, {}, {line: 2})
    again = engine.plan_index_run(
        conn, ref, snap, replace_index_run_id=plan.index_run_id,
        cycle_cut="2026-11-10 00:00:00",
    )
    row = again.items[zealot]
    assert (row.order_ships_qty, engine._job_stock(row)) == (0, 2)


def _esi_shows(on_hand, in_progress) -> None:
    """An ESI update made after every Mark executed so far."""
    c = _state()
    snapshot_id = store.save_esi_snapshot(c, dict(on_hand), dict(in_progress), {}, 0.0, 0.0)
    c.execute(
        "UPDATE esi_snapshot SET fetched_at = '2099-01-01 00:00:00' WHERE snapshot_id = ?",
        (snapshot_id,),
    )
    c.commit()
    c.close()


def _order_header(page, order_id) -> str:
    start = page.index(f'id="order-{order_id}"')
    return page[start:page.index("</summary>", start)]


def test_an_open_order_whose_hulls_have_left_the_hangar_says_so(seeded_client, ref):
    """Second check (2026-12-20). An order's started hulls are set aside
    for it until it is marked delivered (ruling E). Handed over and not
    marked, they went on being reserved: no job may draw that many of
    the type, another order's line that needs them waits, and the row
    makes them again (40 Archons, some 60B, on the user's orders) — and
    no page said so. The order says it, from what the last ESI update
    shows; and "mark delivered" asks first while its hulls are still in
    build (delivered means handed over: from then on they are stock)."""
    covetor = ref.type_id("Covetor")
    first = _add(seeded_client, ref, "Covetor", 2, name="Ann", target=1)
    second = _add(seeded_client, ref, "Covetor", 2, name="Bob", target=1)
    run_id = _plan(seeded_client)
    assert seeded_client.post(f"/runs/{run_id}/complete").status_code == 302
    c = _state()
    assert engine.order_started(c) == {first: 2, second: 2}
    ann, bob = (store.special_order_line(c, line)["order_id"] for line in (first, second))
    c.close()

    def headers():
        page = _text(seeded_client.get("/orders"))
        return _order_header(page, ann), _order_header(page, bob), page

    # No ESI update since Mark executed: nothing to read the hangar from.
    a, b, page = headers()
    assert "not in the hangar" not in page and "still in build" not in page

    # All four in build: nothing is missing — and delivering asks first.
    _esi_shows({}, {covetor: 4})
    a, b, page = headers()
    assert "not in the hangar" not in page
    assert page.count("this order’s hulls still in build: 2 Covetor") == 2
    # ... asked through the app's own dialog: window.confirm() is answered
    # "no" unasked in an embedded browser, and the button then did nothing.
    assert page.count('data-confirm="The last ESI update shows jobs') == 2
    assert "return confirm(" not in page

    # Built and in the hangar: nothing to say.
    _esi_shows({covetor: 4}, {})
    a, b, page = headers()
    assert "not in the hangar" not in page and "still in build" not in page

    # Three in the hangar, two Covetors in build somewhere: with no job
    # record for the sitting the hangar is counted first — one of the
    # four can be in build, and each order may be the one it is.
    _esi_shows({covetor: 3}, {covetor: 2})
    a, b, page = headers()
    assert "not in the hangar" not in page
    assert page.count("this order’s hulls still in build: 1 Covetor") == 2

    # Two have left. WHOSE cannot be known — the hulls of two orders are
    # the same item (fifth check 2026-12-20: three rules in a row for
    # crediting them to one order each told some order its hulls had
    # left while they stood in the hangar). Both say it, and name the
    # other.
    _esi_shows({covetor: 2}, {})
    a, b, page = headers()
    for header, order_id, other in ((a, ann, "Bob"), (b, bob, "Ann")):
        # ...in the badge's own words, not only its tooltip: neither
        # order is told that ITS hulls have left.
        assert (
            f"at least 2 hulls missing from the hangar — this order’s or {other}’s?"
        ) in header
        assert "hangar — delivered?" not in header
        assert f'class="badge warn" id="ships-gone-{order_id}"' in header
        assert f"short of 2 Covetor (this order's or {other}'s" in header
        assert "mark THAT order delivered" in header

    # One more gone: whoever the one in the hangar belongs to, one of
    # each order's two is missing — the badge says what is sure.
    _esi_shows({covetor: 1}, {})
    a, b, page = headers()
    for header, order_id, other in ((a, ann, "Bob"), (b, bob, "Ann")):
        # Sixth check (2026-12-20): a floor, in so many words — "1 to 2"
        # read two as the most that can have left (a pipeline's own hull
        # of the type in the hangar hides a missing one).
        assert '">at least 1 hull not in the hangar — delivered?</span>' in header
        assert f'class="badge bad" id="ships-gone-{order_id}"' in header
        assert (
            "short of 2 Covetor (at least 1 of them this order's; the rest "
            f"this order's or {other}'s"
        ) in header
        assert "— at least: other hulls of the type standing in the hangar" in header

    # None left: every hull each order has out of its jobs is gone —
    # the one case the count is exact.
    _esi_shows({}, {})
    a, b, page = headers()
    for header in (a, b):
        assert '">2 hulls not in the hangar — delivered?</span>' in header
    _esi_shows({covetor: 1}, {})

    # Marked delivered, the order reserves nothing and says nothing.
    resp = seeded_client.post(
        f"/orders/{bob}", data={"name": "Bob", "status": "delivered"},
        follow_redirects=True,
    )
    assert resp.status_code == 200
    a, b, page = headers()
    assert '">at least 1 hull not in the hangar — delivered?</span>' in a
    assert "short of 1 Covetor — at least:" in a  # (nobody to share it with)
    assert "not in the hangar" not in b


def test_a_rows_tag_names_the_units_a_job_is_already_bringing(seeded_client, ref):
    """Second check (2026-12-20). The list drops what a job started this
    cycle is bringing and names it as in build; the row's tag went on
    saying "N to have ready for it — on the Special Orders tab's list
    (buy them or build them ahead)". The tag says where the units are."""
    run_id, _rows, ready = _ready_run(seeded_client, ref)
    only = next(
        r for r in ready if not r["recommended_buy_qty"] and r["order_ready_qty"] >= 2
    )
    qty = only["order_ready_qty"]
    c = _state()
    plan = store.order_prebuild(c)
    plan.pop("computed_at")

    def words(in_build):
        store.write_order_prebuild(c, {**plan, "in_build": in_build})
        c.commit()
        tag, = web._order_tags(c, run_id)[only["type_id"]]
        return tag["words"]

    said = words([])
    assert f"{qty:,} to have ready for it" in said and "in build for it" not in said
    said = words([{"type_id": only["type_id"], "qty": qty}])
    assert f"{qty:,} in build for it" in said
    assert "off the Special Orders tab's list" in said
    assert "to have ready for it" not in said and "buy them or build them ahead" not in said
    said = words([{"type_id": only["type_id"], "qty": 1}])
    assert "1 in build for it" in said and f"{qty - 1:,} to have ready for it" in said
    # A list for another index says nothing about this run's rows.
    store.write_order_prebuild(
        c, {**plan, "run_number": plan["run_number"] + 1,
            "in_build": [{"type_id": only["type_id"], "qty": qty}]},
    )
    c.commit()
    tag, = web._order_tags(c, run_id)[only["type_id"]]
    assert "in build for it" not in tag["words"]
    c.close()


def test_one_item_to_have_ready_is_it_not_them(seeded_client, ref):
    """Second check (2026-12-20): with exactly one item left on the list
    the pages read "1 item ... cannot make them in time, so they are on"."""
    run_id, _rows, ready = _ready_run(seeded_client, ref)
    keep = ready[0]["type_id"]
    c = _state()
    c.execute(
        "UPDATE index_run_item SET order_ready_qty = NULL, order_ready_hub_qty = NULL, "
        "order_ready_structure_qty = NULL, order_ready_unfilled_qty = NULL "
        "WHERE index_run_id = ? AND type_id != ?",
        (run_id, keep),
    )
    c.commit()
    c.close()

    def note(page):
        found = re.search(r'<p class="muted" id="order-ready">(.*?)</p>', page, re.S).group(1)
        return " ".join(re.sub(r"<[^>]+>", " ", found).split())

    live = note(_text(seeded_client.get(f"/runs/{run_id}?view=buy")))
    assert "1 item for special orders is not on this list" in live
    assert "cannot make it in time, so it is on" in live
    assert "buy it from that list, or build it ahead" in live
    assert "counts on it being in the hangar" in live
    assert "them" not in live and "they" not in live
    page = " ".join(_text(seeded_client.get(f"/runs/{run_id}")).split())
    assert "The 1 item the special orders have to have ready by this index is not in it" in page
    assert "It is on the Special Orders tab" in page
    assert "buy it from that list, or build it ahead. The jobs below count on it" in page

    assert seeded_client.post(f"/runs/{run_id}/complete").status_code == 302
    done = note(_text(seeded_client.get(f"/runs/{run_id}?view=buy")))
    assert "1 item for special orders was not on this list" in done
    assert "could not make it in time, so it was on" in done
    assert "counted on it being in the hangar" in done
    page = " ".join(_text(seeded_client.get(f"/runs/{run_id}")).split())
    assert "The 1 item the special orders had to have ready by this index is not in it" in page
    assert "It was on the Special Orders tab's To have ready list" in page
    assert "the jobs below counted on it" in page


def test_the_deficit_dialog_is_told_the_orders_ships(seeded_client, ref):
    """Second check (2026-12-20). An open order's hulls on a row are no
    stock of the row: its deficit is sized without them — and the dialog
    that explains a deficit could not say why on hand and in jobs did
    not add up to it. The ships are kept on the run's row and handed to
    the dialog; a final's excess over its wave names the order's hold
    before it calls anything "other pipelines' draw"."""
    covetor = ref.type_id("Covetor")
    _add(seeded_client, ref, "Covetor", 2, name="Ann", target=1)
    run_id = _plan(seeded_client)
    assert seeded_client.post(f"/runs/{run_id}/complete").status_code == 302
    _esi_shows({covetor: 2}, {})
    run_id = _plan(seeded_client)
    c = _state()
    row = c.execute(
        "SELECT on_hand_qty, order_ships_qty FROM index_run_item "
        "WHERE index_run_id = ? AND type_id = ?", (run_id, covetor),
    ).fetchone()
    others = c.execute(
        "SELECT COUNT(*) FROM index_run_item WHERE index_run_id = ? "
        "AND type_id != ? AND order_ships_qty IS NOT NULL", (run_id, covetor),
    ).fetchone()[0]
    c.close()
    assert (row["on_hand_qty"], row["order_ships_qty"], others) == (2, 2, 0)
    page = _text(seeded_client.get(f"/runs/{run_id}"))
    button = re.search(r"<button[^>]*data-name=\"Covetor\"[^>]*>", page, re.S).group(0)
    # (the row is sized without the two: target + one cycle's draw, whole)
    figures = {
        key: int(re.search(rf'data-{key}="(\d+)"', button).group(1))
        for key in ("target", "need", "onhand", "injobs", "deficit", "ships")
    }
    assert (figures["onhand"], figures["injobs"], figures["ships"]) == (2, 0, 2)
    assert figures["deficit"] == figures["target"] + figures["need"]
    assert page.count('data-ships="0"') > 5
    # No order's job draws anything in this run ...
    assert 'data-orderdraw="1"' not in page and 'data-orderdraw="0"' in button
    # ... where one does — a Hulk order due now draws the Covetors — the
    # dialog is told, so it can say whose draw a row is built for.
    _add(seeded_client, ref, "Hulk", 3, name="Bob", target=2)
    assert _plan(seeded_client, mode="stock") == run_id
    page = _text(seeded_client.get(f"/runs/{run_id}"))
    button = re.search(r"<button[^>]*data-name=\"Covetor\"[^>]*>", page, re.S).group(0)
    assert 'data-orderdraw="1"' in button
    assert 0 < page.count('data-orderdraw="1"') < page.count('data-orderdraw="0"')
    assert "special orders' hulls — not stock" in page
    assert "held for a special order's later job, beyond free stock" in page
    assert "open special orders' own hulls" in page
    # ... and the sentence under a final calls only what is beyond an
    # order's hold "other pipelines' draw".
    assert "const drawn = known ? extra > kept : deficit !== left;" in page
    assert "needs this row to hold, beyond the free stock, is built on top" in page


def test_the_hint_reads_each_lines_hulls_from_the_run_that_started_them(seeded_client, ref):
    """Third check (2026-12-20). Ann's two Covetors were started at
    index 1 and are delivered; Bob's three were started at index 2 and
    are in build. Matched against every Covetor in build, oldest order
    first, Ann was told two of hers were still in build (they were
    Bob's) — the question guarding "mark delivered" on the one order it
    should not stop — and Bob, with all three in build, that two had
    left the hangar. Each line is read from the jobs of the run that
    started its hulls."""
    covetor = ref.type_id("Covetor")
    ann_line = _add(seeded_client, ref, "Covetor", 2, name="Ann", target=1)
    bob_line = _add(seeded_client, ref, "Covetor", 3, name="Bob", target=2)
    first = _plan(seeded_client)
    assert seeded_client.post(f"/runs/{first}/complete").status_code == 302
    second = _plan(seeded_client)
    assert seeded_client.post(f"/runs/{second}/complete").status_code == 302
    c = _state()
    for run_id, opened, done in (
        (first, "2026-11-01 00:00:00", "2026-11-10 00:00:00"),
        (second, "2026-11-10 00:00:00", "2026-11-20 00:00:00"),
    ):
        c.execute(
            "UPDATE index_run SET opened_at = ?, completed_at = ? WHERE index_run_id = ?",
            (opened, done, run_id),
        )

    def jobs(bob_status):
        store.save_industry_jobs(
            c,
            [
                {"job_id": n, "type_id": covetor, "activity_id": MFG,
                 "start_date": "2026-11-09T10:00:00Z", "runs": 1, "units": 1,
                 "status": "delivered"}
                for n in (1, 2)
            ] + [
                {"job_id": n, "type_id": covetor, "activity_id": MFG,
                 "start_date": "2026-11-19T10:00:00Z", "runs": 1, "units": 1,
                 "status": bob_status}
                for n in (3, 4, 5)
            ],
            pulled_at="2026-11-21 00:00:00",
        )
        c.commit()

    jobs("active")
    assert engine.order_started(c) == {ann_line: 2, bob_line: 3}
    ann, bob = (
        store.special_order_line(c, line)["order_id"] for line in (ann_line, bob_line)
    )

    def headers():
        page = _text(seeded_client.get("/orders"))
        return _order_header(page, ann), _order_header(page, bob), page

    # Ann's in the hangar, Bob's in build: only Bob's button asks.
    _esi_shows({covetor: 2}, {covetor: 3})
    a, b, page = headers()
    assert "not in the hangar" not in page
    assert page.count("still in build") == 1
    assert "this order’s hulls still in build: 3 Covetor" in page
    # Ann's handed over: hers are missing — Bob's are where they were.
    _esi_shows({}, {covetor: 3})
    a, b, page = headers()
    assert '">2 hulls not in the hangar — delivered?</span>' in a
    assert "not in the hangar" not in b and page.count("still in build") == 1
    # A pipeline's own Covetors in the hangar stand in for missing ones:
    # the badge says the least that can have left.
    _esi_shows({covetor: 1}, {covetor: 3})
    a, b, page = headers()
    assert '">at least 1 hull not in the hangar — delivered?</span>' in a
    assert "not in the hangar" not in b
    # Bob's delivered too, the job record says so: nothing is in build,
    # whatever else of the type is (a pipeline's jobs of a later run).
    jobs("delivered")
    _esi_shows({covetor: 5}, {covetor: 4})
    a, b, page = headers()
    assert "not in the hangar" not in page and "still in build" not in page
    # Fourth and fifth check (2026-12-20): Ann's two handed over and not
    # marked, Bob's three delivered and standing in the hangar. Two are
    # missing — Ann's, but the hangar cannot say so: each order shows
    # them, up to its own number, and names the other.
    _esi_shows({covetor: 3}, {})
    a, b, page = headers()
    assert "at least 2 hulls missing from the hangar — this order’s or Bob’s?" in a
    assert "short of 2 Covetor (this order's or Bob's" in a
    assert "at least 2 hulls missing from the hangar — this order’s or Ann’s?" in b
    assert "short of 2 Covetor (this order's or Ann's" in b
    # One of the three in the hangar gone as well: were both that are
    # left Bob's, one of his three would still be missing — that much is
    # his for sure. Nothing is sure of Ann's two.
    _esi_shows({covetor: 2}, {})
    a, b, page = headers()
    assert "at least 2 hulls missing from the hangar — this order’s or Bob’s?" in a
    assert '">at least 1 hull not in the hangar — delivered?</span>' in b
    assert (
        "short of 3 Covetor (at least 1 of them this order's; the rest "
        "this order's or Ann's"
    ) in b
    # No Covetor left: all of both are gone — nothing to tell apart.
    _esi_shows({}, {})
    a, b, page = headers()
    assert '">2 hulls not in the hangar — delivered?</span>' in a
    assert "short of 2 Covetor — at least:" in a
    assert '">3 hulls not in the hangar — delivered?</span>' in b
    assert "short of 3 Covetor — at least:" in b
    c.close()


def test_a_line_started_in_two_runs_is_read_run_by_run(seeded_client, ref):
    """Sixth check (2026-12-20). Ann's seven Covetors: four went in at
    index 1 and the three still owed at index 2. Run 1's four are out of
    their jobs — two in the hangar, two handed over — and run 2's three
    are in build. Nothing pinned that the line's two runs are read apart
    (keyed without the run, the older run's "nothing running" was the
    answer for the newer one, and its hulls in build read as gone)."""
    covetor = ref.type_id("Covetor")
    line = _add(seeded_client, ref, "Covetor", 7, name="Ann", target=1)
    ann = _line(line)["order_id"]
    first = _plan(seeded_client)
    assert seeded_client.post(f"/runs/{first}/complete").status_code == 302
    c = _state()
    c.execute(
        "UPDATE index_run SET opened_at = ?, completed_at = ? WHERE index_run_id = ?",
        ("2026-11-01 00:00:00", "2026-11-10 00:00:00", first),
    )

    def jobs(second_status=None):
        store.save_industry_jobs(
            c,
            [
                {"job_id": n, "type_id": covetor, "activity_id": MFG,
                 "start_date": "2026-11-09T10:00:00Z", "runs": 1, "units": 1,
                 "status": "delivered"}
                for n in (1, 2, 3, 4)
            ] + [
                {"job_id": n, "type_id": covetor, "activity_id": MFG,
                 "start_date": "2026-11-19T10:00:00Z", "runs": 1, "units": 1,
                 "status": second_status}
                for n in (5, 6, 7) if second_status
            ],
            pulled_at="2026-11-21 00:00:00" if second_status else "2026-11-11 00:00:00",
        )
        c.commit()

    jobs()
    # Four of the seven went in: the line is owed three, in the open run.
    assert engine.order_started(c) == {line: 4}
    second = _plan(seeded_client)
    assert seeded_client.post(f"/runs/{second}/complete").status_code == 302
    c.execute(
        "UPDATE index_run SET opened_at = ?, completed_at = ? WHERE index_run_id = ?",
        ("2026-11-10 00:00:00", "2026-11-20 00:00:00", second),
    )
    jobs("active")
    assert engine.order_started(c) == {line: 7}
    assert sorted(
        (entry["index_run_id"], entry["started"])
        for entry in engine.order_hull_runs(c) if entry["started"]
    ) == [(first, 4), (second, 3)]

    _esi_shows({covetor: 2}, {covetor: 3})
    page = _text(seeded_client.get("/orders"))
    header = _order_header(page, ann)
    assert '">at least 2 hulls not in the hangar — delivered?</span>' in header
    assert "this order’s hulls still in build: 3 Covetor" in page
    c.close()


def test_a_run_with_no_job_record_beside_one_that_has_it(seeded_client, ref):
    """Sixth check (2026-12-20). Ann's six and Cat's four Covetors went in
    at index 1, which has its job record; Bob's four at index 2, which
    has none (no pull since). What is in build for Bob is what the record
    does not put in run 1 — counted from the record's running jobs, once.
    Netted off the two orders' credits instead (each is given all of its
    run's seven) nothing was left for Bob: his three in build read as
    surely gone, in a red badge."""
    covetor = ref.type_id("Covetor")
    ann_line = _add(seeded_client, ref, "Covetor", 6, name="Ann", target=1)
    cat_line = _add(seeded_client, ref, "Covetor", 4, name="Cat", target=1)
    bob_line = _add(seeded_client, ref, "Covetor", 4, name="Bob", target=2)
    first = _plan(seeded_client)
    assert seeded_client.post(f"/runs/{first}/complete").status_code == 302
    second = _plan(seeded_client)
    assert seeded_client.post(f"/runs/{second}/complete").status_code == 302
    c = _state()
    for run_id, opened, done in (
        (first, "2026-11-01 00:00:00", "2026-11-10 00:00:00"),
        (second, "2026-11-10 00:00:00", "2026-11-20 00:00:00"),
    ):
        c.execute(
            "UPDATE index_run SET opened_at = ?, completed_at = ? WHERE index_run_id = ?",
            (opened, done, run_id),
        )

    def jobs(running):
        # Run 1's ten jobs, `running` of them still active; pulled before
        # run 2 closed, so run 2's window has no record.
        store.save_industry_jobs(
            c,
            [
                {"job_id": n, "type_id": covetor, "activity_id": MFG,
                 "start_date": "2026-11-09T10:00:00Z", "runs": 1, "units": 1,
                 "status": "active" if n <= running else "delivered"}
                for n in range(1, 11)
            ],
            pulled_at="2026-11-11 00:00:00",
        )
        c.commit()

    jobs(0)
    assert engine.order_started(c) == {ann_line: 6, cat_line: 4, bob_line: 4}
    ann, cat, bob = (
        store.special_order_line(c, line)["order_id"]
        for line in (ann_line, cat_line, bob_line)
    )

    def headers():
        page = _text(seeded_client.get("/orders"))
        return {o: _order_header(page, o) for o in (ann, cat, bob)}, page

    # Run 1's ten delivered and in the hangar, Bob's four in build: the
    # hangar's ten are run 1's finished hulls, not Bob's.
    _esi_shows({covetor: 10}, {covetor: 4})
    h, page = headers()
    assert "not in the hangar" not in page and "missing from the hangar" not in page
    assert page.count("still in build") == 1
    assert "this order’s hulls still in build: 4 Covetor" in page

    # Seven of run 1's ten still run; of the three that are out, one is
    # in the hangar and two were handed over. Three of Bob's four are in
    # build and one was handed over: ten in build in all.
    jobs(7)
    _esi_shows({covetor: 1}, {covetor: 10})
    h, page = headers()
    assert 'class="badge bad"' not in h[bob]
    assert "this order’s hulls still in build: 3 Covetor" in page

    # Nine in build and none in the hangar: seven are run 1's by its
    # record, so two of Bob's four are in build and two are gone — not
    # all four in build because nine Covetors are.
    _esi_shows({}, {covetor: 9})
    h, page = headers()
    assert "this order’s hulls still in build: 2 Covetor" in page
    assert '">2 hulls not in the hangar — delivered?</span>' in h[bob]
    c.close()


def _order_section(page, order_id) -> str:
    start = page.index(f'id="order-{order_id}"')
    nxt = page.find('<details class="section" id="order-', start + 1)
    return page[start:nxt if nxt != -1 else len(page)]


_REOPEN = re.compile(
    r'<button class="mini" name="status" value="open"([^>]*)>reopen</button>'
)


def test_a_cancelled_order_shows_what_was_spent_and_reopen_asks_first(seeded_client, ref):
    """User ruling 2026-12-20 (question I: "Yes, books only"), and the
    two fixes that go with it. A cancelled order has no sale: its
    heading showed cost, "profit" and margin all the same (192.6B /
    50.9B on the user's Beyond 1 — or 44.0B and a 453% margin once the
    open run had dropped it). It shows what was spent. And reopening a
    closed order makes the hulls runs started for it its ships again,
    taking them from whatever has planned on them since (+21.1B on the
    user's open run): the button asks first — through the app's own
    dialog, as "mark delivered" now does (both had called
    window.confirm(), which embedded browsers answer "no" unasked)."""
    line = _add(seeded_client, ref, "Covetor", 2, name="Ann", target=1)
    ann = _line(line)["order_id"]
    bob = _line(_add(seeded_client, ref, "Covetor", 1, name="Bob", target=3))["order_id"]
    run_id = _plan(seeded_client)
    assert seeded_client.post(f"/runs/{run_id}/complete").status_code == 302
    c = _state()
    assert engine.order_started(c) == {line: 2}  # (nothing of Bob's is started)
    c.close()

    def save(order_id, name, status):
        resp = seeded_client.post(
            f"/orders/{order_id}", data={"name": name, "status": status},
            follow_redirects=True,
        )
        assert resp.status_code == 200
        return _text(resp)

    page = _text(seeded_client.get("/orders"))
    head = _order_header(page, ann)
    assert "cost " in head and ", profit" in head and "spent " not in head
    assert "submitter.dataset.confirm" in page  # (the guard reads a button's own question)

    # Cancelled: what was spent, no profit. No pipeline makes Covetors
    # in this world, so no pipeline's books move — and the message says
    # that, not the opposite.
    page = save(ann, "Ann", "cancelled")
    assert (
        "its 2 started hulls are on no pipeline's books for the run that started "
        "them: plain hangar stock, in no pipeline's figures"
    ) in page
    assert "now count as the pipelines'" not in page.split("<main", 1)[0]
    head = _order_header(page, ann)
    assert f'spent <span id="spent-{ann}"' in head
    assert ", profit" not in head and "margin <span" not in head
    body = _order_section(page, ann)
    assert "cancelled: no sale, so no line profit" in body
    asks = _REOPEN.search(body).group(1)
    assert 'data-confirm="Runs have already started hulls for this order: 2 Covetor.' in asks
    assert "the pipelines’ counts" not in asks  # (none of them is on a pipeline's books)
    assert "return confirm(" not in page
    # (the line says the same, and claims no pipeline's count for them)
    assert (
        "no pipeline has this hull on its books for the run that started these: "
        "plain hangar stock, in no pipeline's figures"
    ) in body
    assert "these hulls count as the pipeline's" not in body

    # Nothing started for Bob: nothing moves, nothing to ask.
    page = save(bob, "Bob", "cancelled")
    assert "order cancelled — its slots and stock are released" in page
    assert "started hull" not in page.split("<main", 1)[0] and "now count as" not in page
    assert _REOPEN.search(_order_section(page, bob)).group(1) == ""
    # ... and nothing was "spent": no executed run recorded anything for
    # it (the heading read "spent 192.6B estimate" on the user's order
    # cancelled before its first sitting).
    head = _order_header(page, bob)
    assert f'<span id="spent-{bob}"' in head and ">nothing on record</span>" in head
    assert "spent <span" not in head and ">estimate</span>" not in head

    # Reopened and marked delivered instead: the order keeps its figures
    # — and reopening THAT asks too (the hulls would be set aside again).
    save(ann, "Ann", "open")
    page = save(ann, "Ann", "delivered")
    head = _order_header(page, ann)
    assert "cost " in head and ", profit" in head and "spent " not in head
    asks = _REOPEN.search(_order_section(page, ann)).group(1)
    assert "If they were handed over, the plan sets aside hulls that are no longer there" in asks


def test_a_cancelled_line_of_a_pipelines_hull_says_whose_count_it_is_in(seeded_client, ref):
    """Independent check of ruling I's build: the cancelled line's note
    claimed the pipeline's count for every hull — also one no pipeline
    makes (ten Nidhoggurs on the user's order). A Hulk is the seeded
    pipeline's hull: the note says so there, and only there."""
    line = _add(seeded_client, ref, "Hulk", 2, name="Ann", target=1)
    ann = _line(line)["order_id"]
    run_id = _plan(seeded_client)
    assert seeded_client.post(f"/runs/{run_id}/complete").status_code == 302
    resp = seeded_client.post(
        f"/orders/{ann}", data={"name": "Ann", "status": "cancelled"},
        follow_redirects=True,
    )
    page = _text(resp)
    assert (
        "released; its 2 started hulls now count as the pipelines' on the Profit "
        "tab and the Index Runs list"
    ) in page
    body = _order_section(page, ann)
    assert "these hulls count as the pipeline's" in body
    assert "no pipeline has this hull on its books" not in body
    assert "another pipeline shares" not in page
    asks = _REOPEN.search(body).group(1)
    assert (
        "— and of them, 2 leave the pipelines’ counts on the Profit tab and "
        "the Index Runs list"
    ) in asks


def test_a_pipeline_that_did_not_plan_the_run_counts_none_of_its_hulls(seeded_client, ref):
    """Second check of ruling I's build (2026-12-21). "Does a pipeline
    make this hull?" was asked of the pipeline table — so a pipeline
    added after the run (or one paused when it was planned) made the
    page promise the pipeline's count for hulls no Profit card shows.
    It is asked of the run that started them."""
    line = _add(seeded_client, ref, "Covetor", 2, name="Ann", target=1)
    ann = _line(line)["order_id"]
    run_id = _plan(seeded_client)
    assert seeded_client.post(f"/runs/{run_id}/complete").status_code == 302
    c = _state()
    g.add_pipeline(c, ref, "Covetor", 3)  # ... a Covetor pipeline, from now on
    c.commit()
    assert web._order_hull_books(c) == {line: (0, 2, False)}
    c.close()
    resp = seeded_client.post(
        f"/orders/{ann}", data={"name": "Ann", "status": "cancelled"},
        follow_redirects=True,
    )
    page = _text(resp)
    assert "now count as the pipelines'" not in page.split("<main", 1)[0]
    body = _order_section(page, ann)
    assert "no pipeline has this hull on its books for the run that started these" in body
    assert "these hulls count as the pipeline's" not in body


_DELETE = re.compile(r'data-confirm="(Delete the order [^"]*)"')
_REMOVE = re.compile(r'data-confirm="(Remove [^"]*)"')


def _executed_window(c, run_id, opened, completed) -> None:
    c.execute(
        "UPDATE index_run SET opened_at = ?, completed_at = ? WHERE index_run_id = ?",
        (opened, completed, run_id),
    )


def test_a_line_started_in_two_runs_is_counted_run_by_run(seeded_client, ref):
    """Third check of ruling I's build (2026-12-21): nothing pinned a
    line with hulls on a pipeline's books AND hulls on nobody's. Five
    Hulks for Ann; four go in in run 1 beside the pipeline's, the Hulk
    pipeline is then paused, and her last one goes in in run 2, which
    has no Hulk card. Cancelled: four are the pipeline's, one is plain
    hangar stock — and the message, the line and the reopen question
    say so (of the one as of one)."""
    hulk = ref.type_id("Hulk")
    line = _add(seeded_client, ref, "Hulk", 5, name="Ann", target=1)
    ann = _line(line)["order_id"]
    first = _plan(seeded_client)
    assert seeded_client.post(f"/runs/{first}/complete").status_code == 302
    c = _state()
    _executed_window(c, first, "2026-11-01 00:00:00", "2026-11-10 00:00:00")
    jobs(c, hulk, "2026-11-09T10:00:00Z", 4, "2026-11-11 00:00:00")
    c.execute("UPDATE pipeline SET is_active = 0")
    c.commit()
    assert engine.order_started(c) == {line: 4}
    c.close()
    second = _plan(seeded_client)
    assert second != first
    assert seeded_client.post(f"/runs/{second}/complete").status_code == 302
    c = _state()
    _executed_window(c, second, "2026-11-10 00:00:00", "2026-11-20 00:00:00")
    jobs(c, hulk, "2026-11-19T10:00:00Z", 1, "2026-11-21 00:00:00", first_id=10)
    c.commit()
    assert engine.order_started(c) == {line: 5}
    assert web._order_hull_books(c) == {line: (4, 1, False)}
    c.close()
    resp = seeded_client.post(
        f"/orders/{ann}", data={"name": "Ann", "status": "cancelled"},
        follow_redirects=True,
    )
    page = _text(resp)
    assert (
        "released; of its 5 started hulls, 4 now count as the pipelines' on the "
        "Profit tab and the Index Runs list — the other 1 is on no pipeline's "
        "books for the run that started it, and stays plain hangar stock"
    ) in page
    body = _order_section(page, ann)
    assert (
        "4 of these hulls count as the pipeline's — the rest are of runs no "
        "pipeline has this hull on its books for, and stay plain hangar stock"
    ) in body
    asks = _REOPEN.search(body).group(1)
    assert "— and of them, 4 leave the pipelines’ counts" in asks


@pytest.mark.parametrize("pipelines", [1, 2])
def test_hull_jobs_started_early_are_no_pipelines_hulls(conn, ref, pipelines):
    """Third check of ruling I's build (2026-12-21). Hull jobs started a
    cycle early are credited in the run that owes the hull — and only
    where no pipeline's chain held the hull in the run they started in.
    Asked of the DUE run, Ann's two early Hulks read as hulls the Hulk
    pipeline counts (it was paused when they went in, and has no card
    for that run): the cancel message handed the pipeline two hulls it
    never had on its books. They are plain hangar stock — and none of
    them is "shared out" where two pipelines share the due run's row
    (fourth check: the line's note gained the shared-row hedge behind
    "in no pipeline's figures")."""
    conn.execute("UPDATE settings SET input_purchase_margin = 0")
    pipeline_id = g.add_pipeline(conn, ref, "Hulk", 8)
    if pipelines == 2:
        g.add_pipeline(conn, ref, "Hulk", 2)
    conn.execute("UPDATE pipeline SET is_active = 0")
    hulk = ref.type_id("Hulk")
    line = add_order(conn, ref, "Hulk", 2, 2)
    created(conn, line, "2026-10-30 00:00:00")
    hangar: dict[int, int] = {}
    first = engine.plan_index_run(conn, ref, g.snapshot(ref))
    carry(conn, ref, hangar, first)
    _window(conn, first, "2026-11-01 00:00:00", "2026-11-10 00:00:00")
    jobs(conn, hulk, "2026-11-09T10:00:00Z", 2, "2026-11-11 00:00:00")
    conn.execute("UPDATE pipeline SET is_active = 1")
    conn.commit()
    assert pipeline_id
    snap = g.snapshot(ref)
    snap.on_hand = dict(hangar)
    snap.in_progress[hulk] = 2
    snap.job_starts = {hulk: [["2026-11-09T10:00:00Z", 1]] * 2}
    second = engine.plan_index_run(conn, ref, snap, cycle_cut="2026-11-10 00:00:00")
    assert (second.items[hulk].order_qty, second.items[hulk].installed_qty) == (2, 2)
    _window(conn, second, "2026-11-10 00:00:00", "2026-11-20 00:00:00")
    jobs(conn, hulk, "2026-11-19T10:00:00Z", 8, "2026-11-21 00:00:00", first_id=10)
    assert engine.order_started(conn) == {line: 2}
    entry, = engine.order_hull_runs(conn)
    assert (entry["run_number"], entry["started"], entry["early"]) == (2, 2, 2)
    # Run 2 has a Hulk card — and Ann's two are not on it.
    assert web._order_hull_books(conn) == {line: (0, 2, False)}


def test_two_pipelines_on_a_hulls_row_share_what_a_cancel_hands_them(seeded_client, ref):
    """Third check of ruling I's build (2026-12-21). Where a second
    pipeline is attributed on the hull's row, each pipeline counts its
    share of the row's jobs, rounded up: the cards do not move by the
    order's hulls exactly (two pipelines of one hull, two hulls
    released: +3). The message and the question say "share", not a
    count they cannot keep."""
    c = _state()
    g.add_pipeline(c, ref, "Hulk", 2)  # (a second Hulk pipeline, beside the seeded one)
    c.commit()
    c.close()
    line = _add(seeded_client, ref, "Hulk", 2, name="Ann", target=1)
    ann = _line(line)["order_id"]
    run_id = _plan(seeded_client)
    assert seeded_client.post(f"/runs/{run_id}/complete").status_code == 302
    c = _state()
    assert web._order_hull_books(c) == {line: (2, 0, True)}
    c.close()
    # (the delete and remove questions give no count they cannot keep)
    shared = (
        "Its started hulls on a pipeline’s books for their run then count as the "
        "pipelines’ on the Profit tab and the Index Runs list — by each pipeline’s "
        "share, where another pipeline shares the hull’s row."
    )
    body = _order_section(_text(seeded_client.get("/orders")), ann)
    assert _DELETE.search(body).group(1) == (
        f"Delete the order “Ann” with its history? {shared} Cancelling it instead "
        "moves the same hulls and keeps its history; mark it delivered to keep them "
        "on its own books."
    )
    assert _REMOVE.search(body).group(1) == (
        "Remove Hulk × 2 from this order? Its slots and stock are released at the "
        f"next plan. {shared}"
    )
    resp = seeded_client.post(
        f"/orders/{ann}", data={"name": "Ann", "status": "cancelled"},
        follow_redirects=True,
    )
    page = _text(resp)
    assert (
        "the Index Runs list (another pipeline shares that hull's row: each "
        "pipeline that makes the hull counts its share of them, so the cards can "
        "move by more or by fewer)"
    ) in page
    body = _order_section(page, ann)
    assert (
        "these hulls count as the pipeline's (another pipeline shares the hull's "
        "row: each pipeline that makes the hull counts its share of them)"
    ) in body
    assert _DELETE.search(body).group(1) == (
        "Delete the order “Ann” with its history? Its started hulls on the "
        "pipelines’ books stay there. Keep it to keep its figures."
    )
    asks = _REOPEN.search(body).group(1)
    assert "— and those of them on the pipelines’ books leave the pipelines’ counts" in asks


def test_the_delete_questions_say_what_a_delete_does_to_the_books(seeded_client, ref):
    """Third check of ruling I's build (2026-12-21). Deleting an order,
    or a line, takes its shares with it: the hulls runs started for it
    are the pipeline's on the books from then on — also a DELIVERED
    order's, which were handed over (on the user's run 4: +80 hulls,
    +52.4B). The question said "with its history? Cancel it instead to
    keep its figures" — for an order whose cancel moves the same hulls.
    It says what the delete does, in each state — and, of an open order
    with started hulls, that a cancel moves them too (fourth check)."""
    line = _add(seeded_client, ref, "Hulk", 2, name="Ann", target=1)
    ann = _line(line)["order_id"]
    bob = _line(_add(seeded_client, ref, "Covetor", 1, name="Bob", target=1))["order_id"]
    run_id = _plan(seeded_client)
    assert seeded_client.post(f"/runs/{run_id}/complete").status_code == 302

    def questions(order_id):
        body = _order_section(_text(seeded_client.get("/orders")), order_id)
        return _DELETE.search(body).group(1), [m.group(1) for m in _REMOVE.finditer(body)]

    def save(order_id, name, status):
        resp = seeded_client.post(f"/orders/{order_id}", data={"name": name, "status": status})
        assert resp.status_code == 302

    moved = (
        "Of its started hulls, 2 then count as the pipelines’ on the Profit tab and "
        "the Index Runs list (what a pipeline has on its books for the run that "
        "started it)"
    )
    order, lines = questions(ann)
    assert order == (
        f"Delete the order “Ann” with its history? {moved}. Cancelling it instead "
        "moves the same hulls and keeps its history; mark it delivered to keep them "
        "on its own books."
    )
    assert lines == [
        "Remove Hulk × 2 from this order? Its slots and stock are released at the next "
        f"plan. {moved}."
    ]
    # No pipeline has Bob's Covetor on its books: nothing to say.
    order, _lines = questions(bob)
    assert order == "Delete the order “Bob” with its history? Cancel it instead to keep its figures."
    save(ann, "Ann", "delivered")
    order, lines = questions(ann)
    assert order == (
        f"Delete the order “Ann” with its history? {moved} — although handed "
        "over. Keep it to keep its figures."
    )
    assert len(lines) == 1 and "— although handed over." in lines[0]
    save(ann, "Ann", "cancelled")
    order, lines = questions(ann)
    assert order == (
        "Delete the order “Ann” with its history? Of its started hulls, 2 stay on "
        "the pipelines’ books. Keep it to keep its figures."
    )
    assert len(lines) == 1 and "then count" not in lines[0]


def test_one_started_hull_is_spoken_of_as_one(seeded_client, ref):
    """A one-off order has one started hull: the cancel message, the
    reopen question and the delete questions say "counts", "leaves",
    "stays" — not "the 1 of its started hulls ... count"."""
    line = _add(seeded_client, ref, "Hulk", 1, name="Ann", target=1)
    ann = _line(line)["order_id"]
    run_id = _plan(seeded_client)
    assert seeded_client.post(f"/runs/{run_id}/complete").status_code == 302
    body = _order_section(_text(seeded_client.get("/orders")), ann)
    assert (
        "Of its started hulls, 1 then counts as the pipelines’ on the Profit tab"
    ) in _DELETE.search(body).group(1)
    assert "Of its started hulls, 1 then counts as the pipelines’" in _REMOVE.search(body).group(1)
    resp = seeded_client.post(
        f"/orders/{ann}", data={"name": "Ann", "status": "cancelled"},
        follow_redirects=True,
    )
    page = _text(resp)
    assert (
        "released; its 1 started hull now counts as the pipelines' on the Profit "
        "tab and the Index Runs list"
    ) in page
    body = _order_section(page, ann)
    assert "— and of them, 1 leaves the pipelines’ counts" in _REOPEN.search(body).group(1)
    assert "Of its started hulls, 1 stays on the pipelines’ books." in _DELETE.search(body).group(1)
    assert "the Index Runs list this hull counts as the pipeline's" in body
    # ... and one hull no pipeline has on its books.
    bob = _line(_add(seeded_client, ref, "Covetor", 1, name="Bob", target=2))["order_id"]
    second = _plan(seeded_client)
    assert seeded_client.post(f"/runs/{second}/complete").status_code == 302
    resp = seeded_client.post(
        f"/orders/{bob}", data={"name": "Bob", "status": "cancelled"},
        follow_redirects=True,
    )
    page = _text(resp)
    assert (
        "released; its 1 started hull is on no pipeline's books for the run that "
        "started it: plain hangar stock, in no pipeline's figures"
    ) in page
    assert (
        "no pipeline has this hull on its books for the run that started it: "
        "plain hangar stock"
    ) in _order_section(page, bob)


def test_an_order_cancelled_while_only_the_open_run_lists_it_has_nothing_on_record(
    seeded_client, ref
):
    """The open run lists the order — rows, an estimate — and no run
    was executed for it: cancelled, its heading reads `nothing on
    record`, not what the open run still shows for it (second check:
    nothing pinned that only an EXECUTED run's rows are a record)."""
    line = _add(seeded_client, ref, "Covetor", 2, name="Ann", target=1)
    ann = _line(line)["order_id"]
    _plan(seeded_client)
    c = _state()
    assert store.order_run_rows(c, line_id=line)  # (the open run carries it)
    c.close()
    resp = seeded_client.post(
        f"/orders/{ann}", data={"name": "Ann", "status": "cancelled"},
        follow_redirects=True,
    )
    head = _order_header(_text(resp), ann)
    assert ">nothing on record</span>" in head
    assert "spent <span" not in head and ">estimate</span>" not in head


def test_the_badge_names_no_other_order_when_there_is_none_to_name(seeded_client, ref):
    """Sixth check (2026-12-20). With no job record each order is given
    all that is in build, so an order whose hulls may all be in build
    has none "finished" and is not named as the other — and the badge
    read "this order’s or ’s?"."""
    covetor = ref.type_id("Covetor")
    _add(seeded_client, ref, "Covetor", 3, name="Ann", target=1)
    bob_line = _add(seeded_client, ref, "Covetor", 6, name="Bob", target=1)
    run_id = _plan(seeded_client)
    assert seeded_client.post(f"/runs/{run_id}/complete").status_code == 302
    bob = _line(bob_line)["order_id"]
    # Four in build (Ann's three and one of Bob's, or four of Bob's), two
    # in the hangar, three gone.
    _esi_shows({covetor: 2}, {covetor: 4})
    header = _order_header(_text(seeded_client.get("/orders")), bob)
    assert f'class="badge warn" id="ships-gone-{bob}"' in header
    assert '">at least 2 hulls missing from the hangar — delivered?</span>' in header
    assert "’s?" not in header


def test_an_orders_two_lines_of_one_hull_share_what_is_in_build(seeded_client, ref):
    """Fifth check, my own reading of the fix (2026-12-20). An order may
    hold two lines of one hull. Run 1 started both (two Covetors and
    one) and one job of the three still runs. Each LINE was given all
    of what is in build — two in build, one finished — so with one
    Covetor in the hangar nothing read as missing, and "mark delivered"
    said two were still in build. The order's lines share it: one in
    build, two finished, one of those gone. With no job record for the
    sitting, and with one."""
    covetor = ref.type_id("Covetor")
    first = _add(seeded_client, ref, "Covetor", 2, name="Ann", target=1)
    ann = _line(first)["order_id"]
    second = _add(seeded_client, ref, "Covetor", 1, order_id=ann)
    run_id = _plan(seeded_client)
    assert seeded_client.post(f"/runs/{run_id}/complete").status_code == 302
    c = _state()
    assert engine.order_started(c) == {first: 2, second: 1}

    def header():
        page = _text(seeded_client.get("/orders"))
        return _order_header(page, ann), page

    # No job record: one Covetor in build, none in the hangar.
    _esi_shows({}, {covetor: 1})
    a, page = header()
    assert "2 hulls not in the hangar — delivered?" in a
    assert "this order’s hulls still in build: 1 Covetor" in page

    # The job record of the sitting: two delivered, one running.
    c.execute(
        "UPDATE index_run SET opened_at = ?, completed_at = ? WHERE index_run_id = ?",
        ("2026-11-01 00:00:00", "2026-11-10 00:00:00", run_id),
    )
    store.save_industry_jobs(
        c,
        [
            {"job_id": n, "type_id": covetor, "activity_id": MFG,
             "start_date": "2026-11-09T10:00:00Z", "runs": 1, "units": 1,
             "status": "active" if n == 3 else "delivered"}
            for n in (1, 2, 3)
        ],
        pulled_at="2026-11-11 00:00:00",
    )
    c.commit()
    assert engine.order_started(c) == {first: 2, second: 1}
    c.close()
    _esi_shows({covetor: 1}, {covetor: 1})
    a, page = header()
    assert '">at least 1 hull not in the hangar — delivered?</span>' in a
    assert "this order’s hulls still in build: 1 Covetor" in page


def test_a_stage_job_of_the_sitting_is_no_hull_in_build(seeded_client, ref):
    """Fourth check (2026-12-20). Run 1 built two Covetors for Ann (her
    hulls) and two more as the stage of Bob's Hulks. Ann's are delivered
    and handed over; the stage's two still run. They are jobs of Ann's
    sitting, of her hull — and not her hulls: her order is not told two
    are still in build, and the two that left are missing."""
    covetor = ref.type_id("Covetor")
    ann_line = _add(seeded_client, ref, "Covetor", 2, name="Ann", target=1)
    _add(seeded_client, ref, "Hulk", 2, name="Bob", target=2)
    run_id = _plan(seeded_client)
    c = _state()
    staged = c.execute(
        "SELECT SUM(a.qty) FROM index_run_item_order a "
        "JOIN index_run_item i USING (index_run_item_id) "
        "WHERE i.index_run_id = ? AND i.type_id = ? AND a.role = 'build'",
        (run_id, covetor),
    ).fetchone()[0]
    assert staged == 2
    assert seeded_client.post(f"/runs/{run_id}/complete").status_code == 302
    c.execute(
        "UPDATE index_run SET opened_at = ?, completed_at = ? WHERE index_run_id = ?",
        ("2026-11-01 00:00:00", "2026-11-10 00:00:00", run_id),
    )
    store.save_industry_jobs(
        c,
        [
            {"job_id": n, "type_id": covetor, "activity_id": MFG,
             "start_date": "2026-11-09T10:00:00Z", "runs": 1, "units": 1,
             "status": "delivered" if n <= 2 else "active"}
            for n in (1, 2, 3, 4)
        ],
        pulled_at="2026-11-11 00:00:00",
    )
    c.commit()
    assert engine.order_started(c)[ann_line] == 2
    ann = store.special_order_line(c, ann_line)["order_id"]
    c.close()
    _esi_shows({}, {covetor: 2})
    page = _text(seeded_client.get("/orders"))
    header = _order_header(page, ann)
    assert "2 hulls not in the hangar — delivered?" in header
    assert "still in build" not in page


def test_a_rows_tag_says_what_was_bought_from_the_list(seeded_client, ref):
    """Third check (2026-12-20). The list bought and landed, a row's tag
    went on saying "N to have ready for it — on the Special Orders tab's
    list (buy them or build them ahead)" beside an empty list; and on an
    executed run it still sent the user there. The tag says where the
    units stand on the open run, and is a record afterwards."""
    run_id, _rows, ready = _ready_run(seeded_client, ref)
    only = next(
        r for r in ready if not r["recommended_buy_qty"] and r["order_ready_qty"] >= 2
    )
    qty = only["order_ready_qty"]
    c = _state()

    def words():
        tag, = web._order_tags(c, run_id)[only["type_id"]]
        return tag["words"]

    assert f"{qty:,} to have ready for it" in words()
    assert "buy them or build them ahead" in words()
    # Bought from the list and landed (a purchase line, the units in the
    # hangar), then ▶ Update stock.
    hangar = dict(store.latest_esi_snapshot(c)["on_hand"])
    for row in ready:
        store.add_purchase(
            c, run_id, row["type_id"], "hub", row["order_ready_qty"],
            row["price_snapshot"] or 1.0,
        )
        hangar[row["type_id"]] = hangar.get(row["type_id"], 0) + row["order_ready_qty"]
    store.save_esi_snapshot(c, hangar, {}, {}, 0.0, 0.0)
    c.commit()
    assert _plan(seeded_client, mode="stock") == run_id
    assert not (store.order_prebuild(c) or {}).get("short")
    said = words()
    assert f"{qty:,} bought for it from the To have ready list (landed)" in said
    assert "to have ready for it" not in said and "build them ahead" not in said
    # One unit: it, not them.
    assert "(buy it or build it ahead)" in web._order_role_words(
        "buy", 1, 0, 1, forced=True, split=(0, 1)
    )
    assert "is bringing it, so it is off" in web._order_role_words(
        "buy", 1, 0, 1, forced=True, split=(1, 0)
    )
    # Executed, the share is a record: nothing to do, nowhere to go.
    assert seeded_client.post(f"/runs/{run_id}/complete").status_code == 302
    said = words()
    assert f"{qty:,} it had to have ready — from the Special Orders tab's list" in said
    assert "buy them" not in said and "(landed)" not in said
    c.close()


def test_a_rows_tag_says_when_the_schedule_has_moved_on(seeded_client, ref):
    """Fourth check (2026-12-20). An order saved — or ↻ Recalculate —
    between two ▶ Update stock presses works the schedule and the list
    out again; the open run's shares are the old plan's. Read against
    the new list, every share it no longer names was called "bought ...
    in the hangar" — 2.96M units on the user's orders, none bought. A
    share the schedule no longer carries says that, and what to press."""
    run_id, _rows, ready = _ready_run(seeded_client, ref)
    only = next(r for r in ready if not r["recommended_buy_qty"])
    c = _state()

    def words():
        tag, = web._order_tags(c, run_id)[only["type_id"]]
        return tag["words"]

    assert "to have ready for it" in words()
    order_id = c.execute("SELECT MAX(order_id) FROM special_order").fetchone()[0]
    resp = seeded_client.post(
        f"/orders/{order_id}", data={"name": "Bob", "target": "3"},
    )
    assert resp.status_code == 302
    said = words()
    assert "it was to have ready when this run was last planned" in said
    assert "▶ Update stock" in said
    assert "bought for it" not in said and "to have ready for it" not in said
    # ▶ Update stock: the run carries the schedule again.
    assert _plan(seeded_client, mode="stock") == run_id
    assert only["type_id"] not in web._order_tags(c, run_id) or (
        "worked out again since" not in words()
    )
    c.close()


# --- what the third check of 2026-12-20 found -----------------------------------


@pytest.mark.parametrize("hull_due", [False, True])
def test_a_stage_built_of_a_hull_type_is_no_other_lines_early_hull(conn, ref, hull_due):
    """Third check (2026-12-20), with the hull's pipeline paused. Order
    B's Hulks are built from Covetors, and run 1 built two for them (a
    stage); order C wants three Covetors of its own in run 3. No
    pipeline builds Covetors, so a Covetor job in run 1's window may be
    one C started early — and the two B's stage built were handed to C
    as exactly that: C counted them as its ships, no job could draw
    them, and B's Hulks could not start. A stage's units are not a hull
    job to credit; a job beyond them still is. `hull_due`: the same with
    an order's own Covetor hull started in that run beside the stage
    (the run's hull line takes its one job, and no more is left over)."""
    conn.execute("UPDATE settings SET input_purchase_margin = 0")
    covetor = ref.type_id("Covetor")
    lines = []
    if hull_due:
        lines.append(add_order(conn, ref, "Covetor", 1, 1, name="A", **COPIES))
    b = add_order(conn, ref, "Hulk", 2, 2, name="B", **COPIES)
    c = add_order(conn, ref, "Covetor", 3, 3, name="C", **COPIES)
    for line in (*lines, b, c):
        created(conn, line, "2026-10-30 00:00:00")
    first = engine.plan_index_run(conn, ref, g.snapshot(ref))
    stage, = [s for s in stages(first, b, orders.ROLE_BUILD) if s.type_id == covetor]
    assert (stage.run, stage.need_run, stage.qty) == (1, 2, 2)
    _window(conn, first, "2026-11-01 00:00:00", "2026-11-10 00:00:00")
    hulls = len(lines)  # (A's one hull job, where it is due)
    jobs(conn, covetor, "2026-11-09T10:00:00Z", 2 + hulls, "2026-11-11 00:00:00")
    ctx = engine._order_context(conn, ref, 2)
    assert (ctx.early, ctx.early_lines) == ({}, {})
    assert ctx.ships == ({covetor: 1} if hull_due else {})  # (A's own, open)
    assert engine.order_started(conn) == ({lines[0]: 1} if hull_due else {})
    # The two are in build for B's Hulks: its plan draws them.
    snap = g.snapshot(ref)
    snap.in_progress[covetor] = 2 + hulls
    snap.job_starts = {covetor: [["2026-11-09T10:00:00Z", 1]] * (2 + hulls)}
    plan = engine.plan_index_run(
        conn, ref, snap, persist=False, cycle_cut="2026-11-10 00:00:00"
    )
    row = plan.items[covetor]
    assert (row.order_ships_qty, engine._job_stock(row)) == (hulls, 2)
    assert _takes(plan, b, covetor) == {orders.ROLE_OWN: 2}
    # One job more in that window IS one C started early.
    jobs(conn, covetor, "2026-11-09T10:00:00Z", 3 + hulls, "2026-11-12 00:00:00")
    ctx = engine._order_context(conn, ref, 2)
    assert (ctx.ships, ctx.early_lines) == ({covetor: 1 + hulls}, {c: 1})


# --- H: spare stock is claimed only within reach --------------------------------


def _spare_thrusters(conn, ref, cycles):
    """A steady Hulk line whose hangar holds `cycles` cycles' worth of
    Ion Thrusters more than the line needs, plus two Hulks' worth:
    (hangar, ion, the two Hulks' draw, the plan with no order)."""
    conn.execute("UPDATE settings SET input_purchase_margin = 0")
    snap, hulk = g._steady_hulk(conn, ref)
    standard = engine.plan_index_run(conn, ref, snap, persist=False)
    ion = ref.type_id("Ion Thruster")
    row = standard.items[ion]
    draw = engine._draw_calculator(conn, ref)(standard.items[hulk], 2, 2)[ion]
    hangar = dict(snap.on_hand)
    hangar[ion] = row.target_stock_qty + (1 + cycles) * row.cycle_need_qty + draw
    alone = g.snapshot(ref)
    alone.on_hand = dict(hangar)
    return hangar, ion, draw, engine.plan_index_run(conn, ref, alone, persist=False)


def _figures(plan) -> dict:
    return {
        type_id: (
            item.target_stock_qty, item.deficit_qty, item.recommended_build_qty,
            item.recommended_buy_qty, item.order_hold_qty, item.order_qty,
            item.order_runs, item.order_ready_qty,
        )
        for type_id, item in plan.items.items()
    }


def test_spare_stock_is_claimed_only_once_the_need_is_within_reach(conn, ref):
    """User ruling 2026-12-20 (review question H). The hangar holds Ion
    Thrusters no standard line needs, and an order wants two Hulks in
    run 6. A thruster's own chain is three runs deep (composite,
    intermediate, fuel block), so building them for run 6 would have to
    start in run 2. Run 1 leaves the spare alone: it plans exactly as it
    does without the order, holds nothing and records nothing — claimed
    there, the hold was a raised target and the pipelines re-made the
    thrusters at once. Run 2 claims what is spare then and holds it;
    runs 3 to 5 remember the claim; run 6 uses it."""
    hangar, ion, draw, alone = _spare_thrusters(conn, ref, cycles=1)
    line = add_order(conn, ref, "Hulk", 2, 6, blueprint_mode="bpo")

    def plan_run():
        s = g.snapshot(ref)
        s.on_hand = dict(hangar)
        plan = engine.plan_index_run(conn, ref, s)
        mine = [
            (st.role, st.run, st.qty)
            for st in plan.orders.schedule.lines[line].stages
            if st.type_id == ion
        ] if plan.orders else []
        return plan, mine

    def held(run):
        return [
            (r["role"], r["need_run"], r["qty"])
            for r in store.order_run_rows(conn, line_id=line)
            if r["type_id"] == ion and r["run_number"] == run
        ]

    # Run 1: out of reach. The line builds its thrusters late (run 5).
    plan, mine = plan_run()
    assert mine == [("build", 5, draw)]
    assert _figures(plan) == _figures(alone)
    assert plan.orders.schedule.holds_after(1) == {}
    assert held(1) == []
    assert plan.orders.schedule.lines[line].warnings == []
    carry(conn, ref, hangar, plan)
    execute(conn, plan)
    assert engine.order_claims(conn) == {}

    # Runs 2 to 5: claimed, held, remembered.
    for run in (2, 3, 4, 5):
        plan, mine = plan_run()
        assert mine == [("spare", 6, draw)], run
        assert plan.items[ion].order_hold_qty == draw
        assert plan.items[ion].order_runs == 0  # never built for the line
        assert held(run) == [("held", 6, draw)]
        carry(conn, ref, hangar, plan)
        execute(conn, plan)
        # (the line claims whatever else of its chain is spare by now)
        assert engine.order_claims(conn)[line][ion] == draw

    # Run 6 uses it.
    plan, mine = plan_run()
    assert mine == [("spare", 6, draw)]
    assert plan.items[ion].order_hold_qty == 0
    assert held(6) == [("spare", 6, draw)]
    execute(conn, plan)
    assert engine.order_claims(conn) == {}


def test_a_claim_lapses_when_its_order_is_moved_out_of_reach(conn, ref, monkeypatch):
    """An order due in run 3 claims the spare thrusters in run 1, and
    the executed run holds the claim. The order is then moved to run 9.
    The claim lapses: run 2 hands the line nothing, sets nothing aside —
    the thrusters are in the stock every line shares again — and holds
    nothing. Set aside for a line that would not take them, they were in
    nobody's pool while the run was open."""
    hangar, ion, draw, _alone = _spare_thrusters(conn, ref, cycles=0)
    line = add_order(conn, ref, "Hulk", 2, 3, blueprint_mode="bpo")
    s = g.snapshot(ref)
    s.on_hand = dict(hangar)
    first = engine.plan_index_run(conn, ref, s)
    assert _takes(first, line, ion) == {orders.ROLE_SPARE: draw}
    carry(conn, ref, hangar, first)
    execute(conn, first)
    assert engine.order_claims(conn) == {line: {ion: draw}}

    seen = {"passes": 0}
    real = orders.schedule

    def spy(lines, run_number, pools, buy_cost, chain_cost):
        seen["passes"] += 1
        seen["claimed"] = {k: dict(v) for k, v in pools.claimed.items()}
        seen["free"] = pools.free.get(ion, 0)
        return real(lines, run_number, pools, buy_cost, chain_cost)

    monkeypatch.setattr(orders, "schedule", spy)

    def second():
        seen["passes"] = 0
        s = g.snapshot(ref)
        s.on_hand = dict(hangar)
        return engine.plan_index_run(conn, ref, s, persist=False)

    # Where it is, the claim stands: the line's alone, out of `free` —
    # and the schedule is worked out once.
    plan = second()
    assert seen["passes"] == 1
    assert seen["claimed"] == {line: {ion: draw}}
    assert seen["free"] == hangar[ion] - draw
    assert _takes(plan, line, ion) == {orders.ROLE_SPARE: draw}
    assert plan.items[ion].order_hold_qty == draw
    # Moved out of reach, it lapses: the line's walk leaves it, and the
    # schedule is worked out again with it in the stock everyone shares.
    order_id = store.special_order_line(conn, line)["order_id"]
    store.update_special_order(conn, order_id, target_run_number=9)
    conn.commit()
    plan = second()
    assert seen["passes"] == 2
    assert seen["claimed"] == {line: {}}
    assert seen["free"] == hangar[ion]
    assert orders.ROLE_SPARE not in _takes(plan, line, ion)
    assert plan.items[ion].order_hold_qty == 0
    assert ion not in plan.orders.schedule.holds_after(2)
    # Back within reach but owed ONE hull: the part of the claim the
    # line no longer needs lapses too (it sat out of every pool for a
    # plan before).
    store.update_special_order(conn, order_id, target_run_number=3)
    conn.execute("UPDATE special_order_line SET quantity = 1 WHERE line_id = ?", (line,))
    conn.commit()
    plan = second()
    taken = _takes(plan, line, ion)[orders.ROLE_SPARE]
    assert 0 < taken < draw and seen["passes"] == 2
    assert seen["claimed"] == {line: {ion: taken}}
    assert seen["free"] == hangar[ion] - taken


def test_the_what_if_lets_a_claim_lapse_as_the_move_would():
    """Independent check of the draft (2026-12-20). Order 1 holds a
    claim on six components for its hull two runs out; order 2's hull is
    due now and has to buy its six. What if order 1 moved to an index
    out of reach? Its claim would lapse and order 2 would take the six
    from stock — the row said order 2 still bought them, because the
    what-if kept the claim aside for a line that no longer took it."""
    mover = sched.line(sched.OPEN + 2, line_id=1)
    tight = sched.line(sched.OPEN, line_id=2)
    ctx = SimpleNamespace(
        run_number=sched.OPEN,
        lines=[
            {"line_id": 1, "order_id": 1, "order_status": "open"},
            {"line_id": 2, "order_id": 2, "order_status": "open"},
        ],
    )
    claims = {1: {sched.COMP: 6}}
    asked = []

    def pools_with(standing):
        asked.append({k: dict(v) for k, v in standing.items()})
        aside = sum(units.get(sched.COMP, 0) for units in standing.values())
        return sched.pools(
            free={sched.COMP: 6 - aside}, spare={sched.COMP: 0},
            claimed={k: dict(v) for k, v in standing.items()},
        )

    options = engine._order_target_options(
        ctx, [tight, mover], pools_with, claims, sched.PRICES.get, sched.CHAIN.get
    )
    rows = {row["target"]: row for row in options[1]}
    comp = 1000.0 - 400.0
    # Where it is (and one run nearer or further within reach) the claim
    # is taken: order 2 buys its six.
    now = rows[sched.OPEN + 2]
    assert (now["own"], now["all"], now["stock_all"]) == (0.0, 6 * comp, 0.0)
    # Out of reach the claim lapses: order 2 takes the six from stock.
    far = rows[sched.OPEN + 3]
    assert (far["own"], far["all"], far["stock_all"]) == (0.0, 0.0, 6 * 400.0)
    # Every row starts from the claims on record — the other order's
    # rows, worked out after that one, are not handed the lapse.
    theirs = {row["target"]: row for row in options[2]}[sched.OPEN]
    assert (theirs["own"], theirs["all"], theirs["stock_all"]) == (6 * comp, 6 * comp, 0.0)
    # The pools were worked out once per set of claims, not once a row.
    assert asked == [claims, {}]


def test_stock_no_pipeline_could_use_is_claimed_at_any_distance(conn, ref):
    """With no pipeline that uses them, Ion Thrusters in the hangar are
    outside every standard chain: no row re-makes them, nothing else
    will take them. An order for two Hulks in run 9 claims them now and
    holds them — left to "reach", the line would plan to build thrusters
    while the same thrusters sat in the hangar."""
    ion = ref.type_id("Ion Thruster")
    line = add_order(conn, ref, "Hulk", 2, 9, blueprint_mode="bpo")
    snap = g.snapshot(ref)
    snap.on_hand[ion] = 10_000
    plan = engine.plan_index_run(conn, ref, snap, persist=False)
    taken = _takes(plan, line, ion)
    assert set(taken) == {orders.ROLE_SPARE} and 0 < taken[orders.ROLE_SPARE] < 10_000
    claim, = [s for s in stages(plan, line, orders.ROLE_SPARE) if s.type_id == ion]
    assert (claim.run, claim.need_run) == (9, 9)
    assert plan.orders.schedule.holds_after(1) == {ion: claim.qty}
    assert plan.items[ion].order_hold_qty == claim.qty

