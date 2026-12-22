"""Special orders — the defects the independent review of 2026-12-17
confirmed, each pinned by the scenario that showed it.

Real reference data, a temp state database per test, fair-value prices
(the engine tests' fixtures). One test, or a small group, per finding;
the docstring says what went wrong before the fix.
"""

import pytest

import golden_plans as g
from conftest import FairValuePrices
from magoo import config, costing, engine, orders, store
from test_special_orders_engine import (
    _window, add_order, carry, execute, hull_inputs, stages,
)

MFG = config.ACTIVITY_MANUFACTURING
CUT = "2026-01-01 00:00:00"
AFTER_CUT = "2026-01-01T06:00:00Z"


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    c = g.fresh_conn(tmp_path / "state.sqlite")
    yield c
    c.close()


def cost_of(conn, ref, line_id) -> costing.OrderLineCost:
    prices = FairValuePrices(ref)
    return costing.order_line_cost(
        conn, ref, store.get_settings(conn),
        store.special_order_line(conn, line_id),
        costing.OrderPrices(prices, prices, {}),
    )


def bought_buildables(plan) -> dict[str, int]:
    return {
        i.name: i.recommended_buy_qty
        for i in plan.items.values()
        if i.buildable and i.recommended_buy_qty
    }


def jobs(conn, type_id, when, count, pulled_at, first_id=1) -> None:
    store.save_industry_jobs(
        conn,
        [
            {"job_id": first_id + n, "type_id": type_id, "activity_id": MFG,
             "start_date": when, "runs": 1, "units": 1, "status": "active"}
            for n in range(count)
        ],
        pulled_at=pulled_at,
    )


def created(conn, line_id, when) -> None:
    conn.execute(
        "UPDATE special_order_line SET created_at = ? WHERE line_id = ?",
        (when, line_id),
    )
    conn.commit()


# --- finding 3: hulls installed, delivered and handed over ----------------------


@pytest.mark.parametrize("in_hangar", [0, 1, 2])
def test_order_hulls_installed_and_handed_over_are_not_built_again(conn, ref, in_hangar):
    """Two hulls due now, both jobs started this cycle, then delivered —
    and none, one or both already handed to the customer. The installed
    credit came off the stock unclamped, so hulls that had left the
    hangar read as a deficit: the run built them, and bought their
    components, a second time."""
    add_order(conn, ref, "Zealot", 2, 1)
    zealot = ref.type_id("Zealot")
    snap = g.snapshot(ref)
    snap.on_hand[zealot] = in_hangar
    snap.job_starts = {zealot: [[AFTER_CUT, 1]] * 2}
    plan = engine.plan_index_run(conn, ref, snap, persist=False, cycle_cut=CUT)
    row = plan.items[zealot]
    assert (row.installed_qty, row.order_qty) == (2, 2)
    assert (row.deficit_qty, row.total_runs_needed, row.runs_allocated) == (0, 0, 0)
    assert bought_buildables(plan) == {}
    assert not any(i.recommended_buy_qty for i in plan.items.values())


# --- finding 6: a hold on a pipeline's final -------------------------------------


