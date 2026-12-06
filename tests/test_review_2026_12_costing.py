"""Review 2026-12-05 — costing: the Null Sec Market Share of a
compressed-covered raw.

A raw part-sourced from compressed ore is costed as one LANDED material
line with no venue (`CostLine.landed`, venue None). The share's numerator
read such a line as 0 structure ISK while its whole landed cost sat in
the denominator, so a run whose covering ore — or whose direct remainder
— was bought at the structure market under-reported the share.

The fix only ATTRIBUTES the landed ISK: the line now carries
`structure_fraction` (the structure market's share of its landed cost).
Every test here therefore asserts two things — the share is right, and no
cost figure moved (unit cost, total, freight lines).

The run is test_purchases.py's hand-built fixture: Mexallon demand 1000 =
200 direct at Jita + 800 covered by 100 Compressed Veldspar (landed
ORE_LANDED, refining tax included); Tritanium 1000 at Jita; Pyerite split
600 Jita at 4.0 + 400 structure at 6.0.
"""

import pytest

from magoo import costing, store
from test_purchases import (  # noqa: F401 — conn / settings are fixtures
    COMPRESSED_VELDSPAR,
    DIRECT_LANDED,
    EFFECTIVE,
    HUB,
    HUB_RATE,
    MEXALLON,
    MINERAL_M3,
    ORE_LANDED,
    ORE_M3,
    ORE_TAX,
    OTHER,
    STRUCT,
    STRUCT_RATE,
    TRIT,
    build_run,
    build_shared_ore_run,
    by_type,
    conn,
    freight,
    lock,
    settings,
)

# The fixture's other two material lines, per hull.
TRIT_COST = 1000 * 5.0
PYERITE_COST = 1000 * 4.8
PYERITE_STRUCTURE = 400 * 6.0


def set_columns(conn, run_id, type_id, **columns):
    sets = ", ".join(f"{name} = ?" for name in columns)
    conn.execute(
        f"UPDATE index_run_item SET {sets} "
        "WHERE index_run_id = ? AND type_id = ?",
        (*columns.values(), run_id, type_id),
    )
    conn.commit()


def costs(cost):
    """The figures the fix must not move."""
    return (
        cost.total,
        cost.subtotal("material"),
        cost.subtotal("freight_in"),
        freight(cost),
        {t: line.unit_cost for t, line in by_type(cost).items()},
    )


def test_a_covering_ore_bought_at_the_structure_counts_as_structure_spend(
    conn, ref, settings
):
    pid, run_id = build_run(conn)
    at_hub = costing.hull_cost(conn, ref, settings, run_id, pid)
    # Everything feeding Mexallon was bought at Jita: no structure ISK,
    # and the line is field for field what it was before the fix.
    assert by_type(at_hub)[MEXALLON].structure_share() == 0.0
    assert by_type(at_hub)[MEXALLON].structure_fraction is None
    assert at_hub.structure_material_cost == pytest.approx(PYERITE_STRUCTURE)

    set_columns(conn, run_id, COMPRESSED_VELDSPAR, buy_venue=STRUCT)
    cost = costing.hull_cost(conn, ref, settings, run_id, pid)
    line = by_type(cost)[MEXALLON]
    # The ore's whole landed cost (its share of this raw is 1.0) over the
    # raw's landed cost.
    assert line.structure_share() == pytest.approx(ORE_LANDED / (EFFECTIVE * 1000))
    assert line.structure_cost_per_hull() == pytest.approx(ORE_LANDED)
    assert cost.structure_material_cost == pytest.approx(
        PYERITE_STRUCTURE + ORE_LANDED
    )
    materials = TRIT_COST + PYERITE_COST + EFFECTIVE * 1000
    assert cost.structure_material_share_pct == pytest.approx(
        (PYERITE_STRUCTURE + ORE_LANDED) / materials * 100
    )
    # The line is still the landed, venue-less compressed line, at the
    # share-of-cost branch (no fill price), and not one cost figure moved.
    assert line.landed is True and line.venue is None
    assert line.hub_fraction is None and line.structure_fill_price is None
    assert line.unit_cost == EFFECTIVE
    assert costs(cost) == costs(at_hub)
    # The cycle roll-up reads the same numerator.
    totals = costing.cycle_totals([{"cost": cost, "net": 1.0, "margin": 1.0}])
    assert totals.structure_share_pct == pytest.approx(
        cost.structure_material_share_pct
    )


