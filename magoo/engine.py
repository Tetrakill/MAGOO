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

import contextvars
import json
import logging
import math
from dataclasses import dataclass, field, replace
from datetime import datetime

import numpy as np
from scipy.optimize import Bounds, LinearConstraint, linprog, milp
from scipy.sparse import coo_matrix

from . import bom, config, costing, industry, orders, store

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
    # [start_date, units] entry per manufacturing / reaction job ESI
    # reports — active, paused, ready AND delivered (a delivered job's
    # entry is [start_date, units, 1] since 2026-12-19), units = runs ×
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
    # When the price side was saved as a run's price set (the caller of
    # with_price_inputs passes the set's own time): its order books are
    # as they stood THEN, so they still hold the rungs of everything
    # bought since. None = today's cache, which holds none of the
    # purchases ESI has shown (the update that brings a purchase
    # refreshes the prices first). Read by the special orders'
    # build-ahead list alone (_order_plan).
    priced_at: str | None = None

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
    # Special orders (schema 16, user rulings 2026-12-17) — all zero /
    # False on a row no open order touches, which is every row of a plan
    # made with no open order (the standard engine's output is then
    # field for field what it was). Stamped once by _apply_order_plan,
    # never reset by the feedback loop.
    #   order_hold_qty  units the orders need this row to still hold
    #                   after this run's installs, for a job of theirs in
    #                   a later run — INSIDE target_stock_qty (persisted)
    #   order_qty       on a hull: the units of this run's wave that are
    #                   an order's — exact, never rounded to whole copies
    #                   (persisted, beside the pipelines' requested_qty)
    #   order_runs      runs the orders need STARTED on this row in this
    #                   run (the hull's and the stages built for them) —
    #                   their slots come first
    #   order_drawn     an order's job draws this buildable in this run —
    #                   from stock (its own, spare, or the working stock
    #                   a tight date forces: the order wins it) or from
    #                   the units bought for it (order_buy_qty)
    #   order_buy_qty   of that draw, the units the schedule has
    #                   BOUGHT for the order in this run: what a tight
    #                   date forces beyond the stock, and what the market
    #                   beats building — bought just in time, on top of
    #                   whatever the row buys toward its own target.
    #                   Nothing is bought
    #                   for what an order leaves the PIPELINES short of
    #                   (user ruling 2026-12-17) — their jobs wait and
    #                   the row re-makes it, as when a line is spun up
    #   order_row       the row is in the plan because of an order (it
    #                   may carry no pipeline demand at all)
    #   order_market_qty  of order_buy_qty, the units bought because
    #                   the market beats building them (not date-forced):
    #                   they take the book's cheap rungs FIRST, so the
    #                   row's own build-or-buy split walks the rungs
    #                   behind them (_market_split)
    order_hold_qty: int = 0
    order_qty: int = 0
    order_runs: int = 0
    order_drawn: bool = False
    #   order_buy_total_qty  every unit the schedule has bought for the
    #                   orders on this row in this run, the part already
    #                   inside hull jobs in build included (order_buy_qty
    #                   is the part whose jobs are still to start)
    #   order_landed_qty  the units of this type bought since the run
    #                   first carried an order that are IN THE HANGAR —
    #                   what the run's purchase record holds
    #                   (run_purchase: ESI's wallet buys and accepted
    #                   contracts), as far as the stock has grown since
    #                   (_order_plan). They count toward the orders'
    #                   purchases first: what is still to buy for an
    #                   order is the total less these (_order_bought).
    #                   0 where no order buys
    order_buy_qty: int = 0
    order_market_qty: int = 0
    order_buy_total_qty: int = 0
    order_landed_qty: int = 0
    #   order_forced_qty  of order_buy_qty, the units the DATE forces —
    #                   the ones on the build-ahead list ("To have ready
    #                   by index N", _order_prebuild); the rest is what
    #                   the market beats building (order_market_qty)
    #   order_ready_qty  user ruling 2026-12-20: the date-forced units
    #                   are NOT on the run's Buy list — the user buys
    #                   them, or builds them ahead outside the cycle,
    #                   from that list — and the plan COUNTS ON them
    #                   being in the hangar at the sitting. This is the
    #                   part of the row's arrivals that comes that way
    #                   (_order_ready, Phase 7): never inside
    #                   recommended_buy_qty, always beside it wherever
    #                   the plan asks "what will be there" — the slots,
    #                   the feedback loop, the install check, the
    #                   low-stock test — and wherever a purchase is
    #                   priced (the fill, the order's cost). Persisted
    #   order_ready_hub_qty / _structure_qty / _unfilled_qty  that part's
    #                   share of the row's fill: hub_buy_qty,
    #                   structure_buy_qty and unfilled_qty stay the fill
    #                   of EVERYTHING arriving (the order's cost reads
    #                   them), and the Buy tab's venue lists take these
    #                   off — the Buy list's own units walk the book
    #                   first, the list's units are the tail of the
    #                   same walk (_sourcing_pass). Persisted
    #   order_ships_qty  on a hull's row: the open orders' own SHIPS
    #                   standing in its stock — hull jobs started for
    #                   their lines, built or in build, not handed over
    #                   yet. No job may draw them (user ruling
    #                   2026-12-20: another order's ships are never an
    #                   input — _job_stock), and they are no chain stock
    #                   either: the row's deficit and its low-stock test
    #                   are sized without them (_chain_stock,
    #                   _final_wave). on_hand_qty and in_progress_qty
    #                   stay what ESI shows. Persisted (the deficit
    #                   dialog names them)
    order_ships_qty: int = 0
    #   order_in_flight_qty  units of the type in flight from jobs
    #                   STARTED THIS CYCLE, which the orders' schedule
    #                   leaves out of its stock (it is worked out
    #                   against the hangar as the cycle found it) and
    #                   the row's stock holds. Before the sitting that
    #                   is an outside job building a list item ahead:
    #                   counted against the date-forced units, like a
    #                   purchase that has landed (_order_ready; check of
    #                   2026-12-20 — counted as stock AND as list units
    #                   still to come, the row built less and the
    #                   install check read jobs installable that the
    #                   hangar could not feed). Not persisted
    order_in_flight_qty: int = 0
    order_forced_qty: int = 0
    order_ready_qty: int = 0
    order_ready_hub_qty: int = 0
    order_ready_structure_qty: int = 0
    order_ready_unfilled_qty: int = 0
    order_row: bool = False
    #   order_std_bought  the production blacklist has the pipelines BUY
    #                   this type, and the row is buildable in this run
    #                   only because an order's hull is due on it: the
    #                   order's units are built, everything the standard
    #                   jobs draw is still bought just in time
    #                   (_apply_order_plan makes it so).
    order_std_bought: bool = False
    #   order_groups    the orders' hull jobs on this row in this run
    #                   that are still to start, in priority order —
    #                   (runs, jobs, ME) per line. They are the ORDER's
    #                   jobs (user ruling 2026-12-18: an order's
    #                   blueprint figures are entered on the order, never
    #                   read from a pipeline): packed as the line's own
    #                   Runs / BPC and TE pack them, drawn at the line's
    #                   own ME, and never sharing a job with the row's
    #                   standard runs — which keep the blueprint's
    #                   figures (_draw_calculator, _order_jobs)
    #   order_group_runs  the hull runs those groups started from, before
    #                   this cycle's installs came off them
    #   te_override     the TE the row's job time is worked out at — the
    #                   line's, on a row only an order builds
    #   order_group_limits  beside order_groups, line for line: the
    #                   most runs ONE hull job of that line holds (its
    #                   Runs / BPC inside its window) — what the rest of
    #                   a partly started line is packed at
    order_groups: tuple = ()
    order_group_runs: int = 0
    order_group_limits: tuple = ()
    te_override: int | None = None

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
    # Special orders (2026-12-17): what the open orders asked of this
    # run — the schedule, the lines and what was stamped on the rows
    # (OrderPlan); None when no open order line is owed anything.
    orders: "OrderPlan | None" = None

    def by_action(self, action: str) -> list[PlanItem]:
        return sorted(
            (i for i in self.items.values() if i.recommended_action == action),
            key=lambda i: i.depth,
        )


# ---------------------------------------------------------------------------
# Special orders: the hulls due in the run being planned
# ---------------------------------------------------------------------------

# The order hulls whose final job is due in the run plan_index_run is
# working on (user rulings 2026-12-17). Such a hull is treated like a
# pipeline final by everything that asks "is this a final?" in order to
# decide a BUY — it is never flipped to a purchase,
# never rounded up, ranked first by the install check — so those places
# read _final_types. A context variable, not a parameter: the phases
# keep their signatures (the tests call them directly), a thread plans
# one run at a time, and with no open order the set is empty, so
# _final_types is exactly the pipelines' finals. The stockpile
# arithmetic (targets, the wave, cycle need, R7) keeps reading the
# pipelines' finals alone: an order's hull is one job, not a line.
_ORDER_HULLS: contextvars.ContextVar[frozenset] = contextvars.ContextVar(
    "magoo_order_hulls", default=frozenset()
)


def _final_types(conn) -> set[int]:
    """The active pipelines' finals plus the order hulls due in the run
    being planned."""
    return {
        p["final_product_type_id"] for p in store.active_pipelines(conn)
    } | _ORDER_HULLS.get()


def _order_wave(item: "PlanItem") -> tuple[int, int]:
    """(order_credit, order_left) of a hull row an order is due on: the
    units of the order's part already installed this cycle and the part
    still to start. Installs count to the order FIRST (user ruling 3,
    2026-12-17) — the pipeline's wave is what is left. (0, 0) on every
    row no order hull is due on."""
    if item.order_qty <= 0:
        return 0, 0
    credit = min(item.order_qty, max(0, item.installed_qty))
    return credit, item.order_qty - credit


def _order_jobs(item: "PlanItem") -> int:
    """The jobs the orders' runs on this row take: each line's hull jobs
    as its own schedule packed them (order_groups — what is still to
    start), and the stages built for an order at the row's own window.
    0 on every row no order starts a job on."""
    jobs = sum(group[1] for group in item.order_groups)
    built = max(0, item.order_runs - item.order_group_runs)
    if built and item.max_runs_per_job > 0:
        jobs += math.ceil(built / item.max_runs_per_job)
    return jobs


def _std_installed(item: "PlanItem") -> int:
    """The units installed this cycle that are the PIPELINES' — what is
    left of installed_qty once the order's part has taken its share."""
    return max(0, item.installed_qty - item.order_qty)


def _group_part(item: "PlanItem") -> tuple[int, int]:
    """(runs, jobs) of the orders' hull jobs still to start on this row
    (order_groups). (0, 0) on every row no order hull is due on."""
    return (
        sum(group[0] for group in item.order_groups),
        sum(group[1] for group in item.order_groups),
    )


def _order_part(item: "PlanItem") -> int:
    """The runs of this row's plan that are an ORDER's: its hull jobs
    still to start and the stages built for it. The install check serves
    exactly these first; the row's other runs are standard work and are
    served with the pipelines' (review 2026-12-18). 0 on every row no
    order starts a job on."""
    group_runs, _jobs = _group_part(item)
    return group_runs + max(0, item.order_runs - item.order_group_runs)


def _group_jobs(item: "PlanItem", runs: int) -> int:
    """The jobs the first `runs` of the orders' hull runs on this row
    take, each line's as its own schedule packed them — the count
    _draw_calculator walks the groups with, so a draw and its job figure
    never disagree."""
    jobs, left = 0, runs
    for group_runs, group_jobs, _me in item.order_groups:
        take = min(left, group_runs)
        if take <= 0:
            break
        if group_jobs > 0:
            # ... at the runs one of the line's jobs holds — the rule
            # _runs_in_jobs converts the other way with, so the two
            # agree on every count (second check 2026-12-19: in
            # proportion, 5 of a 7-run line in 3 jobs read as 3 jobs
            # where its 3-run jobs hold them in 2).
            jobs += min(group_jobs, math.ceil(take / math.ceil(group_runs / group_jobs)))
        else:
            jobs += math.ceil(take / max(1, item.max_runs_per_job))
        left -= take
    return jobs


