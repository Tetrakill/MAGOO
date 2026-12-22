"""Special-order scheduling — orders.py over synthetic chains.

The scheduler is pure math, so these tests need no database and no game
data: a three-level chain (hull <- component <- reacted material, with a
raw input at every level) is enough to pin every rule of the 2026-12-17
rulings.
"""

import math

from magoo import orders
from magoo.orders import Line, Node, Pools

MFG, REACTION = 1, 11
HULL, COMP, MAT = 1, 2, 3
RAW_HULL, RAW_COMP, RAW_MAT = 10, 11, 12
OPEN = 20  # the index run being planned


def chain(mat_saturating=False, mat_portion=1, mat_per_job=50, comp_per_job=100):
    """HULL <- 2 COMP + 5 RAW_HULL; COMP <- 3 MAT + 1 RAW_COMP;
    MAT (a reaction) <- 100 RAW_MAT per run."""
    def draws(per_run):
        return lambda runs, jobs: {m: q * runs for m, q in per_run.items()}

    return {
        HULL: Node(HULL, "Hull", 0, True, MFG, 1, 1, 10, exact=True,
                   draw=draws({COMP: 2, RAW_HULL: 5})),
        COMP: Node(COMP, "Component", 1, True, MFG, 1, 1, comp_per_job,
                   draw=draws({MAT: 3, RAW_COMP: 1})),
        MAT: Node(MAT, "Material", 2, True, REACTION, mat_portion, 1, mat_per_job,
                  saturating=mat_saturating, draw=draws({RAW_MAT: 100})),
        RAW_HULL: Node(RAW_HULL, "Raw H", 1),
        RAW_COMP: Node(RAW_COMP, "Raw C", 2),
        RAW_MAT: Node(RAW_MAT, "Raw M", 3),
    }


def line(target, qty=3, line_id=1, **kw):
    return Line(line_id, HULL, qty, target, chain(**kw))


def pools(**kw):
    kw.setdefault("slots", {MFG: 100, REACTION: 100})
    return Pools(**kw)


# Building always beats buying unless a test says otherwise.
PRICES = {COMP: 1000.0, MAT: 100.0}
CHAIN = {COMP: 400.0, MAT: 30.0}


def plan(lines, pool=None, prices=PRICES, built=CHAIN):
    return orders.schedule(
        lines, OPEN, pool or pools(), prices.get, built.get
    )


def by_role(result, role, type_id=None):
    return [
        s for s in result.stages
        if s.role == role and (type_id is None or s.type_id == type_id)
    ]


# --- as late as possible -----------------------------------------------------


def test_ample_lead_time_lands_every_stage_as_late_as_possible():
    """Hull in OPEN+2: the component one run before it, the material one
    run before that; each raw is bought in the run its job starts."""
    result = plan([line(OPEN + 2)]).lines[1]
    hull, = by_role(result, "hull")
    assert (hull.run, hull.qty, hull.runs, hull.jobs) == (OPEN + 2, 3, 3, 1)
    comp, = by_role(result, "build", COMP)
    assert (comp.run, comp.need_run, comp.qty) == (OPEN + 1, OPEN + 2, 6)
    mat, = by_role(result, "build", MAT)
    assert (mat.run, mat.need_run, mat.qty) == (OPEN, OPEN + 1, 18)
    assert {(s.type_id, s.run, s.qty) for s in by_role(result, "raw")} == {
        (RAW_HULL, OPEN + 2, 15), (RAW_COMP, OPEN + 1, 6), (RAW_MAT, OPEN, 1800),
    }
    assert not by_role(result, "buy") and not by_role(result, "stock")
    assert result.earliest_run == OPEN + 2
    assert result.warnings == []


def test_a_later_target_starts_nothing_in_the_open_run():
    """An order scheduled for a later index reaches a run's list only
    when its first stage comes due."""
    schedule = plan([line(OPEN + 5)])
    assert schedule.stages_in(OPEN) == []
    assert schedule.holds_after(OPEN) == {}
    assert min(s.run for s in schedule.stages()) == OPEN + 3


def test_the_hull_builds_the_exact_quantity_ordered():
    """Never rounded to a batch: 7 hulls on 10-run jobs is one 7-run job;
    13 is two jobs carrying 13 runs."""
    for qty, jobs in ((1, 1), (7, 1), (13, 2)):
        hull, = by_role(plan([line(OPEN + 2, qty=qty)]).lines[1], "hull")
        assert (hull.qty, hull.runs, hull.jobs) == (qty, qty, jobs)


def test_an_intermediate_rounds_as_the_planner_rounds_it():
    """Uniform jobs with the per-job count rounded up: 6 components on
    4-run jobs install as 2 jobs of 3."""
    result = plan([line(OPEN + 2, comp_per_job=4)]).lines[1]
    comp, = by_role(result, "build", COMP)
    assert (comp.qty, comp.runs, comp.jobs) == (6, 6, 2)
    assert orders.job_sizing(chain(comp_per_job=4)[COMP], 7) == (8, 2)


# --- tight dates -------------------------------------------------------------


def test_a_tight_date_buys_what_cannot_be_built_in_time():
    """Hull in OPEN+1: the component is still built (in the open run);
    the material it needs today cannot be, so it is bought."""
    result = plan([line(OPEN + 1)]).lines[1]
    comp, = by_role(result, "build", COMP)
    assert (comp.run, comp.need_run) == (OPEN, OPEN + 1)
    bought, = by_role(result, "buy")
    assert (bought.type_id, bought.run, bought.qty) == (MAT, OPEN, 18)
    # The stage itself says the date forced it (what the order's "to buy
    # to make the index" list marks, user ruling 2026-12-18) — and no
    # other stage of the line does.
    assert bought.forced and bought.as_row()["forced"] == 1
    assert [s.role for s in result.stages if s.forced] == ["buy"]
    assert not by_role(result, "build", MAT)
    assert result.forced_buys == 1
    assert result.forced_isk == 18 * (100.0 - 30.0)
    assert result.earliest_run == OPEN + 2
    assert [code for code, _text in result.warnings] == ["tight"]