def test_an_order_component_that_is_a_pipelines_final_is_built_for_it(conn, ref):
    """Covetors are a pipeline's product AND a component of the ordered
    Hulks. The two the order needs next run raised the Covetor row's
    target, but a final's deficit ignored its target: the run built the
    pipeline's four, recorded two as the order's, and the Hulk jobs then
    installed from the pipeline's wave."""
    conn.execute("UPDATE settings SET input_purchase_margin = 0")
    g.add_pipeline(conn, ref, "Covetor", 4)
    covetor, hulk = ref.type_id("Covetor"), ref.type_id("Hulk")
    line = add_order(conn, ref, "Hulk", 2, 2)

    first = engine.plan_index_run(conn, ref, g.snapshot(ref))
    (build,) = [s for s in stages(first, line, "build") if s.type_id == covetor]
    assert (build.run, build.need_run, build.qty) == (1, 2, 2)
    row = first.items[covetor]
    assert (row.requested_qty, row.order_hold_qty) == (4, 2)
    assert (row.target_stock_qty, row.deficit_qty, row.recommended_build_qty) == (6, 6, 6)

    # Once all six are installed the row plans nothing more.
    snap = g.snapshot(ref)
    snap.in_progress[covetor] = 6
    snap.job_starts = {covetor: [[AFTER_CUT, 1]] * 6}
    again = engine.plan_index_run(conn, ref, snap, persist=False, cycle_cut=CUT)
    assert again.items[covetor].deficit_qty == 0

    # Executed as planned: the order's two are its own, the wave stands.
    hangar: dict[int, int] = {}
    carry(conn, ref, hangar, first)
    execute(conn, first)
    assert hangar[covetor] == 6
    assert engine.order_own_stock(conn)[line][covetor] == 2
    snap = g.snapshot(ref)
    snap.on_hand = dict(hangar)
    second = engine.plan_index_run(conn, ref, snap, persist=False)
    assert [(s.role, s.qty) for s in stages(second, line) if s.type_id == covetor] == [("own", 2)]
    assert second.items[hulk].install_runs == 2
    assert second.items[covetor].recommended_build_qty == 4


# --- finding 10: stock built for an order that is no longer planned --------------


def test_a_cancelled_orders_built_stock_is_released(conn, ref):
    """Run 1 built every component of three Zealots for an order that
    was then cancelled. The units stayed 'owned' by the dead line for
    ever, so an identical new order found none of them: its schedule
    read nine intermediates as bought, with a tight-date warning, while
    everything sat in the hangar."""
    conn.execute("UPDATE settings SET input_purchase_margin = 0")
    first_line = add_order(conn, ref, "Zealot", 3, 2, name="A")
    first = engine.plan_index_run(conn, ref, g.snapshot(ref))
    built = {s.type_id: s.qty for s in stages(first, first_line, "build", run=1)}
    assert built
    hangar: dict[int, int] = {}
    carry(conn, ref, hangar, first)
    execute(conn, first)
    assert engine.order_own_stock(conn)[first_line] == built

    store.update_special_order(
        conn, store.special_order_line(conn, first_line)["order_id"], status="cancelled"
    )
    conn.commit()
    second_line = add_order(conn, ref, "Zealot", 3, 2, name="B")
    snap = g.snapshot(ref)
    snap.on_hand = dict(hangar)
    plan = engine.plan_index_run(conn, ref, snap, persist=False)
    result = plan.orders.schedule.lines[second_line]
    assert {s.type_id: s.qty for s in stages(plan, second_line, "spare")} == built
    assert not stages(plan, second_line, "buy") and not stages(plan, second_line, "build")
    assert result.warnings == [] and result.earliest_run == 2
    assert bought_buildables(plan) == {}


# --- finding 9: a spare claim dated in a later run -------------------------------