def _runs_in_jobs(item: "PlanItem", jobs: int) -> int:
    """The runs `jobs` jobs of a (non-saturating) row hold: its plan's
    total, capped at the jobs' windows. On a row carrying an order's
    hull jobs those come first — as their slots do — each line's at the
    runs ITS schedule packed into a job (the line's own Runs / BPC and
    TE); the row's window caps only the standard runs, in the jobs left
    (review 2026-12-18: converting every job at the row's window dropped
    order hulls whose jobs all had a slot)."""
    if not item.order_groups:
        return min(item.total_runs_needed, jobs * item.max_runs_per_job)
    runs, left = 0, jobs
    for group_runs, group_jobs, _me in item.order_groups:
        take = min(left, group_jobs)
        if take <= 0:
            break
        runs += (
            group_runs
            if take >= group_jobs
            else min(group_runs, take * math.ceil(group_runs / group_jobs))
        )
        left -= take
    group_runs, _group_jobs_total = _group_part(item)
    standard = max(0, item.total_runs_needed - group_runs)
    return min(
        item.total_runs_needed,
        runs + min(standard, max(0, left) * item.max_runs_per_job),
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
        # (An order hull due in this run is NOT exempt here — review
        # 2026-12-17: the pipelines go on buying a type the blacklist
        # names, and nothing under it joins their chains. The order makes
        # the row buildable for its own units: _apply_order_plan.)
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

    # Special orders (2026-12-17): the units the open orders need this
    # row to still hold after this run's installs sit on top of the
    # target — a reservation is a raised target, since ESI cannot tell
    # the units apart. 0 on every row without an order.
    for item in merged.values():
        if item.order_hold_qty > 0:
            item.target_stock_qty += item.order_hold_qty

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
            # ... as does what the open ORDERS need this final to still
            # hold after this run (2026-12-17, review of that day: the
            # hold raised the target and the deficit ignored it, so a
            # hull's component that is also a pipeline's final was never
            # built for the order). 0 without one.
            component_share = item.cycle_need_qty - item.requested_qty
            _credit, wave_left, free_stock = _final_wave(ref, item)
            item.deficit_qty = wave_left + max(
                0, component_share + item.order_hold_qty - free_stock
            )
        else:
            # A stage must END the cycle back at target, so the deficit
            # includes what this cycle's downstream jobs will consume
            # (merged_min = one cycle's consumption). Steady state: stock
            # at target -> build exactly one cycle's worth every cycle.
            # Without this term, a fully-stocked stage plans zero jobs,
            # gets drained by this cycle's consumers, and the whole line
            # oscillates full/empty one cycle out of phase.
            # An order hull due on a row that is no pipeline's final
            # (2026-12-17): its units are this run's job, never netted
            # against stock — the part not yet installed is added on
            # top, and the part already installed (in flight, or
            # delivered) is the order's, not chain stock. Both 0 without
            # an order. The credit comes off the stock only as far as
            # the stock goes (review 2026-12-17): hulls installed,
            # delivered and handed over are in neither figure, and an
            # unclamped credit read their absence as a deficit — the
            # run built them, and bought their components, again.
            # ... and the open orders' ships from executed runs are no
            # chain stock either (_chain_stock, check of 2026-12-20).
            _credit, order_left = _order_wave(item)
            stock = _chain_stock(item)
            item.deficit_qty = order_left + max(
                0, item.target_stock_qty + item.cycle_need_qty - stock
            )
            if item.order_std_bought:
                # The pipelines buy this type; only the order's hulls
                # are built here (_apply_order_plan).
                item.deficit_qty = order_left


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
        # Nor is a composite only a special order makes (2026-12-17: the
        # row carries no pipeline demand): the adder stocks a LINE's
        # inputs a run ahead, and an order's one job is scheduled with
        # exactly the inputs it draws.
        if item.order_row and item.merged_min_qty == 0:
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
    saturating = _saturating_reaction(ref, item)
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
    # The pipelines' own installs decide (2026-12-17: an order due on
    # the same hull takes this cycle's installs first — _std_installed
    # is installed_qty without one).
    if _std_installed(item) > 0 and _whole_copy_batch(ref, item):
        wave = _runs_for_units(ref, item, wave) * item.portion_size
    # An order's units are exact — on top, never rounded to whole copies.
    return wave + item.order_qty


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
    (a wave installed and delivered, or sold, still counts as made).

    The open orders' ships from EXECUTED runs standing in the stock are
    no free stock either (check of 2026-12-20; _chain_stock is the same
    rule for a stage): order_ships_qty less the hulls credited to a due
    line this cycle, which the wave credit above already holds."""
    wave = _wave_units(ref, item)
    credit = min(wave, max(0, item.installed_qty))
    order_credit, _left = _order_wave(item)
    shipped = max(0, item.order_ships_qty - order_credit)
    free_stock = max(
        0, item.on_hand_qty + item.in_progress_qty - credit - shipped
    )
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
        if item.te_override is not None:
            te = item.te_override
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
        # Special orders (2026-12-17): the order's part of a hull row is
        # sized in exact runs and the pipelines' part by the rule above,
        # each on its own — 8 pipeline hulls on 10-run copies plus 3
        # ordered ones is 10 + 3 runs, never 20. With no order due on the
        # row order_left is 0 and _std_installed is installed_qty.
        _order_credit, order_left = _order_wave(item)
        remainder = item.requested_qty > 0 and _std_installed(item) > 0
        item.total_runs_needed = _runs_for_units(
            ref, item, item.deficit_qty - order_left, whole_copies=not remainder
        )
        item.jobs_needed_unconstrained = math.ceil(
            item.total_runs_needed / item.max_runs_per_job
        )
        if order_left > 0:
            # The order's hull jobs are its own (2026-12-18): the jobs
            # its lines' schedules packed them in, on top of the jobs the
            # standard runs take — never one job shared between the two.
            order_runs = math.ceil(order_left / item.portion_size)
            item.total_runs_needed += order_runs
            item.jobs_needed_unconstrained += sum(
                group[1] for group in item.order_groups
            ) or math.ceil(order_runs / item.max_runs_per_job)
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
    # An order hull due in this run (2026-12-17) is built whatever the
    # blacklist says — so it is costed as BUILT where it is asked for
    # itself (the root of a walk) and by the blacklist where it is
    # another item's input: the pipelines go on buying it, and their
    # chain costs read as on any other run (review 2026-12-17).
    order_hulls = _ORDER_HULLS.get()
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
    memo: dict[tuple[int, bool], tuple[float, int]] = {}

    def buy_cost(type_id: int) -> float | None:
        return _landed_price(ref, settings, snapshot, type_id)

    def chain(type_id: int, visiting: frozenset = frozenset()):
        # `own`: an order hull at the root of the walk (never true
        # without an open order, so the key is the type alone).
        own = not visiting and type_id in order_hulls
        key = (type_id, own)
        if key in memo:
            return memo[key]
        blueprint = ref.blueprint_for_product(type_id)
        buildable = (
            blueprint is not None
            and type_id not in visiting
            and (
                type_id in finals
                or own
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
        memo[key] = (total, unpriced)
        return memo[key]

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
    the like): its output is a whole-job multiple, not the deficit — the
    surplus refills the pipelines' stockpile.

    Never a row ONLY an order builds (order_row; review 2026-12-18): no
    standard line draws the item, so a full window's surplus would be
    bought and built for nobody. Such a row is sized like every other
    stage of the order — the runs the order needs, in uniform jobs — and
    the scheduler asks for exactly that (orders.Node.saturating is False
    for it, _order_plan)."""
    return (
        item.activity_id == config.ACTIVITY_REACTION
        and not item.order_row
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
    # Special orders (review 2026-12-18): what the schedule buys for an
    # order at the market's cheap rungs in this run (order_market_qty) is
    # bought on top of the row's own purchase — and takes those rungs
    # first. The row's own cycle quantity is split against the rungs
    # behind them; walked from the top it counted the same cheap units a
    # second time and bought the excess dearer than building. 0 on every
    # row no order buys on: the walk is then the book from the top.
    ahead = max(0, item.order_market_qty)

    def walk(skip: int, quantity: int = units):
        if skip <= 0:
            return ladders.rungs_taken(item.type_id, quantity)
        return _skip_cheapest(
            ladders.rungs_taken(item.type_id, quantity + skip), skip
        )

    taken = walk(ahead)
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
        # The cheap units are counted over the quantity the DECISION
        # walked (bought + build) wherever the deficit has shrunk below
        # it (third check 2026-12-19: counted over today's deficit, a
        # row whose bought share exceeded its build share found, once
        # the whole purchase had landed, as many "new" cheap units as it
        # had left to build — bought them, and dropped the build; any
        # over-bought row did the same).
        _bought, build, installed = decided
        build_left = max(0, build - max(0, item.installed_qty - installed))
        cap = max(0, units - build_left)
        seen = taken if _bought + build <= units else walk(ahead, _bought + build)
        cheap_now = sum(take for landed, _p, take, _v in seen if landed <= chain_cost)
        if cheap_now > cap:
            skip = cheap_now - cap
            taken = walk(ahead + skip)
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
    finals = _final_types(conn)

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
        # Special orders (user ruling 2026-12-17): in every run an order
        # touches, its jobs claim their slots before anything else — the
        # hull's and the stages built for it, at the row's own window;
        # what is left of the pool is allocated below exactly as before
        # (finals, unpriced, then the MILP — the lowest-savings items
        # are the ones bought). No row carries order runs without an
        # open order, and then nothing here has taken a slot.
        for item in contenders:
            if item.order_runs > 0 and item.max_runs_per_job > 0:
                take = min(
                    item.jobs_needed_unconstrained, _order_jobs(item), free
                )
                item.jobs_allocated = take
                free -= take
        rest = []
        for item in contenders:
            if item.type_id in finals:
                take = min(
                    item.jobs_needed_unconstrained - item.jobs_allocated, free
                )
                item.jobs_allocated += take
                free -= take
            else:
                rest.append(item)
        priced = []
        for item in rest:
            if item.build_savings_per_unit is None:
                take = min(
                    item.jobs_needed_unconstrained - item.jobs_allocated, free
                )
                item.jobs_allocated += take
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
            saturating = _saturating_reaction(ref, i)
            # The jobs an order's part did not already take above (all of
            # them without one).
            wanted = i.jobs_needed_unconstrained - i.jobs_allocated
            if wanted <= 0:
                continue
            if saturating:
                cols.append((i, full_weight, wanted))
                continue
            last_runs = (
                i.total_runs_needed
                - (i.jobs_needed_unconstrained - 1) * i.max_runs_per_job
            )
            if wanted > 1:
                cols.append((i, full_weight, wanted - 1))
            cols.append((i, per_unit * i.portion_size * last_runs, 1))
        if not cols:
            continue  # the orders' jobs covered every priced contender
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
            else _runs_in_jobs(item, J)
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
    finals = _final_types(conn)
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
    the two can never disagree on a job's draw.

    A row carrying special-order hull jobs (item.order_groups, user
    ruling 2026-12-18): those jobs come first — as their slots do — and
    each line's draw at the LINE's own ME; whatever runs are left are the
    row's standard ones, at the blueprint's ME, in the jobs left. The
    scheduler's probe of a line's hull is one group that covers every
    run, so it and the plan row it lands on draw alike."""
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
        out: dict[int, int] = {}

        def add(part_me: int, part_runs: int, part_jobs: int) -> None:
            base_runs, extra = divmod(part_runs, part_jobs)
            for material_id, base_qty in materials:
                qty = (part_jobs - extra) * industry.required_quantity(
                    base_runs, base_qty, part_me, mat_mult
                )
                if extra:
                    qty += extra * industry.required_quantity(
                        base_runs + 1, base_qty, part_me, mat_mult
                    )
                out[material_id] = out.get(material_id, 0) + qty

        if not item.order_groups:
            add(me, runs, jobs)
            return out
        per_job = max(1, item.max_runs_per_job)
        left_runs, left_jobs = runs, jobs
        for group_runs, group_jobs, group_me in item.order_groups:
            take = min(left_runs, group_runs)
            if take <= 0:
                continue
            if group_jobs <= 0:
                # A scheduler probe: every run is the line's, in the
                # jobs the caller packed them in.
                part_jobs = left_jobs if take == left_runs else math.ceil(take / per_job)
            else:
                # The line's own jobs — all of them, or the share of
                # them the runs asked about fill.
                part_jobs = math.ceil(group_jobs * take / group_runs)
            if left_jobs > 0:
                part_jobs = min(part_jobs, left_jobs)
            part_jobs = max(1, part_jobs)
            add(group_me, take, part_jobs)
            left_runs -= take
            left_jobs = max(0, left_jobs - part_jobs)
            if left_runs <= 0:
                break
        if left_runs > 0:
            add(me, left_runs, max(1, left_jobs))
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


def _grouped_draw(
    draw_of, item: PlanItem, runs: int, plan_runs: int, plan_jobs: int
) -> dict[int, int]:
    """What the first `runs` runs draw on a row carrying an order's hull
    jobs (order_groups), in the order the install check serves them: the
    orders' jobs first, each line's as its schedule packed them and at
    its own ME; then the row's standard runs at the blueprint's — the
    plan's own split when every run installs, otherwise full jobs and
    one short last job (_packed_draw). The groups are walked ONCE, so a
    partial install never counts an order's runs twice (review
    2026-12-18: _packed_draw's two calls each started from the groups
    again)."""
    if runs <= 0:
        return {}
    if runs >= plan_runs:
        return draw_of(item, plan_runs, plan_jobs)
    group_runs, group_jobs = _group_part(item)
    head = min(runs, group_runs)
    out = dict(draw_of(item, head, _group_jobs(item, head))) if head else {}
    tail = runs - head
    if tail > 0:
        std_runs = plan_runs - group_runs
        std_jobs = max(1, plan_jobs - group_jobs)
        standard = replace(item, order_groups=())
        for m, qty in _packed_draw(
            draw_of, standard, tail, -(-std_runs // std_jobs)
        ).items():
            out[m] = out.get(m, 0) + qty
    return out


def _grouped_per_job(item: PlanItem, runs: int, plan_runs: int, plan_jobs: int) -> int:
    """The runs one job holds where the jobs _grouped_jobs counts for
    `runs` runs are all of one length (the last may be shorter) — else
    0: an order's hull jobs hold the runs the LINE's blueprint copies
    do, the row's standard jobs the row's own, and a row that carries
    both has no "runs per job" to show (the run page then says 'mixed'
    — third check 2026-12-19: inferred on the page from the row's
    average, 'mixed' was missed where the average happened to divide
    the runs, and said of rows whose jobs were all alike)."""
    lengths: list[int] = []
    left = min(runs, plan_runs)
    for group_runs, group_jobs, _me in item.order_groups:
        take = min(left, group_runs)
        if take <= 0:
            break
        each = (
            math.ceil(group_runs / group_jobs) if group_jobs > 0
            else max(1, item.max_runs_per_job)
        )
        full, last = divmod(take, each)
        lengths += [each] * full + ([last] if last else [])
        left -= take
    if left > 0:
        group_runs, group_jobs = _group_part(item)
        each = max(1, -(-(plan_runs - group_runs) // max(1, plan_jobs - group_jobs)))
        full, last = divmod(left, each)
        lengths += [each] * full + ([last] if last else [])
    if not lengths:
        return 0
    each = lengths[0]
    if all(n == each for n in lengths[:-1]) and 1 <= lengths[-1] <= each:
        return each
    return 0


def _grouped_jobs(item: PlanItem, runs: int, plan_runs: int, plan_jobs: int) -> int:
    """The jobs _grouped_draw's packing of `runs` runs takes."""
    if runs <= 0:
        return 0
    if runs >= plan_runs:
        return plan_jobs
    group_runs, group_jobs = _group_part(item)
    head = min(runs, group_runs)
    jobs = _group_jobs(item, head) if head else 0
    tail = runs - head
    if tail > 0:
        std_runs = plan_runs - group_runs
        std_jobs = max(1, plan_jobs - group_jobs)
        jobs += -(-tail // -(-std_runs // std_jobs))
    return jobs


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
    if item.order_groups:
        return _grouped_draw(
            draw_of, item, runs, item.runs_allocated, item.jobs_allocated
        )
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


def _job_stock(item: PlanItem) -> int:
    """What a row holds that this cycle's jobs may DRAW: on hand and in
    flight — less the open orders' own ships standing in it
    (order_ships_qty: 0 on every row but a hull's, and on every plan with
    no open order). User ruling 2026-12-20: another order's ships are
    never an input. The schedule keeps them out of its pools
    (_order_plan); counted here as stock, the install check still handed
    them to the next line's hull jobs, and what the schedule had that
    line get in their place was not counted on."""
    return max(0, item.on_hand_qty + item.in_progress_qty - item.order_ships_qty)


def _chain_stock(item: PlanItem) -> int:
    """What a stage's own DEFICIT is sized against, and its low-stock
    test reads: on hand and in flight, less the orders' hulls standing
    in it — the ones credited this cycle to a line due on the row
    (_order_wave) and the open orders' ships from executed runs
    (order_ships_qty holds both once the orders are on the rows; before
    that, and on every plan with no open order, both are 0).

    They are the orders', not chain stock. Check of 2026-12-20: with
    ruling E no job may draw an open order's ships (_job_stock), but the
    row still counted them here — so a pipeline whose chain consumes
    that hull (a Golem line and an order's Ravens) neither drew them nor
    re-made what they stood in for, and the row never read low. Clamped
    at 0: hulls installed, delivered and handed over are in neither
    figure, and an unclamped credit read their absence as a deficit."""
    credit, _left = _order_wave(item)
    return max(
        0,
        item.on_hand_qty + item.in_progress_qty - max(credit, item.order_ships_qty),
    )


def _order_ready(item: PlanItem) -> int:
    """The units of a buildable an order's job draws in this run that the
    plan COUNTS ON from the build-ahead list ("To have ready by index
    N"): of what is still to come for the orders on the row, the part the
    DATE forces. User ruling 2026-12-20: those items are bought, or built
    ahead outside the index cycle, from that list — they are not on the
    run's Buy list — and the plan goes on counting on them being in the
    hangar when the jobs go in (netted out of the plan altogether, the
    order's jobs could not start, their slots went to the pipelines and
    204B of other purchases took the list's place on the user's three
    orders).

    The list's own arithmetic (_order_prebuild): what has been bought of
    the type and has landed counts against the market's cheap units
    first and the date-forced ones last; what a job started this cycle
    is bringing (order_in_flight_qty — an outside job building the item
    ahead) counts against the date-forced ones: it IS the list's units,
    and the row's stock holds it already. So the figure here is the
    list's quantity of the item for this run."""
    return max(0, _order_forced_left(item) - item.order_in_flight_qty)


def _order_forced_left(item: PlanItem) -> int:
    """The date-forced units of the orders' draw on the row still to
    come once the landed purchases are counted — before what is in
    build (_order_ready)."""
    if item.order_forced_qty <= 0:
        return 0
    total = max(item.order_buy_total_qty, item.order_buy_qty)
    return max(0, min(item.order_forced_qty, total - item.order_landed_qty))


def _order_bought(item: PlanItem, snapshot: Snapshot, finals) -> int:
    """The units that ARRIVE, just in time, for the jobs of the ORDERS
    drawing this buildable in this run: what the schedule says they have
    to get beyond the stock (order_buy_qty) — a tight date forces the
    item and the stock does not cover it, or the market beats building
    it. The order takes the stock first; this is only the rest of ITS
    draw. Two parts:

    * the date-forced units come from the build-ahead list (_order_ready
      — the user buys them or builds them ahead; never on the Buy list,
      user ruling 2026-12-20) and are counted whatever the type: also of
      a pipeline's final and of a type with no market price, which
      nothing can BUY;
    * the units the market beats building are bought by Phase 7 — where
      the type can be bought at all (not a final, and priced).

    Nothing arrives for what the order leaves the PIPELINES short of
    (user ruling 2026-12-17, "treat it like spinning up"; the first
    build bought that gap too): the standard jobs drawing the item are
    rationed by the install check — the order's jobs first — and the
    row re-makes what was taken by the plain deficit rule, so the line
    catches up over the following runs. 0 on every plan with no open
    order."""
    if item.order_buy_qty <= 0 or not item.buildable:
        return 0
    # ... less what has been bought for it and has LANDED
    # (order_landed_qty; second check 2026-12-19). Counted against the
    # stock alone, an order's purchase in the hangar read as the
    # pipelines' stock, the schedule bought it again, and the cap on
    # this purchase let the pipelines' gap through in its place (5 to
    # 10B back on the Buy list after the user had bought everything on
    # it). A purchase still on its way stays listed, like every other.
    total = max(item.order_buy_total_qty, item.order_buy_qty)
    coming = min(item.order_buy_qty, max(0, total - item.order_landed_qty))
    ready = _order_ready(item)
    if item.type_id in finals or snapshot.price(item.type_id) is None:
        return min(coming, ready)
    # ... and less the date-forced units a job started this cycle is
    # already bringing (_order_ready): they are in the row's stock.
    return max(0, coming - (_order_forced_left(item) - ready))


def _allocation_availability(conn, ref, merged: dict[int, PlanItem], snapshot: Snapshot):
    """available_of(type_id) at ALLOCATION time (Phases 6–6.5), before
    the buys are sized: a raw input is bought just-in-time for whatever
    is allocated (unlimited), so is an intermediate the market beats
    outright (Phase 7 buys its whole deficit) and a priced built fuel
    block (Phase 7 buys its shortfall, 2026-09-12); any other buildable
    is what is on hand and in flight plus the units the market already
    beat (market_buy_qty) plus the fallback buy Phase 7 gives its
    uncovered need (_fallback_buy_of). Finals are never bought."""
    finals = _final_types(conn)

    def available_of(m: int) -> int:
        row = merged.get(m)
        if row is None:
            return snapshot.on_hand.get(m, 0) + snapshot.in_progress.get(m, 0)
        if not row.buildable:
            return _UNLIMITED
        if _fuel_block_bought(ref, row, snapshot, finals):
            # Phase 7 buys a built fuel block's shortfall just in time.
            return _UNLIMITED
        if row.order_std_bought:
            # ... and a type the blacklist has the pipelines buy, on the
            # run an order's hull makes its row buildable: bought just
            # in time, exactly as on every other run.
            return _UNLIMITED
        if (
            m not in finals
            and row.build_savings_per_unit is not None
            and row.build_savings_per_unit <= 0
        ):
            return _UNLIMITED
        available = _job_stock(row) + row.market_buy_qty
        # ... plus the units bought for an order's own job this run (a
        # tight date — _order_bought). Never more: what an order takes
        # from the stock leaves the standard jobs that much short.
        available += _order_bought(row, snapshot, finals)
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
    runs = _runs_in_jobs(item, jobs)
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
    included) less the units of them no stored sell order held (they
    cannot be bought) + what the orders' build-ahead list brings
    (order_ready_qty — user ruling 2026-12-20: off the Buy list, still
    counted on). ALL of the list's units: they are to be bought or BUILT
    ahead, so the part the books do not hold is counted on like the
    rest (check of 2026-12-20: left out, the panel read an order's jobs
    short of units the list itself tells the user to have ready)."""

    def available_of(m: int) -> int:
        row = merged.get(m)
        if row is None:
            return snapshot.on_hand.get(m, 0) + snapshot.in_progress.get(m, 0)
        return (
            _job_stock(row)
            + row.recommended_buy_qty
            + row.order_ready_qty
            # (unfilled_qty is the fill of both: the Buy list's own part)
            - max(0, row.unfilled_qty - row.order_ready_unfilled_qty)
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
    finals = _final_types(conn)
    out = _Rationing(available_of=available_of)

    # Special orders (user ruling 2026-12-17): where an order and a
    # standard job want the same stock in the same run, the order wins —
    # its hull jobs and the stages built for it are served in the first
    # pass, ahead of the pipelines' finals. Only the ORDER's runs: a row
    # an order shares with standard work is served in two tranches —
    # the order's runs (head, below) first, and the row's standard runs
    # with the pipelines' own: a pipeline final's by its return, an
    # intermediate's in proportion (review 2026-12-18: serving the row
    # whole let a pipeline's runs on it outrank another order line's
    # jobs and take the stock bought for them — 3 of 10 ordered hulls
    # installed while the pipeline's 6 on the shared row did). No row
    # carries an order's runs without an open order: head is then empty
    # and the passes are the finals' and the intermediates', as before.
    pipeline_finals = {
        p["final_product_type_id"] for p in store.active_pipelines(conn)
    }

    def saturating(item: PlanItem) -> bool:
        return _saturating_reaction(ref, item)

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
                else _runs_in_jobs(item, jobs)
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
    # The order's runs on each row — what the first pass serves of it.
    head: dict[int, int] = {}
    for c in consumers:
        order_runs = min(R[c.type_id], _order_part(c))
        if order_runs > 0:
            head[c.type_id] = order_runs

    def ranked_rest(c: PlanItem) -> bool:
        # Are the row's runs past its order's served in the ranked pass?
        # A final's are — a PIPELINE's final where an order shares the
        # row (an order hull the pipelines only use as an input has
        # their refill of it share with the other intermediates).
        if c.type_id in head:
            return c.type_id in pipeline_finals
        return c.type_id in finals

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
        if item.order_groups:
            # The orders' hull jobs first, at their lines' figures, then
            # the standard runs — one walk of the groups.
            return _grouped_draw(draw_of, item, runs, full, J[item.type_id])
        if uniform(item):
            jobs, each = _uniform_jobs(runs, per_job(item))
            return draw_of(item, min(full, jobs * each), jobs)
        return _packed_draw(draw_of, item, runs, per_job(item))

    def since(item: PlanItem, base: int, runs: int) -> dict[int, int]:
        # What `runs` more runs draw on top of the row's first `base`.
        if base <= 0:
            return draw(item, runs)
        before = draw(item, base)
        return {
            m: qty - before.get(m, 0)
            for m, qty in draw(item, base + runs).items()
            if qty > before.get(m, 0)
        }

    def stamp(item: PlanItem, runs: int) -> None:
        # The install figures at the packing draw() judged.
        full = R[item.type_id]
        t = item.type_id
        if runs >= full:
            out.startable_runs[t] = full
            out.startable_jobs[t] = J[t]
            # (0 on a row whose jobs are of different lengths — an
            # order's hull jobs beside the pipelines': _grouped_per_job)
            out.per_job[t] = (
                _grouped_per_job(item, full, full, J[t])
                if item.order_groups else per_job(item)
            )
        elif item.order_groups:
            out.startable_runs[t] = runs
            out.startable_jobs[t] = _grouped_jobs(item, runs, full, J[t])
            out.per_job[t] = _grouped_per_job(item, runs, full, J[t])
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
    # The ranked pass, one tranche at a time — (row, runs of it already
    # served, runs asked, an order's): every order's runs, then the
    # finals' (a shared pipeline final's standard runs among them).
    tranches = [(c, 0, head[c.type_id], True) for c in consumers if c.type_id in head]
    tranches += [
        (c, head.get(c.type_id, 0), R[c.type_id] - head.get(c.type_id, 0), False)
        for c in consumers
        if ranked_rest(c) and R[c.type_id] > head.get(c.type_id, 0)
    ]
    tranches.sort(
        key=lambda entry: (
            not entry[3],  # an order's runs before any pipeline final
            out.returns.get(entry[0].type_id) is None,
            entry[0].savings_unpriced_inputs > 0,
            -(out.returns.get(entry[0].type_id) or 0.0),
            entry[0].depth,
            entry[0].name,
        ),
    )
    rank = 0
    for item, _base, _span, _order in tranches:
        if item.type_id in finals and item.type_id not in out.priority:
            rank += 1
            out.priority[item.type_id] = rank

    def fits(item: PlanItem, base: int, runs: int) -> bool:
        return all(
            qty <= remaining.get(m, 0)
            for m, qty in since(item, base, runs).items()
        )

    def binding(item: PlanItem, base: int, runs: int) -> int | None:
        # The material that stops the next run — the one most over.
        over = [
            (qty - remaining.get(m, 0), m)
            for m, qty in since(item, base, runs + 1).items()
            if qty > remaining.get(m, 0)
        ]
        return max(over)[1] if over else None

    served: dict[int, int] = {}
    for item, base, span, _order in tranches:
        t = item.type_id
        if base and served.get(t, 0) < base:
            # The order's runs on the row were cut: its inputs ran out,
            # and none of its standard runs go in.
            continue
        if fits(item, base, span):
            runs = span
        else:
            lo, hi = 0, span - 1
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if fits(item, base, mid):
                    lo = mid
                else:
                    hi = mid - 1
            runs = lo
        served[t] = base + runs
        stamp(item, base + runs)
        out.limited_by[t] = None if runs == span else binding(item, base, runs)
        for m, qty in since(item, base, runs).items():
            remaining[m] -= qty

    # --- intermediates: the same share of their plan, per material ----
    # ... and with them the standard runs of a row an order's runs were
    # served on above (base_of: those runs; 0 on every other row), once
    # all of the order's went in.
    def shares(c: PlanItem) -> bool:
        if ranked_rest(c):
            return False
        t = c.type_id
        if t not in head:
            return True
        return R[t] > head[t] and served.get(t, 0) >= head[t]

    inter = [c for c in consumers if shares(c)]
    base_of = {c.type_id: head.get(c.type_id, 0) for c in inter}
    span_of = {c.type_id: R[c.type_id] - base_of[c.type_id] for c in inter}
    share_plan = {
        c.type_id: (
            since(c, base_of[c.type_id], span_of[c.type_id])
            if base_of[c.type_id]
            else planned[c.type_id]
        )
        for c in inter
    }
    frac: dict[int, float] = {}
    limited_by: dict[int, int | None] = {}
    active = {c.type_id: c for c in inter}
    while active:
        # Per material: what the frozen consumers already took, and the
        # planned draw of the still-active ones. The material with the
        # least room per unit of active draw binds first.
        best_f, best_m = 1.0, None
        for m in materials:
            weight = sum(share_plan[t].get(m, 0) for t in active)
            if weight <= 0:
                continue
            taken = sum(
                share_plan[t].get(m, 0) * f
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
        for t in [t for t in active if share_plan[t].get(best_m, 0) > 0]:
            frac[t], limited_by[t] = best_f, best_m
            del active[t]
    runs_of = {
        c.type_id: min(
            span_of[c.type_id], _floor(frac[c.type_id] * span_of[c.type_id])
        )
        for c in inter
    }

    def share_draw(c: PlanItem, runs: int) -> dict[int, int]:
        return since(c, base_of[c.type_id], runs)

    # Whole runs and per-job rounding: trim until every material fits.
    while True:
        exact: dict[int, int] = {}
        for c in inter:
            for m, qty in share_draw(c, runs_of[c.type_id]).items():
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
            if runs_of[c.type_id] > 0
            and share_draw(c, runs_of[c.type_id]).get(m, 0) > 0
        ]
        if not drawers:
            break  # cannot happen: a positive draw needs positive runs
        victim = max(
            drawers, key=lambda c: share_draw(c, runs_of[c.type_id]).get(m, 0)
        )
        runs_of[victim.type_id] -= 1
        limited_by[victim.type_id] = m
    # Flooring left slack: hand whole runs back, the most-cut consumer
    # first, while they fit — so the figure is maximal, not just safe.
    while True:
        added = False
        for c in sorted(
            inter,
            key=lambda c: (runs_of[c.type_id] / span_of[c.type_id], c.name),
        ):
            runs = runs_of[c.type_id]
            if runs >= span_of[c.type_id]:
                continue
            before = share_draw(c, runs)
            after = share_draw(c, runs + 1)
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
        stamp(c, base_of[c.type_id] + runs)
        out.limited_by[c.type_id] = (
            None if runs >= span_of[c.type_id] else limited_by.get(c.type_id)
        )
        for m, qty in share_draw(c, runs).items():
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
        finals = _final_types(conn)
        def cut(item: PlanItem) -> None:
            if item.order_groups:
                _cut_group_job(item)
            else:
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
        for item, keep in _trim_order(rows, finals):
            while over > 0 and (item.install_jobs or 0) > keep:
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


def _cut_group_job(item: PlanItem) -> None:
    """Take one job off the install figures of a row carrying an
    order's hull jobs. Such a row holds jobs of more than one length:
    its LAST job goes — a standard one while any installs, the orders'
    after them — and the per-job figure is stamped again for the jobs
    left (third check 2026-12-19: the stamp from before the cut stood,
    and the page said 'mixed' of jobs that were by then all alike)."""
    jobs, runs = item.install_jobs - 1, item.install_runs
    while runs > 0 and _grouped_jobs(
        item, runs, item.runs_allocated, item.jobs_allocated
    ) > jobs:
        runs -= 1
    item.install_runs, item.install_jobs = runs, jobs
    item.install_per_job = _grouped_per_job(
        item, runs, item.runs_allocated, item.jobs_allocated
    )


def _trim_order(rows, finals) -> list[tuple[PlanItem, int]]:
    """[(row, the jobs that turn leaves it)] in the order the install
    check gives slots up when the startable jobs exceed a pool: backfilled
    jobs, intermediates, finals — each class from the least saving per
    slot — and an order's JOBS last of all (2026-12-17). Its jobs, not
    its rows: a row an order shares with standard work comes up twice,
    its standard jobs in their own class (keeping the order's) and the
    order's only after everything else (second check 2026-12-19: the
    whole row was held back, so the pipelines' jobs on it outranked
    every other pipeline job for a slot)."""
    parts = []
    for item in rows:
        weight = (
            (item.build_savings_per_unit or 0.0)
            * item.portion_size * item.max_runs_per_job
        )
        standard = 2 if item.type_id in finals else 0 if item.backfilled_jobs else 1
        if item.order_runs > 0:
            keep = min(item.install_jobs or 0, _order_jobs(item))
            if not item.order_groups and item.install_per_job:
                # A stage built for an order on a row the install check
                # packs in uniform jobs: the order's runs in jobs of
                # THAT length (third check 2026-12-19: counted at the
                # row's window, the standard turn cut the row down to
                # jobs that held fewer runs than the order's part).
                keep = min(
                    item.install_jobs or 0,
                    math.ceil(
                        min(_order_part(item), item.install_runs or 0)
                        / item.install_per_job
                    ),
                )
            parts.append((standard, weight, item.name, item, keep))
            parts.append((3, weight, item.name, item, 0))
        else:
            parts.append((standard, weight, item.name, item, 0))
    return [
        (item, keep)
        for _class, _weight, _name, item, keep in sorted(
            parts, key=lambda part: part[:3]
        )
    ]


def _finalize(conn, ref, merged: dict[int, PlanItem], snapshot: Snapshot):
    me_te = store.me_te_resolver(conn)
    class_settings = store.get_class_settings(conn)
    final_products = _final_types(conn)

    for item in merged.values():
        if item.recommended_action != "build":
            continue
        saturating_reaction = _saturating_reaction(ref, item)
        if saturating_reaction:
            # A slot allocated to a reaction always runs the full cycle
            # window, even if that overshoots the deficit. Hybrid polymers
            # and molecular-forged materials are exempt — they size to the
            # deficit like manufactured items — and so is a row only an
            # order builds (_saturating_reaction).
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
            item.runs_allocated = _runs_in_jobs(item, item.jobs_allocated)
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
    # Special orders, user ruling 2026-12-20: what the DATE forces an
    # order to get of a buildable is on the build-ahead list ("To have
    # ready by index N") and NOT on this run's Buy list — the user buys
    # it, or builds it ahead outside the cycle, from there. The plan
    # counts on it all the same (order_ready_qty: beside every purchase
    # below, never inside one) — as far as this cycle's draw exceeds the
    # stock, like a purchase.
    for item in merged.values():
        item.order_ready_hub_qty = 0
        item.order_ready_structure_qty = 0
        item.order_ready_unfilled_qty = 0
        ready = _order_ready(item)
        item.order_ready_qty = (
            min(ready, max(0, consumption.get(item.type_id, 0) - _job_stock(item)))
            if ready > 0
            else 0
        )
    just_in_time: dict[int, int] = {}
    for item in merged.values():
        if not _fuel_block_bought(ref, item, snapshot, final_products):
            continue
        short = (
            consumption.get(item.type_id, 0)
            - item.on_hand_qty
            - item.in_progress_qty
            - item.recommended_buy_qty
            - item.order_ready_qty
        )
        if short > 0:
            item.recommended_buy_qty += short
            just_in_time[item.type_id] = short
            item.recommended_action = (
                "both" if item.recommended_build_qty > 0 else "buy"
            )
    # Special orders (user rulings 2026-12-17): a buildable an order's
    # job draws in this run. The order wins the stock; what the schedule
    # BUYS for it — a tight date forces the item beyond the stock, or the
    # market beats building it — arrives just in time: the order's own
    # units, never more than this cycle's draw exceeds the stock by. The
    # date-forced part comes from the build-ahead list (order_ready_qty,
    # above — user ruling 2026-12-20); the part the market beats is
    # bought here. No
    # purchase margin (this cycle's own jobs deliver next cycle). What
    # the order leaves the standard jobs short of is NOT bought (ruling
    # of the same day, "treat it like spinning up"): they wait, and the
    # row re-makes it. A row's stock never counts an order hull's
    # installed units twice — only non-finals reach here.
    #
    # These are exactly the units the sizing took off the row's deficit
    # for the order (the feedback loop's `bought`), so they go ON TOP of
    # what the row buys toward its own target — the market-beaten share,
    # a capacity loser's fallback. Netting those purchases off here
    # counted one purchase twice, for the target and for the order, and
    # the row ended the cycle below target by it (review 2026-12-18:
    # 7.5B under-bought on eight rows of one run, every one flagged low
    # stock). A built fuel block's just-in-time purchase above already
    # covers the whole of this cycle's shortfall, the order's part of it
    # included.
    for item in merged.values():
        units = _order_bought(item, snapshot, final_products)
        if not units:
            continue
        short = (
            min(units, max(0, consumption.get(item.type_id, 0) - _job_stock(item)))
            - just_in_time.get(item.type_id, 0)
            - item.order_ready_qty
        )
        if short > 0:
            item.recommended_buy_qty += short
            item.recommended_action = (
                "both" if item.recommended_build_qty > 0 else "buy"
            )
    # ... and a type the production blacklist has the pipelines BUY, in
    # the run an order's hull is due on it (review 2026-12-17): the row
    # is buildable for the order's units alone, so what the standard
    # jobs draw is bought as on any other run — the raw-input rule below
    # (the draw plus the purchase margin, net of stock), with the stock
    # net of the order's own installed hulls and the order's held units
    # on top. Left to the buildable rules the row built the pipelines'
    # units too, and this cycle's jobs found none to install from.
    for item in merged.values():
        if not item.order_std_bought:
            continue
        # (net of the order's own installed hulls — and of the open
        # orders' ships from executed runs: _chain_stock)
        stock = _chain_stock(item)
        item.target_stock_qty = (
            _ceil(consumption.get(item.type_id, 0) * margin_mult)
            + item.order_hold_qty
        )
        short = max(0, item.target_stock_qty - stock)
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
        # (_chain_stock: on hand + in flight — less, on a hull type the
        # pipelines BUY, the open orders' ships standing in it, which no
        # job may draw: second check 2026-12-20)
        item.deficit_qty = max(
            0, item.target_stock_qty - _chain_stock(item)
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
        if not item.buildable or item.order_std_bought:
            continue  # (a row the pipelines buy is just in time too)
        if not any(p in primed for p in item.pipeline_share):
            continue
        # (without the orders' hulls standing in it — _chain_stock)
        stock = _chain_stock(item)
        if item.type_id in final_products:
            # Revision 7: a final's wave installed this cycle counts as
            # made even once delivered and sold — wave_credit +
            # free_stock, i.e. max(stock, wave_credit) — or a wave
            # installed, delivered and sold before the next ESI update
            # would read as low stock (it builds 0 more, holds 0).
            credit, _left, free_stock = _final_wave(ref, item)
            stock = credit + free_stock
        # (what the orders' build-ahead list brings is drawn by their
        # jobs this cycle like a purchase made for them: left out, every
        # row it feeds read "won't sustain the next run" — 1 row became
        # 19 on the user's three orders)
        projected = (
            stock
            + item.recommended_build_qty
            + item.recommended_buy_qty
            + item.order_ready_qty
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

    # (with the units the orders' build-ahead list brings — user ruling
    # 2026-12-20: they are off the Buy list, but the row is priced over
    # them as before. A row only an order's date-forced units arrive on
    # would otherwise keep its best quote: no fill, no thin-book flag,
    # and the orders' cost read 32.5B low on the user's three orders)
    bought = {
        item.type_id: item.recommended_buy_qty + item.order_ready_qty
        for item in merged.values()
        if item.recommended_buy_qty + item.order_ready_qty > 0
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
        if item.order_ready_qty > 0:
            # User ruling 2026-12-20: of this fill, the part the orders'
            # build-ahead list brings. The Buy list's own units walk the
            # book first; the list's are the tail of the same walk — the
            # list prices its items behind what is bought ahead of them
            # too (_order_prebuild). The row's venue figures stay the
            # fill of everything (the order's cost reads them); the Buy
            # tab takes these off its venue lists.
            listed = max(0, qty - item.order_ready_qty)
            part_hub = part_structure = part_unfilled = 0
            if listed > 0:
                part = direct_fill(type_id, listed)
                part_hub, part_structure = part.hub_units, part.structure_units
                part_unfilled = part.unfilled
                if part_unfilled and part.remainder_venue is not None:
                    if part.remainder_venue == store.BUY_VENUE_STRUCTURE:
                        part_structure += part_unfilled
                    else:
                        part_hub += part_unfilled
                    part_unfilled = 0
            parts = [
                max(0, hub_qty - part_hub),
                max(0, structure_qty - part_structure),
                max(0, unfilled - part_unfilled),
            ]
            # (an order with a minimum volume can make the shorter walk
            # take other rungs than the longer one starts with: keep the
            # three parts adding up to the list's units)
            excess = sum(parts) - item.order_ready_qty
            for index in sorted(range(3), key=lambda k: -parts[k]):
                take = min(parts[index], max(0, excess))
                parts[index] -= take
                excess -= take
            if excess < 0:
                parts[0] -= excess
            (
                item.order_ready_hub_qty,
                item.order_ready_structure_qty,
                item.order_ready_unfilled_qty,
            ) = parts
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


def invention_stockpile(conn, ref, snapshot: Snapshot, cycle_cut=None) -> dict:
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
    buy rows carry venue RAW prices like every buy list.

    Special orders (user rulings 2026-12-17): an open order line whose
    hull is invented adds its demand here and nowhere else — the run
    planner assumes the copy is on hand when the hull job starts and
    never schedules or waits on invention. The runs the line still owes
    become copies (÷ runs per copy, rounded up, no overbuild: an order is
    exact) on top of the target of the pipeline section that already
    invents that hull, or — where no pipeline does — a section of the
    line's own, at the line's own choice. They then net against stock
    and feed the attempts, the copy jobs and the buy list like any
    other demand. `orders` lists one demand line per order line (the
    blueprint, the runs, the copies, the index the hull job starts in)
    and flags one too close to invent in time: the hull is due in the
    run being planned and the copies on hand do not cover it. Lab time
    and lab slots are not modelled, so that is the whole test. With no
    such line the result is what it always was, `orders` empty.

    A line shares a pipeline's section only where it invents the hull
    the same way (the same source and decryptor — _order_invention_demand);
    otherwise it is a section of its own at the LINE's choice. The
    pipelines' sections are worked first, so copies on hand go to a
    pipeline before a line that stands alone (copies are not told apart
    by their runs)."""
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
    order_lines, run_number = _order_invention_demand(
        conn, ref, snapshot, cycle_cut
    )
    by_pipeline: dict[int, list] = {}
    for entry in order_lines:
        if entry["pipeline_id"] is not None:
            by_pipeline.setdefault(entry["pipeline_id"], []).append(entry)
    # The pipelines' sections, then one per order line no pipeline covers
    # (keyed by a negative id so the two can never collide).
    subjects = [
        (pipeline_id, pipeline, source, decryptor, by_pipeline.get(pipeline_id, []))
        for pipeline_id, (pipeline, source, decryptor) in sorted(configs.items())
    ] + [
        (-entry["line_id"], None, entry["source"], entry["decryptor"], [entry])
        for entry in order_lines
        if entry["pipeline_id"] is None
    ]
    order_rows: list[dict] = []
    for pipeline_id, pipeline, source, decryptor, ordered in subjects:
        cost = costing.invention_cost(
            ref, settings, class_settings, source, decryptor,
            price_of=lambda t: _landed_price(ref, settings, snapshot, t),
            adjusted_of=snapshot.adjusted,
        )
        final_id = (
            pipeline["final_product_type_id"]
            if pipeline is not None else ordered[0]["type_id"]
        )
        final_bp = ref.blueprint_for_product(final_id)
        portion = final_bp.portion_size if final_bp else 1
        cycle_runs = (
            math.ceil(pipeline["output_qty_per_run"] / portion)
            if pipeline is not None else 0
        )
        cycle_copies = math.ceil(cycle_runs / cost.runs_per_copy)
        order_copies = 0
        for entry in ordered:
            entry["copies"] = math.ceil(entry["runs"] / cost.runs_per_copy)
            entry["runs_per_copy"] = cost.runs_per_copy
            order_copies += entry["copies"]
        target = _ceil(cycle_copies * settings.t2_bpc_overbuild) + order_copies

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
            # (owner key, name): a pipeline by its id; an order's lines
            # by their ORDER — two lines of one order are one owner to
            # the reader, two owners that merely share a name are two.
            t1_owners.setdefault(t1_id, []).append(
                (
                    pipeline_id,
                    pipeline["name"] if pipeline is not None
                    else ordered[0]["order_name"],
                    ("pipeline", pipeline_id) if pipeline is not None
                    else ("order", ordered[0]["order_id"]),
                )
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
                # Special orders: the copies of the target that are an
                # order's, and the lines behind them (empty without one).
                "order_copies": order_copies,
                "orders": ordered,
            }
        )
        # The orders' copies come off the stock first: a line is covered
        # when the copies on hand reach it, in the lines' priority order.
        on_hand_left = from_stock
        for entry in ordered:
            entry["covered"] = on_hand_left >= entry["copies"]
            on_hand_left = max(0, on_hand_left - entry["copies"])
            entry["too_close"] = (
                not entry["covered"] and entry["needed_by"] <= run_number
            )
            entry["blueprint_name"] = ref.type_info(source.product_blueprint_id).name
            entry["cost_per_run"] = cost.cost_per_run
            order_rows.append(entry)
    for section in sections:
        t1 = section["t1"]
        if t1 and len(t1_owners.get(t1["blueprint_id"], [])) > 1:
            # Keyed by pipeline_id, not name (a renamed SDE type would
            # list the section itself).
            # (each OWNER once — by its key, not its name: third check
            # 2026-12-19, two pipelines of one name read as one)
            # ... and never the section's own owner: another line of the
            # same order is the same owner.
            owners = t1_owners[t1["blueprint_id"]]
            own = next(
                (key for owner_id, _name, key in owners
                 if owner_id == section["pipeline_id"]),
                None,
            )
            t1["shared"] = list({
                key: name for _owner_id, name, key in owners if key != own
            }.values())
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
        "orders": sorted(order_rows, key=lambda e: (e["needed_by"], e["line_id"])),
        "run_number": run_number,
    }


