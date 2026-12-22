"""Special-order scheduling (PROJECT.md §7, "Special orders") — pure math.

A special order is a one-off ship order built beside the standard
pipelines: a hull, an exact quantity and the index run its final job is to
START in. This module turns the open order lines into STAGES — what is
started, drawn or bought for each line in which index run — and nothing
else: no database, no SDE shapes, no prices of its own. Everything
arrives as plain values and callables, the injected-Refdata rule
industry.py and bom.py follow; engine.order_schedule assembles the inputs
and plan_index_run applies the stages due in the run it plans.

The rules (user rulings 2026-12-17):

* **As late as possible.** A line's chain is walked from the hull down.
  A stage whose output is consumed in run r starts in run r − lead
  (lead = 1 index run, more only where ONE run of the job outlasts the
  window), so every stage starts in the latest run that still makes the
  target and nothing built for an order waits.
* **Stock only where the date forces it.** Units built for the line in
  an earlier run are used first (they are its own), then stock no
  standard line needs — claimed only within the line's REACH: from the
  last plan in which building the item instead would have to start
  (user ruling 2026-12-20; claimed sooner, the hold made the pipelines
  re-make the stock at once, for an order that needed it many runs
  later). Working stock — the standard lines' one cycle of
  each stage — is taken only at the level the date forces: where a
  stage would have had to start before the open run. The order wins it.
  Nothing is bought for the pipelines in its place (user ruling
  2026-12-17, "treat it like spinning up"): their jobs that run short of
  it wait, the stock is re-made over the following runs, and the line
  says that it takes pipeline stock.
* **Tight dates.** What the date forces and stock does not cover is
  bought — and only that. A stage that can still start in the open run
  or later is BUILT, whatever buying it would cost (user ruling
  2026-12-18: "instead of buying the plan will try to build starting the
  latest possible"), so a date-forced purchase is always an input of a
  job that can no longer wait: what has to be on hand at the next index,
  to be bought or built ahead outside the index cycle
  (engine._order_prebuild). Until then the cut sat where the purchases
  cost least over building, which could date the purchase of a finished
  item in a later run in place of its inputs now.
* **The market rule stands.** An intermediate the market beats landed is
  bought when it is needed, as standard work is — as many units as the
  order books hold at or below the build cost (Pools.cheap); the rest
  is built (review 2026-12-18).
* **Exact quantities.** The hull builds the quantity ordered; an
  intermediate rounds as the planner rounds it (uniform jobs). A
  reaction is asked for the runs the line needs: the full window is the
  plan row's rounding, made once for everything that needs the item
  (review 2026-12-18).

A stage carries two quantities: `qty`, what is started / drawn / bought,
and `cost_qty`, the share of it the LINE consumes — lower wherever a
job's rounding makes more than the line needs, so a line is costed for
what it uses and the surplus is nobody's special cost.
"""

import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from functools import cached_property

ROLE_HULL = "hull"
ROLE_BUILD = "build"
ROLE_OWN = "own"
ROLE_SPARE = "spare"
ROLE_STOCK = "stock"
ROLE_BUY = "buy"
ROLE_RAW = "raw"
# Not a stage: the record a run keeps of spare stock a line claimed for a
# LATER run and that run held for it (engine._persist_order_plan). The
# next plan reads the claim back (Pools.claimed) — see _cover, step 2.
ROLE_HELD = "held"

# Stages that start jobs, and stages that draw a buildable item out of
# stock in the run they are dated (the consumption side).
JOB_ROLES = frozenset({ROLE_HULL, ROLE_BUILD})
DRAW_ROLES = frozenset({ROLE_OWN, ROLE_SPARE, ROLE_STOCK, ROLE_BUY})

WARN_LATE = "late"
WARN_TIGHT = "tight"
WARN_UNPRICED = "unpriced"
WARN_SLOTS = "slots"
WARN_EARLY = "early"
WARN_STOCK = "stock"
WARN_HULLS = "hulls"

BLUEPRINT_BPO = "bpo"
BLUEPRINT_BPC = "bpc"
BLUEPRINT_INVENTED = "invented"

# How far past the full chain depth the earliest-index search looks: the
# slot levelling can push a stage a run or two earlier than its depth.
_EARLIEST_SLACK = 4


def blueprint_mode(has_invention_source: bool, seeded: bool | None) -> str:
    """How a hull's blueprint is come by, from the game data: invented
    where an invention source makes it (T2, T3); else an owned original
    where the blueprint is NPC-seeded (it sits in a market group); else a
    bought copy — navy and pirate faction hulls, Triglavian and EDENCOM
    hulls, the special editions. `seeded` None (reference data imported
    before the column) reads as an original: nothing to charge is the
    safe figure to show beside a line the user can still override."""
    if has_invention_source:
        return BLUEPRINT_INVENTED
    if seeded is False:
        return BLUEPRINT_BPC
    return BLUEPRINT_BPO