def test_spare_stock_claimed_for_a_later_run_stays_claimed(conn, ref):
    """A steady Hulk line holds exactly two Hulks' worth of Ion Thrusters
    more than it needs, and an order wants two Hulks in run 3. Plan 1
    claims the spare for run 3 and holds it; the held row then stops
    rebuilding those units, so one run later they no longer showed as an
    excess — plan 2 forgot the claim, built the thrusters again and took
    their inputs as working stock."""
    conn.execute("UPDATE settings SET input_purchase_margin = 0")
    snap, hulk = g._steady_hulk(conn, ref)
    standard = engine.plan_index_run(conn, ref, snap, persist=False)
    ion = ref.type_id("Ion Thruster")
    row = standard.items[ion]
    draw = engine._draw_calculator(conn, ref)(standard.items[hulk], 2, 2)[ion]
    hangar = dict(snap.on_hand)
    hangar[ion] = row.target_stock_qty + row.cycle_need_qty + draw
    # (an original at the pipeline's own ME: two hulls draw `draw`)
    line = add_order(conn, ref, "Hulk", 2, 3, blueprint_mode="bpo")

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

    costs = []
    for run in (1, 2):
        plan, mine = plan_run()
        assert mine == [("spare", 3, draw)], run
        assert plan.items[ion].order_hold_qty == draw
        assert plan.items[ion].order_runs == 0  # never built for the line
        if run == 2:
            # Nothing is taken as working stock, or bought, to rebuild
            # them. (Run 1 does take working stock — for the deep stages
            # a hull three runs out cannot build in time, not for these.)
            assert not [
                st for st in plan.orders.schedule.lines[line].stages
                if st.run == run and st.role in ("stock", "buy")
            ]
            assert bought_buildables(plan) == {}
        # (run 1 takes working stock for those deep stages, and says so)
        assert [code for code, _t in plan.orders.schedule.lines[line].warnings] == (
            [orders.WARN_STOCK] if run == 1 else []
        )
        held = [
            (r["role"], r["need_run"], r["qty"])
            for r in store.order_run_rows(conn, line_id=line)
            if r["type_id"] == ion and r["run_number"] == run
        ]
        assert held == [("held", 3, draw)]
        costs.append(cost_of(conn, ref, line).total)
        carry(conn, ref, hangar, plan)
        execute(conn, plan)
        assert engine.order_claims(conn) == {line: {ion: draw}}

    # Run 3 uses the claim: a spare draw, nothing held any more.
    plan, mine = plan_run()
    assert mine == [("spare", 3, draw)]
    assert plan.items[ion].order_hold_qty == 0
    assert [
        (r["role"], r["qty"]) for r in store.order_run_rows(conn, line_id=line)
        if r["type_id"] == ion and r["run_number"] == 3
    ] == [("spare", draw)]
    costs.append(cost_of(conn, ref, line).total)
    execute(conn, plan)
    assert engine.order_claims(conn) == {}
    # The held record is a record, never a second cost of the same stock.
    assert costs[0] > 0
    assert costs == pytest.approx([costs[0]] * 3, rel=1e-9)


# --- finding 2: delivered while its run is still open ----------------------------


def test_an_order_delivered_while_its_run_is_open_keeps_its_record(conn, ref):
    """Two Zealots due in the open run: both jobs installed, the ships
    handed over, the order marked delivered — and the user keeps buying
    for the cycle. ▶ Update stock planned open orders only, so the run's
    shares of the order were rewritten away: its cost fell from the whole
    chain to the blueprint alone and, once executed, the run had started
    no hulls for it."""
    line = add_order(conn, ref, "Zealot", 2, 1)
    zealot = ref.type_id("Zealot")
    plan = engine.plan_index_run(conn, ref, g.snapshot(ref))
    before = cost_of(conn, ref, line).total
    shares = len(store.order_run_rows(conn, line_id=line))
    assert shares > 0 and before > 1e6

    order_id = store.special_order_line(conn, line)["order_id"]
    store.update_special_order(conn, order_id, status="delivered")
    conn.commit()
    assert [l["line_id"] for l in engine.order_plan_lines(conn)] == [line]

    snap = g.snapshot(ref)
    snap.job_starts = {zealot: [[AFTER_CUT, 1]] * 2}
    again = engine.plan_index_run(
        conn, ref, snap, replace_index_run_id=plan.index_run_id, cycle_cut=CUT
    )
    assert len(store.order_run_rows(conn, line_id=line)) == shares
    assert cost_of(conn, ref, line).total == pytest.approx(before)
    # Nothing more is asked of the run for it: the hulls are started.
    assert again.items[zealot].runs_allocated == 0
    assert bought_buildables(again) == {}

    execute(conn, again)
    assert engine.order_started(conn) == {line: 2}
    assert cost_of(conn, ref, line).total == pytest.approx(before)
    # From the next run on a delivered order commits nothing.
    assert engine.order_plan_lines(conn) == []
    assert engine.plan_index_run(conn, ref, g.snapshot(ref), persist=False).orders is None


