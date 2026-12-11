"""Index run planning — Phases 2 through 8 of PROJECT.md §7.

Phase 1 (snapshotting ESI assets, jobs, skills, and prices) is the province
of esi.py / market.py; the engine consumes their output as a `Snapshot` so
planning is fully testable without network access.

Phases:
  2. Expand demand per pipeline (bom.expand)
  3. Merge into unified demand across pipelines
  4. Targets (buffer %, composite extra runs) and deficits
  5. Buy vs. build sizing under the max-run-duration window
  6. Slot allocation under contention (scipy MILP on build savings)
  7. Final recommendations and flags (ship batching, reaction saturation,
     capacity_limited, low_stock)
  7.5 Sourcing pass (fill pricing, compressed substitution)
  7.6 Install check (planned jobs vs the stock there to feed them;
      finals by return, intermediates in proportion)
  8. Cost-lot bookkeeping primitives (FIFO vintage costing)
"""

import json
import logging
import math
from dataclasses import dataclass, field, replace
from datetime import datetime

import numpy as np
from scipy.optimize import Bounds, LinearConstraint, linprog, milp
from scipy.sparse import coo_matrix

from . import bom, config, costing, industry, store

log = logging.getLogger(__name__)

# The synthetic hub rung's depth (review 2026-09-05, finding A2): a cached
# Jita QUOTE with no stored ladder stands in for the hub book as one
# rung deep enough to absorb any buy, so a structure-only ladder never
# routes a purchase to C-J6 at a dearer price than the hub quote.
_SYNTHETIC_HUB_DEPTH = 10**15


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------


@dataclass
class Snapshot:
    """Phase 1 output: current world state.

    in_progress counts output of active jobs as stock, preventing duplicate
    recommendations for work already underway. slots_available is the
    user-entered pool total per activity (manufacturing / reaction),
    never net of running jobs (v1.29 revision 6, user ruling R2
    2026-09-28, dropping the 2026-08-20 multi-cycle subtraction): jobs
    already installed drop out through stock instead — their output is
    in_progress. adjusted_prices are CCP adjusted prices for EIV; market
    prices are used where an adjusted price is missing. on_hand is the
    ESI hangar as pulled; plan_index_run adds the hangar compressed
    ore's refined equivalents to it on a copy (ruling R3), never here.
    """

    on_hand: dict[int, int] = field(default_factory=dict)
    in_progress: dict[int, int] = field(default_factory=dict)
    slots_available: dict[int, int] = field(default_factory=dict)
    prices: dict[int, float] = field(default_factory=dict)
    adjusted_prices: dict[int, float] = field(default_factory=dict)
    # v1.9: types whose price is a region-wide fallback quote (raw leaf
    # with no hub-station order) — persisted per item for the Buy list.
    region_wide: set = field(default_factory=set)
    # v1.10: where each price came from (store.BUY_VENUE_*; a type absent
    # here is a hub quote) and, for structure buys, how many units of the
    # structure's sell ladder still beat the hub landed price. `prices`
    # holds the CHOSEN venue's raw price, so every consumer above is
    # venue-agnostic; only the freight leg looks at the venue.
    buy_venue: dict[int, str] = field(default_factory=dict)
    structure_units_cheaper: dict[int, int] = field(default_factory=dict)
    # v1.25: the sell ladders the sourcing pass walks, per venue —
    # {store.BUY_VENUE_*: {type_id: ascending [(price, volume_remain[,
    # min_volume]), ...]}} — for every bought input and compressed
    # candidate (market.sell_ladders; the third element is ESI's
    # minimum fill since the 2026-09-05 review). Empty = single quotes,
    # no fill.
    sell_ladders: dict[str, dict[int, list]] = field(default_factory=dict)
    # Review 2026-09-05 (finding A2, contract C5): the cached Jita hub
    # quote per type — {type_id: price} — kept even where the structure
    # venue won Phase 1 (`prices` then holds the structure price). The
    # sourcing pass turns it into one synthetic unbounded hub rung when
    # no hub LADDER is stored, so the merged walk still compares a
    # structure-only ladder against Jita. Empty = no hub quotes known.
    hub_prices: dict[int, float] = field(default_factory=dict)
    # v1.26: the structure market's quote per type at ITS pricing basis
    # ({type_id: price}, market.cached_structure_quotes) — the synthetic
    # rung a 'min_sell' / 'max_buy' structure basis stands in with.
    structure_prices: dict[int, float] = field(default_factory=dict)
    # v1.27.1: the SELL reference per pipeline final for the install
    # check's ranking ({type_id: price}, ledger.final_quote — the hub
    # quote for sub-capitals, the capital structure's sell quote for
    # capital-class hulls, which Jita never quotes). A final absent here
    # falls back to its own plan-time price.
    sell_quotes: dict[int, float] = field(default_factory=dict)
    # Informational (UI: buying power vs. the shopping list) — planning
    # itself does not budget ISK.
    character_isk: float = 0.0
    corporation_isk: float = 0.0
    # Review 2026-09-28: the fetched_at of the esi_snapshot row this was
    # built from (snapshot_from_state; SQLite 'YYYY-MM-DD HH:MM:SS' UTC),
    # None for a hand-built Snapshot. A plan — a new run or an in-place
    # re-plan (pre-release review 2026-09-30) — dates the run's
    # planned_start — costing's pre-plan cut — at it, not at now: a ▶ Plan
    # from a stored snapshot hours old never saw the purchases made since.
    fetched_at: str | None = None
    # v1.29 revision 7 (user ruling 2026-09-29): per product type, one
    # [start_date, units] pair per manufacturing / reaction job ESI
    # reports — active, paused, ready AND delivered, units = runs ×
    # portion (esi.refresh_state, read back by store.latest_esi_snapshot;
    # start_date is ESI's ISO text, verbatim). plan_index_run counts the
    # units started after its cycle_cut as THIS cycle's wave
    # (_installed_this_cycle). None = not recorded — a hand-built
    # Snapshot, a snapshot saved before the column, or the pre-2026-09-29
    # scalar format, which store normalises to None: nothing counts as
    # installed and the plan sizes the full wave.
    job_starts: dict[int, list] | None = None
    # User ruling 2026-12-11 (▶ Update stock; review 2026-12-11): the
    # build / buy SPLITS the run was decided at — {type_id: (units the
    # market beat the build on, units left to build, units of it already
    # installed this cycle then)} for every row the fill-aware rule
    # split (decided_splits). The saved ladders still hold the cheap
    # rungs the cycle's own purchases have since taken, so _market_split
    # caps the bought share at what the decided build leaves instead of
    # walking them again. Empty = no decided split: every other plan.
    decided_splits: dict[int, tuple[int, int, int]] = field(default_factory=dict)

    def price(self, type_id: int) -> float | None:
        return self.prices.get(type_id)

    def venue(self, type_id: int) -> str:
        return self.buy_venue.get(type_id, store.BUY_VENUE_HUB)

    def adjusted(self, type_id: int) -> float | None:
        return self.adjusted_prices.get(type_id, self.prices.get(type_id))


# ---------------------------------------------------------------------------
# Plan output
# ---------------------------------------------------------------------------


@dataclass
class PlanItem:
    type_id: int
    name: str
    item_class: str
    depth: int
    # The stock the plan NETTED: the ESI hangar plus, on a raw, what the
    # hangar's compressed ore / moon ore / gas reprocesses into at the
    # asserted yields (v1.29 revision 6, user ruling R3 2026-09-28) —
    # on_hand_from_ore_qty is that ore-derived part (0 on every row the
    # credit does not reach, compressed ore rows included), so the
    # hangar-only figure is on_hand_qty − on_hand_from_ore_qty (contract
    # review A12: every identity over on_hand_qty — the deficit dialog,
    # the install-short panel — holds unchanged).
    on_hand_qty: int = 0
    on_hand_from_ore_qty: int = 0
    in_progress_qty: int = 0
    merged_min_qty: int = 0
    # One cycle's consumption AT THE JOBS' OWN ROUNDING (Phase 3.5, user
    # ruling 2026-09-09): merged_min rounds the cycle as one merged job;
    # this propagates it through the jobs Phase 5-7 will install (per-job
    # ceilings, uniform round-up, full reaction windows, whole copies),
    # so a stage stocked to it feeds its consumers' jobs. The target and
    # deficit basis; >= merged_min_qty within one pipeline (it can dip
    # below where pipelines share a consumer: merged_min sums separately
    # rounded runs, this merges first). merged_min stays the BOM figure
    # and the pipeline-share attribution basis.
    cycle_need_qty: int = 0
    # The share of merged_min the pipelines directly requested as output
    # (nonzero only for finals). The remainder of a dual-role final's
    # demand is another pipeline's component draw, which nets against
    # stock like any other stage (ruling 2026-08-27).
    requested_qty: int = 0
    # v1.29 revision 7 (user ruling 2026-09-29; contract amendments 1, 3):
    # the units of this type whose jobs STARTED inside the current buying
    # cycle — Snapshot.job_starts after plan_index_run's cycle_cut,
    # delivered jobs included — stamped on EVERY row before Phase 4.
    # On a pipeline final it is the part of this cycle's wave already
    # installed: the plan sizes only the rest (_final_wave). On any row
    # it keeps the R7 "holds jobs this cycle" predicate true for a
    # consumer whose jobs are all installed (runs_allocated 0), so its
    # suppliers keep their targets — the stages built this cycle are the
    # NEXT wave's stock. A non-final's own deficit keeps netting its
    # in-flight output as before; this is no credit there. Persisted as
    # index_run_item.installed_qty (0 = none this cycle; NULL only on
    # rows planned before the column).
    installed_qty: int = 0
    # Revision 7 fix pass (2026-09-29): a pipeline final's wave as
    # _final_wave counted it — requested_qty, or once part of it is
    # installed the whole blueprint copies it was planned at (amendment
    # 8). Stamped before persisting (index_run_item.wave_qty, beside
    # requested_qty) so the Industry Jobs badge and the deficit dialog
    # read the engine's own figure. None on every non-final row.
    wave_qty: int | None = None
    target_stock_qty: int = 0
    deficit_qty: int = 0
    recommended_action: str | None = None  # buy / build / both
    blueprint_id: int | None = None
    activity_id: int | None = None
    time_per_run: float | None = None
    portion_size: int = 0
    max_runs_per_job: int = 0
    total_runs_needed: int = 0
    jobs_needed_unconstrained: int = 0
    jobs_allocated: int = 0
    runs_allocated: int = 0
    recommended_build_qty: int = 0
    recommended_buy_qty: int = 0
    build_savings_per_unit: float | None = None
    # The vertically-integrated chain cost per unit behind that savings
    # figure (2026-08-23: persisted, so the UI never reverse-engineers it
    # from price − savings — savings is against the LANDED buy price).
    unit_chain_cost: float | None = None
    # Raw leaves in the savings chain with no price on record (they cost 0
    # in the figure, understating chain cost) — surfaced as a UI badge.
    savings_unpriced_inputs: int = 0
    capacity_limited: bool = False
    # v1.26 fill-aware build-vs-buy: units of a buildable item the
    # market beat the build cost on (bought; the rest is built) and the
    # units dearer rungs could still supply — the only purchase
    # fallback a capacity shortfall may take (None: no ladder known,
    # the single-quote rule stands).
    market_buy_qty: int = 0
    market_fallback_qty: int | None = None
    low_stock: bool = False
    price_snapshot: float | None = None
    # v1.9: price_snapshot came from a region-wide fallback quote
    price_region_wide: bool = False
    # v1.10: the venue price_snapshot came from (store.BUY_VENUE_*; None
    # when unpriced) and, for structure buys, the units of the structure's
    # sell ladder that still beat the hub landed price — the run page shows
    # the rest as a Jita share when recommended_buy_qty exceeds it (v1.26.1).
    buy_venue: str | None = None
    structure_units_cheaper: int | None = None
    # Hypothetical install fee per product unit at this run's cost indices
    # and adjusted prices — snapshotted for every buildable even when no
    # jobs are planned, so lag-based costing can price any stage from the
    # run it would have been installed at (v1.5).
    unit_install_fee: float | None = None
    pipeline_share: dict[int, int] = field(default_factory=dict)
    # The item's max depth within each attributable pipeline's OWN chain —
    # the depth lag costing prices from (the merged `depth` above is the
    # cross-pipeline max, display-only since 2026-08-20).
    pipeline_depth: dict[int, int] = field(default_factory=dict)
    # Runs on the final product's BPC (min across pipelines that set it);
    # None = uncapped.
    bpc_runs_limit: int | None = None
    # Alchemy (v1.4). On an unrefined-formula row: the composite the route
    # feeds (also marks the row as an alchemy job). On a composite row: the
    # unit-cost comparison, the composite units expected from this cycle's
    # allocated alchemy jobs, and the units credited from unrefined items
    # already on hand / in flight (they count as in-progress stock).
    alchemy_for_type_id: int | None = None
    direct_unit_cost: float | None = None
    alchemy_unit_cost: float | None = None
    alchemy_output_qty: int = 0
    alchemy_credit_qty: int = 0
    # Alchemy for profit (schema 14). On an unrefined-formula row: how
    # many of its jobs were added FOR SALE after the savings moves (their
    # output is never credited to a deficit or a purchase), the net Jita
    # proceeds per composite unit they were judged against and the
    # route's cost per composite unit as the profit pass priced it — the
    # composite need not be a plan row at all.
    alchemy_profit_jobs: int = 0
    alchemy_sale_net_unit: float | None = None
    alchemy_route_unit_cost: float | None = None
    # User rulings 2026-10-31: on a composite row, the units of its stock
    # a live for-sale hold hid from this plan (the sale pile is not chain
    # stock) — the formula's unrefined pool first (on hand + in flight
    # at the Settings yield; only the credited part comes off In jobs),
    # then the hangar — and the part of that figure that came out of the credit (the
    # Stockpile tab annotates each cell). None where no hold applied.
    held_for_sale_qty: int | None = None
    held_from_credit_qty: int | None = None
    # Transient (never persisted): the re-stamp priced an input of this
    # for-sale row at a fill — holds.write_plan_holds keeps a stored cost
    # across a plan that bought nothing of the route (ruling (f)).
    alchemy_cost_from_fills: bool = False
    # Transient (never persisted; user ruling 2026-12-11): the units the
    # fill-aware rule left to BUILD when it split this row — the cycle
    # quantity less the units the market beat, before the jobs' own
    # rounding. decided_splits records it; None on a row not split.
    split_build_units: int | None = None
    # Compressed sourcing (v1.25). On a compressed buy row (a synthetic
    # raw the pass injects): what the purchase is FOR — ((material_id,
    # units out at the yield, units used to cover demand), …) — plus the
    # ladder depth the fill walked (units on the chosen venue's ladder,
    # orders taken). On a covered raw row: the units of this cycle's
    # purchase the compressed buys cover (recommended_buy_qty is the direct
    # remainder) and the blended LANDED per-unit cost the realized costing
    # prices the raw at.
    compressed_outputs: tuple = ()
    compressed_ladder_units: int | None = None
    # Ruling R6 (2026-09-05): the whole-batch quantity the LP wanted
    # BEFORE the venue's ladder shrank the buy. Equal to the buy since the
    # v1.26.1 re-solve unless the pass cap was hit; the compressed tooltip
    # states the figure when it exceeds recommended_buy_qty.
    compressed_wanted_qty: int | None = None
    compressed_fill_orders: int | None = None
    compressed_covered_qty: int = 0
    effective_unit_cost: float | None = None
    # Fill pricing (v1.25, 2026-09-05): the direct buy walked across the
    # Jita and structure ladders — per-venue units, average raw fill
    # price and orders taken; units no stored ladder held (priced at the
    # last rung walked) and that price. Those unfilled units ride the
    # hub quantity only when Jita's stored ladder was truncated (its
    # book goes on); otherwise they are UNSOURCED — in no venue quantity
    # and no Multibuy block, still inside recommended_buy_qty and the
    # price_snapshot blend (ruling R5, 2026-09-05). hub_buy_qty None =
    # not fill-priced (no ladder anywhere).
    hub_buy_qty: int | None = None
    hub_fill_price: float | None = None
    hub_fill_orders: int | None = None
    structure_buy_qty: int | None = None
    structure_fill_price: float | None = None
    structure_fill_orders: int | None = None
    unfilled_qty: int = 0
    unfilled_price: float | None = None
    # Buy tab (v1.29): what the realized costing needs to re-blend a
    # covered raw once the user records what the ore (or the raw itself)
    # actually cost. On a compressed ore row: the share of this pick's
    # landed cost each covered raw carries ({raw_type_id: share}, JSON at
    # rest), that landed cost, and its reprocessing-tax term — a function
    # of the OUTPUTS, not of the ore price, so a re-priced ore keeps the
    # tax standing (0.0 on a gas row: decompressing is untaxed). The
    # shares are the ones the pass actually used — they sum to 1.0
    # whenever the displaced value was positive and are all 0.0 when it
    # was not (contract review A5, 2026-09-23); never normalised after
    # the fact. On a covered raw row: the landed ISK of its direct
    # remainder at plan time, so
    # `effective_unit_cost * demand == direct_landed_isk +
    # Σ_c compressed_landed_isk_c * compressed_alloc_c[raw]`.
    compressed_alloc: dict[int, float] | None = None
    compressed_landed_isk: float | None = None
    compressed_tax_isk: float | None = None
    direct_landed_isk: float | None = None
    # Install check (v1.27.1, Phase 7.6): can this cycle's planned jobs
    # actually be installed from stock? On a row holding jobs: the runs
    # (and the jobs they occupy) that stock on hand, in-flight output and
    # this cycle's purchases can feed — the plan's own build output is
    # NOT available (it delivers next cycle; that lag is the pipeline);
    # the material that bound the figure (None when every planned run
    # installs); and, on a pipeline final, its install priority (1 =
    # highest return — finals take scarce stock in that order). On a
    # consumed row: the planned jobs' total draw and the units it
    # exceeds availability by. None = not a consumer / not consumed.
    install_runs: int | None = None
    install_jobs: int | None = None
    # Runs per installed job: uniform for an intermediate (install_jobs ×
    # install_per_job == install_runs — the per-job count rounded up the
    # way Phase 7 sizes it, user ruling 2026-09-09), the plan's own count
    # for an exact-quantity ship or a saturating reaction, whose last
    # job takes the remainder.
    install_per_job: int | None = None
    install_limited_by: int | None = None
    install_priority: int | None = None
    # The return on cost that ranked a final (final_return; None =
    # unpriced, ranked last) — persisted so the page restates exactly
    # what the order was built on.
    install_return: float | None = None
    install_draw_qty: int | None = None
    install_short_qty: int | None = None
    # v1.27.1 (user ruling 2026-09-11): of `alchemy_output_qty`, the
    # units produced to replace the MARKET-BEATEN share (`market_buy_qty`)
    # rather than to cover a build shortfall. Phase 7 credits each against
    # its own figure, so neither is counted twice. Not persisted.
    alchemy_buy_qty: int = 0
    # v1.27.1 stock-aware backfill (Phase 6): jobs this item received
    # from slots whose allocated jobs cannot start this cycle. Not
    # persisted; the plan-time figure the tests read.
    backfilled_jobs: int = 0

    @property
    def buildable(self) -> bool:
        return self.blueprint_id is not None


@dataclass
class Plan:
    index_run_id: int | None
    run_number: int
    items: dict[int, PlanItem]
    # v1.22: per-pipeline invention VINTAGE computed by _invention_pass
    # (pipeline_id -> the index_run_invention row as a dict) — the carrier
    # to the persist step; empty when no active pipeline's invention
    # choice resolves.
    invention: dict[int, dict] = field(default_factory=dict)
    # v1.25: landed ISK the compressed pass saved against buying every
    # covered raw direct (None when the pass changed nothing).
    compressed_saving_isk: float | None = None
    # User ruling 2026-12-11 (the Re-Plan @ Today's $$$ pop-up): what one
    # for-sale job of each alchemy route is worth at THIS plan's prices —
    # {unrefined type: {'composite_type_id', 'net_unit', 'route_unit',
    # 'out_per_job', 'profit_per_job'}} for every route the profit tail
    # could price, profitable or not (the last alchemy pass's figures).
    # Transient: never persisted. Empty when the tail did not run.
    alchemy_sale_candidates: dict[int, dict] = field(default_factory=dict)

    def by_action(self, action: str) -> list[PlanItem]:
        return sorted(
            (i for i in self.items.values() if i.recommended_action == action),
            key=lambda i: i.depth,
        )


# ---------------------------------------------------------------------------
# Phases 2-3: expand and merge
# ---------------------------------------------------------------------------


def _blacklist_checker(conn, ref):
    """type_id -> True when the production blacklist says buy, don't build."""
    keys = store.blacklist_categories(conn)
    groups: set[int] = set()
    for key, _label, group_ids in config.BLACKLIST_CATEGORIES:
        if key in keys:
            groups |= group_ids
    t1_hulls = "t1_hulls" in keys
    items = store.blacklist_items(conn)
    if not groups and not t1_hulls and not items:
        return None

    def check(type_id: int) -> bool:
        if type_id in items:
            return True
        info = ref.type_info(type_id)
        if info.group_id in groups:
            return True
        if t1_hulls and info.category_id == config.CATEGORY_SHIP:
            tech = ref.attribute_by_name(type_id, config.ATTR_TECH_LEVEL, 1.0)
            return tech < 2.0
        return False

    return check


def _expand_and_merge(conn, ref, output_qty=None) -> dict[int, PlanItem]:
    """bom.expand each active pipeline, merge into unified demand, and record
    each pipeline's attributable share per item. output_qty (pipeline_id ->
    qty) overrides a pipeline's expansion quantity — the steady-state path's
    built-scale expansion; the real /run path never passes it."""
    class_settings = store.get_class_settings(conn)
    me_te = store.me_te_resolver(conn)
    blacklist = _blacklist_checker(conn, ref)
    pipelines = store.active_pipelines(conn)
    # The blacklist's finals exemption must span ALL active pipelines, not
    # just the one being expanded: the merge sets blueprint_id only when a
    # PlanItem is first created, so a pipeline expanded earlier that
    # consumes another pipeline's final as a blacklisted intermediate would
    # otherwise strip that final's buildability (order-dependent).
    if blacklist is not None:
        finals = {p["final_product_type_id"] for p in pipelines}
        category_check = blacklist
        blacklist = lambda t: t not in finals and category_check(t)
    merged: dict[int, PlanItem] = {}
    for pipeline in pipelines:
        quantity = pipeline["output_qty_per_run"]
        if output_qty is not None:
            quantity = output_qty.get(pipeline["pipeline_id"], quantity)
        items = bom.expand(
            ref,
            pipeline["final_product_type_id"],
            quantity,
            build_settings=class_settings,
            me_te=me_te,
            blacklist=blacklist,
        )
        for type_id, item in items.items():
            plan_item = merged.get(type_id)
            if plan_item is None:
                plan_item = merged[type_id] = PlanItem(
                    type_id=type_id,
                    name=item.name,
                    item_class=item.item_class,
                    depth=item.depth,
                    blueprint_id=item.blueprint_id,
                    activity_id=item.activity_id,
                    portion_size=item.portion_size,
                )
            plan_item.merged_min_qty += item.quantity
            plan_item.depth = max(plan_item.depth, item.depth)
            plan_item.pipeline_share[pipeline["pipeline_id"]] = (
                plan_item.pipeline_share.get(pipeline["pipeline_id"], 0)
                + item.quantity
            )
            plan_item.pipeline_depth[pipeline["pipeline_id"]] = item.depth
            if type_id == pipeline["final_product_type_id"]:
                # The (possibly steady-state-overridden) requested output —
                # the cycle's WAVE of this final: the share of its demand
                # that ignores stock (less what this cycle already
                # installed, revision 7 — _final_wave) when the final is
                # also consumed as another pipeline's intermediate. The
                # cycle-need seed keeps it whole.
                plan_item.requested_qty += quantity
                if pipeline["runs_per_bpc"]:
                    plan_item.bpc_runs_limit = (
                        pipeline["runs_per_bpc"]
                        if plan_item.bpc_runs_limit is None
                        else min(
                            plan_item.bpc_runs_limit, pipeline["runs_per_bpc"]
                        )
                    )
    return merged


# ---------------------------------------------------------------------------
# Phase 4: targets and deficits
# ---------------------------------------------------------------------------


def _apply_targets(
    conn,
    ref,
    merged: dict[int, PlanItem],
    snapshot: Snapshot,
    alchemy: bool = True,
    holds: dict | None = None,
):
    """... `holds`: {composite type_id: holds.Bite} — what the live
    for-sale holds hide of each composite (holds.bites), None when the
    caller plans with alchemy off (steady state)."""
    settings = store.get_settings(conn)
    class_settings = store.get_class_settings(conn)
    buffer_mult = 1.0 + settings.stockpile_buffer
    # Final ship counts are exact — the buffer protects the feeder stages,
    # not the finished output.
    final_products = {
        p["final_product_type_id"] for p in store.active_pipelines(conn)
    }

    # Targets and deficits are sized on cycle_need_qty — one cycle's
    # consumption at the jobs' own rounding (Phase 3.5) — not on the
    # merged BOM figure (user ruling 2026-09-09).
    for item in merged.values():
        if item.type_id in final_products:
            item.target_stock_qty = item.cycle_need_qty
        else:
            # round-before-ceil kills binary-float noise (100 * 1.1 ==
            # 110.00000000000001 would otherwise ceil to 111), mirroring
            # industry.required_quantity's guard.
            item.target_stock_qty = math.ceil(
                round(item.cycle_need_qty * buffer_mult, 9)
            )

    # Composite reaction inputs get extra runs' worth of material on top.
    for material_id, extra in _composite_extra_targets(
        ref, settings, class_settings, merged
    ).items():
        merged[material_id].target_stock_qty += extra

    for item in merged.values():
        item.on_hand_qty = snapshot.on_hand.get(item.type_id, 0)
        item.in_progress_qty = snapshot.in_progress.get(item.type_id, 0)
        _stamp_price(item, snapshot)

    # Unrefined items on hand or in flight count as their reprocess outputs
    # (composite AND recovered inputs) at the asserted yield — as
    # in-progress, not on-hand, because a manual reprocess still stands
    # between them and usable stock. Once the user actually reprocesses,
    # the next ESI snapshot replaces the credit with real items. Skipped
    # entirely when the caller plans with alchemy off (steady state), so
    # a stocked unrefined item can never fake credits there.
    if alchemy:
        _apply_unrefined_credits(conn, ref, merged, snapshot)

    # User rulings 2026-10-31 (rebuilt after the review of the same day):
    # a live for-sale hold's remaining units are the sale pile, not chain
    # stock. holds.bites gives, per composite, the live holds' remaining
    # less the units already listed on the market or sitting in
    # outstanding contracts — those have left ESI assets. The pile cannot
    # be told from the chain's own units, so the hide comes first out of
    # the formula's unrefined pool (on hand + in flight at the Settings
    # yield — the credit's own conversion; only the CREDITED part reduces
    # the row, so with alchemy off the unrefined pile bites nothing that
    # is counted), then out of the hangar. The remaining is anchored to
    # the jobs ESI shows installed (holds.py): an open run's hold hides
    # nothing before its jobs exist, and nothing this plan computes
    # changes what is hidden. Never the recovered goo, which does go to
    # the chain; never more than is there. Every later reader (the
    # deficit below, the feedback loop, availability, the install check)
    # sees the row figures, so this is the one place.
    if holds:
        pool_yield = (
            settings.alchemy_reprocess_yield
            if settings.alchemy_reprocess_yield > 0 else 0.55
        )
        for composite_id, bite in holds.items():
            item = merged.get(composite_id)
            if item is None or bite.hide <= 0:
                continue
            # _floor: the yield is a short decimal whose product lands an
            # ulp below an exact integer (100 x 36 x 0.5225 = 1880.99...),
            # one unit short — every conversion of unrefined units uses
            # the same guard (review 2026-12-05).
            pool = _floor(
                (
                    snapshot.on_hand.get(bite.unrefined_type_id, 0)
                    + snapshot.in_progress.get(bite.unrefined_type_id, 0)
                )
                * bite.composite_qty * pool_yield
            )
            from_pool = min(bite.hide, max(0, pool))
            from_credit = min(from_pool, item.alchemy_credit_qty)
            from_hangar = min(bite.hide - from_pool, item.on_hand_qty)
            if from_hangar + from_credit <= 0:
                continue
            item.on_hand_qty -= from_hangar
            item.in_progress_qty -= from_credit
            item.alchemy_credit_qty -= from_credit
            item.held_for_sale_qty = from_hangar + from_credit
            item.held_from_credit_qty = from_credit

    for item in merged.values():
        if item.type_id in final_products:
            # Final ships build this cycle's WAVE — the requested
            # quantity — whatever stock or in-flight jobs hold: the line
            # advances every cycle. Stock and jobs from EARLIER cycles
            # are the previous wave, bound for sale; the final jobs
            # started inside the current buying cycle ARE this wave
            # (user ruling 2026-09-29, revision 7), so the plan sizes
            # only the part not yet installed — the open run is
            # re-planned by ▶ Re-plan, before and after the
            # installs. A final consumed as ANOTHER pipeline's
            # intermediate nets that component share against stock like
            # any other stage (ruling 2026-08-27) — against the FREE
            # stock, net of the wave's own installed units, which
            # in-flight output already holds (contract amendment 2).
            # Single-role finals have no component share.
            component_share = item.cycle_need_qty - item.requested_qty
            _credit, wave_left, free_stock = _final_wave(ref, item)
            item.deficit_qty = wave_left + max(0, component_share - free_stock)
        else:
            # A stage must END the cycle back at target, so the deficit
            # includes what this cycle's downstream jobs will consume
            # (merged_min = one cycle's consumption). Steady state: stock
            # at target -> build exactly one cycle's worth every cycle.
            # Without this term, a fully-stocked stage plans zero jobs,
            # gets drained by this cycle's consumers, and the whole line
            # oscillates full/empty one cycle out of phase.
            item.deficit_qty = max(
                0,
                item.target_stock_qty
                + item.cycle_need_qty
                - item.on_hand_qty
                - item.in_progress_qty,
            )


def _composite_extra_targets(
    ref, settings, class_settings, merged: dict[int, PlanItem],
    consumers_with_jobs_only: bool = False,
) -> dict[int, int]:
    """The composite-reaction extra-runs adder per input material
    ({material_id: units}): each composite reaction in the plan puts
    `composite_reaction_extra_runs` runs' worth of its inputs on top of
    their targets. Phase 4 applies it for every composite (the BOM
    demand); the feedback loop (review 2026-09-05, finding A3) only for
    composites that actually HOLD jobs this cycle, so an input whose
    consumers all flipped to buy carries no adder either. A composite
    holds jobs when it has runs left to plan OR jobs already started
    this cycle (installed_qty > 0 — revision 7, contract amendment 3:
    a fully installed composite plans 0 runs yet consumes)."""
    extra_runs = settings.composite_reaction_extra_runs
    extra: dict[int, int] = {}
    if extra_runs <= 0:
        return extra
    for item in merged.values():
        if (
            item.activity_id != config.ACTIVITY_REACTION
            or ref.type_info(item.type_id).group_id
            not in config.COMPOSITE_REACTION_GROUPS
        ):
            continue
        # A composite whose jobs this cycle are all installed holds 0
        # runs but still consumes (revision 7, contract amendment 3).
        if (
            consumers_with_jobs_only
            and item.runs_allocated <= 0
            and item.installed_qty <= 0
        ):
            continue
        # A row whose jobs are all FOR SALE (alchemy for profit) is not a
        # chain composite reaction — its output is sold — so its fuel
        # block gets no stockpile adder; a mixed row keeps the adder for
        # its savings jobs (review 2026-10-31, #89).
        if (
            item.alchemy_for_type_id is not None
            and item.alchemy_profit_jobs >= item.jobs_allocated > 0
        ):
            continue
        mat_mult = industry.build_multiplier(
            ref,
            class_settings.get(item.item_class, industry.NPC_STATION),
            item.activity_id,
            "material",
        )
        for material_id, base_qty in ref.materials(
            item.blueprint_id, item.activity_id
        ):
            if material_id in merged:
                extra[material_id] = extra.get(
                    material_id, 0
                ) + industry.required_quantity(
                    extra_runs, base_qty, 0, mat_mult
                )
    return extra