def _order_invention_demand(
    conn, ref, snapshot: "Snapshot | None" = None, cycle_cut=None
) -> tuple[list[dict], int]:
    """(demand lines, the run being planned): one entry per open order
    line that is invented, resolves and still has a hull job to START —
    its order and hull, the choice it is invented at, the licensed runs
    it still needs, the index its hull job is scheduled in (needed by)
    and the invention pipeline that already makes the hull (pipeline_id,
    None where the line stands alone). Empty with no such line.

    A hull job already started has used its copy (review 2026-12-17: the
    tab kept asking for copies, attempts and datacores for hulls sitting
    in the build queue, and flagged them too close to invent). So a line
    whose hull is due in the run being planned comes net of the jobs ESI
    shows started — the early ones (_order_hull_settlement) and, with
    `snapshot` and `cycle_cut` (the plan's own), this cycle's installs,
    handed to the orders first in priority order as the plan hands them
    (_order_wave)."""
    run_number = planning_run_number(conn)
    ctx = _order_context(conn, ref, run_number)
    if ctx is None:
        return [], run_number
    configs = _invention_configs(conn, ref)
    installed = dict(
        _installed_this_cycle(snapshot.job_starts, cycle_cut)
        if snapshot is not None else {}
    )
    out: list[dict] = []
    for line in ctx.lines:
        owed = ctx.outstanding[line["line_id"]]
        if line["target_run_number"] <= run_number:
            owed -= min(owed, ctx.early_lines.get(line["line_id"], 0))
            take = min(owed, installed.get(line["type_id"], 0))
            if take > 0:
                installed[line["type_id"]] -= take
                owed -= take
        if owed <= 0:
            continue
        choice = order_invention_choice(conn, ref, line)
        if choice is None:
            continue
        source, decryptor = choice
        blueprint = ref.blueprint_for_product(line["type_id"])
        portion = blueprint.portion_size if blueprint else 1
        out.append(
            {
                "line_id": line["line_id"],
                "order_id": line["order_id"],
                "order_name": line["order_name"],
                # the tag its work carries on the run lists: the order's
                # nickname, or its name where it has none
                "order_tag": line["order_tag"],
                "type_id": line["type_id"],
                "product_name": ref.type_info(line["type_id"]).name,
                "source": source,
                "decryptor": decryptor,
                "runs": math.ceil(owed / portion),
                "needed_by": max(int(line["target_run_number"]), run_number),
                # ... one that invents it the SAME way: the line's
                # copies are counted at the line's own choice (user
                # ruling 2026-12-18 — every blueprint figure is the
                # line's), so it joins a pipeline's section only where
                # the two agree on the source and the decryptor. A line
                # that invents differently stands alone (review
                # 2026-12-18: folded into the pipeline's section, 40
                # one-run copies were listed as 5 eight-run ones, made
                # with the pipeline's decryptor).
                "pipeline_id": next(
                    (
                        pipeline_id
                        for pipeline_id, (pipeline, p_source, p_decryptor)
                        in sorted(configs.items())
                        if pipeline["final_product_type_id"] == line["type_id"]
                        and _same_invention(
                            (p_source, p_decryptor), (source, decryptor)
                        )
                    ),
                    None,
                ),
            }
        )
    return out, run_number


def _same_invention(first, second) -> bool:
    """Two invention choices — (source, decryptor) — make the same copies."""
    (source_a, decryptor_a), (source_b, decryptor_b) = first, second
    return (
        source_a.t1_blueprint_id == source_b.t1_blueprint_id
        and source_a.product_blueprint_id == source_b.product_blueprint_id
        and (decryptor_a.type_id if decryptor_a is not None else None)
        == (decryptor_b.type_id if decryptor_b is not None else None)
    )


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
    # ... and every open special order's hull (2026-12-17): its line may
    # carry an invention choice of its own.
    for final_id in [
        row["final_product_type_id"]
        for row in conn.execute("SELECT final_product_type_id FROM pipeline")
    ] + [row["type_id"] for row in order_plan_lines(conn)]:
        sources = ref.invention_sources_for_product(final_id)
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
    ids = set(_expand_and_merge(conn, ref)) | order_type_ids(conn, ref)
    _add_alchemy_ids(conn, ref, ids)
    return _add_compressed_ids(conn, ref, ids)


def market_type_ids(conn, ref) -> set[int]:
    """What the per-type ORDER-BOOK refresh must pull: the active
    pipelines' demand (alchemy included) plus the invention market
    inputs and the compressed sourcing candidates — never the
    adjusted-only EIV bases."""
    ids = set(_expand_and_merge(conn, ref)) | order_type_ids(conn, ref)
    ids |= _invention_price_ids(conn, ref)[0]
    _add_alchemy_ids(conn, ref, ids)
    _add_compressed_ids(conn, ref, ids)
    return ids


def demand_type_ids(conn, ref) -> set[int]:
    """Every type planning may price — market_type_ids plus the
    adjusted-only invention EIV bases: the cache-READ list for /run,
    Planning and the price refresh's adjusted-price store."""
    market, adjusted = _invention_price_ids(conn, ref)
    ids = set(_expand_and_merge(conn, ref)) | order_type_ids(conn, ref) | market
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


def with_price_inputs(
    snapshot: Snapshot, saved: dict, priced_at: str | None = None
) -> tuple[Snapshot, int]:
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
        decision, gaps = _with_price_inputs(snapshot, saved)
        # (`priced_at`: when the set was saved — Snapshot.priced_at)
        return replace(decision, priced_at=priced_at), gaps
    except (TypeError, AttributeError, KeyError, ArithmeticError) as exc:
        # (ArithmeticError: an infinity where a whole number belongs —
        # fifth check 2026-12-20: it escaped as OverflowError, and the
        # Special Orders page, which now reads the set on every load,
        # answered 500 for a set no build of the app writes)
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
    6): the units of every Snapshot.job_starts entry — [start, units],
    or [start, units, 1] for a job ESI shows delivered — whose
    start_date falls strictly after `cycle_cut`.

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
    parse, or a malformed entry, counts nothing.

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
    return {
        type_id: sum(units)
        for type_id, units in _jobs_this_cycle(job_starts, cycle_cut).items()
    }


def _jobs_this_cycle(job_starts, cycle_cut, in_flight: bool = False) -> dict[int, list[int]]:
    """{type_id: [units of each job]} — the jobs _installed_this_cycle
    counts, one by one (its rules on the cut, the strict `>` and what is
    skipped are this function's). A job's units are its runs x the
    portion, so the special orders' schedule can work out what each job
    DREW at the game's once-per-job rounding (_order_plan: the hangar as
    the cycle found it).

    `in_flight`: leave out the jobs ESI shows DELIVERED (a third
    element on the entry, esi.refresh_state). The wave rule counts a
    delivered final all the same; the orders' schedule sets aside only
    what is still in flight — a job started and delivered inside the
    cycle is history: its output is in the hangar and what it drew is
    gone (fourth round 2026-12-19: an item the user built ahead in the
    open run's cycle — the build-ahead list's own advice — was taken
    back out of the stock and stayed on the list and the Buy list)."""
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
    jobs: dict[int, list[int]] = {}
    for type_id, starts in job_starts.items():
        counted = []
        for pair in starts or ():
            try:
                if not isinstance(pair, (list, tuple)) or len(pair) not in (2, 3):
                    continue
                start, units = pair[0], int(pair[1])
                delivered = len(pair) == 3 and bool(pair[2])
            except (TypeError, ValueError):
                continue
            when = costing._when(start)
            if when is None or when <= cut or units <= 0:
                continue
            if in_flight and delivered:
                continue
            counted.append(units)
        if counted:
            jobs[int(type_id)] = counted
    return jobs