def test_a_delivered_order_on_a_shared_hull_keeps_the_pipelines_wave(conn, ref):
    """A Hulk pipeline of eight and an order for two more, all in the
    open run. The order's two are installed and delivered, the order
    marked delivered: the re-plan dropped the order's part, counted its
    two installs toward the pipeline's wave and planned six more — eight
    hulls where ten were wanted — and the row no longer said which two
    were the order's."""
    g.add_pipeline(conn, ref, "Hulk", 8)
    hulk = ref.type_id("Hulk")
    line = add_order(conn, ref, "Hulk", 2, 1)
    plan = engine.plan_index_run(conn, ref, g.snapshot(ref))
    assert (plan.items[hulk].requested_qty, plan.items[hulk].order_qty) == (8, 2)

    store.update_special_order(
        conn, store.special_order_line(conn, line)["order_id"], status="delivered"
    )
    conn.commit()
    snap = g.snapshot(ref)  # the two hulls delivered and handed over
    snap.job_starts = {hulk: [[AFTER_CUT, 1]] * 2}
    again = engine.plan_index_run(
        conn, ref, snap, replace_index_run_id=plan.index_run_id, cycle_cut=CUT
    )
    row = again.items[hulk]
    assert (row.order_qty, row.installed_qty) == (2, 2)
    assert row.runs_allocated + row.installed_qty == 10
    assert conn.execute(
        "SELECT order_qty FROM index_run_item WHERE index_run_id = ? AND type_id = ?",
        (plan.index_run_id, hulk),
    ).fetchone()[0] == 2


def test_a_cancelled_order_is_released_from_the_open_run(conn, ref):
    """Cancelling is the release: the open run drops the order at its
    next re-plan (only a DELIVERED order keeps its record there)."""
    line = add_order(conn, ref, "Zealot", 2, 1)
    plan = engine.plan_index_run(conn, ref, g.snapshot(ref))
    store.update_special_order(
        conn, store.special_order_line(conn, line)["order_id"], status="cancelled"
    )
    conn.commit()
    assert engine.order_plan_lines(conn) == []
    again = engine.plan_index_run(
        conn, ref, g.snapshot(ref), replace_index_run_id=plan.index_run_id
    )
    assert again.orders is None
    assert store.order_run_rows(conn, line_id=line) == []


# --- finding 4: hull jobs started a cycle early ----------------------------------


def _early_zealots(conn, ref, count=2, target=2, line_created="2026-10-30 00:00:00"):
    """A Zealot order whose run 1 is executed (2026-11-01 .. 11-10) with
    `count` hull jobs ESI shows started inside that window."""
    conn.execute("UPDATE settings SET input_purchase_margin = 0")
    zealot = ref.type_id("Zealot")
    line = add_order(conn, ref, "Zealot", 2, target)
    created(conn, line, line_created)
    hangar: dict[int, int] = {}
    first = engine.plan_index_run(conn, ref, g.snapshot(ref))
    carry(conn, ref, hangar, first)
    _window(conn, first, "2026-11-01 00:00:00", "2026-11-10 00:00:00")
    jobs(conn, zealot, "2026-11-09T10:00:00Z", count, "2026-11-11 00:00:00")
    snap = g.snapshot(ref)
    snap.on_hand = dict(hangar)
    snap.in_progress[zealot] = count
    snap.job_starts = {zealot: [["2026-11-09T10:00:00Z", 1]] * count}
    return line, zealot, snap


def test_hull_jobs_started_a_cycle_early_are_credited_in_the_run_that_owes_them(conn, ref):
    """The hull is due in run 2 and both jobs were started during run 1.
    No run's own window held them, so run 2 listed two more hulls, bought
    their components again, and after it the line was still owed two —
    for good."""
    line, zealot, snap = _early_zealots(conn, ref)
    assert engine.order_started(conn) == {}  # run 1 owed no hull

    second = engine.plan_index_run(conn, ref, snap, cycle_cut="2026-11-10 00:00:00")
    assert second.orders.outstanding[line] == 2
    row = second.items[zealot]
    assert (row.order_qty, row.installed_qty) == (2, 2)
    assert (row.deficit_qty, row.runs_allocated) == (0, 0)
    assert bought_buildables(second) == {}
    # The hull stage is on run 2's record, so its cost is whole.
    assert [s.qty for s in stages(second, line, "hull", run=2)] == [2]

    _window(conn, second, "2026-11-10 00:00:00", "2026-11-20 00:00:00")
    store.save_industry_jobs(conn, [], pulled_at="2026-11-21 00:00:00")
    assert engine.order_started(conn) == {line: 2}
    assert engine.plan_index_run(conn, ref, g.snapshot(ref), persist=False).orders is None