def test_a_direct_remainder_bought_at_the_structure_counts_landed(
    conn, ref, settings
):
    """The 200 direct units at the structure: their landed ISK (price +
    the structure leg's freight) is structure spend, the Jita ore is not."""
    pid, run_id = build_run(conn)
    direct = 200 * (5.0 + STRUCT_RATE * MINERAL_M3)
    effective = (direct + ORE_LANDED) / 1000
    set_columns(
        conn, run_id, MEXALLON, buy_venue=STRUCT,
        direct_landed_isk=direct, effective_unit_cost=effective,
    )
    cost = costing.hull_cost(conn, ref, settings, run_id, pid)
    line = by_type(cost)[MEXALLON]
    assert line.unit_cost == effective
    assert line.structure_cost_per_hull() == pytest.approx(direct)
    assert line.structure_share() == pytest.approx(direct / (direct + ORE_LANDED))


def test_ore_purchase_lines_decide_the_ores_structure_share(conn, ref, settings):
    """60 of the 100 ore bought at the structure, the other 40 still at
    the plan's (Jita) price: the ore's structure share is its structure
    lines' landed ISK over its ex-tax landed cost, applied to what the ore
    realized. The realized cost itself is test_purchases.py's figure."""
    pid, run_id = build_run(conn)
    lock(conn, run_id, COMPRESSED_VELDSPAR, STRUCT, 60, 3.0)
    cost = costing.hull_cost(conn, ref, settings, run_id, pid)
    line = by_type(cost)[MEXALLON]
    bought = 60 * (3.0 + STRUCT_RATE * ORE_M3)
    rest = (ORE_LANDED - ORE_TAX) * 40 / 100
    realized_ore = bought + rest + ORE_TAX
    assert line.unit_cost == pytest.approx((DIRECT_LANDED + realized_ore) / 1000)
    assert line.locked and line.landed and line.venue is None
    assert line.structure_cost_per_hull() == pytest.approx(
        realized_ore * bought / (bought + rest)
    )


def test_an_ore_bought_elsewhere_is_not_the_structure_markets(
    conn, ref, settings
):
    """'other' is never the configured market's spend, even on a run
    whose plan put the ore at the structure (CostLine.structure_share)."""
    pid, run_id = build_run(conn)
    set_columns(conn, run_id, COMPRESSED_VELDSPAR, buy_venue=STRUCT)
    lock(conn, run_id, COMPRESSED_VELDSPAR, OTHER, 100, 3.0)
    line = by_type(costing.hull_cost(conn, ref, settings, run_id, pid))[MEXALLON]
    assert line.locked
    assert line.structure_share() == 0.0


def test_a_covered_raws_own_structure_purchases_count(conn, ref, settings):
    """Mexallon's 200 direct units bought at the structure at 2.0; the
    ore nobody bought stays the plan's (Jita)."""
    pid, run_id = build_run(conn)
    lock(conn, run_id, MEXALLON, STRUCT, 200, 2.0)
    line = by_type(costing.hull_cost(conn, ref, settings, run_id, pid))[MEXALLON]
    direct = 200 * (2.0 + STRUCT_RATE * MINERAL_M3)
    assert line.unit_cost == pytest.approx((direct + ORE_LANDED) / 1000)
    assert line.structure_cost_per_hull() == pytest.approx(direct)


def structure_isk(line, basis):
    """The structure ISK behind a covered raw's line, over its whole
    purchase basis (the line's unit cost is realized_total / basis)."""
    return line.structure_share() * line.unit_cost * basis