def _steady_packing(
    ref, item: PlanItem, runs: int, max_runs: int, finals
) -> list[tuple[int, int]]:
    """[(jobs, runs each)] — how Phases 5-7 pack `runs` runs of an item
    into jobs at its window: an exact-quantity ship (a final; capitals,
    freighters, JFs anywhere) as Phase 7's divmod split (the last jobs
    short), a saturating reaction as full windows per job, everything
    else as uniform jobs with the per-job count rounded up (the slight
    overbuild nets off next cycle). The cycle-need pass draws each
    material through this packing so the target matches the installs."""
    if runs <= 0:
        return []
    jobs = math.ceil(runs / max_runs)
    info = ref.type_info(item.type_id)
    saturating = (
        item.activity_id == config.ACTIVITY_REACTION
        and info.group_id not in config.NON_SATURATING_REACTION_GROUPS
    )
    exact_total = item.type_id in finals or (
        info.category_id == config.CATEGORY_SHIP
        and info.group_id in config.EXACT_QTY_SHIP_GROUPS
    )
    if saturating:
        return [(jobs, max_runs)]
    if exact_total:
        base, extra = divmod(runs, jobs)
        return [
            (count, each)
            for count, each in ((jobs - extra, base), (extra, base + 1))
            if count > 0 and each > 0
        ]
    return [(jobs, math.ceil(runs / jobs))]


def _cycle_need(conn, ref, merged: dict[int, PlanItem]) -> dict[int, dict[int, int]]:
    """Phase 3.5 (user ruling 2026-09-09): one cycle's consumption of
    every item AT THE JOBS' OWN ROUNDING — stamped as cycle_need_qty, the
    target and deficit basis — plus each consumer's share of it
    ({material_id: {consumer_id: units}}), the proration basis the
    feedback loop uses (a self-consuming blueprint is not its own
    consumer).

    bom.expand's merged_min rounds an item's cycle as ONE job (ceil once
    per item). The jobs Phase 7 installs round PER JOB — six one-run
    Thanatos jobs each round their capital engines up, a saturating
    reaction runs a full window per job, an intermediate rounds its runs
    up to uniform jobs, a sub-capital final builds whole copies — so a
    stage stocked to the merged figure started every cycle a few percent
    short of what its consumers' jobs draw (the 11-run simulation of
    2026-09-09: a 1-3 % shortfall alternating every other cycle on the
    capital components and the fullerene reactions). This pass walks the
    merged chain top-down in depth order (every consumer sits shallower
    than its material, so each item's cycle is complete before it is
    packed), starting from the finals' requested output, and propagates
    each item's cycle quantity through the packing Phases 5-7 will give
    it: whole runs by _runs_for_units, jobs at its window
    (_job_windower), then _steady_packing. Within one pipeline
    cycle_need_qty >= merged_min_qty (a sum of per-job ceilings is never
    below the one ceiling); across pipelines that share a consumer it can
    be LOWER, since merged_min sums each pipeline's separately-rounded
    runs while this pass merges the demand before rounding (review
    2026-09-09). A line stocked at target installs every planned job —
    what the install check verifies — given slots for every stage: a
    stage denied slots leaves its inputs' targets prorated down (ruling
    R7), so the re-plan that grants them slots finds those inputs short."""
    window = _job_windower(conn, ref)
    class_settings = store.get_class_settings(conn)
    me_te = store.me_te_resolver(conn)
    finals = {
        p["final_product_type_id"] for p in store.active_pipelines(conn)
    }
    need: dict[int, int] = {t: 0 for t in merged}
    # The FULL wave, never the part left after this cycle's installs
    # (revision 7, contract amendment 1): cycle_need_qty is every stage's
    # stockpile target, the R7 proration basis, costing.purchase_basis
    # and hull_cost's attribution whole — seeding it with the remainder
    # would shrink them all as the wave installs.
    for item in merged.values():
        need[item.type_id] += item.requested_qty
    shares: dict[int, dict[int, int]] = {}
    for item in sorted(merged.values(), key=lambda i: (i.depth, i.type_id)):
        qty = need[item.type_id]
        item.cycle_need_qty = qty
        if not item.buildable or qty <= 0:
            continue
        runs = _runs_for_units(ref, item, qty)
        _time_per_run, max_runs = window(item)
        me, _te = me_te(item.blueprint_id, item.activity_id)
        mat_mult = industry.build_multiplier(
            ref,
            class_settings.get(item.item_class, industry.NPC_STATION),
            item.activity_id,
            "material",
            group_id=ref.type_info(item.type_id).group_id,
        )
        packing = _steady_packing(ref, item, runs, max_runs, finals)
        for material_id, base_qty in ref.materials(
            item.blueprint_id, item.activity_id
        ):
            if material_id not in need:
                continue  # every expanded material is in the plan
            units = sum(
                jobs * industry.required_quantity(each, base_qty, me, mat_mult)
                for jobs, each in packing
            )
            need[material_id] += units
            if material_id != item.type_id:
                shares.setdefault(material_id, {})[item.type_id] = units
        # A self-consuming blueprint counts its own draw once (bom.expand
        # does the same) without re-packing.
        item.cycle_need_qty = need[item.type_id]
    return shares


def _steady_shares(conn, ref, merged: dict[int, PlanItem]) -> dict[int, dict[int, int]]:
    """Each buildable consumer's ONE-CYCLE requirement of every material
    it consumes — {material_id: {consumer_id: units}} — at the jobs' own
    rounding (the cycle-need pass; it re-stamps cycle_need_qty, which is
    idempotent). The feedback loop prorates a stage's stockpile target
    by the share of this that comes from consumers holding jobs this
    cycle (review 2026-09-05, finding A3 / ruling R7)."""
    return _cycle_need(conn, ref, merged)


def _apply_unrefined_credits(conn, ref, merged: dict[int, PlanItem], snapshot):
    settings = store.get_settings(conn)
    if not settings.alchemy_enabled or settings.alchemy_reprocess_yield <= 0:
        return
    yield_ = settings.alchemy_reprocess_yield
    for route in ref.alchemy_routes().values():
        unrefined_qty = snapshot.on_hand.get(
            route.unrefined_id, 0
        ) + snapshot.in_progress.get(route.unrefined_id, 0)
        if unrefined_qty <= 0:
            continue
        outputs = ((route.composite_id, route.composite_qty), *route.recovered)
        for type_id, base_qty in outputs:
            item = merged.get(type_id)
            if item is None:
                continue
            # _floor, not math.floor (review 2026-12-05): see the hold's pool.
            credit = _floor(unrefined_qty * base_qty * yield_)
            if credit > 0:
                item.in_progress_qty += credit
                item.alchemy_credit_qty += credit


# ---------------------------------------------------------------------------
# Phase 5: buy vs. build sizing
# ---------------------------------------------------------------------------


def _game_job_run_cap(time_per_run: float) -> int:
    """In-game per-job run ceiling, one rule for both activities
    (user-verified 2026-08-21): runs keep being added while the job's total
    MODIFIED time is under 30 days, so the last run may overhang —
    ceil(30d / tpr) — and a single run longer than 30 days installs as
    1 run. The SDE's maxProductionLimit never applies: for manufacturing
    it is a copy-runs concept, and for reactions the client accepts more
    runs than the formula's figure (user-verified 2026-09-05, ruling R2 —
    the earlier "additional ceiling where lower" arm was WRONG and is
    gone). _ceil, not math.ceil: 30d / tpr lands an ulp above an exact
    integer for many run times (review 2026-09-05, finding A5)."""
    return max(1, _ceil(config.MAX_JOB_SECONDS / time_per_run))


def _skill_levels(settings) -> industry.SkillLevels:
    # v1.22: the mapping lives on Settings so costing's invention math can
    # reuse it without importing the engine.
    return settings.skill_levels()


def _whole_copy_batch(ref, item: PlanItem) -> bool:
    """Does the item build in whole blueprint copies — a sub-capital ship
    with runs-per-BPC above 1 (_runs_for_units' batch rule)?"""
    info = ref.type_info(item.type_id)
    return bool(
        info.category_id == config.CATEGORY_SHIP
        and info.group_id not in config.EXACT_QTY_SHIP_GROUPS
        and item.bpc_runs_limit
        and item.bpc_runs_limit > 1
    )


def _runs_for_units(
    ref, item: PlanItem, units: int, whole_copies: bool = True
) -> int:
    """Whole runs for `units` of an item. Sub-capital ships build whole
    blueprint copies: when runs-per-BPC is set (pasted, or materialised
    from the invention choice) it is the batch unit — never a partial
    BPC; capacity gets the final word in Phase 7. With no runs-per-BPC
    the final builds its exact quantity (the global ship batch multiple
    was removed 2026-09-05: every invention pipeline overrode it, and a
    BPO-built hull has no copy to fill). Capitals, freighters, and jump
    freighters are exempt — they build in exact quantities.

    Review 2026-09-05 (finding A8, coordinator ruling): the whole-copy
    rounding stands whatever the window. In game a copy keeps its unused
    runs, so parallel jobs on separate copies leave reusable runs for
    the next cycle rather than wasting copies; the runs per job stay
    capped by the window, the 30-day rule and the copy itself (a job
    never installs more runs than its copy holds). The T3 whole-copies
    contract (a 20-run Intact-relic hull builds in whole 20-hull batches)
    depends on this. v1.26: the fill-aware build-vs-buy split re-sizes
    the built part through the same rule.

    whole_copies=False (revision 7, contract amendment 8) sizes exact
    runs: the rest of a final's wave once part of it is installed this
    cycle. That wave was already counted in whole copies (_final_wave),
    and the copy in use keeps its unused runs (the A8 premise), so
    rounding the remainder up to another whole copy would overbuild."""
    runs = math.ceil(max(0, units) / item.portion_size)
    if whole_copies and _whole_copy_batch(ref, item):
        multiple = item.bpc_runs_limit
        runs = math.ceil(runs / multiple) * multiple
    return runs


def _wave_units(ref, item: PlanItem) -> int:
    """A pipeline final's wave this cycle (revision 7, contract amendment
    8): the requested quantity, or — once part of it is installed
    (installed_qty > 0) and it builds in whole copies — the whole-copy
    units it was planned at, _runs_for_units(requested) × portion. The
    one figure _final_wave sizes by and plan_index_run persists as
    wave_qty for the Industry Jobs badge and the deficit dialog."""
    wave = item.requested_qty
    if item.installed_qty > 0 and _whole_copy_batch(ref, item):
        wave = _runs_for_units(ref, item, wave) * item.portion_size
    return wave


def _final_wave(ref, item: PlanItem) -> tuple[int, int, int]:
    """(wave_credit, wave_left, free_stock) of a pipeline final (v1.29
    revision 7, user ruling 2026-09-29; contract amendments 1, 2 and 8)
    — the ONE rule Phase 4 and the feedback loop's final branch both
    size by:

        wave_credit = min(wave, installed_qty)
        wave_left   = wave − wave_credit
        free_stock  = max(0, on_hand + in_progress − wave_credit)
        deficit     = wave_left + max(0, component share (Phase 4) or
                      realized draw (the loop) − free_stock)

    `wave` is the requested quantity; once part of it is installed
    (installed_qty > 0) a whole-copy final counts it in the whole-copy
    units it was planned at — _runs_for_units(requested) × portion — so
    8 requested on 10-run copies is a wave of 10 and 5 installed leave
    5, not 8 − 5 = 3 re-rounded to a fresh copy (_size_jobs then sizes
    that remainder in exact runs). With nothing installed the wave is the
    request itself, the pre-revision-7 figure, whose job sizing rounds
    it to whole copies as it always did.

    free_stock nets the wave's installed units out of the stock a
    dual-role final's component share draws on: in-flight output
    already holds them (and, delivered, the hangar), so netting the
    share against on_hand + in_progress too would credit them twice
    (amendment 2 — requested 8, another pipeline drawing 4, 8 installed:
    the share still builds 4). A wave delivered AND sold since is still
    netted out, so the share errs toward building. Single-role finals
    have no component share; for them free_stock only matters to the
    low-stock projection, whose stock term is wave_credit + free_stock
    (a wave installed and delivered, or sold, still counts as made)."""
    wave = _wave_units(ref, item)
    credit = min(wave, max(0, item.installed_qty))
    free_stock = max(0, item.on_hand_qty + item.in_progress_qty - credit)
    return credit, wave - credit, free_stock


def _job_windower(conn, ref):
    """window(item) -> (time_per_run, max_runs_per_job) for a buildable
    item: the modified time of one run (ME/TE, facility and skills) and
    how many runs one job may hold. One job per slot for the full cycle;
    jobs are installed simultaneously and never restarted mid-cycle, so
    the window (`max_run_duration_hours`) caps the runs per job; jobs
    longer than the window span multiple cycles (their output counts as
    in-progress stock; the slot pools stay the configured pools — a job
    still running is not netted from them, the alchemy profit tail's
    capacity alone excepted, ruling (a) 2026-10-31). A job can never
    exceed the runs on its blueprint copy, and both activities share the
    in-game 30-day per-job
    run cap (the reaction formula's maxProductionLimit no longer caps
    anything — ruling R2, 2026-09-05). _floor, not math.floor: window /
    time_per_run lands an ulp BELOW an exact integer for many run times
    and dropped a whole run per job (review 2026-09-05, finding A5).
    Shared by _size_jobs (Phase 5) and the cycle-need pass (Phase 3.5),
    so both pack an item's cycle into the same jobs."""
    settings = store.get_settings(conn)
    class_settings = store.get_class_settings(conn)
    me_te = store.me_te_resolver(conn)
    skills = _skill_levels(settings)
    window_seconds = settings.max_run_duration_hours * 3600.0

    def window(item: PlanItem) -> tuple[float, int]:
        setting = class_settings.get(item.item_class, industry.NPC_STATION)
        _me, te = me_te(item.blueprint_id, item.activity_id)
        time_mult = industry.build_multiplier(
            ref,
            setting,
            item.activity_id,
            "time",
            group_id=ref.type_info(item.type_id).group_id,
        )
        blueprint = ref.blueprint_for_product(item.type_id)
        time_per_run = industry.job_time_seconds(
            blueprint.base_time, 1, te, time_mult
        ) * industry.skill_time_multiplier(
            ref, item.blueprint_id, item.activity_id, skills
        )
        if time_per_run <= 0:
            raise ValueError(
                f"non-positive job time for {item.name}: check skill "
                "levels, TE, and structure/rig settings"
            )
        game_cap = _game_job_run_cap(time_per_run)
        max_runs = min(
            max(1, _floor(window_seconds / time_per_run)), game_cap
        )
        if item.bpc_runs_limit is not None:
            max_runs = min(max_runs, item.bpc_runs_limit)
        return time_per_run, max_runs

    return window


def _size_jobs(conn, ref, merged: dict[int, PlanItem]):
    window = _job_windower(conn, ref)

    for item in merged.values():
        if item.deficit_qty <= 0:
            continue
        if not item.buildable:
            # Raw inputs are bought just-in-time in Phase 7, sized to the
            # consumption of the jobs actually allocated — not to a
            # stockpile target.
            continue

        item.time_per_run, item.max_runs_per_job = window(item)
        # A final with part of its wave installed this cycle sizes the
        # rest in exact runs: _final_wave already counted the wave in
        # whole copies (revision 7, contract amendment 8). Only finals
        # carry a requested share.
        remainder = item.requested_qty > 0 and item.installed_qty > 0
        item.total_runs_needed = _runs_for_units(
            ref, item, item.deficit_qty, whole_copies=not remainder
        )
        item.jobs_needed_unconstrained = math.ceil(
            item.total_runs_needed / item.max_runs_per_job
        )
        item.recommended_action = "build"


# ---------------------------------------------------------------------------
# Phase 6: slot allocation under contention
# ---------------------------------------------------------------------------


def _unit_build_cost(
    ref, blueprint_id, activity_id, portion_size, setting, me, snapshot,
    runs: int = 1,
    group_id: int | None = None,
    scc_surcharge: float | None = None,
    price_of=None,
):
    """SINGLE-STAGE (material cost + install cost) per product unit, priced
    at the scale of a `runs`-run job so once-per-job rounding amortizes the
    way it does in the jobs actually installed. Since 2026-08-21 this feeds
    only the alchemy route comparison (both routes' inputs are raw goo, so
    single-stage is internally consistent there); build savings use the
    vertically-integrated _chain_coster below. Materials are priced by
    `price_of` (the alchemy pass passes the LANDED price, 2026-08-24 —
    freight does not cancel between the routes: at 55% yield the unrefined
    route hauls ~1.8× the volume per composite unit), falling back to the
    raw snapshot price. Missing prices count as zero. EIV uses base pre-ME
    quantities against adjusted prices."""
    runs = max(1, runs)
    if price_of is None:
        price_of = snapshot.price
    mat_mult = industry.build_multiplier(
        ref, setting, activity_id, "material", group_id=group_id
    )
    material_cost = 0.0
    eiv_per_run = 0.0
    for material_id, base_qty in ref.materials(blueprint_id, activity_id):
        mat_price = price_of(material_id) or 0.0
        material_cost += (
            industry.required_quantity(runs, base_qty, me, mat_mult)
            * mat_price
        )
        eiv_per_run += base_qty * (snapshot.adjusted(material_id) or 0.0)
    cost_mult = industry.build_multiplier(ref, setting, activity_id, "cost")
    install = industry.job_install_cost(
        eiv_per_run * runs, setting, cost_mult, scc_surcharge=scc_surcharge
    )
    return (material_cost + install) / (portion_size * runs)


def _landed_price(ref, settings, snapshot, type_id: int) -> float | None:
    """Landed buy price from a Snapshot: costing.landed_price over the
    chosen venue's raw price (v1.10). None when unpriced."""
    return costing.landed_price(
        ref, settings, snapshot.price(type_id), snapshot.venue(type_id), type_id
    )


def _ceil(x: float) -> int:
    """math.ceil after rounding away float noise (review 2026-09-01): the
    invention chance and the overbuild multipliers are short decimals whose
    quotients and products land an ulp off exact integers (7 / 0.4375,
    10 × 1.1), and a raw ceil would plan a whole extra attempt or copy."""
    return math.ceil(round(x, 9))


def _floor(x: float) -> int:
    """math.floor with the same guard — 16 × 0.4375 must credit 7 copies."""
    return math.floor(round(x, 9))


def _stamp_price(item: PlanItem, snapshot: Snapshot) -> None:
    """The item's plan-time price and its provenance, stamped together so
    the four fields can never diverge: price_snapshot, the v1.9
    region-wide bit, and (v1.10) the buy venue plus, for structure buys,
    the structure's depth figure. An unpriced item carries no venue."""
    item.price_snapshot = snapshot.price(item.type_id)
    item.price_region_wide = item.type_id in snapshot.region_wide
    if item.price_snapshot is None:
        item.buy_venue = None
        item.structure_units_cheaper = None
        return
    item.buy_venue = snapshot.venue(item.type_id)
    item.structure_units_cheaper = (
        snapshot.structure_units_cheaper.get(item.type_id)
        if item.buy_venue == store.BUY_VENUE_STRUCTURE
        else None
    )


def _invention_configs(conn, ref) -> dict[int, tuple]:
    """pipeline_id -> (pipeline row, InventionSource, Decryptor | None) for
    active use_invention pipelines whose choice still resolves
    (costing.resolve_invention — the one stale-config rule since the
    2026-09-01 review; v1.22, multi-source/T3 since 2026-08-31). A stale
    pipeline — source gone after SDE drift, a multi-source final with a
    missing/invalid choice, or a decryptor id that no longer resolves —
    silently falls back to the manual bpc_cost_isk path; the Pipelines
    page shows it its Off control."""
    configs: dict[int, tuple] = {}
    for pipeline in store.active_pipelines(conn):
        resolved = costing.resolve_invention(ref, pipeline)
        if resolved is None:
            continue
        source, decryptor = resolved
        configs[pipeline["pipeline_id"]] = (pipeline, source, decryptor)
    return configs


def materialize_invention(
    conn, ref, pipeline_id: int, source, decryptor, chosen_id
) -> tuple[int, int, int]:
    """Write a pipeline's invention choice (v1.22 materialise-at-config-
    time): use_invention on, the decryptor and source choice, runs_per_bpc
    = the invented copy's runs — the user's own value stashed in
    manual_runs_per_bpc on the OFF -> ON transition only (SET right-hand
    sides read the OLD row, so one statement suffices) — and the invented
    ME/TE pinned on the T2 blueprint. Returns (me, te, runs). Shared by
    the Pipelines-page save and rematerialize_invention."""
    me, te, runs = industry.invented_bpc(
        source.runs,
        decryptor.me_mod if decryptor else 0,
        decryptor.te_mod if decryptor else 0,
        decryptor.run_mod if decryptor else 0,
    )
    conn.execute(
        "UPDATE pipeline SET manual_runs_per_bpc = CASE "
        "WHEN use_invention THEN manual_runs_per_bpc "
        "ELSE runs_per_bpc END, "
        "use_invention = 1, decryptor_type_id = ?, "
        "invention_source_blueprint_id = ?, "
        "runs_per_bpc = ?, modified_at = datetime('now') "
        "WHERE pipeline_id = ?",
        (decryptor.type_id if decryptor else None, chosen_id, runs, pipeline_id),
    )
    store.set_blueprint_setting(conn, source.product_blueprint_id, me, te)
    return me, te, runs


def rematerialize_invention(conn, ref) -> int:
    """After an SDE import: re-derive every invention pipeline's
    materialised runs_per_bpc and ME/TE from the NEW reference data
    (review 2026-09-01: they were written once at config time while every
    cost path recomputed from ref data, so a rebalanced decryptor or relic
    tier desynchronised the batch size the run plans from the copies the
    vintage and the Invention tab assume). Stale configs — source or
    decryptor gone — are left for the Pipelines page's Off control.
    Returns the number rewritten."""
    rewritten = 0
    for pipeline in conn.execute(
        "SELECT * FROM pipeline WHERE use_invention = 1"
    ).fetchall():
        resolved = costing.resolve_invention(ref, pipeline)
        if resolved is None:
            continue
        source, decryptor = resolved
        materialize_invention(
            conn, ref, pipeline["pipeline_id"], source, decryptor,
            pipeline["invention_source_blueprint_id"],
        )
        rewritten += 1
    conn.commit()
    return rewritten


def _chain_coster(conn, ref, snapshot: Snapshot):
    """Vertically-integrated chain cost per unit (decision 2026-08-21).

    Returns (chain, buy_cost): chain(type_id) -> (cost_per_unit,
    unpriced_raw_leaves), and buy_cost(type_id) -> the LANDED buy price
    (venue raw price + that venue's courier rate × packaged m³, None when
    unpriced) — the same leg the chain uses for bought inputs, exposed so
    the savings figure compares like with like (2026-08-23).

    Each buildable stage costs its install fee plus its inputs, where every
    buildable input is priced at min(buy it at market + inbound freight,
    build it from ITS chain) — the figure is self-consistent with the buy
    decisions the negative-savings rule takes. Bought units (raw leaves,
    blacklisted stages, and stages the market undercuts) carry inbound
    freight on packaged volume; finals add their pipeline's per-hull BPC
    amortization. Raw leaves with no price on record cost zero and are
    COUNTED so the UI can flag the figure as understated — as are the
    invention inputs (datacores / relic / decryptor) a computed
    invention adder priced at zero (review 2026-09-05). Mirrors Phase-2
    semantics: blacklist never applies to finals, cycles are raw; unlike
    the Profit page's what-if walk it may BUY a mid-chain stage, which is
    exactly what makes it match real economics."""
    settings = store.get_settings(conn)
    class_settings = store.get_class_settings(conn)
    me_te = store.me_te_resolver(conn)
    blacklist = _blacklist_checker(conn, ref)
    pipelines = store.active_pipelines(conn)
    finals = {p["final_product_type_id"] for p in pipelines}
    bpc_per_unit: dict[int, float] = {}
    # Review 2026-09-05 (finding A4): the invention inputs the figure
    # priced at zero (datacores / relic / decryptor with no quote), per
    # final — carried beside bpc_per_unit so they reach the final's
    # savings_unpriced_inputs badge like an unpriced raw leaf does.
    bpc_unpriced: dict[int, int] = {}
    invention_configs = _invention_configs(conn, ref)
    for p in pipelines:
        tid = p["final_product_type_id"]
        if tid in bpc_per_unit:
            continue
        cfg = invention_configs.get(p["pipeline_id"])
        if cfg is not None:
            # v1.22: computed expected invention cost per licensed run
            # replaces the hand-entered bpc figure — same constant per-unit
            # adder on finals, so the MILP objective shape is unchanged.
            _pipeline, source, decryptor = cfg
            cost = costing.invention_cost(
                ref, settings, class_settings, source, decryptor,
                price_of=lambda t: _landed_price(ref, settings, snapshot, t),
                adjusted_of=snapshot.adjusted,
            )
            blueprint = ref.blueprint_for_product(tid)
            bpc_per_unit[tid] = cost.cost_per_run / (
                blueprint.portion_size if blueprint else 1
            )
            bpc_unpriced[tid] = cost.unpriced
        elif p["bpc_cost_isk"] and costing.bpc_divisor(p):
            # bpc_divisor: the stashed manual runs while a (stale)
            # invention flag holds the materialized value in runs_per_bpc.
            bpc_per_unit[tid] = p["bpc_cost_isk"] / costing.bpc_divisor(p)
    memo: dict[int, tuple[float, int]] = {}

    def buy_cost(type_id: int) -> float | None:
        return _landed_price(ref, settings, snapshot, type_id)

    def chain(type_id: int, visiting: frozenset = frozenset()):
        if type_id in memo:
            return memo[type_id]
        blueprint = ref.blueprint_for_product(type_id)
        buildable = (
            blueprint is not None
            and type_id not in visiting
            and (
                type_id in finals
                or not (blacklist and blacklist(type_id))
            )
        )
        if not buildable:
            bought = buy_cost(type_id)
            return (bought or 0.0, 0 if bought is not None else 1)
        item_class = industry.classify_item(
            ref, type_id, blueprint.activity_id
        )
        setting = class_settings.get(item_class, industry.NPC_STATION)
        me, _te = me_te(blueprint.blueprint_id, blueprint.activity_id)
        mat_mult = industry.build_multiplier(
            ref,
            setting,
            blueprint.activity_id,
            "material",
            group_id=ref.type_info(type_id).group_id,
        )
        cost_mult = industry.build_multiplier(
            ref, setting, blueprint.activity_id, "cost"
        )
        total = 0.0
        unpriced = 0
        eiv = 0.0
        for material_id, base_qty in ref.materials(
            blueprint.blueprint_id, blueprint.activity_id
        ):
            eiv += base_qty * (snapshot.adjusted(material_id) or 0.0)
            per_unit = industry.unit_quantity(
                base_qty, me, mat_mult, blueprint.portion_size
            )
            built_cost, built_unpriced = chain(
                material_id, visiting | {type_id}
            )
            bought = buy_cost(material_id)
            sub = ref.blueprint_for_product(material_id)
            if sub is not None and material_id not in visiting:
                # Buildable input: the rational chain takes the cheaper leg.
                if bought is not None and bought <= built_cost:
                    unit_cost, leg_unpriced = bought, 0
                else:
                    unit_cost, leg_unpriced = built_cost, built_unpriced
            else:
                unit_cost, leg_unpriced = built_cost, built_unpriced
            total += per_unit * unit_cost
            unpriced += leg_unpriced
        total += (
            industry.job_install_cost(
                eiv, setting, cost_mult,
                scc_surcharge=settings.industry_scc_surcharge,
            )
            / blueprint.portion_size
        )
        total += bpc_per_unit.get(type_id, 0.0)
        unpriced += bpc_unpriced.get(type_id, 0)
        memo[type_id] = (total, unpriced)
        return memo[type_id]

    return chain, buy_cost


def _build_savings_per_unit(ref, item: PlanItem, chain, buy_cost, snapshot):
    """LANDED buy price − the vertically-integrated chain cost per unit
    (gross of sell-side fees: for build-vs-buy you are avoiding a
    purchase, not making a sale). Landed = the chosen venue's raw price +
    that venue's courier rate × packaged m³ (2026-08-23: the item's own
    inbound freight was missing — the inputs were landed, the item was
    not, which biased every bulky intermediate toward "buy"). Also stamps
    the item's chain cost and unpriced-raw-leaf count — since v1.27.1 even
    when the item itself has no buy price (savings None): the install
    check ranks a capital final, which has no Jita quote, by its return
    on THIS chain cost against its structure-market sell quote."""
    cost, unpriced = chain(item.type_id)
    item.unit_chain_cost = cost
    item.savings_unpriced_inputs = unpriced
    landed = buy_cost(item.type_id)
    if landed is None:
        return None
    return landed - cost


class _LadderLookup:
    """One item's sell ladders per venue as the engine walks them —
    shared by the fill-aware build-vs-buy rule (Phase 5, v1.26) and the
    sourcing pass (Phase 7.5). Per venue: the stored ladder when that
    market's pricing basis is 'ladder'; otherwise ('min_sell' /
    'max_buy', v1.26) ONE unbounded synthetic rung at the market's quote
    (`synthetic` says which). A 'ladder' hub with no stored ladder gets
    the synthetic rung only beside a structure ladder (finding A2, so a
    structure book alone can never fill-price a buy the Jita quote
    covers); with no ladder and no quote anywhere the item keeps its
    single Phase 1 quote untouched. A ladder with no positive-volume
    rung counts as absent (finding A11)."""

    def __init__(self, snapshot: Snapshot, settings, ref):
        self.snapshot, self.settings, self.ref = snapshot, settings, ref
        self.rates = {
            venue: settings.freight_in_rate(venue)
            for venue in (store.BUY_VENUE_HUB, store.BUY_VENUE_STRUCTURE)
        }
        self._hub = snapshot.sell_ladders.get(store.BUY_VENUE_HUB, {})
        self._structure = snapshot.sell_ladders.get(store.BUY_VENUE_STRUCTURE, {})
        self._synthetic: set[tuple[str, int]] = set()
        self._memo: dict[int, tuple] = {}

    @staticmethod
    def _stored(ladder):
        if any(int(o[1]) > 0 for o in (ladder or ())):
            return ladder
        return None

    def _hub_quote(self, type_id: int):
        price = self.snapshot.hub_prices.get(type_id)
        if price is None and self.snapshot.venue(type_id) == store.BUY_VENUE_HUB:
            price = self.snapshot.price(type_id)  # the hub won Phase 1
        return price

    def _structure_quote(self, type_id: int):
        price = self.snapshot.structure_prices.get(type_id)
        if (
            price is None
            and self.snapshot.venue(type_id) == store.BUY_VENUE_STRUCTURE
        ):
            price = self.snapshot.price(type_id)
        return price

    def ladders_of(self, type_id: int):
        if type_id in self._memo:
            return self._memo[type_id]
        settings = self.settings
        hub = structure = None
        if settings.walks_ladder(store.BUY_VENUE_HUB):
            hub = self._stored(self._hub.get(type_id))
        if settings.structure_buy_enabled and settings.walks_ladder(
            store.BUY_VENUE_STRUCTURE
        ):
            structure = self._stored(self._structure.get(type_id))
        if settings.structure_buy_enabled and not settings.walks_ladder(
            store.BUY_VENUE_STRUCTURE
        ):
            price = self._structure_quote(type_id)
            if price is not None:
                structure = [(price, _SYNTHETIC_HUB_DEPTH)]
                self._synthetic.add((store.BUY_VENUE_STRUCTURE, type_id))
        if not settings.walks_ladder(store.BUY_VENUE_HUB) or (
            hub is None and structure is not None
        ):
            price = self._hub_quote(type_id)
            if price is not None:
                hub = [(price, _SYNTHETIC_HUB_DEPTH)]
                self._synthetic.add((store.BUY_VENUE_HUB, type_id))
        self._memo[type_id] = (hub, structure)
        return hub, structure

    def venue_ladder(self, venue: str, type_id: int):
        hub, structure = self.ladders_of(type_id)
        return structure if venue == store.BUY_VENUE_STRUCTURE else hub

    def synthetic(self, venue: str, type_id: int) -> bool:
        self.ladders_of(type_id)
        return (venue, type_id) in self._synthetic

    def has_ladder(self, type_id: int) -> bool:
        hub, structure = self.ladders_of(type_id)
        return hub is not None or structure is not None

    def _m3(self, type_id: int) -> float:
        return self.ref.type_info(type_id).freight_volume

    def direct_fill(self, type_id: int, qty: int) -> costing.DirectFill:
        hub, structure = self.ladders_of(type_id)
        return costing.fill_merged(
            hub, structure, qty, self.rates[store.BUY_VENUE_HUB],
            self.rates[store.BUY_VENUE_STRUCTURE], self._m3(type_id),
        )

    def rungs_taken(self, type_id: int, qty: int):
        hub, structure = self.ladders_of(type_id)
        return costing.rungs_taken(
            hub, structure, qty, self.rates[store.BUY_VENUE_HUB],
            self.rates[store.BUY_VENUE_STRUCTURE], self._m3(type_id),
        )