def test_a_hull_due_now_buys_its_components():
    result = plan([line(OPEN)]).lines[1]
    bought, = by_role(result, "buy")
    assert (bought.type_id, bought.run, bought.qty) == (COMP, OPEN, 6)
    assert not by_role(result, "build")
    # ... and nothing below the bought component is planned at all.
    assert {s.type_id for s in result.stages} == {HULL, COMP, RAW_HULL}


def test_what_still_fits_is_built_whatever_buying_it_would_cost():
    """User ruling 2026-12-18: "instead of buying the plan will try to
    build starting the latest possible". Hull in OPEN+1: the component
    can still start in the open run, so it is BUILT — also when the
    material it then has to buy costs more over building than buying the
    finished component would have (18 x 270 = 4,860 against 6 x 600 =
    3,600). The first build moved the cut up to the component there."""
    cheap = plan([line(OPEN + 1)]).lines[1]
    assert [s.type_id for s in by_role(cheap, "buy")] == [MAT]

    dear = plan([line(OPEN + 1)], prices={COMP: 1000.0, MAT: 300.0}).lines[1]
    comp, = by_role(dear, "build")
    assert (comp.type_id, comp.run, comp.need_run) == (COMP, OPEN, OPEN + 1)
    bought, = by_role(dear, "buy")
    assert (bought.type_id, bought.run, bought.qty, bought.forced) == (MAT, OPEN, 18, True)
    assert dear.forced_isk == 18 * (300.0 - 30.0)


def test_every_purchase_the_date_forces_is_dated_in_the_open_run():
    """A fourth level under the material. Hull in OPEN+2: the component
    and the material can both still be built; the sub-material would
    have had to start a run ago. It is the ONE thing bought — in the
    open run, where the material's job needs it — however dear: the list
    of what the plan cannot make in time is what has to be on hand at
    the next index."""
    sub_id, raw_sub = 4, 13
    nodes = dict(chain())
    nodes[MAT] = Node(MAT, "Material", 2, True, REACTION, 1, 1, 50,
                      draw=lambda runs, jobs: {sub_id: 5 * runs})
    nodes[sub_id] = Node(sub_id, "Sub-material", 3, True, REACTION, 1, 1, 50,
                         draw=lambda runs, jobs: {raw_sub: 10 * runs})
    nodes[raw_sub] = Node(raw_sub, "Raw S", 4)
    del nodes[RAW_MAT]
    prices = {COMP: 1000.0, MAT: 100.0, sub_id: 120.0}
    built = {COMP: 400.0, MAT: 30.0, sub_id: 20.0}
    result = orders.schedule(
        [Line(1, HULL, 3, OPEN + 2, nodes)], OPEN, pools(), prices.get, built.get
    ).lines[1]
    assert [(s.type_id, s.run) for s in by_role(result, "build")] == [
        (COMP, OPEN + 1), (MAT, OPEN),
    ]
    bought, = by_role(result, "buy")
    assert (bought.type_id, bought.run, bought.qty, bought.forced) == (sub_id, OPEN, 90, True)
    assert {s.run for s in result.stages if s.forced} == {OPEN}
    assert result.forced_isk == 90 * (120.0 - 20.0)


def test_an_input_with_no_market_is_still_the_one_that_is_short():
    """No market for the material: the component above it is built all
    the same — not bought in the material's place — and the material is
    what the line says it cannot get."""
    result = plan([line(OPEN + 1)], prices={COMP: 1000.0}).lines[1]
    assert [s.type_id for s in by_role(result, "build")] == [COMP]
    assert [s.type_id for s in by_role(result, "buy")] == [MAT]
    assert result.unbuyable == 1
    assert orders.WARN_UNPRICED in [code for code, _text in result.warnings]


def test_nothing_buyable_is_said_plainly():
    result = plan([line(OPEN)], prices={}).lines[1]
    assert result.unbuyable == 1
    assert "unpriced" in [code for code, _text in result.warnings]
    assert result.earliest_run == OPEN + 2  # buildable in time from there


# --- stock -------------------------------------------------------------------


def test_working_stock_is_left_alone_while_there_is_time():
    """Ruling 1: with lead time the stage is built late; the standard
    lines' stock is not touched."""
    pool = pools(free={COMP: 50, MAT: 500})
    result = plan([line(OPEN + 2)], pool).lines[1]
    assert not by_role(result, "stock") and not by_role(result, "spare")
    assert pool.free == {COMP: 50, MAT: 500}


def test_the_date_forces_working_stock_and_the_rest_is_bought():
    pool = pools(free={COMP: 4})
    result = plan([line(OPEN)], pool).lines[1]
    taken, = by_role(result, "stock")
    assert (taken.type_id, taken.run, taken.qty) == (COMP, OPEN, 4)
    bought, = by_role(result, "buy")
    assert (bought.type_id, bought.qty) == (COMP, 2)
    assert pool.free[COMP] == 0
    assert result.forced_buys == 1
    # The line says both: it takes pipeline stock (nothing is bought to
    # replace that — user ruling 2026-12-17), and it buys the rest.
    assert [code for code, _text in result.warnings] == ["stock", "tight"]
    (text,) = [t for code, t in result.warnings if code == orders.WARN_STOCK]
    assert "1 intermediate is taken from your pipelines' working stock" in text


