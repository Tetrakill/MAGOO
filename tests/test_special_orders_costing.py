"""A special order's cost and profit breakout, and the pipelines' figures
beside it (user rulings 2026-12-17).

costing.order_line_cost prices each stage of a line in the run it happens
in — actual once that run is executed, the plan's while it is open, an
estimate at today's prices while it is still ahead — and never touches a
pipeline's attribution; costing.hull_cost leaves an order's hulls to the
order.
"""

import collections

import pytest

import golden_plans as g
from conftest import FairValuePrices
from magoo import config, costing, engine, store

MFG = config.ACTIVITY_MANUFACTURING


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    c = g.fresh_conn(tmp_path / "state.sqlite")
    yield c
    c.close()


def add_order(conn, ref, hull, qty, target, name="Order", **fields) -> int:
    order_id = store.create_special_order(conn, name, target_run_number=target)
    line_id = store.add_special_order_line(
        conn, order_id, ref.type_id(hull), qty, **fields
    )
    conn.commit()
    return line_id


def snapshot(ref, base=10.0, **kw):
    snap = g.snapshot(ref, **kw)
    prices = FairValuePrices(ref, base=base)
    snap.prices = prices
    snap.adjusted_prices = prices
    return snap


def today(ref, base=10.0) -> costing.OrderPrices:
    prices = FairValuePrices(ref, base=base)
    return costing.OrderPrices(prices, prices, {})


def cost_of(conn, ref, line_id, base=10.0) -> costing.OrderLineCost:
    return costing.order_line_cost(
        conn, ref, store.get_settings(conn),
        store.special_order_line(conn, line_id), today(ref, base),
    )


def execute(conn, plan) -> None:
    conn.execute(
        "UPDATE index_run SET status = 'complete', completed_at = datetime('now') "
        "WHERE index_run_id = ?",
        (plan.index_run_id,),
    )
    conn.commit()


def carry(conn, ref, hangar, plan) -> None:
    draw = engine._planned_consumption(conn, ref, plan.items)
    for item in plan.items.values():
        hangar[item.type_id] = (
            hangar.get(item.type_id, 0) + item.recommended_build_qty
            + item.recommended_buy_qty + item.order_ready_qty
            - draw.get(item.type_id, 0)
        )


# --- estimate -> planned -> actual ------------------------------------------------


def test_cost_starts_as_an_estimate_and_turns_actual_run_by_run(conn, ref):
    """Scheduled and nothing planned: every line is an estimate. Each
    run planned turns its stages into the plan's figures, each run
    executed into actuals — and with prices standing still the total
    never moves: it is the chain cost of the hull plus the expected
    invention cost per run."""
    conn.execute("UPDATE settings SET input_purchase_margin = 0")
    line = add_order(conn, ref, "Hulk", 3, 5)
    engine.refresh_order_schedule(conn, ref, snapshot(ref))

    first = cost_of(conn, ref, line)
    assert first.is_estimate and first.actual == 0
    assert {l.status for l in first.lines} == {costing.ORDER_ESTIMATE}
    # The chain cost to compare with is the hull built at the LINE's ME —
    # an invented copy's, not the blueprint's default (the chain coster
    # reads the blueprint's own setting).
    hull_blueprint = ref.blueprint_for_product(ref.type_id("Hulk"))
    store.set_blueprint_setting(
        conn, hull_blueprint.blueprint_id,
        *engine.order_me_te(conn, ref, store.special_order_line(conn, line)),
    )
    chain, _buy = engine._chain_coster(conn, ref, snapshot(ref))
    assert first.total - first.blueprint == pytest.approx(
        chain(ref.type_id("Hulk"))[0], rel=1e-3
    )
    assert first.blueprint > 0 and first.blueprint_mode == "invented"
    assert first.total == pytest.approx(first.material + first.job)

    hangar: dict[int, int] = {}
    actual_so_far = 0.0
    for run in range(1, 6):
        snap = snapshot(ref)
        snap.on_hand = dict(hangar)
        plan = engine.plan_index_run(conn, ref, snap)
        planned = cost_of(conn, ref, line)
        assert planned.total == pytest.approx(first.total, rel=1e-6)
        assert collections.Counter(l.status for l in planned.lines)[
            costing.ORDER_PLANNED
        ] > 0
        carry(conn, ref, hangar, plan)
        execute(conn, plan)
        done = cost_of(conn, ref, line)
        assert done.actual > actual_so_far
        actual_so_far = done.actual
    assert not done.is_estimate
    assert done.actual == pytest.approx(done.total)
    assert done.total == pytest.approx(first.total, rel=1e-6)
    assert done.missing_prices == 0