def _resize_build(ref, item: PlanItem, units: int) -> None:
    """Re-size an item's jobs to `units` (the part of its cycle quantity
    the market did not beat), the same rounding _size_jobs used."""
    item.total_runs_needed = _runs_for_units(ref, item, units)
    item.jobs_needed_unconstrained = math.ceil(
        item.total_runs_needed / item.max_runs_per_job
    )


def _saturating_reaction(ref, item: PlanItem) -> bool:
    """A reaction whose every job runs the full window (composites and
    the like): its output is a whole-job multiple, not the deficit."""
    return (
        item.activity_id == config.ACTIVITY_REACTION
        and ref.type_info(item.type_id).group_id
        not in config.NON_SATURATING_REACTION_GROUPS
    )


def _skip_cheapest(taken: list, skip: int) -> list:
    """`taken` (costing.rungs_taken: cheapest landed first) less its
    first `skip` units — the rungs a decided split's purchases already
    took (see _market_split). A rung is dropped or shortened in place."""
    left = []
    for landed, price, take, venue in taken:
        if skip >= take:
            skip -= take
            continue
        left.append((landed, price, take - skip, venue))
        skip = 0
    return left


def decided_splits(items: dict[int, PlanItem]) -> dict[str, list[int]]:
    """The build / buy splits of a plan just decided, JSON-ready for the
    run's price set — {type id: [units the market beat the build on,
    units left to build, units of the row already installed this cycle]}
    for every row _market_split split with something left to build. The
    build figure is the EXACT share (PlanItem.split_build_units: the
    cycle quantity less the bought units), not the jobs' rounded output:
    capped against the rounded figure, an ▶ Update stock with nothing
    changed bought the rounding slack less than the plan it was holding
    (20,800 for 20,898) instead of reproducing it. A row the market beat
    outright, or built outright, records nothing: walked again it
    decides the same."""
    return {
        str(item.type_id): [
            int(item.market_buy_qty),
            int(item.split_build_units),
            int(item.installed_qty or 0),
        ]
        for item in items.values()
        if item.market_buy_qty > 0 and (item.split_build_units or 0) > 0
        and item.alchemy_for_type_id is None
    }


def _market_split(ref, item: PlanItem, ladders: _LadderLookup) -> None:
    """Fill-aware build-vs-buy (v1.26, 2026-09-06). Walk the item's
    merged sell ladders for its whole cycle quantity: every unit whose
    landed rung price is at or below the vertically-integrated build
    cost is BOUGHT (market_buy_qty), the rest — dearer rungs and units
    no market holds — is BUILT, the jobs re-sized to that part. The
    dearer rungs are the only purchase fallback a capacity shortfall
    may take (market_fallback_qty; a saturating reaction adds the cheap
    rungs its clamp declined — below); a shortfall beyond them is unmet.
    build_savings_per_unit becomes the built units' saving against
    those dearer rungs (the MILP weight), None when nothing dearer
    exists (no fallback: allocated ahead of priced contenders, like an
    unpriced item). Every unit cheaper on the market: the figure goes
    non-positive and Phase 7 buys the lot, as the 2026-08-20 rule
    always did — now judged at the fill over the quantity, not the
    best single order. No rung anywhere (no ladder, no quote): the
    single-quote figure stands untouched.

    A SATURATING reaction runs the full window per job whatever the
    deficit, so its built output is a whole-job multiple: only the units
    those jobs leave uncovered are worth buying (verifier counterexample
    2026-09-06 — Crystallite Alloy bought 200 cheap units on top of jobs
    that already overshot the need). The cheap rungs that clamp declines
    stay on the market, so they join the purchase fallback — a row denied
    its jobs buys them before it is called unmet (review 2026-12-05); the
    MILP weight stays the dearer rungs' figure (None with none: priced at
    the skipped rungs it would go non-positive, and Phase 7 would then buy
    the whole shortfall uncapped). Two documented edges: the fallback
    counts dearer rungs at the split's own take, so a rung whose
    min_volume exceeds a later capacity shortfall lands unsourced in the
    sourcing pass (badged unsourced); and units past a Jita ladder
    truncated at the pull cap count as 'no market' here, though the
    sourcing pass (ruling R5) would price a remainder there."""
    units = item.total_runs_needed * item.portion_size
    chain_cost = item.unit_chain_cost
    if units <= 0 or chain_cost is None:
        return
    taken = ladders.rungs_taken(item.type_id, units)
    if not taken:
        return
    decided = ladders.snapshot.decided_splits.get(item.type_id)
    if decided is not None:
        # ▶ Update stock (review 2026-12-11): this row was SPLIT when the
        # run was decided — `bought` units cheaper on the market, `build`
        # units to build. The ladder walked here is the one saved then,
        # and it still holds the cheap rungs the cycle's own purchases
        # have taken since: walked again over the smaller deficit they
        # would be bought a second time, the build share shrinking with
        # every purchase that lands (14,760 bought of 44,280 → 14,760
        # "more", then the row flipped to buy outright). The decided
        # build stands — less what this cycle has installed of it since —
        # so the market's share is what the deficit leaves beyond it, and
        # the cheap units past that are the ones already bought: they are
        # skipped, and the walk continues on the rungs behind them.
        _bought, build, installed = decided
        build_left = max(0, build - max(0, item.installed_qty - installed))
        cap = max(0, units - build_left)
        cheap_now = sum(take for landed, _p, take, _v in taken if landed <= chain_cost)
        if cheap_now > cap:
            skip = cheap_now - cap
            taken = _skip_cheapest(ladders.rungs_taken(item.type_id, units + skip), skip)
    cheaper = dearer = 0
    cheaper_cost = dearer_cost = 0.0
    for landed, _price, take, _venue in taken:
        if landed <= chain_cost:
            cheaper += take
            cheaper_cost += take * landed
        else:
            dearer += take
            dearer_cost += take * landed
    if cheaper >= units:
        item.build_savings_per_unit = cheaper_cost / units - chain_cost
        return
    walked_cheaper = cheaper
    if cheaper > 0 and _saturating_reaction(ref, item):
        # Whole-window jobs: buy only what the jobs sized for the rest
        # leave uncovered, never units their overshoot already makes.
        runs = _runs_for_units(ref, item, units - cheaper)
        jobs = math.ceil(runs / item.max_runs_per_job)
        output = jobs * item.max_runs_per_job * item.portion_size
        cheaper = min(cheaper, max(0, units - output))
    # Every walked rung the split did not buy is a purchase fallback: the
    # dearer rungs, and the cheap ones the saturating clamp left on the
    # market (review 2026-12-05 — they were in neither figure, so a row
    # that lost its job went unmet beside a book that held its units).
    item.market_fallback_qty = dearer + (walked_cheaper - cheaper)
    if cheaper > 0:
        item.market_buy_qty = cheaper
        item.split_build_units = units - cheaper
        _resize_build(ref, item, units - cheaper)
    item.build_savings_per_unit = (
        dearer_cost / dearer - chain_cost if dearer else None
    )


def _allocate_slots(conn, ref, merged: dict[int, PlanItem], snapshot: Snapshot, backfill: bool = True):
    chain, buy_cost = _chain_coster(conn, ref, snapshot)
    ladders = _LadderLookup(snapshot, store.get_settings(conn), ref)
    finals = {
        p["final_product_type_id"] for p in store.active_pipelines(conn)
    }

    for activity_id in (config.ACTIVITY_MANUFACTURING, config.ACTIVITY_REACTION):
        contenders = [
            i
            for i in merged.values()
            if i.recommended_action == "build" and i.activity_id == activity_id
        ]
        if not contenders:
            continue
        slots = snapshot.slots_available.get(activity_id, 0)

        for item in contenders:
            item.build_savings_per_unit = _build_savings_per_unit(
                ref, item, chain, buy_cost, snapshot
            )
            # v1.26: judge the buy side at its fill over the cycle
            # quantity, unit by unit, and split the item where the
            # market beats the build cost on part of it only.
            if item.type_id not in finals and item.build_savings_per_unit is not None:
                _market_split(ref, item, ladders)

        # Building above the LANDED market price wastes ISK regardless of
        # slot pressure (decision 2026-08-20; landed since 2026-08-23):
        # INTERMEDIATES whose savings (landed buy price − integrated chain
        # cost) are zero or negative never get slots — contended or not —
        # and Phase 7 flips their deficit to purchases instead. Unpriced
        # items (savings None) stay: they have no purchase fallback.
        # Pipeline FINALS are exempt (2026-08-21): they are built to SELL,
        # so "buy your own product" is never actionable advice; their
        # negative paper margin is surfaced as a badge, not a buy order.
        contenders = [
            i
            for i in contenders
            if i.type_id in finals
            or i.build_savings_per_unit is None
            or i.build_savings_per_unit > 0
        ]
        if not contenders:
            continue
        demand = sum(i.jobs_needed_unconstrained for i in contenders)

        if demand <= slots:
            for item in contenders:
                item.jobs_allocated = item.jobs_needed_unconstrained
            continue

        # Pipeline FINALS take their slots FIRST (decision 2026-08-21:
        # finals never flip to buy — they are the point of the pipeline,
        # so a savings-maximizing MILP must not starve them into a
        # purchase). Unpriced contenders go next: they have no purchase
        # fallback either (Phase 7 cannot flip them to buy). Both in
        # merged-plan order, deterministic.
        free = slots
        rest = []
        for item in contenders:
            if item.type_id in finals:
                take = min(item.jobs_needed_unconstrained, free)
                item.jobs_allocated = take
                free -= take
            else:
                rest.append(item)
        priced = []
        for item in rest:
            if item.build_savings_per_unit is None:
                take = min(item.jobs_needed_unconstrained, free)
                item.jobs_allocated = take
                free -= take
            else:
                priced.append(item)
        if free <= 0 or not priced:
            continue

        # Contention: maximize total build savings via MILP. A
        # non-saturating item's LAST job only realizes the residual runs
        # Phase 7 will grant it, so that job is a separate variable at the
        # residual weight — weighting it at a full window inverted
        # allocations toward nearly-empty jobs. Saturating reactions really
        # do run the full window every job, so they keep one full-weight
        # variable.
        cols: list[tuple[PlanItem, float, int]] = []
        for i in priced:
            per_unit = i.build_savings_per_unit
            full_weight = per_unit * i.portion_size * i.max_runs_per_job
            saturating = (
                activity_id == config.ACTIVITY_REACTION
                and ref.type_info(i.type_id).group_id
                not in config.NON_SATURATING_REACTION_GROUPS
            )
            if saturating:
                cols.append((i, full_weight, i.jobs_needed_unconstrained))
                continue
            last_runs = (
                i.total_runs_needed
                - (i.jobs_needed_unconstrained - 1) * i.max_runs_per_job
            )
            if i.jobs_needed_unconstrained > 1:
                cols.append((i, full_weight, i.jobs_needed_unconstrained - 1))
            cols.append((i, per_unit * i.portion_size * last_runs, 1))
        n = len(cols)
        weights = np.array([w for _item, w, _u in cols])
        upper = np.array([u for _item, _w, u in cols], dtype=float)
        result = milp(
            c=-weights,
            constraints=LinearConstraint(np.ones((1, n)), 0, free),
            integrality=np.ones(n),
            bounds=Bounds(np.zeros(n), upper),
            # The model is a tiny knapsack HiGHS solves in milliseconds; the
            # limit only exists so a pathological solve can never hang the
            # request — a limit hit returns success=False and fails loudly
            # below instead.
            options={"time_limit": 60},
        )
        if not result.success:
            # A silent zero-allocation here would flip the whole pool to
            # market buys — fail loudly instead (the model is always
            # feasible at x=0, so this only fires on solver breakdown).
            raise RuntimeError(
                f"slot allocation MILP failed: {result.message}"
            )
        allocation = np.round(result.x).astype(int)
        for (item, _w, _u), jobs in zip(cols, allocation):
            item.jobs_allocated += int(jobs)


    if not backfill:
        # The steady-state planner: a what-if has no stock to backfill
        # from and must allocate within its pool (review 2026-09-10).
        return
    # ---- stock-aware backfill (v1.27.1, user ruling 2026-09-09) --------
    # A job stock cannot feed this cycle holds no slot in practice. The
    # install-time rationing (Phase 7.6's core at ALLOCATION-time
    # availability: raws and market-beaten intermediates unlimited —
    # Phase 7 buys them — other buildables at stock + the units the
    # market already beat) says which allocated jobs can start; the
    # slots of the rest go, in savings order (finals, unpriced, then
    # priced by savings per job), to the contenders the pool starved,
    # for as many extra jobs as the LEFTOVER stock feeds. The starved
    # jobs stay in the plan — they wait for stock and keep their
    # suppliers sized — so a pool's planned jobs may exceed it; its
    # startable jobs never do (the run page shows both).
    rationing = _ration(
        conn, ref, merged, snapshot, _allocation_availability(conn, ref, merged, snapshot)
    )
    draw_of = _draw_calculator(conn, ref)
    leftover = dict(rationing.remaining)

    def left(m: int) -> int:
        return leftover[m] if m in leftover else rationing.left(m)

    def feedable(item: PlanItem, want: int):
        """(extra jobs the leftover stock feeds, their draw, their output)
        — the most of `want` jobs at the item's window (a saturating
        reaction runs full windows; anything else only the runs it still
        needs). Where the item's uncovered need is bought (a priced
        intermediate: the buy its consumers' startable jobs were counted
        on), the extra jobs replace that buy with output that lands at
        the END of the cycle — so they may only convert the part of it
        no startable consumer draws (what is left of the item itself)."""
        # The extra jobs are sized as Phase 7 will size the row once it
        # holds them (_sized_runs — review 2026-09-10: a non-exact row is
        # re-split uniform and rounded UP across ALL its jobs, so the
        # round-up of the existing jobs is part of the extra draw); the
        # draw is what those jobs add over the allocation-time model the
        # rationing already charged (min(total, jobs × window) runs, a
        # saturating reaction at full windows).
        J = item.jobs_allocated
        sat = _saturating_reaction(ref, item)
        bought = item.type_id not in finals and snapshot.price(item.type_id) is not None
        buy_now = _fallback_buy_of(ref, finals, item) if bought else 0
        charged = (
            J * item.max_runs_per_job
            if sat
            else min(item.total_runs_needed, J * item.max_runs_per_job)
        )
        before = draw_of(item, charged, J) if J > 0 and charged > 0 else {}

        def draw_k(k: int) -> dict[int, int]:
            runs = _sized_runs(ref, finals, item, J + k)
            if runs <= 0:
                return {}
            after = draw_of(item, runs, J + k)
            return {
                m: q - before.get(m, 0)
                for m, q in after.items()
                if q - before.get(m, 0) > 0
            }

        def replaced_k(k: int) -> int:
            return buy_now - _fallback_buy_of(ref, finals, item, k) if bought else 0

        def fits(k: int) -> bool:
            if replaced_k(k) > left(item.type_id):
                return False
            return all(q <= left(m) for m, q in draw_k(k).items())

        lo, hi = 0, want
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if fits(mid):
                lo = mid
            else:
                hi = mid - 1
        return lo, draw_k(lo), replaced_k(lo)

    for activity_id in (config.ACTIVITY_MANUFACTURING, config.ACTIVITY_REACTION):
        pool = [
            i
            for i in merged.values()
            if i.activity_id == activity_id
            and i.recommended_action == "build"
            and i.alchemy_for_type_id is None
        ]
        freed = sum(
            i.jobs_allocated - rationing.startable_jobs.get(i.type_id, i.jobs_allocated)
            for i in pool
        )
        if freed <= 0:
            continue
        candidates = [
            i
            for i in pool
            if i.jobs_needed_unconstrained > i.jobs_allocated
            and _type_known(ref, i.type_id)
            and (
                i.type_id in finals
                or i.build_savings_per_unit is None
                or i.build_savings_per_unit > 0
            )
        ]
        candidates.sort(
            key=lambda i: (
                0 if i.type_id in finals else 1 if i.build_savings_per_unit is None else 2,
                -((i.build_savings_per_unit or 0.0) * i.portion_size * i.max_runs_per_job),
                i.name,
            )
        )
        for item in candidates:
            if freed <= 0:
                break
            want = min(item.jobs_needed_unconstrained - item.jobs_allocated, freed)
            k, need, replaced = feedable(item, want)
            if k <= 0:
                continue
            for m, q in need.items():
                leftover[m] = left(m) - q
            if replaced:
                leftover[item.type_id] = left(item.type_id) - replaced
            item.jobs_allocated += k
            item.backfilled_jobs += k
            freed -= k

# ---------------------------------------------------------------------------
# Phase 6.5: alchemy substitution into spare reaction slots (v1.4)
# ---------------------------------------------------------------------------


def alchemy_sale_split(
    jobs_allocated: int,
    profit_jobs: int,
    max_runs_per_job: int,
    portion_size: int,
    install_runs: int | None = None,
) -> tuple[int, int]:
    """(units for the chain, units for sale) of an unrefined row's output
    to run now — unrefined units, before the reprocess. The savings jobs
    come first and the for-sale jobs are the rest, so an install cut
    (`install_runs` below the plan's runs) trims the for-sale share
    first. Shared by the run page's Alchemy section and the hold the plan
    persists (user ruling 2026-10-31), so the two never disagree."""
    jobs_allocated = int(jobs_allocated or 0)
    profit_jobs = min(int(profit_jobs or 0), jobs_allocated)
    per_job = int(max_runs_per_job or 0) * int(portion_size or 1)
    planned = jobs_allocated * per_job
    to_run = planned if install_runs is None else int(install_runs) * int(portion_size or 1)
    to_run = max(0, min(planned, to_run))
    chain = (jobs_allocated - profit_jobs) * per_job
    sale = max(0, to_run - chain) if profit_jobs else 0
    return to_run - sale, sale


def _sale_net_unit(ref, settings, snapshot: Snapshot, type_id: int) -> float | None:
    """What one unit banks sold in Jita: the hub quote at the configured
    basis (the Profit tab's and the Ledger's sell reference — user ruling
    2026-10-30) less sales tax, broker fee, the SCC surcharge and
    freight-out per m³ (costing.net_proceeds_per_hull). None when Jita
    has no quote; the structure venue's price never stands in."""
    price = snapshot.hub_prices.get(type_id)
    if price is None and snapshot.venue(type_id) == store.BUY_VENUE_HUB:
        price = snapshot.price(type_id)
    if price is None or price <= 0:
        return None
    return costing.net_proceeds_per_hull(
        price,
        ref.type_info(type_id).freight_volume,
        settings,
        capital=False,
        freight_exempt=costing.freight_out_exempt(type_id),
    )


def _route_has_unpriced_buy(ref, merged: dict[int, PlanItem], route, price_of) -> bool:
    """True when the route's formula draws an input the plan would have
    to BUY that has no price at `price_of` (review 2026-10-31 #27). An
    input the chain BUILDS (a fuel block with a build row) is exempt.
    One test for the for-sale cost and the savings candidates (review
    2026-12-05: the candidates had none, so a route whose own goo had no
    quote was costed with that goo free and displaced direct jobs)."""
    for m, _qty in ref.materials(route.formula.blueprint_id, route.formula.activity_id):
        if price_of(m):
            continue
        row = merged.get(m)
        built = (
            row is not None and row.buildable and row.recommended_action != "buy"
        )
        if not built:
            return True
    return False


def _route_unit_cost(
    ref, settings, snapshot: Snapshot, merged: dict[int, PlanItem], route, max_runs: int,
    setting, price_of,
) -> float | None:
    """The route's cost per composite unit at `price_of` for its inputs:
    (Σ inputs + install at `max_runs` runs − Σ recovered × yield × value)
    / (composite_qty × yield). A recovered input the chain BUYS offsets
    next cycle's purchase — priced like the inputs; one the chain never
    draws would have to be sold: its net Jita proceeds, 0 when unpriced
    (Decision Log, Alchemy for profit). None when the formula has no
    priced output, and None when an input the plan would have to BUY is
    unpriced at `price_of` (review 2026-10-31 #27): a cost that counted
    it at 0 would invent a profit, so the route waits for a price
    refresh. An input the chain BUILDS (a fuel block with a build row)
    is exempt — unquoted, it counts 0 as it always has, and its blocks
    are the stock the fuel gate rations."""
    yield_ = settings.alchemy_reprocess_yield
    if yield_ <= 0 or route.composite_qty <= 0 or max_runs <= 0:
        return None
    if _route_has_unpriced_buy(ref, merged, route, price_of):
        return None
    unrefined_cost = _unit_build_cost(
        ref, route.formula.blueprint_id, route.formula.activity_id,
        route.formula.portion_size, setting, 0, snapshot, runs=max_runs,
        scc_surcharge=settings.industry_scc_surcharge, price_of=price_of,
    )

    def recovered_value(m: int) -> float:
        row = merged.get(m)
        if row is not None and (row.merged_min_qty or 0) > 0:
            return price_of(m) or 0.0
        return _sale_net_unit(ref, settings, snapshot, m) or 0.0

    recovered = sum(qty * yield_ * recovered_value(m) for m, qty in route.recovered)
    return (unrefined_cost - recovered) / (route.composite_qty * yield_)


def _restamp_route_costs(conn, ref, merged: dict[int, PlanItem], snapshot: Snapshot) -> None:
    """Ruling (f), 2026-10-31: the for-sale jobs were chosen and ranked at
    the Phase 1 landed quote (that stays); once Phase 7.5 has fill-priced
    the purchases, re-stamp each for-sale row's `alchemy_route_unit_cost`
    with every input the plan BUYS outright priced at its row's
    fill-priced landed average — what the plan actually pays — so the
    hold's cost of goods, the Sell in Jita panel, the Profit tab and the
    Ledger agree with the Buy tab. A built row (a fuel block) keeps the
    Phase 1 landed quote, as the savings comparison prices it: its
    fallback buy's fill covers a shortfall, not the blocks the jobs
    burn."""
    settings = store.get_settings(conn)
    rows = [
        item for item in merged.values()
        if item.alchemy_for_type_id is not None and item.alchemy_profit_jobs > 0
    ]
    if not rows:
        return
    routes = ref.alchemy_routes()
    setting = store.get_class_settings(conn).get("reactions", industry.NPC_STATION)
    hub_rate = settings.freight_in_rate(store.BUY_VENUE_HUB)
    structure_rate = settings.freight_in_rate(store.BUY_VENUE_STRUCTURE)

    hit = {"fill": False}  # did this row's cost touch a bought input?

    def fill_landed(type_id: int) -> float | None:
        row = merged.get(type_id)
        # A row the compressed ore covers exactly has no direct buy left
        # (recommended_buy_qty 0) yet is bought all the same — its
        # effective_unit_cost is what the plan pays (review 2026-10-31).
        bought = (
            row is not None
            and (row.recommended_buy_qty > 0 or (row.compressed_covered_qty or 0) > 0)
            and row.price_snapshot is not None
            and (not row.buildable or row.recommended_action == "buy")
        )
        if not bought:
            return _landed_price(ref, settings, snapshot, type_id)
        hit["fill"] = True
        view = {
            "recommended_buy_qty": row.recommended_buy_qty,
            "price_snapshot": row.price_snapshot,
            "buy_venue": row.buy_venue,
            "hub_buy_qty": row.hub_buy_qty,
            "structure_buy_qty": row.structure_buy_qty,
            "hub_fill_price": row.hub_fill_price,
            "structure_fill_price": row.structure_fill_price,
            "unfilled_qty": row.unfilled_qty,
            "effective_unit_cost": row.effective_unit_cost,
        }
        landed = costing.ladder_landed_unit(
            view, hub_rate=hub_rate, structure_rate=structure_rate,
            m3=ref.type_info(type_id).freight_volume,
        )
        return landed if landed is not None else _landed_price(ref, settings, snapshot, type_id)

    for item in rows:
        route = routes.get(item.alchemy_for_type_id)
        if route is None:
            continue
        hit["fill"] = False
        cost = _route_unit_cost(
            ref, settings, snapshot, merged, route, item.max_runs_per_job, setting, fill_landed,
        )
        if cost is not None:
            item.alchemy_route_unit_cost = cost
            item.alchemy_cost_from_fills = hit["fill"]