def test_spare_and_own_stock_are_not_pipeline_stock():
    """Only working stock a date forces is flagged: units built for the
    line, and stock no pipeline needs, cost the pipelines nothing."""
    pool = pools(free={COMP: 6}, spare={COMP: 6})
    assert plan([line(OPEN)], pool).lines[1].warnings == []
    pool = pools(own={1: {COMP: 6}})
    assert plan([line(OPEN + 1)], pool).lines[1].warnings == []


def test_stock_brings_the_earliest_index_forward():
    """Covered at the component level, the hull can start now; covered at
    the material level, one run later."""
    assert plan([line(OPEN + 2)], pools(free={COMP: 6})).lines[1].earliest_run == OPEN
    assert plan([line(OPEN + 2)], pools(free={MAT: 18})).lines[1].earliest_run == OPEN + 1
    assert plan([line(OPEN + 2)]).lines[1].earliest_run == OPEN + 2


def test_spare_stock_is_claimed_first_and_held():
    """Stock no standard line needs covers the stage whatever the lead
    time; the claim is held until the run it is used in."""
    pool = pools(free={MAT: 100}, spare={MAT: 10})
    schedule = plan([line(OPEN + 2)], pool)
    result = schedule.lines[1]
    claimed, = by_role(result, "spare")
    assert (claimed.type_id, claimed.run, claimed.qty) == (MAT, OPEN + 1, 10)
    built, = by_role(result, "build", MAT)
    assert built.qty == 8  # only the rest is built
    assert (pool.spare[MAT], pool.free[MAT]) == (0, 90)
    assert schedule.holds_after(OPEN) == {MAT: 18}  # 10 claimed + 8 being built
    assert schedule.holds_after(OPEN + 1) == {COMP: 6}


def test_a_claim_an_executed_run_held_is_the_lines_whatever_is_spare_now():
    """Review 2026-12-17. Once a run has held a line's claim the row
    stops rebuilding those units, so they no longer show as spare — the
    claim is handed in on its own (Pools.claimed) and the line takes it
    first, as spare stock, with nothing built and no pool touched."""
    pool = pools(free={COMP: 0}, spare={COMP: 0}, claimed={1: {COMP: 6}})
    schedule = plan([line(OPEN + 2)], pool)
    result = schedule.lines[1]
    claim, = by_role(result, "spare", COMP)
    assert (claim.run, claim.qty) == (OPEN + 2, 6)
    assert not by_role(result, "build") and not by_role(result, "buy")
    assert schedule.holds_after(OPEN) == {COMP: 6}
    assert [(s.type_id, s.run, s.qty) for s in schedule.claims_after(OPEN)] == [
        (COMP, OPEN + 2, 6)
    ]
    assert schedule.claims_after(OPEN + 2) == []
    assert pool.claimed[1][COMP] == 0
    # A claim covers its own line only, and only as far as it goes.
    short = plan(
        [line(OPEN + 2), line(OPEN + 2, line_id=2)],
        pools(claimed={1: {COMP: 4}}),
    )
    first, second = short.lines[1], short.lines[2]
    assert [s.qty for s in by_role(first, "spare", COMP)] == [4]
    assert [s.qty for s in by_role(first, "build", COMP)] == [2]
    assert not by_role(second, "spare") and [s.qty for s in by_role(second, "build", COMP)] == [6]
    # ... and a probe for the earliest index does not use it up.
    assert first.earliest_run == OPEN + 2
    # A claim and today's spare stock of the same item are ONE stage (a
    # stage is keyed by line, run, type and role — two would collide).
    pool = pools(free={COMP: 2}, spare={COMP: 2}, claimed={1: {COMP: 3}})
    both = plan([line(OPEN + 2)], pool).lines[1]
    assert [(s.run, s.qty) for s in by_role(both, "spare", COMP)] == [(OPEN + 2, 5)]
    assert [s.qty for s in by_role(both, "build", COMP)] == [1]
    assert (pool.claimed[1][COMP], pool.spare[COMP], pool.free[COMP]) == (0, 0, 0)
    keys = [(s.line_id, s.run, s.type_id, s.role, s.need_run) for s in both.stages]
    assert len(keys) == len(set(keys))


def test_spare_stock_is_claimed_only_within_reach():
    """User ruling 2026-12-20 (review question H). A line takes stock no
    standard line needs only from the last plan in which building the
    item instead would have to start. A component's own chain is one run
    deep (its material), so six spare components are claimed for a hull
    two runs out — and left alone for a hull three runs out: that line
    plans to build, late, holds nothing, and the open run carries
    nothing of it. Claimed at any distance, the hold made the pipelines
    re-make the stock at once."""
    near = plan([line(OPEN + 2)], pools(free={COMP: 6}, spare={COMP: 6}))
    claim, = by_role(near.lines[1], "spare", COMP)
    assert (claim.run, claim.qty) == (OPEN + 2, 6)
    assert near.holds_after(OPEN) == {COMP: 6}
    pool = pools(free={COMP: 6}, spare={COMP: 6})
    far = plan([line(OPEN + 3)], pool)
    result = far.lines[1]
    assert not by_role(result, "spare") and not by_role(result, "buy")
    assert [(s.type_id, s.run, s.qty) for s in by_role(result, "build")] == [
        (COMP, OPEN + 2, 6), (MAT, OPEN + 1, 18),
    ]
    assert far.holds_after(OPEN) == {} and far.live_lines(OPEN) == set()
    assert (pool.spare[COMP], pool.free[COMP]) == (6, 6)
    assert result.warnings == []
    # The material's inputs are raw: it is in reach one run before its
    # job would go in — for a hull two runs out, not for one three out.
    assert [
        s.qty for s in by_role(
            plan([line(OPEN + 2)], pools(free={MAT: 18}, spare={MAT: 18})).lines[1],
            "spare", MAT,
        )
    ] == [18]
    assert not by_role(
        plan([line(OPEN + 3)], pools(free={MAT: 18}, spare={MAT: 18})).lines[1], "spare"
    )
    # One plan on, the far line is in reach and claims what is spare then.
    later = orders.schedule(
        [line(OPEN + 3)], OPEN + 1, pools(free={COMP: 6}, spare={COMP: 6}),
        PRICES.get, CHAIN.get,
    )
    assert [(s.run, s.qty) for s in by_role(later.lines[1], "spare", COMP)] == [
        (OPEN + 3, 6)
    ]
    # A line whose target has passed is planned in the open run: in reach.
    late = plan([line(OPEN - 4)], pools(free={COMP: 6}, spare={COMP: 6})).lines[1]
    assert [s.qty for s in by_role(late, "spare", COMP)] == [6]