def test_a_job_older_than_the_line_is_never_its_hull(conn, ref):
    """The same jobs, but the order was only entered after they started:
    they cannot be its hulls, so the run that owes the hull lists it."""
    line, zealot, snap = _early_zealots(conn, ref, line_created="2026-11-09 12:00:00")
    plan = engine.plan_index_run(
        conn, ref, snap, persist=False, cycle_cut="2026-11-10 00:00:00"
    )
    row = plan.items[zealot]
    assert (row.installed_qty, row.runs_allocated) == (0, 2)


def test_early_jobs_are_never_handed_out_twice(conn, ref):
    """Two lines of the same hull, three early jobs: three hulls are
    credited in all — the earlier order's two, then one of the other's."""
    line, zealot, snap = _early_zealots(conn, ref, count=3)
    other = add_order(conn, ref, "Zealot", 2, 2, name="Later order")
    created(conn, other, "2026-10-30 00:00:00")
    plan = engine.plan_index_run(
        conn, ref, snap, persist=False, cycle_cut="2026-11-10 00:00:00"
    )
    row = plan.items[zealot]
    assert (row.order_qty, row.installed_qty, row.runs_allocated) == (4, 3, 1)


def test_an_early_job_of_a_type_a_pipeline_builds_is_the_pipelines(conn, ref):
    """Covetors are a stage of the Hulk line: the Covetor jobs of run 1
    are the pipeline's own, never an order's early hulls."""
    conn.execute("UPDATE settings SET input_purchase_margin = 0")
    g.add_pipeline(conn, ref, "Hulk", 8)
    covetor = ref.type_id("Covetor")
    line = add_order(conn, ref, "Covetor", 2, 2)
    created(conn, line, "2026-10-30 00:00:00")
    first = engine.plan_index_run(conn, ref, g.snapshot(ref))
    assert first.items[covetor].merged_min_qty > 0
    _window(conn, first, "2026-11-01 00:00:00", "2026-11-10 00:00:00")
    jobs(conn, covetor, "2026-11-09T10:00:00Z", 8, "2026-11-11 00:00:00")

    plan = engine.plan_index_run(
        conn, ref, g.snapshot(ref), persist=False, cycle_cut="2026-11-10 00:00:00"
    )
    row = plan.items[covetor]
    assert (row.order_qty, row.installed_qty) == (2, 0)
    assert plan.orders.schedule.lines[line].warnings == []


def test_an_early_job_of_a_line_not_yet_due_is_said_and_settled_by_moving_the_target(conn, ref):
    """The hull is due in run 3 and its jobs started during run 1. Run 2
    cannot settle them — it says so on the line; with the target moved
    to run 2 they count at once."""
    line, zealot, snap = _early_zealots(conn, ref, target=3)
    plan = engine.plan_index_run(
        conn, ref, snap, persist=False, cycle_cut="2026-11-10 00:00:00"
    )
    codes = [code for code, _text in plan.orders.schedule.lines[line].warnings]
    assert orders.WARN_EARLY in codes
    (text,) = [t for code, t in plan.orders.schedule.lines[line].warnings if code == orders.WARN_EARLY]
    assert "2 Zealot jobs already started" in text
    assert "set the order's target index to 2" in text
    assert zealot not in plan.items or plan.items[zealot].order_qty == 0

    store.update_special_order(
        conn, store.special_order_line(conn, line)["order_id"], target_run_number=2
    )
    conn.commit()
    plan = engine.plan_index_run(
        conn, ref, snap, persist=False, cycle_cut="2026-11-10 00:00:00"
    )
    row = plan.items[zealot]
    assert (row.order_qty, row.installed_qty, row.runs_allocated) == (2, 2, 0)
    assert orders.WARN_EARLY not in [
        code for code, _text in plan.orders.schedule.lines[line].warnings
    ]


# --- finding 7: a hull the blacklist has the pipelines buy -----------------------