def test_stages_ahead_follow_todays_prices_and_executed_ones_do_not(conn, ref):
    """Prices double after the first run is executed: what that run
    bought keeps its price; everything still ahead is re-estimated."""
    conn.execute("UPDATE settings SET input_purchase_margin = 0")
    line = add_order(conn, ref, "Hulk", 3, 5)
    plan = engine.plan_index_run(conn, ref, snapshot(ref))
    execute(conn, plan)
    cheap = cost_of(conn, ref, line, base=10.0)
    dear = cost_of(conn, ref, line, base=20.0)
    assert cheap.actual > 0
    assert dear.actual == pytest.approx(cheap.actual)
    assert dear.total > cheap.total
    executed = [l for l in dear.lines if l.status == costing.ORDER_ACTUAL]
    assert executed and {l.run_number for l in executed} == {1}


# --- purchases, stock, blueprints ---------------------------------------------------


def test_a_recorded_purchase_prices_the_stage_at_what_was_paid(conn, ref):
    """The run's purchase lines win over the plan's price, as they do
    for a pipeline hull: the raws bought for an order's job cost what was
    paid for them."""
    line = add_order(conn, ref, "Covetor", 2, 1)
    plan = engine.plan_index_run(conn, ref, snapshot(ref))
    tritanium = ref.type_id("Tritanium")
    row = plan.items[tritanium]
    assert row.recommended_buy_qty > 0
    before = cost_of(conn, ref, line)
    plan_line, = [l for l in before.lines if l.cost.type_id == tritanium]
    assert plan_line.cost.unit_cost == pytest.approx(row.price_snapshot)

    store.add_purchase(
        conn, plan.index_run_id, tritanium, store.BUY_VENUE_HUB,
        row.recommended_buy_qty, row.price_snapshot * 3,
    )
    conn.commit()
    execute(conn, plan)
    after = cost_of(conn, ref, line)
    paid, = [l for l in after.lines if l.cost.type_id == tritanium]
    assert paid.status == costing.ORDER_ACTUAL and paid.cost.locked
    assert paid.cost.unit_cost == pytest.approx(row.price_snapshot * 3)
    assert after.total > before.total


def test_stock_an_order_takes_is_costed_at_its_vintage(conn, ref):
    """A Hulk line executed once at one price level; then an order due
    now takes components from its stock while prices have doubled. The
    stock is priced the lag way — from the run it was made in — not at
    today's prices; what the order's hull job buys now is."""
    snap, hulk = g._steady_hulk(conn, ref)
    execute(conn, engine.plan_index_run(conn, ref, snap))  # run 1, base 10
    line = add_order(conn, ref, "Hulk", 2, 2)
    dear = snapshot(ref, base=20.0)
    dear.on_hand = dict(snap.on_hand)
    plan = engine.plan_index_run(conn, ref, dear)  # run 2, base 20
    assert [s.role for s in plan.orders.schedule.lines[line].stages if s.role == "stock"]
    execute(conn, plan)

    cost = cost_of(conn, ref, line, base=20.0)
    drawn = [l for l in cost.lines if l.role == "stock" and l.cost.kind == "material"]
    assert drawn and all(l.cost.lag_runs >= 1 for l in drawn)
    cheap, dear_prices = FairValuePrices(ref, base=10.0), FairValuePrices(ref, base=20.0)
    for l in drawn:
        assert l.cost.unit_cost == pytest.approx(cheap.get(l.cost.type_id))
        assert l.cost.unit_cost < dear_prices.get(l.cost.type_id)
    bought_now = [l for l in cost.lines if l.role == "raw"]
    assert bought_now and all(
        l.cost.unit_cost == pytest.approx(dear_prices.get(l.cost.type_id))
        for l in bought_now
    )