def test_a_type_outside_every_standard_chain_is_claimed_at_any_distance():
    """No pipeline row re-makes a type outside every standard chain and
    nothing else uses it: the line claims it however far off, and holds
    it (Pools.outside)."""
    pool = pools(free={COMP: 6}, spare={COMP: 6}, outside={COMP})
    far = plan([line(OPEN + 6)], pool)
    claim, = by_role(far.lines[1], "spare", COMP)
    assert (claim.run, claim.qty) == (OPEN + 6, 6)
    assert not by_role(far.lines[1], "build")
    assert far.holds_after(OPEN) == {COMP: 6}
    assert (pool.spare[COMP], pool.free[COMP]) == (0, 0)
    # ... the copy a probe takes carries the set.
    assert pool.copy().outside == {COMP}
    # Only that type: the material under it is judged by reach.
    mixed = plan(
        [line(OPEN + 6)],
        pools(free={MAT: 18}, spare={MAT: 18}, outside={COMP}),
    )
    assert not by_role(mixed.lines[1], "spare")


def test_a_claim_out_of_reach_is_left_for_the_caller():
    """A claim an executed run held is the line's within reach. Out of
    reach — the order's target was moved later — the walk does not take
    it: it is still in Pools.claimed when the schedule is done, which is
    how the caller knows to let it lapse (engine._order_plan). So is the
    part of a claim the line no longer needs, and the claim of a line
    that is owed nothing."""
    pool = pools(claimed={1: {COMP: 6}})
    result = plan([line(OPEN + 3)], pool).lines[1]
    assert not by_role(result, "spare") and pool.claimed[1][COMP] == 6
    assert [s.qty for s in by_role(result, "build", COMP)] == [6]
    # In reach it is taken, and only what the line needs of it.
    pool = pools(claimed={1: {COMP: 9, MAT: 5}})
    result = plan([line(OPEN + 2)], pool).lines[1]
    assert [s.qty for s in by_role(result, "spare", COMP)] == [6]
    assert pool.claimed[1] == {COMP: 3, MAT: 5}  # (no component is built: no material needed)
    # A line owed nothing is not walked at all.
    pool = pools(claimed={1: {COMP: 6}})
    plan([line(OPEN + 2, qty=0)], pool)
    assert pool.claimed[1] == {COMP: 6}


def test_the_reach_rule_never_costs_a_line_more_than_taking_the_stock():
    """Independent check of the draft (2026-12-20). The reach test reads
    the chain's shape; it does not see the scheduler pulling a build a
    run earlier because the orders' own jobs fill a slot pool. A hull
    three runs out leaves six spare components alone and builds its own
    one run before — but that run's pool, and the one before it, are
    full, so the build is pulled to the open run, where its material can
    no longer be made: eighteen units date-forced, with the six
    components sitting in the hangar. Where the rule turns stock away
    the line is walked once more without it, and the better plan stands."""
    def crowded(**kw):
        return pools(
            slots={MFG: 1, REACTION: 100},
            used={(OPEN + 2, MFG): 1, (OPEN + 1, MFG): 1}, **kw,
        )

    # What the rule alone would do (a walk that never falls back):
    gated = orders._LinePlanner(
        line(OPEN + 3), OPEN, OPEN + 3, crowded(free={COMP: 6}, spare={COMP: 6}),
        PRICES.get, CHAIN.get,
    )
    alone = gated.run()
    assert gated.refused
    assert [(s.type_id, s.run) for s in by_role(alone, "build")] == [(COMP, OPEN)]
    forced, = by_role(alone, "buy", MAT)
    assert (forced.run, forced.forced_qty) == (OPEN, 18)
    assert alone.forced_isk == 18 * (PRICES[MAT] - CHAIN[MAT])

    # The schedule: the spare components after all — nothing forced.
    pool = crowded(free={COMP: 6}, spare={COMP: 6})
    result = plan([line(OPEN + 3)], pool).lines[1]
    claim, = by_role(result, "spare", COMP)
    assert (claim.run, claim.qty) == (OPEN + 3, 6)
    assert not by_role(result, "build") and not by_role(result, "buy")
    assert result.forced_isk == 0 and result.warnings == []
    # ... and the pools are the chosen walk's: the stock taken, and no
    # slot of the build that was not kept.
    assert (pool.spare[COMP], pool.free[COMP]) == (0, 0)
    assert pool.used == {
        (OPEN + 2, MFG): 1, (OPEN + 1, MFG): 1, (OPEN + 3, MFG): 1,
    }

    # With room for the build the rule holds: the stock stays put.
    pool = pools(free={COMP: 6}, spare={COMP: 6})
    result = plan([line(OPEN + 3)], pool).lines[1]
    assert not by_role(result, "spare") and (pool.spare[COMP], pool.free[COMP]) == (6, 6)
    # Equal either way (nothing forced, nothing taken): the rule's plan.
    assert orders._burden(result, CHAIN.get) == (0, 0, 0, 0, 0)
    # And with NO spare to turn away the rule decides nothing: one walk.
    walks = []
    real = orders._LinePlanner.run

    def counting(self):
        walks.append(self.reach)
        return real(self)

    orders._LinePlanner.run = counting
    try:
        orders._plan_line(line(OPEN + 3), OPEN, OPEN + 3, crowded(), PRICES.get, CHAIN.get)
        assert walks == [True]
        del walks[:]
        orders._plan_line(
            line(OPEN + 3), OPEN, OPEN + 3, crowded(free={COMP: 6}, spare={COMP: 6}),
            PRICES.get, CHAIN.get,
        )
        assert walks == [True, False]
    finally:
        orders._LinePlanner.run = real