@pytest.mark.parametrize("bought", [100, 200, 600, 1000, 1100, 1250, 1500])
def test_own_structure_lines_keep_their_share_through_spill_and_stock_slice(
    conn, ref, settings, bought
):
    """The plan is all Jita and the cycle consumes 1250 (a 250-unit stock
    slice). Mexallon bought at the structure at 2.0 lands at 4.0: every
    unit the lines priced — the direct buy, then the covered units they
    displaced, then the stock slice, capped at the basis — is structure
    spend, and nothing else is (the Jita ore, the unbought direct units,
    the slice still at the plan)."""
    pid, run_id = build_run(conn)
    set_columns(conn, run_id, MEXALLON, cycle_need_qty=1250)
    lock(conn, run_id, MEXALLON, STRUCT, bought, 2.0)
    line = by_type(costing.hull_cost(conn, ref, settings, run_id, pid))[MEXALLON]
    landed = 2.0 + STRUCT_RATE * MINERAL_M3
    assert line.locked and line.landed and line.venue is None
    assert structure_isk(line, 1250) == pytest.approx(min(bought, 1250) * landed)


@pytest.mark.parametrize("bought", [0, 100, 200, 600, 1000, 1100, 1250, 1500])
def test_a_raw_fed_only_by_the_structure_is_wholly_structure_spend(
    conn, ref, settings, bought
):
    """Ore, direct remainder, stock slice and the raw's own purchases all
    at the structure: the terms of the numerator add up to the whole
    landed cost, whatever the lines displaced (share 1, never more)."""
    pid, run_id = build_run(conn)
    direct = 200 * (5.0 + STRUCT_RATE * MINERAL_M3)
    ore = 100 * (5.0 + STRUCT_RATE * ORE_M3) + ORE_TAX
    set_columns(
        conn, run_id, COMPRESSED_VELDSPAR, buy_venue=STRUCT,
        compressed_landed_isk=ore,
    )
    set_columns(
        conn, run_id, MEXALLON, buy_venue=STRUCT, cycle_need_qty=1250,
        direct_landed_isk=direct, effective_unit_cost=(direct + ore) / 1000,
    )
    if bought:
        lock(conn, run_id, MEXALLON, STRUCT, bought, 2.0)
    cost = costing.hull_cost(conn, ref, settings, run_id, pid)
    line = by_type(cost)[MEXALLON]
    assert line.structure_share() == pytest.approx(1.0)
    assert line.structure_share() <= 1.0
    assert line.structure_cost_per_hull() == pytest.approx(line.cost_per_hull)


@pytest.mark.parametrize("bought", [100, 600, 1100, 1500])
def test_hub_purchases_take_the_structure_share_off_what_they_displace(
    conn, ref, settings, bought
):
    """The mirror: a plan wholly at the structure, bought at Jita instead.
    What is left of the structure spend is the ore (bought whole until
    every covered unit left its route), the unbought direct units and the
    part of the stock slice still at the plan's own (all-structure)
    cost."""
    pid, run_id = build_run(conn)
    direct = 200 * (5.0 + STRUCT_RATE * MINERAL_M3)
    ore = 100 * (5.0 + STRUCT_RATE * ORE_M3) + ORE_TAX
    effective = (direct + ore) / 1000
    set_columns(
        conn, run_id, COMPRESSED_VELDSPAR, buy_venue=STRUCT,
        compressed_landed_isk=ore,
    )
    set_columns(
        conn, run_id, MEXALLON, buy_venue=STRUCT, cycle_need_qty=1250,
        direct_landed_isk=direct, effective_unit_cost=effective,
    )
    lock(conn, run_id, MEXALLON, HUB, bought, 2.0)
    line = by_type(costing.hull_cost(conn, ref, settings, run_id, pid))[MEXALLON]
    expected = (
        max(0, 200 - bought) * (5.0 + STRUCT_RATE * MINERAL_M3)
        + (ore if bought < 1000 else 0.0)
        + (250 - min(250, max(0, bought - 1000))) * effective
    )
    assert structure_isk(line, 1250) == pytest.approx(expected, abs=1e-6)