@pytest.mark.parametrize("stocked", [True, False])
def test_a_blacklisted_hull_is_still_bought_for_the_pipelines_when_an_order_builds_it(
    conn, ref, stocked
):
    """T1 hulls are on the production blacklist: the Hulk line BUYS its
    Covetors. An order for two Covetors, due now, makes the row buildable
    for that run — and it then built the pipeline's Covetors too, this
    cycle, so the Hulk jobs found none to install from (0 of 8)."""
    store.set_blacklist_categories(
        conn, store.blacklist_categories(conn) | {"t1_hulls"}
    )
    conn.commit()
    snap, hulk = g._steady_hulk(conn, ref)
    covetor = ref.type_id("Covetor")
    if not stocked:
        snap.on_hand[covetor] = 0  # bought just in time: none at plan time
    standard = engine.plan_index_run(conn, ref, snap, persist=False)
    before = standard.items[covetor]
    assert before.buildable is False and before.recommended_build_qty == 0
    assert (before.recommended_buy_qty > 0) is (not stocked)
    assert standard.items[hulk].install_runs == 8

    add_order(conn, ref, "Covetor", 2, 1)
    plan = engine.plan_index_run(conn, ref, snap, persist=False)
    row = plan.items[covetor]
    assert row.buildable and row.order_std_bought
    # The order's two are built; the pipeline's are bought as before.
    assert (row.order_qty, row.deficit_qty, row.recommended_build_qty) == (2, 2, 2)
    assert row.recommended_buy_qty == before.recommended_buy_qty
    assert row.target_stock_qty == before.target_stock_qty
    assert row.low_stock is False
    hull_row = plan.items[hulk]
    assert (hull_row.runs_allocated, hull_row.install_runs) == (8, 8)
    assert hull_row.install_limited_by is None
    # Everything else the pipelines plan is what it was without the
    # order — nothing under the hull joined their chains, and the Hulk's
    # own chain cost still reads the Covetor as bought. Only the rows the
    # order's two hull jobs draw (their minerals) carry more, and the
    # order's hull is served first by the install check (the Hulk second).
    drawn = set(engine._draw_calculator(conn, ref)(row, 2, 2))
    was, now = g.dump_plan(standard)["items"], g.dump_plan(plan)["items"]
    assert set(now) == set(was) | {str(t) for t in drawn}
    assert (now[str(hulk)]["install_priority"], was[str(hulk)]["install_priority"]) == (2, 1)
    for key, fields in was.items():
        if int(key) != covetor and int(key) not in drawn:
            assert {**now[key], "install_priority": None} == {
                **fields, "install_priority": None
            }, fields["name"]


def test_an_unblacklisted_order_hull_is_not_flagged(conn, ref):
    """Without the blacklist the Covetor row is the chain's own stage:
    built for both, nothing flagged."""
    snap, _hulk = g._steady_hulk(conn, ref)
    add_order(conn, ref, "Covetor", 2, 1)
    plan = engine.plan_index_run(conn, ref, snap, persist=False)
    assert not any(i.order_std_bought for i in plan.items.values())


# --- finding 8: the Invention tab after the hull jobs are installed --------------


def test_installed_order_hulls_need_no_more_copies(conn, ref):
    """Three invented Zealots due in the open run; all three hull jobs
    are installed. The Invention tab netted executed runs only, so it
    still asked for three copies, eight attempts and their datacores,
    and flagged the line too close to invent."""
    add_order(conn, ref, "Zealot", 3, 1)
    zealot = ref.type_id("Zealot")
    snap = g.snapshot(ref)
    plan = engine.plan_index_run(conn, ref, snap)
    data = engine.invention_stockpile(conn, ref, snap, cycle_cut=CUT)
    (demand,) = data["orders"]
    assert (demand["runs"], demand["copies"], demand["too_close"]) == (3, 3, True)
    assert data["sections"][0]["attempts"] > 0

    # One installed: two copies still wanted.
    snap = g.snapshot(ref)
    snap.in_progress[zealot] = 1
    snap.job_starts = {zealot: [[AFTER_CUT, 1]]}
    engine.plan_index_run(
        conn, ref, snap, replace_index_run_id=plan.index_run_id, cycle_cut=CUT
    )
    (demand,) = engine.invention_stockpile(conn, ref, snap, cycle_cut=CUT)["orders"]
    assert (demand["runs"], demand["copies"]) == (2, 2)

    # All three installed: nothing left to invent for it.
    snap = g.snapshot(ref)
    snap.in_progress[zealot] = 3
    snap.job_starts = {zealot: [[AFTER_CUT, 1]] * 3}
    again = engine.plan_index_run(
        conn, ref, snap, replace_index_run_id=plan.index_run_id, cycle_cut=CUT
    )
    assert again.items[zealot].deficit_qty == 0
    data = engine.invention_stockpile(conn, ref, snap, cycle_cut=CUT)
    assert data["orders"] == [] and data["sections"] == []
    assert data["buy_total"] == 0