def test_a_lines_burden_is_what_its_date_costs_worst_first():
    """What the fallback compares: inputs nothing can buy, then the ISK
    forced over building, then the working stock taken (at chain cost),
    then the units the date forces, then the slot warnings."""
    tight = plan([line(OPEN)]).lines[1]                        # buys six components
    assert orders._burden(tight, CHAIN.get) == (0, 6 * 600, 0, 6, 0)
    stocked = plan([line(OPEN)], pools(free={COMP: 4})).lines[1]  # four from stock
    assert orders._burden(stocked, CHAIN.get) == (0, 2 * 600, 4 * 400, 6, 0)
    unpriced = plan([line(OPEN)], prices={MAT: 100.0}).lines[1]
    assert orders._burden(unpriced, CHAIN.get)[0] == 1
    full = plan([line(OPEN + 2)], pools(slots={MFG: 0, REACTION: 100})).lines[1]
    assert orders._burden(full, CHAIN.get)[4] >= 1
    assert orders._burden(stocked, CHAIN.get) < orders._burden(tight, CHAIN.get)
    # A purchase the market beats on every unit is no forced unit.
    cheap = plan([line(OPEN + 1)], prices={COMP: 1000.0, MAT: 25.0}).lines[1]
    assert by_role(cheap, "buy", MAT) and orders._burden(cheap, CHAIN.get) == (0, 0, 0, 0, 0)


def test_a_date_forced_purchase_the_market_beats_still_weighs_on_the_line():
    """Sixth check of the draft (2026-12-20). Material the market sells
    at its build cost, the cheap book used up: a date-forced purchase of
    it has NO premium, and weighed nothing. So the rule's walk — the
    components built in the open run, eighteen units of material bought
    for the date — tied with the walk that takes the six spare
    components, and the tie went to the rule: a forced purchase, a
    build-ahead item and a "tight" warning, beside components sitting in
    the hangar. The units the date forces break the tie."""
    at_cost = {COMP: 1000.0, MAT: CHAIN[MAT]}

    def crowded():
        return pools(
            slots={MFG: 1, REACTION: 100},
            used={(OPEN + 2, MFG): 1, (OPEN + 1, MFG): 1},
            free={COMP: 6}, spare={COMP: 6}, cheap={MAT: 0},
        )

    gated = orders._LinePlanner(
        line(OPEN + 3), OPEN, OPEN + 3, crowded(), at_cost.get, CHAIN.get
    )
    alone = gated.run()
    assert gated.refused
    forced, = by_role(alone, "buy", MAT)
    assert (forced.run, forced.forced_qty, alone.forced_isk) == (OPEN, 18, 0.0)
    assert orders._burden(alone, CHAIN.get) == (0, 0, 0, 18, 0)

    pool = crowded()
    result = plan([line(OPEN + 3)], pool, prices=at_cost).lines[1]
    claim, = by_role(result, "spare", COMP)
    assert (claim.run, claim.qty) == (OPEN + 3, 6)
    assert not by_role(result, "buy") and not by_role(result, "build")
    assert result.warnings == [] and orders._burden(result, CHAIN.get) == (0, 0, 0, 0, 0)
    assert (pool.spare[COMP], pool.free[COMP]) == (0, 0)


def test_pools_take_a_trial_copy_in_place():
    """_plan_line walks a copy and hands the result back into the pools
    object every caller holds."""
    pool = pools(free={COMP: 6}, spare={COMP: 6}, own={1: {MAT: 2}}, claimed={1: {COMP: 1}})
    free, own = pool.free, pool.own
    trial = pool.copy()
    trial.free[COMP] = 1
    trial.own[1][MAT] = 0
    trial.used[(OPEN, MFG)] = 3
    trial.claimed[1][COMP] = 0
    trial.cheap_used[(OPEN, COMP)] = 2
    trial.merged_runs[(OPEN, MAT)] = 5
    assert (pool.free[COMP], pool.own[1][MAT], pool.used) == (6, 2, {})
    pool.take(trial)
    assert pool.free is free and pool.own is own
    assert (pool.free[COMP], pool.own[1][MAT], pool.claimed[1][COMP]) == (1, 0, 0)
    assert pool.used == {(OPEN, MFG): 3}
    assert pool.cheap_used == {(OPEN, COMP): 2} and pool.merged_runs == {(OPEN, MAT): 5}