@pytest.mark.parametrize(
    "venue, pre_plan_isk",
    [(STRUCT, 100 * (2.0 + STRUCT_RATE * MINERAL_M3)), (HUB, 0.0)],
)
def test_pre_plan_stock_counts_at_the_venue_it_was_bought_at(
    conn, ref, settings, venue, pre_plan_isk
):
    """100 units dated before planned_start fill the stock slice (they
    displace nothing): structure spend only when bought there. The other
    150 slice units stay at the plan — all Jita here, so no share."""
    pid, run_id = build_run(conn)
    set_columns(conn, run_id, MEXALLON, cycle_need_qty=1250)
    conn.execute(
        "UPDATE index_run SET planned_start = '2026-09-10 12:00:00' "
        "WHERE index_run_id = ?",
        (run_id,),
    )
    store.replace_derived_purchases(conn, run_id, [dict(
        type_id=MEXALLON, venue=venue, quantity=100, unit_price=2.0,
        esi_kind="transaction", esi_id=1, date="2026-09-10T11:59:59Z")])
    conn.commit()
    line = by_type(costing.hull_cost(conn, ref, settings, run_id, pid))[MEXALLON]
    assert line.locked
    assert structure_isk(line, 1250) == pytest.approx(pre_plan_isk, abs=1e-6)


def test_a_sibling_that_stays_on_a_structure_ore_carries_all_of_it(
    conn, ref, settings
):
    """One structure-bought ore covering two raws. Mexallon's covered
    units are all bought at Jita instead, so it leaves the route and has
    no structure ISK; Tritanium absorbs the whole ore (§R7) and with it
    the whole structure spend."""
    pid, run_id = build_shared_ore_run(conn)
    set_columns(conn, run_id, COMPRESSED_VELDSPAR, buy_venue=STRUCT)
    plan = by_type(costing.hull_cost(conn, ref, settings, run_id, pid))
    assert plan[MEXALLON].structure_cost_per_hull() == pytest.approx(0.7 * ORE_LANDED)
    assert plan[TRIT].structure_cost_per_hull() == pytest.approx(0.3 * ORE_LANDED)

    lock(conn, run_id, MEXALLON, HUB, 800, 2.0)
    lines = by_type(costing.hull_cost(conn, ref, settings, run_id, pid))
    assert lines[MEXALLON].structure_share() == 0.0
    assert lines[TRIT].structure_cost_per_hull() == pytest.approx(ORE_LANDED)
    assert lines[TRIT].structure_share() == pytest.approx(1.0)


def test_an_untouched_covered_raw_keeps_its_plan_share_on_a_bought_run(
    conn, ref, settings
):
    """A purchase on an unrelated row arms the purchase pass for the
    whole run; the covered raw nothing moved still reports its share."""
    pid, run_id = build_run(conn)
    set_columns(conn, run_id, COMPRESSED_VELDSPAR, buy_venue=STRUCT)
    lock(conn, run_id, 34, HUB, 1000, 5.0)
    line = by_type(costing.hull_cost(conn, ref, settings, run_id, pid))[MEXALLON]
    assert not line.locked and line.unit_cost == EFFECTIVE
    assert line.structure_cost_per_hull() == pytest.approx(ORE_LANDED)


def test_the_share_never_reaches_a_snapshots_cost_or_equality(conn, ref, settings):
    """The snapshot loaded for costing (with ref) equals the bare one —
    the stamped share is outside equality — and every priced field is the
    same object-for-object value."""
    pid, run_id = build_run(conn)
    set_columns(conn, run_id, COMPRESSED_VELDSPAR, buy_venue=STRUCT)
    bare = costing._run_snapshot(conn, run_id)
    rates = costing._run_freight_rates(conn, run_id)
    full = costing._run_snapshot(
        conn, run_id, ref=ref, rates=rates, settings=settings
    )
    assert full == bare
    assert bare[MEXALLON].landed_structure_fraction is None
    assert full[MEXALLON].landed_structure_fraction == pytest.approx(
        ORE_LANDED / (EFFECTIVE * 1000)
    )
    assert full[MEXALLON].effective == bare[MEXALLON].effective == EFFECTIVE
    assert full[MEXALLON].venue == bare[MEXALLON].venue
    assert full[MEXALLON].structure_fraction is None
    # HUB_RATE is the fixture's hub leg: the freight lines are untouched.
    cost = costing.hull_cost(conn, ref, settings, run_id, pid)
    assert freight(cost)["Inbound freight (Jita)"] == pytest.approx(16 * HUB_RATE)