@dataclass(frozen=True)
class Node:
    """One item of a line's chain as the planner would make it. A raw
    input (no blueprint, blacklisted, or on a cycle) is `buildable`
    False and carries nothing else. `draw(runs, jobs)` is what that many
    runs installed as that many jobs consume — the planner's own
    per-job rounding."""

    type_id: int
    name: str
    depth: int
    buildable: bool = False
    activity_id: int | None = None
    portion_size: int = 1
    lead: int = 1
    max_runs_per_job: int = 1
    saturating: bool = False
    exact: bool = False
    draw: Callable[[int, int], Mapping[int, int]] | None = None


@dataclass(frozen=True)
class Line:
    """An open order line still owed `quantity` hull units, wanted in
    index `target_run`. `chain` holds every item of its expansion, the
    hull included (depth 0). `started`: of those units, the ones whose
    hull jobs are ALREADY in build this cycle — the line is scheduled
    whole all the same (the pools it meets are the stock as it stood
    before those jobs took their inputs), and the part inside the jobs
    is only marked on the stages (Stage.started_qty)."""

    line_id: int
    type_id: int
    quantity: int
    target_run: int
    chain: Mapping[int, Node]
    started: int = 0

    @cached_property
    def below(self) -> dict[int, int]:
        """Per buildable item of the chain, the index runs its deepest
        buildable input chain needs before the item's own job can start
        (_depth_below) — worked out once per line."""
        return _depth_below(self.chain)


@dataclass
class Stage:
    line_id: int
    type_id: int
    role: str
    run: int  # the index run the stage happens in
    need_run: int  # the run its output is consumed in (== run for a draw)
    qty: int
    cost_qty: float
    runs: int = 0
    jobs: int = 0
    activity_id: int | None = None
    depth: int = 0
    # A 'buy' the target date forced — there was no time left to build
    # the item. False on a 'buy' the market beats building (bought on
    # every run, order or not) and on every other role.
    forced: bool = False
    # ... and how many of the stage's units the date forced: all of
    # them, or what is left past the units the market sells at or below
    # the build cost (one 'buy' stage holds both parts).
    forced_qty: int = 0
    # Of the stage's units, the ones already inside hull jobs of this
    # line that STARTED this cycle (on the hull stage: the hull units in
    # build): part of the record — how the line came by them — that
    # takes nothing from the hangar and buys nothing now. The plan acts
    # on qty − started_qty.
    started_qty: int = 0

    def as_row(self) -> dict:
        """The special_order_commitment columns."""
        return {
            "line_id": self.line_id,
            "run_number": self.run,
            "type_id": self.type_id,
            "role": self.role,
            "need_run": self.need_run,
            "qty": self.qty,
            "cost_qty": self.cost_qty,
            "runs": self.runs,
            "jobs": self.jobs,
            "activity_id": self.activity_id,
            "depth": self.depth,
            "forced": 1 if self.forced else 0,
            "started_qty": self.started_qty,
        }


@dataclass
class LineSchedule:
    line_id: int
    target_run: int
    scheduled_run: int
    earliest_run: int | None = None
    stages: list[Stage] = field(default_factory=list)
    warnings: list[tuple[str, str]] = field(default_factory=list)
    # Date-forced purchases: how many intermediates, and what they cost
    # over building them (landed buy − chain cost, 0 where unknown).
    forced_buys: int = 0
    forced_isk: float = 0.0
    unbuyable: int = 0

    def warn(self, code: str, text: str) -> None:
        if (code, text) not in self.warnings:
            self.warnings.append((code, text))

    def summary(self) -> dict:
        """The scheduler-written columns of special_order_line."""
        return {
            "earliest_run_number": self.earliest_run,
            "scheduled_run_number": self.scheduled_run,
            "warnings": [list(w) for w in self.warnings],
        }