def test_intermediates_bought_for_a_tight_date_are_in_the_material_cost(conn, ref):
    line = add_order(conn, ref, "Hulk", 3, 1)
    plan = engine.plan_index_run(conn, ref, snapshot(ref))
    bought = [s for s in plan.orders.schedule.lines[line].stages if s.role == "buy"]
    assert bought
    cost = cost_of(conn, ref, line)
    prices = FairValuePrices(ref)
    expected = sum(s.cost_qty * prices.get(s.type_id) for s in bought) / 3
    got = sum(l.cost.cost_per_hull for l in cost.lines if l.role == "buy")
    assert got == pytest.approx(expected)
    assert cost.material > got  # plus the hull's own raws
    # The only job fee is the hull's: nothing else is built.
    installs = [l for l in cost.lines if l.cost.kind == "install"]
    assert [l.cost.type_id for l in installs] == [ref.type_id("Hulk")]


def test_a_bought_copy_hull_without_a_cost_says_the_profit_excludes_it(conn, ref):
    line = add_order(conn, ref, "Machariel", 2, 1)
    engine.refresh_order_schedule(conn, ref, snapshot(ref))
    blank = cost_of(conn, ref, line)
    assert blank.blueprint_mode == "bpc"
    assert blank.bpc_missing and blank.excludes_blueprint and blank.blueprint == 0

    store.update_special_order_line(conn, line, bpc_cost_isk=80_000_000.0)
    conn.commit()
    priced = cost_of(conn, ref, line)
    assert not priced.bpc_missing and not priced.excludes_blueprint
    assert priced.blueprint == pytest.approx(80_000_000.0)
    assert priced.total == pytest.approx(blank.total + 80_000_000.0)
    assert priced.material == pytest.approx(blank.material + 80_000_000.0)

    # The figure is the cost of ONE copy (user ruling 2026-12-17, as on the
    # Pipelines page): on a 4-run copy each hull carries a quarter of it.
    store.update_special_order_line(conn, line, runs_per_bpc=4)
    conn.commit()
    spread = cost_of(conn, ref, line)
    assert spread.blueprint == pytest.approx(20_000_000.0)
    assert spread.total == pytest.approx(blank.total + 20_000_000.0)
    # An explicit 0 is a figure, not a blank: nothing is missing.
    store.update_special_order_line(conn, line, bpc_cost_isk=0.0)
    conn.commit()
    free = cost_of(conn, ref, line)
    assert free.blueprint == 0 and not free.bpc_missing and not free.excludes_blueprint


def test_a_pipelines_copy_cost_has_no_say_in_an_orders_cost(conn, ref):
    """User ruling 2026-12-18: every blueprint figure of an order is
    entered on the order. A pipeline that makes the same pirate hull from
    50M copies does not lend the order its copy cost — the line asks for
    its own, and what it is given is what it costs."""
    g.add_pipeline(conn, ref, "Machariel", 4, runs_per_bpc=1, bpc_cost=50_000_000)
    line = add_order(conn, ref, "Machariel", 2, 1)
    blank = cost_of(conn, ref, line)
    assert blank.bpc_missing and blank.excludes_blueprint and blank.blueprint == 0
    store.update_special_order_line(conn, line, bpc_cost_isk=30_000_000, runs_per_bpc=2)
    own = cost_of(conn, ref, line)
    assert not own.bpc_missing
    assert own.blueprint == pytest.approx(15_000_000)  # 30M over two runs


def test_an_original_blueprint_costs_nothing(conn, ref):
    line = add_order(conn, ref, "Covetor", 2, 1)
    engine.refresh_order_schedule(conn, ref, snapshot(ref))
    cost = cost_of(conn, ref, line)
    assert cost.blueprint_mode == "bpo"
    assert cost.blueprint == 0 and not cost.excludes_blueprint


def test_the_invention_cost_is_kept_at_the_hull_runs_vintage(conn, ref):
    """Planned in its hull's run, an invented line keeps that plan's
    invention economics: datacores doubling afterwards do not move it."""
    line = add_order(conn, ref, "Zealot", 2, 1)
    plan = engine.plan_index_run(conn, ref, snapshot(ref))
    assert store.special_order_line(conn, line)["invention_vintage"]
    execute(conn, plan)
    then = cost_of(conn, ref, line, base=10.0)
    later = cost_of(conn, ref, line, base=20.0)
    assert then.blueprint > 0
    assert then.blueprint == pytest.approx(later.blueprint)
    fees = [l for l in then.lines if l.role == "blueprint" and l.is_fee]
    materials = [l for l in then.lines if l.role == "blueprint" and not l.is_fee]
    assert fees and materials
    assert then.job >= sum(l.cost.cost_per_hull for l in fees)