def _last_executed_before(conn, run_number: int):
    """The last Mark executed before run `run_number` — the completed_at
    of the newest executed run with a lower number — or None."""
    row = conn.execute(
        "SELECT completed_at FROM index_run WHERE status = 'complete' "
        "AND completed_at IS NOT NULL AND run_number < ? "
        "ORDER BY run_number DESC LIMIT 1",
        (run_number,),
    ).fetchone()
    return row["completed_at"] if row else None


def _run_first_planned(conn, run_number: int):
    """When run `run_number` was FIRST planned in the cycle that is open,
    or None while no plan of it has been made.

    The earlier of the open run's own opened_at and the opening kept for
    the number (store.run_opening, which a Discard does not delete) —
    the kept one only while it is not older than the last Mark executed
    before the run: a number planned, discarded and planned again in a
    LATER cycle (the run before it reopened and executed once more
    meanwhile) starts afresh. (Not older, rather than later: both are
    this PC's clock to the second, and a run is only ever planned after
    the one before it was executed.)"""
    after = costing._when(_last_executed_before(conn, run_number))
    found = []
    kept = store.run_opening(conn, run_number)
    when = costing._when(kept)
    if when is not None and (after is None or when >= after):
        found.append((when, kept))
    row = conn.execute(
        "SELECT run_number, status, COALESCE(opened_at, planned_start) AS opened "
        "FROM index_run ORDER BY index_run_id DESC LIMIT 1"
    ).fetchone()
    if row is not None and row["status"] != "complete" and int(row["run_number"]) == run_number:
        when = costing._when(row["opened"])
        if when is not None:
            found.append((when, row["opened"]))
    return min(found, key=lambda entry: entry[0])[1] if found else None


def _keep_run_opening(conn, run_number: int) -> None:
    """Keep the first plan of the run just written where a Discard
    cannot reach it (store.run_opening). No commit: the plan's own
    transaction."""
    opened = _run_first_planned(conn, run_number)
    if opened is not None:
        store.keep_run_opening(conn, run_number, opened)


def _order_cycle_cut(conn, run_number: int):
    """When the cycle began FOR THE SPECIAL ORDERS' SCHEDULE — after
    which a job still in flight is "this cycle's" (_order_plan): when
    run `run_number` was FIRST planned (_run_first_planned), and never
    before the last Mark executed. None while no plan of it has been
    made and none is kept — the next run's number with no run open,
    unless a run of that number was planned and discarded in this
    cycle: no job is this cycle's.

    Not the buying cycle's cut (the last Mark executed), which the wave
    counts from. A run marked executed BEFORE its jobs went in has its
    sitting after that cut: those jobs were running when the next run
    was first planned, their output is stock that plan counted and,
    where it is a stage the executed run built for a line, the line's
    own (order_own_stock) — set aside as "this cycle's" as well, it
    came off the stock twice (third check 2026-12-19: the next run
    found its due lines' stock gone and force-bought 40B of components
    that were inside their own jobs).

    And not the run row's own opened_at alone (fourth check): a run
    discarded and planned again after the sitting was first planned
    after every job of that sitting, and the stages just installed were
    scheduled and bought a second time. The first plan of the NUMBER is
    kept apart from the row (store.run_opening), so a discard does not
    move it — neither where the user would wish it did: a run planned
    BEFORE the last run's late sitting keeps that first plan through a
    Discard, and the late jobs stay "this cycle's" (PROJECT.md §11
    Special orders (10): Reopen the executed run and mark it executed
    again after the installs — a first plan older than that Mark
    executed is forgotten). (Fifth check 2026-12-20: between the two, the fifth round
    took the last Mark executed unless ESI showed no job inside the
    executed run's own cycle — one stray, build-ahead or cancelled job
    in those weeks switched the first case's handling off.)"""
    opened = _run_first_planned(conn, run_number)
    if opened is None:
        return None
    last = _last_executed_before(conn, run_number)
    after, when = costing._when(last), costing._when(opened)
    return last if after is not None and when is not None and when <= after else opened


def _cycle_gross(pool: int, made: int, base_qty, yield_: float) -> int:
    """What `made` of the `pool` unrefined units on hand and in flight
    are credited as: the pool's credit, less that of the units that
    were there before (one floor each, as _apply_unrefined_credits
    floors the pool's)."""
    return _floor(pool * base_qty * yield_) - _floor(max(0, pool - made) * base_qty * yield_)