@dataclass
class Pools:
    """What the lines share, handed out in priority order.

    free:  units of each type no order owns — on hand + in flight, less
           what executed runs built for the lines (`own`).
    spare: of `free`, the units no standard line needs: everything for a
           type outside every standard chain, the excess over target +
           one cycle's draw inside one.
    own:   {line_id: {type_id: units built for it and not yet used}}.
    claimed: {line_id: {type_id: spare units an executed run already
           held for it}} — the line's to take as spare stock whatever
           `spare` says now, and in neither `free` nor `spare`: once a
           claim is held the row stops rebuilding those units, so they no
           longer show as an excess over target + one cycle's draw. What
           a line's walk leaves of its claim is still here when the
           schedule is done: the caller lets it lapse (engine).
    outside: the buildable types outside every standard chain — no
           pipeline row re-makes one, so a line may claim it at any
           distance (in_reach). Empty: every type is judged by reach.
    slots: {activity_id: the pool}; used: {(run, activity_id): order
           jobs already placed there}.
    cheap: {type_id: the units the order book holds at or below what
           building the item costs} — what "the market beats building
           it" is worth in UNITS, the standard plan's fill-aware rule
           (v1.26; review 2026-12-18: judged at the best quote, a whole
           demand was "bought" from a book holding a fraction of it at
           that price). The book is taken to be there again for every
           run; cheap_used: {(run, type_id): units of it the lines
           already buy in that run}. A type NOT in `cheap` has no book
           on record and is judged on its quote alone, for any quantity.
    """

    free: dict[int, int] = field(default_factory=dict)
    spare: dict[int, int] = field(default_factory=dict)
    own: dict[int, dict[int, int]] = field(default_factory=dict)
    slots: dict[int, int] = field(default_factory=dict)
    used: dict[tuple[int, int], int] = field(default_factory=dict)
    claimed: dict[int, dict[int, int]] = field(default_factory=dict)
    outside: set[int] = field(default_factory=set)
    cheap: dict[int, int] = field(default_factory=dict)
    cheap_used: dict[tuple[int, int], int] = field(default_factory=dict)
    # merged_runs: {(run, type_id): runs the lines already start there of
    # a reaction the plan's row packs into full windows} — the row runs
    # every line's runs together, so a line adds a slot only where its
    # runs open another window (_LinePlanner._slots).
    merged_runs: dict[tuple[int, int], int] = field(default_factory=dict)

    def copy(self) -> "Pools":
        return Pools(
            free=dict(self.free),
            spare=dict(self.spare),
            own={line: dict(units) for line, units in self.own.items()},
            slots=dict(self.slots),
            used=dict(self.used),
            claimed={line: dict(units) for line, units in self.claimed.items()},
            outside=set(self.outside),
            cheap=dict(self.cheap),
            cheap_used=dict(self.cheap_used),
            merged_runs=dict(self.merged_runs),
        )

    def take(self, other: "Pools") -> None:
        """Become `other` — a copy of these pools a trial plan has worked
        on — in place, so every holder of this object sees the result
        (_plan_line)."""
        for name in (
            "free", "spare", "own", "slots", "used", "claimed", "cheap",
            "cheap_used", "merged_runs",
        ):
            mine = getattr(self, name)
            mine.clear()
            mine.update(getattr(other, name))


@dataclass
class Schedule:
    run_number: int
    lines: dict[int, LineSchedule] = field(default_factory=dict)

    def stages(self) -> list[Stage]:
        return [s for line in self.lines.values() for s in line.stages]

    def stages_in(self, run: int) -> list[Stage]:
        return [s for s in self.stages() if s.run == run]

    @staticmethod
    def _held(s: Stage, run: int) -> bool:
        if s.qty <= 0:
            return False
        if s.role == ROLE_BUILD:
            return s.run <= run < s.need_run
        if s.role in (ROLE_OWN, ROLE_SPARE):
            return s.run > run
        return False

    def holds_after(self, run: int) -> dict[int, int]:
        """Units of each type the orders need on hand (or in flight)
        once `run`'s jobs are installed, for use in a later run: what is
        built for a line by then and not yet consumed, the line's own
        stock it has not reached, and the spare stock it claimed. Working
        stock is never held ahead — the order takes it when its job
        starts."""
        held: dict[int, int] = {}
        for s in self.stages():
            if self._held(s, run):
                held[s.type_id] = held.get(s.type_id, 0) + s.qty
        return held

    def live_lines(self, run: int) -> set[int]:
        """The lines a plan of `run` carries: one with a stage dated in
        it, or with units held through it for a later run. Judged line by
        line — another line holding a type of this line's chain does not
        make this one live."""
        return {
            s.line_id for s in self.stages() if s.run == run or self._held(s, run)
        }

    def claims_after(self, run: int) -> list[Stage]:
        """The spare stock claimed for a run after `run` — what that
        run's record keeps as ROLE_HELD."""
        return [
            s for s in self.stages()
            if s.role == ROLE_SPARE and s.run > run and s.qty > 0
        ]

    def jobs_by_run(self) -> dict[tuple[int, int], int]:
        """{(run, activity_id): jobs the orders start there} — the slot
        side of the forward ledger."""
        out: dict[tuple[int, int], int] = {}
        for s in self.stages():
            if s.role in JOB_ROLES and s.jobs:
                key = (s.run, s.activity_id)
                out[key] = out.get(key, 0) + s.jobs
        return out


def job_sizing(node: Node, units: int) -> tuple[int, int]:
    """(runs, jobs) a LINE asks for to have `units` of an item made:
    whole runs and the jobs its window needs — exact for a hull, an
    exact-quantity ship and a saturating reaction, uniform jobs (the
    per-job count rounded up) for everything else.

    A saturating reaction's row runs each of its slots for the full
    window in the plan, as it always does, and the surplus goes to the
    stockpile — but that rounding is the ROW's, made once for everything
    that needs the item. The line asks only for its own runs (review
    2026-12-18): sized at a full window per line, two lines sharing a
    reaction each demanded a window's inputs — and on a tight date took
    them from working stock and force-bought the rest — for windows no
    job would ever run."""
    need_runs = math.ceil(max(0, units) / max(1, node.portion_size))
    if need_runs <= 0:
        return 0, 0
    per_job = max(1, node.max_runs_per_job)
    jobs = math.ceil(need_runs / per_job)
    if node.saturating or node.exact:
        return need_runs, jobs
    return jobs * math.ceil(need_runs / jobs), jobs