def test_a_line_is_live_for_its_own_stages_and_holds():
    """Review 2026-12-17: a line joins a run for a stage dated in it or
    units held through it — never because another line holds a type of
    its chain."""
    schedule = plan([line(OPEN + 1), line(OPEN + 6, line_id=2)])
    assert schedule.live_lines(OPEN) == {1}
    assert COMP in schedule.holds_after(OPEN)  # line 1's, a type line 2 uses too
    assert schedule.live_lines(OPEN + 4) == {2}
    spare = plan([line(OPEN + 2)], pools(free={COMP: 6}, spare={COMP: 6}))
    assert spare.stages_in(OPEN) == [] and spare.live_lines(OPEN) == {1}


def test_units_built_for_the_line_are_its_own():
    """What an executed run built for the line is used before anything
    else, at no new cost, and held until then."""
    pool = pools(own={1: {COMP: 6}})
    schedule = plan([line(OPEN + 1)], pool)
    result = schedule.lines[1]
    own, = by_role(result, "own")
    assert (own.type_id, own.run, own.qty, own.cost_qty) == (COMP, OPEN + 1, 6, 0.0)
    assert not by_role(result, "build") and not by_role(result, "buy")
    assert schedule.holds_after(OPEN) == {COMP: 6}
    assert result.earliest_run == OPEN
    assert pool.own[1][COMP] == 0


def test_lines_take_stock_in_priority_order():
    pool = pools(free={COMP: 6})
    schedule = plan([line(OPEN, line_id=1), line(OPEN, line_id=2)], pool)
    assert [s.qty for s in by_role(schedule.lines[1], "stock")] == [6]
    assert not by_role(schedule.lines[2], "stock")
    assert [s.qty for s in by_role(schedule.lines[2], "buy")] == [6]


# --- the market rule ---------------------------------------------------------


def test_a_market_beaten_intermediate_is_bought_not_built():
    """Ruling 2: the market beats building the material, so it is bought
    in the run it is needed — with all the time in the world, and without
    counting as a purchase the date forced."""
    result = plan([line(OPEN + 5)], prices={COMP: 1000.0, MAT: 25.0}).lines[1]
    bought, = by_role(result, "buy")
    assert (bought.type_id, bought.run, bought.qty) == (MAT, OPEN + 4, 18)
    assert not bought.forced and bought.as_row()["forced"] == 0
    assert not by_role(result, "build", MAT)
    assert result.forced_buys == 0 and result.warnings == []
    assert result.earliest_run == OPEN + 1  # nothing below the component to wait for


def test_a_market_beaten_item_does_not_take_working_stock():
    pool = pools(free={MAT: 500})
    result = plan([line(OPEN + 5)], pool, prices={COMP: 1000.0, MAT: 25.0}).lines[1]
    assert not by_role(result, "stock")
    assert pool.free[MAT] == 500


# --- the market beats building: as deep as the book is cheap ----------------


def test_the_market_is_bought_only_as_deep_as_the_book_is_cheap():
    """Review 2026-12-18: the book holds 4 Components at or below the
    build cost. A line needing 6, with time to build, buys those 4 and
    BUILDS the other 2 a run earlier; the next line wants Components in
    the same run, finds the cheap ones gone and builds all of its own.
    A later run finds the book there again. (Judged at the best quote,
    every line "bought" its whole need from a book holding a fraction of
    it at that price.)"""
    pool = pools(cheap={COMP: 4})
    schedule = plan(
        [line(OPEN + 2, line_id=1), line(OPEN + 2, line_id=2), line(OPEN + 3, line_id=3)],
        pool,
    )
    first = schedule.lines[1]
    buy, = by_role(first, "buy", COMP)
    assert (buy.run, buy.qty, buy.forced, buy.forced_qty) == (OPEN + 2, 4, False, 0)
    build, = by_role(first, "build", COMP)
    assert (build.run, build.need_run, build.qty) == (OPEN + 1, OPEN + 2, 2)
    second = schedule.lines[2]
    assert not by_role(second, "buy", COMP)
    assert by_role(second, "build", COMP)[0].qty == 6
    third, = by_role(schedule.lines[3], "buy", COMP)
    assert (third.run, third.qty) == (OPEN + 3, 4)
    assert pool.cheap_used == {(OPEN + 2, COMP): 4, (OPEN + 3, COMP): 4}
    assert all(result.forced_buys == 0 for result in schedule.lines.values())


def test_a_tight_date_buys_the_cheap_units_takes_stock_then_buys_the_rest():
    """The hull is due now, so its 6 Components can no longer be built.
    The book holds 2 at or below the build cost: bought, as on any run.
    Of the 4 the date forces, 1 is in working stock and 3 are bought
    dearer than building — ONE buy stage of 5 units, 3 of them the
    date's."""
    pool = pools(cheap={COMP: 2}, free={COMP: 1})
    # (a book with cheap units has its best quote at or below the build
    # cost: 300 against 400)
    result = plan(
        [line(OPEN)], pool, prices={COMP: 300.0, MAT: 100.0}
    ).lines[1]
    stock, = by_role(result, "stock", COMP)
    buy, = by_role(result, "buy", COMP)
    assert stock.qty == 1
    assert (buy.qty, buy.forced, buy.forced_qty) == (5, True, 3)
    assert result.forced_buys == 1
    # The warning's ISK is the QUOTE over building — nothing here, where
    # the quote is one of the cheap units (a documented limit: what the
    # date-forced units really cost is the book behind them, which the
    # build-ahead list walks).
    assert result.forced_isk == 0
    assert pool.free[COMP] == 0
    assert math.isclose(stock.cost_qty + buy.cost_qty, 6)