def _alchemy_pass(
    conn, ref, merged: dict[int, PlanItem], snapshot: Snapshot, *,
    running_reactions: int = 0, installed_jobs: dict[int, int] | None = None,
    sale_candidates: dict[int, dict] | None = None,
):
    """Substitute alchemy for direct composite reactions in spare slots.

    `sale_candidates` (user ruling 2026-12-11): when given, emptied and
    refilled with every route the profit tail could price this pass —
    Plan.alchemy_sale_candidates. Recording only; no decision reads it.

    `running_reactions`: reaction jobs started this cycle that still hold
    a line — the profit tail's capacity is the spare less these (ruling
    (a), 2026-10-31); `installed_jobs`: {unrefined type: jobs of that
    formula started this cycle}, counted against the shared cap so an
    installed for-sale job is never listed again.

    Direct planning is untouched; alchemy only ever converts existing
    coverage. When reaction slots are left over and a composite's alchemy
    route (unrefined reaction + reprocess at the asserted yield, recovered
    inputs credited at their landed buy price) is cheaper per unit than the
    direct reaction, direct jobs are displaced one at a time: each swap drops one
    direct job and adds however many alchemy jobs cover the RESIDUAL
    deficit that job was needed for — the last direct job of an item is
    mostly overshoot, so the first swap is cheap; wholesale replacement
    (~10 alchemy slots per direct slot at 55% yield) only happens when the
    spare capacity and the per-type cap genuinely allow it. Total coverage
    never drops below the deficit. Direct reactions are far more
    slot-efficient, so alchemy never takes a slot a STARTABLE direct job
    holds: the free slots are the pool less the direct jobs stock can
    feed this cycle, and the alchemy jobs must themselves be startable
    (v1.27.1, user ruling 2026-09-09; since 2026-09-12 whether or not
    the pool is full on paper).

    Beside the swap, a composite the plan BUYS — outright, or the share
    of a split row the market beat — may have that purchase replaced by
    alchemy output where the route beats the landed price (user rulings
    2026-09-11 and 2026-09-12). The output lands at the END of the
    cycle, so only the part of the purchase no startable consumer draws
    this cycle may be replaced."""
    if sale_candidates is not None:
        sale_candidates.clear()  # each pass re-derives them; the last stands
    settings = store.get_settings(conn)
    if (
        not settings.alchemy_enabled
        or settings.alchemy_reprocess_yield <= 0
        or settings.max_alchemy_jobs_per_type <= 0
    ):
        return
    # Schema 14: routes the user never wants run — no savings move, no
    # profit job. Unrefined stock already on hand still credits its
    # composite (_apply_targets): that is stock, not a job.
    blocked = store.alchemy_blacklist(conn)
    slots = snapshot.slots_available.get(config.ACTIVITY_REACTION, 0)
    finals = {p["final_product_type_id"] for p in store.active_pipelines(conn)}
    # Every pipeline's final, active or not — the Ledger's finals set
    # (ledger.finals): a final's sales are the finals' Ledger's, so no
    # for-sale hold may ever claim them (review 2026-10-31 #18 / #123).
    sale_finals = {
        row[0] for row in conn.execute("SELECT final_product_type_id FROM pipeline")
    }
    # The slots that count are the ones STARTABLE direct jobs hold — a
    # direct job stock cannot feed this cycle holds no slot — so alchemy
    # runs in the rest by the original rules, ranked by savings: a swap
    # drops the composite's own unstartable direct job where it has one
    # (it held no slot, so the alchemy jobs cost their full count), else
    # a startable one (net jobs − 1, its inputs back in the pot), and the
    # alchemy jobs must themselves be startable (their fuel block is in
    # the leftover stock or bought just in time — _fuel_block_bought; the
    # goo is bought just in time). v1.27.1 (user
    # ruling 2026-09-09) applied this only to a pool full on paper and
    # counted `slots − allocated` otherwise, so a pool a few jobs short
    # of full hid every unstartable job's slot from the pass (run 19,
    # 2026-09-12: 17 spare seen, 96 free, 79 reaction slots left idle).
    # Where every direct job can start the two counts agree.
    rationing = _ration(
        conn, ref, merged, snapshot, _allocation_availability(conn, ref, merged, snapshot)
    )
    startable_direct = sum(
        rationing.startable_jobs.get(i.type_id, i.jobs_allocated)
        for i in merged.values()
        if i.activity_id == config.ACTIVITY_REACTION
    )
    spare = slots - startable_direct
    if spare <= 0:
        return
    unstartable = {
        i.type_id: i.jobs_allocated - rationing.startable_jobs.get(i.type_id, i.jobs_allocated)
        for i in merged.values()
        if i.activity_id == config.ACTIVITY_REACTION
    }
    leftover = dict(rationing.remaining)
    draw_of = _draw_calculator(conn, ref)

    def left(m: int) -> int:
        return leftover[m] if m in leftover else rationing.left(m)

    # Runs of each item's startable direct jobs not yet handed back by a
    # swap (each dropped startable job returns ITS draw, once).
    granted_left = dict(rationing.startable_runs)

    def purchase_of(item: PlanItem, jobs_delta=0, swap_out=0, buy_out=0) -> int:
        """The units Phase 7 will buy of the item once `jobs_delta` more
        direct jobs, `swap_out` more units of alchemy output against its
        build shortfall and `buy_out` more against its market-beaten
        share are in place: that share less what the route replaced, plus
        the fallback buy for what the jobs and swap output leave."""
        market = max(0, item.market_buy_qty - item.alchemy_buy_qty - buy_out)
        if item.type_id in finals or snapshot.price(item.type_id) is None:
            return market
        return market + _fallback_buy_of(ref, finals, item, jobs_delta, swap_out)

    def keeps_consumers_fed(item: PlanItem, after: int) -> bool:
        """The purchase is there NOW; alchemy output lands at the end of
        the cycle (and needs a reprocess). A move may shrink the purchase
        only while it still covers what this cycle's startable consumers
        draw beyond stock — the slot backfill's rule for replaced buys
        (user ruling 2026-09-12). A move that does not shrink it passes."""
        before = purchase_of(item)
        if after >= before:
            return True
        t = item.type_id
        drawn = rationing.available[t] - left(t) if t in rationing.available else 0
        return after >= drawn - item.on_hand_qty - item.in_progress_qty

    yield_ = settings.alchemy_reprocess_yield
    cap = settings.max_alchemy_jobs_per_type
    class_settings = store.get_class_settings(conn)
    setting = class_settings.get("reactions", industry.NPC_STATION)
    skills = _skill_levels(settings)
    window_seconds = settings.max_run_duration_hours * 3600.0

    def landed(type_id: int) -> float | None:
        # Both routes' materials and the recovered credit price LANDED
        # (2026-08-24) — the same leg every other buy decision uses.
        # Freight does not cancel between the routes: at 55% yield the
        # unrefined route hauls ~1.8× the volume per composite unit, and
        # recovered inputs offset next-cycle purchases that would have
        # carried freight too.
        return _landed_price(ref, settings, snapshot, type_id)

    def route_figures(route, item: PlanItem | None) -> dict:
        """What one job of the route's unrefined formula is: its run time,
        the runs a job holds, the unrefined route's single-stage cost at
        that job scale (recovered credit NOT yet deducted), the composite
        units a job yields after the reprocess, and a probe row for its
        draw. Shared by the savings candidates and the profit tail."""
        # Reactions have no ME; the reactions class setting governs both
        # routes, so structure/rig bonuses cancel where equal.
        time_per_run = industry.job_time_seconds(
            route.formula.base_time,
            1,
            0,
            industry.build_multiplier(
                ref, setting, config.ACTIVITY_REACTION, "time"
            ),
        ) * industry.skill_time_multiplier(
            ref, route.formula.blueprint_id, config.ACTIVITY_REACTION, skills
        )
        # _floor: the same ulp guard as _size_jobs (review 2026-09-05,
        # finding A5); the formula's maxProductionLimit no longer caps
        # (ruling R2).
        max_runs = min(
            max(1, _floor(window_seconds / time_per_run)),
            _game_job_run_cap(time_per_run),
        )
        # Each route is costed at its own job scale so once-per-job
        # rounding amortizes as it will in the installed jobs.
        unrefined_cost = _unit_build_cost(
            ref,
            route.formula.blueprint_id,
            route.formula.activity_id,
            route.formula.portion_size,
            setting,
            0,
            snapshot,
            runs=max_runs,
            scc_surcharge=settings.industry_scc_surcharge,
            price_of=landed,
        )
        # A for-sale route's composite may be no plan row: its unrefined
        # row then sits one level under the finals, like any reaction.
        depth = item.depth if item is not None else 1
        return {
            "route": route,
            "time_per_run": time_per_run,
            "max_runs": max_runs,
            "unrefined_cost": unrefined_cost,
            # _floor: the ulp guard again (review 2026-12-05).
            "out_per_job": _floor(max_runs * route.composite_qty * yield_),
            "depth": depth,
            # A probe row for the unrefined formula's draw (its fuel
            # block is the one input stock must hold — or, where the
            # chain builds it and a market prices it, Phase 7 buys).
            "probe": PlanItem(
                type_id=route.unrefined_id,
                name=ref.type_info(route.unrefined_id).name,
                item_class="reactions",
                depth=depth,
                blueprint_id=route.formula.blueprint_id,
                activity_id=config.ACTIVITY_REACTION,
                portion_size=route.formula.portion_size,
            ),
        }

    candidates = []
    for composite_id, route in ref.alchemy_routes().items():
        item = merged.get(composite_id)
        if (
            composite_id in blocked
            or item is None
            or item.activity_id != config.ACTIVITY_REACTION
            # Direct jobs to displace, or units the plan means to BUY
            # that the route could supply instead (user ruling
            # 2026-09-11). A market-preferred composite carries its whole
            # cycle need with no jobs (Phase 7 buys the shortfall); where
            # ladders split it, the bought part is `market_buy_qty`.
            # Neither, and there is nothing for the route to beat.
            or (
                item.jobs_allocated <= 0
                and item.total_runs_needed <= 0
                and item.market_buy_qty <= 0
            )
            or ref.type_info(composite_id).group_id
            in config.NON_SATURATING_REACTION_GROUPS
            # The route's unrefined product is already a demanded plan row
            # (a pipeline sells it, or the chain draws it). The pass
            # OVERWRITES `merged[unrefined_id]` with its own job row, which
            # would destroy that row's request, cycle need and pipeline
            # attribution — and the feedback loop then deletes it every
            # pass as an alchemy row, so the demand vanishes with no unmet
            # flag (review 2026-09-10). Leave the route alone.
            or route.unrefined_id in merged
            # An input the plan must BUY has no price: _unit_build_cost
            # would count it at 0 and the route would beat a fully priced
            # direct build or market price on a saving that is not there,
            # then ask for jobs whose goo it cannot price (review
            # 2026-12-05). No comparison is stamped; the route waits for a
            # price refresh, as the for-sale route does (_route_unit_cost).
            or _route_has_unpriced_buy(ref, merged, route, landed)
        ):
            continue
        figures = route_figures(route, item)
        # The direct route is costed at ITS job scale, like the unrefined
        # one in route_figures.
        direct_unit = _unit_build_cost(
            ref,
            item.blueprint_id,
            item.activity_id,
            item.portion_size,
            setting,
            0,
            snapshot,
            runs=item.max_runs_per_job,
            scc_surcharge=settings.industry_scc_surcharge,
            price_of=landed,
        )
        recovered_credit = sum(
            qty * yield_ * (landed(m) or 0.0)
            for m, qty in route.recovered
        )
        alchemy_unit = (figures["unrefined_cost"] - recovered_credit) / (
            route.composite_qty * yield_
        )
        item.direct_unit_cost = direct_unit
        item.alchemy_unit_cost = alchemy_unit
        # What the route has to beat, per way it can supply units: the
        # direct build for a SWAP of the item's direct jobs, the LANDED
        # market price for units the plan BUYS — a composite bought
        # outright (user ruling 2026-09-11: it has no build to compare
        # against) or the share of a split row the market beat (user
        # ruling 2026-09-12: that share never reached the pass while the
        # row held jobs).
        outright = item.jobs_allocated <= 0
        market = landed(composite_id) or 0.0
        swap_saving = (
            direct_unit - alchemy_unit
            if not outright and direct_unit > 0 and alchemy_unit < direct_unit
            else None
        )
        buy_saving = (
            market - alchemy_unit
            if (outright or item.market_buy_qty > 0)
            and market > 0
            and alchemy_unit < market
            else None
        )
        if swap_saving is None and buy_saving is None:
            continue
        if figures["out_per_job"] <= 0:
            continue
        candidates.append(
            dict(
                figures,
                item=item,
                outright=outright,
                swap_saving=swap_saving,
                buy_saving=buy_saving,
            )
        )

    def fuel_need(cand, jobs: int) -> dict[int, int]:
        # Only inputs that are plan rows gate a move (the fuel block, and
        # goo the chain already buys); an input no direct formula demands
        # is not in `merged` yet — the pass adds it below and Phase 7 buys
        # it just in time (review 2026-09-10).
        return {
            m: q
            for m, q in draw_of(cand["probe"], jobs * cand["max_runs"], jobs).items()
            if m in merged
        }

    def fed(need: dict[int, int]) -> bool:
        return all(q <= left(m) for m, q in need.items())

    def swap_move(cand, jobs_so_far: int):
        """Drop one direct job; add the alchemy jobs covering the residual
        deficit that job was carrying. All-or-nothing: the residual is one
        job's overshoot, and half a swap would under-cover the deficit."""
        item = cand["item"]
        if cand["swap_saving"] is None or item.jobs_allocated <= 0:
            return None
        out_d = item.max_runs_per_job * item.portion_size
        swap_output = item.alchemy_output_qty - item.alchemy_buy_qty
        residual = max(
            0,
            item.total_runs_needed * item.portion_size
            - (item.jobs_allocated - 1) * out_d
            - swap_output,
        )
        # The last direct job is mostly overshoot, so residual 0 is the
        # CHEAP first swap and must stay (v1.4).
        jobs = max(1, math.ceil(residual / cand["out_per_job"]))
        # Displace the composite's direct job that cannot start where it
        # has one (it held no slot, so the alchemy jobs cost `jobs`
        # slots), else a startable one (its slot is reused).
        drops_unstartable = unstartable.get(item.type_id, 0) > 0
        net = jobs if drops_unstartable else jobs - 1
        if jobs_so_far + jobs > cap or net > spare:
            return None
        produced = jobs * cand["out_per_job"]
        if not keeps_consumers_fed(item, purchase_of(item, -1, produced)):
            return None
        need = fuel_need(cand, jobs)
        if not fed(need):
            return None
        return {"kind": "swap", "jobs": jobs, "net": net, "residual": residual,
                "saving": cand["swap_saving"], "need": need,
                "drops_unstartable": drops_unstartable}

    def buy_move(cand, jobs_so_far: int):
        """Nothing to drop: the alchemy jobs supply units the plan was
        going to buy — the market-beaten share (`market_buy_qty`), and
        for a composite bought outright its whole uncovered need (Phase
        7 buys that shortfall). Partial bites: the residual is a whole
        purchase, often more than the cap, the spare slots, the fuel or
        the part this cycle's consumers leave replaceable allow."""
        item = cand["item"]
        if cand["buy_saving"] is None:
            return None
        market_left = max(0, item.market_buy_qty - item.alchemy_buy_qty)
        residual = market_left
        if cand["outright"]:
            residual += max(
                0,
                item.total_runs_needed * item.portion_size
                - (item.alchemy_output_qty - item.alchemy_buy_qty),
            )
        if residual <= 0:
            return None
        out = cand["out_per_job"]
        room = min(cap - jobs_so_far, spare, math.ceil(residual / out))
        if room < 1:
            return None

        def ok(jobs: int) -> bool:
            produced = jobs * out
            to_market = min(produced, market_left)
            after = purchase_of(item, 0, produced - to_market, to_market)
            return keeps_consumers_fed(item, after) and fed(fuel_need(cand, jobs))

        lo, hi = 0, room
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if ok(mid):
                lo = mid
            else:
                hi = mid - 1
        if lo < 1:
            return None
        return {"kind": "buy", "jobs": lo, "net": lo, "residual": residual,
                "saving": cand["buy_saving"], "need": fuel_need(cand, lo),
                "drops_unstartable": False, "market_left": market_left}

    alchemy_items: dict[int, PlanItem] = {}

    def add_jobs(cand, jobs: int) -> PlanItem:
        """The unrefined formula's plan row (created on its first jobs),
        `jobs` more jobs on it. Savings moves and for-sale jobs share one
        row per formula — and the per-type cap."""
        route = cand["route"]
        alch = alchemy_items.get(route.unrefined_id)
        if alch is None:
            alch = alchemy_items[route.unrefined_id] = PlanItem(
                type_id=route.unrefined_id,
                name=ref.type_info(route.unrefined_id).name,
                item_class="reactions",
                depth=cand["depth"],
                blueprint_id=route.formula.blueprint_id,
                activity_id=config.ACTIVITY_REACTION,
                portion_size=route.formula.portion_size,
                alchemy_for_type_id=route.composite_id,
                time_per_run=cand["time_per_run"],
                max_runs_per_job=cand["max_runs"],
                on_hand_qty=snapshot.on_hand.get(route.unrefined_id, 0),
                in_progress_qty=snapshot.in_progress.get(route.unrefined_id, 0),
                recommended_action="build",
            )
            _stamp_price(alch, snapshot)
        alch.jobs_allocated += jobs
        alch.total_runs_needed = alch.jobs_allocated * alch.max_runs_per_job
        alch.jobs_needed_unconstrained = alch.jobs_allocated
        return alch

    while True:
        best = None
        for cand in candidates:
            existing = alchemy_items.get(cand["route"].unrefined_id)
            jobs_so_far = existing.jobs_allocated if existing else 0
            for move in (swap_move(cand, jobs_so_far), buy_move(cand, jobs_so_far)):
                if move is None:
                    continue
                # Rank by ISK saved on the units these jobs actually
                # supply, per spare slot consumed. A clamped buy
                # replacement covers only part of its residual, so
                # crediting the whole of it would out-rank honest
                # candidates (2026-09-11); an unclamped swap always
                # covers its residual, so this is the old figure.
                covered = min(move["residual"], move["jobs"] * cand["out_per_job"])
                score = move["saving"] * max(covered, 1) / max(move["net"], 1)
                if best is None or score > best["score"]:
                    best = dict(move, cand=cand, score=score)
        if best is None:
            break
        cand = best["cand"]
        item, route = cand["item"], cand["route"]
        produced = best["jobs"] * cand["out_per_job"]
        if best["kind"] == "swap":
            item.jobs_allocated -= 1
        else:
            # Credited against the market-beaten share first; the rest
            # covers the build shortfall Phase 7 would buy.
            item.alchemy_buy_qty += min(produced, best["market_left"])
        item.alchemy_output_qty += produced
        spare -= best["net"]
        if best["drops_unstartable"]:
            unstartable[item.type_id] -= 1
        elif best["kind"] == "swap":
            # A startable direct job gave up its slot and its inputs for
            # the cycle — but only the runs its remaining jobs can no
            # longer hold: a job the rationing cut short (a fuel-limited
            # item granted fewer runs than its jobs carry) leaves the
            # rest of its grant with the item's other jobs, so crediting
            # a whole job back fed alchemy on fuel that was never freed
            # (review 2026-09-12). Each granted run is handed back once.
            granted = granted_left.get(item.type_id, 0)
            keep = min(granted, item.jobs_allocated * item.max_runs_per_job)
            runs = granted - keep
            if runs > 0:
                granted_left[item.type_id] = keep
                for m, q in draw_of(item, runs, 1).items():
                    leftover[m] = left(m) + q
        for m, q in best["need"].items():
            leftover[m] = left(m) - q
        add_jobs(cand, best["jobs"])

    # --- Alchemy for profit (schema 14) ----------------------------------
    # With every savings move placed, the reaction lines STILL free fill
    # with unrefined reactions whose composite sells in Jita for more than
    # the route costs, most profitable per slot first. These jobs are
    # added for sale: the composite row (if the chain has one) is never
    # credited, so no deficit, purchase or low-stock test sees them. They
    # share the per-type cap and the fuel in stock with the savings jobs,
    # and never take a slot a startable direct job holds (`spare`). Unlike
    # every other slot consumer they have no deficit to drop out through
    # once installed, so their capacity is also net of the reaction jobs
    # this cycle already started (ruling (a), 2026-10-31 — R2's configured
    # pools stand for the deficit-bounded consumers), and the formula's
    # installed jobs count toward the shared cap.
    installed_jobs = installed_jobs or {}
    spare_tail = max(0, spare - int(running_reactions))
    if settings.alchemy_for_profit and spare_tail > 0:
        production_blocked = _blacklist_checker(conn, ref)

        def net_sale(type_id: int) -> float | None:
            return _sale_net_unit(ref, settings, snapshot, type_id)

        for_sale = []
        for composite_id, route in ref.alchemy_routes().items():
            if (
                composite_id in blocked
                or route.unrefined_id in merged  # the overwrite guard above
                or ref.type_info(composite_id).group_id
                in config.NON_SATURATING_REACTION_GROUPS
                # A pipeline's own final is sold as a final, never twice
                # (review 2026-10-31, #18) — any pipeline's, active or not.
                or composite_id in sale_finals
                # The Production Blacklist also stops a for-sale route
                # (ruling (h), 2026-10-31): a type the user buys, not
                # builds, gets no reaction job of any kind.
                or (
                    production_blocked is not None
                    and (production_blocked(route.unrefined_id) or production_blocked(composite_id))
                )
            ):
                continue
            net_unit = net_sale(composite_id)
            if net_unit is None or net_unit <= 0:
                continue
            figures = route_figures(route, merged.get(composite_id))
            if figures["out_per_job"] <= 0:
                continue
            route_unit = _route_unit_cost(
                ref, settings, snapshot, merged, route, figures["max_runs"], setting, landed,
            )
            if sale_candidates is not None and route_unit is not None:
                sale_candidates[route.unrefined_id] = {
                    "composite_type_id": composite_id,
                    "net_unit": net_unit,
                    "route_unit": route_unit,
                    "out_per_job": figures["out_per_job"],
                    "profit_per_job": (net_unit - route_unit) * figures["out_per_job"],
                }
            if route_unit is None or net_unit <= route_unit:
                continue
            for_sale.append(
                dict(
                    figures,
                    net_unit=net_unit,
                    route_unit=route_unit,
                    # One slot per job, so profit per slot is per job.
                    profit_per_slot=(net_unit - route_unit) * figures["out_per_job"],
                )
            )

        while spare_tail > 0 and for_sale:
            best = None
            for cand in for_sale:
                unrefined_id = cand["route"].unrefined_id
                existing = alchemy_items.get(unrefined_id)
                so_far = (existing.jobs_allocated if existing else 0) + installed_jobs.get(
                    unrefined_id, 0
                )
                room = min(cap - so_far, spare_tail)
                if room < 1:
                    continue
                # The most jobs the fuel block left in stock can start
                # (the goo is bought just in time, as for every move).
                lo, hi = 0, room
                while lo < hi:
                    mid = (lo + hi + 1) // 2
                    if fed(fuel_need(cand, mid)):
                        lo = mid
                    else:
                        hi = mid - 1
                if lo < 1:
                    continue
                if best is None or cand["profit_per_slot"] > best["profit_per_slot"]:
                    best = dict(cand, jobs=lo)
            if best is None:
                break
            spare_tail -= best["jobs"]
            for m, q in fuel_need(best, best["jobs"]).items():
                leftover[m] = left(m) - q
            alch = add_jobs(best, best["jobs"])
            alch.alchemy_profit_jobs += best["jobs"]
            alch.alchemy_sale_net_unit = best["net_unit"]
            alch.alchemy_route_unit_cost = best["route_unit"]

    # Alchemy inputs the chain doesn't otherwise demand (e.g. Cadmium when
    # only Dysprosium chains are active) must exist as plan items so the
    # just-in-time purchase pass in Phase 7 can buy them.
    for alch in alchemy_items.values():
        merged[alch.type_id] = alch
        for material_id, _qty in ref.materials(
            alch.blueprint_id, alch.activity_id
        ):
            if material_id in merged:
                continue
            merged[material_id] = PlanItem(
                type_id=material_id,
                name=ref.type_info(material_id).name,
                item_class=industry.classify_item(ref, material_id, None),
                depth=alch.depth + 1,
                on_hand_qty=snapshot.on_hand.get(material_id, 0),
                in_progress_qty=snapshot.in_progress.get(material_id, 0),
            )
            _stamp_price(merged[material_id], snapshot)


# ---------------------------------------------------------------------------
# Phase 7: finalize recommendations and flags
# ---------------------------------------------------------------------------


def _planned_consumption(conn, ref, merged: dict[int, PlanItem]) -> dict[int, int]:
    """What the plan's ALLOCATED jobs will actually consume, per material.
    Valid only after runs_allocated is resolved (Phase 7). The game rounds
    materials once per JOB. Intermediates install jobs_allocated uniform
    jobs; finals and exact-quantity ships skip Phase 7's round-up ("their
    last job runs short"), so their runs are split divmod-style — extra
    jobs run one extra run — and every run is charged (the old floor
    division silently dropped runs_allocated % jobs whole runs of demand,
    audit 2026-08-27)."""
    draw_of = _draw_calculator(conn, ref)
    consumption: dict[int, int] = {}
    for item in merged.values():
        if item.runs_allocated <= 0:
            continue
        for material_id, qty in draw_of(
            item, item.runs_allocated, item.jobs_allocated
        ).items():
            consumption[material_id] = (
                consumption.get(material_id, 0) + qty
            )
    return consumption


def _draw_calculator(conn, ref):
    """draw_of(item, runs, jobs) -> {material_id: units} — what `runs`
    runs of the item's blueprint consume when installed as `jobs` jobs
    (0 jobs = one job), with the game's once-per-job rounding: the runs
    split divmod-style, the extra jobs running one more run. The one
    material walk _planned_consumption and the install check share, so
    the two can never disagree on a job's draw."""
    class_settings = store.get_class_settings(conn)
    me_te = store.me_te_resolver(conn)
    per_item: dict[int, tuple] = {}

    def draw_of(item: PlanItem, runs: int, jobs: int) -> dict[int, int]:
        if runs <= 0:
            return {}
        cached = per_item.get(item.type_id)
        if cached is None:
            setting = class_settings.get(item.item_class, industry.NPC_STATION)
            me, _te = me_te(item.blueprint_id, item.activity_id)
            mat_mult = industry.build_multiplier(
                ref,
                setting,
                item.activity_id,
                "material",
                group_id=ref.type_info(item.type_id).group_id,
            )
            cached = per_item[item.type_id] = (
                me,
                mat_mult,
                ref.materials(item.blueprint_id, item.activity_id),
            )
        me, mat_mult, materials = cached
        jobs = jobs if jobs > 0 else 1
        base_runs, extra = divmod(runs, jobs)
        out: dict[int, int] = {}
        for material_id, base_qty in materials:
            qty = (jobs - extra) * industry.required_quantity(
                base_runs, base_qty, me, mat_mult
            )
            if extra:
                qty += extra * industry.required_quantity(
                    base_runs + 1, base_qty, me, mat_mult
                )
            out[material_id] = qty
        return out

    return draw_of


# ---------------------------------------------------------------------------
# Phase 7.6: install check — can the planned jobs be installed from stock?
# ---------------------------------------------------------------------------


def final_return(
    ref, settings, type_id: int, price, chain_cost
) -> float | None:
    """A final's return on cost — net proceeds per unit (after sell-side
    fees, the Profit views' figure) minus the vertically-integrated chain
    cost, over that chain cost — from its plan-time sell quote and chain
    cost. None when the final is unpriced or its chain cost is unknown /
    zero: such a final ranks after every priced one. Primitives, not a
    PlanItem, so the run page can restate the figure from a persisted
    row (install priority is explained by it)."""
    if price is None or chain_cost is None or chain_cost <= 0:
        return None
    info = ref.type_info(type_id)
    net = costing.net_proceeds_per_hull(
        price,
        info.freight_volume,
        settings,
        capital=costing.is_capital_priced(ref, type_id),
        freight_exempt=costing.freight_out_exempt(type_id),
    )
    return (net - chain_cost) / chain_cost


def _final_return(ref, settings, snapshot: Snapshot, item: PlanItem):
    """The final's sell reference is the snapshot's sell quote where one
    was supplied (the web route passes ledger.final_quote's figure: the
    hub quote for sub-capitals, the capital structure's SELL quote for
    capital-class hulls, which Jita never quotes), else the row's own
    plan-time price."""
    price = snapshot.sell_quotes.get(item.type_id, item.price_snapshot)
    return final_return(
        ref, settings, item.type_id, price, item.unit_chain_cost
    )


def _packed_draw(draw_of, item: PlanItem, runs: int, per_job: int) -> dict[int, int]:
    """What `runs` runs draw when installed the way a short item IS
    installed (user ruling 2026-09-09): full jobs of `per_job` runs and
    one last job with the remainder — a short last job overrules the
    plan's whole-copy / uniform-job rounding, so nothing installable
    waits for a full batch."""
    if runs <= 0:
        return {}
    full, remainder = divmod(runs, per_job)
    out = dict(draw_of(item, full * per_job, full)) if full else {}
    if remainder:
        for m, qty in draw_of(item, remainder, 1).items():
            out[m] = out.get(m, 0) + qty
    return out