def _depth_below(chain: Mapping[int, Node]) -> dict[int, int]:
    """Per buildable item, the index runs its deepest buildable input
    chain needs before the item's own job can start."""
    below: dict[int, int] = {}
    for node in sorted(chain.values(), key=lambda n: (-n.depth, n.type_id)):
        if not node.buildable or node.draw is None:
            continue
        deepest = 0
        for material_id in node.draw(1, 1):
            child = chain.get(material_id)
            if child is None or not child.buildable or material_id == node.type_id:
                continue
            deepest = max(deepest, child.lead + below.get(material_id, 0))
        below[node.type_id] = deepest
    return below


def in_reach(line: Line, node: Node, need_run: int, run_number: int, outside=()) -> bool:
    """Whether stock no standard line needs — a claim an executed run
    held for the line included — may cover the line's demand of `node`
    in `need_run`, in a plan of `run_number` (user ruling 2026-12-20,
    review question H): only from the last plan in which building the
    item instead would have to start, i.e. once its deepest input's job
    would go in the run being planned — the "as late as possible" rule,
    applied to stock.

    Claimed at any distance, the claim was held run after run, and a
    hold is a raised target: from the next run on the pipelines re-made
    the stock and bought its inputs, for an order that needed it many
    runs later (the user's three orders moved to index 40: 939 units
    held, 0.43B of the next three Buy lists bought 30 cycles early; with
    ONE of them far off and the others near, 12.7B (Beyond 3 far) to
    21.0B (Beyond 1 far) of the next run's Buy list — which order is
    far decides it, not how far). Within reach the hold lasts no longer than the item's own
    chain is deep; beyond it the line plans to build, late, and a
    far-off order leaves the pipelines' plan exactly as it is without it.

    A type outside every standard chain (`outside`) is in reach at any
    distance: no pipeline row re-makes it.

    The depth counts every buildable input, also one the market beats
    (bought when it is needed, with no job before it): where an item's
    deepest input is such a one the claim opens a run before a job
    would have to start — on the safe side, never late (sixth check
    2026-12-20: 82 of 653 line / type pairs on the user's data, through
    Hydrogen Fuel Block and Fulleroferrocene)."""
    if node.type_id in outside:
        return True
    return need_run - node.lead - line.below.get(node.type_id, 0) <= run_number