# --- the pipelines' own figures ------------------------------------------------------


def test_a_pipeline_sharing_the_hull_counts_only_its_own_hulls(conn, ref):
    """A Hulk line in steady state builds its 8. With an order for 3 more
    in the same run the row carries 11 jobs; the order takes the line's
    working stock and nothing is bought in its place (user ruling
    2026-12-17), so 8 can start — the order's 3 first. The pipeline's
    Units are the 5 that are its own, never the order's; its planned
    count is still 8."""
    snap, hulk = g._steady_hulk(conn, ref)
    pipeline_id = conn.execute("SELECT pipeline_id FROM pipeline").fetchone()[0]
    settings_ = store.get_settings(conn)
    alone = engine.plan_index_run(conn, ref, snap)
    execute(conn, alone)
    baseline = costing.hull_cost(conn, ref, settings_, alone.index_run_id, pipeline_id)
    assert (baseline.hulls_per_cycle, baseline.hulls_planned) == (8, 8)

    add_order(conn, ref, "Hulk", 3, 2)
    shared = engine.plan_index_run(conn, ref, snap)
    row = shared.items[hulk]
    assert (row.runs_allocated, row.install_runs, row.order_qty) == (11, 8, 3)
    execute(conn, shared)
    with_order = costing.hull_cost(conn, ref, settings_, shared.index_run_id, pipeline_id)
    assert (with_order.hulls_per_cycle, with_order.hulls_planned) == (5, 8)
    assert not with_order.hulls_from_esi
    assert engine.order_started(conn) == {1: 3}


def test_esi_installs_go_to_the_order_first_then_the_pipeline(conn, ref):
    """With the job record covering the run's cycle: 9 Hulks installed
    where the order was owed 3 — the order's three, six of the
    pipeline's; 11 installed — three and eight."""
    pipeline_id = g.add_pipeline(conn, ref, "Hulk", 8)
    line = add_order(conn, ref, "Hulk", 3, 1)
    hulk = ref.type_id("Hulk")
    plan = engine.plan_index_run(conn, ref, snapshot(ref))
    conn.execute(
        "UPDATE index_run SET opened_at = '2026-11-01 00:00:00', "
        "completed_at = '2026-11-20 00:00:00', status = 'complete' "
        "WHERE index_run_id = ?",
        (plan.index_run_id,),
    )
    conn.commit()
    settings_ = store.get_settings(conn)

    def install(count, first_job):
        store.save_industry_jobs(
            conn,
            [
                {"job_id": first_job + n, "type_id": hulk, "activity_id": MFG,
                 "start_date": "2026-11-19T10:00:00Z", "runs": 1, "units": 1,
                 "status": "active"}
                for n in range(count)
            ],
            pulled_at="2026-11-21 00:00:00",
        )

    install(9, 100)
    cost = costing.hull_cost(conn, ref, settings_, plan.index_run_id, pipeline_id)
    assert cost.hulls_from_esi and cost.hulls_per_cycle == 6
    assert engine.order_started(conn) == {line: 3}
    install(2, 200)
    cost = costing.hull_cost(conn, ref, settings_, plan.index_run_id, pipeline_id)
    assert cost.hulls_per_cycle == 8
    assert engine.order_started(conn) == {line: 3}


def test_a_pipelines_per_hull_cost_does_not_move_with_an_order(conn, ref):
    """The same executed run with and without an order sharing the hull
    and every input: the pipeline's cost per hull is the same figure."""
    def per_hull(with_order: bool, path):
        c = g.fresh_conn(path)
        try:
            pipeline_id = g.add_pipeline(c, ref, "Hulk", 8)
            if with_order:
                add_order(c, ref, "Hulk", 3, 1)
            plan = engine.plan_index_run(c, ref, snapshot(ref))
            execute(c, plan)
            return costing.hull_cost(
                c, ref, store.get_settings(c), plan.index_run_id, pipeline_id
            ).total
        finally:
            c.close()

    assert per_hull(True, ":memory:") == pytest.approx(per_hull(False, ":memory:"))