def _uniform_jobs(runs: int, per_job: int) -> tuple[int, int]:
    """(jobs, runs per job) for an INTERMEDIATE installing `runs` runs the
    way Phase 7 sizes it (user ruling 2026-09-09): the jobs its plan's
    runs-per-job count needs, every job the same length, the per-job
    count rounded UP — so jobs × per-job may exceed `runs` by up to
    jobs − 1 (the overbuild nets off next cycle, like the plan's own).
    The install check judges the draw at THAT total, so where the
    round-up does not fit the stock it settles on the largest uniform
    count that does."""
    if runs <= 0:
        return 0, 0
    jobs = -(-runs // per_job)
    return jobs, -(-runs // jobs)


def install_draw_of(draw_of, item: PlanItem) -> dict[int, int]:
    """The draw of a row's INSTALL figures at the packing they describe:
    the plan's own split when every planned run installs, uniform jobs
    when install_per_job × install_jobs == install_runs, otherwise full
    jobs plus a remainder job. What the check guarantees fits — tests
    and audits recompute it from the persisted row."""
    runs, jobs = item.install_runs or 0, item.install_jobs or 0
    if runs <= 0:
        return {}
    if runs >= item.runs_allocated:
        return draw_of(item, item.runs_allocated, item.jobs_allocated)
    per_job = item.install_per_job or -(
        -item.runs_allocated // max(1, item.jobs_allocated)
    )
    if per_job * jobs == runs:
        return draw_of(item, runs, jobs)
    return _packed_draw(draw_of, item, runs, per_job)


_UNLIMITED = 10**18
# install_limited_by sentinel: the slot pool, not an input, stopped the job
# (the startable jobs of a pool can never exceed it).
_LIMITED_BY_SLOTS = -1


def _type_known(ref, type_id: int) -> bool:
    """False for a type the reference data does not hold (the MILP tests'
    synthetic contenders): the rationing has nothing to say about what
    it consumes, so it neither cuts it nor backfills it."""
    try:
        ref.type_info(type_id)
    except KeyError:
        return False
    return True


@dataclass
class _Rationing:
    """What one rationing pass decided (the install check's core, shared
    with the stock-aware slot backfill and the alchemy pass): per
    consumer the startable runs / jobs / runs-per-job and the binding
    input, per final its priority and return, per consumed material the
    planned draw, the availability and what is LEFT after the startable
    jobs draw. ``left(m)`` answers for materials no planned job consumes
    too (their availability, untouched)."""

    startable_runs: dict = field(default_factory=dict)
    startable_jobs: dict = field(default_factory=dict)
    per_job: dict = field(default_factory=dict)
    limited_by: dict = field(default_factory=dict)
    priority: dict = field(default_factory=dict)
    returns: dict = field(default_factory=dict)
    draw: dict = field(default_factory=dict)
    available: dict = field(default_factory=dict)
    remaining: dict = field(default_factory=dict)
    available_of: object = None

    def left(self, m: int) -> int:
        if m in self.remaining:
            return self.remaining[m]
        return self.available_of(m)


def _fuel_block_bought(ref, item: PlanItem, snapshot: Snapshot, finals) -> bool:
    """A BUILT fuel block with a price on record: Phase 7 buys whatever
    this cycle's jobs draw beyond its stock (user ruling 2026-09-12 —
    direct reactions take their fuel first, alchemy runs in the slots
    left), so at allocation time its supply is unlimited, like a raw
    input's. Unpriced, it stays stock-limited: nothing can be bought."""
    if not item.buildable or item.type_id in finals:
        return False
    try:
        group = ref.type_info(item.type_id).group_id
    except KeyError:
        return False
    return (
        group in config.FUEL_BLOCK_GROUPS
        and snapshot.price(item.type_id) is not None
    )


def _allocation_availability(conn, ref, merged: dict[int, PlanItem], snapshot: Snapshot):
    """available_of(type_id) at ALLOCATION time (Phases 6–6.5), before
    the buys are sized: a raw input is bought just-in-time for whatever
    is allocated (unlimited), so is an intermediate the market beats
    outright (Phase 7 buys its whole deficit) and a priced built fuel
    block (Phase 7 buys its shortfall, 2026-09-12); any other buildable
    is what is on hand and in flight plus the units the market already
    beat (market_buy_qty) plus the fallback buy Phase 7 gives its
    uncovered need (_fallback_buy_of). Finals are never bought."""
    finals = {p["final_product_type_id"] for p in store.active_pipelines(conn)}

    def available_of(m: int) -> int:
        row = merged.get(m)
        if row is None:
            return snapshot.on_hand.get(m, 0) + snapshot.in_progress.get(m, 0)
        if not row.buildable:
            return _UNLIMITED
        if _fuel_block_bought(ref, row, snapshot, finals):
            # Phase 7 buys a built fuel block's shortfall just in time.
            return _UNLIMITED
        if (
            m not in finals
            and row.build_savings_per_unit is not None
            and row.build_savings_per_unit <= 0
        ):
            return _UNLIMITED
        available = row.on_hand_qty + row.in_progress_qty + row.market_buy_qty
        # What its jobs (and its alchemy) will not cover, Phase 7 buys
        # where a market exists — a capacity loser's fallback, capped at
        # the rungs the market holds (the same sizing as _finalize) —
        # and those bought units are there for its consumers too.
        if m not in finals and snapshot.price(m) is not None:
            available += _fallback_buy_of(ref, finals, row)
        return available

    return available_of


def _exact_total(ref, finals: set, item: PlanItem) -> bool:
    """Phase 7 never overbuilds a final or an exact-quantity ship: their
    last job runs short instead of the uniform round-up."""
    if item.type_id in finals:
        return True
    try:
        info = ref.type_info(item.type_id)
    except KeyError:
        return False
    return (
        info.category_id == config.CATEGORY_SHIP
        and info.group_id in config.EXACT_QTY_SHIP_GROUPS
    )


def _sized_runs(ref, finals: set, item: PlanItem, jobs: int) -> int:
    """The runs Phase 7 will allocate to `jobs` jobs of the item (its
    sizing rule, mirrored — review 2026-09-10): full windows for a
    saturating reaction; the plan's total capped at the windows for a
    final or an exact-quantity ship; for everything else that figure
    rounded UP to a uniform per-job count across ALL the jobs."""
    if jobs <= 0 or item.max_runs_per_job <= 0:
        return 0
    try:
        saturating = _saturating_reaction(ref, item)
    except KeyError:
        saturating = False
    if saturating:
        return jobs * item.max_runs_per_job
    runs = min(item.total_runs_needed, jobs * item.max_runs_per_job)
    if runs > 0 and not _exact_total(ref, finals, item):
        runs = -(-runs // jobs) * jobs
    return runs


def _fallback_buy_of(
    ref, finals: set, row: PlanItem, extra_jobs: int = 0, extra_output: int = 0
) -> int:
    """The units Phase 7 will buy for a priced, non-final buildable's
    uncovered need (its allocated jobs — plus `extra_jobs` more — sized
    as Phase 7 sizes them, and the alchemy output aimed at that need —
    plus `extra_output` more — cover the rest), capped at the rungs the
    market holds. Output that replaced the market-beaten share
    (`alchemy_buy_qty`) is credited there, never here too."""
    covered = min(
        row.total_runs_needed,
        _sized_runs(ref, finals, row, row.jobs_allocated + extra_jobs),
    ) * row.portion_size
    uncovered = (
        row.total_runs_needed * row.portion_size
        - covered
        - (row.alchemy_output_qty - row.alchemy_buy_qty)
        - extra_output
    )
    if uncovered <= 0:
        return 0
    if row.market_fallback_qty is None:
        return uncovered
    return min(uncovered, row.market_fallback_qty)


def _final_availability(merged: dict[int, PlanItem], snapshot: Snapshot):
    """available_of(type_id) once every buy is sized (Phase 7.6): on hand
    + in-flight output + this cycle's purchases (compressed-covered share
    included) less the units no stored sell order held."""

    def available_of(m: int) -> int:
        row = merged.get(m)
        if row is None:
            return snapshot.on_hand.get(m, 0) + snapshot.in_progress.get(m, 0)
        return (
            row.on_hand_qty
            + row.in_progress_qty
            + row.recommended_buy_qty
            - row.unfilled_qty
            + row.compressed_covered_qty
        )

    return available_of


def _ration(conn, ref, merged: dict[int, PlanItem], snapshot: Snapshot, available_of) -> _Rationing:
    """The install check's core (Phase 7.6, v1.27.1), also run at
    allocation time: which of the plan's jobs can be installed from what
    is there, and how.

    Every row holding runs — or, before Phase 7 has sized runs, jobs —
    is a CONSUMER; each of its materials is available at
    ``available_of(m)``. A material whose planned draw exceeds that is
    SHORT and the consumers are rationed:

    * Pipeline FINALS first, in order of return on cost (unpriced last,
      finals whose chain cost is understated by unpriced inputs after
      every fully priced one): each in turn takes the most runs its
      remaining inputs can feed (binary search — a job's draw is
      monotonic in its runs), leaving the rest to the next.
    * INTERMEDIATES (alchemy installs included) then share what remains
      in PROPORTION: progressive filling raises one fraction of planned
      runs for every consumer together until a material runs out, freezes
      that material's consumers at that fraction and carries on with the
      others — so the consumers of a scarce material all install the same
      share of their plan, a consumer bound tighter by another material
      leaves its unused share to its siblings, and nothing is cut for a
      material it never uses. The fractions become whole runs (floored),
      the exact per-job rounding is re-checked and a run trimmed from the
      largest drawer wherever it still overshoots, then runs are handed
      back while they fit.

    Packing (user rulings 2026-09-09): an INTERMEDIATE installs uniform
    jobs with the per-job count rounded up when the inputs allow, else
    the largest uniform count that fits (_uniform_jobs); an
    exact-quantity ship or a saturating reaction installs full jobs at
    the plan's runs per job plus ONE last job with the remainder
    (_packed_draw); every feasibility test judges the draw at that
    packing, and the full plan draws as Phase 7 split it."""
    settings = store.get_settings(conn)
    draw_of = _draw_calculator(conn, ref)
    finals = {
        p["final_product_type_id"] for p in store.active_pipelines(conn)
    }
    out = _Rationing(available_of=available_of)

    def saturating(item: PlanItem) -> bool:
        return (
            item.activity_id == config.ACTIVITY_REACTION
            and ref.type_info(item.type_id).group_id
            not in config.NON_SATURATING_REACTION_GROUPS
        )

    # Planned runs / jobs per consumer: Phase 7's figures once it has
    # run; before it (allocation time) the runs its jobs will carry.
    R: dict[int, int] = {}
    J: dict[int, int] = {}
    # Ruling (g), 2026-10-31: an alchemy row's FOR-SALE jobs are optional,
    # so they are rationed after every chain consumer — the row's savings
    # jobs stay a chain consumer here, its for-sale jobs form a third pass
    # over what the chain left (below). alchemy_sale_split reads any cut
    # as the for-sale share first, so install_runs keeps one meaning.
    sale_R: dict[int, int] = {}
    sale_J: dict[int, int] = {}
    for item in merged.values():
        if not item.buildable or not _type_known(ref, item.type_id):
            continue
        if item.runs_allocated > 0:
            runs, jobs = item.runs_allocated, item.jobs_allocated
        elif item.jobs_allocated > 0 and item.max_runs_per_job > 0:
            jobs = item.jobs_allocated
            runs = (
                jobs * item.max_runs_per_job
                if saturating(item)
                else min(item.total_runs_needed, jobs * item.max_runs_per_job)
            )
        else:
            continue
        if runs <= 0:
            continue
        if item.alchemy_for_type_id is not None and item.alchemy_profit_jobs > 0:
            sale_jobs = min(jobs, item.alchemy_profit_jobs)
            sale_runs = min(runs, sale_jobs * max(1, item.max_runs_per_job))
            sale_R[item.type_id], sale_J[item.type_id] = sale_runs, max(1, sale_jobs)
            runs, jobs = runs - sale_runs, jobs - sale_jobs
            if runs <= 0:
                continue
        R[item.type_id], J[item.type_id] = runs, max(1, jobs)
    consumers = [merged[t] for t in R]
    if not consumers and not sale_R:
        return out

    def per_job(item: PlanItem) -> int:
        # The plan's own runs per job (Phase 7: intermediates uniform,
        # finals' last job short) — the job count a short item's runs
        # need, and the length of a ship's / reaction's full jobs.
        return -(-R[item.type_id] // J[item.type_id])

    def jobs_for(item: PlanItem, runs: int) -> int:
        if runs <= 0:
            return 0
        if runs >= R[item.type_id]:
            return J[item.type_id]
        return -(-runs // per_job(item))

    def uniform(item: PlanItem) -> bool:
        # Phase 7's own sizing rule: intermediates run uniform jobs with
        # the per-job count rounded up; exact-quantity ships (finals,
        # capitals, freighters, jump freighters) and saturating reactions
        # do not — their last job runs short.
        info = ref.type_info(item.type_id)
        exact_total = item.type_id in finals or (
            info.category_id == config.CATEGORY_SHIP
            and info.group_id in config.EXACT_QTY_SHIP_GROUPS
        )
        return not saturating(item) and not exact_total

    def draw(item: PlanItem, runs: int) -> dict[int, int]:
        # The full plan draws as Phase 7 split it (_planned_consumption's
        # figure). Anything less installs the way Phase 7 sizes that
        # item: an intermediate as uniform jobs with the per-job count
        # rounded up — so `runs` may install as a few more, the
        # feasibility tests judge THAT draw, and where the round-up does
        # not fit they settle on the largest uniform count that does; an
        # exact-quantity ship or a saturating reaction as full jobs plus
        # a short last job.
        full = R[item.type_id]
        if runs >= full:
            return draw_of(item, full, J[item.type_id])
        if uniform(item):
            jobs, each = _uniform_jobs(runs, per_job(item))
            return draw_of(item, min(full, jobs * each), jobs)
        return _packed_draw(draw_of, item, runs, per_job(item))

    def stamp(item: PlanItem, runs: int) -> None:
        # The install figures at the packing draw() judged.
        full = R[item.type_id]
        t = item.type_id
        if runs >= full:
            out.startable_runs[t] = full
            out.startable_jobs[t] = J[t]
            out.per_job[t] = per_job(item)
        elif uniform(item):
            jobs, each = _uniform_jobs(runs, per_job(item))
            out.startable_runs[t] = min(full, jobs * each)
            out.startable_jobs[t] = jobs
            out.per_job[t] = each if jobs else per_job(item)
        else:
            out.startable_runs[t] = runs
            out.startable_jobs[t] = jobs_for(item, runs)
            out.per_job[t] = per_job(item)

    planned = {c.type_id: draw(c, R[c.type_id]) for c in consumers}
    materials = set()
    for d in planned.values():
        materials.update(d)
    for m in materials:
        out.available[m] = available_of(m)
        out.draw[m] = sum(planned[c.type_id].get(m, 0) for c in consumers)
    remaining = dict(out.available)

    # --- finals: highest return first ---------------------------------
    for c in consumers:
        if c.type_id in finals:
            out.returns[c.type_id] = _final_return(ref, settings, snapshot, c)
    # Unpriced finals last; before them, finals whose chain cost is
    # UNDERSTATED by unpriced inputs (raw leaves, datacores, relics or
    # decryptors priced at 0 — the row's 'N unpriced' badge): their
    # return reads too high, so they rank after every fully priced final
    # rather than take scarce stock on a figure the badge disowns
    # (review 2026-09-09).
    ranked_finals = sorted(
        (c for c in consumers if c.type_id in finals),
        key=lambda c: (
            out.returns[c.type_id] is None,
            c.savings_unpriced_inputs > 0,
            -(out.returns[c.type_id] or 0.0),
            c.depth,
            c.name,
        ),
    )
    for rank, item in enumerate(ranked_finals, 1):
        out.priority[item.type_id] = rank

    def fits(item: PlanItem, runs: int) -> bool:
        return all(
            qty <= remaining.get(m, 0) for m, qty in draw(item, runs).items()
        )

    def binding(item: PlanItem, runs: int) -> int | None:
        # The material that stops the next run — the one most over.
        over = [
            (qty - remaining.get(m, 0), m)
            for m, qty in draw(item, runs + 1).items()
            if qty > remaining.get(m, 0)
        ]
        return max(over)[1] if over else None

    for item in ranked_finals:
        full = R[item.type_id]
        if fits(item, full):
            runs = full
        else:
            lo, hi = 0, full - 1
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if fits(item, mid):
                    lo = mid
                else:
                    hi = mid - 1
            runs = lo
        stamp(item, runs)
        out.limited_by[item.type_id] = None if runs == full else binding(item, runs)
        for m, qty in draw(item, runs).items():
            remaining[m] -= qty

    # --- intermediates: the same share of their plan, per material ----
    inter = [c for c in consumers if c.type_id not in finals]
    frac: dict[int, float] = {}
    limited_by: dict[int, int | None] = {}
    active = {c.type_id: c for c in inter}
    while active:
        # Per material: what the frozen consumers already took, and the
        # planned draw of the still-active ones. The material with the
        # least room per unit of active draw binds first.
        best_f, best_m = 1.0, None
        for m in materials:
            weight = sum(planned[t].get(m, 0) for t in active)
            if weight <= 0:
                continue
            taken = sum(
                planned[t].get(m, 0) * f
                for t, f in frac.items()
            )
            room = remaining.get(m, 0) - taken
            f = max(0.0, room / weight)
            if f < best_f:
                best_f, best_m = f, m
        if best_m is None:
            for t in list(active):
                frac[t], limited_by[t] = 1.0, None
            break
        for t in [t for t in active if planned[t].get(best_m, 0) > 0]:
            frac[t], limited_by[t] = best_f, best_m
            del active[t]
    runs_of = {
        c.type_id: min(R[c.type_id], _floor(frac[c.type_id] * R[c.type_id]))
        for c in inter
    }
    # Whole runs and per-job rounding: trim until every material fits.
    while True:
        exact: dict[int, int] = {}
        for c in inter:
            for m, qty in draw(c, runs_of[c.type_id]).items():
                exact[m] = exact.get(m, 0) + qty
        over = [
            (exact[m] - remaining.get(m, 0), m)
            for m in exact
            if exact[m] > remaining.get(m, 0)
        ]
        if not over:
            break
        _excess, m = max(over)
        drawers = [
            c for c in inter
            if runs_of[c.type_id] > 0 and draw(c, runs_of[c.type_id]).get(m, 0) > 0
        ]
        if not drawers:
            break  # cannot happen: a positive draw needs positive runs
        victim = max(
            drawers, key=lambda c: draw(c, runs_of[c.type_id]).get(m, 0)
        )
        runs_of[victim.type_id] -= 1
        limited_by[victim.type_id] = m
    # Flooring left slack: hand whole runs back, the most-cut consumer
    # first, while they fit — so the figure is maximal, not just safe.
    while True:
        added = False
        for c in sorted(
            inter,
            key=lambda c: (runs_of[c.type_id] / R[c.type_id], c.name),
        ):
            runs = runs_of[c.type_id]
            if runs >= R[c.type_id]:
                continue
            before = draw(c, runs)
            after = draw(c, runs + 1)
            if all(
                exact.get(m, 0) - before.get(m, 0) + qty <= remaining.get(m, 0)
                for m, qty in after.items()
            ):
                for m, qty in after.items():
                    exact[m] = exact.get(m, 0) - before.get(m, 0) + qty
                runs_of[c.type_id] = runs + 1
                added = True
        if not added:
            break
    for c in inter:
        runs = runs_of[c.type_id]
        stamp(c, runs)
        out.limited_by[c.type_id] = (
            None if runs >= R[c.type_id] else limited_by.get(c.type_id)
        )
        for m, qty in draw(c, runs).items():
            remaining[m] -= qty

    # --- for-sale alchemy jobs: what the chain left (ruling (g)) --------
    # The same progressive filling as the intermediates, over the for-sale
    # runs alone, against the stock the chain consumers left. A row's
    # chain part and for-sale part add up on the row (install_per_job stays
    # the formula's runs per job: a saturating reaction installs full jobs
    # plus one short one); a mixed row names the for-sale part's binding
    # material only when its chain part installed whole.
    if sale_R:
        sale_items = [merged[t] for t in sale_R]

        def sale_draw(item: PlanItem, runs: int) -> dict[int, int]:
            full = sale_R[item.type_id]
            if runs >= full:
                return draw_of(item, full, sale_J[item.type_id])
            return _packed_draw(draw_of, item, runs, max(1, item.max_runs_per_job))

        sale_planned = {c.type_id: sale_draw(c, sale_R[c.type_id]) for c in sale_items}
        for d in sale_planned.values():
            for m, qty in d.items():
                if m not in out.available:
                    out.available[m] = available_of(m)
                    remaining[m] = out.available[m]
                out.draw[m] = out.draw.get(m, 0) + qty
        sale_frac: dict[int, float] = {}
        sale_limited: dict[int, int | None] = {}
        active = {c.type_id: c for c in sale_items}
        while active:
            best_f, best_m = 1.0, None
            for m in {m for d in sale_planned.values() for m in d}:
                weight = sum(sale_planned[t].get(m, 0) for t in active)
                if weight <= 0:
                    continue
                taken = sum(sale_planned[t].get(m, 0) * f for t, f in sale_frac.items())
                f = max(0.0, (remaining.get(m, 0) - taken) / weight)
                if f < best_f:
                    best_f, best_m = f, m
            if best_m is None:
                for t in list(active):
                    sale_frac[t], sale_limited[t] = 1.0, None
                break
            for t in [t for t in active if sale_planned[t].get(best_m, 0) > 0]:
                sale_frac[t], sale_limited[t] = best_f, best_m
                del active[t]
        sale_runs = {t: min(sale_R[t], _floor(sale_frac[t] * sale_R[t])) for t in sale_R}
        while True:
            exact: dict[int, int] = {}
            for c in sale_items:
                for m, qty in sale_draw(c, sale_runs[c.type_id]).items():
                    exact[m] = exact.get(m, 0) + qty
            over = [
                (exact[m] - remaining.get(m, 0), m)
                for m in exact if exact[m] > remaining.get(m, 0)
            ]
            if not over:
                break
            _excess, m = max(over)
            drawers = [
                c for c in sale_items
                if sale_runs[c.type_id] > 0 and sale_draw(c, sale_runs[c.type_id]).get(m, 0) > 0
            ]
            if not drawers:
                break
            victim = max(drawers, key=lambda c: sale_draw(c, sale_runs[c.type_id]).get(m, 0))
            sale_runs[victim.type_id] -= 1
            sale_limited[victim.type_id] = m
        # Flooring left slack: hand whole runs back, the most-cut share
        # first, while they fit — the same progressive filling as the
        # intermediates, so the figure is maximal, not just safe
        # (review 2026-10-31).
        while True:
            added = False
            for c in sorted(
                sale_items,
                key=lambda c: (sale_runs[c.type_id] / sale_R[c.type_id], c.name),
            ):
                runs = sale_runs[c.type_id]
                if runs >= sale_R[c.type_id]:
                    continue
                before = sale_draw(c, runs)
                after = sale_draw(c, runs + 1)
                if all(
                    exact.get(m, 0) - before.get(m, 0) + qty <= remaining.get(m, 0)
                    for m, qty in after.items()
                ):
                    for m, qty in after.items():
                        exact[m] = exact.get(m, 0) - before.get(m, 0) + qty
                    sale_runs[c.type_id] = runs + 1
                    added = True
            if not added:
                break
        for c in sale_items:
            t = c.type_id
            runs = sale_runs[t]
            total = out.startable_runs.get(t, 0) + runs
            per = max(1, c.max_runs_per_job)
            out.startable_runs[t] = total
            out.startable_jobs[t] = -(-total // per) if total > 0 else 0
            out.per_job[t] = per
            if runs < sale_R[t] and out.limited_by.get(t) is None:
                out.limited_by[t] = sale_limited.get(t)
            for m, qty in sale_draw(c, runs).items():
                remaining[m] -= qty
    out.remaining = remaining
    return out


def _install_check(conn, ref, merged: dict[int, PlanItem], snapshot: Snapshot):
    """Phase 7.6 (v1.27.1): verify the plan's jobs against what is
    actually there to feed them once every buy is sized, and stamp what
    to install now — _ration over _final_availability: on hand +
    in-flight output + this cycle's purchases (compressed-covered share
    included) less the units no stored sell order held. This cycle's own
    build output is never available (a stage's jobs feed NEXT cycle's
    consumers — that one-cycle lag is the pipeline) nor is the alchemy
    route's composite (it needs a reprocess after the job).

    install_runs / install_jobs / install_per_job, install_limited_by
    (the binding material; None when every planned run installs),
    install_priority / install_return on finals, and install_draw_qty /
    install_short_qty on consumed rows are the result. The run page's
    job tables, section stats and slot stats show THESE as the jobs to
    run; the plan's own sizing and buys stand underneath (tooltips and
    the Chain tab). Since the stock-aware backfill (Phase 6), the plan's
    job count may exceed a pool — the startable jobs never do.

    "On hand" here includes a raw's hangar-ore credit (v1.29 revision 6,
    ruling R3: plan_index_run plans against the ESI hangar plus what the
    hangar's compressed ore reprocesses into), so this check — and the
    stock-aware backfill, which reads the same snapshot — treats that
    ore as startable input. True once it is reprocessed; the manual
    reprocess stands between the two, as it does for alchemy's
    unrefined credit."""
    for item in merged.values():
        item.install_runs = None
        item.install_jobs = None
        item.install_per_job = None
        item.install_limited_by = None
        item.install_priority = None
        item.install_return = None
        item.install_draw_qty = None
        item.install_short_qty = None
    r = _ration(conn, ref, merged, snapshot, _final_availability(merged, snapshot))
    for t, runs in r.startable_runs.items():
        item = merged[t]
        item.install_runs = runs
        item.install_jobs = r.startable_jobs[t]
        item.install_per_job = r.per_job[t]
        item.install_limited_by = r.limited_by.get(t)
    # The pool is a hard limit on what can START, whatever the plan
    # lists: the stock-aware backfill (Phase 6) hands slots of jobs
    # that could not start at allocation time to others, and a job can
    # become startable later (a loser's fallback buy sized in Phase 7
    # differs a little from the allocation-time estimate). Where a
    # pool's startable jobs exceed it, trim backfilled jobs first, then
    # the lowest-savings intermediates, finals last — one job at a
    # time, the last (shortest) job of the item first — and name the
    # pool as what stopped them, unless an input already did.
    for activity_id in (config.ACTIVITY_MANUFACTURING, config.ACTIVITY_REACTION):
        pool = snapshot.slots_available.get(activity_id, 0)
        rows = [
            merged[t]
            for t in r.startable_runs
            if merged[t].activity_id == activity_id
        ]
        over = sum(i.install_jobs or 0 for i in rows) - pool
        if over <= 0:
            continue
        finals = {
            p["final_product_type_id"] for p in store.active_pipelines(conn)
        }
        def cut(item: PlanItem) -> None:
            last = item.install_runs - (item.install_jobs - 1) * item.install_per_job
            item.install_runs -= max(1, last)
            item.install_jobs -= 1
            # Only claim the pool where nothing else already bound the
            # row: overwriting a short input's type id lost the one
            # thing the user could act on (buy it), and blamed the
            # pool for a row stock had already cut (review
            # 2026-09-10). A row cut by both keeps the input.
            if item.install_limited_by is None:
                item.install_limited_by = _LIMITED_BY_SLOTS

        # Ruling (g), 2026-10-31: for-sale alchemy jobs are optional, so
        # they yield their lines first — the row still holding for-sale
        # jobs with the least profit per slot loses one job at a time —
        # before the classes below. alchemy_sale_split reads a cut as the
        # for-sale share first, so the hold and the Sell in Jita panel
        # follow.
        if any(i.alchemy_profit_jobs > 0 for i in rows):
            routes = ref.alchemy_routes()
            yield_ = store.get_settings(conn).alchemy_reprocess_yield

            def sale_jobs_left(i: PlanItem) -> int:
                return (i.install_jobs or 0) - max(0, i.jobs_allocated - i.alchemy_profit_jobs)

            def profit_per_slot(i: PlanItem) -> float:
                route = routes.get(i.alchemy_for_type_id)
                out_per_job = (
                    _floor(i.max_runs_per_job * route.composite_qty * yield_) if route else 0
                )
                return (
                    (i.alchemy_sale_net_unit or 0.0) - (i.alchemy_route_unit_cost or 0.0)
                ) * out_per_job

            while over > 0:
                candidates = [
                    i for i in rows if i.alchemy_profit_jobs > 0 and sale_jobs_left(i) > 0
                ]
                if not candidates:
                    break
                cut(min(candidates, key=lambda i: (profit_per_slot(i), i.name)))
                over -= 1
        order = sorted(
            rows,
            key=lambda i: (
                2 if i.type_id in finals else 0 if i.backfilled_jobs else 1,
                (i.build_savings_per_unit or 0.0) * i.portion_size * i.max_runs_per_job,
                i.name,
            ),
        )
        for item in order:
            while over > 0 and (item.install_jobs or 0) > 0:
                cut(item)
                over -= 1
            if over <= 0:
                break
    for t, rank in r.priority.items():
        merged[t].install_priority = rank
        merged[t].install_return = r.returns.get(t)
    for m, total in r.draw.items():
        row = merged.get(m)
        if row is None:
            continue
        row.install_draw_qty = total
        row.install_short_qty = max(0, total - r.available[m])


def _finalize(conn, ref, merged: dict[int, PlanItem], snapshot: Snapshot):
    me_te = store.me_te_resolver(conn)
    class_settings = store.get_class_settings(conn)
    final_products = {
        p["final_product_type_id"] for p in store.active_pipelines(conn)
    }

    for item in merged.values():
        if item.recommended_action != "build":
            continue
        saturating_reaction = (
            item.activity_id == config.ACTIVITY_REACTION
            and ref.type_info(item.type_id).group_id
            not in config.NON_SATURATING_REACTION_GROUPS
        )
        if saturating_reaction:
            # A slot allocated to a reaction always runs the full cycle
            # window, even if that overshoots the deficit. Hybrid polymers
            # and molecular-forged materials are exempt — they size to the
            # deficit like manufactured items.
            item.runs_allocated = item.jobs_allocated * item.max_runs_per_job
        else:
            # Every job of an INTERMEDIATE runs the SAME count: round the
            # per-job runs up so jobs are uniform (slight overbuild nets
            # off next cycle; ceil(runs/jobs) never exceeds
            # max_runs_per_job). Finals and exact-quantity ships never
            # overbuild — their extra hulls would never net off (finals
            # ignore stock by design), and the round-up broke the
            # batch/BPC-rounded total — so their last job runs short
            # (decision 2026-08-20).
            item.runs_allocated = min(
                item.total_runs_needed,
                item.jobs_allocated * item.max_runs_per_job,
            )
            exact_total = item.type_id in final_products or (
                ref.type_info(item.type_id).category_id == config.CATEGORY_SHIP
                and ref.type_info(item.type_id).group_id
                in config.EXACT_QTY_SHIP_GROUPS
            )
            if item.jobs_allocated > 0 and not exact_total:
                per_job = -(-item.runs_allocated // item.jobs_allocated)
                item.runs_allocated = per_job * item.jobs_allocated
        item.recommended_build_qty = item.runs_allocated * item.portion_size

        # Composite output expected from this cycle's alchemy jobs counts
        # toward coverage — a direct job displaced by the alchemy pass is
        # not a capacity shortfall. Output that replaced the market-beaten
        # share is credited against that purchase below, not here as well
        # (a split row can hold both, 2026-09-12).
        shortfall_qty = (
            (item.total_runs_needed - item.runs_allocated) * item.portion_size
            - (item.alchemy_output_qty - item.alchemy_buy_qty)
        )
        if shortfall_qty > 0:
            # An intermediate denied slots because the market undercuts its
            # build cost is a deliberate buy, not a capacity shortage.
            # Finals are never market-preferred (they are built to sell);
            # any shortfall of theirs is a real capacity loss.
            market_preferred = (
                item.build_savings_per_unit is not None
                and item.build_savings_per_unit <= 0
                and item.type_id not in final_products
            )
            item.capacity_limited = not market_preferred
            # Flip the loser's shortfall to purchase — but only where a
            # market actually exists, and NEVER for a pipeline final
            # (decision 2026-08-21: buying your own product is not an
            # action; a starved final stays flagged unmet).
            if (
                snapshot.price(item.type_id) is not None
                and item.type_id not in final_products
            ):
                buyable = shortfall_qty
                if not market_preferred and item.market_fallback_qty is not None:
                    # v1.26: a capacity shortfall can only be bought
                    # from rungs the market actually holds (the ones
                    # dearer than building, plus the cheap ones a
                    # saturating row's clamp declined — _market_split);
                    # beyond them it is unmet.
                    buyable = min(shortfall_qty, item.market_fallback_qty)
                if buyable > 0:
                    item.recommended_buy_qty = buyable
        if item.market_buy_qty > 0:
            # v1.26: the units the market beat the build cost on, less
            # whatever the alchemy route now supplies for them (user
            # ruling 2026-09-11). `alchemy_buy_qty` counts only the
            # output aimed at bought units, so the build shortfall above
            # never credits the same output twice.
            item.recommended_buy_qty += max(
                0, item.market_buy_qty - item.alchemy_buy_qty
            )
        if item.recommended_buy_qty > 0:
            item.recommended_action = (
                "both" if item.recommended_build_qty > 0 else "buy"
            )

    # What this cycle's ALLOCATED jobs will actually consume, per material.
    consumption = _planned_consumption(conn, ref, merged)

    # Raw inputs buy just-in-time: what the allocated jobs consume, plus the
    # purchase margin, net of stock. No jobs consuming it -> nothing bought.
    settings = store.get_settings(conn)
    margin_mult = 1.0 + settings.input_purchase_margin

    # A BUILT fuel block short of this cycle's draw (user ruling
    # 2026-09-12): its own jobs deliver next cycle and a reaction without
    # fuel cannot start, so the shortfall — the allocated jobs' draw less
    # stock, in-flight output and what the row already buys — is bought
    # just in time, for direct reactions and alchemy alike. Exactly the
    # shortfall, no purchase margin: a stockpile at target (steady state)
    # buys nothing. Its jobs still refill the stockpile for next cycle.
    for item in merged.values():
        if not _fuel_block_bought(ref, item, snapshot, final_products):
            continue
        short = (
            consumption.get(item.type_id, 0)
            - item.on_hand_qty
            - item.in_progress_qty
            - item.recommended_buy_qty
        )
        if short > 0:
            item.recommended_buy_qty += short
            item.recommended_action = (
                "both" if item.recommended_build_qty > 0 else "buy"
            )
    for item in merged.values():
        if item.buildable:
            continue
        # _ceil, not math.ceil: 100 × 1.05 is 105.00000000000001 in
        # binary, and a raw ceil bought one unit too many (review
        # 2026-09-05, the finding A5 guard applied here too).
        item.target_stock_qty = _ceil(
            consumption.get(item.type_id, 0) * margin_mult
        )
        item.deficit_qty = max(
            0,
            item.target_stock_qty - item.on_hand_qty - item.in_progress_qty,
        )
        item.recommended_buy_qty = item.deficit_qty
        item.recommended_action = "buy" if item.deficit_qty > 0 else None

    # Low stock: project stock past this run and test against the next run's
    # expected minimum. Buildables only — raw inputs are just-in-time by
    # design now, so a near-empty raw stockpile is intended, not a warning.
    # Suppressed until a pipeline has at least one EXECUTED run behind it
    # (every stage legitimately reads low while priming). v1.5 made run
    # execution the truth signal; the finished_batch table this used to
    # read is dormant Phase-8 machinery nothing writes any more.
    primed = {
        row["pipeline_id"]
        for row in conn.execute(
            "SELECT DISTINCT a.pipeline_id FROM index_run_item_pipeline a "
            "JOIN index_run_item i USING (index_run_item_id) "
            "JOIN index_run r USING (index_run_id) "
            "WHERE r.status = 'complete'"
        )
    }
    for item in merged.values():
        if not item.buildable:
            continue
        if not any(p in primed for p in item.pipeline_share):
            continue
        stock = item.on_hand_qty + item.in_progress_qty
        if item.type_id in final_products:
            # Revision 7: a final's wave installed this cycle counts as
            # made even once delivered and sold — wave_credit +
            # free_stock, i.e. max(stock, wave_credit) — or a wave
            # installed, delivered and sold before the next ESI update
            # would read as low stock (it builds 0 more, holds 0).
            credit, _left, free_stock = _final_wave(ref, item)
            stock = credit + free_stock
        projected = (
            stock
            + item.recommended_build_qty
            + item.recommended_buy_qty
            + item.alchemy_output_qty
            - consumption.get(item.type_id, 0)
        )
        # Review 2026-09-05 (finding A3 residual): the loop prorates a
        # stage's target by its ACTIVE consumers, so a stage nobody builds
        # for this cycle (target 0) must not read as low stock; a partly
        # drawn stage is judged against its prorated target, never above
        # one cycle's need.
        if projected < min(item.cycle_need_qty, item.target_stock_qty):
            item.low_stock = True

    # v1.5: snapshot the per-unit install fee for every buildable, planned
    # jobs or not (a stock-covered item still needs a fee on record for
    # runs that cost against this one).
    for item in merged.values():
        if not item.buildable:
            continue
        setting = class_settings.get(item.item_class, industry.NPC_STATION)
        eiv = sum(
            base_qty * (snapshot.adjusted(material_id) or 0.0)
            for material_id, base_qty in ref.materials(
                item.blueprint_id, item.activity_id
            )
        )
        cost_mult = industry.build_multiplier(
            ref, setting, item.activity_id, "cost"
        )
        item.unit_install_fee = (
            industry.job_install_cost(
                eiv, setting, cost_mult,
                scc_surcharge=settings.industry_scc_surcharge,
            )
            / item.portion_size
        )


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def _sourcing_pass(
    conn, ref, merged: dict[int, PlanItem], snapshot: Snapshot
) -> float | None:
    """Phase 7.5 (v1.25): price every purchase by walking its sell ladders
    and, for the raw minerals / moon materials / gas, consider COMPRESSED
    ore / moon ore / gas instead (reprocessed at the asserted yields, less
    the reprocessing tax).

    Fill pricing (2026-09-05, superseding the 2026-08-22 "best price +
    flag, never a fill price" and "no order splitting" rules): each bought
    item's direct quantity is filled from the cheapest LANDED rungs of the
    Jita and structure ladders together (costing.fill_merged — the greedy
    walk is the per-item optimum), so a buy may split across venues. Units
    beyond every stored rung are priced at the last rung walked; they are
    attributed to the hub ONLY when its stored ladder was truncated at
    config.HUB_LADDER_MAX_RUNGS (the book continues past what was stored),
    otherwise they are UNSOURCED — no venue, no Multibuy line, counted in
    unfilled_qty for the 'N unsourced' badge (ruling R5 / contract C4,
    2026-09-05). An item whose only ladder is the structure's still
    competes against the cached Jita quote, standing in as one unbounded
    synthetic hub rung (finding A2); an item with no ladder and no hub
    quote keeps its single quote untouched, and a ladder with no
    positive-volume rung counts as absent (finding A11). With
    price_source != 'sell' no sell ladder was ever pulled for the buy
    side: the pass leaves every Phase 1 quote alone (contract C6 — market
    returns empty ladders; guarded here too).

    Compressed candidates enter one LP (HiGHS) together with the raws'
    own rungs: a column per rung (bounded by its remaining volume, costed
    landed; ore and moon ore rungs carry the reprocessing tax on every
    output's value, gas rungs none — `tax_of`) and a
    remainder column at the raw's marginal landed price. Surplus outputs
    are worth nothing to the LP (only demanded raws have rows), so it can
    never buy ore for minerals nobody needs. Chosen compressed types round
    UP to whole reprocessing batches, are re-filled on their venue's
    ladder, and survive only while their landed cost stays strictly below
    the landed direct cost of the units they displace — the MOST expensive
    direct units, valued as direct_cost(D) − direct_cost(D − q) on the
    merged walk (a tie goes to the raw). Covered raws keep their demand
    figures, drop their direct buy to the remainder, and carry a blended
    landed `effective_unit_cost` the realized costing prices them at.
    Hangar compressed stock never enters this pass: since v1.29 revision
    6 (ruling R3) plan_index_run has already credited it to the raws it
    reprocesses into, so it lowered `bought` before the pass ran, and
    the ore rows the pass adds never net hangar ore (their on_hand_qty
    stays 0 — nothing counts twice). The pass prices only the ore the
    plan BUYS. Returns the landed ISK the compressed buys saved, None
    when none stood."""
    settings = store.get_settings(conn)
    # v1.26: per-venue ladders through the shared lookup — a 'min_sell'
    # / 'max_buy' venue is one unbounded synthetic rung at its quote, so
    # the walk below prices it at the best order for any quantity (the
    # 2026-09-05 C6 guard is subsumed: a buy-side hub has no ladder,
    # only its quote, and a structure ladder can never undercut it
    # unless it really is cheaper landed).
    ladders = _LadderLookup(snapshot, settings, ref)
    rates = ladders.rates
    finals = {p["final_product_type_id"] for p in store.active_pipelines(conn)}

    ladders_of = ladders.ladders_of
    has_ladder = ladders.has_ladder
    direct_fill = ladders.direct_fill

    bought = {
        item.type_id: item.recommended_buy_qty
        for item in merged.values()
        if item.recommended_buy_qty > 0
        and item.alchemy_for_type_id is None
        and item.type_id not in finals
        and not item.compressed_outputs
    }

    # --- the compressed candidates (three raw groups) -------------------
    yields = {
        "ore": settings.compressed_ore_yield,
        "gas": settings.compressed_gas_yield,
    }
    tax = max(0.0, settings.compressed_reprocess_tax)

    def tax_of(source) -> float:
        # Refining ore and moon ore pays the facility's reprocessing
        # tax; decompressing gas is untaxed in the client (user,
        # 2026-09-06), so a gas candidate carries no tax term.
        return tax if source.kind == "ore" else 0.0
    demand: dict[int, int] = {}
    landed_raw: dict[int, float] = {}  # single-quote landed price
    # The toggles pick which compressed TYPES are candidates (those
    # yielding a raw of an enabled group); every demanded raw of the three
    # groups still counts and gets covered by whatever the candidates
    # yield (user ruling 2026-09-05: moon ore on / minerals off still
    # covers the Pyerite a moon ore yields).
    groups = settings.compressed_groups()
    if groups and any(y > 0 for y in yields.values()):
        for item in merged.values():
            if (
                item.buildable
                or item.type_id not in bought
                or ref.type_info(item.type_id).group_id
                not in config.COMPRESSED_SOURCE_GROUPS
            ):
                continue
            price = _landed_price(ref, settings, snapshot, item.type_id)
            if price is None:
                continue
            demand[item.type_id] = item.recommended_buy_qty
            landed_raw[item.type_id] = price

    def direct_cost(type_id: int, qty: int) -> float:
        """Landed cost of buying `qty` units of a raw direct: the merged
        walk when it has a ladder, its single quote otherwise."""
        if qty <= 0:
            return 0.0
        if has_ladder(type_id):
            return direct_fill(type_id, qty).landed_cost
        return qty * landed_raw[type_id]

    def displaced_value(type_id: int, qty: int, already: int = 0) -> float:
        """What covering `qty` more units of a raw saves: the cost of its
        most expensive direct units, `already` units being covered by
        other compressed buys."""
        total = demand[type_id]
        return direct_cost(type_id, total - already) - direct_cost(
            type_id, total - already - qty
        )

    def marginal_landed(type_id: int) -> float:
        """The raw's remainder price: its deepest rung landed (≥ every
        rung), or the single quote when it has no ladder."""
        hub, structure = ladders_of(type_id)
        rungs = costing.merged_rungs(
            hub, structure, rates[store.BUY_VENUE_HUB],
            rates[store.BUY_VENUE_STRUCTURE], ref.type_info(type_id).freight_volume,
        )
        return rungs[-1][0] if rungs else landed_raw[type_id]

    def output_price(m: int) -> float:
        # Demanded raws at their landed quote; any other output at its
        # cached landed price, 0 when unpriced (the tax basis).
        if m in landed_raw:
            return landed_raw[m]
        return _landed_price(ref, settings, snapshot, m) or 0.0

    sources = {
        c: s
        for c, s in ref.compressed_sources_for(demand, groups).items()
        if yields.get(s.kind, 0.0) > 0 and c not in merged
    } if demand else {}

    chosen: dict[int, dict] = {}
    covered: dict[int, int] = {r: 0 for r in demand}
    used: dict[int, dict[int, int]] = {}
    if sources:
        raw_ids = list(demand)
        raw_index = {r: i for i, r in enumerate(raw_ids)}
        # Each raw's own direct columns: its merged rungs (capped at the
        # demand) plus one remainder column at its marginal landed price.
        direct_cols: list[tuple[int, float, float | None]] = []  # raw, cost, bound
        for r in raw_ids:
            hub, structure = ladders_of(r)
            taken = 0
            for landed, _price, volume, _venue in costing.merged_rungs(
                hub, structure, rates[store.BUY_VENUE_HUB],
                rates[store.BUY_VENUE_STRUCTURE], ref.type_info(r).freight_volume,
            ):
                if taken >= demand[r]:
                    break
                volume = min(volume, demand[r] - taken)
                direct_cols.append((r, landed, float(volume)))
                taken += volume
            direct_cols.append((r, marginal_landed(r), None))
        coeff: dict[int, dict[int, float]] = {}
        value_bounds: dict[int, float] = {}
        per_unit_tax: dict[int, float] = {}
        caps: dict[int, int] = {}
        for c, source in sources.items():
            y = yields[source.kind]
            coeff[c] = {
                r: source.per_unit(r, y) for r in raw_ids if source.per_unit(r, y) > 0
            }
            if not coeff[c]:
                continue
            # The most a unit of this type can be worth: every useful
            # output at its raw's marginal (remainder) landed price.
            value_bounds[c] = sum(a * marginal_landed(r) for r, a in coeff[c].items())
            per_unit_tax[c] = tax_of(source) * sum(
                source.per_unit(m, y) * output_price(m) for m, _q in source.outputs
            )
            caps[c] = max(_ceil(demand[r] / a) for r, a in coeff[c].items())

        # v1.26.1: "one market per compressed row" (ruling 2026-09-05) is
        # part of the solve now. A chosen type the LP spread over both
        # markets, or asked more of than its market holds in whole
        # batches, is PINNED to its heavier market with that market's
        # whole-batch depth as its cap, and the LP runs again so another
        # ore (or the direct raw) covers what the pin gave up — before, the
        # shortfall fell straight to the raw's direct buy and the row was
        # badged "cut short". A pin never loosens (the venue is fixed once,
        # the cap only falls), so the loop settles in at most a pass per
        # chosen type; config.COMPRESSED_LP_PASSES is the safety cap, after
        # which the last solution stands and any residue goes direct.
        pins: dict[int, tuple[str, int]] = {}  # c -> (venue, whole-batch units)

        def build_rungs():
            rungs: list[tuple[int, str, float, int, float]] = []  # c, venue, price, vol, landed
            for c in coeff:
                if not coeff[c]:
                    continue
                m3 = ref.type_info(c).freight_volume
                pin = pins.get(c)
                cap = caps[c] if pin is None else min(caps[c], pin[1])
                if cap <= 0:
                    continue
                for venue, rate in rates.items():
                    if pin is not None and venue != pin[0]:
                        continue
                    ladder = ladders.venue_ladder(venue, c)
                    if not ladder:
                        continue
                    taken = 0
                    # Rows are (price, volume) or (price, volume, min_volume)
                    # since the min_volume column (contract C3, 2026-09-05).
                    for price, volume, *rest in sorted(ladder, key=lambda o: o[0]):
                        landed = price + rate * m3 + per_unit_tax[c]
                        if landed >= value_bounds[c] or taken >= cap:
                            break  # ascending: nothing further can beat direct
                        volume = min(int(volume), cap - taken)
                        if volume <= 0:
                            continue
                        if rest and int(rest[0] or 1) > volume:
                            # The order's minimum fill exceeds what this
                            # candidate could ever take from it: not buyable
                            # here (the re-fill below enforces the same rule
                            # through costing.fill_ladder).
                            continue
                        rungs.append((c, venue, price, volume, landed))
                        taken += volume
            return rungs

        def solve(rungs):
            # min Σ cost·x  s.t.  Σ direct_r + Σ_k a_{c(k),r} x_k ≥ D_r.
            n_direct, n_rung = len(direct_cols), len(rungs)
            cost = np.array(
                [col[1] for col in direct_cols] + [rung[4] for rung in rungs]
            )
            rows_i, cols_i, vals = [], [], []
            for j, (r, _cost, _bound) in enumerate(direct_cols):
                rows_i.append(raw_index[r]); cols_i.append(j); vals.append(-1.0)
            for k, (c, _venue, _price, _vol, _landed) in enumerate(rungs):
                for r, a in coeff[c].items():
                    rows_i.append(raw_index[r]); cols_i.append(n_direct + k); vals.append(-a)
            a_ub = coo_matrix(
                (vals, (rows_i, cols_i)), shape=(len(raw_ids), n_direct + n_rung)
            ).tocsr()
            b_ub = -np.array([float(demand[r]) for r in raw_ids])
            bounds = [(0, col[2]) for col in direct_cols] + [
                (0, float(rung[3])) for rung in rungs
            ]
            result = linprog(
                cost, A_ub=a_ub, b_ub=b_ub, bounds=bounds, method="highs"
            )
            if not result.success:
                # Review 2026-09-05 (finding A10): the compressed
                # substitution is an optimisation on top of a plan that
                # is already complete — a solver breakdown must not abort
                # the run. Log it, choose nothing, and let every raw
                # fill-price direct below (unlike the slot MILP, whose
                # failure would silently flip the whole pool to buys).
                log.warning(
                    "compressed sourcing LP failed (%s): planning the run "
                    "with direct purchases only", result.message,
                )
                return None
            return result.x[n_direct:]

        def whole_batches(ladder, portion: int, units: int) -> int:
            """Units a fill of `units` can take off `ladder`, floored to
            whole batches (the min_volume rule applies, as in the re-fill)."""
            return (costing.fill_ladder(ladder, units).units // portion) * portion

        takes: dict[int, dict[str, float]] = {}
        rungs = build_rungs()
        # One pin per candidate type is the settling bound when every
        # market fills what it holds; a min-volume order can lower a
        # pinned cap more than once, so the loop runs to the larger of
        # config.COMPRESSED_LP_PASSES and one pass per candidate plus one.
        max_passes = max(config.COMPRESSED_LP_PASSES, len(coeff) + 1)
        for _pass in range(max_passes):
            takes = {}
            if not rungs:
                break
            x = solve(rungs)
            if x is None:
                break
            for k, (c, venue, _price, _vol, _landed) in enumerate(rungs):
                if x[k] > 1e-9:
                    takes.setdefault(c, {})
                    takes[c][venue] = takes[c].get(venue, 0.0) + float(x[k])
            changed = False
            for c, by_venue in takes.items():
                total = sum(by_venue.values())
                if total < 0.5:
                    continue
                portion = sources[c].portion_size
                venue = max(by_venue, key=by_venue.get)
                ladder = ladders.venue_ladder(venue, c)
                wanted = _ceil(total / portion) * portion
                fillable = whole_batches(ladder, portion, wanted)
                if len(by_venue) > 1 or fillable < wanted:
                    # The cap is what the market fills AT the wanted
                    # quantity, not its whole-ladder depth: an order whose
                    # minimum volume exceeds a fill's remainder is
                    # unfillable there (contract C3), so a deeper book is
                    # no promise the wanted quantity can be taken (refute
                    # lane, 2026-09-07). A type the market fills in full
                    # keeps the whole depth so the re-solve may grow it.
                    cap = (
                        whole_batches(ladder, portion, 10**15)
                        if fillable >= wanted else fillable
                    )
                    pin = (venue, min(cap, pins[c][1]) if c in pins else cap)
                    if pins.get(c) != pin:
                        pins[c] = pin
                        changed = True
            if not changed:
                break
            rungs = build_rungs()
        else:
            log.debug(
                "compressed sourcing: %d passes without settling — keeping "
                "the last solution", max_passes,
            )

        if takes:
            # What the LP's continuous takes cover of each raw, for the
            # partly-wanted-batch test below (other types' fractions are
            # themselves rounded later — an approximation, like the LP).
            covered_lp = {
                r: sum(
                    coeff[c2][r] * sum(by.values())
                    for c2, by in takes.items() if r in coeff[c2]
                )
                for r in raw_ids
            }
            # Round each chosen type up to whole batches on its (now single)
            # market and re-fill it there for the real cost.
            for c, by_venue in takes.items():
                total = sum(by_venue.values())
                if total < 0.5:
                    continue
                source = sources[c]
                venue = max(by_venue, key=by_venue.get)
                ladder = ladders.venue_ladder(venue, c)
                portion = source.portion_size
                m3 = ref.type_info(c).freight_volume

                def settle(batches: int):
                    """Re-fill `batches` whole batches, shrinking until
                    the market fills the whole quantity — a smaller fill
                    can run short again on a min-volume order (refute
                    lane, 2026-09-07). (0, None) when nothing fills."""
                    while batches > 0:
                        fill = costing.fill_ladder(ladder, batches * portion)
                        if fill.units >= batches * portion:
                            return batches, fill
                        batches = fill.units // portion
                    return 0, None

                batches = _ceil(total / portion)
                # What the LP wanted in whole batches, persisted as
                # compressed_wanted_qty. Since the re-solve (v1.26.1) the
                # pins keep it within what the market fills, so it equals
                # the buy unless the pass cap was hit; rows planned before
                # may exceed the buy (the compressed tooltip states it).
                wanted_qty = batches * portion
                batches, fill = settle(batches)
                if batches <= 0:
                    continue
                if batches * portion > total + 1e-9:
                    # The last batch is only partly wanted: the LP asked for
                    # `frac` units of it and the rest is surplus, worth
                    # nothing (decision 2026-09-05). Buy that batch only
                    # when it costs less than the direct units the wanted
                    # part displaces — the dearest units of each raw's
                    # remaining direct buy, priced by the merged fill
                    # (the survivor loop's displaced_value, at the LP's
                    # coverage). Before (v1.25–v1.26.0) every chosen type
                    # rounded up unconditionally; the re-solve made it
                    # visible: a 0.22-unit gap another ore was asked to
                    # cover bought a 300,000 ISK batch to displace 780 ISK
                    # of direct Tritanium (refute lane, 2026-09-07).
                    frac = total - (batches - 1) * portion
                    value = 0.0
                    for r, a in coeff[c].items():
                        need = _ceil(demand[r] - (covered_lp[r] - a * frac))
                        if need <= 0:
                            continue  # over-covered without this fraction
                        delta = min(_ceil(a * frac), need)
                        value += direct_cost(r, need) - direct_cost(r, need - delta)
                    prev_cost = (
                        costing.fill_ladder(ladder, (batches - 1) * portion).cost
                        if batches > 1 else 0.0
                    )
                    batch_cost = (fill.cost - prev_cost) + portion * (
                        rates[venue] * m3 + per_unit_tax[c]
                    )
                    log.debug(
                        "compressed sourcing: %s last batch %s — %.2f of %d "
                        "units wanted, batch %.0f ISK vs %.0f ISK displaced",
                        ref.type_info(c).name,
                        "dropped" if batch_cost > value else "kept",
                        frac, portion, batch_cost, value,
                    )
                    if batch_cost > value:
                        batches, fill = settle(batches - 1)
                        if batches <= 0:
                            continue
                        # A deliberate round-down: the plan wants exactly
                        # this many, so the record says so.
                        wanted_qty = batches * portion
                qty = batches * portion
                y = yields[source.kind]
                batch_outputs = {
                    m: source.batch_output(batches, m, y)
                    for m, _q in source.outputs
                }
                # The reprocessing tax this pick pays: EVERY output of the
                # source at its landed value, taxed (`tax_of` returns 0.0
                # for gas — decompressing is untaxed in the client). Kept
                # as its own term so the v1.29 Buy tab can re-price the ore
                # from what the user actually paid and leave the tax
                # standing: it is a function of the outputs, not the price.
                tax_isk = tax_of(source) * sum(
                    out * output_price(m) for m, out in batch_outputs.items()
                )
                chosen[c] = {
                    "source": source,
                    "venue": venue,
                    "qty": qty,
                    "wanted_qty": wanted_qty,
                    "fill": fill,
                    "landed_cost": fill.cost + rates[venue] * m3 * qty + tax_isk,
                    "tax_isk": tax_isk,
                    "outputs": batch_outputs,
                    # The true ladder depth (rows may carry a third
                    # min_volume element since contract C3).
                    # None for a synthetic rung (v1.26 'min_sell' /
                    # 'max_buy' basis: the book's depth is not known).
                    "ladder_units": (
                        None if ladders.synthetic(venue, c)
                        else sum(int(o[1]) for o in ladder)
                    ),
                }

            # Allocate coverage cheapest-first; drop the worst offender of
            # the strict-cheaper rule and redo until every survivor earns
            # its place. A candidate's value is what its units displace on
            # top of every other survivor's coverage (each judged last in).
            def allocate() -> tuple[dict, dict, dict]:
                cov = {r: 0 for r in raw_ids}
                use: dict[int, dict[int, int]] = {}
                order = sorted(
                    chosen,
                    key=lambda c: chosen[c]["landed_cost"]
                    / max(
                        1e-9,
                        sum(
                            out * marginal_landed(m)
                            for m, out in chosen[c]["outputs"].items()
                            if m in demand
                        ),
                    ),
                )
                for c in order:
                    use[c] = {}
                    for m, out in chosen[c]["outputs"].items():
                        if m not in demand:
                            continue
                        take = min(out, demand[m] - cov[m])
                        if take > 0:
                            use[c][m] = take
                            cov[m] += take
                value = {
                    c: sum(
                        displaced_value(m, q, cov[m] - q) for m, q in use[c].items()
                    )
                    for c in chosen
                }
                return cov, use, value

            while chosen:
                covered, used, value = allocate()
                worst, worst_ratio = None, 1.0
                for c in chosen:
                    ratio = (
                        chosen[c]["landed_cost"] / value[c]
                        if value[c] > 0 else float("inf")
                    )
                    if ratio >= worst_ratio:
                        worst, worst_ratio = c, ratio
                if worst is None:
                    break
                del chosen[worst]
            if not chosen:
                covered = {r: 0 for r in raw_ids}
                used = {}

    # --- apply the compressed coverage ------------------------------------
    saving = None
    if chosen:
        saving = 0.0
        alloc: dict[int, float] = {}
        for c, pick in chosen.items():
            # Each compressed buy's landed cost is split across the demand
            # it covers pro rata by displaced value; leftovers carry none.
            per_m = {
                m: displaced_value(m, q, covered[m] - q) for m, q in used[c].items()
            }
            total_value = sum(per_m.values())
            # v1.29: the shares travel with the pick so the ore's PlanItem
            # (built in the second loop below, where `per_m` is out of
            # scope — contract review A6) can persist exactly what was
            # used. All zeros when nothing was displaced; never normalised.
            shares = {
                m: (v / total_value if total_value > 0 else 0.0)
                for m, v in per_m.items()
            }
            pick["alloc"] = shares
            for m, share in shares.items():
                alloc[m] = alloc.get(m, 0.0) + pick["landed_cost"] * share
            saving -= pick["landed_cost"]
        for r in demand:
            item = merged[r]
            if covered[r] <= 0:
                continue
            direct = demand[r] - covered[r]
            saving += direct_cost(r, demand[r]) - direct_cost(r, direct)
            # v1.29: the direct remainder's landed ISK is persisted beside
            # the blend so the Buy tab's re-blend can swap either half out
            # (the raw's own purchase lines replace this term, an ore's
            # replace the allocated one) without re-deriving plan prices.
            item.direct_landed_isk = direct_cost(r, direct)
            item.effective_unit_cost = (
                item.direct_landed_isk + alloc.get(r, 0.0)
            ) / demand[r]
            item.compressed_covered_qty = covered[r]
            item.recommended_buy_qty = direct
            item.recommended_action = "buy" if direct > 0 else None
            bought[r] = direct
        for c, pick in chosen.items():
            source = pick["source"]
            merged[c] = PlanItem(
                type_id=c,
                name=ref.type_info(c).name,
                item_class=industry.classify_item(ref, c, None),
                depth=max((merged[m].depth for m in used[c]), default=0),
                merged_min_qty=0,
                target_stock_qty=pick["qty"],
                deficit_qty=pick["qty"],
                recommended_action="buy",
                recommended_buy_qty=pick["qty"],
                price_snapshot=pick["fill"].average,
                buy_venue=pick["venue"],
                compressed_outputs=tuple(
                    (m, out, used[c].get(m, 0))
                    for m, out in pick["outputs"].items()
                ),
                compressed_ladder_units=pick["ladder_units"],
                compressed_wanted_qty=pick["wanted_qty"],
                compressed_fill_orders=(
                    None if ladders.synthetic(pick["venue"], c)
                    else pick["fill"].orders
                ),
                compressed_alloc=dict(pick["alloc"]),
                compressed_landed_isk=pick["landed_cost"],
                compressed_tax_isk=pick["tax_isk"],
            )

    # --- fill-price every direct buy ---------------------------------------
    for type_id, qty in bought.items():
        if qty <= 0 or not has_ladder(type_id):
            continue
        item = merged[type_id]
        fill = direct_fill(type_id, qty)
        hub_qty, hub_cost = fill.hub_units, fill.hub_cost
        structure_qty, structure_cost = fill.structure_units, fill.structure_cost
        unfilled = fill.unfilled
        if unfilled and fill.remainder_venue is not None:
            # Contract C4 / ruling R5 (2026-09-05): units beyond the stored
            # ladders fold into a venue ONLY when the fill names one (a
            # Jita ladder truncated at the pull cap — the real book goes
            # on); they stay at the last rung walked. Otherwise they are
            # unsourced: no market held them at plan time, so they stay
            # in the row's quantity and price blend but in no venue's
            # Multibuy line, and unfilled_qty badges the row 'N unsourced'.
            extra = unfilled * (fill.marginal_price or 0.0)
            if fill.remainder_venue == store.BUY_VENUE_STRUCTURE:
                structure_qty += unfilled
                structure_cost += extra
            else:
                hub_qty += unfilled
                hub_cost += extra
            unfilled = 0
        item.hub_buy_qty = hub_qty
        item.hub_fill_price = hub_cost / hub_qty if hub_qty else None
        # v1.26: a synthetic rung is the market's best order for any
        # quantity, not a count of orders walked.
        item.hub_fill_orders = (
            None if ladders.synthetic(store.BUY_VENUE_HUB, type_id)
            else fill.hub_orders
        )
        item.structure_buy_qty = structure_qty
        item.structure_fill_price = (
            structure_cost / structure_qty if structure_qty else None
        )
        item.structure_fill_orders = (
            None if ladders.synthetic(store.BUY_VENUE_STRUCTURE, type_id)
            else fill.structure_orders
        )
        item.unfilled_qty = unfilled
        item.unfilled_price = fill.marginal_price if unfilled else None
        if fill.raw_average is not None:
            # Never null a quote the fill could not improve on (finding
            # A11: nothing walkable on any ladder keeps the Phase 1 price).
            item.price_snapshot = fill.raw_average
        # The venue follows the FILLED units alone; an item nothing filled
        # (every unit unsourced) keeps its Phase 1 venue.
        if hub_qty and structure_qty:
            venue = store.BUY_VENUE_SPLIT
        elif structure_qty:
            venue = store.BUY_VENUE_STRUCTURE
        elif hub_qty:
            venue = store.BUY_VENUE_HUB
        else:
            venue = item.buy_venue
        if venue in (store.BUY_VENUE_STRUCTURE, store.BUY_VENUE_SPLIT):
            # Finding A16: the region-wide provenance belonged to the hub
            # quote the fill just moved off (in whole or in part).
            item.price_region_wide = False
        item.buy_venue = venue
        # The Phase 1 depth figure described the single-quote choice; the
        # fill supersedes it.
        item.structure_units_cheaper = None
    return saving


def _invention_pass(
    conn, ref, merged: dict[int, PlanItem], snapshot: Snapshot
) -> dict[int, dict]:
    """v1.22, run ONCE after the convergence loop: persist each
    invention-enabled pipeline's invention VINTAGE — the skill-applied
    probability, invented stats, per-attempt input prices and fees, and
    cost_per_run — for lag costing and the run's profit view.

    Since v1.23 this pass adds NOTHING to the plan items: sizing,
    purchasing and copy jobs live on the live Invention tab
    (invention_stockpile), which targets the BPC stockpile from CURRENT
    stock rather than any index run. Every resolving pipeline gets a row
    — a final the slot pool starved to zero runs included (review
    2026-09-01: without it the executed run's profit view fell back to
    the manual bpc line, the very figure invention ignores)."""
    configs = _invention_configs(conn, ref)
    if not configs:
        return {}
    settings = store.get_settings(conn)
    class_settings = store.get_class_settings(conn)
    rows: dict[int, dict] = {}
    for pipeline_id, (pipeline, source, decryptor) in configs.items():
        if pipeline["final_product_type_id"] not in merged:
            continue
        cost = costing.invention_cost(
            ref, settings, class_settings, source, decryptor,
            price_of=lambda t: _landed_price(ref, settings, snapshot, t),
            adjusted_of=snapshot.adjusted,
        )
        rows[pipeline_id] = {
            "pipeline_id": pipeline_id,
            "t1_blueprint_id": source.t1_blueprint_id,
            "decryptor_type_id": decryptor.type_id if decryptor else None,
            "probability": cost.probability,
            "invented_me": cost.me,
            "invented_te": cost.te,
            "runs_per_copy": cost.runs_per_copy,
            "datacores": json.dumps(
                [[t, q, p] for t, q, p in cost.datacores]
            ),
            "decryptor_unit_price": cost.decryptor_price,
            "invention_fee_per_attempt": cost.invention_fee,
            "copy_fee_per_attempt": cost.copy_fee,
            "cost_per_run": cost.cost_per_run,
        }
    return rows


def invention_stockpile(conn, ref, snapshot: Snapshot) -> dict:
    """The live Invention tab (v1.23): per invention-enabled pipeline, a
    TARGET-based BPC stockpile netted against current stock and in-flight
    lab jobs — never persisted, recomputed on every GET.

    T2: target = ceil(cycle copies × t2_bpc_overbuild), where cycle
    copies = ceil(ceil(output_qty_per_run / portion) / runs_per_copy)
    (invariant to whole-copy batch rounding; a dual-role final consumed
    by another pipeline can be allocated more in a real run — the tab
    deliberately sizes from configured output only). Stock draws from a
    SHARED per-blueprint pool of on_hand[invented blueprint type] (each
    unit ≈ one copy at the CONFIGURED runs_per_copy), then from the
    in-flight pool of activity-8 attempts converted at the CONFIGURED
    chance (floor(attempts × P) — decryptor drift between install and
    now shifts the estimate). attempts = ceil(remainder / P).

    T1 (non-relic sources): consumed = attempts; target = ceil(attempts
    × t1_bpc_overbuild); stock = stack-minus-one (the BPO assumed to sit
    with its copy stack — and unseen entirely if stored outside the
    tracked systems); in-flight = activity-5 copy runs. Pipelines
    sharing a source (Arazu AND Lachesis from Celestis) draw from ONE
    pool in pipeline_id order — never double-credited.

    Datacores/decryptors/relics: gross = attempts-scaled, netted ONCE
    across all pipelines against on_hand + in_progress (the v1.22 rule);
    buy rows carry venue RAW prices like every buy list."""
    configs = _invention_configs(conn, ref)
    settings = store.get_settings(conn)
    class_settings = store.get_class_settings(conn)
    t2_pool: dict[int, int] = {}
    t2_flight_pool: dict[int, int] = {}
    t1_pool: dict[int, int] = {}
    t1_flight_pool: dict[int, int] = {}
    t1_owners: dict[int, list[str]] = {}
    sections: list[dict] = []
    demand: dict[int, int] = {}
    for pipeline_id, (pipeline, source, decryptor) in sorted(
        configs.items()
    ):
        cost = costing.invention_cost(
            ref, settings, class_settings, source, decryptor,
            price_of=lambda t: _landed_price(ref, settings, snapshot, t),
            adjusted_of=snapshot.adjusted,
        )
        final_id = pipeline["final_product_type_id"]
        final_bp = ref.blueprint_for_product(final_id)
        portion = final_bp.portion_size if final_bp else 1
        cycle_runs = math.ceil(pipeline["output_qty_per_run"] / portion)
        cycle_copies = math.ceil(cycle_runs / cost.runs_per_copy)
        target = _ceil(cycle_copies * settings.t2_bpc_overbuild)

        bp_id = source.product_blueprint_id
        t2_pool.setdefault(bp_id, snapshot.on_hand.get(bp_id, 0))
        t2_flight_pool.setdefault(bp_id, snapshot.in_progress.get(bp_id, 0))
        from_stock = min(target, t2_pool[bp_id])
        t2_pool[bp_id] -= from_stock
        flight_attempts = t2_flight_pool[bp_id]
        flight_copies = _floor(flight_attempts * cost.probability)
        from_flight = min(target - from_stock, flight_copies)
        if from_flight:
            # Decrement in ATTEMPTS so a second pipeline sharing the
            # blueprint cannot re-credit the same in-flight jobs.
            used = min(_ceil(from_flight / cost.probability), flight_attempts)
            t2_flight_pool[bp_id] -= used
        to_invent = max(0, target - from_stock - from_flight)
        attempts = _ceil(to_invent / cost.probability) if to_invent else 0
        if attempts:
            for type_id, qty, _price in cost.datacores:
                demand[type_id] = demand.get(type_id, 0) + qty * attempts
            if decryptor is not None:
                demand[decryptor.type_id] = (
                    demand.get(decryptor.type_id, 0) + attempts
                )

        t1 = None
        if not ref.is_relic_source(source.t1_blueprint_id):
            # Everything here is in licensed RUNS: an attempt consumes one
            # run of a T1 copy, copies are made at the blueprint's max
            # runs (user decision 2026-09-01), stocked copies are assumed
            # to hold max runs each, and in-flight copy jobs credit
            # copies × licensed runs.
            t1_id = source.t1_blueprint_id
            max_runs = ref.max_runs(t1_id)
            t1_owners.setdefault(t1_id, []).append(
                (pipeline_id, pipeline["name"])
            )
            # Stack minus one: the BPO assumed among its copies.
            t1_pool.setdefault(
                t1_id,
                max(0, snapshot.on_hand.get(t1_id, 0) - 1) * max_runs,
            )
            t1_flight_pool.setdefault(
                t1_id, snapshot.in_progress.get(t1_id, 0)
            )
            t1_target = _ceil(attempts * settings.t1_bpc_overbuild)
            t1_from_stock = min(t1_target, t1_pool[t1_id])
            t1_pool[t1_id] -= t1_from_stock
            t1_from_flight = min(
                t1_target - t1_from_stock, t1_flight_pool[t1_id]
            )
            t1_flight_pool[t1_id] -= t1_from_flight
            runs_to_make = t1_target - t1_from_stock - t1_from_flight
            t1 = {
                "blueprint_id": t1_id,
                "max_runs": max_runs,
                "target": t1_target,
                "from_stock": t1_from_stock,
                "from_flight": t1_from_flight,
                "runs_to_make": runs_to_make,
                # copy JOBS to install, each at max runs
                "to_make": math.ceil(runs_to_make / max_runs),
            }

        # Invention jobs group like copy jobs (user decision 2026-09-01):
        # a job on a T1 copy runs up to the copy's max runs, one attempt
        # per run. Relics have no T1 blueprint, so their job grouping is
        # not modeled — attempts stand alone.
        jobs = (
            math.ceil(attempts / t1["max_runs"]) if t1 and attempts else
            (0 if t1 else None)
        )
        sections.append(
            {
                "pipeline_id": pipeline_id,
                "product_name": ref.type_info(final_id).name,
                "t1_name": ref.type_info(source.t1_blueprint_id).name,
                "is_relic": ref.is_relic_source(source.t1_blueprint_id),
                "decryptor_name": decryptor.name if decryptor else None,
                "probability": cost.probability,
                "runs_per_copy": cost.runs_per_copy,
                "invented_me": cost.me,
                "invented_te": cost.te,
                "cycle_copies": cycle_copies,
                "target": target,
                "from_stock": from_stock,
                "from_flight": from_flight,
                "flight_attempts_seen": flight_attempts,
                "to_invent": to_invent,
                "attempts": attempts,
                "max_runs": t1["max_runs"] if t1 else None,
                "jobs": jobs,
                "covered": to_invent == 0,
                "t1": t1,
                "unpriced": cost.unpriced,
                "attempt_cost": cost.attempt_cost,
                "copy_fee": cost.copy_fee,
                "cost_per_run": cost.cost_per_run,
                "outlay": cost.attempt_cost * attempts,
            }
        )
    for section in sections:
        t1 = section["t1"]
        if t1 and len(t1_owners.get(t1["blueprint_id"], [])) > 1:
            # Keyed by pipeline_id, not name (a renamed SDE type would
            # list the section itself).
            t1["shared"] = [
                name
                for owner_id, name in t1_owners[t1["blueprint_id"]]
                if owner_id != section["pipeline_id"]
            ]
        elif t1:
            t1["shared"] = []

    # One netting pass across ALL pipelines' input demand, so shared
    # datacore/relic stock is never credited twice (the v1.22 rule). Like
    # every other bought input (review 2026-09-01): the Raw Material
    # Buffer inflates the need before netting, and a structure-venue buy
    # whose cheap ladder is shorter than the buy shows the rest as a Jita
    # share (v1.26.1).
    margin = settings.input_purchase_margin
    buys: list[dict] = []
    for type_id, raw_need in sorted(demand.items()):
        gross = _ceil(raw_need * (1.0 + margin))
        on_hand = snapshot.on_hand.get(type_id, 0)
        in_flight = snapshot.in_progress.get(type_id, 0)
        to_buy = max(0, gross - on_hand - in_flight)
        venue = snapshot.venue(type_id)
        units_cheaper = (
            snapshot.structure_units_cheaper.get(type_id)
            if venue == store.BUY_VENUE_STRUCTURE
            else None
        )
        buys.append(
            {
                "type_id": type_id,
                "name": ref.type_info(type_id).name,
                "gross": gross,
                "margin": margin,
                "on_hand": on_hand,
                "in_progress": in_flight,
                "to_buy": to_buy,
                "price": snapshot.price(type_id),
                "venue": venue,
                "region_wide": type_id in snapshot.region_wide,
                "structure_units_cheaper": units_cheaper,
                # The structure's ladder holds fewer units beating the Jita
                # price than the tab buys there: the venue cell shows the
                # rest as Jita and Multibuy splits the same way (v1.26.1,
                # mirroring web._buy_context.venue_split; a 'shallow' badge
                # before).
                "thin_book": (
                    units_cheaper is not None and 0 < units_cheaper < to_buy
                ),
            }
        )
    multibuy: dict[str, list[str]] = {}
    for buy in buys:
        if buy["to_buy"] <= 0:
            continue
        if buy["thin_book"]:
            cheaper = int(buy["structure_units_cheaper"])
            multibuy.setdefault(store.BUY_VENUE_STRUCTURE, []).append(
                f"{buy['name']} {cheaper}"
            )
            multibuy.setdefault(store.BUY_VENUE_HUB, []).append(
                f"{buy['name']} {buy['to_buy'] - cheaper}"
            )
            continue
        multibuy.setdefault(buy["venue"], []).append(
            f"{buy['name']} {buy['to_buy']}"
        )
    return {
        "sections": sections,
        "buys": buys,
        "buy_total": sum(
            b["to_buy"] * (b["price"] or 0.0) for b in buys
        ),
        "buys_unpriced": sum(
            1 for b in buys if b["to_buy"] > 0 and b["price"] is None
        ),
        "multibuy_hub": "\n".join(
            multibuy.get(store.BUY_VENUE_HUB, [])
        ),
        "multibuy_structure": "\n".join(
            multibuy.get(store.BUY_VENUE_STRUCTURE, [])
        ),
        "copy_jobs": [
            s
            for s in sections
            if s["t1"] and s["t1"]["to_make"] > 0
        ],
        "total_outlay": sum(s["outlay"] for s in sections),
    }


def _invention_price_ids(conn, ref) -> tuple[set[int], set[int]]:
    """(market ids, adjusted-only ids) that every CAPABLE pipeline's
    invention choices can need — chosen or not, active or not, so
    switching or enabling any choice prices immediately off the ordinary
    cache (v1.22; multi-source since 2026-08-31). Market: ALL sources'
    datacores, every relic source type itself, all decryptors.
    Adjusted-only: each source's fee EIV base (the T1 blueprint's
    manufacturing materials, or for a relic the INVENTED blueprint's —
    spelled out because a capable INACTIVE pipeline's finals never
    expand), which invention_cost prices through CCP adjusted prices
    alone: the per-type order-book pull never needs them (review
    2026-09-01 — an inactive capable pipeline's EIV materials cost ~7
    wasted order-book requests per refresh)."""
    market: set[int] = set()
    adjusted: set[int] = set()
    for pipeline in conn.execute(
        "SELECT final_product_type_id FROM pipeline"
    ):
        sources = ref.invention_sources_for_product(
            pipeline["final_product_type_id"]
        )
        if not sources:
            continue
        market.update(d.type_id for d in ref.decryptors())
        for source in sources:
            market.update(
                m
                for m, _qty in ref.materials(
                    source.t1_blueprint_id, config.ACTIVITY_INVENTION
                )
            )
            if ref.is_relic_source(source.t1_blueprint_id):
                market.add(source.t1_blueprint_id)
                eiv_blueprint = source.product_blueprint_id
            else:
                eiv_blueprint = source.t1_blueprint_id
            adjusted.update(
                m
                for m, _qty in ref.materials(
                    eiv_blueprint, config.ACTIVITY_MANUFACTURING
                )
            )
    return market, adjusted


def _add_alchemy_ids(conn, ref, ids: set[int]) -> None:
    """With alchemy enabled, routes feeding a demanded composite add their
    formula inputs, unrefined product, and recovered outputs; a
    blacklisted route adds nothing (schema 14). With alchemy for profit
    on, EVERY unblocked route joins — its composite too, whose Jita quote
    is the sale reference the profit tail judges it by."""
    settings = store.get_settings(conn)
    if settings.alchemy_enabled:
        blocked = store.alchemy_blacklist(conn)
        for route in ref.alchemy_routes().values():
            if route.composite_id in blocked:
                continue
            if route.composite_id not in ids and not settings.alchemy_for_profit:
                continue
            ids.add(route.composite_id)
            ids.add(route.unrefined_id)
            ids.update(m for m, _qty in route.recovered)
            ids.update(
                m
                for m, _qty in ref.materials(
                    route.formula.blueprint_id, route.formula.activity_id
                )
            )
    # A composite a for-sale hold still values — live, or with units
    # released without an attributable price — stays in the set whatever
    # the flags say now (review 2026-10-31 #16): the Profit tab and the
    # Ledger price those units at "today's" quote, so the quote must be
    # today's. Nothing else of the route is needed for that.
    from . import holds as _holds  # local: holds -> buying -> ledger -> engine

    for hold in _holds.load(conn, ref, settings):
        if hold.live or hold.manual_unpriced_qty or any(
            r["unit_price"] is None and r["source"] != "manual" for r in hold.releases
        ):
            ids.add(hold.composite_type_id)


def _add_compressed_ids(conn, ref, ids: set[int]) -> set[int]:
    """With compressed sourcing enabled (v1.25), every compressed ore /
    moon ore / gas that yields a demanded mineral, moon material or gas
    joins the price set (the candidates the pass may buy). Returns the
    candidates added."""
    groups = store.get_settings(conn).compressed_groups()
    if not groups:
        return set()
    # Candidates: types yielding a demanded raw of an ENABLED group.
    candidates = set(ref.compressed_sources_for(ids, groups))
    ids |= candidates
    return candidates


def compressed_candidate_ids(conn, ref) -> set[int]:
    """The compressed sourcing candidates for the active pipelines'
    demand — the types whose hub sell LADDER the price refresh persists
    and the /run path reads (empty with the toggle off)."""
    ids = set(_expand_and_merge(conn, ref))
    _add_alchemy_ids(conn, ref, ids)
    return _add_compressed_ids(conn, ref, ids)


def market_type_ids(conn, ref) -> set[int]:
    """What the per-type ORDER-BOOK refresh must pull: the active
    pipelines' demand (alchemy included) plus the invention market
    inputs and the compressed sourcing candidates — never the
    adjusted-only EIV bases."""
    ids = set(_expand_and_merge(conn, ref))
    ids |= _invention_price_ids(conn, ref)[0]
    _add_alchemy_ids(conn, ref, ids)
    _add_compressed_ids(conn, ref, ids)
    return ids


def demand_type_ids(conn, ref) -> set[int]:
    """Every type planning may price — market_type_ids plus the
    adjusted-only invention EIV bases: the cache-READ list for /run,
    Planning and the price refresh's adjusted-price store."""
    market, adjusted = _invention_price_ids(conn, ref)
    ids = set(_expand_and_merge(conn, ref)) | market
    _add_alchemy_ids(conn, ref, ids)
    _add_compressed_ids(conn, ref, ids)
    return ids | adjusted


def invention_type_ids(conn, ref) -> set[int]:
    """The Invention tab's price set — the invention inputs and their
    EIV bases, a few dozen ids rather than the whole demand set (review
    2026-09-01)."""
    market, adjusted = _invention_price_ids(conn, ref)
    return market | adjusted


# The Snapshot fields that are PRICES, keyed by type id — everything a
# plan's decisions read besides the stock, the pools and the settings.
_PRICE_MAP_FIELDS = (
    "prices", "adjusted_prices", "buy_venue", "structure_units_cheaper",
    "hub_prices", "structure_prices",
)


def price_inputs(snapshot: Snapshot, items: dict[int, PlanItem] | None = None) -> dict:
    """The price side of `snapshot` as one JSON-ready dict (user ruling
    2026-12-11): what the run's price set keeps for the run just decided
    at it, and with_price_inputs turns back. Type ids become string
    keys; the ladders keep their rungs verbatim. `sell_quotes` (the
    finals' sell reference) rides beside the buy side. `splits`: the
    build / buy splits that go with those prices — decided_splits of
    `items` (the plan just decided at `snapshot`), or with no `items`
    the ones `snapshot` already carries (an ▶ Update stock saving its
    set back keeps the splits it was decided with)."""
    return {
        "v": 1,
        "splits": (
            decided_splits(items) if items is not None
            else {str(t): list(v) for t, v in snapshot.decided_splits.items()}
        ),
        **{
            name: {str(t): v for t, v in getattr(snapshot, name).items()}
            for name in _PRICE_MAP_FIELDS
        },
        "region_wide": sorted(int(t) for t in snapshot.region_wide),
        "sell_ladders": {
            venue: {str(t): [list(rung) for rung in ladder] for t, ladder in by_type.items()}
            for venue, by_type in snapshot.sell_ladders.items()
        },
        "sell_quotes": {str(t): v for t, v in snapshot.sell_quotes.items()},
    }


def with_price_inputs(snapshot: Snapshot, saved: dict) -> tuple[Snapshot, int]:
    """(`snapshot` with its price side replaced by `saved`, the number of
    types today's prices had to stand in for) — the DECISION snapshot of
    ▶ Update stock (user ruling 2026-12-11): the stock, pools and job
    record of `snapshot` (the live one), priced as the run was last
    decided.

    Per type, never per field: a type the saved set priced (it has a
    `prices` entry) takes EVERY price field from the saved set — a field
    the set lacks for it is absent, as it was when the run was decided —
    and a type the set never priced (a pipeline added since, an input
    with no quote at the time) takes every field from today's. Two
    fields go by their OWN keys instead, so nothing the set recorded
    floats: the finals' sell quotes, and CCP's adjusted prices (the
    install-fee basis — recorded for types with no market quote too).
    The count is every type or final that took today's figure; the
    caller saves the merged set back when it is non-zero, so they are
    frozen from then on. The decided build / buy splits come back as
    Snapshot.decided_splits. An unreadable `saved` (not this format, or
    a document of the wrong shape) raises ValueError — the caller
    re-decides at today's prices and says so."""
    if not isinstance(saved, dict) or saved.get("v") != 1:
        raise ValueError("unknown price-set format")
    try:
        return _with_price_inputs(snapshot, saved)
    except (TypeError, AttributeError, KeyError) as exc:
        raise ValueError(f"malformed price set ({exc})") from exc


def _with_price_inputs(snapshot: Snapshot, saved: dict) -> tuple[Snapshot, int]:
    def ints(mapping) -> dict:
        return {int(t): v for t, v in (mapping or {}).items()}

    saved_maps = {name: ints(saved.get(name)) for name in _PRICE_MAP_FIELDS}
    frozen = set(saved_maps["prices"])
    live_only = {t for t in snapshot.prices if t not in frozen}

    merged_maps = {}
    for name in _PRICE_MAP_FIELDS:
        live = getattr(snapshot, name)
        merged_maps[name] = {
            **{t: v for t, v in live.items() if t not in frozen},
            **{t: v for t, v in saved_maps[name].items() if t in frozen},
        }
    # By its own keys: an adjusted price the set recorded stands whether
    # or not the type had a market quote then.
    merged_maps["adjusted_prices"] = {
        **{
            t: v for t, v in snapshot.adjusted_prices.items()
            if t not in saved_maps["adjusted_prices"] and t not in frozen
        },
        **saved_maps["adjusted_prices"],
    }
    region_wide = {int(t) for t in saved.get("region_wide") or () if int(t) in frozen} | {
        t for t in snapshot.region_wide if t not in frozen
    }
    saved_ladders = saved.get("sell_ladders") or {}
    sell_ladders: dict[str, dict[int, list]] = {}
    for venue in set(saved_ladders) | set(snapshot.sell_ladders):
        by_type = {
            t: ladder
            for t, ladder in snapshot.sell_ladders.get(venue, {}).items()
            if t not in frozen
        }
        for t, ladder in (saved_ladders.get(venue) or {}).items():
            if int(t) in frozen:
                by_type[int(t)] = [tuple(rung) for rung in ladder]
        sell_ladders[venue] = by_type
    saved_quotes = ints(saved.get("sell_quotes"))
    new_quotes = {t: v for t, v in snapshot.sell_quotes.items() if t not in saved_quotes}
    sell_quotes = {**new_quotes, **saved_quotes}
    splits = {}
    for t, figures in (saved.get("splits") or {}).items():
        bought, build, installed = (int(v) for v in figures)
        splits[int(t)] = (bought, build, installed)
    return (
        replace(
            snapshot,
            region_wide=region_wide,
            sell_ladders=sell_ladders,
            sell_quotes=sell_quotes,
            decided_splits=splits,
            **merged_maps,
        ),
        len(live_only | set(new_quotes)),
    )


def snapshot_from_state(
    conn, prices=None, adjusted=None, region_wide=None,
    buy_venue=None, structure_units_cheaper=None, sell_ladders=None,
    hub_prices=None, structure_prices=None, sell_quotes=None,
) -> Snapshot | None:
    """Build a Snapshot from the last persisted ESI pull plus the manual
    slot settings. Returns None if ESI has never been refreshed.
    buy_venue / structure_units_cheaper (v1.10): per-type venue provenance
    of `prices` (see Snapshot), typically from market.buy_quotes.
    sell_ladders (v1.25): the compressed candidates' per-venue ladders
    from market.sell_ladders. hub_prices (contract C5, 2026-09-05): the
    cached Jita quote per type, {type_id: price}, from
    market.cached_hub_quotes — kept beside `prices` so the sourcing pass
    can weigh a structure-only ladder against Jita.

    Slot pools are the Settings' pools, unchanged (v1.29 revision 6,
    user ruling R2 2026-09-28). This drops the 2026-08-20 rule that
    netted the pools of MULTI-CYCLE jobs still running past the next
    index run (persisted on the run since v1.27.1): the open run is now
    re-planned in place by ▶ Re-plan, mid-cycle, so jobs already
    installed this cycle drop out through stock — their output counts as
    in-progress — and subtracting them from the pool as well would count
    them twice. ESI still stores job_ends; planning no longer reads them.
    """
    state = store.latest_esi_snapshot(conn)
    if state is None:
        return None
    settings = store.get_settings(conn)
    return Snapshot(
        on_hand=state["on_hand"],
        in_progress=state["in_progress"],
        slots_available={
            config.ACTIVITY_MANUFACTURING: max(0, settings.manufacturing_slots),
            config.ACTIVITY_REACTION: max(0, settings.reaction_slots),
        },
        # `is not None`, not truthiness: a price *model* may be an empty
        # mapping subclass whose .get() computes prices (test fixtures).
        prices=prices if prices is not None else {},
        adjusted_prices=adjusted if adjusted is not None else {},
        region_wide=set(region_wide or ()),
        buy_venue=dict(buy_venue or {}),
        structure_units_cheaper=dict(structure_units_cheaper or {}),
        sell_ladders=dict(sell_ladders or {}),
        hub_prices=dict(hub_prices or {}),
        # v1.26: the structure market's quote per type at its basis.
        structure_prices=dict(structure_prices or {}),
        # v1.27.1: {final type_id: sell price} for the install check's
        # ranking (ledger.final_quote per active final — a capital hull
        # is quoted at the structure market, which `prices` never holds).
        sell_quotes=dict(sell_quotes or {}),
        character_isk=state["character_isk"],
        corporation_isk=state["corporation_isk"],
        fetched_at=state.get("fetched_at"),
        # Revision 7: copied as store read it — store.latest_esi_snapshot
        # is the one reader that normalises (the old scalar format and a
        # missing column both arrive as None: the full wave).
        job_starts=state.get("job_starts"),
    )


def _installed_this_cycle(job_starts, cycle_cut) -> dict[int, int]:
    """{type_id: units} of the jobs STARTED inside the current buying
    cycle (v1.29 revision 7, user ruling 2026-09-29; contract amendment
    6): the units of every Snapshot.job_starts pair whose start_date
    falls strictly after `cycle_cut`.

    `cycle_cut` is the moment the cycle opened — web takes it from
    buying.buying_windows: the open run's BuyWindow.lo (the greatest
    executed completed_at, else the run's opened_at / planned_start),
    or, with no open run, the newest executed window's hi — as an aware
    datetime or either text shape. Both sides are parsed with
    costing._when and compared as datetimes, NEVER as text: on the same
    day SQLite's '2026-09-25 10:00:00' sorts before ESI's
    '2026-09-25T09:30:00Z' although it is 30 minutes later. Strict `>`:
    a job started in the cut's own second belongs to the previous wave,
    as the windows' (lo, hi] do. A start that is missing or does not
    parse, or a malformed pair, counts nothing.

    {} when there is no cut (a brand-new run with no executed
    predecessor, steady state) or no record (job_starts None): the plan
    sizes the full wave. Known limits, both from the cut being a
    PC-clock click (SQLite datetime('now')) against CCP's server-clock
    start dates (amendment 7): finals of the executed cycle installed
    after Mark executed — or within the PC's clock skew of it — count as
    the NEW cycle's wave, which then plans that many fewer (the Industry
    Jobs page shows the installed count); and on the first cycle, finals
    installed before the run was first planned (opened_at) are ignored
    and planned again. Unlikely, not impossible. The planning side of
    the limit stands; on the Profit tab a late install counts once, on
    the run whose buying window holds its start — since the user's
    ruling of 2026-10-24 costing.hull_cost reads the durable industry_job
    record over the window, and the plan's started figure (which did
    count such hulls on both executed runs, review 2026-09-29) survives
    only as the fallback where the logged pulls do not cover the
    cycle."""
    cut = costing._when(cycle_cut)
    if cut is None:
        if cycle_cut is not None:
            log.warning(
                "cycle cut %r does not parse — sizing every final's "
                "full wave",
                cycle_cut,
            )
        return {}
    if not job_starts:
        return {}
    installed: dict[int, int] = {}
    for type_id, starts in job_starts.items():
        total = 0
        for pair in starts or ():
            try:
                start, units = pair
                units = int(units)
            except (TypeError, ValueError):
                continue
            when = costing._when(start)
            if when is None or when <= cut or units <= 0:
                continue
            total += units
        if total > 0:
            installed[int(type_id)] = total
    return installed


def _with_hangar_ore(conn, ref, snapshot: Snapshot) -> tuple[Snapshot, dict[int, int]]:
    """(the snapshot to plan against, {raw type_id: units credited}) —
    user ruling R3 (2026-09-28): hangar compressed ore / moon ore / gas
    counts as the raws it reprocesses into at the asserted yields
    (industry.refined_equivalents: whole batches, one floor per material,
    never ice), so ore bought but not yet refined lowers what the plan
    buys. The credit lands on a COPY's on_hand (the caller's Snapshot is
    not mutated) and the compressed units themselves stay listed: no
    reader nets a compressed type (the sourcing pass's ore rows keep
    on_hand_qty 0), so nothing counts twice. The Settings group toggles
    do not gate it — they pick what the plan may BUY."""
    settings = store.get_settings(conn)
    credit = industry.refined_equivalents(
        ref,
        {
            "ore": settings.compressed_ore_yield,
            "gas": settings.compressed_gas_yield,
        },
        snapshot.on_hand,
    )
    if not credit:
        return snapshot, {}
    on_hand = dict(snapshot.on_hand)
    for type_id, units in credit.items():
        on_hand[type_id] = on_hand.get(type_id, 0) + units
    return replace(snapshot, on_hand=on_hand), credit


def _replaceable_run(conn, index_run_id: int) -> int:
    """The run_number of `index_run_id` when it may be re-planned in
    place — it exists, it is the NEWEST run (buying.collecting_run_id's
    open run, contract review A1) and it is not executed; ValueError
    naming the reason otherwise. Reads only, so it is the fail-fast and
    the error message, never the guard: _replace_run_row re-tests the
    same conditions inside its write."""
    row = conn.execute(
        "SELECT run_number, status, "
        "(SELECT MAX(index_run_id) FROM index_run) AS newest "
        "FROM index_run WHERE index_run_id = ?",
        (index_run_id,),
    ).fetchone()
    if row is None:
        raise ValueError(f"index run {index_run_id} does not exist")
    if row["status"] == "complete":
        raise ValueError(
            f"run {row['run_number']} is executed — an executed run is "
            "never re-planned"
        )
    if row["newest"] != index_run_id:
        raise ValueError(
            f"run {row['run_number']} is not the newest run — only the "
            "open run is re-planned in place"
        )
    return int(row["run_number"])


def _insert_run_row(
    conn, run_values: dict, stock_at: str | None = None,
    require_no_open_run: bool = False,
) -> tuple[int, int]:
    """INSERT a new index_run with the per-run columns in `run_values`;
    (index_run_id, run_number). The run number is assigned inside the
    INSERT itself: a separate MAX+1 read raced concurrent /run requests
    into duplicate numbers (the UNIQUE index on run_number is the
    backstop). opened_at — when the cycle's run was FIRST planned, what
    buying.buying_windows opens its first window at (contract review
    A3) — is datetime('now'): the click that created the run.

    planned_start is the snapshot's fetched_at (`stock_at`), or now when
    there is none or it reads later than now — the SAME expression as
    _replace_run_row's (pre-release review 2026-09-30). It is
    costing._pre_plan's cut, and the usual cycle turn (Update from ESI,
    Mark executed, buy, then Plan) creates a run from a snapshot that
    predates the purchases made after Mark executed: stamping now classed
    them as stock the plan had netted. With the snapshot's time a second
    Plan from the same snapshot also leaves planned_start where it was.
    It can therefore sit before opened_at (and before the previous run's
    completed_at); the buying windows read opened_at, never it.

    require_no_open_run (review 2026-12-05; opt-in, web.run_plan's): the
    INSERT itself inserts nothing while the newest run is not executed —
    the mirror of _replace_run_row's in-write test, and for the same
    reason: a plan takes ~1.6 s, so two /run requests that both read "no
    open run" before planning each created one, two planned runs in one
    buying cycle against ruling R1. Nothing inserted → rollback +
    ValueError. Off by default: engine callers (and the tests) may stack
    planned runs on purpose."""
    columns = list(run_values)
    guard = (
        " WHERE NOT EXISTS (SELECT 1 FROM index_run WHERE status != 'complete' "
        "AND index_run_id = (SELECT MAX(index_run_id) FROM index_run))"
        if require_no_open_run else ""
    )
    cur = conn.execute(
        "INSERT INTO index_run (run_number, planned_start, opened_at, "
        f"status, {', '.join(columns)}) "
        "SELECT n, "
        "CASE WHEN ? IS NOT NULL AND ? < datetime('now') "
        "THEN ? ELSE datetime('now') END, "
        f"datetime('now'), 'planned', {', '.join('?' for _ in columns)} "
        "FROM (SELECT COALESCE(MAX(run_number), 0) + 1 AS n FROM index_run)"
        + guard,
        [stock_at, stock_at, stock_at, *(run_values[c] for c in columns)],
    )
    # rowcount before lastrowid: lastrowid is stale when nothing went in.
    if cur.rowcount != 1:
        conn.rollback()
        raise ValueError("a run was planned meanwhile")
    index_run_id = cur.lastrowid
    run_number = conn.execute(
        "SELECT run_number FROM index_run WHERE index_run_id = ?",
        (index_run_id,),
    ).fetchone()["run_number"]
    return index_run_id, run_number


def _replace_run_row(
    conn, index_run_id: int, run_values: dict, stock_at: str | None = None
) -> tuple[int, int]:
    """Steps 1-3 of an in-place re-plan (v1.29 revision 6, ruling R1;
    contract review A2), opening the caller's write transaction:

    1. the GUARDED UPDATE — planned_start := the snapshot's fetched_at
       (`stock_at`), or now when there is none or it reads later than now
       (review 2026-09-28: planned_start is costing._pre_plan's cut — a
       purchase dated at or before it counts as stock the plan netted —
       so a ▶ Plan from a stored snapshot hours old must not move the cut
       past purchases that snapshot never saw; a ▶ Re-plan right after an update
       reads the snapshot it just pulled, so its cut is that pull) — plus
       every per-run column the INSERT writes, only WHERE the run is still not
       executed AND still the newest. The test sits inside the write
       because a plan takes ~1.6 s and a Mark executed or a discard can
       land meanwhile; a check made before planning races. No row
       updated → rollback + ValueError (the reason re-read after the
       rollback). opened_at = COALESCE(opened_at, planned_start) in the
       SAME statement: SQLite evaluates every SET expression against the
       old row, so a legacy open run (NULL opened_at) keeps its original
       opening and the cycle's first buying window never moves (A3).
       run_number, status, actual_start, planned_end and completed_at
       are never written.
    2. the pipeline attribution rows, BEFORE the items they reference
       (foreign_keys = ON — web.run_delete's order);
    3. the items, then the invention vintage.

    The index_run row is UPDATEd, never deleted, so run_purchase,
    run_purchase_refine, job_link, cost_lot, finished_batch and the
    alchemy_hold rows (ON DELETE CASCADE, with their releases behind
    them — the installed for-sale pile would otherwise become chain
    stock on the next plan, review 2026-10-31 #86) keep
    pointing at it; nothing but index_run_item_pipeline references
    index_run_item_id. Written inline here (the engine owns this persist
    SQL), not as a store helper. The caller inserts the new rows under
    the same id and commits — or rolls everything back."""
    columns = list(run_values)
    cur = conn.execute(
        "UPDATE index_run SET opened_at = COALESCE(opened_at, planned_start), "
        "planned_start = CASE WHEN ? IS NOT NULL AND ? < datetime('now') "
        "THEN ? ELSE datetime('now') END, "
        f"{', '.join(f'{c} = ?' for c in columns)} "
        "WHERE index_run_id = ? AND status != 'complete' "
        "AND index_run_id = (SELECT MAX(index_run_id) FROM index_run)",
        [
            stock_at, stock_at, stock_at,
            *(run_values[c] for c in columns), index_run_id,
        ],
    )
    if cur.rowcount != 1:
        conn.rollback()
        _replaceable_run(conn, index_run_id)  # raises with the reason
        raise ValueError(f"index run {index_run_id} could not be re-planned")
    conn.execute(
        "DELETE FROM index_run_item_pipeline WHERE index_run_item_id IN "
        "(SELECT index_run_item_id FROM index_run_item WHERE index_run_id = ?)",
        (index_run_id,),
    )
    conn.execute("DELETE FROM index_run_item WHERE index_run_id = ?", (index_run_id,))
    conn.execute(
        "DELETE FROM index_run_invention WHERE index_run_id = ?", (index_run_id,)
    )
    run_number = conn.execute(
        "SELECT run_number FROM index_run WHERE index_run_id = ?",
        (index_run_id,),
    ).fetchone()["run_number"]
    return index_run_id, run_number


def plan_index_run(
    conn,
    ref,
    snapshot: Snapshot,
    persist: bool = True,
    output_qty=None,
    alchemy: bool = True,
    sourcing: bool = True,
    backfill: bool = True,
    replace_index_run_id: int | None = None,
    cycle_cut: datetime | str | None = None,
    require_no_open_run: bool = False,
    fill_snapshot: Snapshot | None = None,
    save_price_set: dict | None = None,
) -> Plan:
    """Run planning phases 2-7 (with the consumption feedback loop) and
    (optionally) persist the index run.

    fill_snapshot (user ruling 2026-12-11, ▶ Update stock): the prices
    the purchases still to make are FILLED at — Phase 7.5 alone walks its
    ladders and quotes, so what is left to buy is priced and routed at
    today's book — while every decision (Phases 4-7: build or buy, the
    slot allocation, the alchemy routes and the profit tail, and after
    the sourcing pass the route re-stamp's Phase 1 fallback and the
    install check's ranking) reads `snapshot`, which the web route builds
    from the prices the run was last decided at (with_price_inputs). Only
    its price side is read; None = one snapshot for both, the plan every
    other caller gets.

    save_price_set (same ruling; review 2026-12-11): write the run's
    price set — `snapshot`'s price side, store.write_run_price_set — in
    the SAME transaction as the plan, so a run is never left decided at
    one price set and stamped with another (saved afterwards, a failed
    save left the previous set in force and the next ▶ Update stock
    silently undid the re-plan). A dict: `stamps` (the caches' ages),
    `priced_at` (None = now; an ▶ Update stock filling gaps passes the
    set's own) and `decided` (True: record this plan's build / buy
    splits; False: keep the ones `snapshot` carries). Needs persist=True;
    None = the set is left alone. output_qty (built-scale expansion
    override, see _expand_and_merge), alchemy=False (skip the
    substitution pass regardless of the setting), sourcing=False
    (skip the v1.25 sourcing pass — fill pricing and compressed
    substitution — likewise) and backfill=False (skip the v1.27.1
    stock-aware slot backfill) are the steady-state path's seams; the
    real /run path never passes any.

    replace_index_run_id (v1.29 revision 6, user ruling R1 2026-09-28:
    one run per buying cycle, kept live) re-plans that OPEN run in place
    instead of creating a new one: same index_run_id and run_number,
    planned_start moved to the snapshot's fetched_at (now when the
    Snapshot carries none — review 2026-09-28), every per-run column the
    INSERT writes rewritten, its items / pipeline attribution / invention rows
    replaced — all in one transaction (_replace_run_row). Its status,
    opened_at (beyond a legacy run's first COALESCE), and its
    run_purchase / run_purchase_refine rows (keyed by the run id) are
    kept. The run must be the newest and not executed at the moment of
    the write, else ValueError and nothing changes. Needs persist=True.

    Hangar compressed ore (ruling R3): the ESI hangar's compressed ore /
    moon ore / gas counts as the raws it reprocesses into at the asserted
    yields (industry.refined_equivalents; never ice). The credit is
    computed once here and the plan runs against a COPY of the snapshot
    whose on_hand carries it (contract review A11), so every reader —
    Phase 4, the alchemy pass's added raw rows, the allocation-time and
    install-time availability — sees one stock figure; the caller's
    Snapshot is not mutated. Each item records the ore-derived part as
    on_hand_from_ore_qty. plan_steady_state's snapshots hold no
    compressed types, so steady state is unchanged.

    cycle_cut (v1.29 revision 7, user ruling 2026-09-29: final jobs
    started inside the current buying cycle are this cycle's wave; the
    plan sizes the rest; ▶ Re-plan re-plans the open run): the
    moment the current buying cycle opened, an aware datetime or either
    timestamp text (web passes buying.buying_windows' figure — see
    _installed_this_cycle). The Snapshot's job_starts after it become
    every row's installed_qty, stamped before Phase 4: a final builds
    only the part of its wave not yet installed (_final_wave, in Phase 4
    and the feedback loop alike) while its cycle need — every stage's
    target, the R7 proration basis — stays the full wave, and a consumer
    whose jobs are all installed still "holds jobs" for its suppliers'
    targets. So a re-plan after half the wave is installed plans the
    other half and the same intermediates; after the whole wave, no
    final runs and the intermediates unchanged (they are the next
    wave's stock). None (the default; steady state, a brand-new run
    with no executed predecessor) or a snapshot with no job_starts:
    nothing counts as installed — the full wave, the pre-revision-7
    plan. The cut's known limits are _installed_this_cycle's.

    require_no_open_run (review 2026-12-05; the /run route passes True):
    a NEW run is created only while the newest run is executed (or there
    is none), tested inside the INSERT — see _insert_run_row. Otherwise
    ValueError('a run was planned meanwhile') and nothing changes. No
    effect with replace_index_run_id or persist=False."""
    if replace_index_run_id is not None:
        if not persist:
            raise ValueError("replace_index_run_id needs persist=True")
        # Fail fast before ~1.6 s of planning. NOT the guard: a Mark
        # executed or a discard can land while the plan computes, so
        # _replace_run_row re-tests inside the write transaction.
        _replaceable_run(conn, replace_index_run_id)
    snapshot, ore_credit = _with_hangar_ore(conn, ref, snapshot)
    # Revision 7: this cycle's installs per type, from the job starts
    # after the cut — computed once, stamped on every row.
    installed = _installed_this_cycle(snapshot.job_starts, cycle_cut)
    merged = _expand_and_merge(conn, ref, output_qty)
    # Phase 3.5 (user ruling 2026-09-09): one cycle's consumption at the
    # jobs' own rounding — the target and deficit basis — and the shares
    # the feedback loop prorates by. It reads the requested wave only,
    # never installed_qty, so the cycle need stays the full wave.
    steady_shares = _cycle_need(conn, ref, merged)
    for item in merged.values():
        item.installed_qty = installed.get(item.type_id, 0)
    # User rulings 2026-10-31: the live for-sale holds hide the sale pile
    # from the composites' stock (holds.bites, anchored to the jobs ESI
    # shows installed), the profit tail's capacity is net of the reaction
    # jobs this cycle already started, and the formula's installed jobs
    # count toward the shared cap. Steady state plans with alchemy off and
    # reads none of it.
    from . import holds as _holds

    settings_ = store.get_settings(conn)
    running_reactions = 0
    installed_jobs: dict[int, int] = {}
    if alchemy and settings_.alchemy_enabled:
        running_reactions = store.running_jobs_started_after(
            conn, config.ACTIVITY_REACTION, cycle_cut
        )
        installed_jobs = {
            route.unrefined_id: store.installed_jobs_started_after(
                conn, route.unrefined_id, cycle_cut
            )
            for route in ref.alchemy_routes().values()
        }
    _apply_targets(
        conn, ref, merged, snapshot, alchemy,
        holds=_holds.bites(conn, ref, settings_) if alchemy else None,
    )
    _size_jobs(conn, ref, merged)
    _allocate_slots(conn, ref, merged, snapshot, backfill=backfill)
    sale_candidates: dict[int, dict] = {}
    if alchemy:
        _alchemy_pass(
            conn, ref, merged, snapshot,
            running_reactions=running_reactions, installed_jobs=installed_jobs,
            sale_candidates=sale_candidates,
        )
    _finalize(conn, ref, merged, snapshot)

    # Sizing feedback loop (decision 2026-08-21; iterated to convergence
    # 2026-08-28): Phase 4 estimated each stage's cycle draw as the
    # steady-state merged_min, but the allocation's ACTUAL draw differs —
    # catch-up consumers build more than one cycle's worth, saturating
    # reactions overshoot, and the game rounds materials per job. Re-size
    # supplier deficits against the allocation's real draw and re-run
    # Phases 5-7 until the deficits stop moving. A correction propagates
    # one BOM tier per pass (bom.expand layers depth strictly: every
    # consumer of a material sits shallower than it), so max buildable
    # depth passes reach the deepest supplier and one more verifies —
    # that bound is also the guard for the case with no fixed point,
    # where tiers trade the last contended slots back and forth forever:
    # the final allocation stands and low_stock / capacity_limited
    # (evaluated from it) tell the truth about any residue. Finals keep
    # Phase 4's wave rule — the requested wave less what this cycle
    # already installed (_final_wave, revision 7) — and steady state
    # converges after one correction (the single pass this loop
    # replaces).
    #
    # Review 2026-09-05: (A1) a dual-role final's COMPONENT share joins the
    # loop — corrected = wave_left + max(0, draw − free stock) (revision
    # 7; before it, requested + max(0, draw − stock − in flight)), which
    # for a single-role final (no draw) still resolves to exactly the
    # wave not yet installed. (A3, ruling R7) an intermediate's target
    # follows the consumers that actually HOLD jobs: the Phase 4
    # stockpile figure (one steady cycle × (1 + buffer)) prorated to the
    # share of its steady draw that comes from consumers with runs this
    # cycle — or, since revision 7, with jobs already started this cycle
    # (installed_qty > 0) — plus the composite extra-runs adder only
    # where the consuming composite holds jobs — so a stage whose
    # consumers all flipped to buy (or were starved of slots) is neither
    # bought nor built to a BOM target nobody draws on (no floor kept). The review's literal proposal,
    # target = ceil(realized draw × (1 + buffer)), was tried and
    # rejected: a catch-up consumer's draw is several cycles' worth, and
    # a target scaled to it COMPOUNDS down the chain (deficit ≈ 2.05 ×
    # draw per tier — from empty, a four-deep chain primed ~17 cycles of
    # fuel blocks instead of ~5) while a partly-stocked consumer's short
    # draw ended its suppliers below one cycle's consumption, breaking
    # the pipelined invariant. The stockpile is one steady cycle for the
    # consumers that build; the DEFICIT still adds the realized draw. The
    # target is stamped alongside the deficit so the persisted row keeps
    # the identity deficit = target + draw − stock − in flight the run
    # page's deficit dialog inverts.
    final_products = {
        p["final_product_type_id"] for p in store.active_pipelines(conn)
    }
    settings_ = store.get_settings(conn)
    class_settings_ = store.get_class_settings(conn)
    buffer_mult = 1.0 + settings_.stockpile_buffer
    max_passes = 1 + max(
        (i.depth for i in merged.values() if i.buildable), default=0
    )
    for _ in range(max_passes):
        draft_draw = _planned_consumption(conn, ref, merged)
        composite_extra = _composite_extra_targets(
            ref, settings_, class_settings_, merged,
            consumers_with_jobs_only=True,
        )
        revised = False
        for item in merged.values():
            if not item.buildable or item.alchemy_for_type_id is not None:
                continue
            draw = draft_draw.get(item.type_id, 0)
            if item.type_id in final_products:
                # Target stays the Phase 4 figure (the cycle's output);
                # the deficit is Phase 4's rule over the realized draw —
                # the wave not yet installed plus the component draw the
                # free stock does not cover (_final_wave, revision 7).
                _credit, wave_left, free_stock = _final_wave(ref, item)
                corrected = wave_left + max(0, draw - free_stock)
            else:
                shares = steady_shares.get(item.type_id, {})
                total_share = sum(shares.values())
                # A consumer holds jobs this cycle when it has runs left
                # to plan OR started jobs this cycle (revision 7,
                # contract amendment 3): a wave fully installed plans 0
                # runs, and without the second arm its suppliers'
                # targets — the next wave's stock — collapsed to 0 all
                # the way down the chain.
                active_share = sum(
                    units
                    for consumer_id, units in shares.items()
                    if merged[consumer_id].runs_allocated > 0
                    or merged[consumer_id].installed_qty > 0
                )
                fraction = (
                    active_share / total_share if total_share else 0.0
                )
                # Phase 4's own arithmetic at fraction 1, so a fully
                # drawn stage keeps the exact target it was given.
                item.target_stock_qty = _ceil(
                    _ceil(item.cycle_need_qty * buffer_mult) * fraction
                ) + composite_extra.get(item.type_id, 0)
                corrected = max(
                    0,
                    item.target_stock_qty
                    + draw
                    - item.on_hand_qty
                    - item.in_progress_qty,
                )
            if corrected != item.deficit_qty:
                item.deficit_qty = corrected
                revised = True
        if not revised:
            break
        for type_id in [
            t
            for t, item in merged.items()
            if item.alchemy_for_type_id is not None
            # ... and the raw formula inputs the alchemy pass added for
            # its routes: they carry no BOM demand (every expanded item
            # accumulates merged_min > 0), and left behind they persist
            # as inert target-0 rows when the re-run drops a route.
            or (not item.buildable and item.merged_min_qty == 0)
        ]:
            del merged[type_id]  # the alchemy pass re-derives its rows
        for item in merged.values():
            item.jobs_allocated = 0
            item.backfilled_jobs = 0
            item.runs_allocated = 0
            item.recommended_build_qty = 0
            item.recommended_buy_qty = 0
            item.recommended_action = None
            item.capacity_limited = False
            item.market_buy_qty = 0
            item.split_build_units = None
            item.market_fallback_qty = None
            item.low_stock = False
            item.alchemy_output_qty = 0
            item.alchemy_buy_qty = 0
            # The alchemy comparison is re-derived each pass too (a route
            # dropped later must not leave last pass's figures behind).
            item.direct_unit_cost = None
            item.alchemy_unit_cost = None
            item.build_savings_per_unit = None
            item.unit_chain_cost = None
            item.savings_unpriced_inputs = 0
            # Review 2026-09-05 (finding A7): _size_jobs skips rows whose
            # corrected deficit is zero, so their sizing figures from the
            # previous pass would otherwise persist as if jobs were still
            # planned.
            item.total_runs_needed = 0
            item.jobs_needed_unconstrained = 0
            item.max_runs_per_job = 0
            item.time_per_run = None
        _size_jobs(conn, ref, merged)
        _allocate_slots(conn, ref, merged, snapshot, backfill=backfill)
        if alchemy:
            _alchemy_pass(
                conn, ref, merged, snapshot,
                running_reactions=running_reactions, installed_jobs=installed_jobs,
                sale_candidates=sale_candidates,
            )
        _finalize(conn, ref, merged, snapshot)

    # v1.25, Phase 7.5: with the allocation converged and every buy
    # sized, fill-price every purchase on its sell ladders and re-source
    # the minerals / moon materials / gas from compressed purchases where
    # that is cheaper. Buy sizing never feeds job sizing, so this runs
    # ONCE, outside the loop (whose passes would only churn the rows).
    # User ruling 2026-12-11: ▶ Update stock fills what is left to buy at
    # today's book (fill_snapshot) while the decisions above stood at the
    # prices the run was decided at.
    compressed_saving = (
        _sourcing_pass(
            conn, ref, merged, fill_snapshot if fill_snapshot is not None else snapshot
        )
        if sourcing else None
    )
    # Ruling (f), 2026-10-31: the for-sale rows' cost of goods follows the
    # fills just priced; their choice and ranking stood at the Phase 1
    # quote. Before the install check, so the hold and the Sell in Jita
    # panel carry the re-stamped figure.
    if alchemy and sourcing:
        _restamp_route_costs(conn, ref, merged, snapshot)

    # v1.27.1, Phase 7.6: with the jobs and every buy final, check what
    # stock on hand, in-flight output and this cycle's buys can actually
    # feed, and ration the installs (finals by return, intermediates in
    # proportion). Reads the buys, so it follows the sourcing pass;
    # changes nothing the earlier phases decided.
    _install_check(conn, ref, merged, snapshot)

    # v1.22/v1.23: the invention VINTAGE is taken once the allocation has
    # converged (the pass adds nothing to the plan items).
    invention = _invention_pass(conn, ref, merged, snapshot)

    # R3: the ore-derived part of each row's netted stock. A compressed
    # ore row the sourcing pass added never nets hangar ore (its
    # on_hand_qty stays 0), so it records none either.
    for item in merged.values():
        item.on_hand_from_ore_qty = (
            0 if item.compressed_outputs else ore_credit.get(item.type_id, 0)
        )
        # Revision 7: the rows added after Phase 4 (the alchemy routes,
        # the compressed buys) get this cycle's installs too, so every
        # persisted row carries the figure (0 = none this cycle).
        item.installed_qty = installed.get(item.type_id, 0)
        # Revision 7 fix pass: the wave a final was sized against, for
        # the Industry Jobs badge and the deficit dialog (only finals
        # carry a requested share; None elsewhere).
        item.wave_qty = (
            _wave_units(ref, item) if item.requested_qty > 0 else None
        )

    if not persist:
        return Plan(
            index_run_id=None,
            run_number=store.next_run_number(conn),
            items=merged,
            invention=invention,
            compressed_saving_isk=compressed_saving,
            alchemy_sale_candidates=sale_candidates,
        )

    # Contract C2 (2026-09-05): the plan-time courier rates ride the
    # run, so the realized costing lands this run's freight at the
    # rates it was planned under rather than whatever the settings
    # say when the run is costed. v1.29 (user ruling 2026-09-28): the
    # third rate — the default inbound freight for a purchase at any
    # location other than Jita 4-4 or the structure market — rides
    # the run the same way; runs planned before it carry NULL and the
    # readers fall back to the live setting (same vintage rule).
    # Review 2026-09-28: so does the structure market the plan bought
    # against — an executed run's purchases are classed hub /
    # structure / other against it (buying.purchase_venue), so a
    # later Settings change of structure does not reclass history.
    settings_ = store.get_settings(conn)
    run_values = {
        "wallet_character_isk": snapshot.character_isk,
        "wallet_corporation_isk": snapshot.corporation_isk,
        "compressed_saving_isk": compressed_saving,
        "freight_in_isk_per_m3": settings_.freight_in_isk_per_m3,
        "structure_freight_in_isk_per_m3": (
            settings_.structure_freight_in_isk_per_m3
        ),
        "freight_in_default_isk_per_m3": settings_.freight_in_default_isk_per_m3,
        "hub_price_basis": settings_.hub_price_basis,
        "structure_price_basis": settings_.structure_price_basis,
        # v1.27.1 (schema 11): the pools the plan was built and capped
        # against, so the run page measures it against them — since
        # v1.29 revision 6 (ruling R2) the settings' pools unchanged.
        "manufacturing_slots_available": snapshot.slots_available.get(
            config.ACTIVITY_MANUFACTURING
        ),
        "reaction_slots_available": snapshot.slots_available.get(
            config.ACTIVITY_REACTION
        ),
        "structure_market_id": settings_.structure_market(),
    }
    # User ruling 2026-10-24: a NEW run freezes what its opening plan asks
    # the user to buy — the Index Runs list's Buy total — as the same sum
    # the list computed live until then (recommended_buy_qty ×
    # price_snapshot over every persisted row, an unpriced row counting
    # 0 and counted). Only the INSERT writes it: an in-place re-plan
    # keeps the opening figure while the live sum shrinks as bought
    # stock lands.
    opening = {
        "opening_buy_total_isk": sum(
            (item.recommended_buy_qty or 0) * (item.price_snapshot or 0.0)
            for item in merged.values()
        ),
        "opening_buys_unpriced": sum(
            1
            for item in merged.values()
            if (item.recommended_buy_qty or 0) > 0 and item.price_snapshot is None
        ),
    }
    # ONE transaction from the run row to the commit. Any failure rolls
    # every write back and re-raises: left open, a half-written (or, on
    # a replace, half-deleted) run would be committed by the next writer
    # on this connection — ledger._begin does not BEGIN inside an open
    # transaction, so the purchase matcher that follows a plan would
    # (contract review A2, 2026-09-28).
    try:
        if replace_index_run_id is None:
            index_run_id, run_number = _insert_run_row(
                conn, {**run_values, **opening}, stock_at=snapshot.fetched_at,
                require_no_open_run=require_no_open_run,
            )
        else:
            index_run_id, run_number = _replace_run_row(
                conn, replace_index_run_id, run_values,
                stock_at=snapshot.fetched_at,
            )
        for item in merged.values():
            cur = conn.execute(
                """
                INSERT INTO index_run_item (
                    index_run_id, type_id, on_hand_qty, in_progress_qty,
                    target_stock_qty, deficit_qty, recommended_action,
                    blueprint_id, activity_id, time_per_run, portion_size,
                    max_runs_per_job, total_runs_needed,
                    jobs_needed_unconstrained, jobs_allocated, runs_allocated,
                    recommended_build_qty, recommended_buy_qty,
                    build_savings_per_unit, capacity_limited, low_stock,
                    price_snapshot, depth, item_class, merged_min_qty,
                    alchemy_for_type_id, direct_unit_cost, alchemy_unit_cost,
                    alchemy_output_qty, alchemy_credit_qty, unit_install_fee,
                    savings_unpriced_inputs, price_region_wide,
                    buy_venue, structure_units_cheaper, unit_chain_cost,
                    compressed_outputs, compressed_ladder_units,
                    compressed_fill_orders, compressed_covered_qty,
                    effective_unit_cost, hub_buy_qty, hub_fill_price,
                    hub_fill_orders, structure_buy_qty, structure_fill_price,
                    structure_fill_orders, unfilled_qty, unfilled_price,
                    compressed_wanted_qty, market_buy_qty, market_fallback_qty,
                    install_runs, install_jobs, install_limited_by,
                    install_priority, install_draw_qty, install_short_qty,
                    install_return, install_per_job, cycle_need_qty,
                    compressed_alloc, compressed_landed_isk,
                    compressed_tax_isk, direct_landed_isk,
                    on_hand_from_ore_qty, installed_qty, requested_qty,
                    wave_qty, alchemy_profit_jobs, alchemy_sale_net_unit,
                    alchemy_route_unit_cost, held_for_sale_qty, held_from_credit_qty
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,
                          ?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,
                          ?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    index_run_id,
                    item.type_id,
                    item.on_hand_qty,
                    item.in_progress_qty,
                    item.target_stock_qty,
                    item.deficit_qty,
                    item.recommended_action,
                    item.blueprint_id,
                    item.activity_id,
                    item.time_per_run,
                    item.portion_size,
                    item.max_runs_per_job,
                    item.total_runs_needed,
                    item.jobs_needed_unconstrained,
                    item.jobs_allocated,
                    item.runs_allocated,
                    item.recommended_build_qty,
                    item.recommended_buy_qty,
                    item.build_savings_per_unit,
                    int(item.capacity_limited),
                    int(item.low_stock),
                    item.price_snapshot,
                    item.depth,
                    item.item_class,
                    item.merged_min_qty,
                    item.alchemy_for_type_id,
                    item.direct_unit_cost,
                    item.alchemy_unit_cost,
                    item.alchemy_output_qty,
                    item.alchemy_credit_qty,
                    item.unit_install_fee,
                    item.savings_unpriced_inputs,
                    int(item.price_region_wide),
                    item.buy_venue,
                    item.structure_units_cheaper,
                    item.unit_chain_cost,
                    (
                        json.dumps([list(o) for o in item.compressed_outputs])
                        if item.compressed_outputs
                        else None
                    ),
                    item.compressed_ladder_units,
                    item.compressed_fill_orders,
                    item.compressed_covered_qty,
                    item.effective_unit_cost,
                    item.hub_buy_qty,
                    item.hub_fill_price,
                    item.hub_fill_orders,
                    item.structure_buy_qty,
                    item.structure_fill_price,
                    item.structure_fill_orders,
                    item.unfilled_qty,
                    item.unfilled_price,
                    item.compressed_wanted_qty,
                    item.market_buy_qty,
                    item.market_fallback_qty,
                    # ... the install check, cycle need, compressed
                    # figures, ore stock, installed/requested/wave, then
                    # the schema-14 for-sale columns at the end.
                    item.install_runs,
                    item.install_jobs,
                    item.install_limited_by,
                    item.install_priority,
                    item.install_draw_qty,
                    item.install_short_qty,
                    item.install_return,
                    item.install_per_job,
                    item.cycle_need_qty,
                    (
                        json.dumps(
                            {str(m): s for m, s in item.compressed_alloc.items()}
                        )
                        if item.compressed_alloc is not None
                        else None
                    ),
                    item.compressed_landed_isk,
                    item.compressed_tax_isk,
                    item.direct_landed_isk,
                    item.on_hand_from_ore_qty,
                    item.installed_qty,
                    item.requested_qty,
                    item.wave_qty,
                    item.alchemy_profit_jobs,
                    item.alchemy_sale_net_unit,
                    item.alchemy_route_unit_cost,
                    item.held_for_sale_qty,
                    item.held_from_credit_qty,
                ),
            )
            item_id = cur.lastrowid
            conn.executemany(
                "INSERT INTO index_run_item_pipeline "
                "(index_run_item_id, pipeline_id, qty_attributable, depth) "
                "VALUES (?, ?, ?, ?)",
                [
                    (
                        item_id,
                        pipeline_id,
                        qty,
                        item.pipeline_depth.get(pipeline_id, item.depth),
                    )
                    for pipeline_id, qty in item.pipeline_share.items()
                ],
            )
        # User rulings 2026-10-31: this plan's for-sale holds — the
        # proposal and the savings share while no job of the formula is
        # installed beyond the row's baseline, frozen once one is, never
        # deleted (holds.write_plan_holds).
        _holds.write_plan_holds(conn, ref, store.get_settings(conn), index_run_id, merged)
        conn.executemany(
            "INSERT INTO index_run_invention (index_run_id, pipeline_id, "
            "t1_blueprint_id, decryptor_type_id, probability, invented_me, "
            "invented_te, runs_per_copy, datacores, "
            "decryptor_unit_price, invention_fee_per_attempt, "
            "copy_fee_per_attempt, cost_per_run) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    index_run_id,
                    row["pipeline_id"],
                    row["t1_blueprint_id"],
                    row["decryptor_type_id"],
                    row["probability"],
                    row["invented_me"],
                    row["invented_te"],
                    row["runs_per_copy"],
                    row["datacores"],
                    row["decryptor_unit_price"],
                    row["invention_fee_per_attempt"],
                    row["copy_fee_per_attempt"],
                    row["cost_per_run"],
                )
                for row in invention.values()
            ],
        )
        if save_price_set is not None:
            store.write_run_price_set(
                conn, index_run_id,
                price_inputs(
                    snapshot, merged if save_price_set.get("decided", True) else None
                ),
                stamps=save_price_set.get("stamps"),
                priced_at=save_price_set.get("priced_at"),
            )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return Plan(
        index_run_id=index_run_id,
        run_number=run_number,
        items=merged,
        invention=invention,
        compressed_saving_isk=compressed_saving,
        alchemy_sale_candidates=sale_candidates,
    )


def _steady_output_qty(conn, plan: Plan, current: dict | None) -> dict | None:
    """Expansion overrides (pipeline_id -> qty) scaling the steady chain to
    what the line actually PRODUCES: BPC run caps (pasted or invented)
    round a final's build above its request, and every stage below must
    replace the built amount. Per final: next request = current request +
    (built − deficit) — the deficit is what job sizing rounded up, so the
    difference is the batch / whole-copy excess alone. Rounding is
    idempotent, so the caller's replan loop reaches a fixpoint
    (next == current) in one extra pass. A shared final's bump lands on
    its first pipeline — attribution only; steady plans are never
    persisted. None means the built scale IS the requested scale."""
    by_final: dict[int, list] = {}
    for pipeline in store.active_pipelines(conn):
        by_final.setdefault(pipeline["final_product_type_id"], []).append(
            pipeline
        )
    override: dict[int, int] = {}
    for type_id, pipelines in by_final.items():
        item = plan.items.get(type_id)
        for pipeline in pipelines:
            override[pipeline["pipeline_id"]] = (current or {}).get(
                pipeline["pipeline_id"], pipeline["output_qty_per_run"]
            )
        if item is None or not item.buildable:
            continue
        # Against the DEFICIT — what the jobs were actually sized from —
        # so the bump is the batch / whole-copy rounding and nothing else.
        # Measured against the cycle need (or the merged BOM figure before
        # it) the term also carried the consumers' one-time stockpile
        # fill, which is not a scale change: it scales with the request,
        # so each pass re-raised it and the loop never reached a fixpoint,
        # exiting on its pass cap with an inflated cycle (review
        # 2026-09-10 — a final consumed by another pipeline's intermediate
        # climbed 1,000 -> 1,809 -> 2,609 -> ... every pass).
        bump = item.total_runs_needed * item.portion_size - item.deficit_qty
        if bump > 0:
            override[pipelines[0]["pipeline_id"]] += bump
    unchanged = all(
        override[pipeline["pipeline_id"]] == pipeline["output_qty_per_run"]
        for pipelines in by_final.values()
        for pipeline in pipelines
    )
    return None if unchanged else override


def plan_steady_state(conn, ref, snapshot: Snapshot) -> Plan:
    """The hypothetical index run at steady state: every stockpile sits at
    its target, so each stage installs exactly one cycle's replacement (the
    Phase 4 deficit algebra collapses to one cycle's draw, and the buffer
    and composite-extra-runs terms cancel out) and the buy list is one
    cycle's true purchases. ESI reality is deliberately ignored — the
    caller's snapshot supplies prices and slot pools only; its stock, jobs
    and wallets are discarded. Alchemy is assumed OFF for planning
    (decision 2026-08-24): the steady cycle runs direct reactions only,
    whatever the global setting says — substitution is an execution-time
    opportunity, not part of the line's baseline shape. Never persists.

    Steady state is defined on what the line PRODUCES, not what was
    requested: batching rounds finals up, so the chain is re-expanded at
    the built scale (_steady_output_qty, replanned to a fixpoint).
    Targets are a plan output, not an input: plan from empty to learn
    them, restock every buildable at target, and replan. Raw materials
    are then stocked at the input-purchase-margin excess a perpetual
    cycle carries (bought once, not re-bought every cycle) — raw stock is
    invisible to job sizing and allocation, so the draft's consumption is
    exact and one last pass yields the true buy list."""
    base = replace(
        snapshot,
        on_hand={},
        in_progress={},
        # No job starts either (revision 7): the steady cycle installs
        # its whole wave, and no cut is ever passed here anyway.
        job_starts=None,
        character_isk=0.0,
        corporation_isk=0.0,
    )
    first = plan_index_run(
        conn, ref, base, persist=False, alchemy=False, sourcing=False,
        backfill=False,
    )
    output_qty = None
    for _ in range(4):
        revised = _steady_output_qty(conn, first, output_qty)
        if revised == output_qty:
            break
        output_qty = revised
        first = plan_index_run(
            conn, ref, base, persist=False, output_qty=output_qty,
            alchemy=False,
            sourcing=False,
            backfill=False,
        )

    # Finals are seeded at ZERO stock: from empty their dual-role netting
    # (ruling 2026-08-27) is a no-op (deficit = requested + component
    # share = merged_min), so the steady draft still replaces the full
    # component share every cycle. Seeding them at target would cancel
    # the component share and understate the whole subtree's steady draw.
    finals = {
        p["final_product_type_id"] for p in store.active_pipelines(conn)
    }
    stocked = {
        item.type_id: item.target_stock_qty
        for item in first.items.values()
        if item.buildable and item.type_id not in finals
    }
    draft = plan_index_run(
        conn,
        ref,
        replace(base, on_hand=stocked),
        persist=False,
        output_qty=output_qty,
        alchemy=False,
        sourcing=False,
        backfill=False,
    )

    consumption = _planned_consumption(conn, ref, draft.items)
    raw_stock: dict[int, int] = {}
    for item in draft.items.values():
        # Phase 7 targets raws at consumption × (1 + margin); the excess
        # persists as stock in a perpetual cycle.
        if item.buildable:
            continue
        excess = item.target_stock_qty - consumption.get(item.type_id, 0)
        if excess > 0:
            raw_stock[item.type_id] = excess
    if not raw_stock:
        return draft
    return plan_index_run(
        conn,
        ref,
        replace(base, on_hand={**stocked, **raw_stock}),
        persist=False,
        output_qty=output_qty,
        alchemy=False,
        sourcing=False,
        backfill=False,
    )


# ---------------------------------------------------------------------------
# Phase 8: cost-lot bookkeeping (FIFO vintage costing)
# ---------------------------------------------------------------------------


def record_purchase(
    conn, index_run_id: int | None, type_id: int, qty: int, unit_cost: float
) -> int:
    """Material entering the pipeline: new lot at snapshot price."""
    cur = conn.execute(
        "INSERT INTO cost_lot (type_id, created_index_run_id, "
        "quantity_original, quantity_remaining, unit_cost, source_type) "
        "VALUES (?, ?, ?, ?, ?, 'purchased')",
        (type_id, index_run_id, qty, qty, unit_cost),
    )
    return cur.lastrowid


def _fifo_consume(conn, output_lot_id: int, type_id: int, qty: int) -> float:
    """Draw qty of type_id from the oldest open lots, recording genealogy
    edges. Returns the total cost of what was drawn. Units beyond tracked
    lots (untracked pre-existing stock) are consumed at zero cost."""
    remaining = qty
    total_cost = 0.0
    for row in conn.execute(
        "SELECT lot_id, quantity_remaining, unit_cost FROM cost_lot "
        "WHERE type_id = ? AND quantity_remaining > 0 ORDER BY lot_id",
        (type_id,),
    ).fetchall():
        if remaining <= 0:
            break
        take = min(remaining, row["quantity_remaining"])
        conn.execute(
            "UPDATE cost_lot SET quantity_remaining = quantity_remaining - ? "
            "WHERE lot_id = ?",
            (take, row["lot_id"]),
        )
        conn.execute(
            "INSERT INTO lot_consumption VALUES (?, ?, ?) "
            "ON CONFLICT (output_lot_id, input_lot_id) "
            "DO UPDATE SET qty_consumed = qty_consumed + excluded.qty_consumed",
            (output_lot_id, row["lot_id"], take),
        )
        total_cost += take * row["unit_cost"]
        remaining -= take
    return total_cost


def complete_job(
    conn,
    index_run_id: int | None,
    product_type_id: int,
    qty_produced: int,
    materials: list[tuple[int, int]],
    install_cost: float,
) -> int:
    """A finished job becomes a manufactured lot whose unit cost blends the
    FIFO cost of consumed input lots plus the job installation fee. Each
    manufactured lot's unit_cost therefore already embeds its full upstream
    genealogy — walking back happens by construction."""
    cur = conn.execute(
        "INSERT INTO cost_lot (type_id, created_index_run_id, "
        "quantity_original, quantity_remaining, unit_cost, source_type) "
        "VALUES (?, ?, ?, ?, 0, 'manufactured')",
        (product_type_id, index_run_id, qty_produced, qty_produced),
    )
    lot_id = cur.lastrowid
    total = install_cost
    for material_id, qty in materials:
        total += _fifo_consume(conn, lot_id, material_id, qty)
    conn.execute(
        "UPDATE cost_lot SET unit_cost = ? WHERE lot_id = ?",
        (total / qty_produced if qty_produced else 0.0, lot_id),
    )
    return lot_id


def reprocess_unrefined(
    conn,
    index_run_id: int | None,
    unrefined_type_id: int,
    qty_consumed: int,
    composite_type_id: int,
    composite_qty: int,
    recovered: list[tuple[int, int, float]] = (),
) -> int:
    """The manual alchemy reprocess: unrefined lots are consumed FIFO and
    become a composite lot plus recovered-input lots. Recovered outputs
    enter at the given unit price (their market credit), scaled down when
    the credit exceeds the ISK actually consumed; the composite lot
    carries the residual cost, so total cost is conserved through the
    genealogy in both directions. Quantities are the REAL reprocess results, not the planning
    estimate — the plan is advisory, this records what happened.

    recovered: (type_id, quantity, unit_price) per recovered output.
    Returns the composite lot id."""
    cur = conn.execute(
        "INSERT INTO cost_lot (type_id, created_index_run_id, "
        "quantity_original, quantity_remaining, unit_cost, source_type) "
        "VALUES (?, ?, ?, ?, 0, 'manufactured')",
        (composite_type_id, index_run_id, composite_qty, composite_qty),
    )
    lot_id = cur.lastrowid
    total = _fifo_consume(conn, lot_id, unrefined_type_id, qty_consumed)
    # The market credit can exceed the ISK actually drawn from the
    # unrefined lots (cheap unrefined, dear recovered goo). Scale the
    # recovered lots' cost basis down so the genealogy never holds more
    # ISK than entered it — conservation, not valuation, is the invariant.
    credit = sum(qty * unit_price for _t, qty, unit_price in recovered)
    scale = min(1.0, total / credit) if credit > 0 else 0.0
    for type_id, qty, unit_price in recovered:
        conn.execute(
            "INSERT INTO cost_lot (type_id, created_index_run_id, "
            "quantity_original, quantity_remaining, unit_cost, source_type) "
            "VALUES (?, ?, ?, ?, ?, 'manufactured')",
            (type_id, index_run_id, qty, qty, unit_price * scale),
        )
    # max() guards float rounding: credit * (total / credit) can exceed
    # total by an ulp, and a sub-microISK negative unit cost is noise.
    residual = max(0.0, total - credit * scale)
    conn.execute(
        "UPDATE cost_lot SET unit_cost = ? WHERE lot_id = ?",
        (residual / composite_qty if composite_qty else 0.0, lot_id),
    )
    return lot_id


def record_finished_batch(
    conn,
    pipeline_id: int,
    index_run_id: int | None,
    output_lot_id: int,
    quantity: int,
    market_value_per_unit: float | None,
) -> int:
    """Finished product: cost basis is the lot's blended unit cost (which
    embeds the full FIFO genealogy back to the original purchase runs)."""
    row = conn.execute(
        "SELECT unit_cost FROM cost_lot WHERE lot_id = ?", (output_lot_id,)
    ).fetchone()
    cost_basis = quantity * row["unit_cost"]
    market_value = (
        quantity * market_value_per_unit
        if market_value_per_unit is not None
        else None
    )
    cur = conn.execute(
        "INSERT INTO finished_batch (pipeline_id, index_run_id, output_lot_id, "
        "quantity, total_cost_basis, market_value_at_completion, profit) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            pipeline_id,
            index_run_id,
            output_lot_id,
            quantity,
            cost_basis,
            market_value,
            (market_value - cost_basis) if market_value is not None else None,
        ),
    )
    conn.commit()
    return cur.lastrowid