class _LinePlanner:
    """One line's walk. Mutates the pools it is given — a probe hands it
    a copy. `reach`: whether the reach rule holds for stock no standard
    line needs (in_reach); `refused` says afterwards whether it turned
    any away."""

    def __init__(
        self, line: Line, run_number: int, target: int, pools: Pools,
        buy_cost, chain_cost, reach: bool = True,
    ):
        self.line = line
        self.n = run_number
        self.target = target
        self.reach = reach
        self.refused = False
        self.pools = pools
        self.buy_cost = buy_cost
        self.chain_cost = chain_cost
        self.chain = line.chain
        self.own = pools.own.setdefault(line.line_id, {})
        self.claimed = pools.claimed.setdefault(line.line_id, {})
        self.out = LineSchedule(
            line_id=line.line_id, target_run=line.target_run, scheduled_run=target
        )
        # {type_id: {need_run: [plan units, cost units]}}
        self.demand: dict[int, dict[int, list[float]]] = {}
        # A stage is keyed by line, run, type, role and the run it is
        # needed in: a second part of the same stage adds to the first.
        self._stages: dict[tuple, Stage] = {}

    # -- prices ----------------------------------------------------------

    def _beaten(self, type_id: int) -> bool:
        """The market beats building it (landed buy price at or below
        the chain cost): bought, never built — the standard rule."""
        bought = self.buy_cost(type_id)
        if bought is None:
            return False
        built = self.chain_cost(type_id)
        return built is not None and bought <= built

    def _market(self, type_id: int, run: int, units: int) -> int:
        """Of `units` needed in `run`, the ones the market beats building
        — bought, never built. Where the book is on record
        (Pools.cheap): what it still holds at or below the build cost
        for that run, after the lines served before this one. With no
        book: all of them or none, on the quote."""
        cheap = self.pools.cheap.get(type_id)
        if cheap is None:
            return units if self._beaten(type_id) else 0
        used = self.pools.cheap_used.get((run, type_id), 0)
        return max(0, min(units, cheap - used))

    def _premium(self, type_id: int) -> float | None:
        """What one bought unit costs over building it; None = no market."""
        bought = self.buy_cost(type_id)
        if bought is None:
            return None
        return max(0.0, bought - (self.chain_cost(type_id) or 0.0))

    # -- stages ----------------------------------------------------------

    def _stage(self, node: Node, role: str, run: int, need_run: int, qty, cost_qty,
               runs: int = 0, jobs: int = 0, forced_qty: int = 0,
               started_qty: int = 0) -> None:
        if qty <= 0:
            return
        key = (node.type_id, role, run, need_run)
        stage = self._stages.get(key)
        if stage is not None:
            stage.qty += int(qty)
            stage.cost_qty += float(cost_qty)
            stage.runs += runs
            stage.jobs += jobs
            stage.forced_qty += int(forced_qty)
            stage.forced = stage.forced_qty > 0
            stage.started_qty += int(started_qty)
            return
        stage = self._stages[key] = Stage(
            line_id=self.line.line_id, type_id=node.type_id, role=role,
            run=run, need_run=need_run, qty=int(qty), cost_qty=float(cost_qty),
            runs=runs, jobs=jobs,
            activity_id=node.activity_id if role in JOB_ROLES else None,
            depth=node.depth, forced=forced_qty > 0, forced_qty=int(forced_qty),
            started_qty=int(started_qty),
        )
        self.out.stages.append(stage)

    def _want(self, type_id: int, need_run: int, plan: float, cost: float) -> None:
        if plan <= 0:
            return
        slot = self.demand.setdefault(type_id, {}).setdefault(need_run, [0, 0.0])
        slot[0] += plan
        slot[1] += cost

    def _slots(self, node: Node, run: int, runs: int, jobs: int) -> int:
        """The slots `runs` more runs of the item take in `run`: the
        line's own jobs — but for a reaction the plan's row packs into
        full windows together with every other line's runs
        (node.saturating), only the windows these runs ADD to what the
        lines before it already start there (second check 2026-12-19:
        counted line by line, two lines whose runs share one window each
        took a slot — a tight reaction pool then warned of a shortage
        that was not there, or pulled a stage a run early)."""
        if not node.saturating:
            return jobs
        per_job = max(1, node.max_runs_per_job)
        before = self.pools.merged_runs.get((run, node.type_id), 0)
        return math.ceil((before + runs) / per_job) - math.ceil(before / per_job)

    def _place(self, node: Node, start: int, runs: int, jobs: int) -> int:
        """The run a build's jobs go in: `start`, or the latest earlier
        run the orders have not already filled that pool in. With no room
        back to the open run the stage stays at `start` and says so."""
        pool = self.pools.slots.get(node.activity_id)
        used = self.pools.used
        run = start
        if pool is not None:
            while (
                used.get((run, node.activity_id), 0)
                + self._slots(node, run, runs, jobs) > pool
                and run - 1 >= self.n
            ):
                run -= 1
            if (
                used.get((run, node.activity_id), 0)
                + self._slots(node, run, runs, jobs) > pool
            ):
                run = start
                self.out.warn(
                    WARN_SLOTS,
                    f"index {start}: {node.name} needs {jobs} job"
                    f"{'s' if jobs != 1 else ''} and the orders already fill "
                    f"that pool ({pool} slots)",
                )
        used[(run, node.activity_id)] = (
            used.get((run, node.activity_id), 0) + self._slots(node, run, runs, jobs)
        )
        if node.saturating:
            key = (run, node.type_id)
            self.pools.merged_runs[key] = self.pools.merged_runs.get(key, 0) + runs
        return run

    def _build(self, node: Node, need_run: int, start: int, units: int, cost: float) -> None:
        runs, jobs = job_sizing(node, units)
        run = self._place(node, start, runs, jobs)
        self._stage(node, ROLE_BUILD, run, need_run, units, cost, runs, jobs)
        made = runs * max(1, node.portion_size)
        share = cost / made if made else 0.0
        for material_id, qty in node.draw(runs, jobs).items():
            if material_id != node.type_id:
                self._want(material_id, run, qty, qty * share)

    def _acquire(self, node: Node, run: int, market: int, forced: int, cost: float) -> None:
        """Take the item in the run it is needed: the `market` units the
        book sells at or below the build cost are bought; of the
        `forced` units the date leaves no time to build, working stock
        first (the order wins it) and the rest bought as well. ONE 'buy'
        stage — a stage is keyed by line, run, type and role — whose
        forced_qty is the part the date forced."""
        units = market + forced
        take = min(forced, max(0, self.pools.free.get(node.type_id, 0)))
        if take > 0:
            part = cost * take / units
            self._stage(node, ROLE_STOCK, run, run, take, part)
            self.pools.free[node.type_id] -= take
            cost -= part
        if market:
            key = (run, node.type_id)
            self.pools.cheap_used[key] = self.pools.cheap_used.get(key, 0) + market
        bought, forced_bought = units - take, forced - take
        if bought <= 0:
            return
        self._stage(node, ROLE_BUY, run, run, bought, cost, forced_qty=forced_bought)
        premium = self._premium(node.type_id)
        if premium is None:
            self.out.unbuyable += 1
            self.out.warn(
                WARN_UNPRICED,
                f"{node.name} has no market price — {bought:,} cannot be bought "
                f"for index {run}",
            )
        elif forced_bought:
            self.out.forced_buys += 1
            self.out.forced_isk += premium * forced_bought

    def _cover(self, node: Node, need_run: int, units: int, cost: float) -> None:
        if not node.buildable:
            self._stage(node, ROLE_RAW, need_run, need_run, units, cost)
            return
        # 1. what earlier runs built for this line — its own, no new cost
        take = min(units, self.own.get(node.type_id, 0))
        if take > 0:
            self._stage(node, ROLE_OWN, need_run, need_run, take, 0.0)
            self.own[node.type_id] -= take
            cost -= cost * take / units
            units -= take
        # 2. stock no standard line needs — first what an executed run
        #    already held for this line (its claim stands whatever the
        #    spare figure says now), then what is spare today. ONE stage
        #    for both: a stage is keyed by line, run, type and role.
        #    Only within the line's reach (in_reach, user ruling
        #    2026-12-20): a demand further out is built, late, and the
        #    stock stays where it is.
        if units > 0:
            claimed = min(units, max(0, self.claimed.get(node.type_id, 0)))
            spare = min(
                units - claimed,
                max(0, self.pools.spare.get(node.type_id, 0)),
                max(0, self.pools.free.get(node.type_id, 0)),
            )
            take = claimed + spare
            if take > 0 and self.reach and not in_reach(
                self.line, node, need_run, self.n, self.pools.outside
            ):
                self.refused = True
                take = claimed = spare = 0
            if take > 0:
                part = cost * take / units
                self._stage(node, ROLE_SPARE, need_run, need_run, take, part)
                if claimed:
                    self.claimed[node.type_id] -= claimed
                if spare:
                    self.pools.spare[node.type_id] -= spare
                    self.pools.free[node.type_id] -= spare
                cost -= part
                units -= take
        if units <= 0:
            return
        # 3. build it as late as possible, or take it when it is needed.
        #    Whatever can still start is built — also where buying the
        #    item itself would cost less than the purchases building it
        #    forces further down (user ruling 2026-12-18): the date's
        #    purchases are then always the inputs the open run's jobs
        #    are short of, never a finished item in a later run.
        #    The market's part first — the units the book sells at or
        #    below the build cost, as standard work buys them (review
        #    2026-12-18: as many as the book HOLDS at that price, not the
        #    whole demand on the strength of its best quote).
        start = need_run - node.lead
        market = self._market(node.type_id, need_run, units)
        forced = units - market if start < self.n else 0
        if market or forced:
            part = cost * (market + forced) / units
            self._acquire(node, need_run, market, forced, part)
            cost -= part
            units -= market + forced
        if units > 0:
            self._build(node, need_run, start, units, cost)

    def run(self) -> LineSchedule:
        hull = self.chain[self.line.type_id]
        runs, jobs = job_sizing(hull, self.line.quantity)
        # Hull units already in build this cycle (Line.started): their
        # jobs hold a slot of this sitting already, and what they drew
        # is what THOSE jobs draw — the rest of the line is a job (or
        # jobs) of its own, with its own once-per-job rounding. The
        # line's want is the two together (second check 2026-12-19:
        # taken as "the whole line's draw less the started jobs'", the
        # remaining job came out a unit short on every input).
        started = max(0, min(self.line.started, self.line.quantity))
        packed = [(runs, jobs, False)]
        live_jobs = jobs
        if started:
            in_build = job_sizing(hull, started)
            rest = job_sizing(hull, self.line.quantity - started)
            packed = [(*in_build, True), (*rest, False)]
            live_jobs = rest[1]
        pool = self.pools.slots.get(hull.activity_id)
        key = (self.target, hull.activity_id)
        if pool is not None and self.pools.used.get(key, 0) + live_jobs > pool:
            self.out.warn(
                WARN_SLOTS,
                f"index {self.target}: {hull.name} needs {live_jobs} job"
                f"{'s' if live_jobs != 1 else ''} and the orders already fill "
                f"that pool ({pool} slots)",
            )
        self.pools.used[key] = self.pools.used.get(key, 0) + live_jobs
        self._stage(
            hull, ROLE_HULL, self.target, self.target, self.line.quantity,
            float(self.line.quantity), runs, jobs, started_qty=started,
        )
        inside: dict[int, int] = {}
        if hull.draw is not None:
            made = sum(part[0] for part in packed) * max(1, hull.portion_size)
            share = self.line.quantity / made if made else 1.0
            for part_runs, part_jobs, in_build in packed:
                if part_runs <= 0:
                    continue
                for material_id, qty in hull.draw(part_runs, part_jobs).items():
                    if material_id == hull.type_id:
                        continue
                    self._want(material_id, self.target, qty, qty * share)
                    if in_build:
                        inside[material_id] = inside.get(material_id, 0) + qty
        # Every consumer of an item sits shallower than it (bom.expand's
        # depth is the max over its consumers), so one pass in depth order
        # sees an item's whole demand before covering it.
        for node in sorted(self.chain.values(), key=lambda n: (n.depth, n.type_id)):
            if node.type_id == hull.type_id:
                continue
            for need_run in sorted(self.demand.get(node.type_id, {})):
                plan, cost = self.demand[node.type_id][need_run]
                self._cover(node, need_run, int(math.ceil(plan)), cost)
        self._mark_started(inside)
        return self.out

    def _mark_started(self, inside: Mapping[int, int]) -> None:
        """Mark, on the stages that cover the hull's own inputs, the
        units already inside the hull jobs in build (`inside`, by type):
        what was on hand first — the line's own, spare, working stock —
        and bought units last, so what is still to BUY is never taken to
        be in a job. The stages themselves are untouched: the line was
        covered whole, against the stock as it stood before those jobs
        took their inputs, so its record — and its cost — is the same
        with its hulls in build as before (second check 2026-12-19:
        shared out of the last plan's record instead, the record
        drifted with every re-plan and the cost with it)."""
        for type_id, units in inside.items():
            for role in (ROLE_RAW, ROLE_OWN, ROLE_SPARE, ROLE_STOCK, ROLE_BUY):
                stage = self._stages.get((type_id, role, self.target, self.target))
                if stage is None or units <= 0:
                    continue
                stage.started_qty = min(stage.qty, units)
                units -= stage.started_qty