def _cycle_credit(pool: int, made: int, base_qty, yield_: float, credited: int, hidden: int) -> int:
    """Of a composite row's alchemy credit, the part that an alchemy
    formula STARTED THIS CYCLE accounts for and the row still counts:
    what `made` of the `pool` unrefined units are credited as
    (_cycle_gross) — never more than `credited`, the credit the row was
    given before any hold — less `hidden`, the units the OPEN run's
    for-sale hold hides of formulas STILL IN FLIGHT (this cycle's
    for-sale formulas: off the row already, not to be taken off again).

    A PILE — an older hold's, or the open run's own once its formula is
    delivered — hides nothing of it, wherever _apply_targets took its
    hide from. The hide comes out of the unrefined pool first, and once
    the older pile is reprocessed — in the hangar as the composite —
    that pool is this cycle's formulas alone: the hide lands on their
    credit and the hangar keeps the pile's units in its place. The
    row's total is right either way, and all of this cycle's credit is
    in it (fifth check 2026-12-20: capped at what was left of the
    credit, nothing was set aside and the orders read this cycle's
    formula output as stock — 316,703 Promethium Mercurite on the
    user's data; third check: with older unrefined units still
    unreprocessed, their credit was taken off in the hidden units'
    place)."""
    gross = min(max(0, credited), _cycle_gross(pool, made, base_qty, yield_))
    return max(0, gross - max(0, hidden))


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
    # Schema 16: the run's special-order shares reference its items too.
    store.delete_run_order_rows(conn, index_run_id)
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
    special_orders: bool = True,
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
    effect with replace_index_run_id or persist=False.

    special_orders (user rulings 2026-12-17; PROJECT.md §7 "Special
    orders"): True — every real plan — lets the open special orders into
    it: the stages due in this run join the plan (OrderPlan; the order's
    jobs take their slots first, the units they hold raise the rows'
    targets, what an order's job leaves the stock short of is bought just
    in time) and, on a persisted plan, the run's order shares and the
    forward ledger are written in the same transaction. With no open
    order line still owed a hull nothing of that runs and the plan is the
    standard plan, field for field — but for the hulls of an order still
    OPEN, which stay its ships until it is marked delivered
    (_idle_order_ships). False is the steady-state path's seam: a
    what-if line carries no one-off orders."""
    order_ctx = idle_ships = None
    if special_orders:
        run_number = _order_run_number(conn, replace_index_run_id, persist)
        order_ctx = _order_context(conn, ref, run_number)
        if order_ctx is None:
            idle_ships = _idle_order_ships(conn, ref, run_number)
    # The order hulls due in this run count as finals for the length of
    # the plan (_final_types); reset whatever happens.
    token = _ORDER_HULLS.set(order_ctx.hulls if order_ctx else frozenset())
    try:
        return _plan_run(
            conn, ref, snapshot, persist, output_qty, alchemy, sourcing,
            backfill, replace_index_run_id, cycle_cut, require_no_open_run,
            fill_snapshot, save_price_set, order_ctx, idle_ships,
        )
    finally:
        _ORDER_HULLS.reset(token)


def _plan_run(
    conn, ref, snapshot, persist, output_qty, alchemy, sourcing, backfill,
    replace_index_run_id, cycle_cut, require_no_open_run, fill_snapshot,
    save_price_set, order_ctx, idle_ships=None,
) -> Plan:
    """plan_index_run's body — see there. `order_ctx`: the open order
    lines this run plans for (_OrderContext), None for a standard plan;
    `idle_ships`: then, the hulls of the orders still open
    (_idle_order_ships)."""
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
    if order_ctx is not None:
        # ... plus the due order hulls' jobs that started in an earlier
        # cycle (_order_hull_settlement): started all the same — the run
        # must not list them, or buy their components, again.
        for type_id, units in order_ctx.early.items():
            installed[type_id] = installed.get(type_id, 0) + units
    merged = _expand_and_merge(conn, ref, output_qty)
    # No order line is owed a hull any more, but an order is still open:
    # its hulls are its ships on the rows all the same (no job may draw
    # them, and no row is sized with them — _job_stock, _chain_stock,
    # _final_wave), from the first pass on.
    for type_id, units in (idle_ships or {}).items():
        item = merged.get(type_id)
        if item is not None:
            item.order_ships_qty = units
    # Phase 3.5 (user ruling 2026-09-09): one cycle's consumption at the
    # jobs' own rounding — the target and deficit basis — and the shares
    # the feedback loop prorates by. It reads the requested wave only,
    # never installed_qty, so the cycle need stays the full wave.
    steady_shares = _cycle_need(conn, ref, merged)
    # With an order open, the pass the orders are scheduled against is
    # the pipelines' plan AS THE CYCLE FOUND THE HANGAR — nothing of this
    # cycle installed yet (_order_plan adds back what the jobs drew and
    # leaves their output out); the real installs are stamped once the
    # orders are on the rows, below. Without one, the installs as ever.
    for item in merged.values():
        item.installed_qty = (
            installed.get(item.type_id, 0) if order_ctx is None else 0
        )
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
    bites = _holds.bites(conn, ref, settings_) if alchemy else None
    _apply_targets(conn, ref, merged, snapshot, alchemy, holds=bites)
    # Special orders (user rulings 2026-12-17): with the standard targets
    # known — what stock the pipelines need is what tells spare stock
    # from working stock — schedule the open lines against this run,
    # stamp what is due in it on the rows (adding the rows only an order
    # needs) and take Phase 4 again with the orders' holds and hulls in
    # it. _apply_targets re-reads the stock from the snapshot; the
    # figures it accumulates are cleared first so nothing counts twice.
    order_plan = None
    if order_ctx is not None:
        order_plan = _order_plan(
            conn, ref, merged, snapshot, order_ctx, installed=installed,
            cycle_jobs=_jobs_this_cycle(
                snapshot.job_starts,
                _order_cycle_cut(conn, order_ctx.run_number),
                in_flight=True,
            ),
            holds=bites,
        )
        _apply_order_plan(merged, order_plan)
        for item in merged.values():
            item.installed_qty = installed.get(item.type_id, 0)
            item.alchemy_credit_qty = 0
            item.held_for_sale_qty = None
            item.held_from_credit_qty = None
        _trim_order_groups(merged)
        _apply_targets(conn, ref, merged, snapshot, alchemy, holds=bites)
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
    # (the pipelines' finals plus the order hulls due now — _order_bought)
    order_finals = _final_types(conn)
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
                # ... plus what the open orders need it to still hold
                # after this run (0 without one), as in Phase 4.
                # ... less what the build-ahead list brings for the
                # orders' own draw of it (_order_bought: a final is
                # never bought, the list's units are counted on) — as
                # on a stage below. Check of 2026-12-20: counted on by
                # the install check and re-made by the row all the same,
                # the list path built the same units twice.
                _credit, wave_left, free_stock = _final_wave(ref, item)
                bought = min(
                    _order_bought(item, snapshot, order_finals),
                    max(0, draw - free_stock),
                )
                corrected = wave_left + max(
                    0, draw + item.order_hold_qty - bought - free_stock
                )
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
                # ... plus the units the open orders need the row to
                # still hold after this run (2026-12-17; 0 without one).
                item.target_stock_qty = _ceil(
                    _ceil(item.cycle_need_qty * buffer_mult) * fraction
                ) + composite_extra.get(item.type_id, 0) + item.order_hold_qty
                # An order hull due on this row is this run's job, never
                # netted against stock; its installed part is the
                # order's, not chain stock (both 0 without one).
                # (the credit clamped at the stock, and the open
                # orders' ships out of it, as in Phase 4 — _chain_stock)
                _credit, order_left = _order_wave(item)
                stock = _chain_stock(item)
                if item.order_std_bought:
                    # The pipelines buy this type; only the order's
                    # hulls are built here (_apply_order_plan).
                    corrected = order_left
                else:
                    # The plain rule: the stage ends the cycle back at
                    # target. What an order's job takes from the stock
                    # is a draw like any other and is re-made — the
                    # pipelines' jobs it leaves short meanwhile wait
                    # (user ruling 2026-12-17: nothing is bought for
                    # them; the line catches up as when it is spun up).
                    # Only the units BOUGHT for the order's own job
                    # (_order_bought) come off: they arrive and are
                    # used at once, so the row has nothing to re-make
                    # for them. 0 without an order.
                    bought = min(
                        _order_bought(item, snapshot, order_finals),
                        max(0, draw - stock),
                    )
                    corrected = order_left + max(
                        0, item.target_stock_qty + draw - bought - stock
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
            # (an order's own raw rows carry no BOM demand either, and
            # stay: nothing re-derives them)
            or (
                not item.buildable
                and item.merged_min_qty == 0
                and not item.order_row
            )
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
            _wave_units(ref, item)
            if item.requested_qty > 0 or item.order_qty > 0 else None
        )

    if not persist:
        return Plan(
            index_run_id=None,
            run_number=store.next_run_number(conn),
            items=merged,
            invention=invention,
            compressed_saving_isk=compressed_saving,
            alchemy_sale_candidates=sale_candidates,
            orders=order_plan,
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
        # The run's first plan, where a Discard cannot reach it: the
        # special orders' cycle begins there (_order_cycle_cut).
        _keep_run_opening(conn, run_number)
        item_ids: dict[int, int] = {}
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
                    alchemy_route_unit_cost, held_for_sale_qty, held_from_credit_qty,
                    order_hold_qty, order_qty, order_std_bought,
                    order_ready_qty, order_ready_hub_qty,
                    order_ready_structure_qty, order_ready_unfilled_qty,
                    order_ships_qty
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,
                          ?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,
                          ?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,
                          ?,?,?,?,?,?,?,?)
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
                    # Schema 16: NULL on every row no order touches.
                    item.order_hold_qty or None,
                    item.order_qty or None,
                    1 if item.order_std_bought else None,
                    # (user ruling 2026-12-20: what the orders'
                    # build-ahead list brings, and its part of the fill)
                    item.order_ready_qty or None,
                    item.order_ready_hub_qty or None,
                    item.order_ready_structure_qty or None,
                    item.order_ready_unfilled_qty or None,
                    # (second check 2026-12-20: the open orders' ships
                    # standing in the row's stock)
                    item.order_ships_qty or None,
                ),
            )
            item_id = cur.lastrowid
            item_ids[item.type_id] = item_id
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
        if fill_snapshot is not None:
            # ▶ Update stock: a row this plan split for the FIRST time —
            # an order that came in since the run was decided put its
            # units on the row, a deficit outgrew the book's cheap units
            # — was decided now, at the run's saved prices, and that
            # decision is kept like the others (third check 2026-12-19:
            # with no split on record the saved book was walked from the
            # top at every press, so each purchase that landed was found
            # there again and took a unit off the BUILD instead of the
            # buy — Capital Capacitor Battery, 233 to buy and 227 to
            # build, still asked for 123 after 337 had been bought, and
            # built none). A split on record is never replaced here.
            fresh = {
                t: split
                for t, split in decided_splits(merged).items()
                if int(t) not in snapshot.decided_splits
            }
            if fresh:
                store.add_run_price_splits(conn, index_run_id, fresh)
        # Special orders (2026-12-17): this run's order shares — the
        # stages the schedule dates in it — and the forward ledger, in
        # the plan's own transaction. A plan with no open order writes no
        # share and leaves the ledger empty.
        _persist_order_plan(conn, order_plan, item_ids)
        # ... and with them the run's lists are in step with the orders
        # again: an order deleted since the last plan is off them.
        store.set_orders_removed(conn, index_run_id, False)
        # From the first plan that carries an order's share on, what the
        # run's purchase record shows bought counts toward the orders'
        # purchases (_order_plan).
        store.set_orders_since(
            conn, index_run_id,
            order_plan is not None and bool(
                order_plan.stages_now()
                or order_plan.schedule.claims_after(order_plan.run_number)
            ),
            order_plan.stock_track if order_plan is not None else None,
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
        orders=order_plan,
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
        backfill=False, special_orders=False,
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
            backfill=False, special_orders=False,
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
        backfill=False, special_orders=False,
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
        backfill=False, special_orders=False,
    )


# ---------------------------------------------------------------------------
# Special orders (schema 16, user rulings 2026-12-17; PROJECT.md §7)
# ---------------------------------------------------------------------------
#
# orders.py schedules; this is its seam to the planner. Before a plan
# expands anything, _order_context reads the open lines and what each is
# still owed. Once the standard targets are known, _order_plan builds each
# line's chain with the planner's own job math, hands the scheduler the
# stock it may use, and _apply_order_plan stamps what is due in THIS run
# on the plan rows. Everything after that is the standard phases reading
# those stamps (the order_* fields of PlanItem).


@dataclass
class _OrderContext:
    """The open order lines still owed a hull, read before the plan
    expands anything: the run being planned, the lines in priority order,
    what each is still owed, and the hull types whose final job is due in
    this run — the set _final_types adds to the pipelines' finals."""

    run_number: int
    lines: list
    outstanding: dict[int, int]
    hulls: frozenset
    # Hull jobs ESI shows started in an EARLIER buying cycle than the run
    # that owes them, which no executed run has counted yet
    # (_order_hull_settlement): {hull type_id: units} for the lines whose
    # hull is due in this run — the plan counts them as installed — and
    # {line_id: units} for every line that has some, due or not.
    early: dict[int, int] = field(default_factory=dict)
    early_lines: dict[int, int] = field(default_factory=dict)
    # The open orders' own SHIPS: {hull type_id: units} of the hull jobs
    # executed runs started for the lines of orders still open — built
    # or in build, and not handed over yet. They stand in the hangar and
    # in flight beside a pipeline's own hulls (ESI cannot tell them
    # apart) and are no stock for another line (user ruling 2026-12-20;
    # _order_plan).
    ships: dict[int, int] = field(default_factory=dict)


@dataclass
class OrderPlan:
    """What the open special orders ask of one index run: the schedule
    (every stage of every line, this run and later), the lines by id and
    what each is still owed, the hull types due in this run, each line's
    expansion (the rows an order alone needs are made from it), the runs
    one job of each line's hull may hold, and — for a line whose hull is
    due in this run — the invention economics it was planned at."""

    run_number: int
    schedule: orders.Schedule
    lines: dict
    outstanding: dict[int, int]
    hulls: frozenset
    chains: dict[int, dict]
    bpc_limits: dict[int, int | None]
    invention: dict[int, dict] = field(default_factory=dict)
    # {line_id: (ME, TE)} each line's hull jobs run at — the line's own
    # figures (order_me_te), stamped on the row its hull lands on.
    figures: dict[int, tuple[int, int]] = field(default_factory=dict)
    # What the orders together need on hand that the index runs cannot
    # make in time, and what building it ahead takes (_order_prebuild).
    prebuild: dict = field(default_factory=dict)
    # {type_id: units} bought for the run being planned, since it first
    # carried an order, that are in the hangar (_order_plan), and the
    # {type_id: (highest stock, growth, inferred purchases)} that was
    # read from — kept on the run for its next plan
    # (index_run.orders_stock).
    landed: dict[int, int] = field(default_factory=dict)
    stock_track: dict[int, tuple[int, int, int]] = field(default_factory=dict)
    # {line_id: the most runs one hull job of the line holds}
    hull_job_runs: dict[int, int] = field(default_factory=dict)
    # {hull type_id: units} of the open orders' own ships standing in the
    # run's rows — what executed runs started for their lines and every
    # hull credited to a due line this cycle: no job may draw them
    # (user ruling 2026-12-20; PlanItem.order_ships_qty).
    ships: dict[int, int] = field(default_factory=dict)
    # {order_id: [{target, own, all, stock, stock_all}]} — what each open
    # order's schedule would force at every index it could be moved to
    # (_order_target_options; user ruling 2026-12-20).
    target_options: dict[int, list] = field(default_factory=dict)
    # {type_id: units} in flight from jobs started this cycle — out of
    # the stock the schedule was worked out against, in the rows' stock
    # (PlanItem.order_in_flight_qty).
    in_flight: dict[int, int] = field(default_factory=dict)

    def stages_now(self) -> list:
        return self.schedule.stages_in(self.run_number)


def planning_run_number(conn) -> int:
    """The index run a plan made now is for: the open run's number (the
    newest run, while it is not executed) or, with none open, the number
    the next run will take."""
    row = conn.execute(
        "SELECT run_number, status FROM index_run "
        "ORDER BY index_run_id DESC LIMIT 1"
    ).fetchone()
    if row is not None and row["status"] != "complete":
        return int(row["run_number"])
    return store.next_run_number(conn)


def _order_run_number(conn, replace_index_run_id, persist: bool) -> int:
    """The run number plan_index_run's orders are scheduled against: the
    run it re-plans in place, the run it is about to create, or — on a
    preview (persist=False) — the run a plan made now is for."""
    if replace_index_run_id is not None:
        row = conn.execute(
            "SELECT run_number FROM index_run WHERE index_run_id = ?",
            (replace_index_run_id,),
        ).fetchone()
        if row is not None:
            return int(row["run_number"])
    if persist:
        return store.next_run_number(conn)
    return planning_run_number(conn)


def order_started(conn) -> dict[int, int]:
    """{line_id: hull units whose jobs started in EXECUTED runs} — the
    sum of order_hull_runs."""
    started: dict[int, int] = {}
    for entry in order_hull_runs(conn):
        started[entry["line_id"]] = (
            started.get(entry["line_id"], 0) + entry["started"]
        )
    return started


def order_hull_runs(conn) -> list[dict]:
    """One entry per executed run and order line whose hull job was due
    in it: {line_id, index_run_id, run_number, due, started}.

    A line's hull job is due in one run; that run's plan recorded the
    units it owed (index_run_item_order, role 'hull'). What actually
    started there is read like the Profit tab's Units (user ruling
    2026-10-24): the final jobs ESI shows started inside the run's buying
    window, where the logged pulls cover it (store.jobs_covered); else
    the plan's own figure — the runs it listed to start plus the units
    already installed when it was made. Installs go to the orders FIRST
    (user ruling 3, 2026-12-17), in the lines' priority order, each up to
    what its run owed; a pipeline sharing the hull gets what is left
    (costing.hull_cost nets the same units out of the pipeline's count,
    from the row's order_qty). A line short of its
    quantity stays owed the rest, and the next plan schedules it in the
    open run. Derived on every read, so a reopened or discarded run takes
    its units back with it. `due` is what the run owed the line and
    `started` what of it started: a run that started fewer leaves the
    rest of what it drew for the hull job in the hangar — order_own_stock
    keeps that share the line's own, and costing.order_line_cost costs
    only the started share of that run's hull stage.

    Hull jobs started EARLY count too (review 2026-12-17) — see
    _order_hull_settlement: they are credited in the run that owes the
    hull, before that run's own installs."""
    return _order_hull_settlement(conn)[0]


def _order_hull_settlement(conn):
    """(order_hull_runs' entries, early) — the executed runs' hull jobs
    handed to the order lines, and the taker for the jobs started early.

    EARLY hull jobs (review 2026-12-17): a hull job the user started in a
    buying cycle BEFORE the run that owes it is in no run's own window,
    so the per-run rule never saw it — the run that owed the hull listed
    it again, bought its components again, and the line stayed owed for
    good. `early(line, before_run, want)` takes up to `want` units of the
    line's hull from the jobs ESI shows started

      * after the line was created (a job older than the order cannot be
        its hull),
      * inside the buying window of an executed run before `before_run`
        whose logged pulls cover it,
      * in a run whose plan held NO standard demand for that type (no
        pipeline's chain built or bought it there — where one did, a job
        of the type cannot be told from the pipeline's own, and the
        per-run rule alone applies),

    and that nothing has counted yet: every take, an early one or a
    run's own, comes off one pool per (run, type), so a job is never
    handed out twice. order_hull_runs credits them in the run that owes
    the hull; _order_context hands what is left to the lines the open
    run plans for.

    The pool of a (run, type) is what was installed there LESS what that
    run's plan built of the type as an order line's STAGE (its 'build'
    shares — the Thanatos a Gaia is built from): those jobs are that
    line's stage, never a hull job to credit. Third check 2026-12-20:
    with no pipeline building the type, the ten Thanatos run 5 built for
    an order's Gaias were handed to a later Thanatos line as its early
    hulls — it counted them as its ships, the Gaias could not start, and
    the line read ten hulls started that never were."""
    from . import buying  # buying imports costing; resolved at call time

    rows = conn.execute(
        "SELECT a.line_id, a.qty, i.type_id, i.index_run_id, r.run_number, "
        "i.install_runs, i.runs_allocated, i.installed_qty, i.portion_size, "
        "l.created_at "
        "FROM index_run_item_order a "
        "JOIN index_run_item i USING (index_run_item_id) "
        "JOIN index_run r USING (index_run_id) "
        "JOIN special_order_line l ON l.line_id = a.line_id "
        "WHERE a.role = ? AND r.status = 'complete' "
        "ORDER BY r.run_number, l.target_run_number, l.order_id, l.line_id",
        (orders.ROLE_HULL,),
    ).fetchall()
    executed = conn.execute(
        "SELECT index_run_id, run_number FROM index_run "
        "WHERE status = 'complete' ORDER BY run_number, index_run_id"
    ).fetchall()
    # (run, type) with standard demand on the plan row: a pipeline's
    # chain held the type in that run.
    standard = {
        (row["index_run_id"], row["type_id"])
        for row in conn.execute(
            "SELECT i.index_run_id, i.type_id FROM index_run_item i "
            "JOIN index_run r USING (index_run_id) "
            "WHERE r.status = 'complete' AND COALESCE(i.merged_min_qty, 0) > 0 "
            "AND i.type_id IN (SELECT type_id FROM special_order_line)"
        )
    }
    # (run, type): the units that run's row BUILT of the type as an
    # order line's stage — off the pool before any hull job is credited.
    # What the row built, not what the schedule dated
    # (store.stage_built): a stage the row's free stock covered was
    # never built, and taken off whole it cut a due hull line's credit —
    # the line read short of hulls whose jobs had gone in, and the next
    # plan built them again.
    staged = store.order_stage_built(conn)
    windows: dict[int, object] = {}
    by_run: dict[int, object] = {}

    def window(index_run_id: int):
        """The run's buying window where the job record covers it."""
        if index_run_id not in windows:
            if not by_run:
                by_run.update(
                    (w.index_run_id, w) for w in buying.buying_windows(conn)
                )
            w = by_run.get(index_run_id)
            windows[index_run_id] = (
                w
                if w is not None
                and w.hi is not None
                and store.jobs_covered(conn, w.lo, w.hi)
                else None
            )
        return windows[index_run_id]

    left: dict[tuple[int, int], int] = {}

    def early(line, before_run: int, want: int) -> int:
        created = costing._when(line["created_at"])
        if want <= 0 or created is None:
            return 0
        type_id = line["type_id"]
        taken = 0
        for run in executed:
            if taken >= want or run["run_number"] >= before_run:
                break
            key = (run["index_run_id"], type_id)
            if key in standard:
                continue
            w = window(run["index_run_id"])
            if w is None:
                continue
            lo, hi = costing._when(w.lo), costing._when(w.hi)
            if hi is None or hi <= created:
                continue
            if key not in left:
                left[key] = max(
                    0,
                    store.installed_units(conn, type_id, w.lo, w.hi)
                    - staged.get(key, 0),
                )
            if left[key] <= 0:
                continue
            since = w.lo if lo is not None and lo >= created else line["created_at"]
            take = min(
                want - taken,
                left[key],
                store.installed_units(conn, type_id, since, w.hi),
            )
            if take > 0:
                left[key] -= take
                taken += take
        return taken

    out: list[dict] = []
    for row in rows:
        key = (row["index_run_id"], row["type_id"])
        due = int(row["qty"])
        take = early(row, row["run_number"], due)
        if key not in left:
            w = window(row["index_run_id"])
            if w is not None:
                left[key] = store.installed_units(
                    conn, row["type_id"], w.lo, w.hi
                )
            else:
                runs = (
                    row["install_runs"]
                    if row["install_runs"] is not None
                    else row["runs_allocated"]
                )
                left[key] = int(runs or 0) * int(row["portion_size"] or 1) + int(
                    row["installed_qty"] or 0
                )
            left[key] = max(0, left[key] - staged.get(key, 0))
        more = min(due - take, left[key])
        left[key] -= more
        out.append(
            {
                "line_id": row["line_id"],
                "index_run_id": row["index_run_id"],
                "run_number": row["run_number"],
                "due": due,
                "started": take + more,
                # ... of them, the units started in an EARLIER run's
                # window (no pipeline's chain held the hull there).
                "early": take,
            }
        )
    return out, early


def order_own_stock(conn) -> dict[int, dict[int, int]]:
    """{line_id: {type_id: units}} built for each line in executed runs
    and not yet used by it: the 'build' stages those runs recorded less
    the 'own' stages (the line drawing its own units). The plan's record,
    not a count of the hangar — ESI cannot tell the units apart; a stage
    the user never installed shows as a shortfall on the row it was meant
    to feed and is made up there (the hold keeps asking for it, and what
    an order's job is short of is bought).

    One draw IS settled against the record: the hull job's own. Where an
    executed run started fewer hulls than it owed the line
    (order_hull_runs), only that share of what the hull job was to draw
    from the line's stock — the 'own' rows of its direct inputs in that
    run — counts as used; the rest is still the line's, so the hulls
    that slipped find their components in the next run."""
    settled = {
        (entry["line_id"], entry["index_run_id"]): (entry["started"], entry["due"])
        for entry in order_hull_runs(conn)
    }
    out: dict[int, dict[int, int]] = {}
    for row in conn.execute(
        "SELECT a.line_id, a.role, a.qty, a.depth, i.type_id, i.index_run_id "
        "FROM index_run_item_order a "
        "JOIN index_run_item i USING (index_run_item_id) "
        "JOIN index_run r USING (index_run_id) "
        "WHERE r.status = 'complete' AND a.role IN (?, ?)",
        (orders.ROLE_BUILD, orders.ROLE_OWN),
    ):
        units = out.setdefault(row["line_id"], {})
        qty = int(row["qty"])
        if row["role"] == orders.ROLE_OWN:
            started, due = settled.get(
                (row["line_id"], row["index_run_id"]), (1, 1)
            )
            if row["depth"] == 1 and due:
                qty = qty * started // due
            qty = -qty
        units[row["type_id"]] = units.get(row["type_id"], 0) + qty
    return {
        line: {t: q for t, q in units.items() if q > 0}
        for line, units in out.items()
    }


def pipeline_chain_types(conn, ref) -> set[int]:
    """Every type an active pipeline's chain holds — its final and every
    stage under it, built or bought: the types whose rows carry standard
    jobs, which read ONE blueprint figure (blueprint_setting, else the
    intermediate defaults). An order line writes none (user ruling
    2026-12-18: its ME / TE are its own columns), so a hull in this set
    simply shares its row — the line's jobs at the line's figures, the
    standard ones at the blueprint's (PlanItem.order_groups)."""
    return set(_expand_and_merge(conn, ref))


def order_hull_pipeline(conn, type_id: int):
    """The active pipeline that makes this hull (the oldest, where two
    do), or None. Read ONCE, when a hull is added to an order: the new
    line starts from that pipeline's blueprint figures — the likeliest
    blueprint for the same hull — and from then on every figure is the
    line's own (user ruling 2026-12-18: an order's inputs are entered on
    the Special Orders page and never pulled from the Pipelines page).
    Nothing in a plan or a cost asks this."""
    for pipeline in store.active_pipelines(conn):
        if pipeline["final_product_type_id"] == type_id:
            return pipeline
    return None


def order_blueprint_mode(ref, line) -> str:
    """How the line's hull blueprint is come by: the user's choice where
    the line carries one, else read from the game data
    (orders.blueprint_mode — invented, an owned original, or a bought
    copy)."""
    if line["blueprint_mode"]:
        return line["blueprint_mode"]
    return orders.blueprint_mode(
        bool(ref.invention_sources_for_product(line["type_id"])),
        ref.blueprint_seeded(line["type_id"]),
    )


def order_invention_choice(conn, ref, line):
    """(InventionSource, Decryptor | None) an invented line is planned
    and costed at, or None — the line is not invented, or its choice does
    not resolve (a multi-source hull with no source picked, a decryptor
    the game data no longer holds). The LINE's own columns, whatever a
    pipeline of the same hull is set to (user ruling 2026-12-18)."""
    if order_blueprint_mode(ref, line) != orders.BLUEPRINT_INVENTED:
        return None
    source = ref.invention_source_for_product(
        line["type_id"], line["invention_source_blueprint_id"]
    )
    if source is None:
        return None
    decryptor = None
    if line["decryptor_type_id"]:
        decryptor = ref.decryptor(line["decryptor_type_id"])
        if decryptor is None:
            return None
    return source, decryptor


def order_bpc_runs(conn, ref, line) -> int | None:
    """The runs one job of the line's hull may hold on its blueprint: an
    invented copy's runs, a bought copy's (the line's runs_per_bpc; 1
    where none was entered — the usual faction copy), None for an owned
    original (uncapped; its runs_per_bpc where one was entered). The
    line's own figure, whatever a pipeline of the same hull runs on
    (user ruling 2026-12-18)."""
    mode = order_blueprint_mode(ref, line)
    if mode == orders.BLUEPRINT_INVENTED:
        choice = order_invention_choice(conn, ref, line)
        if choice is None:
            return None
        source, decryptor = choice
        return industry.invented_bpc(
            source.runs,
            decryptor.me_mod if decryptor else 0,
            decryptor.te_mod if decryptor else 0,
            decryptor.run_mod if decryptor else 0,
        )[2]
    if mode == orders.BLUEPRINT_BPC:
        return int(line["runs_per_bpc"] or 1)
    # An original: uncapped — unless Runs / BPC was entered all the same
    # (the Pipelines page's rule: the figure caps the runs per job
    # whatever the blueprint cost says).
    return int(line["runs_per_bpc"]) if line["runs_per_bpc"] else None


def order_default_me_te(conn, ref, line) -> tuple[int, int]:
    """The ME / TE a line STARTS from: what the hull's blueprint has on
    record (its blueprint_setting — the figure the Pipelines page and
    Settings write); else 0 / 0 for a bought copy (faction copies come
    unresearched); else, for a hull one of the pipelines' chains builds
    as a stage, the figure that chain builds it at (the intermediate
    defaults — one blueprint, one figure); else 0 / 0 (user ruling
    2026-12-20: a ship nothing is known about starts as one pasted on
    the Pipelines page does. Until then it started at the intermediate
    defaults — ME 10 where the user keeps them there: for a blueprint
    that is really ME 0 the plan bought a tenth too little and the hull
    jobs could not all start, while 0 / 0 for a researched one only buys
    too much). Read once, when the hull is added — the page writes it
    onto the line — and after that only for a line of an earlier
    development build that carries none."""
    blueprint = ref.blueprint_for_product(line["type_id"])
    if blueprint is None:
        return 0, 0
    row = conn.execute(
        "SELECT me_level, te_level FROM blueprint_setting WHERE blueprint_id = ?",
        (blueprint.blueprint_id,),
    ).fetchone()
    if row is not None:
        return int(row["me_level"]), int(row["te_level"])
    if order_blueprint_mode(ref, line) == orders.BLUEPRINT_BPC:
        return 0, 0
    if line["type_id"] in pipeline_chain_types(conn, ref):
        me, te = store.me_te_resolver(conn)(
            blueprint.blueprint_id, blueprint.activity_id
        )
        return int(me), int(te)
    return 0, 0


def order_me_te(conn, ref, line) -> tuple[int, int]:
    """The ME / TE the line's hull jobs run at — the LINE's own (user
    ruling 2026-12-18): an invented line's come from its invention
    choice; otherwise the figures entered on its row, each falling back
    to order_default_me_te while the line carries none."""
    choice = order_invention_choice(conn, ref, line)
    if choice is not None:
        source, decryptor = choice
        me, te, _runs = industry.invented_bpc(
            source.runs,
            decryptor.me_mod if decryptor else 0,
            decryptor.te_mod if decryptor else 0,
            decryptor.run_mod if decryptor else 0,
        )
        return me, te
    me, te = line["me"], line["te"]
    if me is None or te is None:
        default = order_default_me_te(conn, ref, line)
        me = default[0] if me is None else me
        te = default[1] if te is None else te
    return int(me), int(te)


def order_claims(conn) -> dict[int, dict[int, int]]:
    """{line_id: {type_id: units}} of spare stock the newest EXECUTED run
    held for each line for a run still to come (its 'held' shares).

    A line claims stock no standard line needs for the run it will use it
    in, and every run until then holds it: the hold raises the row's
    target, so the row stops rebuilding those units. The spare figure
    (the excess over target + one cycle's draw) therefore stops showing
    them one run later — the claim has to be remembered, or the next plan
    builds the same units again and takes their inputs as working stock
    (review 2026-12-17). The newest executed run is the record: a claim
    it no longer holds was used or given up. A claim is made only within
    its line's reach (orders.in_reach; user ruling 2026-12-20), and one the
    line's walk leaves unused in the plan that reads it — its need has
    moved out of reach, or is gone — lapses there (_order_plan)."""
    newest = conn.execute(
        "SELECT index_run_id FROM index_run WHERE status = 'complete' "
        "ORDER BY run_number DESC, index_run_id DESC LIMIT 1"
    ).fetchone()
    out: dict[int, dict[int, int]] = {}
    if newest is None:
        return out
    for row in conn.execute(
        "SELECT a.line_id, a.qty, i.type_id FROM index_run_item_order a "
        "JOIN index_run_item i USING (index_run_item_id) "
        "WHERE i.index_run_id = ? AND a.role = ?",
        (newest["index_run_id"], orders.ROLE_HELD),
    ):
        units = out.setdefault(row["line_id"], {})
        units[row["type_id"]] = units.get(row["type_id"], 0) + int(row["qty"])
    return out


def order_plan_lines(conn, run_number: int | None = None) -> list:
    """The order lines a plan of run `run_number` (default: the run a
    plan made now is for) works for, in priority order: every line of an
    OPEN order, and the lines of a DELIVERED order that run already
    carries shares of while it is still open.

    The second part (review 2026-12-17): marking an order delivered while
    the run that built it is still open must not cost the run its record
    of the order — the next ▶ Update stock would rewrite the run's shares
    without them, and with them went the line's cost in that run, the
    hulls it started there, and the netting of those hulls out of a
    pipeline's count. So that run keeps planning the line exactly as
    before; from the next run on a delivered order commits nothing. A
    cancelled order is released at once."""
    if run_number is None:
        run_number = planning_run_number(conn)
    newest = conn.execute(
        "SELECT index_run_id, run_number, status FROM index_run "
        "ORDER BY index_run_id DESC LIMIT 1"
    ).fetchone()
    carried: set[int] = set()
    if (
        newest is not None
        and newest["status"] != "complete"
        and newest["run_number"] == run_number
    ):
        carried = {
            row["line_id"]
            for row in conn.execute(
                "SELECT DISTINCT a.line_id FROM index_run_item_order a "
                "JOIN index_run_item i USING (index_run_item_id) "
                "WHERE i.index_run_id = ?",
                (newest["index_run_id"],),
            )
        }
    return [
        line
        for line in store.special_order_lines(conn)
        if line["order_status"] == "open"
        or (line["order_status"] == "delivered" and line["line_id"] in carried)
    ]


def _order_context(conn, ref, run_number: int) -> "_OrderContext | None":
    lines = [
        line
        for line in order_plan_lines(conn, run_number)
        if ref.blueprint_for_product(line["type_id"]) is not None
    ]
    if not lines:
        return None
    entries, early = _order_hull_settlement(conn)
    started: dict[int, int] = {}
    for entry in entries:
        started[entry["line_id"]] = (
            started.get(entry["line_id"], 0) + entry["started"]
        )
    outstanding = {
        line["line_id"]: max(0, line["quantity"] - started.get(line["line_id"], 0))
        for line in lines
    }
    # What the executed runs started for a line of an order still OPEN
    # is that order's ship until it is handed over (a delivered order's
    # are gone): never an input of another line (user ruling 2026-12-20).
    ships: dict[int, int] = {}
    for line in lines:
        units = started.get(line["line_id"], 0)
        if units > 0 and line["order_status"] == "open":
            ships[line["type_id"]] = ships.get(line["type_id"], 0) + units
    lines = [line for line in lines if outstanding[line["line_id"]] > 0]
    if not lines:
        return None
    # Hull jobs started early (_order_hull_settlement): the lines whose
    # hull is due in this run take first, in priority order — theirs
    # count as installed in the plan; a line not yet due only says so.
    due = [line for line in lines if line["target_run_number"] <= run_number]
    ahead = [line for line in lines if line["target_run_number"] > run_number]
    early_types: dict[int, int] = {}
    early_lines: dict[int, int] = {}
    for line in due + ahead:
        units = early(line, run_number, outstanding[line["line_id"]])
        if units <= 0:
            continue
        early_lines[line["line_id"]] = units
        if line["target_run_number"] <= run_number:
            early_types[line["type_id"]] = (
                early_types.get(line["type_id"], 0) + units
            )
        elif line["order_status"] == "open":
            # A line not yet due: the run cannot settle its early hulls
            # (the line says so), but they are that order's ships all the
            # same — off the pools and off what the jobs may draw, like
            # the ones an executed run started (check of 2026-12-20:
            # left in, a tight line of another order could take them as
            # "finished hulls a pipeline built to sell"). A due line's
            # are credited as installed (ctx.early) and reserved there.
            ships[line["type_id"]] = ships.get(line["type_id"], 0) + units
    return _OrderContext(
        run_number=run_number,
        lines=lines,
        outstanding=outstanding,
        # Due in this run: the target is this run, or has passed.
        hulls=frozenset(line["type_id"] for line in due),
        early=early_types,
        early_lines=early_lines,
        ships=ships,
    )


def _idle_order_ships(conn, ref, run_number: int) -> dict[int, int]:
    """{hull type: units} — the ships of the orders still OPEN when no
    line is owed a hull any more, so that there is no _OrderContext:
    what the executed runs started for their lines, built or in build,
    until the order is marked delivered (user ruling 2026-12-20: an
    order's ships are never an input).

    Second check 2026-12-20: the context — and the ships with it — ended
    with the last hull job. From then on a pipeline whose chain consumes
    that hull planned to draw the order's finished hulls and sized its
    row with them, and the day they were handed over the row was short
    by as many. Whether an order's hulls are set aside cannot depend on
    another order still being in work. Empty with no open order, and on
    every plan where the hulls are handed over and the order marked
    delivered."""
    lines = [
        line
        for line in order_plan_lines(conn, run_number)
        if line["order_status"] == "open"
        and ref.blueprint_for_product(line["type_id"]) is not None
    ]
    ships: dict[int, int] = {}
    if not lines:
        return ships
    entries, _early = _order_hull_settlement(conn)
    started: dict[int, int] = {}
    for entry in entries:
        started[entry["line_id"]] = (
            started.get(entry["line_id"], 0) + entry["started"]
        )
    for line in lines:
        units = started.get(line["line_id"], 0)
        if units > 0:
            ships[line["type_id"]] = ships.get(line["type_id"], 0) + units
    return ships


def _order_blacklist(conn, ref, hulls=frozenset()):
    """The production blacklist as an order's expansion reads it: the
    pipelines' finals and the order hulls due now stay buildable, as in
    Phase 2 (bom.expand itself never blacklists the product)."""
    blacklist = _blacklist_checker(conn, ref)
    if blacklist is None:
        return None
    exempt = {
        p["final_product_type_id"] for p in store.active_pipelines(conn)
    } | set(hulls)
    return lambda t: t not in exempt and blacklist(t)


def order_type_ids(conn, ref) -> set[int]:
    """Every type the planned special orders' chains hold, hulls
    included — what the price refresh and a plan must price for them
    (order_plan_lines: the open orders, and a delivered one the open run
    still carries). Empty with none, so the standard price sets are
    unchanged."""
    lines = order_plan_lines(conn)
    if not lines:
        return set()
    class_settings = store.get_class_settings(conn)
    me_te = store.me_te_resolver(conn)
    blacklist = _order_blacklist(conn, ref)
    ids: set[int] = set()
    for hull_id in {line["type_id"] for line in lines}:
        if ref.blueprint_for_product(hull_id) is None:
            continue
        ids |= set(
            bom.expand(
                ref, hull_id, 1, build_settings=class_settings, me_te=me_te,
                blacklist=blacklist,
            )
        )
    return ids


def _order_invention_vintage(conn, ref, snapshot: Snapshot, line) -> dict | None:
    """The invention economics of an invented line at this plan's prices
    — the index_run_invention figures, kept on the line when its hull's
    run is planned so its realized cost never follows today's prices."""
    choice = order_invention_choice(conn, ref, line)
    if choice is None:
        return None
    source, decryptor = choice
    settings = store.get_settings(conn)
    cost = costing.invention_cost(
        ref, settings, store.get_class_settings(conn), source, decryptor,
        price_of=lambda t: _landed_price(ref, settings, snapshot, t),
        adjusted_of=snapshot.adjusted,
    )
    return {
        "t1_blueprint_id": source.t1_blueprint_id,
        "decryptor_type_id": decryptor.type_id if decryptor else None,
        "probability": cost.probability,
        "invented_me": cost.me,
        "invented_te": cost.te,
        "runs_per_copy": cost.runs_per_copy,
        "datacores": [[t, q, price] for t, q, price in cost.datacores],
        "decryptor_unit_price": cost.decryptor_price,
        "invention_fee_per_attempt": cost.invention_fee,
        "copy_fee_per_attempt": cost.copy_fee,
        "cost_per_run": cost.cost_per_run,
    }


def _standard_draw(
    conn, ref, merged: dict[int, PlanItem], window, stock_of=None, ships=None
) -> dict[int, int]:
    """What the STANDARD jobs of the run being planned are set to draw of
    each type — worked out before any slot is allocated, for telling
    spare stock from stock the pipelines are about to use.

    `merged` is the standard plan after Phase 4. One pass down the
    chain (a consumer always sits shallower than what it draws): each
    row builds its deficit — a final its wave, a stage whatever brings
    it back to target after the draw found for it here, where that is
    more than Phase 4's one cycle — at the row's own rounding, and draws
    its inputs for those runs. It assumes every deficit is built (no
    slot contention, nothing bought instead), so it errs toward MORE
    draw, never less: stock is only called spare when it is.

    `stock_of(type_id, units)` turns a row's on hand + in flight into
    the stock the orders' schedule is worked out against (_order_plan:
    the hangar as the cycle found it — before this cycle's purchases
    and before any of its jobs), so the estimate — and what is spare —
    moves neither as purchases land nor as the sitting's jobs go in.
    With it every deficit is measured against that stock (third check
    2026-12-19: Phase 4's own deficit, which reads the hangar as it
    stands, was kept as a floor — after the sitting it read the inputs
    the jobs had drawn as missing and their output as stock, and what
    was spare moved with it).

    `ships`: {hull type: the open orders' own ships standing in that
    stock} (_order_plan). They are no chain stock (_chain_stock): a
    stage or a dual-role final a pipeline's chain draws is sized without
    them here too (second check 2026-12-20: counted in, the row's
    estimate was low by the ships and its inputs read spare by that
    much — while the plan itself now re-makes what they stand in
    for)."""
    draw_of = _draw_calculator(conn, ref)
    finals = {p["final_product_type_id"] for p in store.active_pipelines(conn)}
    draw: dict[int, int] = {}
    for item in sorted(merged.values(), key=lambda i: (i.depth, i.type_id)):
        if not item.buildable or not _type_known(ref, item.type_id):
            continue
        deficit = item.deficit_qty
        stock = item.on_hand_qty + item.in_progress_qty
        if stock_of is not None:
            stock = stock_of(item.type_id, stock)
        if ships:
            stock = max(0, stock - ships.get(item.type_id, 0))
        if item.type_id not in finals:
            if stock_of is None:
                deficit = max(
                    deficit,
                    item.target_stock_qty + draw.get(item.type_id, 0) - stock,
                )
            else:
                deficit = (
                    item.target_stock_qty
                    + max(item.cycle_need_qty, draw.get(item.type_id, 0))
                    - stock
                )
        elif stock_of is not None:
            # Phase 4's rule for a final (the wave, plus the component
            # share the free stock does not cover) over that stock.
            _credit, wave_left, _free = _final_wave(ref, item)
            deficit = wave_left + max(
                0, item.cycle_need_qty - item.requested_qty - stock
            )
        if deficit <= 0:
            continue
        runs = math.ceil(deficit / max(1, item.portion_size))
        _time_per_run, max_runs = window(item)
        jobs = math.ceil(runs / max_runs)
        if _saturating_reaction(ref, item):
            runs = jobs * max_runs
        for material_id, qty in draw_of(item, runs, jobs).items():
            draw[material_id] = draw.get(material_id, 0) + qty
    return draw


def _order_started(ctx: "_OrderContext", installed) -> dict[int, int]:
    """{line_id: hull units} of each DUE line already in build this
    cycle. Installs count to the orders first, the earliest line's
    first (user ruling 3, 2026-12-17 — _order_wave)."""
    left = {t: units for t, units in (installed or {}).items() if units > 0}
    started: dict[int, int] = {}
    for row in ctx.lines:
        if row["target_run_number"] > ctx.run_number:
            continue
        credit = min(ctx.outstanding[row["line_id"]], left.get(row["type_id"], 0))
        if credit > 0:
            left[row["type_id"]] -= credit
            started[row["line_id"]] = credit
    return started


def _open_run(conn, run_number: int) -> tuple[int | None, str | None, dict]:
    """(index_run_id, orders_since, orders_stock) of the run a plan of
    `run_number` re-plans in place — the newest run, while it is not
    executed and carries that number — or (None, None, {}): a new run,
    with nothing recorded against it yet. orders_since: the moment the
    run first carried an order's share (None until a plan has);
    orders_stock: {type_id: (highest stock, growth, inferred purchases)}
    as its last plan left it."""
    row = conn.execute(
        "SELECT index_run_id, run_number, status, orders_since, orders_stock "
        "FROM index_run ORDER BY index_run_id DESC LIMIT 1"
    ).fetchone()
    if row is None or row["status"] == "complete" or int(row["run_number"]) != run_number:
        return None, None, {}
    stock: dict[int, tuple[int, int, int]] = {}
    if row["orders_since"] and row["orders_stock"]:
        try:
            stock = {
                # (the highest the stock stood, how far it has grown,
                # the purchases inferred from hull jobs in build — 0
                # where the last plan kept none)
                int(t): (int(v[0]), int(v[1]), int(v[2]) if len(v) > 2 else 0)
                for t, v in json.loads(row["orders_stock"]).items()
            }
        except (ValueError, TypeError, IndexError):
            stock = {}
    return int(row["index_run_id"]), row["orders_since"], stock


def _order_run_record(conn, index_run_id: int | None) -> dict[int, dict[int, dict[str, int]]]:
    """{line_id: {type_id: {role: units}}} — how the run's own record has
    each line come by what it takes in that run: its own stock, spare
    stock (the claims it holds for later runs: 'held'), working stock,
    and what was bought for it. Empty before the run's first plan is
    persisted."""
    record: dict[int, dict[int, dict[str, int]]] = {}
    if index_run_id is None:
        return record
    kept = orders.DRAW_ROLES | {orders.ROLE_HELD}
    for row in store.order_run_rows(conn, index_run_id=index_run_id):
        if row["role"] in kept:
            roles = record.setdefault(row["line_id"], {}).setdefault(row["type_id"], {})
            roles[row["role"]] = roles.get(row["role"], 0) + int(row["qty"])
    return record


def _order_plan(
    conn, ref, merged: dict[int, PlanItem], snapshot: Snapshot, ctx: _OrderContext,
    installed: dict[int, int] | None = None,
    cycle_jobs: dict[int, list[int]] | None = None,
    holds: dict | None = None,
) -> OrderPlan:
    """Schedule the open lines against ctx.run_number. `merged` is the
    STANDARD plan after Phase 4, worked out with nothing of this cycle
    installed (its rows' stock and targets say what the pipelines need);
    nothing in it is changed here. `installed` is this cycle's installs
    per type (_installed_this_cycle, the due orders' early jobs
    included); `cycle_jobs` the jobs of the ORDERS' cycle one by one
    (_jobs_this_cycle after _order_cycle_cut); `holds` the live for-sale
    holds' bites `merged` was netted with (holds.bites — the same ones,
    so the two cannot disagree).

    The stock the lines are scheduled against is the hangar AS THE CYCLE
    FOUND IT (second and third check of the review's fixes, 2026-12-19)
    — what is on hand and in flight,

    * plus what THIS CYCLE'S JOBS DREW — every job still IN FLIGHT that
      started since the orders' cycle began (`cycle_jobs`:
      _jobs_this_cycle(…, in_flight=True) after _order_cycle_cut), the
      pipelines' as much as the orders', each at its own once-per-job
      rounding (the hull jobs of due lines as orders.Line.started packs
      them, at the line's ME): those units were in the hangar when the
      sitting began. A job already DELIVERED is history: its output is
      in the hangar and what it drew is gone;
    * less what those jobs MAKE: it is delivered at the next sitting,
      so it is no stock of the run being planned (a stage the schedule
      builds in this run for a later one IS that output) — the units an
      alchemy formula started this cycle is credited as included;
    * EXCEPT what a job is bringing of an item the date forces and that
      is still to be had (the build-ahead list's units: before the
      sitting, an outside job building the item ahead). Those units
      count against the list (`in_flight`, _order_prebuild), so what
      they DREW is gone like a delivered job's — not added back. Second
      check 2026-12-20: added back, an outside job's inputs read as
      still in the hangar while its output already counted; where they
      are list items themselves (Genetic Safeguard Filter is built from
      three of them) they dropped off the list, their rows set out to
      build the orders' share in-cycle, and the Buy list stood 30B
      higher until the job was delivered. Which units those are is the
      schedule's own answer, so it is worked out again without their
      draw until the answer stands still (it can only grow, and no
      type counts for more than is in flight of it; one pass on every
      plan with nothing built ahead in flight);
    * less the purchases that have LANDED: what the run's purchase
      record holds of the type, bought since the run first carried an
      order (store.run_purchased_units, index_run.orders_since — what
      was bought before that was stock when the orders' record was
      first made), as far as the stock itself has grown since, plan
      over plan (index_run.orders_stock: the highest it has stood, so
      units that leave and come back are not a purchase arriving). A
      purchase in the hangar is not the pipelines' stock, and not
      spare; one still on its way is not in the hangar at all, and
      changes nothing yet.

    So the schedule — each line's record, and its cost — is the same
    before the purchases land, after them, and after the sitting: the
    lines are scheduled WHOLE each time, against the same hangar, and
    the rows work out from the real one what is still to buy and to
    install. Derived from the hangar as it stands instead, a line's
    record of what it BOUGHT turned into "taken from stock" the moment
    the purchase landed (116B of 981B on the user's three orders after
    buying the Buy list); and after the sitting the stages installed for
    a later run were scheduled, and their inputs bought, a second time —
    their output read as stock an earlier line could take, the inputs
    they drew as missing (third check: the Buy list of the user's three
    orders went from 4.3B to 54.7B, 509 shares moved and the build-ahead
    list came back for the index just installed). Stock that arrives any
    other way — built ahead, moved in — is in no purchase record and
    counts as stock, as before."""
    settings = store.get_settings(conn)
    class_settings = store.get_class_settings(conn)
    me_te = store.me_te_resolver(conn)
    blacklist = _order_blacklist(conn, ref, ctx.hulls)
    pipeline_finals = {
        p["final_product_type_id"] for p in store.active_pipelines(conn)
    }
    window = _job_windower(conn, ref)
    draw_of = _draw_calculator(conn, ref)
    window_seconds = settings.max_run_duration_hours * 3600.0
    chain, buy_cost = _chain_coster(conn, ref, snapshot)

    chains: dict[int, dict] = {}
    limits: dict[int, int | None] = {}
    figures: dict[int, tuple[int, int]] = {}
    hull_job_runs: dict[int, int] = {}
    invention: dict[int, dict] = {}
    lines: list[orders.Line] = []
    started = _order_started(ctx, installed)
    in_build: dict[int, int] = {}
    in_build_of: dict[int, dict[int, int]] = {}
    # Every line's own blueprint figures first.
    for row in ctx.lines:
        limits[row["line_id"]] = order_bpc_runs(conn, ref, row)
        figures[row["line_id"]] = order_me_te(conn, ref, row)
    for row in ctx.lines:
        line_id, hull_id = row["line_id"], row["type_id"]
        # The hull's ME / TE are the LINE's own (user ruling 2026-12-18)
        # — for this line's expansion and its hull job only: the same
        # blueprint under another line, or in a standard chain, keeps the
        # figure it is built at there.
        own = figures[line_id]
        hull_blueprint = ref.blueprint_for_product(hull_id).blueprint_id

        def line_me_te(blueprint_id, activity_id, _hull=hull_blueprint, _own=own):
            if blueprint_id == _hull:
                return _own
            return me_te(blueprint_id, activity_id)

        items = bom.expand(
            ref, hull_id, ctx.outstanding[line_id],
            build_settings=class_settings, me_te=line_me_te, blacklist=blacklist,
        )
        chains[line_id] = items
        hull_probe = None
        nodes: dict[int, orders.Node] = {}
        for type_id, bom_item in items.items():
            if not bom_item.buildable:
                nodes[type_id] = orders.Node(type_id, bom_item.name, bom_item.depth)
                continue
            # The planner's own job math: a throwaway plan row gives the
            # window (runs per job at this item's time), the draw (the
            # game's once-per-job rounding at its ME and facility) and
            # the rounding class.
            probe = PlanItem(
                type_id=type_id, name=bom_item.name,
                item_class=bom_item.item_class, depth=bom_item.depth,
                blueprint_id=bom_item.blueprint_id,
                activity_id=bom_item.activity_id,
                portion_size=bom_item.portion_size,
            )
            is_hull = type_id == hull_id
            if is_hull:
                probe.bpc_runs_limit = limits[line_id]
                # Every run of this probe is the line's: its draw at the
                # line's ME, its job time at the line's TE.
                probe.order_groups = ((_ALL_RUNS, 0, own[0]),)
                probe.te_override = own[1]
                hull_probe = probe
            elif (
                type_id in merged
                and merged[type_id].bpc_runs_limit is not None
            ):
                # A stage the PIPELINES also make is installed on their
                # row, in jobs of that row's Runs / BPC — a hull that is
                # the input of another hull (the Archons under an order's
                # Salvations), on its pipeline's copies. Sized at the time
                # window alone the schedule packed 18 of them into 3 jobs
                # where the row installs 18: with the game's once-per-job
                # rounding those jobs draw a few components more than the
                # schedule had built for them, and an order's own hull
                # started a run late for want of them (second check
                # 2026-12-20: one Nidhoggur of 60 and one Zirnitra of 100
                # on the user's orders).
                probe.bpc_runs_limit = merged[type_id].bpc_runs_limit
            # (Where NO pipeline builds the type and it is the hull of a
            # line due in the stage's run, the row is the orders' alone
            # and takes that line's Runs / BPC — while this probe packs
            # the stage by the window: PROJECT.md §11 limit (44). A rule
            # that gave the stage that line's copies was built and backed
            # out the same day, 2026-12-20: the check of it found it
            # rounding a one-unit stage up to a whole copy, flipping
            # between two plans, and overriding a due line's own figure.)
            time_per_run, max_runs = window(probe)
            if is_hull:
                hull_job_runs[line_id] = max_runs
            nodes[type_id] = orders.Node(
                type_id, bom_item.name, bom_item.depth, True,
                bom_item.activity_id, bom_item.portion_size,
                # One index run of lead; more only where a single run of
                # the job outlasts the window.
                lead=max(1, _ceil(time_per_run / window_seconds)),
                max_runs_per_job=max_runs,
                # A reaction the PIPELINES also run fills its slots'
                # windows in the plan; the line asks for its own runs
                # and that rounding is the row's (orders.job_sizing). A
                # reaction only the order needs runs no full window.
                saturating=(
                    not is_hull
                    and type_id in merged
                    and _saturating_reaction(ref, probe)
                ),
                exact=is_hull or _exact_total(ref, pipeline_finals, probe),
                draw=lambda runs, jobs, probe=probe: draw_of(probe, runs, jobs),
            )
        # Hulls of a DUE line already started this cycle — installs count
        # to the orders first, the earliest line's first (_order_wave):
        # what those jobs drew from the level below is inside them, out
        # of the hangar (in_build).
        credit = started.get(line_id, 0) if hull_probe is not None else 0
        if credit:
            runs, jobs = orders.job_sizing(nodes[hull_id], credit)
            if runs > 0:
                inside = in_build_of[line_id] = {
                    material_id: qty
                    for material_id, qty in draw_of(hull_probe, runs, jobs).items()
                    if material_id != hull_id
                }
                for material_id, qty in inside.items():
                    in_build[material_id] = in_build.get(material_id, 0) + qty
        lines.append(
            orders.Line(
                line_id, hull_id, ctx.outstanding[line_id],
                int(row["target_run_number"]), nodes, started=credit,
            )
        )
        if row["target_run_number"] <= ctx.run_number:
            vintage = _order_invention_vintage(conn, ref, snapshot, row)
            if vintage is not None:
                invention[line_id] = vintage

    # The stock the lines may use. Per buildable type: what no order
    # owns (on hand + in flight, less the units executed runs built for
    # the lines), and of that the part no standard line needs — all of
    # it for a type outside every standard chain, the excess over target
    # plus one cycle's draw inside one, nothing of a pipeline's own
    # finished hulls (they are bound for sale).
    # Only the lines being planned own anything (review 2026-12-17): a
    # cancelled order's built stock, and what a finished line built and
    # never used, are released — counted for ever, they kept the next
    # order from stock that was sitting in the hangar. A claim (spare
    # stock an executed run held for a line — order_claims) is that
    # line's alone too: out of `free` and `spare`, handed to it first.
    planned = {row["line_id"] for row in ctx.lines}
    own = {
        line_id: units
        for line_id, units in order_own_stock(conn).items()
        if line_id in planned
    }
    claims = {
        line_id: units
        for line_id, units in order_claims(conn).items()
        if line_id in planned
    }
    # The buildable types outside every standard chain: no pipeline row
    # re-makes one, so a line may claim it at any distance. Every other
    # type is claimed — and a claim taken — only within its line's reach
    # (orders.in_reach; user ruling 2026-12-20, review question H).
    off_chain = {
        type_id
        for items in chains.values()
        for type_id, bom_item in items.items()
        if bom_item.buildable and type_id not in merged
    }

    def set_aside(standing) -> dict[int, int]:
        """Units of each type some line owns: built for it by an
        executed run, or claimed for it (`standing`)."""
        owned: dict[int, int] = {}
        for record in (own, standing):
            for units in record.values():
                for type_id, qty in units.items():
                    owned[type_id] = owned.get(type_id, 0) + qty
        return owned

    # This cycle's jobs, one by one (see the docstring): what each made
    # and what it drew. The hulls credited to due lines are in in_build
    # already — the due orders' early jobs first, which no job of this
    # cycle stands for.
    cycle_out: dict[int, int] = {
        type_id: sum(job_units) for type_id, job_units in (cycle_jobs or {}).items()
    }
    credited: dict[int, int] = {}
    for row in ctx.lines:
        credit = started.get(row["line_id"], 0)
        if credit:
            credited[row["type_id"]] = credited.get(row["type_id"], 0) + credit
    formulas = {
        route.unrefined_id: route.formula
        for route in ref.alchemy_routes().values()
    }
    # The jobs that drew something the schedule may ask about, each with
    # the row its draw is worked out on: [(type, probe, units of each
    # job the hull credit leaves)].
    drawing: list[tuple[int, PlanItem, list[int]]] = []
    for type_id, job_units in (cycle_jobs or {}).items():
        source = merged.get(type_id)
        if source is None or not source.buildable:
            source = next(
                (
                    items[type_id]
                    for items in chains.values()
                    if type_id in items and items[type_id].buildable
                ),
                None,
            )
        if not _type_known(ref, type_id):
            continue
        if source is not None:
            probe = PlanItem(
                type_id=type_id, name=source.name, item_class=source.item_class,
                depth=source.depth, blueprint_id=source.blueprint_id,
                activity_id=source.activity_id, portion_size=source.portion_size,
            )
        elif type_id in formulas:
            # An alchemy formula the plan itself proposed: its row is
            # added after Phase 4 (_alchemy_pass), so neither the
            # pre-pass nor a chain holds it — and what its jobs drew
            # (fuel blocks, moon materials) was in the hangar when the
            # sitting began like every other job's (fifth check
            # 2026-12-20: left out, the orders read the fuel blocks low
            # by the formulas' draw after every sitting).
            formula = formulas[type_id]
            probe = PlanItem(
                type_id=type_id, name=ref.type_info(type_id).name,
                item_class="reactions", depth=0,
                blueprint_id=formula.blueprint_id,
                activity_id=config.ACTIVITY_REACTION,
                portion_size=formula.portion_size,
            )
        else:
            continue
        portion = max(1, probe.portion_size)
        # The credited hulls come out of the WAVE's count (`installed`:
        # the buying cycle's cut, delivered jobs included) — a wider set
        # than the jobs listed here (in flight, since the orders' cut).
        # The credit is taken first from the jobs this list leaves out,
        # so only what is left of it skips a job that is in it (fourth
        # check 2026-12-19: skipped by the whole credit, the pipelines'
        # in-flight jobs of a hull whose order jobs were delivered, or
        # started before the run was first planned, lost their draw).
        early = ctx.early.get(type_id, 0)
        outside = max(
            0, (installed or {}).get(type_id, 0) - early - sum(job_units)
        )
        skip = max(0, credited.get(type_id, 0) - early - outside)
        left = []
        for units in job_units:
            if skip >= units:
                skip -= units
                continue
            left.append(units - skip)
            skip = 0
        if left:
            drawing.append((type_id, probe, left))

    def drew(ahead: dict[int, int]) -> dict[int, int]:
        """What this cycle's jobs in flight drew, per material — less
        the draw of the units `ahead` ({type: units}: what a job is
        bringing for the build-ahead list, see the docstring), taken
        from the type's jobs in the order ESI lists them. A job only
        partly ahead keeps the rest of ITS draw: the whole job's, less
        what a job of the ahead runs alone would have drawn."""
        cycle_in: dict[int, int] = {}
        for type_id, probe, jobs in drawing:
            portion = max(1, probe.portion_size)
            gone = ahead.get(type_id, 0)
            for units in jobs:
                runs = units // portion
                draw = draw_of(probe, runs, 1)
                if gone > 0:
                    taken = min(units, gone)
                    gone -= taken
                    ahead_runs = min(runs, _ceil(taken / portion))
                    if ahead_runs >= runs:
                        continue
                    part = draw_of(probe, ahead_runs, 1)
                    draw = {
                        material_id: qty - part.get(material_id, 0)
                        for material_id, qty in draw.items()
                    }
                for material_id, qty in draw.items():
                    if material_id != type_id and qty > 0:
                        cycle_in[material_id] = cycle_in.get(material_id, 0) + qty
        return cycle_in
    # Another order's ships are never an input (user ruling 2026-12-20).
    # A hull can be an input of another hull (a Salvation is built from
    # an Archon), and where the date forces that level the line takes
    # working stock: a PIPELINE's finished hulls may serve — the line
    # says so (WARN_HULLS, below) — but the hulls started for the open
    # orders' own lines are those orders' ships, in the hangar or in
    # build until they are handed over. Counted as stock, a Salvation
    # line due now took the Archons of the order beside it (review
    # 2026-12-18). Off the pools: the executed runs' (ctx.ships), and
    # of the hulls credited to the due lines this cycle the part that
    # stands in the stock read here — the early ones and the wave's
    # jobs the list above leaves out (delivered, or started before the
    # run was first planned); the rest is in `cycle_out` already.
    ships = dict(ctx.ships)
    hulls_in_flight: dict[int, int] = {}
    for type_id, credit in credited.items():
        early = ctx.early.get(type_id, 0)
        listed = sum((cycle_jobs or {}).get(type_id, ()))
        outside = max(0, (installed or {}).get(type_id, 0) - early - listed)
        standing = min(credit, early + outside)
        if standing > 0:
            ships[type_id] = ships.get(type_id, 0) + standing
        # (the rest of the credit is in `cycle_out`: the due lines' hull
        # jobs in flight — the orders' ships as well, and never what an
        # outside job is building ahead for the list: `in_flight`, below)
        hulls_in_flight[type_id] = credit - standing
    # ... and what an alchemy formula started this cycle is credited as
    # (_apply_unrefined_credits counts the unrefined units in flight as
    # their reprocess outputs): that part of a row's credit is this
    # cycle's output too.
    yield_ = settings.alchemy_reprocess_yield
    if settings.alchemy_enabled and yield_ > 0:
        # (what is left of each row's credit and of the open run's hidden
        # units, where several formulas credit one row)
        credit_left: dict[int, int] = {}
        hidden_left: dict[int, int] = {}
        for route in ref.alchemy_routes().values():
            made = cycle_out.get(route.unrefined_id, 0)
            if made <= 0:
                continue
            pool = snapshot.on_hand.get(
                route.unrefined_id, 0
            ) + snapshot.in_progress.get(route.unrefined_id, 0)
            for out_id, base_qty in (
                (route.composite_id, route.composite_qty), *route.recovered
            ):
                row = merged.get(out_id)
                if row is None:
                    continue
                if out_id not in credit_left:
                    # The credit the row was given before any hold bit
                    # (_apply_unrefined_credits; 0 where the plan runs
                    # with alchemy off and credits nothing) ...
                    held = row.held_from_credit_qty or 0
                    credit_left[out_id] = row.alchemy_credit_qty + held
                    # ... and, of what a live hold took off it, the part
                    # that is THIS cycle's for-sale formulas still in
                    # flight: the open run's hold, less what is delivered
                    # of it (holds.Bite.open_in_flight). A pile — an
                    # older hold's, or the open run's own once delivered
                    # — is no formula of this cycle (_cycle_credit).
                    bite = (holds or {}).get(out_id)
                    hidden_left[out_id] = min(
                        held, bite.open_in_flight if bite else 0
                    )
                if credit_left[out_id] <= 0:
                    continue
                credit = _cycle_credit(
                    pool, made, base_qty, yield_,
                    credit_left[out_id], hidden_left[out_id],
                )
                gross = min(
                    credit_left[out_id], _cycle_gross(pool, made, base_qty, yield_)
                )
                credit_left[out_id] -= gross
                hidden_left[out_id] = max(0, hidden_left[out_id] - gross)
                if credit > 0:
                    cycle_out[out_id] = cycle_out.get(out_id, 0) + credit
    open_id, since, tracked = _open_run(conn, ctx.run_number)
    purchased = store.run_purchased_units(conn, open_id, since)
    recorded = dict(purchased)  # the purchase record alone (off_book, below)
    # A unit inside a hull job in build was in the hangar when the job
    # started. Where the run's record has the line BUY it — beyond what
    # the record took for it from stock — it was bought, whether or not
    # ESI's wallet shows the purchase (an owner whose buys are not
    # counted, a trade outside the market): the record stands, and the
    # line's cost with it.
    record = _order_run_record(conn, open_id)
    inferred: dict[int, int] = {}
    for line_id, inside in in_build_of.items():
        for type_id, units in inside.items():
            roles = record.get(line_id, {}).get(type_id, {})
            taken = sum(
                roles.get(role, 0)
                for role in (orders.ROLE_OWN, orders.ROLE_SPARE, orders.ROLE_STOCK)
            )
            inferred[type_id] = inferred.get(type_id, 0) + max(
                0, min(roles.get(orders.ROLE_BUY, 0), units - taken)
            )
    # ... and stays so: what an earlier plan of the run inferred for a
    # type is kept (index_run.orders_stock) while hull jobs that drew it
    # are in build. Read afresh from the record each time, the figure
    # fed the next record and shrank with it — with purchases ESI does
    # not show, a line's record and cost crept over four to six presses
    # with nothing changing (third check 2026-12-19).
    for type_id in inferred:
        kept = tracked.get(type_id)
        if kept is not None and kept[2] > inferred[type_id]:
            inferred[type_id] = kept[2]
    for type_id, units in inferred.items():
        if units > purchased.get(type_id, 0):
            purchased[type_id] = units
    # What "the market beats building it" is worth in UNITS (review
    # 2026-12-18): per buildable type with a book on record, the units
    # its sell ladders hold at or below the chain cost — the fill-aware
    # rule the standard plan splits a row by (_market_split, v1.26). A
    # type with no book is judged on its quote alone, as before.
    ladders = _LadderLookup(snapshot, settings, ref)
    cheap: dict[int, int] = {}
    for items in chains.values():
        for type_id, bom_item in items.items():
            if (
                not bom_item.buildable
                or type_id in cheap
                or not ladders.has_ladder(type_id)
            ):
                continue
            built = chain(type_id)[0]
            cheap[type_id] = sum(
                take
                for landed, _price, take, _venue in ladders.rungs_taken(
                    type_id, _SYNTHETIC_HUB_DEPTH
                )
                if landed <= built
            )
    def fill_cost(type_id: int, units: int, behind: int = 0):
        """(landed ISK, units beyond the books) of buying `units` — the
        order books walked for the whole quantity, starting `behind`
        units down them (what is bought of the type ahead of these: the
        book's cheap units go to the market-beaten part first, and what
        is already bought took its rungs — second check 2026-12-19:
        walked from the top, date-forced units behind 411 cheap ones
        read 4.1B to buy where the book charges 6.8B); None with no
        book."""
        if not ladders.has_ladder(type_id):
            return None
        fill = ladders.direct_fill(type_id, behind + units)
        if fill.raw_average is None:
            return None
        cost = fill.landed_cost
        beyond = fill.unfilled if fill.remainder_venue is None else 0
        if behind > 0:
            ahead = ladders.direct_fill(type_id, behind)
            if ahead.raw_average is not None:
                cost -= ahead.landed_cost
                beyond -= ahead.unfilled if ahead.remainder_venue is None else 0
        return cost, max(0, min(beyond, units))

    # What jobs started this cycle are bringing of each type — out of the
    # stock the schedule is worked out against, in the rows' stock — the
    # due lines' own hull jobs apart (their ships: never an input).
    # Before the sitting that is an outside job building a list item
    # ahead: it counts against the date-forced units, on the list and on
    # the row (check of 2026-12-20).
    in_flight = {
        type_id: units - hulls_in_flight.get(type_id, 0)
        for type_id, units in cycle_out.items()
        if units - hulls_in_flight.get(type_id, 0) > 0
    }
    # The schedule — worked out again while what the jobs in flight are
    # bringing FOR THE LIST changes (the docstring's exception: those
    # units' draw is gone, not added back), and while a remembered claim
    # is left unused by its line's walk (user ruling 2026-12-20: it lapses —
    # back into the stock every line shares; set aside for a line that
    # does not take it, it was in nobody's pool while the run was open,
    # and another line's tight date bought what sat in the hangar).
    # Nothing in flight for the list and every claim taken, as on almost
    # every plan: one pass.
    ahead: dict[int, int] = {}
    standing = claims
    for attempt in range(_AHEAD_PASSES):
        cycle_in = drew(ahead)
        stock_track: dict[int, tuple[int, int, int]] = {}
        landed: dict[int, int] = {}

        def stock_of(
            type_id: int, units: int, cycle_in=cycle_in,
            stock_track=stock_track, landed=landed,
        ) -> int:
            """`units` on hand and in flight as the cycle found them
            (see the docstring): with what this cycle's jobs drew and
            without what they make, less the purchases that have landed
            — what the record shows bought, as far as this stock has
            GROWN past the highest it stood at since the run first
            carried an order."""
            units = max(
                0,
                units
                + in_build.get(type_id, 0)
                + cycle_in.get(type_id, 0)
                - cycle_out.get(type_id, 0),
            )
            last = tracked.get(type_id)
            high, growth = units, 0
            if last is not None:
                high = max(last[0], units)
                growth = last[1] + high - last[0]
            stock_track[type_id] = (high, growth, inferred.get(type_id, 0))
            arrived = min(purchased.get(type_id, 0), growth)
            if arrived > 0:
                landed[type_id] = arrived
            return max(0, units - arrived)

        standard_draw = _standard_draw(conn, ref, merged, window, stock_of, ships)
        # Every buildable type of the chains, as the cycle found it (asked
        # once a pass: stock_of keeps the marks of what has landed).
        found: dict[int, int] = {}
        for items in chains.values():
            for type_id, bom_item in items.items():
                if not bom_item.buildable or type_id in found:
                    continue
                row = merged.get(type_id)
                found[type_id] = stock_of(
                    type_id,
                    row.on_hand_qty + row.in_progress_qty
                    if row is not None
                    else snapshot.on_hand.get(type_id, 0)
                    + snapshot.in_progress.get(type_id, 0),
                )

        def pools_with(standing, found=found, standard_draw=standard_draw):
            """The pools the lines share, with the claims `standing`
            ({line_id: {type_id: units}}) set aside for their lines and
            everything else in the stock every line may take — this
            pass's stock, worked out afresh for each set of claims (the
            schedule consumes its pools; the what-if asks for a set per
            index)."""
            owned = set_aside(standing)
            free: dict[int, int] = {}
            spare: dict[int, int] = {}
            for type_id, units in found.items():
                row = merged.get(type_id)
                unowned = max(
                    0, units - owned.get(type_id, 0) - ships.get(type_id, 0)
                )
                if row is None:
                    unneeded = unowned
                else:
                    # ... over the target and what this run's standard
                    # jobs are set to draw: one cycle's draw, or more
                    # where the rows above are catching up
                    # (_standard_draw; review 2026-12-18 — measured
                    # against one cycle's draw alone, units the pipelines
                    # were about to use counted as spare, and a claim on
                    # them, held for an order runs away, made the row
                    # rebuild them at once and buy the inputs).
                    unneeded = (
                        0
                        if type_id in pipeline_finals or not row.buildable
                        else max(
                            0,
                            unowned
                            - row.target_stock_qty
                            - max(row.cycle_need_qty, standard_draw.get(type_id, 0)),
                        )
                    )
                free[type_id] = unowned
                spare[type_id] = unneeded
            return orders.Pools(
                free=free,
                spare=spare,
                own={line.line_id: dict(own.get(line.line_id, {})) for line in lines},
                slots=dict(snapshot.slots_available),
                claimed={
                    line.line_id: dict(standing.get(line.line_id, {}))
                    for line in lines
                },
                outside=off_chain,
                cheap=cheap,
            )

        pools = pools_with(standing)
        schedule = orders.schedule(
            lines, ctx.run_number, pools, buy_cost, lambda t: chain(t)[0]
        )
        off_book = _order_off_book(conn, snapshot, open_id, since, recorded, landed)
        prebuild = _order_prebuild(
            ref, schedule, ctx.run_number, chains, window, draw_of,
            lambda t: chain(t)[0], buy_cost, fill_cost, landed, off_book,
            in_flight=in_flight,
        )
        bringing = {row["type_id"]: row["qty"] for row in prebuild["in_build"]}
        # Settled once nothing more counts as built ahead. It only grows
        # — taking a job's draw away can force more of its inputs, never
        # fewer — and no type can count for more than is in flight of
        # it, so this ends; a figure that falls back is kept.
        grown = {
            type_id: max(ahead.get(type_id, 0), bringing.get(type_id, 0))
            for type_id in set(ahead) | set(bringing)
        }
        # What the walks left of the remembered claims (schedule() took
        # the rest out of pools.claimed): no line takes it in this plan.
        lapsed = _claims_left(pools)
        if grown == ahead and not lapsed:
            break
        ahead = grown
        standing = _claims_less(standing, lapsed)
    else:
        log.warning(
            "special orders: what the jobs in flight are building ahead, or "
            "the claims still standing, did not settle in %d workings of "
            "the schedule — the last one stands",
            _AHEAD_PASSES,
        )
    # A pipeline's finished hulls taken as an input (user ruling
    # 2026-12-20: allowed where the date leaves no time to build one —
    # "takes pipeline stock" alone did not say that the stock was hulls
    # built to sell).
    for row in ctx.lines:
        result = schedule.lines.get(row["line_id"])
        if result is None:
            continue
        hulls_taken: dict[int, int] = {}
        for stage in result.stages:
            if stage.role == orders.ROLE_STOCK and stage.type_id in pipeline_finals:
                hulls_taken[stage.type_id] = (
                    hulls_taken.get(stage.type_id, 0) + stage.qty
                )
        if hulls_taken:
            names = ", ".join(
                f"{qty:,} {name}"
                for name, qty in sorted(
                    (ref.type_info(t).name, qty) for t, qty in hulls_taken.items()
                )
            )
            result.warn(
                orders.WARN_HULLS,
                f"takes finished hulls a pipeline built to sell: {names} — "
                "the date leaves no time to build them for this line; they "
                "are no longer there to sell, and nothing is bought in "
                "their place",
            )
    # A line not yet due whose hull jobs ESI shows already started: the
    # plan cannot settle them before the run that owes the hull, and
    # until then it keeps building for it. Say so.
    for row in ctx.lines:
        units = ctx.early_lines.get(row["line_id"], 0)
        result = schedule.lines.get(row["line_id"])
        if units and result is not None and row["target_run_number"] > ctx.run_number:
            result.warn(
                orders.WARN_EARLY,
                f"ESI shows {units} {ref.type_info(row['type_id']).name} "
                f"job{'s' if units != 1 else ''} already started for this line "
                f"— set the order's target index to {ctx.run_number} to count "
                f"{'them' if units != 1 else 'it'} now; until then the plan "
                f"keeps building for index {row['target_run_number']}",
            )
    # A type no line asks about in this plan keeps the mark the last
    # plan left: it may be asked about again.
    for type_id, mark in tracked.items():
        stock_track.setdefault(type_id, mark)
    return OrderPlan(
        run_number=ctx.run_number,
        schedule=schedule,
        lines={row["line_id"]: row for row in ctx.lines},
        outstanding=dict(ctx.outstanding),
        hulls=ctx.hulls,
        chains=chains,
        bpc_limits=limits,
        invention=invention,
        figures=figures,
        prebuild=prebuild,
        in_flight=in_flight,
        landed=landed,
        stock_track=stock_track,
        hull_job_runs=hull_job_runs,
        # (the rows hold this cycle's in-flight hulls too, which the
        # schedule's stock has set aside already: every credited hull)
        ships={
            type_id: ctx.ships.get(type_id, 0) + credited.get(type_id, 0)
            for type_id in set(ctx.ships) | set(credited)
        },
        target_options=_order_target_options(
            ctx, lines, pools_with, claims, buy_cost, lambda t: chain(t)[0]
        ),
    )


def _order_off_book(conn, snapshot: Snapshot, open_id, since, recorded, landed) -> dict:
    """Of the purchases that have landed, the units whose rungs the book
    this schedule is decided on NO LONGER holds: on today's book, all
    of them; on a run's saved set (Snapshot.priced_at), those bought
    before it was saved. The build-ahead list walks its cost to buy
    behind the others only (third check 2026-12-19: after a Re-Plan
    @ Today's $$$ it skipped the bought units a second time, down a
    book they had already left).

    What has landed is taken to be the EARLIEST purchases (the ones
    from before the set was saved came first): counted the other way
    round, a later purchase still on its way pushed the landed ones
    back onto a book they had left."""
    if snapshot.priced_at is None or since is None:
        return dict(landed)
    later = max(
        store.utc_text(since) or "", store.utc_text(snapshot.priced_at) or ""
    )
    after_set = store.run_purchased_units(conn, open_id, later or since)
    return {
        type_id: min(
            units,
            max(0, recorded.get(type_id, 0) - after_set.get(type_id, 0)),
        )
        for type_id, units in landed.items()
    }


# How often the orders' schedule is worked out at most while what the
# jobs in flight are bringing for the build-ahead list still grows
# (_order_plan): once for the item itself, once more for each level of
# its inputs that is being built ahead at the same time — the loop ends
# when nothing more is added, which it must (the figure only grows and
# is bounded by what is in flight). A backstop, far above anything the
# user's data needs (their own sitting without the list: 4), that logs.
# The same loop lets a remembered claim lapse that its line's walk
# leaves unused (user ruling 2026-12-20) — each working can only take claims
# away, so that ends too; a claim still unused at the backstop stays
# set aside for the plan, as every unused claim did before the rule.
_AHEAD_PASSES = 12


def _claims_left(pools) -> dict[int, dict[int, int]]:
    """{line_id: {type_id: units}} still in `pools.claimed` once the
    lines are scheduled: the part of each remembered claim no walk took."""
    left: dict[int, dict[int, int]] = {}
    for line_id, units in pools.claimed.items():
        rest = {type_id: qty for type_id, qty in units.items() if qty > 0}
        if rest:
            left[line_id] = rest
    return left


def _claims_less(standing, lapsed) -> dict[int, dict[int, int]]:
    """The claims `standing` without the units `lapsed`."""
    out: dict[int, dict[int, int]] = {}
    for line_id, units in standing.items():
        gone = lapsed.get(line_id, {})
        kept = {
            type_id: qty - gone.get(type_id, 0)
            for type_id, qty in units.items()
            if qty - gone.get(type_id, 0) > 0
        }
        if kept:
            out[line_id] = kept
    return out

# The most indexes one order's what-if covers (its current target is
# always among them).
_TARGET_OPTIONS = 9


def _order_target_options(
    ctx, lines, pools_with, claims, buy_cost, chain_cost,
) -> dict[int, list]:
    """{order_id: [{target, own, all, stock, stock_all}, …]} — for each
    OPEN order, what the schedule would force with that order's hulls at
    each index from the run being planned to one past its longest chain
    (and at its own target): the ISK its date-forced purchases cost over
    building — its own lines' (`own`) and over every open order (`all`)
    — and the pipelines' working stock taken, at chain cost (`stock`,
    `stock_all`).

    User ruling 2026-12-20 (question D). The scheduling rule stays —
    build late, stock only at the level the date forces — although a
    later target can then force MORE than an earlier one (§11 limit
    (24)); what the page lacked was the figure to choose a target by.
    Each row is the whole schedule worked out again (orders.premiums)
    with the one order moved, the lines in the priority order the move
    gives them: an order that moves takes stock and cheap units another
    order was counting on, which a line's own "earliest without buying"
    probe cannot see. `pools_with(claims)` hands out the stock the real
    schedule started from with those remembered claims set aside
    (_order_plan); each row settles the claims as the real plan does — a
    claim its moved line leaves unused lapses, and the row is worked out
    again with it in the stock every line shares (user ruling 2026-12-20:
    kept aside, an index at which the order's claim lapses read dearer
    for the other orders than the move would be)."""
    rows = {row["line_id"]: row for row in ctx.lines}
    members: dict[int, list[int]] = {}
    for row in ctx.lines:
        if row["order_status"] == "open":  # (a delivered order cannot move)
            members.setdefault(row["order_id"], []).append(row["line_id"])
    depth = {
        line.line_id: orders._depth_below(line.chain).get(line.type_id, 0)
        for line in lines
    }
    made: dict[tuple, orders.Pools] = {}

    def fresh(standing) -> orders.Pools:
        """A copy of the pools for the claims `standing` (worked out
        once per set of claims: every row starts from the same one)."""
        key = tuple(
            sorted(
                (line_id, tuple(sorted(units.items())))
                for line_id, units in standing.items() if units
            )
        )
        if key not in made:
            made[key] = pools_with(standing)
        return made[key].copy()

    out: dict[int, list] = {}
    for order_id, mine in members.items():
        inside = set(mine)
        scheduled = [line for line in lines if line.line_id in inside]
        if not scheduled:
            continue
        current = max(ctx.run_number, max(line.target_run for line in scheduled))
        reach = max(depth.get(line.line_id, 0) for line in scheduled)
        targets = list(range(ctx.run_number, ctx.run_number + reach + 2))
        targets = sorted(set(targets[: _TARGET_OPTIONS - 1]) | {current})
        options = []
        for target in targets:
            moved = sorted(
                (
                    # At its own index the order stays as it stands: a
                    # line whose target has PASSED is scheduled in the
                    # run being planned but keeps its place ahead of
                    # that run's lines (check of 2026-12-20: re-targeted
                    # to the open run it queued behind an older order
                    # there, and the row marked "now" was not the
                    # schedule on the page — 29B off on one order).
                    replace(line, target_run=target)
                    if line.line_id in inside and target != current
                    else line
                    for line in lines
                ),
                key=lambda line: (
                    line.target_run, rows[line.line_id]["order_id"], line.line_id
                ),
            )
            standing = claims
            for _attempt in range(_AHEAD_PASSES):
                pools = fresh(standing)
                totals = orders.premiums(
                    moved, ctx.run_number, pools, buy_cost, chain_cost
                )
                lapsed = _claims_left(pools)
                if not lapsed:
                    break
                standing = _claims_less(standing, lapsed)
            options.append(
                {
                    "target": target,
                    "own": sum(totals[l][0] for l in mine if l in totals),
                    "all": sum(premium for premium, _stock in totals.values()),
                    "stock": sum(totals[l][1] for l in mine if l in totals),
                    "stock_all": sum(stock for _premium, stock in totals.values()),
                }
            )
        out[order_id] = options
    return out


def _order_prebuild(
    ref, schedule, run_number: int, chains, window, draw_of, chain_cost, buy_cost,
    fill_cost=None, purchased=None, off_book=None, in_flight=None,
) -> dict:
    """What the open orders — all of them together — need ON HAND that
    the index runs cannot make in time, and what building it ahead takes
    (user rulings 2026-12-18: "when I get large orders, I may decide to
    build the items from scratch outside of the index. I want a way to
    see what needs to be built initially that will allow the hulls to be
    completed on time" — one list "for all the orders back traced to the
    next index").

    `short`: the scheduler's date-forced purchases (orders.Stage's
    forced_qty) summed over every line by the index they are needed in
    and item — each already net of the stock its line takes — with what
    buying the quantity costs and what building it from raws costs (the
    chain cost), and the share each line needs. The cost to buy is the
    order books walked for the WHOLE quantity (`fill_cost`, landed;
    review 2026-12-18 — at the best quote a thin item read far cheaper
    to buy than it is, and building it saved less than it does);
    `beyond_book` is the units no order on the books covers, priced at
    the last one walked. With no book on record, the landed quote.

    `jobs`: every job that builds those items from raw materials, one row
    an item for ALL of them together (a batch of an input serves every
    item and order that needs it). Demand runs down the chain in level
    order, each item sized once it has all of it: exact runs for the
    units wanted — a build outside the index cycle makes what is short,
    never a reaction's full window — in the jobs the planner's own
    window packs them into. `step` counts from the bottom: step 1 has no
    built input and can start at once, a later step waits for the steps
    under it; `ready_hours` is the job time end to end, each step
    starting when the last of its inputs is done.

    `buys`: what those jobs draw that is not built — raw inputs
    (`raw`), an input the market sells at or below what building it
    costs (`market`, bought on every run by the standing rule) and one
    the plan never builds (`bought`: the production blacklist, a
    reaction cycle) — at the landed price.

    `in_build`: of the short items, the units a job STARTED THIS CYCLE
    is already bringing (`in_flight`: _order_plan's cycle_out — before
    the sitting, an outside job building the item ahead). They are off
    `short` — the schedule itself still has them forced until the job is
    delivered, for it is worked out against the hangar as the cycle
    found it — and named, so an item that leaves the list while it is
    being built is not a riddle (check of 2026-12-20: the list went on
    asking for units already in build, and the run counted them twice).

    Stock is not counted below the short items: what is on hand of an
    input belongs to the pipelines' next cycle. The figures are at the
    prices of the plan that made the schedule."""
    short: dict[tuple[int, int], dict] = {}
    bought_units: dict[tuple[int, int], int] = {}
    for stage in schedule.stages():
        if stage.role != orders.ROLE_BUY:
            continue
        key = (stage.run, stage.type_id)
        bought_units[key] = bought_units.get(key, 0) + stage.qty
        # Only the part the date forced (one 'buy' stage may also hold
        # units the market sells at or below the build cost), and of it
        # only what is not already inside a hull job in build.
        forced = min(stage.forced_qty, stage.qty - stage.started_qty)
        if forced <= 0:
            continue
        entry = short.setdefault(key, {"qty": 0, "lines": {}})
        entry["qty"] += forced
        entry["lines"][stage.line_id] = entry["lines"].get(stage.line_id, 0) + forced
    # What was bought and has landed (`purchased`: _order_plan's landed
    # units) is on hand — it is no longer to be had ready (second check
    # 2026-12-19). Of a type's
    # purchases in the run being planned the market's units come first
    # and the date-forced ones last, the lines in priority order.
    # `behind`: the units of the type bought ahead of what is left — its
    # place in the order book: less the landed ones the book this
    # schedule is decided on no longer holds (`off_book`, _order_plan).
    behind: dict[tuple[int, int], int] = {}
    in_build: dict[int, int] = {}
    for key in list(short):
        entry = short[key]
        total = bought_units[key]
        left = total
        if key[0] == run_number:
            left -= (purchased or {}).get(key[1], 0)
        keep = max(0, min(entry["qty"], left))
        # ... and what a job started this cycle is bringing of it: built
        # for these units, never bought — it takes no place in the book.
        built = 0
        if key[0] == run_number:
            built = min(keep, max(0, (in_flight or {}).get(key[1], 0)))
            keep -= built
            if built:
                in_build[key[1]] = in_build.get(key[1], 0) + built
        done = entry["qty"] - keep
        for line_id in list(entry["lines"]):
            take = min(entry["lines"][line_id], done)
            done -= take
            entry["lines"][line_id] -= take
            if entry["lines"][line_id] <= 0:
                del entry["lines"][line_id]
        entry["qty"] = keep
        if keep <= 0:
            del short[key]
        else:
            gone = (off_book or {}).get(key[1], 0) if key[0] == run_number else 0
            behind[key] = max(0, total - keep - gone - built)
    out = {
        "run_number": run_number, "short": [], "jobs": [], "buys": [],
        "hours": 0.0, "steps": 0, "buy_isk": 0.0, "build_isk": 0.0, "unpriced": 0,
        "in_build": [
            {"type_id": type_id, "qty": qty} for type_id, qty in sorted(in_build.items())
        ],
    }
    if not short:
        return out

    meta: dict = {}
    for items in chains.values():
        for type_id, bom_item in items.items():
            meta.setdefault(type_id, bom_item)
    roots = {type_id for _run, type_id in short}

    def beaten(type_id: int) -> bool:
        bought, built = buy_cost(type_id), chain_cost(type_id)
        return bought is not None and built is not None and bought <= built

    kinds: dict[int, str] = {}

    def kind(type_id: int) -> str:
        if type_id not in kinds:
            item = meta.get(type_id)
            if item is None or not item.buildable:
                kinds[type_id] = (
                    "raw" if ref.blueprint_for_product(type_id) is None else "bought"
                )
            elif type_id not in roots and beaten(type_id):
                kinds[type_id] = "market"
            else:
                kinds[type_id] = "build"
        return kinds[type_id]

    # The build graph under the short items, and each item's level — its
    # longest distance from one of them: every consumer of an item sits
    # at a lower level, so one pass in level order has an item's whole
    # demand before it sizes the item's jobs.
    inputs: dict[int, list[int]] = {}

    def explore(type_id: int) -> None:
        if type_id in inputs or kind(type_id) != "build":
            return
        item = meta[type_id]
        inputs[type_id] = [
            material_id
            for material_id, _qty in ref.materials(item.blueprint_id, item.activity_id)
            if material_id != type_id
        ]
        for material_id in inputs[type_id]:
            explore(material_id)

    level: dict[int, int] = {}

    def sink(type_id: int, at: int) -> None:
        if level.get(type_id, -1) >= at:
            return
        level[type_id] = at
        for material_id in inputs[type_id]:
            if material_id in inputs:
                sink(material_id, at + 1)

    for root in sorted(roots):
        explore(root)
    for root in sorted(roots):
        sink(root, 0)

    demand: dict[int, int] = {}
    for (_run, type_id), entry in short.items():
        demand[type_id] = demand.get(type_id, 0) + entry["qty"]
    jobs: dict[int, dict] = {}
    bought: dict[int, int] = {}
    for type_id in sorted(level, key=lambda t: (level[t], t)):
        units = demand.get(type_id, 0)
        if units <= 0:
            continue
        item = meta[type_id]
        probe = PlanItem(
            type_id=type_id, name=item.name, item_class=item.item_class,
            depth=item.depth, blueprint_id=item.blueprint_id,
            activity_id=item.activity_id, portion_size=item.portion_size,
        )
        time_per_run, max_runs = window(probe)
        portion = max(1, item.portion_size)
        runs = math.ceil(units / portion)
        job_count = math.ceil(runs / max(1, max_runs))
        per_job = math.ceil(runs / job_count)
        jobs[type_id] = {
            "type_id": type_id, "activity_id": item.activity_id,
            "units": units, "runs": runs, "jobs": job_count,
            "runs_per_job": per_job, "made": runs * portion,
            "hours_per_run": time_per_run / 3600.0,
            "job_hours": per_job * time_per_run / 3600.0,
        }
        for material_id, qty in draw_of(probe, runs, job_count).items():
            if material_id == type_id or qty <= 0:
                continue
            if material_id in level:
                demand[material_id] = demand.get(material_id, 0) + qty
            else:
                bought[material_id] = bought.get(material_id, 0) + qty
    # Bottom up: a job's step is one past the deepest step under it, and
    # it is ready its own job time after the last of its built inputs.
    for type_id in sorted(jobs, key=lambda t: -level[t]):
        under = [jobs[m] for m in inputs[type_id] if m in jobs]
        jobs[type_id]["step"] = 1 + max((j["step"] for j in under), default=0)
        jobs[type_id]["ready_hours"] = jobs[type_id]["job_hours"] + max(
            (j["ready_hours"] for j in under), default=0.0
        )

    for (run, type_id), entry in sorted(short.items()):
        price, built = buy_cost(type_id), chain_cost(type_id)
        buy_isk = price * entry["qty"] if price is not None else None
        beyond = 0
        walked = (
            fill_cost(type_id, entry["qty"], behind.get((run, type_id), 0))
            if fill_cost is not None else None
        )
        if walked is not None:
            buy_isk, beyond = walked
        out["short"].append(
            {
                "type_id": type_id, "need_run": run, "qty": entry["qty"],
                "lines": {str(line_id): qty for line_id, qty in sorted(entry["lines"].items())},
                "buy_isk": buy_isk,
                "build_isk": built * entry["qty"] if built is not None else None,
                "ready_hours": jobs[type_id]["ready_hours"],
                "beyond_book": beyond,
            }
        )
    out["jobs"] = sorted(
        jobs.values(), key=lambda j: (j["step"], -j["job_hours"], j["type_id"])
    )
    for type_id, qty in sorted(bought.items()):
        price = buy_cost(type_id)
        out["buys"].append(
            {
                "type_id": type_id, "qty": qty, "kind": kind(type_id),
                "isk": price * qty if price is not None else None,
            }
        )
    out["hours"] = max(jobs[t]["ready_hours"] for t in roots)
    out["steps"] = max(j["step"] for j in jobs.values())
    out["buy_isk"] = sum(row["buy_isk"] or 0.0 for row in out["short"])
    out["build_isk"] = sum(row["build_isk"] or 0.0 for row in out["short"])
    out["unpriced"] = sum(1 for row in out["short"] if row["buy_isk"] is None)
    return out


# "Every run" of a scheduler probe (PlanItem.order_groups): more runs
# than any job set holds.
_ALL_RUNS = 10**12


def _apply_order_plan(merged: dict[int, PlanItem], plan: OrderPlan) -> None:
    """Stamp what the orders ask of THIS run on the plan rows: the hull
    units and the runs to start, the buildables their jobs draw, and the
    units to keep on hand for a later run.

    A line joins the plan once a stage of it has come due — a stage dated
    in this run, or units held through it — and from then on its WHOLE
    chain has rows here, added where no pipeline already put one: every
    stage then has a price and an install fee on record in each run the
    line is live in (what its cost is read from), and a row the plan
    decides to make more of than the schedule asked — a held stage that
    never arrived, a job's rounding — finds its inputs in the plan
    rather than outside it. A line whose first stage is still ahead adds
    nothing: an order reaches a run's lists only when it comes due.

    A hull the production blacklist has the pipelines BUY (review
    2026-12-17): the standard expansion left its row a purchase, with
    nothing under it in the pipelines' chains. An order hull due in this
    run is built all the same — the row takes the blueprint from the
    order's chain and is flagged order_std_bought: the order's units are
    built on it and what the standard jobs draw is still bought, just in
    time, as on every other run. (Exempting the hull in the standard
    expansion instead made the row build the pipelines' units too — this
    cycle, so the jobs that draw them found none to install from: a Hulk
    line with T1 hulls blacklisted installed 0 of 8 the run a Covetor
    order came due — and put the hull's own inputs on standard targets.)

    A line's hull jobs run at the LINE's blueprint figures (user ruling
    2026-12-18): each hull stage dated in this run puts its runs, the
    jobs the line's schedule packed them in and the line's ME on the row
    (order_groups) — the order's own jobs, beside the standard runs,
    which keep the blueprint's figures and the row's own Runs / BPC. A
    row ONLY an order builds takes the line's Runs / BPC and TE for its
    window as well."""
    n = plan.run_number
    holds = plan.schedule.holds_after(n)

    def row(type_id: int, line_id: int) -> PlanItem:
        item = merged.get(type_id)
        bom_item = plan.chains[line_id][type_id]
        if item is None:
            item = merged[type_id] = PlanItem(
                type_id=type_id,
                name=bom_item.name,
                item_class=bom_item.item_class,
                depth=bom_item.depth,
                blueprint_id=bom_item.blueprint_id,
                activity_id=bom_item.activity_id,
                portion_size=bom_item.portion_size,
                order_row=True,
            )
        elif not item.buildable and bom_item.buildable and type_id in plan.hulls:
            item.item_class = bom_item.item_class
            item.blueprint_id = bom_item.blueprint_id
            item.activity_id = bom_item.activity_id
            item.portion_size = bom_item.portion_size
            item.order_std_bought = True
        return item

    for line_id in sorted(plan.schedule.live_lines(n)):
        for type_id in plan.chains[line_id]:
            row(type_id, line_id)

    for stage in plan.schedule.stages():
        if stage.run == n:
            item = row(stage.type_id, stage.line_id)
            if stage.role == orders.ROLE_HULL:
                item.order_qty += stage.qty
                item.order_runs += stage.runs
                me, te = plan.figures[stage.line_id]
                item.order_groups += ((stage.runs, stage.jobs, me),)
                item.order_group_limits += (
                    plan.hull_job_runs.get(stage.line_id, 0),
                )
                item.order_group_runs += stage.runs
                if item.order_row or item.order_std_bought:
                    # The row is the orders' alone: its window is the
                    # line's (the first line's TE and the tightest Runs /
                    # BPC, where two lines of one hull differ).
                    if item.te_override is None:
                        item.te_override = te
                    limit = plan.bpc_limits.get(stage.line_id)
                    if limit:
                        item.bpc_runs_limit = (
                            limit if item.bpc_runs_limit is None
                            else min(item.bpc_runs_limit, limit)
                        )
            elif stage.role == orders.ROLE_BUILD:
                item.order_runs += stage.runs
            elif stage.role in orders.DRAW_ROLES and item.buildable:
                if stage.role == orders.ROLE_BUY:
                    # The whole purchase, and of it the market's cheap
                    # units: both stand whatever has landed or gone
                    # into a job since (the row's own split walks the
                    # book behind the order's cheap units either way).
                    item.order_buy_total_qty += stage.qty
                    item.order_market_qty += stage.qty - stage.forced_qty
                # (less what is already inside hull jobs that started
                # this cycle: that part of the stage is a record only)
                live = stage.qty - stage.started_qty
                if live <= 0:
                    continue
                item.order_drawn = True
                if stage.role == orders.ROLE_BUY:
                    item.order_buy_qty += live
                    # ... and of it what the date forces: the units on
                    # the build-ahead list (as _order_prebuild counts
                    # them), which the run's Buy list leaves out.
                    item.order_forced_qty += max(0, min(stage.forced_qty, live))
    for type_id, units in holds.items():
        merged[type_id].order_hold_qty = units
    for type_id, units in plan.ships.items():
        item = merged.get(type_id)
        if item is not None:
            item.order_ships_qty = units
    for type_id, units in plan.in_flight.items():
        item = merged.get(type_id)
        if item is not None:
            item.order_in_flight_qty = units
    for type_id, units in plan.landed.items():
        item = merged.get(type_id)
        if item is not None and item.order_buy_total_qty > 0:
            item.order_landed_qty = units


def _trim_order_groups(merged: dict[int, PlanItem]) -> None:
    """Hull jobs of an order that already started this cycle have drawn
    their materials: the groups keep the runs still to start, the
    earliest line's started ones first — as installs are credited
    (_order_wave). Run once installed_qty is stamped on EVERY row — the
    rows _apply_order_plan adds for an order alone included (review
    2026-12-18: trimmed inside _apply_order_plan, such a row still read
    0 installed and kept every job and slot of the full order)."""
    for item in merged.values():
        if not item.order_groups:
            continue
        credit, _left = _order_wave(item)
        started = credit // max(1, item.portion_size)
        groups, limits = [], []
        for index, (runs, jobs, me) in enumerate(item.order_groups):
            used = min(runs, started)
            started -= used
            if runs > used:
                # ... in jobs of the most runs one of the line's hull
                # jobs holds — what the scheduler sizes the rest of the
                # line at (orders._LinePlanner.run: job_sizing of what
                # is not in build). Third check 2026-12-19: packed at
                # the WHOLE line's runs per job, 6 hulls left of a line
                # of 10 on 6-run copies kept two jobs where the schedule
                # placed one — a slot more, and a unit more of every
                # input than the order's share held.
                left = runs - used
                limit = (
                    item.order_group_limits[index]
                    if index < len(item.order_group_limits) else 0
                )
                per_job = limit or (math.ceil(runs / jobs) if jobs > 0 else left)
                groups.append((left, math.ceil(left / max(1, per_job)), me))
                limits.append(limit)
        item.order_groups = tuple(groups)
        item.order_group_limits = tuple(limits)


def _persist_order_plan(conn, plan: "OrderPlan | None", item_ids: dict[int, int]) -> None:
    """Write a persisted run's order shares (the stages dated in it, one
    row each against the plan row of their type), the forward ledger and
    the lines' summaries; the invention economics of the lines whose hull
    is due in this run. `plan` None — no open order line is owed a hull —
    empties the ledger and writes nothing else. The caller's transaction."""
    if plan is None:
        store.write_order_schedule(conn, [], {})
        store.write_order_prebuild(conn, None)
        return
    conn.executemany(
        "INSERT INTO index_run_item_order (index_run_item_id, line_id, role, "
        "need_run, qty, cost_qty, runs, jobs, depth, forced, started_qty) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        [
            (
                item_ids[stage.type_id], stage.line_id, stage.role,
                stage.need_run, stage.qty, stage.cost_qty, stage.runs,
                stage.jobs, stage.depth, 1 if stage.forced else 0,
                stage.started_qty,
            )
            for stage in plan.stages_now()
        ]
        # Spare stock claimed for a later run and held through this one:
        # the record the next plan reads the claim back from
        # (order_claims).
        + [
            (
                item_ids[stage.type_id], stage.line_id, orders.ROLE_HELD,
                stage.run, stage.qty, stage.cost_qty, 0, 0, stage.depth, 0, 0,
            )
            for stage in plan.schedule.claims_after(plan.run_number)
        ],
    )
    write_order_ledger(conn, plan)
    for line_id, vintage in plan.invention.items():
        conn.execute(
            "UPDATE special_order_line SET invention_vintage = ? WHERE line_id = ?",
            (json.dumps(vintage), line_id),
        )