# --- finding 5: an order's own purchases, after ▶ Update stock -------------------


@pytest.mark.parametrize("update_stock", [False, True])
def test_an_orders_purchase_is_costed_at_what_was_paid(conn, ref, update_stock):
    """Two Covetors for an order alone: the Tritanium is bought at three
    times the plan's price. Executed straight away it was costed at what
    was paid; but once the stock landed and ▶ Update stock dropped the
    buy to 0, the row — which only the order needs, so it carries no
    cycle need — had a purchase basis of 0 and the purchase was skipped:
    the line read the plan's price as 'actual'."""
    line = add_order(conn, ref, "Covetor", 2, 1)
    tritanium = ref.type_id("Tritanium")
    plan = engine.plan_index_run(conn, ref, g.snapshot(ref))
    row = plan.items[tritanium]
    qty, price = row.recommended_buy_qty, row.price_snapshot
    assert qty > 0 and (row.cycle_need_qty, row.merged_min_qty) == (0, 0)
    store.add_purchase(conn, plan.index_run_id, tritanium, store.BUY_VENUE_HUB, qty, price * 3)
    conn.commit()
    if update_stock:
        snap = g.snapshot(ref)
        snap.on_hand = {tritanium: qty}
        plan = engine.plan_index_run(
            conn, ref, snap, replace_index_run_id=plan.index_run_id
        )
        assert plan.items[tritanium].recommended_buy_qty == 0
    execute(conn, plan)
    (paid,) = [l for l in cost_of(conn, ref, line).lines if l.cost.type_id == tritanium]
    assert paid.status == costing.ORDER_ACTUAL
    assert paid.cost.locked is True
    assert paid.cost.unit_cost == pytest.approx(price * 3)


def test_the_purchase_basis_counts_what_an_order_buys_on_the_row():
    """The rule itself: an order's units join the cycle's consumption,
    and a row without the column reads exactly as before."""
    row = {"cycle_need_qty": 100, "merged_min_qty": 90,
           "recommended_buy_qty": 0, "compressed_covered_qty": 0}
    assert costing.purchase_basis(row) == 100
    assert costing.purchase_basis({**row, "order_buy_qty": 25}) == 125
    assert costing.purchase_basis({**row, "order_buy_qty": None}) == 100
    alone = {"cycle_need_qty": 0, "merged_min_qty": 0,
             "recommended_buy_qty": 0, "compressed_covered_qty": 0}
    assert costing.purchase_basis(alone) == 0
    assert costing.purchase_basis({**alone, "order_buy_qty": 40}) == 40


# --- the note: a line is live for its own reasons --------------------------------


def test_a_line_not_yet_due_adds_no_rows_because_another_line_holds_its_types(conn, ref):
    """A Hulk order due in run 9 has nothing in run 1 — but a Zealot
    order building in run 1 holds types both chains contain, and that
    used to make the Hulk line 'live', adding its whole chain's rows."""
    add_order(conn, ref, "Zealot", 2, 2, name="A")
    alone = engine.plan_index_run(conn, ref, g.snapshot(ref), persist=False)
    later = add_order(conn, ref, "Hulk", 1, 9, name="B")
    both = engine.plan_index_run(conn, ref, g.snapshot(ref), persist=False)
    assert min(s.run for s in stages(both, later)) > 1
    assert both.orders.schedule.live_lines(1) == {1}
    assert set(both.items) == set(alone.items)
    assert g.dump_plan(both) == g.dump_plan(alone)