def _burden(result: LineSchedule, chain_cost) -> tuple:
    """What a line's date costs it, worst first: the inputs nothing can
    buy, the ISK its date-forced purchases cost over building, the
    pipelines' working stock it takes (at chain cost), the UNITS the
    date forces — bought, or taken from working stock — and the slot
    warnings it raises. The units break a tie in ISK (sixth check
    2026-12-20): a date-forced purchase of an item the market beats on
    its quote has no premium and weighed nothing, so on the tie the
    rule's walk stood — eighteen units bought past the cheap book, the
    spare item left in the hangar. The units come BEFORE the slot
    warnings: on a tie in ISK the walk kept can be the one that leaves
    more over-filled slot pools (independent check of the rule as
    applied, 2026-12-20: 2 of 12,000 random worlds, both with one- or
    two-slot pools; ordered the other way one of the two came out
    worse and purchases past the cheap book came back)."""
    stock = sum(
        (chain_cost(stage.type_id) or 0.0) * stage.qty
        for stage in result.stages if stage.role == ROLE_STOCK
    )
    forced = sum(
        stage.forced_qty if stage.role == ROLE_BUY else stage.qty
        for stage in result.stages
        if stage.role in (ROLE_BUY, ROLE_STOCK)
    )
    slots = sum(1 for code, _text in result.warnings if code == WARN_SLOTS)
    return (result.unbuyable, round(result.forced_isk), round(stock), forced, slots)