def write_order_ledger(conn, plan: "OrderPlan | None") -> None:
    """Replace the forward ledger and the lines' scheduler-written
    columns with `plan`'s (None empties the ledger). No commit."""
    if plan is None:
        store.write_order_schedule(conn, [], {})
        store.write_order_prebuild(conn, None)
        return
    store.write_order_schedule(
        conn,
        [stage.as_row() for stage in plan.schedule.stages()],
        {
            line_id: line.summary()
            for line_id, line in plan.schedule.lines.items()
        },
    )
    store.write_order_prebuild(conn, plan.prebuild)
    store.write_order_target_options(conn, plan.target_options)


def order_schedule(conn, ref, snapshot: Snapshot, cycle_cut=None) -> "OrderPlan | None":
    """The open orders' schedule against the run a plan made now would be
    for — exactly what plan_index_run works out, without planning the
    run: the same prelude (the hangar ore credit, the standard expansion,
    cycle need, this cycle's installs, Phase 4's stock and targets) and
    the same _order_plan. Reads only. None when no open line is owed a
    hull. The Special Orders tab's Recalculate and every order save go
    through refresh_order_schedule, which writes the result."""
    ctx = _order_context(conn, ref, planning_run_number(conn))
    if ctx is None:
        return None
    from . import holds as _holds

    token = _ORDER_HULLS.set(ctx.hulls)
    try:
        snapshot, _ore_credit = _with_hangar_ore(conn, ref, snapshot)
        installed = _installed_this_cycle(snapshot.job_starts, cycle_cut)
        # ... plus the due lines' hull jobs started in an earlier cycle,
        # as _plan_run counts them (review 2026-12-18: left out here, the
        # schedule this function writes differed from the plan's).
        for type_id, units in ctx.early.items():
            installed[type_id] = installed.get(type_id, 0) + units
        merged = _expand_and_merge(conn, ref)
        _cycle_need(conn, ref, merged)
        # (installed_qty stays 0 on every row: the pipelines' plan as the
        # cycle found the hangar — _plan_run's pre-pass)
        bites = _holds.bites(conn, ref, store.get_settings(conn))
        _apply_targets(conn, ref, merged, snapshot, True, holds=bites)
        return _order_plan(
            conn, ref, merged, snapshot, ctx, installed=installed,
            cycle_jobs=_jobs_this_cycle(
                snapshot.job_starts,
                _order_cycle_cut(conn, ctx.run_number),
                in_flight=True,
            ),
            holds=bites,
        )
    finally:
        _ORDER_HULLS.reset(token)


def refresh_order_schedule(conn, ref, snapshot: Snapshot, cycle_cut=None) -> "OrderPlan | None":
    """Work the open orders' schedule out again and write it: the forward
    ledger and each line's earliest index, scheduled index and warnings.
    The open run's own lists are NOT touched — only ▶ Update stock and
    Re-Plan @ Today's $$$ re-plan a run (user ruling 2026-12-04)."""
    plan = order_schedule(conn, ref, snapshot, cycle_cut=cycle_cut)
    try:
        write_order_ledger(conn, plan)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return plan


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