def test_with_no_book_on_record_the_quote_decides_for_any_quantity():
    """A type with no order book (Pools.cheap has no entry): bought
    outright where its quote beats building, built otherwise — the rule
    as it was."""
    cheap = {COMP: 300.0, MAT: 100.0}  # the Component's quote beats its 400 build cost
    result = plan([line(OPEN + 2)], prices=cheap).lines[1]
    buy, = by_role(result, "buy", COMP)
    assert (buy.qty, buy.forced_qty) == (6, 0)
    assert not by_role(result, "build", COMP)


# --- a reaction's full window is the plan row's rounding, not the line's -----


def test_a_line_asks_a_reaction_for_its_own_runs_not_a_full_window():
    """18 units wanted from a reaction that runs 50 runs a job: the line
    asks for 18 runs in one job. The plan's row runs the slot's full
    window, as it always does — that surplus is standard work, sized
    once for everything that needs the item, and never the order's
    (review 2026-12-18; until then the line asked for all 50 runs and
    for their inputs)."""
    result = plan([line(OPEN + 2, mat_saturating=True)]).lines[1]
    mat, = by_role(result, "build", MAT)
    assert (mat.qty, mat.runs, mat.jobs) == (18, 18, 1)
    assert mat.cost_qty == 18
    raw, = by_role(result, "raw", RAW_MAT)
    assert raw.qty == 1800
    assert math.isclose(raw.cost_qty, 1800)
    assert orders.job_sizing(chain(mat_saturating=True)[MAT], 18) == (18, 1)
    assert orders.job_sizing(chain(mat_saturating=True)[MAT], 51) == (51, 2)


def test_two_lines_sharing_a_reaction_take_only_what_their_own_runs_draw():
    """Review 2026-12-18: two lines each need six runs of the same
    reaction in the open run, and its input can no longer be built in
    time — the date forces it. Sized at a full window per line, each
    line asked for 50 runs' input: the first took all the working stock
    and the second force-bought a window's worth, for windows no job
    would run. Each takes what ITS six runs draw; the stock covers both
    and nothing is bought."""
    X = 4

    def shared():
        nodes = chain(mat_saturating=True)
        nodes[MAT] = Node(MAT, "Material", 2, True, REACTION, 1, 1, 50,
                          saturating=True, draw=lambda runs, jobs: {X: 100 * runs})
        nodes[X] = Node(X, "Input", 3, True, MFG, 1, 1, 1000,
                        draw=lambda runs, jobs: {RAW_MAT: runs})
        nodes[RAW_MAT] = Node(RAW_MAT, "Raw M", 4)
        return nodes

    lines = [Line(1, HULL, 1, OPEN + 2, shared()), Line(2, HULL, 1, OPEN + 2, shared())]
    pool = pools(free={X: 1500})
    schedule = plan(lines, pool, prices={**PRICES, X: 5.0}, built={**CHAIN, X: 1.0})
    for line_id in (1, 2):
        mat, = by_role(schedule.lines[line_id], "build", MAT)
        assert (mat.run, mat.qty, mat.runs, mat.jobs) == (OPEN, 6, 6, 1)
    inputs = [(s.line_id, s.role, s.qty) for s in schedule.stages() if s.type_id == X]
    assert inputs == [(1, "stock", 600), (2, "stock", 600)]
    assert pool.free[X] == 300
    assert all(result.forced_buys == 0 for result in schedule.lines.values())


def test_lines_sharing_a_reactions_window_share_its_slot():
    """Second check (2026-12-19): the plan's row packs every line's runs
    of a reaction into full windows together, so two lines needing six
    runs each run ONE 50-run job. Counted line by line they took two
    slots: with one reaction slot the second line was warned of a
    shortage that is not there (or, with time to spare, pulled a run
    early and held). They share the slot; a third window's worth of runs
    does need another."""
    def lines(count):
        return [
            Line(i, HULL, 1, OPEN + 2, chain(mat_saturating=True))
            for i in range(1, count + 1)
        ]

    one_slot = lambda: pools(slots={MFG: 100, REACTION: 1})  # noqa: E731
    pool = one_slot()
    shared = plan(lines(2), pool)
    for line_id in (1, 2):
        mat, = by_role(shared.lines[line_id], "build", MAT)
        assert (mat.run, mat.runs) == (OPEN, 6)
        assert "slots" not in [code for code, _t in shared.lines[line_id].warnings]
    assert pool.used[(OPEN, REACTION)] == 1 and pool.merged_runs[(OPEN, MAT)] == 12
    # Nine lines: 54 runs are two windows — the ninth line opens the
    # second, and with one slot that is a shortage.
    crowded = plan(lines(9), one_slot())
    assert [
        "slots" in [code for code, _t in crowded.lines[i].warnings] for i in range(1, 10)
    ] == [False] * 8 + [True]


def test_only_what_the_line_uses_is_held():
    schedule = plan([line(OPEN + 2, mat_saturating=True)])
    assert schedule.holds_after(OPEN) == {MAT: 18}


# --- slots -------------------------------------------------------------------


def test_orders_alone_filling_a_pool_pull_a_stage_a_run_earlier():
    """One reaction slot, two lines each needing a material job in the
    same run: the second line's job goes a run earlier, and its output is
    held the extra run."""
    pool = pools(slots={MFG: 100, REACTION: 1})
    schedule = plan(
        [line(OPEN + 3, line_id=1), line(OPEN + 3, line_id=2)], pool
    )
    first, = by_role(schedule.lines[1], "build", MAT)
    second, = by_role(schedule.lines[2], "build", MAT)
    assert (first.run, first.need_run) == (OPEN + 1, OPEN + 2)
    assert (second.run, second.need_run) == (OPEN, OPEN + 2)
    assert schedule.jobs_by_run()[(OPEN, REACTION)] == 1
    assert schedule.holds_after(OPEN + 1) == {MAT: 36}
    assert not schedule.lines[2].warnings