def _plan_line(line, run_number, target, pools, buy_cost, chain_cost) -> LineSchedule:
    """One line's walk against `pools`, which it consumes.

    The reach rule holds (in_reach) — unless turning stock away leaves
    THIS line worse off than taking it (_burden). The rule reads the
    chain's shape: it cannot see a build pulled a run earlier because
    the orders' own jobs fill a slot pool, and then the build's inputs
    may be date-forced where the spare item was sitting in the hangar
    (independent check of the draft, 2026-12-20: 87 of 1,800 random
    chains with one-slot pools; never on the user's data, not with the
    pools cut to a quarter). So where the rule turned anything away the
    line is walked once more without it, and the rule's plan is kept
    unless the other is better for it — judged against the stock and
    the slots THIS line meets, at its turn. Across lines nothing is
    promised: where the orders' own jobs fill a slot pool, a line that
    keeps the rule spends slots a later line then lacks, and a line
    whose remembered claim lapsed (engine._order_plan) may have to buy
    what it had held (sixth check 2026-12-20, random chains, most with
    one- to three-slot pools: 5 lines and 3 schedules in 2,000 worlds
    worse than under the old rule, 210 schedules cheaper; none with
    room in the pools; PROJECT.md §11 Special orders (30))."""
    trial = pools.copy()
    planner = _LinePlanner(line, run_number, target, trial, buy_cost, chain_cost)
    result = planner.run()
    if planner.refused:
        other = pools.copy()
        ungated = _LinePlanner(
            line, run_number, target, other, buy_cost, chain_cost, reach=False
        ).run()
        if _burden(ungated, chain_cost) < _burden(result, chain_cost):
            result, trial = ungated, other
    pools.take(trial)
    return result


def earliest_run(line: Line, run_number: int, pools: Pools, buy_cost, chain_cost) -> int | None:
    """The earliest index the line's hull job could start in with nothing
    bought to make the date — stock applied, the pools as they stand
    (probes take nothing). None when no index within reach is free of
    forced purchases (an input with no blueprint path in time and no
    market, or the orders' own slot pressure)."""
    hull = line.chain[line.type_id]
    reach = line.below.get(hull.type_id, 0)
    for target in range(run_number, run_number + reach + _EARLIEST_SLACK + 1):
        probe = _plan_line(line, run_number, target, pools.copy(), buy_cost, chain_cost)
        forced = any(s.role == ROLE_BUY for s in probe.stages) and (
            probe.forced_buys > 0 or probe.unbuyable > 0
        )
        if not forced:
            return target
    return None


def schedule(
    lines, run_number: int, pools: Pools,
    buy_cost: Callable[[int], float | None],
    chain_cost: Callable[[int], float | None],
) -> Schedule:
    """Schedule every line against `run_number` — the index run being
    planned (the open run, or the next one when none is open). Lines are
    served in the order given (the caller's priority: earlier target,
    then older order); each takes its stock and its slots before the
    next. A line whose target has passed is scheduled in `run_number`
    and says so. `pools` is consumed."""
    out = Schedule(run_number=run_number)
    for line in lines:
        if line.quantity <= 0 or line.type_id not in line.chain:
            continue
        target = max(line.target_run, run_number)
        earliest = earliest_run(line, run_number, pools, buy_cost, chain_cost)
        result = _plan_line(line, run_number, target, pools, buy_cost, chain_cost)
        result.earliest_run = earliest
        if line.target_run < run_number:
            result.warn(
                WARN_LATE,
                f"target index {line.target_run} has passed — the hull job is "
                f"scheduled in index {run_number}",
            )
        taken = sum(
            1 for s in result.stages
            if s.role == ROLE_STOCK and s.qty > s.started_qty
        )
        if taken:
            result.warn(
                WARN_STOCK,
                f"index {target} is sooner than the chain can be built for: "
                f"{taken} intermediate{'s are' if taken != 1 else ' is'} taken from "
                "your pipelines' working stock — their own jobs that run short "
                "of it wait, and the stock is rebuilt over the following runs "
                "(nothing is bought in its place)",
            )
        if result.forced_buys:
            # A LATER target can force more than an earlier one: built
            # this late, a stage's inputs are date-forced where the
            # earlier index took the finished item from the pipelines'
            # stock (PROJECT.md §11 limit (24); user ruling 2026-12-20:
            # the rule stays, the advice says what is so). "Sooner than
            # the chain allows (earliest without buying: 4)" was printed
            # for a line at index 6.
            if earliest is not None and earliest < target:
                lead = (
                    f"index {target} forces purchases that index {earliest} would "
                    "not — built this late, the inputs of a stage are date-forced "
                    "where the earlier index took the finished item from your "
                    "pipelines' stock"
                )
            else:
                lead = f"index {target} is sooner than the chain allows" + (
                    f" (earliest without buying: {earliest})" if earliest else ""
                )
            count = result.forced_buys
            result.warn(
                WARN_TIGHT,
                f"{lead} — {count} intermediate{'s have' if count != 1 else ' has'} "
                "to be bought or built ahead to make it, "
                f"{result.forced_isk:,.0f} ISK over building if bought",
            )
        out.lines[line.line_id] = result
    return out


def premiums(
    lines, run_number: int, pools: Pools,
    buy_cost: Callable[[int], float | None],
    chain_cost: Callable[[int], float | None],
) -> dict[int, tuple[float, float]]:
    """{line_id: (what the date-forced purchases cost over building, the
    pipelines' working stock taken — at chain cost)} of `lines` scheduled
    as given: schedule() without the earliest-index probes and the
    warnings. What a "what if this order's target were index T" asks
    (user ruling 2026-12-20): the caller hands in the lines with one
    order's targets moved, in the priority order that gives them, and a
    copy of the pools — which is consumed.

    The WHOLE schedule, not one line's probe: an order that moves takes
    stock and cheap units another order was counting on (on the user's
    orders, Beyond 1 at index 5 cost itself 15.3B over building and
    Beyond 2 another 10.8B, where the line-by-line probe behind
    "earliest without buying" read 5.8B)."""
    out: dict[int, tuple[float, float]] = {}
    for line in lines:
        if line.quantity <= 0 or line.type_id not in line.chain:
            continue
        result = _plan_line(
            line, run_number, max(line.target_run, run_number), pools,
            buy_cost, chain_cost,
        )
        stock = sum(
            (chain_cost(stage.type_id) or 0.0) * stage.qty
            for stage in result.stages if stage.role == ROLE_STOCK
        )
        out[line.line_id] = (result.forced_isk, stock)
    return out