def test_no_room_back_to_the_open_run_is_a_warning():
    pool = pools(slots={MFG: 100, REACTION: 1})
    schedule = plan(
        [line(OPEN + 2, line_id=1), line(OPEN + 2, line_id=2)], pool
    )
    assert "slots" in [code for code, _t in schedule.lines[2].warnings]


# --- late lines, summaries ---------------------------------------------------


def test_a_passed_target_is_scheduled_in_the_open_run_and_says_so():
    result = plan([line(OPEN - 3)]).lines[1]
    assert result.scheduled_run == OPEN
    assert by_role(result, "hull")[0].run == OPEN
    assert "late" in [code for code, _text in result.warnings]
    assert result.summary()["scheduled_run_number"] == OPEN


def test_a_line_with_nothing_left_to_start_is_skipped():
    assert plan([line(OPEN + 2, qty=0)]).lines == {}


# --- hull jobs already in build -------------------------------------------------


def test_a_line_with_hulls_in_build_is_covered_whole_and_marked():
    """5 of 10 hulls are in build. The line is covered whole — the pools
    it meets are the stock as it stood before those jobs took their
    components — and the part inside the jobs is marked: what was on
    hand first, bought units last."""
    result = plan(
        [Line(1, HULL, 10, OPEN, chain(), started=5)], pools(free={COMP: 8})
    ).lines[1]
    hull, = by_role(result, "hull")
    assert (hull.qty, hull.started_qty, hull.runs) == (10, 5, 10)
    stock, = by_role(result, "stock", COMP)
    buy, = by_role(result, "buy", COMP)
    assert (stock.qty, buy.qty) == (8, 12)
    # The five hulls in build hold 10 components: the 8 from stock and 2
    # of the bought ones.
    assert (stock.started_qty, buy.started_qty) == (8, 2)
    raw, = by_role(result, "raw", RAW_HULL)
    assert (raw.qty, raw.started_qty) == (50, 25)
    # Nothing below the hull's own inputs is marked.
    assert not any(s.started_qty for s in result.stages if s.type_id in (MAT, RAW_COMP, RAW_MAT))


def test_own_stock_is_not_claimed_twice_with_hulls_in_build():
    """Second check (2026-12-19): 12 components were built for the line
    in an executed run. With half its hulls in build the started part
    was recorded as "own" AND the whole own figure was handed to the
    rest again — units already inside the jobs counted as still there.
    The line has its 12 once."""
    pool = pools(own={1: {COMP: 12}}, free={COMP: 8})
    result = plan([Line(1, HULL, 10, OPEN, chain(), started=5)], pool).lines[1]
    own, = by_role(result, "own", COMP)
    stock, = by_role(result, "stock", COMP)
    assert (own.qty, stock.qty) == (12, 8) and not by_role(result, "buy", COMP)
    assert (own.started_qty, stock.started_qty) == (10, 0)
    assert pool.own[1][COMP] == 0


def test_hulls_in_build_and_the_rest_each_draw_as_the_jobs_they_are():
    """Second check (2026-12-19): the game rounds a job's materials once
    per job. Six hulls in one job draw 7 components here; three in build
    and three still to start are two jobs drawing 4 each. Taken as "the
    whole line less the started jobs", the job left to start came out a
    unit short."""
    def split(runs, jobs):
        base, extra = divmod(runs, jobs)
        return [base + (1 if i < extra else 0) for i in range(jobs)]

    nodes = chain()
    nodes[HULL] = Node(
        HULL, "Hull", 0, True, MFG, 1, 1, 10, exact=True,
        draw=lambda runs, jobs: {
            COMP: sum(math.ceil(1.1 * r) for r in split(runs, jobs))
        },
    )

    def components(result):
        return [
            s for s in result.stages
            if s.type_id == COMP and s.need_run == OPEN and s.role in ("buy", "stock")
        ]

    whole = plan([Line(1, HULL, 6, OPEN, nodes)]).lines[1]
    assert sum(s.qty for s in components(whole)) == 7
    part = plan([Line(1, HULL, 6, OPEN, nodes, started=3)]).lines[1]
    assert sum(s.qty for s in components(part)) == 8
    assert sum(s.started_qty for s in components(part)) == 4


def test_hulls_in_build_take_no_slot_again():
    """A job already installed holds its slot: only the jobs still to
    start are counted against the pool."""
    twenty = Line(1, HULL, 20, OPEN, chain())  # two 10-run jobs
    tight = plan([twenty], pools(slots={MFG: 1, REACTION: 100})).lines[1]
    assert "slots" in [code for code, _text in tight.warnings]
    half = Line(1, HULL, 20, OPEN, chain(), started=10)
    going = plan([half], pools(slots={MFG: 1, REACTION: 100})).lines[1]
    assert "slots" not in [code for code, _text in going.warnings]


def test_stage_rows_carry_the_ledger_columns():
    row = plan([line(OPEN + 2)]).stages()[0].as_row()
    assert set(row) == {
        "line_id", "run_number", "type_id", "role", "need_run", "qty",
        "cost_qty", "runs", "jobs", "activity_id", "depth", "forced",
        "started_qty",
    }


def test_blueprint_mode_from_the_game_data():
    assert orders.blueprint_mode(True, False) == "invented"
    assert orders.blueprint_mode(True, True) == "invented"
    assert orders.blueprint_mode(False, True) == "bpo"
    assert orders.blueprint_mode(False, False) == "bpc"
    assert orders.blueprint_mode(False, None) == "bpo"
