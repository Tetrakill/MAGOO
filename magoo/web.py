"""Flask routes (PROJECT.md §3). Server-rendered Jinja2, no JS frameworks.

Pages: dashboard, pipelines, planning (steady-state cycle analysis, never
persisted), settings (globals + tracked systems + per-class build settings),
blueprints (ME/TE overrides), characters (pool + in-app SSO login), index
runs (list + detail with buy/build lists and multibuy export).
"""

import json
import logging
import math
import os
import re
import secrets as pysecrets
import sqlite3
import threading
import time
import webbrowser
from datetime import datetime, timezone
from urllib.parse import urlsplit

from flask import (
    Flask,
    abort,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)
from markupsafe import escape

import httpx

from magoo import __version__

from . import (
    bom,
    buying,
    config,
    costing,
    engine,
    esi,
    holds,
    industry,
    ledger,
    market,
    networth,
    sdeimport,
    store,
    update,
)
from .refdata import Refdata

log = logging.getLogger(__name__)

STRUCTURE_CHOICES = (
    (None, "NPC Station"),
    (config.STRUCTURE_TYPE_RAITARU, "Raitaru"),
    (config.STRUCTURE_TYPE_AZBEL, "Azbel"),
    (config.STRUCTURE_TYPE_SOTIYO, "Sotiyo"),
    (config.STRUCTURE_TYPE_ATHANOR, "Athanor"),
    (config.STRUCTURE_TYPE_TATARA, "Tatara"),
)

def isk_sig(value, digits: int = 4) -> str:
    """Abbreviated ISK at `digits` significant figures — the Net Worth and
    Ledger tabs' figure (user ruling 2026-12-05: four): 2,071B / 775.4B /
    45.52B / 5.800B / 535.3M / 12.50K / 376. Rounded to the significant
    figures FIRST, so 999.96M reads 1.000B, never 1,000.0M. Full figure
    belongs in a title= next to it, as for isk_short."""
    if value is None:
        return "—"
    sign = "−" if value < 0 else ""
    v = abs(value)
    if v == 0:
        return "0"
    v = float(f"{v:.{digits}g}")
    for unit, div in (("B", 1e9), ("M", 1e6), ("K", 1e3)):
        if v >= div:
            n = v / div
            whole = len(str(int(n + 1e-9)))            # digits before the point
            return f"{sign}{n:,.{max(0, digits - whole)}f}{unit}"
    return f"{sign}{v:,.0f}"


def _sde_message(status: dict) -> str:
    """One human-readable line for an sdeimport.ImportJob status dict —
    the same wording serves the checklist's server-rendered initial state
    and the /sde/status poll."""
    state, stage = status.get("state"), status.get("stage")
    build = status.get("build", "?")
    if state == "error":
        return f"failed — {status.get('error', 'unknown error')}"
    if state == "done":
        if status.get("changed"):
            return f"build {build} imported"
        return f"build {build} — already up to date"
    if state != "running":
        return ""
    if stage == "download":
        done, total = status.get("done", 0), status.get("total", 0)
        if total:
            return f"downloading — {done / 1e6:,.0f} / {total / 1e6:,.0f} MB"
        return f"downloading — {done / 1e6:,.0f} MB"
    if stage == "import":
        return (
            f"importing — {status.get('dataset', '…')} "
            f"({status.get('step', 0)}/{status.get('steps', 8)})"
        )
    if stage == "finalize":
        return "finishing — recording the new build"
    if stage == "resolved":
        if status.get("outdated"):
            return (
                f"build {build} — game data predates this version, "
                "importing it again"
            )
        return f"build {build} — starting download"
    if stage == "current":
        return f"build {build} — already up to date"
    return "checking for a new build"


def _split_structure_components(builds_mfg_all, buys):
    """(struct_builds, struct_buys) — v1.9 gave structure components their
    own Plan/Chain section; since 2026-09-01 the built rows render as a
    "Structure Components" category group INSIDE Manufacturing (via
    _display_category) and only the bought rows keep a sub-table there
    (they stay in the Buy list / Multibuy too), so the split feeds the
    Mfg-slots sub-line and that sub-table. Slot totals must keep summing
    over builds_mfg_all: the split is display-only."""
    is_comp = lambda i: i["group_id"] in config.STRUCTURE_COMPONENT_GROUPS
    return (
        [i for i in builds_mfg_all if is_comp(i)],
        [i for i in buys if is_comp(i)],
    )


STRUCTURES_LABEL = "Upwell Structures"
STRUCTURE_MODULES_LABEL = "Structure Rigs & Modules"
STRUCTURE_COMPONENTS_LABEL = "Structure Components"
_UNRANKED = 20

# Buy tab group headings (v1.29). These are UI labels, NOT SDE group names
# (contract review A23: group 18 is "Mineral", 711 "Harvestable Cloud",
# 1136 "Fuel Block", and category 43 is "Planetary Commodities" spread
# over four tier groups) — the tab files a row under the family the user
# shops for, in the order they shop. Anything else keeps its EVE group
# name via _display_category and sorts alphabetically after these five.
BUY_GROUP_MINERALS = "Minerals"
BUY_GROUP_MOON = "Moon Materials"
BUY_GROUP_GAS = "Gas"
BUY_GROUP_PLANETARY = "Planetary Industry"
BUY_GROUP_FUEL = "Fuel Blocks"
# Planetary Commodities. config.py has no constant for it and no agent
# owns that file (A24), so the id lives here.
_CATEGORY_PLANETARY = 43
_BUY_GROUP_BY_GROUP = {
    config.COMPRESSED_MINERALS_GROUP: BUY_GROUP_MINERALS,
    config.COMPRESSED_MOON_GROUP: BUY_GROUP_MOON,
    config.COMPRESSED_GAS_SOURCE_GROUP: BUY_GROUP_GAS,
    **{g: BUY_GROUP_FUEL for g in config.FUEL_BLOCK_GROUPS},
}
# Buy-tab specific: _CATEGORY_RANK ranks the Plan tab's job sections and
# must not learn these.
_BUY_GROUP_RANK = {
    BUY_GROUP_MINERALS: 0,
    BUY_GROUP_MOON: 1,
    BUY_GROUP_GAS: 2,
    BUY_GROUP_PLANETARY: 3,
    BUY_GROUP_FUEL: 4,
}

_CATEGORY_RANK = {
    # Manufacturing section ordering
    "T1 Capital Ships": 0,
    "T2 Capital Ships": 1,
    "T1 Subcapital Ships": 2,
    "T2/T3 Subcapital Ships": 3,
    STRUCTURES_LABEL: 4,
    STRUCTURE_MODULES_LABEL: 5,
    # Reaction section ordering
    "Intermediate Materials": 10,
    "Composite": 11,
    "Hybrid Polymers": 12,
    "Molecular-Forged Materials": 13,
}


def _display_category(ref, type_id, group_id, category_id, group_name) -> str:
    """Ships split by tech level and scale (freighters and jump freighters
    count under the capital umbrella); Upwell structures and their
    rigs/modules collapse to one heading each (v1.9 — category 66 alone
    spans 100+ EVE groups); everything else shows its EVE group."""
    if category_id == config.CATEGORY_SHIP:
        advanced = (
            ref.attribute_by_name(type_id, config.ATTR_TECH_LEVEL, 1.0) >= 2.0
        )
        if group_id in config.EXACT_QTY_SHIP_GROUPS:
            return "T2 Capital Ships" if advanced else "T1 Capital Ships"
        return "T2/T3 Subcapital Ships" if advanced else "T1 Subcapital Ships"
    if category_id == config.CATEGORY_STRUCTURE:
        return STRUCTURES_LABEL
    if category_id == config.CATEGORY_STRUCTURE_MODULE:
        return STRUCTURE_MODULES_LABEL
    if group_id in config.STRUCTURE_COMPONENT_GROUPS:
        return STRUCTURE_COMPONENTS_LABEL
    return group_name


def _chain_status(x) -> str:
    """The Chain tab's status badge — the plan's DECISION for the row, not
    its shape (2026-08-23; it used to read build/react for anything
    buildable with a deficit, contradicting the Plan tab for intermediates
    the savings rule, blacklist or capacity had flipped to buy):
    alchemy route rows → 'alchemy'; a deficit met by jobs → 'build' /
    'react' (a partly-bought capacity loser keeps its build status and is
    badged '+buy'; a partly-built one with NO purchase fallback — a starved
    final or an unpriced intermediate — keeps it too and is badged
    '+unmet', see _chain_short); a deficit met by purchase → 'buy'; a
    composite whose deficit the alchemy route covers → 'alchemy'; a
    deficit nothing covers → 'unmet'; no deficit → 'covered'."""
    if x["alchemy_route"]:
        return "alchemy"
    if not (x["deficit"] and x["deficit"] > 0):
        return "covered"
    if x["build_qty"] > 0:
        return "react" if x["activity_id"] == 11 else "build"
    if x["buy_qty"] > 0 or x.get("compressed_covered", 0) > 0:
        # v1.25: a raw fully covered by compressed purchases is still a
        # purchase, not unmet demand.
        return "buy"
    if x["alchemy_out"] > 0:
        return "alchemy"
    return "unmet"


def _unmet_row(i) -> bool:
    """The Plan tab's Unmet list — the same rule as the Chain tab's
    _chain_short, over a persisted row: capacity-limited, and the jobs,
    the purchase and the alchemy route together still fall short of the
    deficit (v1.26: a capacity shortfall buys only from rungs the market
    holds, so a partly-bought row can be short too)."""
    deficit = i["deficit_qty"] or 0
    if not (i["capacity_limited"] and deficit > 0):
        return False
    return _unmet_qty(i) > 0


def _unmet_qty(i) -> int:
    """Units of a row's deficit nothing covers (0 when covered)."""
    covered = (
        (i["recommended_build_qty"] or 0)
        + (i["recommended_buy_qty"] or 0)
        + ((i["alchemy_output_qty"] or 0) if "alchemy_output_qty" in i.keys() else 0)
    )
    return max(0, (i["deficit_qty"] or 0) - covered)


def _ready_qty(i, key: str = "order_ready_qty") -> int:
    """Units of a plan row that the special orders' build-ahead list
    brings ("To have ready by index N" — user ruling 2026-12-20: they are
    off the run's Buy list, and the plan counts on them all the same) or,
    under another `key`, their part of the row's fill. 0 on a row that
    does not carry the column: a steady-state row, a hand-built one, a
    run planned before the ruling."""
    try:
        return int(i[key] or 0) if key in i.keys() else 0
    except (TypeError, ValueError):
        return 0


def _run_pool(run, column: str, fallback: int) -> int:
    """The slot pool a persisted run was planned against (v1.27.1,
    schema 11), or the settings' pool for a run planned before it was
    recorded."""
    if column in run.keys() and run[column] is not None:
        return run[column]
    return fallback


def _jobs_to_run(i) -> int:
    """Jobs a row says to RUN NOW (v1.27.1, user ruling 2026-09-09): the
    install check's figure where the row carries one, else the plan's —
    the job tables, their section stats and the totals strip all read
    this, so the page adds up to what the user will actually install."""
    if "install_jobs" in i.keys() and i["install_jobs"] is not None:
        return int(i["install_jobs"])
    return int(i["jobs_allocated"] or 0)


def _build_qty_to_run(i) -> int:
    """Units the jobs to run now will build (_jobs_to_run's twin)."""
    if "install_runs" in i.keys() and i["install_runs"] is not None:
        return int(i["install_runs"]) * int(i["portion_size"] or 0)
    return int(i["recommended_build_qty"] or 0)


def _install_context(ref, settings_, items) -> dict:
    """run_detail's install-check derivations (v1.27.1, engine Phase 7.6)
    over the persisted rows: the materials whose planned draw exceeds
    what stock on hand, in-flight jobs and this cycle's buys hold (each
    with the cut consumers that eat it), the jobs installable now against
    the jobs planned, the finals in install-priority order with the
    persisted return on cost that ranked them, and a type-id → name
    lookup for the binding-material tooltips. A run planned before the
    check existed carries NULLs throughout and renders none of it."""

    def col(i, key):
        return i[key] if key in i.keys() else None

    names = {i["type_id"]: i["name"] for i in items}

    def name_of(type_id) -> str:
        if type_id in names:
            return names[type_id]
        if type_id is not None and type_id < 0:
            return "the slot pool — no free slot this cycle"
        try:
            return ref.type_info(type_id).name
        except KeyError:
            return f"type {type_id}"

    consumers = [i for i in items if col(i, "install_runs") is not None]
    # Every short input a cut consumer eats holds it back — not only the
    # tightest one its own tooltip names — so a short input lists all
    # the cut consumers that draw on it.
    limits: dict[int, list[str]] = {}
    for i in consumers:
        if (i["install_runs"] or 0) >= (i["runs_allocated"] or 0):
            continue
        if (i["install_limited_by"] or 0) < 0:
            continue  # stopped by the slot pool, not by an input
        for m, _q in ref.materials(i["blueprint_id"], i["activity_id"]):
            limits.setdefault(m, []).append(i["name"])
    short = []
    for i in items:
        units = col(i, "install_short_qty")
        if not units:
            continue
        # Units no stored sell order held are not bought (the unsourced
        # badge) — the engine leaves them out of availability.
        # (unfilled_qty is the fill of everything arriving on the row:
        # the Buy list's units and what the orders' build-ahead list
        # brings. Only the Buy list's own part comes off: the list is to
        # be bought OR built ahead, so the plan counts on all of it —
        # _final_availability)
        ready_unsourced = _ready_qty(i, "order_ready_unfilled_qty")
        unsourced = max(0, (col(i, "unfilled_qty") or 0) - ready_unsourced)
        bought = (i["recommended_buy_qty"] or 0) - unsourced
        ready = _ready_qty(i)
        covered = col(i, "compressed_covered_qty") or 0
        short.append(
            {
                "row": i,
                "name": i["name"],
                "draw": i["install_draw_qty"] or 0,
                "on_hand": i["on_hand_qty"] or 0,
                "in_jobs": i["in_progress_qty"] or 0,
                "bought": bought,
                "unsourced": unsourced,
                "ready": ready,
                "covered": covered,
                "available": (i["on_hand_qty"] or 0)
                + (i["in_progress_qty"] or 0)
                + bought
                + ready
                + covered,
                "short": units,
                "limits": limits.get(i["type_id"], []),
            }
        )
    finals = [
        {
            "row": i,
            "name": i["name"],
            "priority": i["install_priority"],
            # The figure the engine ranked on, persisted with the row —
            # never recomputed here (a capital final's sell reference is
            # the structure quote the run route handed the snapshot).
            "return": col(i, "install_return"),
            # Inputs the chain cost priced at 0 (the 'N unpriced' badge):
            # the return reads high, and the engine ranks such a final
            # after every fully priced one.
            "unpriced": col(i, "savings_unpriced_inputs") or 0,
            "bound": (
                name_of(i["install_limited_by"])
                if i["install_limited_by"] is not None
                else None
            ),
        }
        for i in sorted(
            (i for i in consumers if col(i, "install_priority")),
            key=lambda i: i["install_priority"],
        )
    ]
    return dict(
        install_checked=bool(consumers),
        install_short=short,
        install_jobs_now=sum(i["install_jobs"] or 0 for i in consumers),
        install_jobs_planned=sum(i["jobs_allocated"] or 0 for i in consumers),
        install_finals=finals,
        type_names=names,
        name_of=name_of,
    )


def _chain_short(x) -> bool:
    """Unmet demand on a row that still reads build/react: capacity-limited
    and the jobs plus whatever the market could supply fall short of
    the deficit — the Plan tab's "Unmet" list, so the two tabs count the
    same items. v1.26: a capacity shortfall buys only from rungs the
    market holds, so a partly-bought row can still be short."""
    if not (x["capacity_limited"] and x["deficit"] and x["deficit"] > 0):
        return False
    covered = x["build_qty"] + x["buy_qty"] + (x.get("alchemy_out") or 0)
    if covered <= 0:
        return False  # nothing planned at all: the status 'unmet' covers it
    return covered < x["deficit"]


def _installed_qty(i) -> int:
    """Units of the row's type installed this cycle (index_run_item.
    installed_qty, v1.29 revision 7); 0 on a row planned before the column
    (NULL) and on a _steady_rows dict."""
    if "installed_qty" not in i.keys():
        return 0
    return int(i["installed_qty"] or 0)


def _job_rows(items, activity_id, final_ids) -> list:
    """The Industry Jobs table rows for one activity (1 manufacturing, 11
    reactions; alchemy rows have their own section): every row that builds,
    plus — revision 7, contract review amendment 9 — a final whose wave is
    already installed this cycle (installed_qty > 0) and so builds nothing
    more. It stays listed with no job to run and its "installed N/M" badge;
    it adds nothing to the slot counts or the section's build value.
    Keeps the rows' own order (depth, then name)."""
    return [
        i
        for i in items
        if i["activity_id"] == activity_id
        and not i["alchemy_for_type_id"]
        and (
            (i["recommended_build_qty"] or 0) > 0
            or (i["type_id"] in final_ids and _installed_qty(i) > 0)
        )
    ]


def _group_by_category(ref, rows) -> list:
    """[(display category, rows)] ranked by _CATEGORY_RANK — the grouping
    the Plan-view job tables share (run_detail and the Planning tab)."""
    grouped: dict[str, list] = {}
    for row in rows:
        label = _display_category(
            ref,
            row["type_id"],
            row["group_id"],
            row["category_id"],
            row["category"],
        )
        grouped.setdefault(label, []).append(row)
    return sorted(
        grouped.items(),
        key=lambda entry: (_CATEGORY_RANK.get(entry[0], _UNRANKED), entry[0]),
    )


def _steady_rows(ref, plan) -> list[dict]:
    """A live Plan's items as the dict rows the plan templates read (the
    persisted-column shape run_detail gets from its SQL join) — the
    Planning tab renders a plan that was never written, so the ref
    name/group join happens here instead. Ordered like the join:
    depth, then name."""
    group_ids = {
        ref.type_info(item.type_id).group_id for item in plan.items.values()
    }
    group_names = {}
    if group_ids:
        marks = ",".join("?" * len(group_ids))
        group_names = {
            row["group_id"]: row["name"]
            for row in ref.conn.execute(
                "SELECT group_id, name FROM ref_group "
                f"WHERE group_id IN ({marks})",
                tuple(group_ids),
            )
        }
    rows = []
    for item in sorted(plan.items.values(), key=lambda i: (i.depth, i.name)):
        info = ref.type_info(item.type_id)
        rows.append(
            {
                "type_id": item.type_id,
                "name": item.name,
                "group_id": info.group_id,
                "category_id": info.category_id,
                "category": group_names.get(info.group_id, ""),
                "depth": item.depth,
                "activity_id": item.activity_id,
                "blueprint_id": item.blueprint_id,
                "portion_size": item.portion_size,
                "merged_min_qty": item.merged_min_qty,
                "cycle_need_qty": item.cycle_need_qty,
                "target_stock_qty": item.target_stock_qty,
                "deficit_qty": item.deficit_qty,
                "recommended_build_qty": item.recommended_build_qty,
                "recommended_buy_qty": item.recommended_buy_qty,
                "jobs_allocated": item.jobs_allocated,
                "jobs_needed_unconstrained": item.jobs_needed_unconstrained,
                "total_runs_needed": item.total_runs_needed,
                "runs_allocated": item.runs_allocated,
                "max_runs_per_job": item.max_runs_per_job,
                "time_per_run": item.time_per_run,
                "capacity_limited": item.capacity_limited,
                "market_buy_qty": item.market_buy_qty,
                "market_fallback_qty": item.market_fallback_qty,
                "savings_unpriced_inputs": item.savings_unpriced_inputs,
                "price_snapshot": item.price_snapshot,
                "price_region_wide": item.price_region_wide,
                "buy_venue": item.buy_venue,
                "structure_units_cheaper": item.structure_units_cheaper,
                "alchemy_for_type_id": item.alchemy_for_type_id,
                "direct_unit_cost": item.direct_unit_cost,
                "alchemy_unit_cost": item.alchemy_unit_cost,
                # Schema 14: the steady plan runs no alchemy, so no job is
                # for sale; the keys exist for one row shape.
                "alchemy_profit_jobs": 0,
                "alchemy_sale_net_unit": None,
                "alchemy_route_unit_cost": None,
                "held_for_sale_qty": None,
                # v1.25: the steady-state path never runs the compressed
                # pass; the keys exist so _buy_context sees one shape.
                "compressed_outputs": None,
                "compressed_ladder_units": None,
                "compressed_fill_orders": None,
                "compressed_wanted_qty": None,
                "compressed_covered_qty": 0,
                "effective_unit_cost": None,
                "hub_buy_qty": None,
                "hub_fill_price": None,
                "hub_fill_orders": None,
                "structure_buy_qty": None,
                "structure_fill_price": None,
                "structure_fill_orders": None,
                "unfilled_qty": 0,
                "unfilled_price": None,
                # v1.27.1: the install check runs on the steady plan too
                # (its stocked draft rations the saturating reactions,
                # whose inputs sit at one cycle's target), but the Slot
                # Planner is a what-if with no stock of its own and shows
                # the PLAN — so the figures are dropped here, not carried:
                # _jobs_to_run and the section stats then read the plan's
                # jobs. The keys exist so the rows keep one shape.
                "install_runs": None,
                "install_jobs": None,
                "install_per_job": None,
                "install_limited_by": None,
                "install_priority": None,
                "install_return": None,
                "install_draw_qty": None,
                "install_short_qty": None,
                # v1.29 revision 7: the Slot Planner's steady plan passes
                # no cycle cut, so nothing counts as installed this cycle
                # (contract review amendment 9: both row shapes match).
                "installed_qty": 0,
                # Revision 7 fix pass: the persisted wave columns, for the
                # same one-shape reason (nothing installed: the wave is
                # the request).
                "requested_qty": item.requested_qty,
                "wave_qty": item.wave_qty,
            }
        )
    return rows


def _steady_demand(rows, activity_id) -> int:
    """Uncapped slot demand for one activity: jobs the plan builds (or
    would build but for the slot pool — capacity-limited rows count at
    their unconstrained size). Deliberate buys (savings rule, blacklist)
    are not demand. Steady plans carry no alchemy rows (alchemy is
    assumed off for planning); the filter below guards it anyway."""
    return sum(
        i["jobs_needed_unconstrained"]
        for i in rows
        if i["activity_id"] == activity_id
        and not i["alchemy_for_type_id"]
        and (i["recommended_build_qty"] > 0 or i["capacity_limited"])
    )


def _buy_context(rows, ref=None) -> dict:
    """The buy-side derivations run_detail and _planning_context share:
    the buy list and its total, plan-time venue provenance (structure vs
    hub, thin structure ladders shown as a Jita share, region-wide
    fallbacks), the structure-component
    split, and the per-venue Multibuy blocks. Rows are either sqlite rows
    (NULL-able columns) or _steady_rows dicts (never None) — the `or 0`
    guards cover both shapes identically."""
    buys = [i for i in rows if (i["recommended_buy_qty"] or 0) > 0]
    builds_mfg_all = [
        i
        for i in rows
        if (i["recommended_build_qty"] or 0) > 0 and i["activity_id"] == 1
    ]
    struct_builds, struct_buys = _split_structure_components(
        builds_mfg_all, buys
    )
    # v1.10: plan-time buy venue per row (NULL on pre-v1.10 rows = hub).
    # v1.25 fill pricing: a row walked on its ladders carries per-venue
    # quantities and may be SPLIT; a legacy row (hub_buy_qty NULL) puts
    # its whole quantity on its buy_venue. One Multibuy block per venue.
    def venue_split(i) -> tuple[int, int]:
        if "hub_buy_qty" in i.keys() and i["hub_buy_qty"] is not None:
            # ... less what the special orders' build-ahead list brings
            # of this fill (user ruling 2026-12-20): those units are off
            # the Buy list and its Multibuy — the row's own figures stay
            # the fill of both, which the order's cost reads.
            return (
                max(0, int(i["hub_buy_qty"] or 0) - _ready_qty(i, "order_ready_hub_qty")),
                max(
                    0,
                    int(i["structure_buy_qty"] or 0)
                    - _ready_qty(i, "order_ready_structure_qty"),
                ),
            )
        qty = int(i["recommended_buy_qty"] or 0)
        if i["buy_venue"] == store.BUY_VENUE_STRUCTURE:
            # v1.26.1: a single-quote structure row whose ladder held
            # fewer units beating Jita than the plan buys sends the rest
            # to Jita — the venue cell and Multibuy say so (it used to be
            # a 'shallow' / 'thin book' badge with the rest left implicit).
            cheaper = i["structure_units_cheaper"]
            if cheaper is not None and 0 < cheaper < qty:
                return qty - int(cheaper), int(cheaper)
            return 0, qty
        return qty, 0

    venue_qty = {i["type_id"]: venue_split(i) for i in buys}
    structure_buys = {t for t, (_h, s) in venue_qty.items() if s > 0}
    split_buys = {t for t, (h, s) in venue_qty.items() if h > 0 and s > 0}
    # 'unsourced' (badge text since v1.26.1; 'shallow' before): a
    # fill-priced row whose stored ladders ran out — the rest
    # (unfilled_qty) has no market: priced at the last rung walked, in
    # no venue quantity and no Multibuy block (review 2026-09-05, R5; the
    # engine folds a remainder into the Jita quantity only when Jita's
    # stored book was truncated at HUB_LADDER_MAX_RUNGS, so its real book
    # continues) — invariant hub_buy_qty + structure_buy_qty +
    # unfilled_qty == recommended_buy_qty + order_ready_qty (the units
    # the orders' build-ahead list brings are priced in the same fill;
    # their part of each figure is order_ready_hub_qty / _structure_qty
    # / _unfilled_qty, taken off here). The single-quote case (a
    # structure row whose ladder held fewer units beating Jita than the
    # plan buys) is no badge at all: venue_split above sends the rest to
    # Jita, so the venue cell and Multibuy show it as a split.
    unsourced = {
        i["type_id"]
        for i in buys
        if "hub_buy_qty" in i.keys()
        and i["hub_buy_qty"] is not None
        and (i["unfilled_qty"] or 0) - _ready_qty(i, "order_ready_unfilled_qty") > 0
    }
    # v1.25 compressed sourcing: the compressed buy rows (what each is
    # for, decoded), the raws they part-cover, and compressed rows whose
    # fill outran their venue's ladder at plan time.
    compressed = {}
    for i in buys:
        raw = i["compressed_outputs"] if "compressed_outputs" in i.keys() else None
        if raw:
            outputs = json.loads(raw) if isinstance(raw, str) else list(raw)
            # (material_id, name, units out, units used) — names resolved
            # here so the badge and the reprocess checklist share them.
            compressed[i["type_id"]] = [
                (
                    int(m),
                    ref.type_info(int(m)).name if ref is not None else str(m),
                    int(out),
                    int(used),
                )
                for m, out, used in outputs
            ]
    compressed_covered = {
        i["type_id"]: i["compressed_covered_qty"]
        for i in rows
        if "compressed_covered_qty" in i.keys()
        and (i["compressed_covered_qty"] or 0) > 0
    }
    # compressed_wanted_qty (ruling R6, 2026-09-05) once drove a badge for
    # a compressed buy shrunk below what the LP wanted; since v1.26.1 the
    # pass re-solves after pinning a type to its market's depth, so the
    # two are equal on new rows. Older rows show the figure in the
    # compressed badge's tooltip (_macros.compressed_badge) — no badge.
    return dict(
        buys=buys,
        compressed=compressed,
        compressed_covered=compressed_covered,
        buy_total=sum(
            (i["recommended_buy_qty"] or 0) * (i["price_snapshot"] or 0)
            for i in buys
        ),
        # Unpriced buy rows contribute 0 above — the total understates and
        # must say so (mirrors the profit pages' "N unpriced" badge).
        buys_unpriced=sum(1 for i in buys if i["price_snapshot"] is None),
        structure_buys=structure_buys,
        split_buys=split_buys,
        venue_qty=venue_qty,
        unsourced=unsourced,
        # User ruling 2026-12-20: the rows this plan counts on from the
        # special orders' build-ahead list — on no Buy list, in no total
        # above.
        order_ready=[i for i in rows if _ready_qty(i) > 0],
        # Plan-time provenance of price_snapshot: which bought inputs were
        # priced from a region-wide fallback.
        region_wide={i["type_id"] for i in buys if i["price_region_wide"]},
        multibuy_hub="\n".join(
            f"{i['name']} {venue_qty[i['type_id']][0]}"
            for i in buys if venue_qty[i["type_id"]][0] > 0
        ),
        multibuy_structure="\n".join(
            f"{i['name']} {venue_qty[i['type_id']][1]}"
            for i in buys if venue_qty[i["type_id"]][1] > 0
        ),
        struct_builds=struct_builds,
        struct_buys=struct_buys,
        struct_slots=sum(_jobs_to_run(i) for i in struct_builds),
        builds_mfg_all=builds_mfg_all,
    )


def _planning_context(ref, plan, settings_) -> dict:
    """Template context for the Slot Planner view, from a live
    (never-persisted) steady-state Plan. Shares the buy-side derivations
    with run_detail via _buy_context; everything stock- or
    wallet-dependent (low stock, wallets, multibuy) is absent here, and
    alchemy too — plan_steady_state plans direct reactions only."""
    rows = _steady_rows(ref, plan)
    bc = _buy_context(rows, ref)
    builds_reaction = [
        i
        for i in rows
        if i["recommended_build_qty"] > 0 and i["activity_id"] == 11
    ]
    return dict(
        rows=rows,
        reason=None,
        buys=bc["buys"],
        buy_total=bc["buy_total"],
        buys_unpriced=bc["buys_unpriced"],
        structure_buys=bc["structure_buys"],
        split_buys=bc["split_buys"],
        venue_qty=bc["venue_qty"],
        unsourced=bc["unsourced"],
        region_wide=bc["region_wide"],
        compressed=bc["compressed"],
        compressed_covered=bc["compressed_covered"],
        builds=bc["builds_mfg_all"],
        reactions=builds_reaction,
        builds_grouped=_group_by_category(ref, bc["builds_mfg_all"]),
        reactions_grouped=_group_by_category(ref, builds_reaction),
        struct_builds=bc["struct_builds"],
        struct_buys=bc["struct_buys"],
        struct_slots=bc["struct_slots"],
        capacity_rows=[i for i in rows if i["capacity_limited"]],
        unmet_qty=unmet_qty if "unmet_qty" in dir() else {},
        mfg_demand=_steady_demand(rows, config.ACTIVITY_MANUFACTURING),
        reaction_demand=_steady_demand(rows, config.ACTIVITY_REACTION),
        settings=settings_,
    )


def _alchemy_route_choices(ref) -> list[tuple[int, str]]:
    """The Settings page's alchemy blacklist grid (schema 14): one entry
    per data-derived route — (composite id, the unrefined product's name,
    e.g. "Unrefined Ferrofluid"), by that name (user wording 2026-10-30:
    the items are called Unrefined X, no secondary label)."""
    return sorted(
        (
            (composite_id, ref.type_info(route.unrefined_id).name)
            for composite_id, route in ref.alchemy_routes().items()
        ),
        key=lambda pair: pair[1],
    )


def _alchemy_section(ref, settings_, items, run_holds=None, quotes=None) -> list[dict]:
    """run_detail's Alchemy section rows: the reaction install plus the
    manual reprocess step and the cost comparison that justified it. A
    row with jobs added FOR SALE (schema 14) also carries the split: the
    composite units to sell in Jita, the net proceeds and route cost per
    unit they were judged against, and the expected profit. `run_holds`
    (user rulings 2026-10-31): {composite: holds.Hold} of this run — the
    for-sale figure is what ESI shows installed for sale (the hold) plus,
    on the open run, what the row's NEW jobs would add; an executed run
    sells its hold alone, so a Settings change never moves a frozen
    plan's figure (review #13)."""
    routes = ref.alchemy_routes()
    by_type = {i["type_id"]: i for i in items}
    run_holds = run_holds or {}
    alchemy = []
    for i in items:
        composite_id = i["alchemy_for_type_id"]
        if not composite_id or (i["recommended_build_qty"] or 0) <= 0:
            continue
        route = routes.get(composite_id)
        composite = by_type.get(composite_id)
        # v1.27.1: the section describes the jobs to RUN NOW — a row the
        # install check cut reprocesses only what those jobs deliver, so
        # the checklist, the expected composite and the savings follow
        # the install quantity, not the plan's.
        qty = _build_qty_to_run(i)
        cut = qty < (i["recommended_build_qty"] or 0)
        hold = run_holds.get(composite_id)
        # The hold's yield is frozen with it (D1); a row with a hold reads
        # the same yield for its badge and checklist, so a Settings change
        # never moves an executed run's figures (review #13 / #76).
        yield_ = (
            hold.yield_ if hold is not None and hold.yield_
            else settings_.alchemy_reprocess_yield
        )
        # Schema 14: of the units to run now, the ones for sale are what
        # the chain's own jobs (the savings moves, placed first) leave —
        # an install cut therefore trims the for-sale share first
        # (engine.alchemy_sale_split, the rule the persisted hold uses
        # too). _row_value, defined below: None on rows that predate the
        # column and on the render tests' bare dicts.
        profit_jobs = int(_row_value(i, "alchemy_profit_jobs") or 0)
        chain_units, sale_units = engine.alchemy_sale_split(
            i["jobs_allocated"] or 0, profit_jobs, i["max_runs_per_job"] or 0,
            i["portion_size"] or 1, _row_value(i, "install_runs"),
        )
        # Review #35 (2026-10-31): the for-sale jobs that RUN NOW — the
        # cut trims them first, so the plan's count overstates under one.
        per_job = int(i["max_runs_per_job"] or 0) * int(i["portion_size"] or 1)
        sale_jobs = math.ceil(sale_units / per_job) if per_job and sale_units else 0
        # Review 2026-12-05: quantity x base x yield is a float product —
        # 100 x 0.57 reads 56.99999999999999 — so the floor rounds the
        # noise away first, as the engine's credit does.
        new_sale_qty = (
            math.floor(round(sale_units * route.composite_qty * yield_, 9))
            if route else 0
        )
        # Sell qty is the pile (plus, on the open run, the new jobs' share);
        # the ACTIVE quantity is what is still to sell — the hold's unsold
        # remainder while it lives plus the new jobs' share — and is what
        # the expected profit, the For sale stat and the Total price: a
        # sold or returned pile earns nothing more here, the row's NEW
        # jobs still do (review 2026-10-31).
        held_active = hold.remaining if hold is not None and hold.live else 0
        if hold is None:
            sale_qty = new_sale_qty
            active_qty = new_sale_qty
        elif hold.run_status == buying.RUN_EXECUTED:
            sale_qty = hold.for_sale_qty
            active_qty = held_active  # a frozen plan: nothing new runs
        else:
            sale_qty = hold.for_sale_qty + new_sale_qty
            active_qty = held_active + new_sale_qty
        sale_net = _row_value(i, "alchemy_sale_net_unit")
        route_unit = _row_value(i, "alchemy_route_unit_cost")
        if route_unit is None and hold is not None:
            route_unit = hold.route_unit_cost
        profit_today = False
        if sale_net is None and hold is not None:
            # No NEW for-sale job this plan — the installed ones dropped
            # out of the listing — so the row carries no plan-time net:
            # the held units are priced at today's quote, and the panel
            # says so (preview 2026-10-31).
            sale_net = (quotes or {}).get(composite_id)
            profit_today = sale_net is not None
        profit_isk = (
            (sale_net - route_unit) * active_qty
            if active_qty and sale_net is not None and route_unit is not None
            else None
        )
        # What the route's units replace (2026-09-12): a swap replaces the
        # direct reaction, a buy move the composite's landed purchase. The
        # plan does not persist the split, so a composite bought outright
        # is measured against its landed price and any other against the
        # cheaper of the two — the Savings figure never overstates.
        direct = composite["direct_unit_cost"] if composite else None
        bought = (
            costing.landed_price(
                ref, settings_, composite["price_snapshot"],
                composite["buy_venue"], composite_id,
            )
            if composite is not None and composite["price_snapshot"] is not None
            else None
        )
        outright = composite is not None and (composite["jobs_allocated"] or 0) <= 0
        if outright and bought is not None:
            benchmark, benchmark_label = bought, "landed buy"
        elif direct is not None and bought is not None and bought < direct:
            benchmark, benchmark_label = bought, "landed buy (cheaper than the direct reaction)"
        else:
            benchmark, benchmark_label = direct, "direct"
        alchemy.append(
            {
                "item": i,
                "build_qty": qty,
                "composite_name": ref.type_info(composite_id).name,
                # Prefer the engine's persisted per-job-floored figure
                # (what the Chain tab shows); the one-shot recomputation
                # here floors once over the total and can disagree. A
                # cut row has no persisted figure for its install
                # quantity, so it takes the recomputation.
                # The composite units for the CHAIN (for-sale units are
                # `sale_qty`, below); the persisted figure is the engine's
                # credit, which never counts the for-sale jobs.
                "expected_qty": (
                    composite["alchemy_output_qty"]
                    if composite is not None
                    and composite["alchemy_output_qty"]
                    and not cut
                    else (
                        math.floor(
                            round(chain_units * route.composite_qty * yield_, 9)
                        )
                        if route
                        else 0
                    )
                ),
                "recovered": [
                    (ref.type_info(m).name, math.floor(round(qty * q * yield_, 9)))
                    for m, q in (route.recovered if route else ())
                ],
                "benchmark_unit": benchmark,
                "benchmark_label": benchmark_label,
                "alchemy_unit": (
                    composite["alchemy_unit_cost"] if composite else None
                ),
                # Schema 14: the for-sale share — the plan's job count,
                # the jobs that run now, the row's jobs to run now, the
                # units the new jobs add, and the units ESI shows
                # installed for sale (the hold).
                "profit_jobs": profit_jobs,
                "sale_jobs": sale_jobs,
                "jobs_now": _jobs_to_run(i),
                "sale_qty": sale_qty,
                "active_qty": active_qty,
                "held_active": held_active,
                "new_sale_qty": new_sale_qty,
                "hold_qty": hold.for_sale_qty if hold is not None else 0,
                "hold_plan_figure": hold.plan_figure if hold is not None else False,
                "hold_status": hold.status if hold is not None else None,
                "sale_net_unit": sale_net,
                "route_unit_cost": route_unit,
                "profit_isk": profit_isk,
                "profit_today": profit_today,
            }
        )
    return alchemy


# The Sell in Jita rows the For sale stat and the panel's Total sum: a
# pile sold or returned to stock is the Profit tab's figure, not this
# cycle's (user rulings 2026-10-31, D7) — since the review of the same
# day a row counts while it has an ACTIVE quantity (the hold's unsold
# remainder while it lives, plus the open run's new jobs), so a sold
# pile beside new jobs still counts the new jobs; these statuses are
# the ones that carry an active quantity.
_FOR_SALE_COUNTED = frozenset({"in flight", "delivered", "not installed", "plan figure"})


def _alchemy_sales(
    alchemy_rows, run_holds=None, targets=None, quotes=None, names=None, all_live=None
) -> list[dict]:
    """run_detail's "Sell in Jita" panel (user rulings 2026-10-31): one row
    per composite over the UNION of the Alchemy section's for-sale rows
    and this run's holds — once its jobs are installed a formula row
    lists only NEW jobs, or none, so the hold alone carries the pile
    (review #102). Sell qty is the section row's figure (the hold's
    installed units plus the new jobs' share; a hold-only row the hold's
    alone), Released = observed sales + by-hand marks, Held = what the
    hold still hides; the status is the hold's (returned to stock > sold
    > delivered > in flight > not installed) and `counted` says whether
    the For sale stat and the Total row sum the row. `run_holds`: this
    run's holds.Hold rows; `targets`: {composite: [delivered LIVE holds of
    any run with units left, oldest first]} — what Mark sold releases
    (D4), giving the form its max and the run it marks; `quotes`:
    {composite: today's net Jita quote per unit} and `names`: {composite:
    name} for a hold-only row's expected profit and label."""
    by_composite = {h.composite_type_id: h for h in (run_holds or ())}
    targets = targets or {}
    quotes = quotes or {}
    names = names or {}
    all_live = all_live or {}  # {composite: every LIVE hold} — the undo list's reach

    def blank(composite_id, name) -> dict:
        return {
            "composite_name": name,
            "composite_id": composite_id,
            "sell_qty": 0,
            "active_qty": 0,
            "held_active": 0,
            "net_unit": None,
            "route_unit": None,
            "profit_isk": None,
            "profit_today": False,  # the per-unit figures are today's quote, not the plan's
            "jobs": 0,
            "jobs_planned": 0,
            "hold": False,
            "hold_qty": 0,
            "hold_planned": None,
            "sold": 0,
            "by_hand": 0,
            "by_hand_priced": 0,
            "by_hand_unpriced": 0,
            "released": 0,
            "held": 0,
            "status": None,
            "live": False,
            "expires_after": None,
            "expiry_words": "",
            "plan_figure": False,
            "delivered_at": None,
            "jobs_end": None,
            "counted": True,
            "can_mark_sold": False,
            "mark_sold_max": 0,
            "mark_sold_runs": [],
            "mark_sold_run": None,
            "by_hand_rows": [],
        }

    sales: dict[int, dict] = {}
    for a in alchemy_rows:
        composite_id = a["item"]["alchemy_for_type_id"]
        if (
            not a.get("sale_qty") and not a.get("profit_jobs")
            and composite_id not in by_composite
        ):
            continue
        row = sales.setdefault(composite_id, blank(composite_id, a["composite_name"]))
        row["sell_qty"] += a["sale_qty"]
        row["active_qty"] += a.get("active_qty", a["sale_qty"])
        row["held_active"] += a.get("held_active", 0)
        row["jobs"] += a.get("sale_jobs", a["profit_jobs"])
        row["jobs_planned"] += a["profit_jobs"]
        if row["net_unit"] is None:
            row["net_unit"] = a.get("sale_net_unit")
        if row["route_unit"] is None:
            row["route_unit"] = a.get("route_unit_cost")
        if a.get("profit_isk") is not None:
            row["profit_isk"] = (row["profit_isk"] or 0.0) + a["profit_isk"]
        if a.get("profit_today"):
            row["profit_today"] = True
    for composite_id, hold in by_composite.items():
        row = sales.get(composite_id)
        if row is None:
            if hold.for_sale_qty <= 0 and not hold.releases and hold.planned_qty <= 0:
                continue  # a dropped proposal nothing was installed for (D2 rule 4)
            row = sales[composite_id] = blank(
                composite_id, names.get(composite_id, f"type {composite_id}")
            )
            row["sell_qty"] = hold.for_sale_qty
            row["active_qty"] = row["held_active"] = hold.remaining if hold.live else 0
            row["route_unit"] = hold.route_unit_cost
            row["net_unit"] = quotes.get(composite_id)
            if row["active_qty"] and row["net_unit"] is not None and row["route_unit"] is not None:
                row["profit_isk"] = (row["net_unit"] - row["route_unit"]) * row["active_qty"]
                row["profit_today"] = True
        row.update(
            hold=True,
            hold_qty=hold.for_sale_qty,
            hold_planned=hold.planned_qty,
            sold=hold.observed_qty,
            by_hand=hold.manual_priced_qty + hold.manual_unpriced_qty,
            by_hand_priced=hold.manual_priced_qty,
            by_hand_unpriced=hold.manual_unpriced_qty,
            released=hold.released_qty,
            held=hold.remaining,
            status=hold.status,
            live=hold.live,
            expires_after=hold.expires_after,
            expiry_words=holds.expiry_words(hold),
            plan_figure=hold.plan_figure,
            delivered_at=hold.delivered_at,
            jobs_end=hold.jobs_end,
            counted=row["active_qty"] > 0 or hold.status in ("not installed",),
        )
        if hold.run_status == buying.RUN_EXECUTED:
            row["jobs"] = 0  # a frozen plan: nothing runs now, the hold alone sells
        if row["active_qty"] <= 0:
            row["profit_isk"] = None  # sold or returned, nothing new: the Profit tab's figure
    for row in sales.values():
        ts = targets.get(row["composite_id"]) or []
        if ts:
            row["can_mark_sold"] = True
            row["mark_sold_max"] = sum(h.remaining for h in ts)
            row["mark_sold_runs"] = [h.run_number for h in ts]
            row["mark_sold_run"] = ts[0].run_number
        # The by-hand marks the panel lists with an undo: this run's
        # hold's and the Mark sold targets' (a mark posted here may have
        # landed on an older run's hold — D4, oldest first).
        seen: set[int] = set()
        marks = []
        for h in [
            by_composite.get(row["composite_id"]), *ts,
            *(all_live.get(row["composite_id"]) or ()),  # a mark that emptied an older hold
        ]:
            if h is None:
                continue
            for x in h.releases:
                if x["source"] != "manual" or x["release_id"] in seen:
                    continue
                seen.add(x["release_id"])
                marks.append({
                    "release_id": x["release_id"],
                    "qty": int(x["qty"]),
                    "unit_price": x["unit_price"],
                    "when": x["released_at"],
                    "run_number": h.run_number,
                    "live": h.live,
                })
        row["by_hand_rows"] = sorted(marks, key=lambda m: (m["when"], m["release_id"]))
    return sorted(
        sales.values(),
        key=lambda r: (not r["counted"], -(r["profit_isk"] or 0.0), r["composite_name"]),
    )


# --- Buy tab (v1.29, revision 3) -------------------------------------------
#
# What this cycle's inputs cost to BUY, what the plan counted on hand and
# what the pool purchased — Required · On Hand · Remaining · Purchased ·
# Ladder · Δ since revision 6 (user ruling R4 2026-09-28; the open run is
# re-planned in place by ▶ Re-plan, so nothing is subtracted from
# the plan here). Nothing is entered (user rulings 2026-09-28, R1): the
# ESI update
# stores the pool's wallet buys and the item exchanges it accepted, and
# buying.assign_purchases files them as run_purchase lines under the buying
# cycle they fall in (R2). The plan's own columns are never rewritten; the
# lines win inside the realized-costing snapshot loader, so a run with no
# purchases costs exactly what it did before v1.29.
#
# Every per-row Purchased / Ladder / Δ figure is costing.bought_cell — the
# blend_purchases arithmetic and the run's persisted freight rates realized
# costing lands a purchase with — so the two cannot disagree on what a line
# cost landed (contract review C14.5). They are R8's per-unit cells, not the
# realized change: that also depends on the costing basis and, for a covered
# raw, on the ore's reallocation, and the page never claims otherwise.


def _type_name(ref, type_id) -> str:
    """A type's name, or "type N" for one the local game data does not
    know (review 2026-09-28, P0). ESI purchases are stored whatever their
    type, and CCP adds items faster than the SDE import catches up: an
    unguarded type_info on the Buy tab turned one such purchase into a
    500 on every view of the run until a re-import. ledger._type_name is
    the Ledger's twin."""
    try:
        return ref.type_info(type_id).name
    except KeyError:
        return f"type {type_id}"


def _row_value(row, name):
    """One column of a sqlite3.Row / mapping, None when it has no such
    key (render tests hand these helpers bare dicts)."""
    keys = row.keys() if hasattr(row, "keys") else ()
    return row[name] if name in keys else None


def _run_buy_rates(run, settings_) -> dict[str, float]:
    """The inbound ISK/m³ rates this run's buys are landed at, per venue:
    the rates the run was PLANNED at, falling back to the live setting
    where a run persisted before those columns carries NULL — the same
    resolution costing._run_freight_rates + Settings.freight_in_rate
    make. A delivered price is already landed and hauls nothing (A14).

    Revision 4 (user ruling 2026-09-28): a purchase anywhere but Jita 4-4
    and the configured structure market — another station or structure,
    a contract handed over elsewhere — hauls at the default inbound rate
    (store.BUY_VENUE_OTHER), persisted per run the same way."""

    def rate(column, venue):
        value = _row_value(run, column)
        return value if value is not None else settings_.freight_in_rate(venue)

    return {
        store.BUY_VENUE_HUB: rate("freight_in_isk_per_m3", store.BUY_VENUE_HUB),
        store.BUY_VENUE_STRUCTURE: rate(
            "structure_freight_in_isk_per_m3", store.BUY_VENUE_STRUCTURE
        ),
        store.BUY_VENUE_OTHER: rate(
            "freight_in_default_isk_per_m3", store.BUY_VENUE_OTHER
        ),
        store.BUY_VENUE_DELIVERED: 0.0,
    }


def _buy_group(ref, row, covers) -> str:
    """The Buy tab heading one bought row files under. A compressed ore /
    gas row joins the group of the RAWS it covers (contract review A25:
    config.COMPRESSED_* are the raw groups — a compressed ore's own group
    is its ore group under category 25), the largest covered quantity
    winning, lowest group id breaking a tie."""
    tally: dict[int, int] = {}
    for material_id, _name, _out, used in covers or ():
        if used > 0:
            group = ref.type_info(material_id).group_id
            tally[group] = tally.get(group, 0) + used
    if tally:
        group = max(tally.items(), key=lambda kv: (kv[1], -kv[0]))[0]
        label = _BUY_GROUP_BY_GROUP.get(group)
        if label:
            return label
    label = _BUY_GROUP_BY_GROUP.get(row["group_id"])
    if label:
        return label
    if row["category_id"] == _CATEGORY_PLANETARY:
        return BUY_GROUP_PLANETARY
    return _display_category(
        ref,
        row["type_id"],
        row["group_id"],
        row["category_id"],
        row["category"],
    )


def _ore_shares_any(ore) -> bool:
    """Does this compressed row allocate any of its landed cost to a raw?

    True for a pre-v1.29 row (no compressed_alloc at all — the covered
    raws' effective_unit_cost still carries every ISK of it). False only
    for the engine's degenerate pick, whose outputs were worth nothing at
    plan time: it stores share 0.0 for every raw, so its landed ISK
    belongs to no row of this tab and the strip has to say so (B14)."""
    blob = _row_value(ore, "compressed_alloc")
    if not blob:
        return True
    try:
        alloc = json.loads(blob) if isinstance(blob, str) else blob
        return any(float(v) > 0 for v in alloc.values())
    except (TypeError, ValueError, AttributeError):
        return True


def _multibuy_text(entries, venue_key) -> str:
    """One Multibuy paste block: `name qty` per line, a SPACE, exactly as
    _buy_context builds the plan's own blocks (B34). `venue_key` names the
    quantity: a market's share for Multibuy All, `remaining` for a group's
    plain list (revision 8)."""
    return "\n".join(
        f"{e['name']} {e[venue_key]}" for e in entries if e[venue_key] > 0
    )


def _group_multibuy(group) -> dict:
    """One group's Multibuy: ONE plain list of what its rows still need.

    v1.29 revision 8 (user ruling R2 2026-09-29: "the straight no
    compression, just the item list with no Jita vs C-J6 differing
    lists"): one line per row whose Remaining > 0, quantity = Remaining,
    in the table's order, in _multibuy_text's `name qty` format. It is
    the raw item itself — a compressed-covered raw lists its direct AND
    covered units, as if bought straight, and no compressed ore is a line
    — and it is not split by market. Unsourced units are part of
    Remaining, so they are in it too (the row's `unsourced` badge says
    they had no market at plan time).

    Multibuy All keeps the plan's sell-ladder buy — the two per-market
    blocks with the ore lines (revision 6, contract review A15) — so it
    still reads `multibuy_ores`: every compressed ore the plan picked, in
    the ONE group _buy_group files it under (B36), so it is pasted once
    and in the groups' order. That is the ores' only use: revision 8's
    R2b (user ruling 2026-09-29: "the only place that matters is the
    multibuy all") removed the group's own ore table, so a group renders
    no ore as a row, a cell or a Multibuy line — what was paid for one
    stays in the Purchased totals and the Purchases section. A group
    names an ore only in tooltips: the covered raw's "N via compressed"
    tag (the ores the plan picked) and the Purchased title's via-compressed
    clause (an ore the pool bought that the plan did not pick,
    _line_sources)."""
    listed = [r for r in group["rows"] if r["remaining"] > 0]
    return {
        "multibuy": _multibuy_text(listed, "remaining"),
        "multibuy_items": len(listed),
        "multibuy_ores": list(group["ores"]),
    }


def _owner_names(conn) -> dict[tuple[str, int], str]:
    """{(owner_kind, owner_id): name} for the Purchases section — the pool's
    characters and the corporations the ESI refresh recorded."""
    names: dict[tuple[str, int], str] = {}
    for r in conn.execute(
        "SELECT character_id, character_name FROM pool_character"
    ):
        names[("character", r["character_id"])] = r["character_name"]
    for r in conn.execute(
        "SELECT corporation_id, corporation_name FROM esi_corp"
    ):
        if r["corporation_name"]:
            names[("corporation", r["corporation_id"])] = r["corporation_name"]
    return names


def _bought_contracts(conn, contract_ids) -> dict[int, sqlite3.Row]:
    """buy_contract rows by id, for the rows' `contract` badges (title,
    k)."""
    ids = sorted({int(i) for i in contract_ids})
    if not ids:
        return {}
    marks = ", ".join("?" * len(ids))
    return {
        r["contract_id"]: r
        for r in conn.execute(
            f"SELECT * FROM buy_contract WHERE contract_id IN ({marks})", ids
        )
    }


def _contract_label(contract, contract_id) -> str:
    """How a bought contract is named on the page: its title, else its id."""
    title = _row_value(contract, "title") if contract is not None else None
    return f"“{title}”" if title else f"#{contract_id}"


def _location_names(conn, ref, location_ids) -> dict[int, str]:
    """{location_id: how the page names it} for purchase locations (revision
    4, user ruling 2026-09-28: a purchase made elsewhere names where).

    The Ledger resolves a station or structure to its SOLAR SYSTEM only —
    location_system has no name column and the SDE import keeps no
    station table (contract review A12) — so a location is named by its
    system, or "location <id>" while the ESI pull has not resolved it
    (resolution is best-effort: a structure without docking rights never
    resolves). ledger._system_name is the Ledger's twin."""
    ids = sorted({int(i) for i in location_ids if i is not None})
    if not ids:
        return {}
    marks = ", ".join("?" * len(ids))
    systems = {
        r["location_id"]: r["solar_system_id"]
        for r in conn.execute(
            "SELECT location_id, solar_system_id FROM location_system "
            f"WHERE location_id IN ({marks})",
            ids,
        )
    }
    out: dict[int, str] = {}
    for location_id in ids:
        name = None
        system_id = systems.get(location_id)
        if system_id:
            row = ref.solar_system(int(system_id))
            name = row["name"] if row is not None else None
        out[location_id] = name or f"location {location_id}"
    return out


def _line_locations(conn, ref, lines, contracts) -> dict[tuple, str]:
    """{(esi_kind, esi_id): location name} for a run's wallet-buy lines
    bought at neither market (venue 'other') and for every bought contract
    — the badge titles name where those were handed over. run_purchase
    stores no location, so it is read back by esi_id: buy_transaction's
    location_id, or the contract's start_location_id on the row
    _bought_contracts loaded (contract review A12)."""
    tx_ids = sorted({
        int(_row_value(line, "esi_id"))
        for line in lines
        if _row_value(line, "esi_kind") == store.ESI_KIND_TRANSACTION
        and line["venue"] == store.BUY_VENUE_OTHER
    })
    where: dict[tuple, int | None] = {}
    if tx_ids:
        marks = ", ".join("?" * len(tx_ids))
        for r in conn.execute(
            "SELECT transaction_id, location_id FROM buy_transaction "
            f"WHERE transaction_id IN ({marks})",
            tx_ids,
        ):
            where[(store.ESI_KIND_TRANSACTION, r["transaction_id"])] = r["location_id"]
    for contract_id, contract in contracts.items():
        where[(store.ESI_KIND_CONTRACT, contract_id)] = _row_value(
            contract, "start_location_id"
        )
    names = _location_names(conn, ref, where.values())
    return {
        key: names[int(location_id)]
        for key, location_id in where.items()
        if location_id is not None
    }


def _line_sources(lines, contracts, structure_label, where=None,
                  type_name=None) -> list[dict]:
    """The sources of one row's Purchased cell (R8): Jita / the structure
    market / `elsewhere` for wallet buys, `contract` for an accepted item
    exchange — with the contract's title (or id), its k and where it was
    handed over — and `via compressed` for the units the unplanned
    compressed ores refine into. One entry per distinct source, units
    summed.

    Revision 8 (user ruling R1 2026-09-29: "for the purchased column,
    remove the tags"): the cell renders no badge any more — each entry is
    one clause of the cell's title (units, label, title). The entries,
    and the revision 4/5 rules below, are unchanged.

    Revision 4 (user ruling 2026-09-28):
    - a line carrying via_type_id is tested FIRST — the matcher copies the
      ore purchase's esi_kind onto it, so a converted contract item would
      otherwise fold into that contract's badge (contract review A12). Its
      title states the units and the landed ISK from that ore, summed
      from the lines themselves: they are stored landed, so the refining
      tax is inside and not separable (A13);
    - venue 'other' is its own `elsewhere` badge, titled with where the
      purchases were made (`where`: _line_locations) — before revision 4
      it folded into Jita and claimed the hub rate.

    Revision 5 (user ruling 2026-09-28: the tables were stretched): every
    via line folds into ONE `via compressed` badge, however many ores fed
    it; its title names each ore with its units and landed ISK. The venue
    badges (Jita / the structure market / elsewhere / contract) keep one
    each.

    `type_name` names the ore (the tab's _type_name over its ref)."""
    where = where or {}
    out: dict[tuple, dict] = {}
    for line in lines:
        kind = _row_value(line, "esi_kind")
        esi_id = _row_value(line, "esi_id")
        units = int(line["quantity"])
        via = _row_value(line, "via_type_id")
        if via is not None:
            entry = out.setdefault(("via",), {
                "label": "via compressed", "tone": "accent", "units": 0,
                "title": "", "_ores": {},
            })
            ore = entry["_ores"].get(int(via))
            if ore is None:
                ore = entry["_ores"][int(via)] = {
                    "name": (
                        type_name(int(via)) if type_name else f"type {via}"
                    ),
                    "units": 0, "isk": 0.0, "records": set(),
                }
            entry["units"] += units
            ore["units"] += units
            ore["isk"] += units * float(line["unit_price"])
            ore["records"].add((kind, esi_id))
            continue
        venue = line["venue"]
        if kind == store.ESI_KIND_CONTRACT:
            key = ("contract", esi_id)
            if key not in out:
                contract = contracts.get(esi_id)
                k = _row_value(line, "contract_k")
                if venue == store.BUY_VENUE_STRUCTURE:
                    handed = (
                        f"handed over at the {structure_label} structure "
                        "market — landed at the structure rate"
                    )
                elif venue == store.BUY_VENUE_OTHER:
                    handed = (
                        "handed over in "
                        + where.get((kind, esi_id), "an unknown location")
                        + ", at neither Jita 4-4 nor the structure market — "
                        "landed at the default inbound rate"
                    )
                else:
                    handed = "handed over at Jita 4-4 — landed at the hub rate"
                out[key] = {
                    "label": "contract",
                    "tone": "accent",
                    "units": 0,
                    "title": (
                        f"item exchange {_contract_label(contract, esi_id)}"
                        + (
                            f", k = {k:.4f} — its price spread over the items "
                            "received at their Jita reference prices"
                            if k is not None else ""
                        )
                        + f"; {handed}"
                    ),
                }
            out[key]["units"] += units
            continue
        if venue == store.BUY_VENUE_STRUCTURE:
            key, label = ("venue", venue), structure_label
            title = (
                f"wallet buys at the {structure_label} structure market — "
                "landed at the structure rate"
            )
        elif venue == store.BUY_VENUE_DELIVERED:
            key, label = ("venue", venue), "delivered"
            title = "bought delivered — the price is already landed"
        elif venue == store.BUY_VENUE_OTHER:
            key, label = ("venue", venue), "elsewhere"
            title = ""        # set below, once every location is known
        else:
            key, label = ("venue", store.BUY_VENUE_HUB), "Jita"
            title = "wallet buys at Jita 4-4 — landed at the hub rate"
        entry = out.setdefault(key, {
            "label": label, "tone": "", "units": 0,
            "title": (
                "recorded by hand in a development build, before purchases "
                "were read from ESI" if kind is None else title
            ),
            "_where": set(),
        })
        entry["units"] += units
        if venue == store.BUY_VENUE_OTHER:
            entry["_where"].add(where.get((kind, esi_id), "an unknown location"))
    for entry in out.values():
        if "_ores" in entry:
            parts = []
            for ore in sorted(entry["_ores"].values(),
                              key=lambda o: o["name"]):
                n = len(ore["records"])
                parts.append(
                    f"{ore['units']:,} units refined out of {ore['name']} "
                    + (f"from {n} purchases " if n > 1 else "")
                    + f"— {ore['isk']:,.0f} ISK landed"
                )
            entry["title"] = (
                "; ".join(parts)
                + ". Landed is what the ore cost for the whole batches "
                "refined, its inbound freight and the refining tax, spread "
                "over what it yields by value at this run's plan prices. The "
                "plan did not pick "
                + ("this ore" if len(parts) == 1 else "these ores")
                + ", so the purchase counts as what it refines into"
            )
        elif entry.get("_where") and not entry["title"]:
            entry["title"] = (
                "wallet buys in " + ", ".join(sorted(entry["_where"]))
                + " — at neither Jita 4-4 nor the structure market, so "
                "landed at the default inbound rate (Settings)"
            )
    return [
        {k: v for k, v in entry.items() if not k.startswith("_")}
        for entry in out.values()
    ]


def _venue_label(venue, structure_label) -> str:
    return (
        structure_label if venue == store.BUY_VENUE_STRUCTURE
        else "delivered" if venue == store.BUY_VENUE_DELIVERED
        else "elsewhere" if venue == store.BUY_VENUE_OTHER
        else "Jita"
    )


# Why a listed purchase writes no line, keyed by buying's record status:
# (badge tone, tooltip). Internal transfers and a switched-off owner are
# bookkeeping, not trouble — neutral; the rest want the user's eye.
_RECORD_STATUS_NOTE = {
    "internal": (
        "", "a transfer from one of your own characters or corporations — "
        "not a purchase, so it writes no line: the units were costed where "
        "they were first bought",
    ),
    "buys_off": (
        "", "this owner's Count buys is off (ESI tab) — stored, not counted",
    ),
    "swap": (
        "warn", "items went both ways, or it cost nothing — not a purchase, "
        "not costed",
    ),
    "no_price": (
        "warn", "none of the items received has a Jita sell or CCP adjusted "
        "price on record, so its price cannot be spread over them — not "
        "costed; the next ESI update tries again",
    ),
    "no_items": (
        "warn", "its item list has not been read from ESI yet — the next "
        "update reads it",
    ),
    "pending": (
        "warn", "not priced yet — the next ESI update prices it",
    ),
}


def _refined_notes(record, ores, ref, in_plan=frozenset()) -> list[dict]:
    """The Purchases annotation of one record's refined ores (revision 4,
    user ruling 2026-09-28; contract review A13): per ore, the units
    refined of those received, what they refined into and the landed ISK,
    all summed from the run's STORED via lines (buying.RefinedOre) — never
    recomputed, which would drift from an executed run's frozen lines.
    The refining tax is inside the landed figure and not stored apart, so
    it is not stated on its own. A remainder short of one reprocessing
    batch stayed an ore line: outside the plan.

    `outside` names the outputs of a type the run does not buy (`in_plan`,
    the Buy tab's own test): the matcher writes them too (contract review
    A7), and the strip counts them outside the plan, so the annotation
    says so rather than reading as if every raw fed the plan (review
    2026-09-28)."""
    notes = []
    for ore in ores:
        received = record.received_units(ore.ore_type_id)
        notes.append({
            "ore": _type_name(ref, ore.ore_type_id),
            "refined": max(0, received - ore.remainder),
            "received": received,
            "outputs": ", ".join(
                f"{units:,} {_type_name(ref, type_id)}"
                for type_id, units in ore.outputs
            ),
            "outside": ", ".join(
                f"{units:,} {_type_name(ref, type_id)}"
                for type_id, units in ore.outputs
                if type_id not in in_plan
            ),
            "landed_isk": float(ore.landed_isk),
            "remainder": int(ore.remainder),
        })
    return notes


def _records_from_esi(records, names, ref, in_plan, structure_label,
                      refined=None, locations=None) -> list[dict]:
    """The Purchases section (R8) from buying.run_purchase_records: every
    wallet buy and bought contract dated inside this run's buying window —
    costed or not, each non-costed one with its reason (C9) — newest
    first. `in_plan` is the set of types whose lines costing uses; a costed
    item outside it is marked (R3/R7: it is stock, recorded all the
    same).

    Revision 4 (user ruling 2026-09-28): `refined` is
    buying.refined_ores for the run — an unplanned compressed ore the
    matcher refined is not itself outside the plan (its refined units are
    the raws' lines now; contract review A12), and the record carries the
    "→ refined into …" annotation (_refined_notes), which names the raws
    the run does not buy — those ARE outside the plan, as the strip counts
    them (review 2026-09-28) — and any remainder that stayed outside. `locations` ({location_id: name}, _location_names) names
    where a purchase made at neither market was handed over."""
    refined = refined or {}
    locations = locations or {}
    out = []
    for r in records:
        costed = bool(r.costed)
        ores = refined.get((r.kind, r.esi_id), ()) if costed else ()
        ore_ids = {o.ore_type_id for o in ores}
        if r.kind == store.ESI_KIND_CONTRACT:
            items = [
                {
                    "name": _type_name(ref, i.type_id),
                    "qty": int(i.quantity),
                    "unit_price": i.unit_price,
                    "outside": (
                        costed and i.received and i.type_id not in in_plan
                        and i.type_id not in ore_ids
                    ),
                    "refined": bool(i.received and i.type_id in ore_ids),
                    "given": not i.received,
                    "bpc": bool(i.blueprint_copy),
                }
                for i in r.items
            ]
            label = f"“{r.title}”" if r.title else f"#{r.esi_id}"
        else:
            items = [{
                "name": _type_name(ref, r.type_id),
                "qty": int(r.quantity or 0),
                "unit_price": r.unit_price,
                "outside": (
                    costed and r.type_id not in in_plan
                    and r.type_id not in ore_ids
                ),
                "refined": r.type_id in ore_ids,
                "given": False,
                "bpc": False,
            }]
            label = None
        tone, note = _RECORD_STATUS_NOTE.get(r.status, ("warn", r.status_label))
        location_id = getattr(r, "location_id", None)
        out.append({
            "kind": r.kind,
            "esi_id": r.esi_id,
            "date": r.date or "",
            "owner": names.get((r.owner_kind, r.owner_id), str(r.owner_id)),
            "owner_kind": r.owner_kind,
            "venue": r.venue,
            "venue_label": _venue_label(r.venue, structure_label),
            "location": (
                locations.get(int(location_id), f"location {location_id}")
                if location_id is not None else None
            ),
            "label": label,
            "k": r.k,
            "price": float(r.isk or 0.0),
            "items": items,
            "refined": _refined_notes(r, ores, ref, in_plan),
            "landed_in_price": False,
            "unpriced_items": int(r.unpriced_items or 0) if costed else 0,
            "costed": costed,
            "status_label": None if costed else r.status_label,
            "status_tone": tone,
            "status_note": note,
        })
    return sorted(out, key=lambda rec: rec["date"], reverse=True)


def _records_from_lines(purchases, names, ref, in_plan, structure_label) -> list[dict]:
    """The Purchases section rebuilt from the run's own derived lines —
    the fallback when the matcher's reader fails. Costed records
    only (a non-costed purchase writes no line); a line recorded by hand
    before revision 3 is listed on its own.

    Revision 4 (contract review A12): the raws an unplanned compressed ore
    refined into (via_type_id set) are listed under their ore's record,
    labelled as refined from it — the ore line itself is gone for the
    batches refined, and their landed unit price (freight and refining
    tax inside) is what the lines hold. The record's venue is read from
    its own purchase lines, never from a via line's 'delivered'."""
    records: dict[tuple, dict] = {}
    for lines in purchases.values():
        for line in lines:
            kind = _row_value(line, "esi_kind")
            esi_id = _row_value(line, "esi_id")
            via = _row_value(line, "via_type_id")
            key = (kind, esi_id) if kind is not None else ("hand", line["purchase_id"])
            rec = records.get(key)
            if rec is None:
                owner_kind = _row_value(line, "owner_kind")
                owner_id = _row_value(line, "owner_id")
                rec = records[key] = {
                    "kind": kind or "hand",
                    "esi_id": esi_id,
                    "date": _row_value(line, "date") or "",
                    "owner": (
                        names.get((owner_kind, owner_id), str(owner_id))
                        if owner_id is not None else None
                    ),
                    "owner_kind": owner_kind,
                    "venue": None,
                    "venue_label": None,
                    "location": None,
                    "label": (
                        f"#{esi_id}" if kind == store.ESI_KIND_CONTRACT else None
                    ),
                    "k": _row_value(line, "contract_k"),
                    "price": 0.0,
                    "items": [],
                    "refined": [],
                    "landed_in_price": False,
                    "unpriced_items": 0,
                    "costed": True,
                    "status_label": None,
                    "status_tone": "",
                    "status_note": None,
                }
            if via is None and rec["venue"] is None:
                rec["venue"] = line["venue"]
                rec["venue_label"] = _venue_label(line["venue"], structure_label)
            units = int(line["quantity"])
            rec["items"].append({
                "name": _type_name(ref, line["type_id"]),
                "qty": units,
                "unit_price": float(line["unit_price"]),
                "outside": line["type_id"] not in in_plan,
                "via": _type_name(ref, via) if via is not None else None,
                "refined": False,
                "given": False,
                "bpc": False,
            })
            # For a contract, Σ k × p_i × q_i is the price paid (R7). A
            # refined raw holds only its LANDED price (the ore's price,
            # freight and refining tax spread by value) — the ore's order
            # price for the refined units is stored nowhere — so it adds
            # that, and the Price cell's title says so rather than "before
            # freight" (review 2026-09-28).
            rec["price"] += units * float(line["unit_price"])
            if via is not None:
                rec["landed_in_price"] = True
    return sorted(records.values(), key=lambda rec: rec["date"], reverse=True)


_DECIDED_ACTIONS = ("build", "buy", "both")


# -- special orders (schema 16, user rulings 2026-12-17) ---------------------

_ORDER_ROLE_WORDS = {
    "hull": "the hull job — {qty} unit{s}, {jobs} job{js}",
    "build": "{qty} built for it — {jobs} job{js}, used in index {need}",
    "own": "{qty} it had built in an earlier run, used now",
    "spare": "{qty} taken from stock no standard line needs",
    "stock": "{qty} taken from working stock — the date forces it; the pipelines' jobs that run short wait and the stock is rebuilt",
    "buy": "{qty} bought for it",
    # (user ruling 2026-12-20: what the date forces is on the Special
    # Orders tab's build-ahead list, not on the run's Buy list)
    "ready": "{qty} to have ready for it — on the Special Orders tab's list "
             "(buy {them} or build {them} ahead), not on this run's Buy list",
    # (second check 2026-12-20: of a date-forced share, the units a job
    # started this cycle is already bringing — off that list)
    "building": "{qty} in build for it — a job started since this index was "
                "first planned is bringing {them}, so {they} off the Special "
                "Orders tab's list",
    # (third check 2026-12-20: ... the units bought from that list and
    # landed — the tag went on sending the user to buy them — and, on a
    # run that is no longer open, the record of the whole share)
    "landed": "{qty} bought for it from the To have ready list (landed)",
    # (fourth check 2026-12-20: an order saved or ↻ Recalculate since
    # the run was planned — the share is no longer what the schedule
    # asks, and nothing of it can be read off the list)
    "stale": "{qty} it was to have ready when this run was last planned — "
             "the orders' schedule has been worked out again since: "
             "▶ Update stock",
    "counted": "{qty} it had to have ready — from the Special Orders tab's "
               "list for that index, not from this run's Buy list",
    "raw": "{qty} of this purchase",
    "held": "{qty} of the spare stock kept for it until index {need}",
}


def _order_role_words(role: str, qty, jobs, need_run, started=0, forced=False,
                      split=None) -> str:
    """What a line does on a row, in words. A date-forced share ('buy',
    `forced`) is on the build-ahead list, not the Buy list — and `split`
    says where its units stand on the OPEN run: (in build, still to have
    ready) of the units not yet inside the line's hull jobs; the rest
    was bought from the list and has landed. None on a run that is no
    longer open: the share is a record of what its plan counted on.
    "stale": the schedule has been worked out again since the run was
    planned and no longer carries this share."""
    def said(key: str, units: int) -> str:
        return _ORDER_ROLE_WORDS[key].format(
            qty=f"{units:,}", them="them" if units != 1 else "it",
            they="they are" if units != 1 else "it is",
        )

    if role == "buy" and forced:
        live = max(0, int(qty) - int(started or 0))
        if split is None:
            words = said("counted", int(qty))
        elif split == "stale":
            words = said("stale", int(qty))
        else:
            building = max(0, min(int(split[0] or 0), live))
            ready = max(0, min(int(split[1] or 0), live - building))
            parts = [
                said(key, units)
                for key, units in (
                    ("building", building), ("ready", ready),
                    ("landed", live - building - ready),
                )
                if units > 0
            ]
            # (everything inside the hull jobs already: the share itself)
            words = "; ".join(parts) or said("landed", int(qty))
    else:
        words = _ORDER_ROLE_WORDS.get(role, role).format(
            qty=f"{int(qty):,}", s="" if qty == 1 else "s",
            jobs=jobs, js="" if jobs == 1 else "s", need=need_run,
        )
    # Hull jobs of the line already in build this cycle (second check
    # 2026-12-19: the tag went on saying "bought for it" and "the hull
    # job — 40 units" for hulls ESI shows installed).
    started = int(started or 0)
    if started > 0 and role == "hull":
        words += (
            " — all already in build" if started >= int(qty)
            else f" — {started:,} already in build"
        )
    elif started > 0:
        words += (
            " (all inside its hull jobs already in build)" if started >= int(qty)
            else f" ({started:,} inside its hull jobs already in build)"
        )
    return words


def _order_tags(conn, index_run_id: int) -> dict[int, list[dict]]:
    """{type_id: [{order, tag, line_id, words, jobs, buys, draws: bool}]}
    — the special orders with a share of each of a run's plan rows, one
    entry per order line, for the tag on the Industry Jobs, Buy and
    Stockpile rows. `tag` is the badge's text — the order's nickname, or
    its name where it has none (user ruling 2026-12-17) — `order` the
    full name for the tooltip, and `words` what the line does on that
    row."""
    tags: dict[int, dict[int, dict]] = {}
    # Where the units of a date-forced share stand, on the OPEN run: the
    # build-ahead list as last stored says what is still to have ready
    # (its `short`, line by line) and what a job started this cycle is
    # already bringing (its `in_build`, handed to the lines in priority
    # order, as the list nets them); the rest of the share was bought
    # from the list and has landed. Second and third check 2026-12-20:
    # the tag went on sending the user to the list for units in build,
    # and for units already bought. A run that is no longer open — or a
    # list stored for another index — says nothing of where they stand:
    # its shares are a record.
    run = conn.execute(
        "SELECT r.run_number, r.status, "
        "(SELECT MAX(index_run_id) FROM index_run) AS newest "
        "FROM index_run r WHERE r.index_run_id = ?",
        (index_run_id,),
    ).fetchone()
    live = (
        run is not None and run["status"] != "complete"
        and run["newest"] == index_run_id
    )
    split: dict[tuple, object] = {}
    stored = store.order_prebuild(conn) if live else None
    if stored is not None and stored.get("run_number") != run["run_number"]:
        live = False  # (a list for another index says nothing of this run)
    if live:
        # (no list at all: nothing is short and nothing in build — the
        # shares' units have all landed)
        stored = stored or {}
        building = {
            int(row["type_id"]): int(row["qty"]) for row in stored.get("in_build") or ()
        }
        ready = {
            (int(line_id), int(row["type_id"]), int(row["need_run"])): int(units)
            for row in stored.get("short") or ()
            for line_id, units in (row.get("lines") or {}).items()
        }
        # What the orders' schedule asks of this run NOW (the forward
        # ledger): a share it no longer carries was planned before an
        # order save or a ↻ Recalculate, and the stored list — worked
        # out with the newer schedule — says nothing about it.
        asked = {
            (row["line_id"], row["type_id"], row["need_run"], int(row["qty"]))
            for row in store.order_commitments(conn)
            if row["role"] == "buy" and row["run_number"] == run["run_number"]
        }
        for row in conn.execute(
            "SELECT a.line_id, a.need_run, a.qty, a.started_qty, i.type_id "
            "FROM index_run_item_order a "
            "JOIN index_run_item i USING (index_run_item_id) "
            "JOIN special_order_line l ON l.line_id = a.line_id "
            "WHERE i.index_run_id = ? AND a.role = 'buy' AND a.forced = 1 "
            "ORDER BY l.target_run_number, l.order_id, a.line_id",
            (index_run_id,),
        ):
            key = (row["line_id"], row["type_id"], row["need_run"])
            if (*key, int(row["qty"])) not in asked:
                split[key] = "stale"
                continue
            units = int(row["qty"]) - int(row["started_qty"] or 0)
            coming = max(0, min(units, building.get(row["type_id"], 0)))
            if coming:
                building[row["type_id"]] -= coming
            split[key] = (coming, max(0, min(units - coming, ready.get(key, 0))))
    for row in conn.execute(
        "SELECT a.line_id, a.role, a.need_run, a.qty, a.jobs, a.started_qty, "
        "a.forced, "
        f"i.type_id, o.name AS order_name, {store.ORDER_TAG_SQL} AS order_tag "
        "FROM index_run_item_order a "
        "JOIN index_run_item i USING (index_run_item_id) "
        "JOIN special_order_line l ON l.line_id = a.line_id "
        "JOIN special_order o ON o.order_id = l.order_id "
        "WHERE i.index_run_id = ? ORDER BY o.order_id, a.line_id, a.role",
        (index_run_id,),
    ):
        tag = tags.setdefault(row["type_id"], {}).setdefault(
            row["line_id"],
            {"order": row["order_name"], "tag": row["order_tag"],
             "line_id": row["line_id"],
             "words": [], "jobs": False, "buys": False, "draws": False},
        )
        tag["words"].append(
            _order_role_words(
                row["role"], row["qty"], row["jobs"], row["need_run"],
                row["started_qty"], bool(row["forced"]),
                split.get((row["line_id"], row["type_id"], row["need_run"]), (0, 0))
                if live else None,
            )
        )
        tag["jobs"] = tag["jobs"] or row["role"] in ("hull", "build")
        tag["buys"] = tag["buys"] or row["role"] in ("buy", "raw", "stock")
        # (a job of the line DRAWS the row's item in this run — the
        # deficit dialog names whose draw a final builds beyond its wave)
        tag["draws"] = tag["draws"] or row["role"] in ("own", "spare", "stock", "buy")
    return {
        type_id: [
            {**tag, "words": "; ".join(tag["words"])} for tag in by_line.values()
        ]
        for type_id, by_line in tags.items()
    }


def _order_line_view(conn, ref, settings_, line, run_number, started, shares,
                     ledger, runs, today, quote, invention) -> dict:
    """One order line as the Special Orders tab shows it. Every blueprint
    figure on it is the line's own (user ruling 2026-12-18): nothing is
    read from a pipeline that makes the same hull."""
    type_id = line["type_id"]
    info = ref.type_info(type_id)
    quantity = int(line["quantity"])
    done = min(quantity, started.get(line["line_id"], 0))
    is_open = line["order_status"] == "open"
    cost = costing.order_line_cost(conn, ref, settings_, line, today)
    sale = line["sale_price_isk"] if line["sale_price_isk"] is not None else quote
    profit = sale - cost.total if sale is not None else None
    mode = engine.order_blueprint_mode(ref, line)
    choice = engine.order_invention_choice(conn, ref, line)
    # (a hull the game data no longer builds keeps its row: 0 / 0)
    me, te = engine.order_me_te(conn, ref, line)

    # The stages, run by run: what each planned run recorded, then the
    # forward ledger for the runs still ahead.
    by_run: dict[int, dict] = {}

    def stage(row, state) -> None:
        entry = by_run.setdefault(
            row["run_number"],
            {"run": row["run_number"], "state": state, "roles": {}, "jobs": {}},
        )
        role = entry["roles"].setdefault(row["role"], [])
        role.append((ref.type_info(row["type_id"]).name, int(row["qty"])))
        if row["role"] in ("hull", "build") and row["jobs"]:
            activity = (
                ref.blueprint_for_product(row["type_id"]).activity_id
                if ref.blueprint_for_product(row["type_id"]) else None
            )
            entry["jobs"][activity] = entry["jobs"].get(activity, 0) + int(row["jobs"])

    for row in shares:
        if row["role"] == "held":
            continue  # a claim kept for a later index: listed there
        run = runs.get(row["run_number"])
        if run is not None:
            stage(row, "executed" if row["run_status"] == "complete" else "open")
    # A run the ledger dates stages in but whose plan holds none of the
    # line's yet: a run still ahead, or the open run before its next
    # ▶ Update stock ("pending" — saving an order never re-plans a run).
    planned_runs = set(by_run)
    for row in ledger:
        if row["run_number"] not in planned_runs:
            run = runs.get(row["run_number"])
            stage(
                row,
                "pending" if run is not None and run["status"] != "complete"
                else "ahead",
            )
    stages = [by_run[number] for number in sorted(by_run)]
    for entry in stages:
        entry["mfg_jobs"] = entry["jobs"].get(config.ACTIVITY_MANUFACTURING, 0)
        entry["reaction_jobs"] = entry["jobs"].get(config.ACTIVITY_REACTION, 0)

    warnings = [
        tuple(w) for w in json.loads(line["warnings"] or "[]")
    ] if is_open and done < quantity else []
    if cost.bpc_missing:
        warnings.append(
            ("bpc", "no BPC cost entered — the profit excludes the blueprint copy")
        )
    if cost.invention_unresolved:
        warnings.append(
            ("bpc", "this hull has more than one invention source — pick one; "
                    "until then the profit excludes the blueprint")
        )
    if cost.missing_prices:
        warnings.append(
            ("prices", f"{cost.missing_prices} cost line"
                       f"{'s have' if cost.missing_prices != 1 else ' has'} no price "
                       "on record (counted as 0) — refresh prices")
        )
    if cost.thin:
        names = sorted(ref.type_info(type_id).name for type_id in cost.thin)
        shown = ", ".join(names[:4]) + (
            f" and {len(names) - 4} more" if len(names) > 4 else ""
        )
        warnings.append(
            # (no unit count: the shortfall is the whole plan's — the
            # orders' units and the pipelines' — and read as this
            # line's own; third check 2026-12-19)
            ("depth", f"the order books hold fewer units than the plans "
                      f"have to buy of {shown} (the orders' units and the "
                      "pipelines' own) — the units past the books are "
                      "priced at the last order on them, so this cost is "
                      "a floor")
        )
    demand = invention.get(line["line_id"])
    if demand is not None and demand["too_close"]:
        warnings.append(
            ("invention", f"needs {demand['copies']} invented cop"
                          f"{'ies' if demand['copies'] != 1 else 'y'} by index "
                          f"{demand['needed_by']} and none is on hand — too close "
                          "to invent in time")
        )

    scheduled = line["scheduled_run_number"]
    first = stages[0]["run"] if stages else None
    # Hull jobs of the line ESI shows installed in the cycle still open:
    # what the open run's record marks as in build (executed runs' are
    # in `started`).
    in_build = sum(
        int(row["started_qty"] or 0) for row in shares
        if row["role"] == "hull" and row["run_status"] != "complete"
    )
    if line["order_status"] != "open":
        status = (line["order_status"], "good" if line["order_status"] == "delivered" else "")
    elif done >= quantity:
        status = ("hull jobs started", "good")
    elif line["scheduled_at"] is None:
        status = ("not scheduled", "warn")
    elif scheduled is not None and scheduled <= run_number and in_build >= quantity - done:
        status = ("hull jobs in build", "good")
    elif scheduled is not None and scheduled <= run_number and in_build:
        status = (f"{in_build} of {quantity - done} in build", "accent")
    elif scheduled is not None and scheduled <= run_number:
        status = ("hull due this index", "accent")
    elif any(e["run"] <= run_number for e in stages):
        status = ("in production", "accent")
    else:
        status = ("scheduled", "")
    return {
        "line": line,
        "name": info.name,
        "quantity": quantity,
        "started": done,
        "in_build": in_build,
        "outstanding": quantity - done,
        "is_open": is_open,
        "status": status,
        "first_run": first,
        "stages": stages,
        "warnings": warnings,
        "cost": cost,
        "sale": sale,
        "sale_is_quote": line["sale_price_isk"] is None,
        "quote": quote,
        "profit": profit,
        "margin_pct": (
            profit / cost.total * 100 if profit is not None and cost.total else None
        ),
        "line_cost": cost.total * quantity,
        "line_sale": sale * quantity if sale is not None else None,
        "line_profit": profit * quantity if profit is not None else None,
        "mode": mode,
        "mode_auto": not line["blueprint_mode"],
        "bpc_runs": engine.order_bpc_runs(conn, ref, line),
        "invention": demand,
        "choice": choice,
        "sources": (
            ref.invention_sources_for_product(type_id) if mode == "invented" else ()
        ),
        "me": me,
        "te": te,
        # The Invention cell, as on the Pipelines page (user ruling
        # 2026-12-17): None for a hull with no invention source.
        "inv": _order_invention_cell(ref, line, mode, choice),
        "invented": mode == "invented",
        # 'excl. BPC' on the row only where no warning badge beside it
        # already says the blueprint cost is missing.
        "flag_excl": cost.excludes_blueprint
        and not any(code == "bpc" for code, _text in warnings),
    }


def _order_invention_cell(ref, line, mode, choice) -> dict | None:
    """What a hull line's Invention cell shows — the Pipelines page's
    two selects: the decryptor ('off', 'none' = no decryptor, or a
    decryptor's type id) and, for a hull with more than one source, the
    relic or blueprint it is invented from. The shown source is the
    stored choice, else the first (highest-chance) one, so a plain
    decryptor change always posts a source that resolves."""
    sources = ref.invention_sources_for_product(line["type_id"])
    if not sources:
        return None
    shown = (
        choice[0] if choice is not None
        else ref.invention_source_for_product(
            line["type_id"], line["invention_source_blueprint_id"]
        )
    ) or sources[0]
    return {
        "sources": (
            [
                {
                    "value": str(s.t1_blueprint_id),
                    "label": ref.type_info(s.t1_blueprint_id).name,
                }
                for s in sources
            ]
            if len(sources) > 1 else []
        ),
        "current_source": str(shown.t1_blueprint_id),
        "current": (
            "off" if mode != "invented"
            else (str(line["decryptor_type_id"]) if line["decryptor_type_id"] else "none")
        ),
        "t1_name": ref.type_info(shown.t1_blueprint_id).name,
    }


_PREBUILD_BUY_WORDS = {
    "raw": "raw material",
    "market": "cheaper to buy than to build",
    "bought": "never built by the plan",
}


def _margin_pct(profit, cost) -> float | None:
    """Profit ÷ cost, percent — the margin every profit view of the app
    shows (costing / ledger `margin_pct`); None where there is no cost."""
    return profit / cost * 100 if cost else None


def _build_saving_pct(buy, build) -> float | None:
    """How much less building costs than buying, as a percent of the BUY
    cost: (buy − build) ÷ buy. Negative where building costs more; None
    where either figure is missing or nothing is bought."""
    if buy is None or build is None or buy <= 0:
        return None
    return (buy - build) / buy * 100


def _target_options_view(order) -> list[dict]:
    """An open order's target what-if as its section shows it: the rows
    engine._order_target_options stored, the order's own index marked,
    and each row's change over ALL open orders against it. Empty for a
    closed order and where no schedule has been worked out for it."""
    raw = _row_value(order, "target_options")
    if order["status"] != "open" or not raw:
        return []
    try:
        rows = json.loads(raw)
    except ValueError:
        return []
    if not rows:
        return []
    # (an order whose target has passed is scheduled in the run being
    # planned — the first row)
    target = max(int(order["target_run_number"] or 0), int(rows[0]["target"]))
    now = next((row for row in rows if row["target"] == target), None)
    return [
        {
            **row,
            "current": row is now,
            "change": row["all"] - now["all"] if now is not None else None,
        }
        for row in rows
    ]


def _order_in_build_view(conn, ref) -> list[dict]:
    """What the stored build-ahead list left out because a job started
    this cycle is already bringing it (engine._order_prebuild's
    `in_build`): [{name, qty}] — named under the list, so an item that
    leaves it while it is being built ahead is not a riddle."""
    plan = store.order_prebuild(conn)
    if plan is None:
        return []
    return sorted(
        (
            {"name": ref.type_info(row["type_id"]).name, "qty": row["qty"]}
            for row in plan.get("in_build") or ()
        ),
        key=lambda row: row["name"],
    )


def _order_prebuild_view(conn, ref, lines) -> dict | None:
    """The build-ahead list as the Special Orders page shows it — read
    from what the last schedule stored (engine._order_prebuild), nothing
    computed here but names and each item's split by ORDER. `lines`:
    {line_id: special_order_line row}. None where the open orders are
    short of nothing (a list kept only for what is in build —
    _order_in_build_view — is short of nothing)."""
    plan = store.order_prebuild(conn)
    if plan is None or not plan.get("short"):
        return None

    def name(type_id: int) -> str:
        return ref.type_info(type_id).name

    short = []
    for row in plan["short"]:
        by_order: dict[str, int] = {}
        for line_id, qty in row["lines"].items():
            line = lines.get(int(line_id))
            tag = line["order_tag"] if line is not None else "a closed order"
            by_order[tag] = by_order.get(tag, 0) + qty
        buy, build = row["buy_isk"], row["build_isk"]
        short.append(
            {
                **row,
                "name": name(row["type_id"]),
                "orders": sorted(by_order.items(), key=lambda kv: (-kv[1], kv[0])),
                "saving": buy - build if buy is not None and build is not None else None,
                "saving_pct": _build_saving_pct(buy, build),
            }
        )
    short.sort(key=lambda r: (r["need_run"], -(r["buy_isk"] or 0.0), r["name"]))
    jobs = [
        {
            **job,
            "name": name(job["type_id"]),
            "activity": (
                "reaction" if job["activity_id"] == config.ACTIVITY_REACTION
                else "manufacturing"
            ),
            "short": job["type_id"] in {row["type_id"] for row in plan["short"]},
        }
        for job in plan["jobs"]
    ]
    buys = sorted(
        (
            {**buy, "name": name(buy["type_id"]), "why": _PREBUILD_BUY_WORDS[buy["kind"]]}
            for buy in plan["buys"]
        ),
        key=lambda b: (-(b["isk"] or 0.0), b["name"]),
    )
    return {
        "run_number": plan["run_number"],
        "need_runs": sorted({row["need_run"] for row in short}),
        "computed_at": plan["computed_at"],
        "short": short,
        # User ruling 2026-12-20: these items are on no run's Buy list —
        # one paste block of the ones the market sells, for buying them
        # rather than building them ahead.
        "short_multibuy": "\n".join(
            f"{row['name']} {row['qty']}" for row in short if row["buy_isk"] is not None
        ),
        "short_buyable": sum(1 for row in short if row["buy_isk"] is not None),
        "jobs": jobs,
        "buys": buys,
        "steps": plan["steps"],
        "hours": plan["hours"],
        # Job time summed over every job: the slot time the builds take,
        # however many slots it is spread over.
        "slot_hours": sum(job["runs"] * job["hours_per_run"] for job in plan["jobs"]),
        "job_count": sum(job["jobs"] for job in plan["jobs"]),
        "buy_isk": plan["buy_isk"],
        "build_isk": plan["build_isk"],
        # Over the items that have both figures, so a no-market item (it
        # can only be built) does not read as a saving of nothing.
        "saving_isk": sum(r["saving"] for r in short if r["saving"] is not None),
        "saving_pct": _build_saving_pct(
            sum(r["buy_isk"] for r in short if r["saving"] is not None),
            sum(r["build_isk"] for r in short if r["saving"] is not None),
        ),
        "unpriced": plan["unpriced"],
        "buys_isk": sum(buy["isk"] or 0.0 for buy in buys),
        "buys_unpriced": sum(1 for buy in buys if buy["isk"] is None),
        # ONE paste block: every input is bought before the first step.
        "multibuy": "\n".join(f"{buy['name']} {buy['qty']}" for buy in buys),
    }


def _update_saw_sitting(conn, index_run_id: int) -> bool:
    """Does the newest ESI update show a job started inside the buying
    cycle of `index_run_id` (an executed run)? Then the hangar it read
    is the one the sitting left — at least in part: jobs installed
    after that update are not in it, and nothing here can know."""
    window = next(
        (w for w in buying.buying_windows(conn) if w.index_run_id == index_run_id),
        None,
    )
    state = store.latest_esi_snapshot(conn)
    if window is None or state is None or window.hi is None:
        return False
    for starts in (state.get("job_starts") or {}).values():
        for pair in starts or ():
            try:
                when = costing._when(pair[0])
            except (TypeError, IndexError):
                continue
            if when is not None and window.lo < when <= window.hi:
                return True
    return False


def _schedule_prices(conn, open_run) -> dict | None:
    """The prices the orders' schedule is worked out at while a run is
    open: that run's saved price set (the decisions ▶ Update stock
    keeps) — {'run_number', 'priced_at', 'moved'} — or None where a
    schedule is worked out at today's prices (no run open, or a run
    with no readable set). `moved`: the price cache has been refreshed
    since the set was saved, so the page's ESTIMATES (today's prices)
    and the schedule (the run's) are on two price sets (third check
    2026-12-19: nothing on the page said so)."""
    if open_run is None:
        return None
    saved = store.run_price_set(conn, open_run["index_run_id"])
    if saved is None:
        return None
    # A set engine.with_price_inputs refuses — another format, or a
    # malformed document — is not used either: the schedule is then
    # worked out at today's prices (_at_run_prices), and nothing here
    # may say otherwise.
    try:
        engine.with_price_inputs(
            engine.Snapshot(on_hand={}, in_progress={}, slots_available={}, prices={}),
            saved["payload"],
        )
    except ValueError:
        return None
    settings = store.get_settings(conn)
    _n, latest = market.price_cache_state(
        conn, settings.price_region_id, settings.price_source
    )
    priced = store.utc_text(saved["priced_at"])
    cached = store.utc_text(latest) if latest else None
    return {
        "run_number": open_run["run_number"],
        "priced_at": saved["priced_at"],
        "moved": bool(priced and cached and cached > priced),
    }


def _order_hull_state(conn, ref, lines) -> dict[int, dict]:
    """{order_id: {"gone": [(hull name, units, sure, [other orders])],
    "in_build": [(hull name, units)], "finished": units}} — what the last ESI update shows
    of the hulls the plan sets aside for each OPEN order: the ones
    executed runs started for its lines (ruling E: its ships until it
    is marked delivered). `lines`: {order_id: its special_order_line
    rows}.

    Second check 2026-12-20: handed over and not marked delivered, an
    order goes on reserving its hulls — no job may draw that many of the
    type, another order's line built from that hull waits, and the row
    makes them again — and no page said so. `gone` is the badge on the
    order, `in_build` the question "mark delivered" asks first.

    * `in_build`, line by line, from the jobs of the run that started
      the line's hulls: at most the line's started units, and at most
      what the jobs of ITS run's buying window still have running —
      less that run's stage jobs of the type (the job record, where the
      logged pulls cover the window). Two ORDERS whose hulls started
      in one run are each given all of it (an order's own lines of the
      hull share it); it may be a pipeline's job of the same sitting —
      the question is only asked, never answered for the user. With no
      job record for the run, what is in build of the type at all, once
      the hangar and the other lines' jobs are counted.
    * `gone`, per hull TYPE: of the hulls the open orders have out of
      their jobs, how many the hangar does not hold. It is the least
      that can have left (a pipeline's own finished hulls of the type,
      or another line's stage hulls, stand in for missing ones). WHOSE
      they are cannot be known — the hulls of two orders are the same
      item — so every open order with finished hulls of the type shows
      the shortfall, up to its own number (`units`), with what of it
      must be its own whoever the hangar's hulls belong to (`sure`: its
      finished hulls less ALL the hangar holds of the type) and the
      other orders the rest may belong to. Every count is a FLOOR —
      the badge says "at least" unless every hull the order has out of
      its jobs (`finished`) is surely gone (sixth check 2026-12-20: "S
      to N" and "up to N" read N as the most that can have left).
      Fifth check 2026-12-20: three rules in a row for
      crediting it to one order (oldest first, the latest sitting's
      first, …) each told some order that its hulls had left while they
      stood in the hangar.

    Nothing is read from an ESI update older than the last Mark
    executed: it shows the hangar from before those hulls were started
    (a run marked executed ahead of its ESI update would read every hull
    as gone)."""
    from . import buying

    state = store.latest_esi_snapshot(conn)
    executed = costing._when(
        conn.execute(
            "SELECT MAX(completed_at) AS at FROM index_run WHERE status = 'complete'"
        ).fetchone()["at"]
    )
    seen = costing._when(state["fetched_at"]) if state else None
    if seen is None or (executed is not None and seen <= executed):
        return {}
    hangar = dict(state["on_hand"])
    flying = dict(state["in_progress"])
    # (run, type): what that run's row BUILT of the type as an order
    # line's STAGE — jobs of the sitting, but no line's hulls
    # (engine._order_hull_settlement takes the same figure off).
    staged = store.order_stage_built(conn)
    windows: dict[int, object] = {}
    running: dict[tuple[int, int], int | None] = {}

    def still_running(index_run_id: int, type_id: int) -> int | None:
        """Units of the type the hull jobs started in that run's buying
        window still have in build — None where the job record does not
        cover the window."""
        key = (index_run_id, type_id)
        if key not in running:
            if not windows:
                windows.update(
                    (w.index_run_id, w) for w in buying.buying_windows(conn)
                )
            w = windows.get(index_run_id)
            if w is None or w.hi is None or not store.jobs_covered(conn, w.lo, w.hi):
                running[key] = None
            else:
                running[key] = max(
                    0,
                    sum(
                        int(job["units"])
                        for job in store.jobs_in_window(conn, type_id, w.lo, w.hi)
                        if job["status"] in store.JOB_STATUSES_RUNNING
                    )
                    - staged.get(key, 0),
                )
        return running[key]

    by_line: dict[int, list] = {}
    for entry in engine.order_hull_runs(conn):
        if entry["started"] > 0:
            by_line.setdefault(entry["line_id"], []).append(entry)
    by_priority = sorted(
        (o for o in store.special_orders(conn) if o["status"] == "open"),
        key=lambda o: (o["target_run_number"] or 0, o["order_id"]),
    )
    # One entry per line and run that started hulls of it.
    entries = [
        {
            "order": order["order_id"], "type": line["type_id"],
            "run_id": entry["index_run_id"], "units": int(entry["started"]),
            "building": 0, "record": True,
        }
        for order in by_priority
        for line in lines.get(order["order_id"], [])
        for entry in by_line.get(line["line_id"], ())
    ]
    # In build, where the job record speaks for the line's run: at most
    # what that run's hull jobs of the type still have running. Two
    # ORDERS whose hulls started in ONE run may each be the one in build
    # — the record cannot say — so each is given the benefit: once, over
    # its own lines of the hull (an order may hold two, and each LINE
    # given all of it read finished hulls as still in build).
    totals: dict[int, dict[str, int]] = {}
    running_for: dict[tuple[int, int, int], int] = {}
    counted: set[tuple[int, int]] = set()
    for entry in entries:
        total = totals.setdefault(
            entry["type"], {"done": 0, "running": 0, "unrecorded": 0}
        )
        left = still_running(entry["run_id"], entry["type"])
        if left is None:
            entry["record"] = False
            total["unrecorded"] += entry["units"]
            continue
        left = min(left, max(0, flying.get(entry["type"], 0)))
        if (entry["run_id"], entry["type"]) not in counted:
            # What the record has running of the type, once per run —
            # not the orders' credits, which give each of two orders of
            # one run all of it (sixth check 2026-12-20: netted off what
            # is in build, the credits left a line of a run with NO job
            # record nothing in build, and its hulls in build read as
            # surely gone).
            counted.add((entry["run_id"], entry["type"]))
            total["running"] += left
        key = (entry["order"], entry["run_id"], entry["type"])
        left = running_for.setdefault(key, left)
        entry["building"] = min(entry["units"], left)
        running_for[key] = left - entry["building"]
        total["done"] += entry["units"] - entry["building"]
    # Per hull type: what of the orders' hulls is out of its jobs and
    # not in the hangar. Lines with NO job record for their run: all
    # that is known is what is in build of the type at all — counted
    # after the hangar (hulls standing there are not said to be in
    # build) and after what the record has running in its own runs.
    short: dict[int, int] = {}
    for type_id, total in totals.items():
        held = max(0, hangar.get(type_id, 0))
        total["unrecorded_building"] = min(
            max(0, total["unrecorded"] - max(0, held - total["done"])),
            max(0, flying.get(type_id, 0) - total["running"]),
        )
        short[type_id] = max(
            0,
            total["done"] + total["unrecorded"]
            - total["unrecorded_building"] - held,
        )
    spare_for: dict[tuple[int, int], int] = {}
    for entry in entries:
        if not entry["record"]:
            key = (entry["order"], entry["type"])
            spare = spare_for.setdefault(
                key, totals[entry["type"]]["unrecorded_building"]
            )
            entry["building"] = min(entry["units"], spare)
            spare_for[key] = spare - entry["building"]
    # What each order has out of its jobs, per type.
    done: dict[int, dict[int, int]] = {}
    for entry in entries:
        mine = done.setdefault(entry["order"], {})
        mine[entry["type"]] = (
            mine.get(entry["type"], 0) + entry["units"] - entry["building"]
        )
    names = {order["order_id"]: order["name"] for order in by_priority}
    name = lambda t: ref.type_info(t).name  # noqa: E731
    out: dict[int, dict] = {}
    for order in by_priority:
        in_build: dict[int, int] = {}
        for entry in entries:
            if entry["order"] == order["order_id"] and entry["building"]:
                in_build[entry["type"]] = (
                    in_build.get(entry["type"], 0) + entry["building"]
                )
        gone = []
        for type_id, units in done.get(order["order_id"], {}).items():
            missing = min(units, short.get(type_id, 0))
            if missing <= 0:
                continue
            others = sorted(
                names[other]
                for other, theirs in done.items()
                if other != order["order_id"] and theirs.get(type_id, 0) > 0
            )
            # What of it must be THIS order's: what it would still miss
            # if every hull of the type in the hangar were its own.
            sure = min(missing, max(0, units - max(0, hangar.get(type_id, 0))))
            gone.append(
                (name(type_id), missing, sure, others if sure < missing else [])
            )
        out[order["order_id"]] = {
            "gone": sorted(gone),
            "in_build": sorted((name(t), q) for t, q in in_build.items()),
            # Every hull the order has out of its jobs, whatever its
            # type: a count below it is a floor.
            "finished": sum(done.get(order["order_id"], {}).values()),
        }
    return out


def _order_hull_books(conn) -> dict[int, tuple[int, int, bool]]:
    """{line_id: (taken, plain, shared)} — of the hulls executed runs
    started for each order line (engine.order_hull_runs), the units a
    pipeline's count takes once the order is cancelled (or deleted), the
    units no pipeline's does, and whether the taken ones are shared out.

    A pipeline counts a run's hulls only where it has the hull on its
    books for that run (costing.hull_cost reads its attribution on the
    run's row — the Profit tab's card and the Index Runs list's figure
    are that); a hull no pipeline makes, or one whose pipeline was
    paused or did not exist yet when the run was planned — or has been
    deleted since — is plain hangar stock (second check 2026-12-21:
    asked of the pipeline table, a pipeline added after the run made
    the page promise a count no card shows). Hull jobs started in an
    EARLIER run are plain too (third check): the settlement credits
    them in the run that owed the hull, and only where no pipeline's
    chain held the hull in the run whose window they started in — asked
    of the due run, they read as the hulls of a pipeline that never
    counted them.

    `shared`: another pipeline is attributed on the hull's row as well
    (a second pipeline of the same hull, or one whose chain draws it) —
    hull_cost then gives each pipeline that MAKES the hull its share of
    the row's installs, rounded up, and a pipeline whose chain only
    draws it none: the cards move by a hull more than `taken` (two
    pipelines of the hull) or by far fewer (a chain's share of the row
    is on no card).

    While its order is open a line's early hulls still come off the due
    run's count (costing.hull_cost nets the row's whole order_qty — §11
    Special orders (9)); at the cancel or the delete the pipeline's own
    hulls they had kept off come back, a move none of these counts
    names."""
    counted = {
        (row["index_run_id"], row["type_id"]): int(row["drawers"])
        for row in conn.execute(
            "SELECT i.index_run_id, i.type_id, "
            "  (SELECT COUNT(*) FROM index_run_item_pipeline b "
            "   WHERE b.index_run_item_id = i.index_run_item_id "
            "   AND COALESCE(b.qty_attributable, 0) > 0) AS drawers "
            "FROM index_run_item i "
            "JOIN index_run_item_pipeline a USING (index_run_item_id) "
            "JOIN pipeline p ON p.pipeline_id = a.pipeline_id "
            "  AND p.final_product_type_id = i.type_id "
            "JOIN index_run r ON r.index_run_id = i.index_run_id "
            "WHERE r.status = 'complete' AND COALESCE(a.qty_attributable, 0) > 0"
        )
    }
    hull_of = {
        line["line_id"]: line["type_id"] for line in store.special_order_lines(conn)
    }
    out: dict[int, tuple[int, int, bool]] = {}
    for entry in engine.order_hull_runs(conn):
        line_id, units = entry["line_id"], int(entry["started"])
        if units <= 0 or line_id not in hull_of:
            continue
        early = min(units, int(entry.get("early") or 0))
        taken, plain, shared = out.get(line_id, (0, 0, False))
        plain += early
        key = (entry["index_run_id"], hull_of[line_id])
        if key in counted:
            taken += units - early
            shared = shared or (units > early and counted[key] > 1)
        else:
            plain += units - early
        out[line_id] = (taken, plain, shared)
    return out


def _orders_context(conn, ref, settings_, today, quote_of, invention_rows) -> dict:
    """Everything the Special Orders tab renders: the orders (open ones
    first) with their lines, the forward commitments by index, and
    whether the open run's lists already carry the schedule shown."""
    run_number = engine.planning_run_number(conn)
    started = engine.order_started(conn)
    runs = {
        row["run_number"]: row
        for row in conn.execute(
            "SELECT index_run_id, run_number, status, orders_removed FROM index_run"
        )
    }
    shares: dict[int, list] = {}
    for row in store.order_run_rows(conn):
        shares.setdefault(row["line_id"], []).append(row)
    ledger: dict[int, list] = {}
    for row in store.order_commitments(conn):
        ledger.setdefault(row["line_id"], []).append(row)
    invention = {row["line_id"]: row for row in invention_rows}
    lines: dict[int, list] = {}
    for line in store.special_order_lines(conn):
        lines.setdefault(line["order_id"], []).append(line)

    hull_state = _order_hull_state(conn, ref, lines)
    books = _order_hull_books(conn)

    orders_out = []
    for order in store.special_orders(conn):
        views = [
            _order_line_view(
                conn, ref, settings_, line, run_number, started,
                shares.get(line["line_id"], []), ledger.get(line["line_id"], []),
                runs, today, quote_of(line["type_id"]), invention,
            )
            for line in lines.get(order["order_id"], [])
        ]
        priced = [v for v in views if v["line_profit"] is not None]
        for v in views:
            # Of the line's started hulls: the ones a pipeline's count
            # takes when the order is cancelled, and the ones no
            # pipeline's does (_order_hull_books).
            taken, plain, shared = books.get(v["line"]["line_id"], (0, 0, False))
            v["pipeline_hull"] = (
                "all" if taken and not plain else "some" if taken else "none"
            )
            v["books_taken"], v["books_shared"] = taken, shared
        # The hulls executed runs started for the order, by hull — what
        # "reopen" would set aside again (every started unit: a quantity
        # lowered since hands none back).
        started_hulls: dict[str, int] = {}
        for line in lines.get(order["order_id"], []):
            units = started.get(line["line_id"], 0)
            if units > 0:
                name = ref.type_info(line["type_id"]).name
                started_hulls[name] = started_hulls.get(name, 0) + units
        orders_out.append(
            {
                "order": order,
                "lines": views,
                "started_hulls": sorted(started_hulls.items()),
                # ... and of them, the units a cancel puts on a
                # pipeline's books (and a reopen takes off again).
                "books_units": sum(
                    books.get(line["line_id"], (0, 0, False))[0]
                    for line in lines.get(order["order_id"], [])
                ),
                # (two pipelines share a hull's row: the cards move by
                # each one's share, rounded up — not by that count)
                "books_shared": any(
                    books.get(line["line_id"], (0, 0, False))[2]
                    for line in lines.get(order["order_id"], [])
                ),
                # Whether an EXECUTED run recorded anything for the order
                # (a cancelled order with none has nothing "spent").
                "has_record": any(
                    row["run_status"] == "complete"
                    for line in lines.get(order["order_id"], [])
                    for row in shares.get(line["line_id"], [])
                ),
                "cost": sum(v["line_cost"] for v in views),
                "sale": sum(v["line_sale"] for v in priced),
                "profit": sum(v["line_profit"] for v in priced),
                "unpriced": len(views) - len(priced),
                "estimate": any(v["cost"].is_estimate for v in views),
                "excludes_blueprint": any(v["cost"].excludes_blueprint for v in views),
                # User ruling 2026-12-20: what every index the order
                # could be moved to would force.
                "target_options": _target_options_view(order),
                "warnings": sum(len(v["warnings"]) for v in views),
                # Of the hulls set aside for the order: the ones the last
                # ESI update no longer shows ([(name, units, sure, [the
                # other open orders the rest may belong to])]) and the
                # ones still in build ([(name, units)]) — open orders
                # only. `_sure`: what of them must be this order's own;
                # `_others`: whose the rest may be; `ships_finished`:
                # every hull the order has out of its jobs.
                "ships_gone": hull_state.get(order["order_id"], {}).get("gone", []),
                "ships_gone_units": sum(
                    units for _name, units, _sure, _others
                    in hull_state.get(order["order_id"], {}).get("gone", [])
                ),
                "ships_gone_sure": sum(
                    sure for _name, _units, sure, _others
                    in hull_state.get(order["order_id"], {}).get("gone", [])
                ),
                "ships_gone_others": sorted(
                    {
                        other
                        for _name, _units, _sure, others
                        in hull_state.get(order["order_id"], {}).get("gone", [])
                        for other in others
                    }
                ),
                "ships_finished": hull_state.get(order["order_id"], {}).get("finished", 0),
                "ships_in_build": hull_state.get(order["order_id"], {}).get("in_build", []),
            }
        )
    orders_out.sort(
        key=lambda o: (o["order"]["status"] != "open", -o["order"]["order_id"])
    )
    for entry in orders_out:
        cost = entry["cost"] if not entry["unpriced"] else sum(
            v["line_cost"] for v in entry["lines"] if v["line_profit"] is not None
        )
        entry["margin_pct"] = entry["profit"] / cost * 100 if cost else None

    # The forward ledger by index: the slots and the stock the open
    # orders commit in the run being planned and in every run after it.
    names = {
        line["line_id"]: line["order_name"]
        for group in lines.values() for line in group
    }
    commitments: dict[int, dict] = {}
    all_rows = [row for rows in ledger.values() for row in rows]
    for row in all_rows:
        entry = commitments.setdefault(
            row["run_number"],
            {"run": row["run_number"], "mfg_jobs": 0, "reaction_jobs": 0,
             "builds": 0, "bought": 0, "from_stock": 0, "raws": 0,
             "buy_isk": 0.0, "unpriced": 0, "orders": set(), "held": 0},
        )
        entry["orders"].add(names.get(row["line_id"], "?"))
        role = row["role"]
        if role in ("hull", "build"):
            key = (
                "reaction_jobs" if row["activity_id"] == config.ACTIVITY_REACTION
                else "mfg_jobs"
            )
            entry[key] += int(row["jobs"])
            entry["builds"] += 1
        elif role in ("buy", "raw"):
            entry["bought" if role == "buy" else "raws"] += 1
            price = today.prices.get(row["type_id"])
            if price is None:
                entry["unpriced"] += 1
            else:
                entry["buy_isk"] += price * int(row["qty"])
        elif role in ("stock", "spare", "own"):
            entry["from_stock"] += 1
    # Units held through each run for a later one (the stock side).
    for entry in commitments.values():
        run = entry["run"]
        for row in all_rows:
            if row["role"] == "build":
                held = row["run_number"] <= run < row["need_run"]
            elif row["role"] in ("own", "spare"):
                held = row["run_number"] > run
            else:
                held = False
            if held:
                entry["held"] += 1
    forward = [commitments[number] for number in sorted(commitments)]
    for entry in forward:
        entry["orders"] = sorted(entry["orders"])

    # Does the open run's plan already carry what the ledger says is due
    # in it? Saving an order never re-plans a run (user ruling 2026-12-04).
    open_run = next(
        (r for r in runs.values() if r["status"] != "complete"
         and r["run_number"] == max(runs)), None,
    ) if runs else None
    stale = False
    if open_run is not None:
        planned = {
            (row["line_id"], row["type_id"], row["role"], row["need_run"], row["qty"])
            for rows in shares.values() for row in rows
            if row["run_number"] == open_run["run_number"]
        }
        due = {
            (row["line_id"], row["type_id"], row["role"], row["need_run"], row["qty"])
            for row in all_rows if row["run_number"] == open_run["run_number"]
        } | {
            # spare stock claimed for a later index: the open run's record
            # keeps it as 'held' until then
            (row["line_id"], row["type_id"], "held", row["run_number"], row["qty"])
            for row in all_rows
            if row["role"] == "spare" and row["run_number"] > open_run["run_number"]
        }
        # ... or still lists an order (or a hull) deleted since it was
        # planned: the delete cascades away the very shares compared
        # here, so it leaves a mark on the run instead (review
        # 2026-12-18 — 254B of purchases stayed on a run's Buy list for
        # an order that no longer existed, and this banner said nothing).
        removed = bool(open_run["orders_removed"])
        stale = planned != due or removed
    else:
        removed = False
    open_lines = [
        v for o in orders_out if o["order"]["status"] == "open" for v in o["lines"]
    ]
    # (the lines a schedule is worked out FOR: still owed a hull. Once
    # every open line's hulls have started there is nothing to schedule
    # — nothing is stamped, and nothing here may nag: second check
    # 2026-12-19)
    owed = [v for v in open_lines if v["outstanding"] > 0]
    scheduled_at = max(
        (v["line"]["scheduled_at"] for v in owed if v["line"]["scheduled_at"]),
        default=None,
    )
    # Is the schedule shown older than what it is worked out from? It is
    # written by an order save, Recalculate and a plan, and read here as
    # stored (review 2026-12-18): say so when the index it was worked out
    # for has since been executed, when an ESI update has come in since
    # (an update never re-plans anything — user ruling 2026-12-04), or
    # when an order was saved and the schedule could not be worked out.
    outdated: list[str] = []
    needs_update = False
    if owed:
        first = min(
            (row["run_number"] for rows in ledger.values() for row in rows),
            default=None,
        )
        if first is not None and first < run_number:
            outdated.append(
                f"it was worked out for index {first}, which has been executed since"
            )
        pulled = conn.execute("SELECT MAX(fetched_at) FROM esi_snapshot").fetchone()[0]
        if scheduled_at and pulled and _stamp(pulled) > _stamp(scheduled_at):
            outdated.append("an ESI update has come in since it was worked out")
        # (any order, whatever became of it: a cancel, a delivery or a
        # deleted hull changes the schedule too, and where the refresh
        # after it failed the page must go on saying so)
        # (but not an order just opened, with no hull yet: it has
        # changed no schedule — third check 2026-12-19. One whose last
        # hull was deleted has been modified since it was created.)
        saved = max(
            (
                o["order"]["modified_at"] for o in orders_out
                if o["order"]["modified_at"] and (
                    o["lines"]
                    or o["order"]["modified_at"] != o["order"]["created_at"]
                )
            ),
            default=None,
        )
        if scheduled_at and saved and _stamp(saved) > _stamp(scheduled_at):
            outdated.append("an order was saved since it was worked out")
        elif store.orders_dirty(conn):
            # (a change no surviving order shows: a whole order deleted,
            # a run executed or reopened — and the refresh after it failed)
            outdated.append("a change since could not be worked into it")
        # Mark executed works the next index's schedule out at once —
        # from the hangar as the last ESI update saw it, BEFORE the
        # sitting's installs. Until the next update it counts stock the
        # sitting used.
        executed = conn.execute(
            "SELECT index_run_id, run_number, completed_at FROM index_run "
            "WHERE status = 'complete' AND completed_at IS NOT NULL "
            "ORDER BY index_run_id DESC LIMIT 1"
        ).fetchone()
        # ... unless that update already showed the sitting's jobs (an
        # update between the installs and Mark executed: the schedule
        # was worked out after them — third check 2026-12-19, the
        # reason was stated as fact whenever no update followed).
        if (
            open_run is None and executed is not None
            and (not pulled or _stamp(pulled) < _stamp(executed["completed_at"]))
            and not _update_saw_sitting(conn, executed["index_run_id"])
        ):
            needs_update = True
            outdated.append(
                f"no ESI update has come in since index {executed['run_number']} "
                "was executed, and the last one shows none of that sitting's "
                "jobs — the schedule still counts the stock they used"
            )
    if not owed and store.orders_dirty(conn) and (
        ledger or store.order_prebuild(conn)
    ):
        # (nothing is owed a hull — a delivered order the open run still
        # carries — yet a schedule is on record that a change could not
        # be worked into: third check 2026-12-19)
        outdated.append("a change since could not be worked into it")
    return {
        "orders": orders_out,
        "run_number": run_number,
        "open_run": open_run,
        "stale": stale,
        "stale_removed": removed,
        "outdated": outdated,
        "outdated_needs_update": needs_update,
        "schedule_prices": _schedule_prices(conn, open_run),
        "forward": forward,
        "open_count": sum(1 for o in orders_out if o["order"]["status"] == "open"),
        "open_profit": sum(
            o["profit"] for o in orders_out if o["order"]["status"] == "open"
        ),
        "open_cost": sum(
            o["cost"] for o in orders_out if o["order"]["status"] == "open"
        ),
        # Profit ÷ cost over the open lines that have a sale price — the
        # Profit tab's margin, and each order's own figure summed the
        # same way.
        "open_margin_pct": _margin_pct(
            sum(v["line_profit"] for v in open_lines if v["line_profit"] is not None),
            sum(v["line_cost"] for v in open_lines if v["line_profit"] is not None),
        ),
        "open_warnings": sum(len(v["warnings"]) for v in open_lines),
        "prebuild_in_build": _order_in_build_view(conn, ref),
        "prebuild": _order_prebuild_view(
            conn, ref,
            {line["line_id"]: line for group in lines.values() for line in group},
        ),
        "hulls_owed": sum(v["outstanding"] for v in open_lines),
        "scheduled_at": scheduled_at,
    }


def _stamp(text) -> str:
    """A stored UTC timestamp in one comparable shape (YYYY-MM-DD
    HH:MM:SS), whichever writer made it."""
    return str(text).replace("T", " ").rstrip("Z")[:19]


def _replan_diff(ref, current_rows, plan) -> dict:
    """What `plan` (the open run decided again at today's prices, not
    persisted) changes against `current_rows` (the run's persisted
    index_run_item rows — the plan on the page): the Re-Plan @ Today's
    $$$ pop-up's figures (user ruling 2026-12-11).

    * `added` / `dropped`: bought types whose quantity rises / falls —
      a raw at its whole purchase, direct units plus the units a
      compressed buy covers, the compressed ore itself never a line (the
      Buy tab's rule); ISK at the re-plan's price for the type (today's),
      the current row's where the re-plan no longer lists it.
    * `flips`: buildable rows whose action changes among build / buy /
      both, with the re-plan's own saving per unit (positive: building
      is cheaper than buying landed; negative: buying is).
    * `for_sale`: the profit tail's jobs per route now and after, each
      valued at the re-plan's figure for one job of that route at
      today's prices (Plan.alchemy_sale_candidates; None when the tail
      could not price the route) — `for_sale_now` / `for_sale_after` are
      the totals, None when any counted route is unpriced.
    * `chain_alchemy`: the alchemy jobs covering the chain's own
      composites, per route, where the count changes.
    * `resourced`: how many materials are SOURCED differently — a raw
      whose compressed-covered share moves, or a compressed ore bought
      in a different quantity — with no change a line above would show
      (a raw is one line at its whole purchase; review 2026-12-11: an
      ore swap read "today's prices change nothing"). ▶ Update stock
      re-sources at today's book too, so this is not a decision the
      re-plan alone makes; the pop-up says so.

    A plan on the page older than the newest ESI update also differs by
    the stock that update brought; the caller says so beside the figures."""
    def name_of(type_id: int) -> str:
        try:
            return ref.type_info(type_id).name
        except Exception:  # noqa: BLE001 — a type the SDE dropped still lists
            return str(type_id)

    def get(row, key):
        """One figure of a persisted row (sqlite3.Row) or a PlanItem."""
        if row is None:
            return None
        if isinstance(row, engine.PlanItem):
            return getattr(row, key, None)
        try:
            return row[key]
        except (KeyError, IndexError):
            return None

    def num(row, key):
        return get(row, key) or 0

    now = {row["type_id"]: row for row in current_rows}
    after = dict(plan.items)

    def bought(row) -> int:
        if row is None or get(row, "compressed_outputs"):
            return 0
        return num(row, "recommended_buy_qty") + num(row, "compressed_covered_qty")

    added, dropped = [], []
    for type_id in set(now) | set(after):
        before_qty, after_qty = bought(now.get(type_id)), bought(after.get(type_id))
        if before_qty == after_qty:
            continue
        price = get(after.get(type_id), "price_snapshot")
        if price is None:
            price = get(now.get(type_id), "price_snapshot")
        line = {
            "type_id": type_id,
            "name": name_of(type_id),
            "now": before_qty,
            "after": after_qty,
            "isk": abs(after_qty - before_qty) * price if price is not None else None,
        }
        (added if after_qty > before_qty else dropped).append(line)
    for lines in (added, dropped):
        lines.sort(key=lambda line: (-(line["isk"] or 0.0), line["name"]))

    flips = []
    for type_id in set(now) & set(after):
        was, will = get(now[type_id], "recommended_action"), after[type_id].recommended_action
        if was == will or was not in _DECIDED_ACTIONS or will not in _DECIDED_ACTIONS:
            continue
        if get(now[type_id], "alchemy_for_type_id") or after[type_id].alchemy_for_type_id:
            continue
        flips.append({
            "type_id": type_id,
            "name": name_of(type_id),
            "now": was,
            "after": will,
            "saving_per_unit": after[type_id].build_savings_per_unit,
        })
    flips.sort(key=lambda flip: flip["name"])

    candidates = plan.alchemy_sale_candidates or {}
    for_sale, chain_alchemy = [], []
    for type_id in set(now) | set(after):
        before_row, after_row = now.get(type_id), after.get(type_id)
        if not (get(before_row, "alchemy_for_type_id") or get(after_row, "alchemy_for_type_id")):
            continue
        sale_now = num(before_row, "alchemy_profit_jobs") if before_row is not None else 0
        sale_after = num(after_row, "alchemy_profit_jobs") if after_row is not None else 0
        jobs_now = num(before_row, "jobs_allocated") if before_row is not None else 0
        jobs_after = num(after_row, "jobs_allocated") if after_row is not None else 0
        if sale_now or sale_after:
            per_job = (candidates.get(type_id) or {}).get("profit_per_job")
            for_sale.append({
                "type_id": type_id,
                "name": name_of(type_id),
                "now": sale_now,
                "after": sale_after,
                "profit_per_job": per_job,
            })
        if jobs_now - sale_now != jobs_after - sale_after:
            chain_alchemy.append({
                "type_id": type_id,
                "name": name_of(type_id),
                "now": jobs_now - sale_now,
                "after": jobs_after - sale_after,
            })
    for_sale.sort(key=lambda line: line["name"])
    chain_alchemy.sort(key=lambda line: line["name"])

    def worth(side: str) -> float | None:
        total = 0.0
        for line in for_sale:
            if not line[side]:
                continue
            if line["profit_per_job"] is None:
                return None
            total += line[side] * line["profit_per_job"]
        return total

    def total(lines) -> float:
        return sum(line["isk"] or 0.0 for line in lines)

    resourced = 0
    for type_id in set(now) | set(after):
        before_row, after_row = now.get(type_id), after.get(type_id)
        if get(before_row, "compressed_outputs") or get(after_row, "compressed_outputs"):
            if num(before_row, "recommended_buy_qty") != num(after_row, "recommended_buy_qty"):
                resourced += 1
        elif num(before_row, "compressed_covered_qty") != num(after_row, "compressed_covered_qty"):
            resourced += 1

    return {
        "added": added,
        "dropped": dropped,
        "added_isk": total(added),
        "dropped_isk": total(dropped),
        "unpriced": sum(1 for line in added + dropped if line["isk"] is None),
        "flips": flips,
        "for_sale": for_sale,
        "for_sale_changed": any(line["now"] != line["after"] for line in for_sale),
        "for_sale_now": worth("now"),
        "for_sale_after": worth("after"),
        "chain_alchemy": chain_alchemy,
        "resourced": resourced,
        "unchanged": not (
            added or dropped or flips or chain_alchemy
            or any(line["now"] != line["after"] for line in for_sale)
        ),
    }


def _cycle_cut(conn) -> datetime | None:
    """The moment the current buying cycle opened — the cut every plan
    passes to engine.plan_index_run (v1.29 revision 7, user ruling
    2026-09-29: final jobs started inside the current buying cycle are
    this cycle's wave; the plan sizes the rest; ▶ Re-plan re-plans
    the open run). One source: buying.buying_windows, never re-derived
    here (contract review amendment 6).

    With an open run it is that run's window's lower bound — the greatest
    completed_at among executed runs, else the run's own opened_at
    (planned_start on runs planned before the column), which an in-place
    re-plan never moves. With no open run (▶ Plan is about to create one)
    it is the greatest executed window's upper bound, i.e. the last Mark
    executed; with no executed run at all, None — the first cycle plans
    its full wave. An aware UTC datetime; the engine parses the ESI job
    starts and compares them strictly after it (a job started in the
    cut's own second is the previous wave's, like the windows' (lo, hi]).

    Known limits (amendment 7), both on the under-planning side now:
    finals of the executed cycle installed after Mark executed — or
    within the PC clock's skew from CCP's, since completed_at is the PC's
    datetime('now') and start_date the server's — count as the NEW
    cycle's wave, so the new run plans that many fewer (the Profit tab
    counts such a hull once, on the run whose buying window holds its
    start — since the user's ruling of 2026-10-24 costing.hull_cost
    reads the industry_job record over the window, so the plan's figure
    no longer double-counts it); and on the first cycle, finals
    installed before the first ▶ Plan are ignored and planned again.
    The Industry Jobs badge (installed N/M) makes either visible."""
    windows = buying.buying_windows(conn)
    open_window = [w for w in windows if w.hi is None]
    if open_window:
        return open_window[0].lo
    executed = [w.hi for w in windows if w.executed and w.hi is not None]
    return max(executed) if executed else None


def _stale_since(conn, planned_start) -> str | None:
    """The newest ESI update's fetched_at when it is NEWER than a plan
    made at `planned_start`, else None. Since the user's ruling of
    2026-12-04 an ESI update never re-plans, so this is the ordinary
    state between an update and the next ▶ Re-plan: the plan's buy list
    nets none of the stock or purchases pulled since."""
    newest = conn.execute("SELECT MAX(fetched_at) FROM esi_snapshot").fetchone()[0]
    newest_at = costing._when(newest)
    plan_at = costing._when(planned_start)
    if newest_at is not None and plan_at is not None and newest_at > plan_at:
        return newest
    return None


def _cut_label(cut: datetime | None) -> str | None:
    """A cycle cut as the page prints it — 'YYYY-MM-DD HH:MM' UTC."""
    if cut is None:
        return None
    return cut.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M")


def _plan_snapshot_cut(conn, planned_start) -> tuple[str | None, bool]:
    """(when, exact): the ESI update the plan read — the On Hand title's
    "as of" (v1.29 revision 6; the helper dates from revision 5's review
    of 2026-09-28). Planning never pulls ESI: it nets the newest snapshot
    persisted by planned_start (engine.snapshot_from_state), so its
    on_hand_qty / in_progress_qty are the hangar and jobs at THAT
    snapshot's fetched_at. After a ▶ Re-plan pressed right after an
    update (it reads the snapshot that pull stored) that is the pull
    just made;
    after a ▶ Plan it can be hours older. Snapshots are pruned to the last
    five (store.save_esi_snapshot) and index_run stores no snapshot time,
    so when none that old is left the answer falls back to planned_start
    and `exact` is False — the title then says "when the plan was made"."""
    plan_at = costing._when(planned_start)
    if plan_at is None:
        return planned_start, True
    fetched = [
        (at, text)
        for (text,) in conn.execute("SELECT fetched_at FROM esi_snapshot")
        for at in (costing._when(text),)
        if at is not None and at <= plan_at
    ]
    if not fetched:
        return planned_start, False
    return max(fetched)[1], True


def _required_of(row) -> int:
    """A Buy-tab row's Required (v1.29 revision 6, user ruling R4
    2026-09-28; contract review A13): what this cycle's plan needs of the
    item in total —

        deficit_qty + on_hand_qty + in_progress_qty   when deficit_qty > 0
        target_stock_qty                              otherwise

    — so Required − On Hand is exactly the deficit the plan sized its buy
    on. For a just-in-time raw that is target_stock_qty itself (the
    allocated jobs' consumption plus the purchase margin, engine
    _finalize — not cycle_need_qty, which would break Required − On Hand
    = Remaining on nearly every raw); for a buildable it is target stock
    plus this cycle's draw, the identity the Stockpile's deficit dialog
    inverts. The Stockpile computes no such figure in Python, so this is
    the one place it is derived. Every buildable row the tab lists has a
    positive deficit (a buildable buys only out of one), so the fallback
    reaches raws with nothing to buy and the alchemy-route edge only.
    NULLs read as 0 (a hand-built row).

    A row the pipelines BUY and only a special order's hull keeps
    buildable (order_std_bought): the pipelines' need — target_stock_qty,
    the just-in-time rule of a raw — plus the order's hulls (order_qty).
    Its deficit_qty is the order's part alone (fifth check 2026-12-20:
    read as a built row's, a 2-hull order took the pipelines' 79 hulls
    out of Required and Required ISK)."""
    if _row_value(row, "order_std_bought"):
        return (
            int(_row_value(row, "target_stock_qty") or 0)
            + int(_row_value(row, "order_qty") or 0)
        )
    deficit = int(_row_value(row, "deficit_qty") or 0)
    if deficit > 0:
        return (
            deficit
            + int(_row_value(row, "on_hand_qty") or 0)
            + int(_row_value(row, "in_progress_qty") or 0)
        )
    return int(_row_value(row, "target_stock_qty") or 0)


def _buy_tab_context(
    run, rows, ref, settings_, conn, bc, esi_records=None, superseded=False
) -> dict:
    """The Buy tab's whole context: the strip, Multibuy All, the family
    groups with Required · On Hand · Remaining · Purchased · Ladder · Δ
    and each group's Multibuy, and the Purchases ESI delivered for this
    cycle.

    Revision 6 (user rulings 2026-09-28). R1: one run per buying cycle,
    re-planned IN PLACE — by ▶ Re-plan since the user's ruling of
    2026-12-04, no longer by every ⟳ Update from ESI — from the stored
    stock, jobs and prices, so a plan made since the last update already
    nets everything bought that reached a tracked system.
    R4: the page therefore subtracts NOTHING from the plan —

    - Required (_required_of) — what the cycle needs of the item in
      total: target stock plus this cycle's draw, the Stockpile's deficit
      basis; for a just-in-time raw its planned consumption plus the
      purchase margin. In the strip's and each group's Required ISK a
      row the plan builds counts only what it holds plus what it buys —
      the built units are no purchase (review 2026-09-28).
    - On Hand = on_hand_qty + in_progress_qty — the stock the fresh plan
      counted (contract review A12): the hangar, what the hangar's
      compressed ore reprocesses into (on_hand_from_ore_qty, ruling R3 —
      inside on_hand_qty), and job output in progress (alchemy's expected
      credit inside it).
    - Remaining = recommended_buy_qty + compressed_covered_qty — the
      plan's buy, the covered part sourced as ore lines in Multibuy All
      (the group's own list names the raw itself, revision 8). For a raw with a deficit Required − On Hand = Remaining
      exactly (the sourcing pass splits the deficit into direct +
      covered); it diverges where stock exceeds Required (Remaining 0),
      on a buildable row (the plan builds part of the deficit, expects
      alchemy output or leaves a capacity shortfall no market holds —
      Remaining is only the bought part), and the unsourced units are in
      Remaining but in neither Multibuy All block (B35; the group's own
      list, revision 8, carries them as part of Remaining) — each title
      says which (contract review A14).
    - Purchased — the cycle's purchase lines (costing.bought_cell's
      bought_qty / bought_unit / bought_landed; _line_sources' sources
      are clauses of its title, no badge — revision 8, R1),
      with the units past costing.purchase_basis named as stock for the
      next cycle (R5: realized costing leaves them unpriced).
    - Ladder and Δ — costing.bought_cell's ladder_unit and delta, as
      before.

    Multibuy All's blocks (contract review A15) list the plan's venue
    shares exactly (`bc["venue_qty"]`), unsourced units excluded, and
    every compressed ore the plan picked at its plan quantity, in ONE
    group (_buy_group, B36). Revision 8 (user ruling R2 2026-09-29): a
    group's own Multibuy is ONE plain list — each row's Remaining, the
    raw itself, no market split and no ore line (_group_multibuy) — and
    R2b removed the group's ore table: a plan-chosen ore's purchases stay
    in the Purchased totals and the Purchases section, and a group names
    an ore only in tooltips — the covered raw's "via compressed" tag and,
    for an ore the plan did not pick, the Purchased title's via clause.
    Revisions
    3–5's post-plan purchase netting, the via-ore pre-plan exemption and
    revision 5's New stock column are gone.

    Known limit (contract review B2): a purchase still in transit — a
    Jita buy on its way to the structure — is in no tracked system's
    assets, so the re-plan cannot net it and it still reads as Remaining;
    a row with Purchased > 0 and Remaining > 0 carries an "in transit?"
    cue, and the page caption says so. A live plan older than the newest
    ESI update (`stale_since` — the ordinary state between an update and
    the next ▶ Re-plan since the user's ruling of 2026-12-04) nets
    nothing since it was made: the captions say so instead and the
    transit cue is off.

    Rows (C14.4) are revision 2's — in Minerals, Moon Materials and Gas
    the END-RESULT raws at their demand (direct + compressed-covered),
    with no ore row (R4); elsewhere every row the plan buys — plus every
    non-built row of the run that carries purchase lines, which includes
    a re-planned row that no longer buys anything, so the tab shows every
    line costing uses. "Outside the plan" is exactly two kinds of line: a
    type with no index_run_item row in the run, and a BUILDABLE row
    (blueprint_id set, or an alchemy route) — stock, never costed into
    the Purchased total (§5's known limit: hull_cost prices such a row
    from its own inputs). Revision 4: a compressed ore the plan did NOT
    pick is written by the matcher as the raws it refines into (lines
    carrying via_type_id), so it lands in those raws' Purchased, named
    `via compressed` (in the cell's title since revision 8); a purchase at
    neither market is `elsewhere` and landed at the run's default inbound
    rate.

    `bc` is run_detail's _buy_context dict (venue_split is a closure
    inside it, A26). `esi_records` is buying.run_purchase_records for the
    run; None rebuilds the Purchases section from the run's derived
    lines. A `superseded` run collects no purchases (R2) and reads none
    of its lines, even ones a matching pass has not cleared yet."""
    index_run_id = run["index_run_id"]
    planned_start = _row_value(run, "planned_start")
    rates = _run_buy_rates(run, settings_)
    hub_rate = rates[store.BUY_VENUE_HUB]
    structure_rate = rates[store.BUY_VENUE_STRUCTURE]
    other_rate = rates[store.BUY_VENUE_OTHER]
    ore_ids = set(bc["compressed"])
    raw_groups = {
        config.COMPRESSED_MINERALS_GROUP,
        config.COMPRESSED_MOON_GROUP,
        config.COMPRESSED_GAS_SOURCE_GROUP,
    }
    by_type = {i["type_id"]: i for i in rows}
    purchases = {} if superseded else store.list_purchases(conn, index_run_id)
    structure_label = settings_.structure_market_label()
    contracts = _bought_contracts(
        conn,
        (
            _row_value(line, "esi_id")
            for lines in purchases.values() for line in lines
            if _row_value(line, "esi_kind") == store.ESI_KIND_CONTRACT
        ),
    )
    # Revision 4: where a purchase made at neither market, or a contract,
    # was handed over — the badge titles name it (contract review A12).
    where = _line_locations(
        conn, ref,
        [line for lines in purchases.values() for line in lines],
        contracts,
    )
    # The On Hand title's "as of": the ESI update this plan read.
    stock_at, stock_exact = _plan_snapshot_cut(conn, planned_start)
    # The open run is the live one: only it can still be re-planned, so
    # only there can a purchase read as "still in transit".
    live = not superseded and run["status"] != buying.RUN_EXECUTED
    # A live plan is STALE when an ESI update landed after it was planned
    # (user ruling 2026-12-04: an update never re-plans — ▶ Re-plan does).
    # Its buy list then nets none of the stock or purchases since, so the
    # page must not claim "what you bought is off Remaining already", nor
    # blame transit for a purchase already in the hangar. `stale_since` is
    # that newer update's time.
    stale_since = _stale_since(conn, planned_start) if live else None

    def sources_of(lines):
        return _line_sources(
            lines, contracts, structure_label, where,
            lambda type_id: _type_name(ref, type_id),
        )

    def demand_of(item):
        return (
            int(item["recommended_buy_qty"] or 0)
            + int(_row_value(item, "compressed_covered_qty") or 0)
        )

    def built_of(item):
        # blueprint_id is the plan's own "this row can be built" marker;
        # an alchemy route is a reaction row, so it carries one too.
        return (
            _row_value(item, "blueprint_id") is not None
            or bool(_row_value(item, "alchemy_for_type_id"))
        )

    def priced_of(item):
        # Are the row's purchases the PLAN's — the lines realized costing
        # prices? Every row the plan does not build; and of the built
        # ones, a row a special order BUYS on and one the pipelines buy
        # although an order's hull made it buildable (order_std_bought)
        # — second check 2026-12-19: counted as "outside the plan", 81
        # bought Covetors left the Purchased total, and so would every
        # date-forced purchase of an order. Only THIS is decided here:
        # the units such a row builds stay out of Required ISK like any
        # built row's (third check — folded into built_of, a row an
        # order bought one unit of priced its whole build at the ladder:
        # Required read 1,848B for 1,214B over 38 rows of the user's
        # three orders).
        return (
            not built_of(item)
            or bool(_row_value(item, "order_std_bought"))
            or (_row_value(item, "order_buy_qty") or 0) > 0
        )

    def shares_of(type_id) -> tuple[int, int]:
        # The plan's (Jita, structure) units — the Multibuy lines as they
        # are, nothing taken off (contract review A15).
        hub, structure = bc["venue_qty"].get(type_id, (0, 0))
        return int(hub), int(structure)

    # B13: the row set is BUILT, not filtered — bc["buys"] excludes a raw
    # the compressed pass covered in full (its recommended_buy_qty is 0).
    table_rows = [
        i for i in rows
        if i["type_id"] not in ore_ids
        and (
            (
                demand_of(i) > 0 if i["group_id"] in raw_groups
                else (i["recommended_buy_qty"] or 0) > 0
            )
            or (i["type_id"] in purchases and priced_of(i))
        )
    ]
    # The lines costing uses: every table row whose purchases are the
    # plan's (priced_of), and the ores (C14.3: an ore's lines are plan
    # purchases).
    in_plan = {
        i["type_id"] for i in table_rows if priced_of(i)
    } | {o for o in ore_ids if o in by_type}

    # An ore is filed in ONE group — the one covering the most of its
    # output (_buy_group's tally and tie rule, B36) — but it can cover
    # raws in two. The filing only orders Multibuy All's ore lines (the
    # ore is pasted once) and says whose Purchased ISK its purchases join;
    # since revision 8's R2b no group renders the ore, so a covered raw
    # names its ores without pointing at a group.
    ore_group = {
        ore_id: _buy_group(ref, by_type[ore_id], covers)
        for ore_id, covers in bc["compressed"].items()
        if ore_id in by_type
    }
    covers_raw: dict[int, list[dict]] = {}
    for ore_id, covers in bc["compressed"].items():
        for material_id, _name, _out, used in covers:
            if used > 0 and ore_id in by_type:
                covers_raw.setdefault(material_id, []).append(
                    {
                        "name": by_type[ore_id]["name"],
                        "type_id": ore_id,
                        "used": int(used),
                    }
                )

    groups: dict[str, dict] = {}

    def group_for(label):
        return groups.setdefault(
            label,
            {
                "label": label, "rows": [], "ores": [],
                "required_total": 0.0, "on_hand_total": 0.0,
                "remaining_total": 0.0, "purchased_total": 0.0,
            },
        )

    totals = {
        "required_total": 0.0, "on_hand_total": 0.0,
        "remaining_total": 0.0, "purchased_total": 0.0,
    }
    on_hand_beyond = 0          # units on hand past each row's Required
    for item in table_rows:
        type_id = item["type_id"]
        direct_qty = int(item["recommended_buy_qty"] or 0)
        covered_qty = int(_row_value(item, "compressed_covered_qty") or 0)
        m3 = ref.type_info(type_id).freight_volume
        lines = purchases.get(type_id, [])
        cell = costing.bought_cell(
            item, lines, hub_rate, structure_rate, m3, other_rate=other_rate,
        )
        built = built_of(item)
        remaining = direct_qty + covered_qty
        required = _required_of(item)
        deficit = int(_row_value(item, "deficit_qty") or 0)
        target = int(_row_value(item, "target_stock_qty") or 0)
        hangar_and_ore = int(_row_value(item, "on_hand_qty") or 0)
        from_ore = int(_row_value(item, "on_hand_from_ore_qty") or 0)
        in_jobs = int(_row_value(item, "in_progress_qty") or 0)
        on_hand = hangar_and_ore + in_jobs
        hub_qty, structure_qty = shares_of(type_id)
        ready_qty = _ready_qty(item)
        # (the Buy list's own unsourced units: the row's figure less the
        # build-ahead list's part of it)
        listed_unfilled = max(
            0,
            int(_row_value(item, "unfilled_qty") or 0)
            - _ready_qty(item, "order_ready_unfilled_qty"),
        )
        unsourced_qty = listed_unfilled if type_id in bc["unsourced"] else 0
        build_qty = int(_row_value(item, "recommended_build_qty") or 0)
        alchemy_out = int(_row_value(item, "alchemy_output_qty") or 0)
        ladder_unit = cell.ladder_unit
        price = ladder_unit or 0.0
        group_label = _buy_group(ref, item, None)
        ore_list = covers_raw.get(type_id, [])
        row = {
            "item": item,
            "type_id": type_id,
            "name": item["name"],
            "built": built,
            # ... and whether its purchases are costed all the same (a
            # special order buys on it — priced_of).
            "priced": priced_of(item),
            # ... and the row the pipelines BUY while an order's hulls are
            # built on it (order_std_bought): its own wording, and the
            # order's hulls named in Required (fifth check 2026-12-20).
            "std_bought": bool(_row_value(item, "order_std_bought")),
            "order_units": int(_row_value(item, "order_qty") or 0),
            "direct_qty": direct_qty,
            # User ruling 2026-12-20: units of this item the special
            # orders need by this index that are on their build-ahead
            # list — not on this one.
            "ready": ready_qty,
            "covered_qty": covered_qty,
            "cell": cell,
            "lines": lines,
            "sources": sources_of(lines),
            # Required and what it is made of (the title names the basis).
            "required": required,
            "target": target,
            "draw": (
                required - target
                if deficit > 0 or _row_value(item, "order_std_bought") else 0
            ),
            "cycle_need": int(
                _row_value(item, "cycle_need_qty")
                or _row_value(item, "merged_min_qty") or 0
            ),
            # On Hand: the stock the plan netted (A12).
            "on_hand": on_hand,
            "hangar": hangar_and_ore - from_ore,
            "from_ore": from_ore,
            "in_jobs": in_jobs,
            "alchemy_credit": int(_row_value(item, "alchemy_credit_qty") or 0),
            # User rulings 2026-10-31 (review #65): units of this stock a
            # live for-sale hold hid from the plan — on_hand_qty and
            # in_progress_qty are persisted NET of them.
            "held": int(_row_value(item, "held_for_sale_qty") or 0),
            # Remaining: the plan's buy (R4) and why it can differ from
            # Required − On Hand (A14).
            "remaining": remaining,
            "gap": max(0, required - on_hand),
            "build_qty": build_qty,
            "alchemy_out": alchemy_out,
            "unmet_qty": max(
                0, deficit - build_qty - direct_qty - alchemy_out
            ) if built else 0,
            "unsourced_qty": unsourced_qty,
            "hub_qty": hub_qty,
            "structure_qty": structure_qty,
            # Purchased: the units past what realized costing prices this
            # cycle (costing.purchase_basis, R5) are next cycle's stock.
            # (a row the pipelines BUY and only an order's hull keeps
            # buildable — order_std_bought — is a bought row here: its
            # basis holds the pipelines' need, and what is past it is
            # ordinary over-buying; fourth check 2026-12-19)
            "over_bought": (
                0 if built and not _row_value(item, "order_std_bought")
                else max(0, cell.bought_qty - costing.purchase_basis(item))
            ),
            # On a BUILT row an order buys on, the units bought past the
            # orders' own (costing.purchase_basis) are the pipelines'
            # purchase on a row the plan builds: recorded, priced for
            # nobody — and so not in the Purchased total (third check
            # 2026-12-19: they were, a few percent over what realized
            # costing carries, with nothing on the page saying so).
            "uncosted": (
                max(0, cell.bought_qty - costing.purchase_basis(item))
                if built and priced_of(item)
                and not _row_value(item, "order_std_bought") else 0
            ),
            # B2: bought, yet the live plan still lists units — some may
            # be on their way (ESI shows no stock in transit). An executed
            # run's plan predates its purchases, so it never asks.
            # A stale plan (review 2026-09-28) netted nothing since it
            # was made, so transit is not the likely reason: no cue.
            "in_transit": (
                live and stale_since is None
                and cell.bought_qty > 0 and remaining > 0
            ),
            "ladder_unit": ladder_unit,
            # A row the plan BUILDS counts in the strip's and the group's
            # Required ISK only as what it holds plus what it buys (review
            # 2026-09-28): the units it builds are no purchase, and at the
            # ladder they would inflate Required by the market value of
            # the build, so Required − On Hand ≈ Remaining held for bought
            # rows only (contract review A16). The column keeps the full
            # Required; `built_share` is what the ISK leaves out.
            "required_isk": price * (
                min(required, min(on_hand, required) + remaining)
                if built else required
            ),
            # (what the orders' build-ahead list brings is neither
            # built nor bought here: off both figures)
            "built_share": (
                max(0, required - min(on_hand, required) - remaining - ready_qty)
                if built else 0
            ),
            "on_hand_isk": price * min(on_hand, required),
            "remaining_isk": price * remaining,
            # The ores behind the "N via compressed" tag, named in its
            # title — since revision 8 (user rulings R2/R2b 2026-09-29) a
            # plan-chosen ore is a line in Multibuy All alone, and this
            # tag (with the Purchased title's via clause for an ore the
            # plan did not pick) is the only place a group names one.
            "ores": [o["name"] for o in ore_list],
            "unsourced": type_id in bc["unsourced"],
            "unfilled_qty": listed_unfilled,
            "unfilled_price": _row_value(item, "unfilled_price"),
            "effective_unit_cost": _row_value(item, "effective_unit_cost"),
            "missing_price": ladder_unit is None and (required or remaining) > 0,
            "plan_hub": hub_qty,
            "plan_structure": structure_qty,
        }
        on_hand_beyond += max(0, on_hand - required)
        group = group_for(group_label)
        group["rows"].append(row)
        for key, value in (
            ("required_total", row["required_isk"]),
            ("on_hand_total", row["on_hand_isk"]),
            ("remaining_total", row["remaining_isk"]),
        ):
            group[key] += value
            totals[key] += value
        if priced_of(item):
            costed = cell.bought_landed
            if row["uncosted"] and cell.bought_qty:
                costed *= (cell.bought_qty - row["uncosted"]) / cell.bought_qty
            group["purchased_total"] += costed
            totals["purchased_total"] += costed

    # -- the ores: every plan-chosen ore at its plan quantity (A15) ------
    # Revision 8's R2b (user ruling 2026-09-29): an ore is a line in
    # Multibuy All and a step of its reprocess checklist — nothing else on
    # the page. The entry carries only what those two read; no group
    # renders an ore, so it keeps no Purchased cell or sources.
    for ore_id in sorted(ore_ids):
        ore = by_type.get(ore_id)
        if ore is None:
            continue
        hub_qty, structure_qty = shares_of(ore_id)
        entry = {
            "item": ore,
            "name": ore["name"],
            "qty": int(ore["recommended_buy_qty"] or 0),
            "hub_qty": hub_qty,
            "structure_qty": structure_qty,
            "outputs": [
                {
                    "name": name, "out": out, "used": used,
                    "leftover": max(0, out - used),
                }
                for _m, name, out, used in bc["compressed"][ore_id]
            ],
        }
        group = group_for(ore_group[ore_id])
        group["ores"].append(entry)
        # The ore's ISK is plan purchase ISK (C14.3) — in Purchased, the
        # strip's and its group's, exactly as before R2b removed its table
        # (the Purchases section still lists the purchase). Its plan
        # figure is NOT added to Required / Remaining: it already sits
        # inside the covered raws' effective cost, which is why it has no
        # row. No planned_start: bought_cell's pre-/post-plan split is
        # unused here (only the landed ISK is read).
        bought_landed = costing.bought_cell(
            ore, purchases.get(ore_id, []), hub_rate, structure_rate,
            ref.type_info(ore_id).freight_volume, other_rate=other_rate,
        ).bought_landed
        group["purchased_total"] += bought_landed
        totals["purchased_total"] += bought_landed

    ordered = sorted(
        groups.values(),
        key=lambda g: (_BUY_GROUP_RANK.get(g["label"], _UNRANKED), g["label"]),
    )
    for group in ordered:
        group["rows"].sort(key=lambda r: r["name"])
        group["ores"].sort(key=lambda o: o["name"])
        group.update(_group_multibuy(group))

    # Multibuy All (R8): every group's rows and filed ores, in the groups'
    # order, one block per venue — the plan's sell-ladder buy. Revision 8
    # (user ruling R2 2026-09-29) left it unchanged; the group lists are
    # the same rows' Remaining, unsplit and with covered units as the raw.
    all_entries = [
        e for g in ordered
        for e in list(g["rows"]) + g["multibuy_ores"]
    ]
    all_ores = [o for g in ordered for o in g["multibuy_ores"]]

    # "Outside the plan" (C14.4): a type the run does not hold, and a row
    # the plan builds — recorded, and stock for the next plan (R3).
    # Revision 4 (user ruling 2026-09-28): the batches of an unplanned
    # compressed ore the matcher refined are no ore line any more — they
    # are the raws' via lines, so they drop out of this count by type
    # (a raw the run does not hold is still outside: stock, A7). What an
    # ore keeps as its own line is the remainder short of one whole
    # reprocessing batch; the badge's title names it.
    refined_ores = {
        int(_row_value(line, "via_type_id"))
        for lines in purchases.values() for line in lines
        if _row_value(line, "via_type_id") is not None
    }
    outside_units = 0
    outside_names: list[str] = []
    outside_remainders: list[str] = []
    for type_id, lines in purchases.items():
        if type_id in in_plan:
            continue
        units = sum(int(line["quantity"]) for line in lines)
        outside_units += units
        outside_names.append(_type_name(ref, type_id))
        if type_id in refined_ores:
            outside_remainders.append(f"{units:,} {_type_name(ref, type_id)}")

    # B14: an ore whose outputs were worth nothing at plan time allocates
    # share 0.0 to every raw it covers, so its landed ISK sits in NO row
    # here. Name the amount rather than let it vanish from the total.
    orphan_ore_isk = sum(
        float(by_type[ore_id]["compressed_landed_isk"] or 0.0)
        for ore_id in ore_ids
        if by_type.get(ore_id) is not None
        and _row_value(by_type[ore_id], "compressed_landed_isk") is not None
        and not _ore_shares_any(by_type[ore_id])
    )
    rendered = [r for g in ordered for r in g["rows"]]
    names = _owner_names(conn)
    if esi_records is not None:
        # The refined-ore annotation reads the run's stored via lines — a
        # superseded run reads none (its figures are the plan alone).
        try:
            refined = (
                {} if superseded else buying.refined_ores(conn, index_run_id)
            )
        except Exception:  # noqa: BLE001 — the annotation is optional
            log.exception("reading the run's refined ores failed")
            refined = {}
        records = _records_from_esi(
            esi_records, names, ref, in_plan, structure_label,
            refined=refined,
            locations=_location_names(
                conn, ref,
                (getattr(r, "location_id", None) for r in esi_records),
            ),
        )
    else:
        records = _records_from_lines(
            purchases, names, ref, in_plan, structure_label
        )
    return dict(
        buy_groups=ordered,
        buy_summary={
            **totals,
            "rows": len(rendered),
            "rows_purchased": sum(1 for r in rendered if r["cell"].bought_qty),
            "units_required": sum(r["required"] for r in rendered),
            # Units of built rows' Required left out of the Required ISK.
            "units_built": sum(r["built_share"] for r in rendered),
            "rows_built": sum(1 for r in rendered if r["built_share"]),
            "units_on_hand": sum(r["on_hand"] for r in rendered),
            "units_remaining": sum(r["remaining"] for r in rendered),
            "on_hand_beyond": on_hand_beyond,
            "in_transit": sum(1 for r in rendered if r["in_transit"]),
            # An unpriced row's units count as 0 ISK in Required, On Hand
            # and Remaining, exactly as the Industry Jobs tab's buy total
            # treats them — the strip says so rather than reading low.
            "unpriced": sum(1 for r in rendered if r["missing_price"]),
            # B39: these count the rows this tab RENDERS, not the plan's
            # whole buy list — the ore rows are not in it.
            "split": sum(
                1 for r in rendered
                if r["plan_hub"] > 0 and r["plan_structure"] > 0
            ),
            "structure_only": sum(
                1 for r in rendered
                if r["plan_structure"] > 0 and r["plan_hub"] == 0
            ),
            "unsourced": sum(1 for r in rendered if r["unsourced"]),
            # User ruling 2026-12-20: what this plan counts on from the
            # special orders' build-ahead list ("To have ready by index
            # N") — on no row's Remaining and in no total of this tab.
            "ready_rows": len(bc.get("order_ready", ())),
            "ready_units": sum(_ready_qty(i) for i in bc.get("order_ready", ())),
            "ready_isk": sum(
                _ready_qty(i) * (i["price_snapshot"] or 0.0)
                for i in bc.get("order_ready", ())
            ),
            "compressed": len(ore_ids),
            "compressed_covered": len(bc["compressed_covered"]),
            "outside_units": outside_units,
            "outside_names": sorted(outside_names),
            "outside_remainders": sorted(outside_remainders),
            "unpriced_contract_items": sum(
                r["unpriced_items"] for r in records
            ),
            "not_costed": sum(1 for r in records if not r["costed"]),
            "orphan_ore_isk": orphan_ore_isk,
        },
        # The ESI update this plan read (the On Hand titles); `exact` is
        # False when it has been pruned and the plan's start stands in.
        stock_at=stock_at,
        stock_exact=stock_exact,
        multibuy_all={
            "hub": _multibuy_text(all_entries, "hub_qty"),
            "structure": _multibuy_text(all_entries, "structure_qty"),
            "items": sum(
                1 for e in all_entries
                if e["hub_qty"] > 0 or e["structure_qty"] > 0
            ),
            "ores": all_ores,
        },
        purchase_records=records,
        # A late ESI pull that adds a purchase to an executed run reprices
        # later runs' lagged inputs on the next read — the lag walk
        # computes on read.
        history_note=run["status"] == "complete",
        structure_label=structure_label,
        live=live,
        stale_since=stale_since,
        # The margin the Settings read NOW: it is not persisted on the run,
        # so the Required title names it as today's setting, never as the
        # one this plan used (review 2026-09-28).
        purchase_margin=settings_.input_purchase_margin,
        # m.item_button opens the shared deficit dialog from this tab too
        # (review B5: a bought-only row has no other "why this quantity"
        # anywhere in the app).
        final_ids=_final_ids(conn, rows),
        compressed=bc["compressed"],
        compressed_covered=bc["compressed_covered"],
        compressed_saving=(
            run["compressed_saving_isk"]
            if "compressed_saving_isk" in run.keys() else None
        ),
    )


def _chain_context(ref, items, hold_until=None) -> dict:
    """run_detail's Chain-tab derivations: the per-item status rows, their
    raw/manufactured/reacted/structure groupings, and the status counts.
    `hold_until` (user rulings 2026-10-31): {composite type_id: the words
    for when its live for-sale hold ends — holds.expiry_words}."""
    hold_until = hold_until or {}

    def display_category(item) -> str:
        return _display_category(
            ref,
            item["type_id"],
            item["group_id"],
            item["category_id"],
            item["category"],
        )

    chain_rows = [
        {
            "type_id": i["type_id"],
            "name": i["name"],
            "category": display_category(i),
            "group": i["category"],  # EVE group, e.g. "Jump Freighter"
            "group_id": i["group_id"],
            "depth": i["depth"],
            # One cycle's consumption at the jobs' own rounding (the
            # target basis since v1.27.1); the merged BOM figure on runs
            # planned before the column existed.
            "cycle_need": (
                i["cycle_need_qty"]
                if "cycle_need_qty" in i.keys() and i["cycle_need_qty"] is not None
                else i["merged_min_qty"]
            ),
            "target": i["target_stock_qty"],
            "on_hand": i["on_hand_qty"],
            # v1.29 revision 6 (ruling R3): the part of on_hand that is
            # the hangar's compressed ore reprocessed at the asserted
            # yields (inside on_hand — contract review A12); NULL on runs
            # planned before, and absent on a hand-built row.
            "on_hand_from_ore": (
                (i["on_hand_from_ore_qty"] or 0)
                if "on_hand_from_ore_qty" in i.keys()
                else 0
            ),
            "in_jobs": i["in_progress_qty"],
            # User rulings 2026-10-31: units of this composite's stock a
            # live for-sale hold hid from the plan (NULL before the
            # column) — and the part of them that came out of the
            # unrefined credit in flight, so each cell is annotated with
            # its own share (review #117); the rest came off the hangar.
            "held_for_sale": (
                (i["held_for_sale_qty"] or 0)
                if "held_for_sale_qty" in i.keys()
                else 0
            ),
            "held_from_credit": min(
                (i["held_for_sale_qty"] or 0) if "held_for_sale_qty" in i.keys() else 0,
                (i["held_from_credit_qty"] or 0) if "held_from_credit_qty" in i.keys() else 0,
            ),
            "held_until": hold_until.get(i["type_id"], ""),
            "deficit": i["deficit_qty"],
            "buildable": i["blueprint_id"] is not None,
            "activity_id": i["activity_id"],
            "alchemy_credit": i["alchemy_credit_qty"] or 0,
            "alchemy_route": bool(i["alchemy_for_type_id"]),
            "build_qty": i["recommended_build_qty"] or 0,
            "buy_qty": i["recommended_buy_qty"] or 0,
            "alchemy_out": i["alchemy_output_qty"] or 0,
            # v1.25: units covered by reprocessing compressed purchases
            # (pre-v1.25 rows have no column).
            "compressed_covered": (
                (i["compressed_covered_qty"] or 0)
                if "compressed_covered_qty" in i.keys()
                else 0
            ),
            "capacity_limited": bool(i["capacity_limited"]),
            # v1.26: units bought because the market beat the build cost
            # (pre-v1.26 rows have no column).
            "market_buy": (
                (i["market_buy_qty"] or 0)
                if "market_buy_qty" in i.keys()
                else 0
            ),
            # 2026-09-01: the section-header stats (slots, build/buy value)
            # read the same keys the Plan tab's rows carry.
            "jobs_allocated": i["jobs_allocated"] or 0,
            "recommended_build_qty": i["recommended_build_qty"] or 0,
            "recommended_buy_qty": i["recommended_buy_qty"] or 0,
            "price_snapshot": i["price_snapshot"],
        }
        for i in items
    ]

    def group_chain(rows) -> list:
        grouped: dict[str, list] = {}
        for row in rows:
            grouped.setdefault(row["category"], []).append(row)
        return sorted(
            grouped.items(),
            key=lambda e: (_CATEGORY_RANK.get(e[0], _UNRANKED), e[0]),
        )

    for x in chain_rows:
        x["status"] = _chain_status(x)
        x["short"] = _chain_short(x)
    chain_counts = {
        k: sum(1 for x in chain_rows if x["status"] == k)
        for k in ("covered", "buy", "build", "react", "alchemy")
    }
    # Unmet = the Plan tab's definition: deficit with no purchase
    # fallback, whether no jobs at all or only part of them.
    chain_counts["unmet"] = sum(
        1 for x in chain_rows if x["status"] == "unmet" or x["short"]
    )
    chain_mfg_rows = [
        x for x in chain_rows if x["buildable"] and x["activity_id"] == 1
    ]
    chain_reaction_rows = [
        x for x in chain_rows if x["buildable"] and x["activity_id"] == 11
    ]
    return dict(
        chain_rows=chain_rows,
        chain_raws=[x for x in chain_rows if not x["buildable"]],
        # Totals-strip stat only: the rows themselves sit in chain_mfg's
        # "Structure Components" group (2026-09-01).
        chain_struct=[
            x for x in chain_rows
            if x["group_id"] in config.STRUCTURE_COMPONENT_GROUPS
        ],
        chain_mfg=group_chain(chain_mfg_rows),
        chain_mfg_rows=chain_mfg_rows,
        chain_reactions=group_chain(chain_reaction_rows),
        chain_reaction_rows=chain_reaction_rows,
        chain_counts=chain_counts,
    )


def _final_ids(c, items) -> set:
    """The type ids the run pages treat as pipeline finals — the run's own
    depth-0 rows (a single-role final is never consumed, so its merged
    depth stays 0; deactivating the pipeline later must not demote its
    history) unioned with the live ACTIVE finals, which covers a dual-role
    final whose merged depth is >= 1 because another chain consumes it.
    m.item_button reads it for the deficit dialog's wording, so the Buy
    tab needs it as much as the Industry Jobs tab does (v1.29). A row a
    special order's hull was due on (order_qty, schema 16) reads as a
    final too: its units are this run's job, built whatever the stock."""
    return {i["type_id"] for i in items if i["depth"] == 0} | {
        row["final_product_type_id"]
        for row in c.execute(
            "SELECT final_product_type_id FROM pipeline WHERE is_active = 1"
        )
    } | {
        i["type_id"] for i in items
        if "order_qty" in i.keys() and i["order_qty"]
    }


def _final_margin_badges(c, ref, settings_, items) -> tuple[set, dict]:
    """(final_ids, final_net_margin) for run_detail. Finals badge
    (decision 2026-08-21): net proceeds after sell-side fees minus the
    integrated chain cost at plan-time prices. The chain cost is
    persisted per row since 2026-08-23 (savings is against the LANDED
    buy price); older rows recover it from the raw-price savings they
    were planned with (chain = price − savings), so history renders
    without replanning."""
    # Plan-time finals: the run's own depth-0 rows (a single-role final
    # is never consumed, so its merged depth stays 0 — deactivating the
    # pipeline later must not demote its history), unioned with the live
    # ACTIVE finals (covers dual-role finals, whose merged depth is >= 1
    # because another chain consumes them; matching the engine's rule
    # for current runs).
    final_ids = _final_ids(c, items)
    final_net_margin = {}
    for i in items:
        if (
            i["type_id"] in final_ids
            and i["price_snapshot"] is not None
            and i["build_savings_per_unit"] is not None
        ):
            chain_cost = (
                i["unit_chain_cost"]
                if i["unit_chain_cost"] is not None
                else i["price_snapshot"] - i["build_savings_per_unit"]
            )
            info = ref.type_info(i["type_id"])
            final_net_margin[i["type_id"]] = (
                costing.net_proceeds_per_hull(
                    i["price_snapshot"],
                    info.freight_volume,
                    settings_,
                    capital=costing.is_capital_priced(ref, i["type_id"]),
                    freight_exempt=costing.freight_out_exempt(i["type_id"]),
                )
                - chain_cost
            )
    return final_ids, final_net_margin


CLASS_LABELS = {
    "capital_ships": "Capital Ships",
    "t2_ships": "T2 Ships",
    "t1_ships": "T1 Ships",
    "basic_capital_components": "Basic Capital Components",
    "advanced_components": "Advanced Components",
    "structures": "Structures, Rigs & Components",
    "reactions": "Reactions",
    "other": "Everything Else",
    "invention": "Invention Lab",
    "copying": "Copy Lab",
}


def _form_number(form, key, cast=float):
    """Locale-tolerant numeric form field; raises ValueError with the field
    name so the route can flash which input was bad instead of 500ing."""
    raw = (form.get(key) or "").strip().replace(",", ".")
    try:
        return cast(raw)
    except ValueError:
        raise ValueError(key)


def _settings_save(c, form, alchemy_routes=None):
    """The settings POST body: parse ~40 numeric fields — a ValueError
    (carrying the field name) aborts before commit, so the caller can
    flash which input was bad and nothing is saved. `alchemy_routes`
    (schema 14): the composite ids of the alchemy routes the game data
    knows, so the blacklist grid can be read back; None (no game data)
    leaves the stored blacklist alone."""

    def pct_field(key: str) -> float:
        """Percentage input -> stored fraction (the form shows
        5 for a stored 0.05)."""
        return round(_form_number(form, key) / 100.0, 8)

    def int_field(key: str) -> int:
        # int("1.5") raises, matching the pre-helper strictness for
        # integer fields; the ValueError still names the field.
        return _form_number(form, key, int)

    # Review 2026-10-31 #127: switching Alchemy for Profit on, or freeing
    # a route from Never run, adds routes nobody has priced yet — say so.
    before = store.get_settings(c)
    before_profit = before.alchemy_for_profit and before.alchemy_enabled
    before_blocked = set(store.alchemy_blacklist(c))
    buffer = min(0.1, max(0.001, pct_field("buffer_pct")))
    margin = min(0.5, max(0.0, pct_field("purchase_margin_pct")))

    def basis_field(key: str) -> str:
        # v1.26: one pricing basis per market; an unknown value (an old
        # form, a hand-edited POST) keeps the ladder walk.
        value = form.get(key) or store.PRICE_BASIS_LADDER
        return value if value in store.PRICE_BASES else store.PRICE_BASIS_LADDER

    hub_basis = basis_field("hub_price_basis")
    structure_basis = basis_field("structure_price_basis")
    c.execute(
        "UPDATE settings SET input_purchase_margin = ?, "
        "stockpile_buffer = ?, "
        "max_run_duration_hours = ?, "
        "composite_reaction_extra_runs = ?, price_region_id = ?, "
        "price_source = ?, manufacturing_slots = ?, "
        "reaction_slots = ?, skill_industry = ?, "
        "skill_advanced_industry = ?, skill_reactions = ?, "
        "skill_adv_ship_construction = ?, "
        "skill_starship_engineering = ?, skill_science = ?, "
        "default_intermediate_me = ?, default_intermediate_te = ?, "
        "alchemy_enabled = ?, alchemy_reprocess_yield = ?, "
        "max_alchemy_jobs_per_type = ?, alchemy_for_profit = ?, "
        "skill_accounting = ?, skill_broker_relations = ?, "
        "standing_broker_faction = ?, standing_broker_corp = ?, "
        "freight_in_isk_per_m3 = ?, freight_out_isk_per_m3 = ?, "
        "capital_market_mode = ?, capital_structure_id = ?, "
        "capital_sales_tax = ?, capital_broker_rate = ?, "
        "capital_movement_cost_isk = ?, capital_scc_surcharge = ?, "
        "industry_scc_surcharge = ?, "
        "skill_outpost_construction = ?, "
        "count_fitted_stock = ?, "
        "structure_freight_in_isk_per_m3 = ?, structure_buy_enabled = ?, "
        "freight_in_default_isk_per_m3 = ?, "
        "skill_encryption = ?, "
        "t1_bpc_overbuild = ?, t2_bpc_overbuild = ?, "
        "compressed_minerals_enabled = ?, compressed_moon_enabled = ?, "
        "compressed_gas_enabled = ?, compressed_ore_yield = ?, "
        "compressed_gas_yield = ?, compressed_reprocess_tax = ?, "
        "hub_price_basis = ?, structure_price_basis = ? "
        "WHERE id = 1",
        (
            margin,
            buffer,
            max(1.0, _form_number(form, "duration")),
            max(0, int_field("extra_runs")),
            int_field("region"),
            # v1.26: the ESI side the hub refresh pulls follows the hub
            # basis (buy orders only under Max Buy Order).
            "buy" if hub_basis == store.PRICE_BASIS_MAX_BUY else "sell",
            max(0, int_field("mfg_slots")),
            max(0, int_field("reaction_slots")),
            min(5, max(0, int_field("skill_industry"))),
            min(5, max(0, int_field("skill_advanced_industry"))),
            min(5, max(0, int_field("skill_reactions"))),
            min(5, max(0, int_field("skill_adv_ship_construction"))),
            min(5, max(0, int_field("skill_starship_engineering"))),
            min(5, max(0, int_field("skill_science"))),
            min(10, max(0, int_field("intermediate_me"))),
            min(20, max(0, int_field("intermediate_te"))),
            1 if form.get("alchemy_enabled") else 0,
            min(1.0, max(0.0, pct_field("alchemy_yield_pct"))),
            max(0, int_field("max_alchemy_jobs")),
            1 if form.get("alchemy_for_profit") else 0,
            min(5, max(0, int_field("skill_accounting"))),
            min(5, max(0, int_field("skill_broker_relations"))),
            min(10.0, max(-10.0, _form_number(form, "standing_faction"))),
            min(10.0, max(-10.0, _form_number(form, "standing_corp"))),
            max(0.0, _form_number(form, "freight_in")),
            max(0.0, _form_number(form, "freight_out")),
            (
                form["capital_market_mode"]
                if form["capital_market_mode"] in ("cj6", "custom")
                else "cj6"
            ),
            (
                int_field("capital_structure_id")
                if (form.get("capital_structure_id") or "").strip()
                else None
            ),
            min(0.2, max(0.0, pct_field("capital_sales_tax_pct"))),
            min(0.2, max(0.0, pct_field("capital_broker_pct"))),
            max(0.0, _form_number(form, "capital_movement_cost")),
            min(0.2, max(0.0, pct_field("capital_scc_pct"))),
            min(0.2, max(0.0, pct_field("industry_scc_pct"))),
            min(5, max(0, int_field("skill_outpost_construction"))),
            1 if form.get("count_fitted_stock") else 0,
            (
                max(0.0, _form_number(form, "structure_freight_in"))
                if (form.get("structure_freight_in") or "").strip()
                else 0.0
            ),
            1 if form.get("structure_buy_enabled") else 0,
            # Revision 4 (user ruling 2026-09-28): the inbound rate of a
            # purchase at neither Jita 4-4 nor the structure market —
            # parsed like its structure sibling (blank → 0, never
            # negative).
            (
                max(0.0, _form_number(form, "freight_in_default"))
                if (form.get("freight_in_default") or "").strip()
                else 0.0
            ),
            min(5, max(0, int_field("skill_encryption"))),
            min(10.0, max(1.0, pct_field("t1_overbuild_pct"))),
            min(10.0, max(1.0, pct_field("t2_overbuild_pct"))),
            1 if form.get("compressed_minerals_enabled") else 0,
            1 if form.get("compressed_moon_enabled") else 0,
            1 if form.get("compressed_gas_enabled") else 0,
            min(1.0, max(0.0, pct_field("compressed_ore_yield_pct"))),
            min(1.0, max(0.0, pct_field("compressed_gas_yield_pct"))),
            min(0.5, max(0.0, pct_field("compressed_tax_pct"))),
            hub_basis,
            structure_basis,
        ),
    )
    # Security is chosen as a band (high/low/null) and stored as a
    # canonical status inside that band — free-form statuses proved
    # error-prone (a stored 2.1 silently read as highsec).
    band_status = {"high": 1.0, "low": 0.25, "null": -0.5}
    for cls in config.ITEM_CLASSES:
        structure = form.get(f"{cls}_structure") or None
        band = form.get(f"{cls}_security_band")
        if band not in band_status or (
            cls == "reactions" and band == "high"
        ):
            band = "low" if cls == "reactions" else "high"
        # Thukker tier: component classes + structures (XL Thukker
        # structure rig, standard leg) — config.THUKKER_CLASSES.
        tiers = (
            ("none", "t1", "t2", "thukker")
            if cls in config.THUKKER_CLASSES
            else ("none", "t1", "t2")
        )
        me_rig = form.get(f"{cls}_me_rig")
        te_rig = form.get(f"{cls}_te_rig")
        c.execute(
            "UPDATE class_setting SET structure_type_id = ?, "
            "security = ?, me_rig = ?, te_rig = ?, "
            "system_cost_index = ?, tax_rate = ? WHERE item_class = ?",
            (
                int(structure) if structure else None,
                band_status[band],
                me_rig if me_rig in tiers else "none",
                te_rig if te_rig in tiers else "none",
                max(0.0, pct_field(f"{cls}_index_pct")),
                max(0.0, pct_field(f"{cls}_tax_pct")),
                cls,
            ),
        )
    # Schema 14: the alchemy blacklist rides in the same form, one
    # checkbox per route (`alchemy_block_<composite id>`). Unchecked boxes
    # never post, so the hidden marker says the grid WAS rendered — a page
    # served before the game data was downloaded carries none, and must
    # not clear the list. Ids are kept to the routes that exist.
    if form.get("alchemy_blacklist_present") and alchemy_routes is not None:
        store.set_alchemy_blacklist(
            c,
            {
                composite_id
                for composite_id in alchemy_routes
                if form.get(f"alchemy_block_{composite_id}")
            },
        )
    c.commit()
    after = store.get_settings(c)
    freed = before_blocked - set(store.alchemy_blacklist(c))
    if after.alchemy_enabled and after.alchemy_for_profit and (
        not before_profit or freed
    ):
        flash(
            "settings saved — refresh prices before the next plan: Alchemy for "
            "Profit prices every route it may run, and a route whose inputs or "
            "composite have no cached price is skipped until then"
        )
    else:
        flash("settings saved")
    return redirect(url_for("settings"))


class LoginBroker:
    """PKCE verifiers held SERVER-SIDE, keyed by the SSO state value.

    They used to live in the Flask session cookie, which cannot work once
    the app runs in its own desktop window: RFC 8252 says a native app must
    send the user to their real browser for authorization, and the window
    and the browser are separate cookie jars. The callback would arrive
    carrying a state the browser's (empty) session could not match, and
    abort with "SSO state mismatch".

    Server-side, it no longer matters which browser finishes the flow. The
    app is a single local process serving one person, so a dict is the
    whole implementation; entries expire so an abandoned login does not
    linger.
    """

    TTL_SECONDS = 600

    def __init__(self):
        self._lock = threading.Lock()
        self._pending: dict[str, tuple[str, float]] = {}
        self._completed = 0
        self._character: str | None = None
        self._error: str | None = None

    def begin(self, state: str, verifier: str) -> None:
        with self._lock:
            self._expire()
            self._error = None
            self._pending[state] = (verifier, time.monotonic())

    def take(self, state: str) -> str | None:
        """One-shot: a state is redeemable exactly once."""
        with self._lock:
            self._expire()
            entry = self._pending.pop(state, None)
        return entry[0] if entry else None

    def succeeded(self, character: str) -> None:
        with self._lock:
            self._completed += 1
            self._character = character
            self._error = None

    def failed(self, message: str) -> None:
        with self._lock:
            self._error = message

    def status(self) -> dict:
        with self._lock:
            self._expire()
            return {
                "waiting": bool(self._pending),
                "completed": self._completed,
                "character": self._character,
                "error": self._error,
            }

    def _expire(self) -> None:
        cutoff = time.monotonic() - self.TTL_SECONDS
        for state, (_verifier, started) in list(self._pending.items()):
            if started < cutoff:
                del self._pending[state]


# The largest tracker.json the jEveAssets import reads (review 2026-12-05).
_TRACKER_MAX_BYTES = 64 * 1024 * 1024


def _persistent_secret() -> str:
    """Stable session secret across restarts (a per-process random one
    invalidated every session — and broke in-flight SSO logins whenever
    the debug reloader fired mid-login).

    This runs from create_app(), before any route exists, so it must never
    raise: an unwritable data directory would otherwise kill a packaged
    build during construction — and a windowed build has no console to
    show the traceback in, so the user just sees a window that never
    opens. Falling back to a process-random secret costs only that
    sessions reset when Magoo restarts."""
    path = config.DATA_DIR / "secret_key"
    try:
        # Review 2026-12-05: read bytes and accept only what this function
        # writes (token_hex). read_text() decoded with the locale codec, so
        # a damaged file raised UnicodeDecodeError out of create_app() on
        # every launch, and a zero-filled one became an all-NUL secret. A
        # damaged file now falls through and is rewritten.
        secret = path.read_bytes().decode("ascii", "ignore").strip()
        if re.fullmatch(r"[0-9a-f]{32,}", secret):
            return secret
    except (OSError, ValueError):
        pass
    secret = pysecrets.token_hex(32)
    try:
        config.DATA_DIR.mkdir(parents=True, exist_ok=True)
        path.write_text(secret)
    except OSError as exc:
        logging.getLogger(__name__).warning(
            "cannot persist the session secret to %s (%s) — logins will not "
            "survive a restart", path, exc
        )
    return secret


def create_app() -> Flask:
    app = Flask(__name__)
    app.secret_key = os.environ.get("MAGOO_SECRET") or _persistent_secret()

    # The app binds to loopback but has no CSRF tokens: any web page could
    # otherwise drive-by POST to http://127.0.0.1:5000 (cross-site POST —
    # e.g. /pipelines/clear), and DNS rebinding defeats the loopback bind
    # because the dev server accepts any Host. Browsers always send Origin
    # on cross-site POSTs; same-origin fetch/form POSTs carry a loopback
    # Origin and pass. /sso/callback is a GET and unaffected.
    # Review 2026-12-05: the Origin's PORT must be this server's too — a
    # page served from another loopback port (a dev server, another local
    # tool) is a different origin and must not post here either.
    _LOCAL = ("127.0.0.1", "localhost", "::1")

    @app.before_request
    def _local_only():
        try:
            here = urlsplit("//" + request.host)
            host, port = here.hostname, here.port  # strips [::1] brackets
        except ValueError:
            abort(403)
        if host not in _LOCAL:
            abort(403)
        if request.method == "POST":
            origin = request.headers.get("Origin")
            if origin:
                try:
                    there = urlsplit(origin)
                    same = there.hostname in _LOCAL and there.port == port
                except ValueError:  # a port that is not a number
                    same = False
                if not same:
                    abort(403)

    @app.errorhandler(sqlite3.OperationalError)
    def _db_busy(exc):
        # A write during a long SDE import would otherwise stall out the
        # 30s busy timeout and raw-500 with "database is locked".
        if "locked" not in str(exc):
            raise exc
        flash(
            "database is busy — an SDE import may be running; try again "
            "in a minute (nothing was saved)"
        )
        return redirect(request.referrer or url_for("dashboard"))

    @app.errorhandler(RuntimeError)
    def _runtime_error(exc):
        # Review 2026-09-05: store.ensure_schema refuses a database written
        # by a NEWER build with a RuntimeError whose message tells the user
        # exactly what to do (install the latest release) — but it fired
        # inside conn(), before any template could render, so a packaged
        # user saw a bare "Internal Server Error". Render the message on a
        # plain page instead. Deliberately no template: base.html's
        # context processor opens the database, which would raise again.
        # Still a 500 — the request genuinely failed and nothing was saved.
        log.error("request failed: %s", exc)
        message = escape(str(exc))
        return (
            "<!doctype html><title>Magoo — cannot continue</title>"
            "<body style=\"font-family:system-ui,sans-serif;max-width:40rem;"
            "margin:3rem auto;padding:0 1rem;line-height:1.5\">"
            "<h1 style=\"font-size:1.3rem\">Magoo cannot continue</h1>"
            f"<p>{message}</p>"
            "<p style=\"color:#666\">Nothing was changed. Close this window "
            "after reading the message above.</p></body>",
            500,
            {"Content-Type": "text/html; charset=utf-8"},
        )

    # -- per-request database handles -----------------------------------

    # ensure_schema is not read-only (INSERT OR IGNORE seeds), so during a
    # background SDE import — whose single transaction holds the write
    # lock for minutes — running it per request would stall every page
    # ~30s into the "database is busy" flash. Ensure once per app per DB
    # path instead; reads then keep flowing off the old WAL snapshot.
    # The lock serializes the first-ever requests: two at once on a
    # brand-new DB used to race their schema writes into an instant
    # "database is locked" flash on the very first page a user sees.
    schema_ready: set[str] = set()
    schema_lock = threading.Lock()

    def conn():
        if "conn" not in g:
            g.conn = store.connect()
            if str(config.DB_PATH) not in schema_ready:
                with schema_lock:
                    if str(config.DB_PATH) not in schema_ready:
                        store.ensure_schema(
                            g.conn, profile=store.FIRST_RUN_PROFILE
                        )
                        schema_ready.add(str(config.DB_PATH))
                        # An installed build's reference tables can
                        # predate this version (v1.25 reads
                        # ref_compressible / portion_size, which a
                        # v1.24 import never wrote): re-import the
                        # game data now — from the cached archive
                        # when there is one — rather than leave the
                        # feature silently inert behind an "already
                        # up to date" button.
                        if sdeimport.ref_schema_outdated(g.conn):
                            log.info(
                                "reference tables predate this version "
                                "— re-importing the game data"
                            )
                            sde_job.start()
        return g.conn

    def ref():
        if "ref" not in g:
            g.ref = Refdata(conn())
        return g.ref

    def sde_ready() -> bool:
        """False on a fresh install: the ref_* tables exist only after the
        first SDE import, so pages must not join against them before then."""
        return ref().sde_build() is not None

    # -- background SDE import (the dashboard's Download button) ---------

    logins = LoginBroker()
    app.extensions["sso_logins"] = logins

    @app.get("/magoo/health")
    def magoo_health():
        """Identity probe for the launcher: if Magoo already owns the
        port, open a window onto the running instance instead of
        starting a second server. Deliberately DB-free, so it still
        answers while a long SDE import holds the write lock."""
        # pid, not port: the caller already knows which port it probed, and
        # reporting config.DEFAULT_PORT here would lie whenever --port moved
        # the server. pid is what actually helps when something is wedged.
        return jsonify(app="magoo", version=__version__, pid=os.getpid())

    def _after_sde_import():
        """Worker-thread hook (its own connection): re-derive the invention
        pipelines' materialised runs/ME/TE from the new build (review
        2026-09-01)."""
        c = store.connect()
        try:
            n = engine.rematerialize_invention(c, Refdata(c))
            if n:
                log.info(
                    "re-materialised %d invention pipeline(s) for the new "
                    "SDE build",
                    n,
                )
        except Exception:  # never let a hook wedge the import status
            log.exception("post-import invention re-materialisation failed")
        finally:
            c.close()

    sde_job = sdeimport.ImportJob(on_imported=_after_sde_import)
    app.extensions["sde_import"] = sde_job

    def sde_job_view() -> dict:
        status = sde_job.status()
        status["message"] = _sde_message(status)
        return status

    @app.post("/sde/import")
    def sde_import_start():
        # No sde_ready() guard on purpose: with a build already imported
        # this is the "check for updates" path (run_import no-ops when
        # the build is unchanged and its tables are current; a build
        # that predates this version is imported again).
        if sde_job.start():
            flash(
                "game data download started — progress shows on the "
                "dashboard checklist"
            )
        else:
            flash("a game data download is already running")
        return redirect(url_for("dashboard"))

    @app.get("/sde/status")
    def sde_status():
        # Deliberately DB-free: while the import transaction holds the
        # write lock, touching sqlite would stall this poll ~30s (see
        # conn() above), and _db_busy would turn it into an HTML 302.
        return jsonify(sde_job_view())

    @app.teardown_appcontext
    def close_db(_exc):
        db = g.pop("conn", None)
        g.pop("ref", None)
        if db is not None:
            try:
                # Keeps the -wal empty at rest so OneDrive's non-atomic
                # sync can't pair a mismatched sqlite/-wal. The short
                # timeout keeps teardown snappy when a long request (a
                # plan, an import) holds the write lock — the WAL drains
                # on the next idle teardown instead.
                db.execute("PRAGMA busy_timeout = 100")
                db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.OperationalError:
                pass
            db.close()

    @app.template_filter("isk")
    def isk(value):
        return f"{value:,.0f}" if value is not None else "—"

    @app.template_filter("qty")
    def qty(value):
        return f"{value:,}" if value is not None else "—"

    @app.template_filter("isk_unit")
    def isk_unit(value):
        """A UNIT price at full precision (v1.29 Buy tab): `isk` rounds to
        whole ISK, which renders a mineral at 4.87 and one at 5.02 alike —
        and telling those apart is what that tab is for. Tooltips only:
        the visible cell stays abbreviated (the Full-Figure Rule)."""
        return f"{value:,.2f}" if value is not None else "—"

    app.add_template_filter(isk_sig, "isk4")

    @app.template_filter("isk_short")
    def isk_short(value):
        """Abbreviated ISK for dense tables: 2.81B / 741.3M / 12.5K.
        Full figure belongs in a title= next to it."""
        if value is None:
            return "—"
        sign = "−" if value < 0 else ""
        v = abs(value)
        for unit, div in (("B", 1e9), ("M", 1e6), ("K", 1e3)):
            if v >= div:
                n = v / div
                return f"{sign}{n:,.2f}{unit}" if n < 100 else f"{sign}{n:,.1f}{unit}"
        return f"{sign}{v:,.0f}"

    # Section-header stats (2026-09-01): every job-table h2/h3 on Plan,
    # Chain and the Slot Planner reads "N items, S slots, X ISK" via the
    # _macros job_stats / buy_stats macros; these are their reducers.
    @app.template_filter("slots")
    def slots(rows):
        """Job slots a section's rows occupy — the jobs to run now
        (v1.27.1: the install check's figure where a row carries one)."""
        return sum(_jobs_to_run(r) for r in rows)

    @app.template_filter("build_value")
    def build_value(rows):
        """Σ build qty × unit price over a job-table section — the same
        price snapshot the Buy list prices from, so the figures reconcile
        across sections; the build qty is what the jobs to run now build
        (v1.27.1). Unpriced rows contribute 0 (the macro says so)."""
        return sum(
            _build_qty_to_run(r) * (r["price_snapshot"] or 0) for r in rows
        )

    @app.template_filter("buy_value")
    def buy_value(rows):
        """Σ buy qty × unit price — build_value's buy-side twin."""
        return sum(
            (r["recommended_buy_qty"] or 0) * (r["price_snapshot"] or 0)
            for r in rows
        )

    @app.template_filter("unpriced")
    def unpriced(rows):
        return sum(1 for r in rows if r["price_snapshot"] is None)

    @app.template_filter("pct")
    def pct(fraction):
        """Stored fraction -> percentage text for a form value: 0.05 -> 5,
        0.0025 -> 0.25, 0.01186 -> 1.186. Trailing zeros trimmed."""
        if fraction is None:
            return ""
        text = f"{fraction * 100:.4f}".rstrip("0").rstrip(".")
        return text or "0"

    @app.template_filter("age")
    def age(timestamp):
        """ISO timestamp -> '41m' / '2h 14m' / '3d 5h'; '—' for None.
        Naive timestamps are UTC (ESI snapshots store them that way)."""
        seconds = _age_seconds(timestamp)
        if seconds is None:
            return "—"
        m = int(seconds // 60)
        if m < 60:
            return f"{m}m"
        h, m = divmod(m, 60)
        if h < 48:
            return f"{h}h {m:02d}m"
        d, h = divmod(h, 24)
        return f"{d}d {h}h"

    def _age_seconds(timestamp):
        if not timestamp:
            return None
        try:
            t = datetime.fromisoformat(str(timestamp))
        except ValueError:
            return None
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        return max(0.0, (datetime.now(timezone.utc) - t).total_seconds())

    @app.template_filter("hours")
    def hours(seconds):
        return f"{seconds / 3600:.1f}h" if seconds else "—"

    @app.template_filter("span")
    def span(hours_):
        """Job time in HOURS -> '40m' / '5h 20m' / '3d 5h'; '—' for None."""
        if hours_ is None:
            return "—"
        minutes = int(round(hours_ * 60))
        if minutes < 60:
            return f"{minutes}m"
        h, m = divmod(minutes, 60)
        if h < 48:
            return f"{h}h {m:02d}m"
        d, h = divmod(h, 24)
        return f"{d:,}d {h}h"

    STALE_SECONDS = 24 * 3600

    @app.template_filter("stale")
    def stale(timestamp):
        """The one freshness threshold, shared by the nav cluster and the
        dashboard pills: missing or older than STALE_SECONDS."""
        seconds = _age_seconds(timestamp)
        return seconds is None or seconds > STALE_SECONDS

    def nav_status():
        """Cheap freshness cluster for the nav bar: ESI snapshot age, price
        cache age, SDE build, corp wallet. Two small queries + one lookup;
        never loads the snapshot JSON."""
        c = conn()
        snap = c.execute(
            "SELECT fetched_at, corporation_isk FROM esi_snapshot "
            "ORDER BY snapshot_id DESC LIMIT 1"
        ).fetchone()
        settings_ = store.get_settings(c)
        _n, prices_at = market.price_cache_state(
            c, settings_.price_region_id, settings_.price_source
        )
        esi_age = _age_seconds(snap["fetched_at"]) if snap else None
        px_age = _age_seconds(prices_at)
        return {
            "esi_at": snap["fetched_at"] if snap else None,
            "esi_stale": esi_age is None or esi_age > STALE_SECONDS,
            "prices_at": prices_at,
            "prices_stale": px_age is None or px_age > STALE_SECONDS,
            "corp_isk": snap["corporation_isk"] if snap else None,
            "sde_build": ref().sde_build(),
        }

    @app.context_processor
    def globals_():
        # magoo_version is a plain constant, deliberately not folded into
        # nav_status() — that runs two DB queries on every render and the
        # version costs nothing.
        return {
            "CLASS_LABELS": CLASS_LABELS,
            "nav_status": nav_status,
            "magoo_version": __version__,
            "update_banner": _update_banner,
        }

    def _update_banner():
        """Stored state only — never the network, so no page render waits on
        GitHub. The refresh happens on a worker thread."""
        try:
            return update.banner(conn())
        except sqlite3.Error:
            return None

    @app.post("/update/dismiss")
    def update_dismiss():
        version = request.form.get("version", "")
        if version:
            update.dismiss(conn(), version)
        return redirect(request.referrer or url_for("dashboard"))

    update_checked = threading.Event()

    @app.before_request
    def _kick_update_check():
        """Once per process, after the app is actually serving. Never blocks
        the request: the work happens on its own thread with its own
        connection."""
        if update_checked.is_set() or app.config.get("TESTING"):
            return
        update_checked.set()
        update.refresh_in_background(store.connect)


    # -- dashboard ------------------------------------------------------

    @app.route("/")
    def dashboard():
        c = conn()
        runs = _mark_superseded(
            c.execute(
                "SELECT * FROM index_run ORDER BY index_run_id DESC LIMIT 10"
            ).fetchall()
        )
        state = store.latest_esi_snapshot(c)
        settings_ = store.get_settings(c)
        return render_template(
            "dashboard.html",
            price_state=market.price_cache_state(
                c, settings_.price_region_id, settings_.price_source
            ),
            structure_price_state=market.structure_cache_state(
                c, settings_.structure_market()
            ),
            structure_label=settings_.structure_market_label(),
            sde_build=ref().sde_build(),
            sde_outdated=sdeimport.ref_schema_outdated(c),
            sde_job=sde_job_view(),
            pipelines=(
                c.execute(
                    "SELECT p.*, t.name AS product_name FROM pipeline p "
                    "JOIN ref_type t ON t.type_id = p.final_product_type_id "
                    "ORDER BY p.pipeline_id"
                ).fetchall()
                if sde_ready()
                else []
            ),
            characters=store.pool_characters(c),
            corps=c.execute(
                "SELECT * FROM esi_corp ORDER BY corporation_name"
            ).fetchall(),
            runs=runs,
            esi_state=state,
            # ?setup=1 (the Settings page links here) shows the first-run
            # checklist even after runs exist — a setup health check.
            show_setup=request.args.get("setup") == "1",
        )

    # -- pipelines ------------------------------------------------------

    def _parse_pipeline_line(
        line: str,
    ) -> tuple[str, int, int | None, int, int] | None:
        """One pasted row -> (name, qty, runs_per_bpc, me, te). Excel pastes
        tab-separated columns: product, quantity, runs/BPC, ME, TE. Trailing
        columns may be omitted, and an interior tab/comma column may be
        left blank (runs/BPC -> uncapped, ME/TE -> None, which the caller
        resolves: 0 for ships, the intermediate defaults for other
        products — v1.9). Comma- and space-separated rows work too (name
        may contain spaces)."""
        line = line.strip()
        if not line:
            return None
        if "\t" in line:
            fields = [f.strip() for f in line.split("\t")]
        elif "," in line:
            fields = [f.strip() for f in line.split(",")]
        else:
            tokens = line.split()
            numbers = []
            while tokens and tokens[-1].isdigit() and len(numbers) < 4:
                numbers.insert(0, tokens.pop())
            fields = [" ".join(tokens)] + numbers
        # Review 2026-09-05: only TRAILING empties are dropped. An empty
        # INTERIOR column is an omitted value in its own position — an
        # Excel row with a blank runs/BPC cell pastes as
        # "Ishtar\t40\t\t4\t8", and collapsing the blank used to shift ME
        # 4 into runs/BPC and TE 8 into ME. (The space-separated branch
        # never produces empties: it takes trailing digits only.)
        while fields and fields[-1] == "":
            fields.pop()
        if len(fields) < 2 or len(fields) > 5:
            raise ValueError(line)
        name, *numbers = fields
        if (
            not name
            or numbers[0] == ""
            or not all(n == "" or n.isdigit() for n in numbers)
        ):
            raise ValueError(line)

        def column(k: int) -> int | None:
            return (
                int(numbers[k])
                if len(numbers) > k and numbers[k] != ""
                else None
            )

        qty = int(numbers[0])
        runs_bpc = column(1)
        me = column(2)
        te = column(3)
        if (
            qty < 1
            or (runs_bpc is not None and runs_bpc < 1)
            or (me is not None and me > 10)
            or (te is not None and te > 20)
        ):
            raise ValueError(line)
        return name, qty, runs_bpc, me, te

    def _paste_default_me_te(final_id, settings_) -> tuple[int, int]:
        """The paste-contract ME/TE for a final with no explicit pin: ships
        0/0; any other product — structures, rigs, components, which often
        double as intermediates of other chains — the intermediate
        defaults, so an ME0 pin never leaks into every chain that consumes
        it (v1.9). The one home for the rule (review 2026-09-01: the
        paste, invention-off and the inline ME/TE edit each restated it)."""
        if ref().type_info(final_id).category_id == config.CATEGORY_SHIP:
            return 0, 0
        return (
            settings_.default_intermediate_me,
            settings_.default_intermediate_te,
        )

    def _pipeline_invention_context(c, rows) -> dict[int, dict]:
        """Per-pipeline invention context for the Pipelines page (v1.22):
        present for every invention-capable final (any source count since
        2026-08-31 — multi-source finals get a source select for the
        relic tier or T1 BPO). Carries just what the selects need — the
        option lists, the current choices, and the source name for the
        tooltip. (The nine-option economics comparison that used to
        render below each row was removed 2026-08-31 — user request; since
        2026-09-05 the row's compare button fetches the full source ×
        decryptor comparison into a dialog on demand — pipeline_compare.)"""
        if not rows or not sde_ready():
            return {}
        options = [
            {"value": str(d.type_id), "label": d.name}
            for d in ref().decryptors()
        ]
        options.insert(0, {"value": "none", "label": "No decryptor"})
        ctx: dict[int, dict] = {}
        for p in rows:
            sources = ref().invention_sources_for_product(
                p["final_product_type_id"]
            )
            chosen = ref().invention_source_for_product(
                p["final_product_type_id"],
                p["invention_source_blueprint_id"],
            )
            stale = bool(p["use_invention"]) and (
                costing.resolve_invention(ref(), p) is None
            )
            if not sources or stale:
                if p["use_invention"]:
                    # Stale config (SDE drift removed the sources, the
                    # stored source choice or the decryptor no longer
                    # resolves — costing.resolve_invention, the one rule):
                    # planning/costing already fall back to bpc_cost_isk,
                    # but the Off control must stay reachable or the
                    # materialized runs/ME/TE are stuck (v1.22 review).
                    ctx[p["pipeline_id"]] = {
                        "stale": True,
                        "options": [],
                        "sources": [],
                        "current": (
                            str(p["decryptor_type_id"])
                            if p["decryptor_type_id"]
                            else "none"
                        ),
                        "t1_name": None,
                    }
                continue
            # Shown source: the stored choice, else the highest-probability
            # one (Intact first) — the select's default, so a plain
            # decryptor change always posts a valid source.
            shown = chosen or sources[0]
            ctx[p["pipeline_id"]] = {
                "options": options,
                "sources": (
                    [
                        {
                            "value": str(s.t1_blueprint_id),
                            "label": ref().type_info(s.t1_blueprint_id).name,
                        }
                        for s in sources
                    ]
                    if len(sources) > 1
                    else []
                ),
                "current_source": str(shown.t1_blueprint_id),
                "current": (
                    (
                        str(p["decryptor_type_id"])
                        if p["decryptor_type_id"]
                        else "none"
                    )
                    if p["use_invention"]
                    else "off"
                ),
                "t1_name": ref().type_info(shown.t1_blueprint_id).name,
            }
        return ctx

    @app.route("/pipelines", methods=["GET", "POST"])
    def pipelines():
        c = conn()
        if request.method == "POST":
            if not sde_ready():
                flash(
                    "download the game data first (dashboard checklist) — "
                    "the parser needs blueprint data to recognize products"
                )
                return redirect(url_for("pipelines"))
            settings_ = store.get_settings(c)
            existing = {
                row["final_product_type_id"]: row["use_invention"]
                for row in c.execute(
                    "SELECT final_product_type_id, use_invention FROM pipeline"
                )
            }
            added, updated, errors = [], [], []
            invention_kept = []
            for line in request.form["products"].splitlines():
                try:
                    parsed = _parse_pipeline_line(line)
                except ValueError:
                    errors.append(f"can't parse: {line.strip()!r}")
                    continue
                if parsed is None:
                    continue
                name, qty, runs_bpc, me, te = parsed
                try:
                    type_id = ref().type_id(name)
                except KeyError:
                    errors.append(f"unknown item: {name!r}")
                    continue
                # Lookup is case-insensitive; store and report the
                # canonical name so 'astrahus' becomes the Astrahus row.
                name = ref().type_info(type_id).name
                blueprint = ref().blueprint_for_product(type_id)
                if blueprint is None:
                    errors.append(f"{name}: no blueprint — not buildable")
                    continue
                # Omitted ME/TE take the paste-contract defaults.
                default_me, default_te = _paste_default_me_te(type_id, settings_)
                if me is None:
                    me = default_me
                if te is None:
                    te = default_te
                if type_id in existing:
                    if existing[type_id]:
                        # v1.22: an invention pipeline's runs/ME/TE are
                        # materialized from the invention math — the paste
                        # updates the quantity only, never the overrides.
                        c.execute(
                            "UPDATE pipeline SET output_qty_per_run = ?, "
                            "modified_at = datetime('now') "
                            "WHERE final_product_type_id = ?",
                            (qty, type_id),
                        )
                        updated.append(name)
                        invention_kept.append(name)
                        continue
                    # Re-pasting the sheet updates the row in place.
                    c.execute(
                        "UPDATE pipeline SET output_qty_per_run = ?, "
                        "runs_per_bpc = ?, modified_at = datetime('now') "
                        "WHERE final_product_type_id = ?",
                        (qty, runs_bpc, type_id),
                    )
                    updated.append(name)
                else:
                    c.execute(
                        "INSERT INTO pipeline (name, final_product_type_id, "
                        "output_qty_per_run, runs_per_bpc) VALUES (?, ?, ?, ?)",
                        (name, type_id, qty, runs_bpc),
                    )
                    existing[type_id] = 0
                    added.append(name)
                store.set_blueprint_setting(c, blueprint.blueprint_id, me, te)
            c.commit()
            if added:
                flash(f"added {len(added)} pipeline(s): {', '.join(added)}")
            if updated:
                flash(f"updated {len(updated)}: {', '.join(updated)}")
            if invention_kept:
                flash(
                    f"{len(invention_kept)} invention pipeline(s) kept their "
                    f"computed runs/ME/TE (pasted values ignored): "
                    f"{', '.join(invention_kept)}"
                )
            for error in errors:
                flash(error)
            return redirect(url_for("pipelines"))
        rows = (
            c.execute(
                "SELECT p.*, t.name AS product_name, "
                "bs.me_level, bs.te_level FROM pipeline p "
                "JOIN ref_type t ON t.type_id = p.final_product_type_id "
                "LEFT JOIN ref_blueprint b ON b.product_id = "
                "  p.final_product_type_id AND b.activity_id = 1 "
                "LEFT JOIN blueprint_setting bs ON bs.blueprint_id = "
                "  b.blueprint_id "
                "ORDER BY p.pipeline_id"
            ).fetchall()
            if sde_ready()
            else []
        )
        return render_template(
            "pipelines.html",
            sde_ready=sde_ready(),
            pipelines=rows,
            invention=_pipeline_invention_context(c, rows),
        )

    @app.post("/pipelines/<int:pipeline_id>/toggle")
    def pipeline_toggle(pipeline_id):
        c = conn()
        c.execute(
            "UPDATE pipeline SET is_active = 1 - is_active, "
            "modified_at = datetime('now') WHERE pipeline_id = ?",
            (pipeline_id,),
        )
        c.commit()
        return redirect(url_for("pipelines"))

    def _delete_pipeline_rows(c, pipeline_id):
        # The final's ME/TE pin was written by the paste for THIS pipeline;
        # drop it with the pipeline so a stale pin cannot keep governing the
        # blueprint wherever it appears as an intermediate (v1.9).
        row = c.execute(
            "SELECT final_product_type_id FROM pipeline WHERE pipeline_id = ?",
            (pipeline_id,),
        ).fetchone()
        if row is not None:
            blueprint = ref().blueprint_for_product(row["final_product_type_id"])
            if blueprint is not None:
                c.execute(
                    "DELETE FROM blueprint_setting WHERE blueprint_id = ?",
                    (blueprint.blueprint_id,),
                )
        c.execute(
            "DELETE FROM index_run_item_pipeline WHERE pipeline_id = ?",
            (pipeline_id,),
        )
        c.execute(
            "DELETE FROM index_run_invention WHERE pipeline_id = ?",
            (pipeline_id,),
        )
        c.execute(
            "DELETE FROM finished_batch WHERE pipeline_id = ?", (pipeline_id,)
        )
        c.execute("DELETE FROM pipeline WHERE pipeline_id = ?", (pipeline_id,))

    @app.post("/pipelines/<int:pipeline_id>/delete")
    def pipeline_delete(pipeline_id):
        c = conn()
        _delete_pipeline_rows(c, pipeline_id)
        c.commit()
        flash("pipeline deleted")
        return redirect(url_for("pipelines"))

    @app.post("/pipelines/clear")
    def pipelines_clear():
        c = conn()
        ids = [row["pipeline_id"] for row in c.execute("SELECT pipeline_id FROM pipeline")]
        for pipeline_id in ids:
            _delete_pipeline_rows(c, pipeline_id)
        c.commit()
        flash(f"cleared {len(ids)} pipeline(s)")
        return redirect(url_for("pipelines"))

    @app.post("/pipelines/<int:pipeline_id>/bpc_cost")
    def pipeline_bpc_cost(pipeline_id):
        c = conn()
        try:
            bpc_cost = max(0.0, _form_number(request.form, "bpc_cost"))
        except ValueError as exc:
            # Inline fetch() save: a flash would be consumed invisibly by
            # the redirected response while the tick shows "saved" — a
            # 422 makes inlineSave surface the error instead.
            return (f"invalid number in {exc} — nothing was saved", 422)
        c.execute(
            "UPDATE pipeline SET bpc_cost_isk = ?, "
            "modified_at = datetime('now') WHERE pipeline_id = ?",
            (bpc_cost, pipeline_id),
        )
        c.commit()
        return redirect(url_for("pipelines"))

    @app.post("/pipelines/<int:pipeline_id>/invention")
    def pipeline_invention(pipeline_id):
        """v1.22: set (or clear) a pipeline's invention choice. Enabling
        MATERIALIZES the derived values — runs_per_bpc on the pipeline and
        the invented ME/TE on the T2 manufacturing blueprint's
        blueprint_setting — so the planning path is untouched; disabling
        restores the paste-contract defaults (a custom researched ME/TE
        needs a re-paste — leftovers like ME 4 / TE 14 would silently
        misprice a bought-BPC pipeline)."""
        c = conn()
        pipeline = c.execute(
            "SELECT * FROM pipeline WHERE pipeline_id = ?", (pipeline_id,)
        ).fetchone()
        if pipeline is None:
            abort(404)
        choice = (request.form.get("decryptor") or "off").strip()
        final_id = pipeline["final_product_type_id"]
        if choice == "off":
            if not pipeline["use_invention"]:
                # Reachable since the source select exists (changing it
                # posts decryptor=off): running the restore UPDATE here
                # would NULL the user's manual runs_per_bpc (the stash is
                # empty while off).
                flash(
                    "invention is already off — pick a decryptor option "
                    "to enable it"
                )
                return redirect(url_for("pipelines"))
            # SET right-hand sides read the OLD row: runs_per_bpc gets the
            # stashed manual value back in the same statement.
            c.execute(
                "UPDATE pipeline SET runs_per_bpc = manual_runs_per_bpc, "
                "manual_runs_per_bpc = NULL, use_invention = 0, "
                "decryptor_type_id = NULL, "
                "invention_source_blueprint_id = NULL, "
                "modified_at = datetime('now') WHERE pipeline_id = ?",
                (pipeline_id,),
            )
            blueprint = ref().blueprint_for_product(final_id)
            if blueprint is not None:
                me, te = _paste_default_me_te(final_id, store.get_settings(c))
                store.set_blueprint_setting(c, blueprint.blueprint_id, me, te)
            c.commit()
            flash(
                "invention off — runs/BPC restored; ME/TE reset to paste "
                "defaults (re-paste the row to restore custom values)"
            )
            return redirect(url_for("pipelines"))
        sources = ref().invention_sources_for_product(final_id)
        if not sources:
            flash(
                f"{pipeline['name']} is not invention-capable — "
                "nothing was saved"
            )
            return redirect(url_for("pipelines"))
        if len(sources) == 1:
            source, chosen_id = sources[0], None  # column stays NULL = auto
        else:
            # Multi-source (T3 relic tiers, or several T1 BPOs): the form
            # must name a valid source. The select defaults to the
            # highest-probability one, so a plain decryptor change always
            # posts one.
            try:
                chosen_id = int((request.form.get("source") or "").strip())
            except ValueError:
                chosen_id = None
            source = next(
                (s for s in sources if s.t1_blueprint_id == chosen_id), None
            )
            if source is None:
                flash("pick an invention source — nothing was saved")
                return redirect(url_for("pipelines"))
        decryptor = None
        if choice != "none":
            try:
                decryptor = ref().decryptor(int(choice))
            except ValueError:
                decryptor = None
            if decryptor is None:
                flash("unknown decryptor — nothing was saved")
                return redirect(url_for("pipelines"))
        # Materialise the choice (runs/BPC, ME/TE pin, the runs stash) —
        # the same write the post-import re-derivation uses.
        me, te, runs = engine.materialize_invention(
            c, ref(), pipeline_id, source, decryptor, chosen_id
        )
        c.commit()
        chance = costing.invention_chance(
            ref(), store.get_settings(c), source, decryptor
        )
        info = ref().type_info(final_id)
        # Batch wording only where _size_jobs batches: exact-quantity ship
        # groups (capitals, freighters, jump freighters) never round up to
        # the copy's runs (review 2026-09-01).
        batches = (
            info.category_id == config.CATEGORY_SHIP
            and info.group_id not in config.EXACT_QTY_SHIP_GROUPS
        )
        flash(
            f"{pipeline['name']}: "
            + (
                f"{ref().type_info(source.t1_blueprint_id).name}, "
                if len(sources) > 1
                else ""
            )
            + f"{decryptor.name if decryptor else 'no decryptor'} — "
            f"{chance:.1%} chance, {runs}-run ME{me}/TE{te} copies"
            + (
                f" (a ship final builds in whole {runs}-hull batches)"
                if batches and runs > 1
                else ""
            )
        )
        return redirect(url_for("pipelines"))

    @app.get("/pipelines/<int:pipeline_id>/compare")
    def pipeline_compare(pipeline_id):
        """The invention comparison window (2026-09-05): every source ×
        decryptor option of one capable pipeline, costed at today's
        prices — the whole chain re-walked at each option's invented ME
        (a decryptor's ME modifier moves the materials bill, not just the
        invention line), that option's invention lines, and the final's
        net proceeds — rendered as an HTML fragment the Pipelines page
        fetches into its shared dialog on demand. The inline nine-option
        table was struck as clutter on 2026-08-31; fetched on demand the
        comparison costs the page GET nothing. Invention on, off or stale
        alike — the window is how the choice gets made. 404 for a final
        with no invention source."""
        c = conn()
        pipeline = c.execute(
            "SELECT * FROM pipeline WHERE pipeline_id = ?", (pipeline_id,)
        ).fetchone()
        if pipeline is None or not sde_ready():
            abort(404)
        r = ref()
        final_id = pipeline["final_product_type_id"]
        sources = r.invention_sources_for_product(final_id)
        if not sources:
            abort(404)
        settings_ = store.get_settings(c)
        class_settings = store.get_class_settings(c)
        # Price ids: THIS pipeline's chain — it may be inactive, and the
        # active-demand set would then miss its materials (structure
        # only; quantities and blacklisting do not change which types
        # can appear) — plus the invention inputs and EIV bases of every
        # capable pipeline, which demand_type_ids carries active or not.
        type_ids = set(bom.expand(r, final_id, 1)) | engine.demand_type_ids(
            c, r
        )
        prices, venues, _units, region_wide, adjusted = _price_maps(
            c, r, settings_, type_ids
        )
        region_wide = frozenset(region_wide)
        price, net, capital = sell_quote(c, settings_, final_id)
        resolved = costing.resolve_invention(r, pipeline)
        current = (
            (
                resolved[0].t1_blueprint_id,
                resolved[1].type_id if resolved[1] else None,
            )
            if resolved is not None
            else None
        )

        def landed(type_id):
            return costing.landed_price(
                r, settings_, prices.get(type_id), venues.get(type_id), type_id
            )

        rows = []
        for source in sources:
            for decryptor in (None, *r.decryptors()):
                choice = (source, decryptor)
                # invention_cost for the option's own figures (chance,
                # invented stats, cost per licensed run); the chain walk
                # for what a hull then costs end to end.
                inv = costing.invention_cost(
                    r, settings_, class_settings, source, decryptor,
                    price_of=landed, adjusted_of=adjusted.get,
                )
                cost = costing.current_hull_cost(
                    c, r, settings_, pipeline, prices, adjusted,
                    region_wide=region_wide, venues=venues, invention=choice,
                )
                margin = net - cost.total if net is not None else None
                rows.append(
                    {
                        "source_name": r.type_info(source.t1_blueprint_id).name,
                        "decryptor_name": (
                            decryptor.name if decryptor else "No decryptor"
                        ),
                        "chance": inv.probability,
                        "runs": inv.runs_per_copy,
                        "me": inv.me,
                        "te": inv.te,
                        "cost_per_run": inv.cost_per_run,
                        "invention_per_unit": cost.subtotal("invention"),
                        "cost": cost,
                        "margin": margin,
                        "current": current
                        == (
                            source.t1_blueprint_id,
                            decryptor.type_id if decryptor else None,
                        ),
                        "unpriced": cost.missing_prices,
                    }
                )
        # Best margin first (unpriced-quote rows keep their source /
        # decryptor order at the end); the top row is the recommendation.
        rows.sort(
            key=lambda row: row["margin"]
            if row["margin"] is not None
            else float("-inf"),
            reverse=True,
        )
        if rows and rows[0]["margin"] is not None:
            rows[0]["best"] = True
        info = r.type_info(final_id)
        _count, prices_at = market.price_cache_state(
            c, settings_.price_region_id, settings_.price_source
        )
        return render_template(
            "_invention_compare.html",
            name=info.name,
            rows=rows,
            multi=len(sources) > 1,
            price=price,
            net=net,
            capital=capital,
            qty=pipeline["output_qty_per_run"],
            prices_at=prices_at,
            current=current,
            # Batch wording only where _size_jobs batches (the save flash
            # applies the same rule): a ship final outside the
            # exact-quantity groups builds in whole runs-per-copy batches.
            batches=(
                info.category_id == config.CATEGORY_SHIP
                and info.group_id not in config.EXACT_QTY_SHIP_GROUPS
            ),
        )

    def _pipeline_or_422(c, pipeline_id):
        """The pipeline row for an inline edit of a value invention
        materializes (runs/BPC, ME, TE): 404 when missing, a 422 message
        while invention is on — those cells are derived from the choice
        and editing them would be silently overwritten."""
        pipeline = c.execute(
            "SELECT * FROM pipeline WHERE pipeline_id = ?", (pipeline_id,)
        ).fetchone()
        if pipeline is None:
            abort(404)
        if pipeline["use_invention"]:
            return pipeline, (
                "controlled by the invention choice — turn invention off "
                "to edit this",
                422,
            )
        return pipeline, None

    @app.post("/pipelines/<int:pipeline_id>/runs_per_bpc")
    def pipeline_runs_per_bpc(pipeline_id):
        """Inline edit (2026-09-01): runs on the final's blueprint copy.
        Blank = uncapped (NULL), else >= 1 — the paste column's contract."""
        c = conn()
        _pipeline, refusal = _pipeline_or_422(c, pipeline_id)
        if refusal:
            return refusal
        raw = (request.form.get("runs_per_bpc") or "").strip()
        try:
            runs = None if not raw else _form_number(request.form, "runs_per_bpc", int)
        except ValueError as exc:
            return (f"invalid number in {exc} — nothing was saved", 422)
        if runs is not None and runs < 1:
            return ("runs per BPC must be at least 1 — nothing was saved", 422)
        c.execute(
            "UPDATE pipeline SET runs_per_bpc = ?, "
            "modified_at = datetime('now') WHERE pipeline_id = ?",
            (runs, pipeline_id),
        )
        c.commit()
        return redirect(url_for("pipelines"))

    @app.post("/pipelines/<int:pipeline_id>/me_te")
    def pipeline_me_te(pipeline_id):
        """Inline edit (2026-09-01): the final's blueprint ME and/or TE
        (each input posts alone). Writes the same blueprint_setting pin the
        paste does, keeping whichever level was not posted; a missing pin
        starts from the paste-contract defaults (ships 0/0, else the
        intermediate defaults). Same clamps as the paste: ME 0-10, TE 0-20."""
        c = conn()
        pipeline, refusal = _pipeline_or_422(c, pipeline_id)
        if refusal:
            return refusal
        final_id = pipeline["final_product_type_id"]
        blueprint = ref().blueprint_for_product(final_id)
        if blueprint is None:
            return ("no blueprint for this product — nothing was saved", 422)
        default_me, default_te = _paste_default_me_te(
            final_id, store.get_settings(c)
        )
        current = c.execute(
            "SELECT me_level, te_level FROM blueprint_setting "
            "WHERE blueprint_id = ?",
            (blueprint.blueprint_id,),
        ).fetchone()
        me = current["me_level"] if current else default_me
        te = current["te_level"] if current else default_te
        try:
            if (request.form.get("me") or "").strip():
                me = _form_number(request.form, "me", int)
                if not 0 <= me <= 10:
                    return ("ME must be 0-10 — nothing was saved", 422)
            elif (request.form.get("te") or "").strip():
                te = _form_number(request.form, "te", int)
                if not 0 <= te <= 20:
                    return ("TE must be 0-20 — nothing was saved", 422)
            else:
                return ("empty value — nothing was saved", 422)
        except ValueError as exc:
            return (f"invalid number in {exc} — nothing was saved", 422)
        store.set_blueprint_setting(c, blueprint.blueprint_id, me, te)
        c.commit()
        return redirect(url_for("pipelines"))

    @app.post("/pipelines/<int:pipeline_id>/qty")
    def pipeline_qty(pipeline_id):
        c = conn()
        # The inline fetch() save bypasses the HTML min="1": clamp so a
        # zero/negative qty can't make the pipeline silently vanish from
        # plans. An emptied or junk field is refused with a 422 (NOT
        # silently overwritten) so inlineSave shows the error instead of
        # a false "saved" tick.
        try:
            if not (request.form.get("qty") or "").strip():
                raise ValueError("qty")
            qty_ = max(1, _form_number(request.form, "qty", int))
        except ValueError as exc:
            return (f"invalid number in {exc} — nothing was saved", 422)
        c.execute(
            "UPDATE pipeline SET output_qty_per_run = ?, "
            "modified_at = datetime('now') WHERE pipeline_id = ?",
            (qty_, pipeline_id),
        )
        c.commit()
        return redirect(url_for("pipelines"))

    # -- settings -------------------------------------------------------

    @app.route("/settings", methods=["GET", "POST"])
    def settings():
        c = conn()
        if request.method == "POST":
            try:
                response = _settings_save(
                    c,
                    request.form,
                    alchemy_routes=(
                        set(ref().alchemy_routes()) if sde_ready() else None
                    ),
                )
            except ValueError as exc:
                # One bad field ("1,5b", an emptied autofill) must not
                # 500 and discard the whole ~40-field save — flash which
                # input was bad, like the pipeline-paste path does.
                flash(f"invalid number in {exc} — nothing was saved")
                return redirect(url_for("settings"))
            # Revision 4 (contract review A12): the matcher's lines read
            # settings — the purchase venues (price region, structure
            # market), the unplanned-ore conversion (yields, refining tax)
            # and, on runs planned before their columns, the live inbound
            # rates — so re-derive them now rather than leave the Buy tab
            # stale until the next ESI update. Executed runs keep their
            # frozen conversions (buying's A9 freeze). A failure is
            # flashed; the save itself has already committed.
            message, ok = _assign_purchases(c)
            if not ok and message:
                flash(message)
            return response
        settings_obj = store.get_settings(c)
        return render_template(
            "settings.html",
            settings=c.execute("SELECT * FROM settings WHERE id = 1").fetchone(),
            broker_rate=costing.broker_fee_rate(settings_obj),
            sales_tax=costing.sales_tax_rate(settings_obj),
            class_settings={
                row["item_class"]: row
                for row in c.execute("SELECT * FROM class_setting")
            },
            # Display order: alphabetical by label (user request
            # 2026-08-31). config.ITEM_CLASSES itself stays append-only —
            # seeding and the save loop key by name, not position.
            jeve_imported=networth.imported_count(c),
            item_classes=sorted(config.ITEM_CLASSES, key=CLASS_LABELS.get),
            thukker_classes=config.THUKKER_CLASSES,
            structures=STRUCTURE_CHOICES,
            tracked=(
                c.execute(
                    "SELECT t.solar_system_id, s.name FROM tracked_system t "
                    "LEFT JOIN ref_solar_system s "
                    "  ON s.system_id = t.solar_system_id "
                    "ORDER BY s.name"
                ).fetchall()
                if sde_ready()
                else []
            ),
            blacklist_categories=config.BLACKLIST_CATEGORIES,
            blacklist_checked=store.blacklist_categories(c),
            # Schema 14: the alchemy blacklist grid — one box per route,
            # labelled "Unrefined X"; empty until the game data is
            # downloaded.
            alchemy_routes=_alchemy_route_choices(ref()) if sde_ready() else [],
            alchemy_blocked=store.alchemy_blacklist(c),
            blacklist_items=(
                c.execute(
                    "SELECT b.type_id, t.name FROM blacklist_item b "
                    "JOIN ref_type t USING (type_id) ORDER BY t.name"
                ).fetchall()
                if sde_ready()
                else []
            ),
        )

    @app.post("/settings/blacklist/categories")
    def blacklist_categories_save():
        c = conn()
        keys = {
            key
            for key, _label, _groups in config.BLACKLIST_CATEGORIES
            if request.form.get(f"bl_{key}")
        }
        store.set_blacklist_categories(c, keys)
        flash(f"blacklist: {len(keys)} categor{'y' if len(keys) == 1 else 'ies'} checked")
        return redirect(url_for("settings"))

    @app.post("/settings/blacklist/items")
    def blacklist_item_add():
        c = conn()
        if not sde_ready():
            flash(
            "download the game data first — the dashboard checklist "
            "has the button"
        )
            return redirect(url_for("settings"))
        name = request.form["item"].strip()
        try:
            type_id = ref().type_id(name)
        except KeyError:
            flash(f"unknown item: {name!r}")
            return redirect(url_for("settings"))
        if ref().blueprint_for_product(type_id) is None:
            flash(f"{name} isn't buildable — nothing to blacklist")
            return redirect(url_for("settings"))
        c.execute("INSERT OR IGNORE INTO blacklist_item VALUES (?)", (type_id,))
        c.commit()
        flash(f"blacklisted: {name}")
        return redirect(url_for("settings"))

    @app.post("/settings/blacklist/items/<int:type_id>/delete")
    def blacklist_item_delete(type_id):
        c = conn()
        c.execute("DELETE FROM blacklist_item WHERE type_id = ?", (type_id,))
        c.commit()
        return redirect(url_for("settings"))

    @app.post("/settings/systems")
    def tracked_add():
        c = conn()
        if not sde_ready():
            flash(
            "download the game data first — the dashboard checklist "
            "has the button"
        )
            return redirect(url_for("settings"))
        name = request.form["system"].strip()
        row = ref().solar_system_by_name(name)
        if row is None:
            flash(f"unknown solar system: {name!r}")
        else:
            c.execute(
                "INSERT OR IGNORE INTO tracked_system VALUES (?)",
                (row["system_id"],),
            )
            c.commit()
            flash(f"tracking {row['name']}")
        return redirect(url_for("settings"))

    @app.post("/settings/systems/<int:system_id>/delete")
    def tracked_delete(system_id):
        c = conn()
        c.execute(
            "DELETE FROM tracked_system WHERE solar_system_id = ?", (system_id,)
        )
        c.commit()
        return redirect(url_for("settings"))

    # -- characters and SSO ---------------------------------------------

    @app.route("/characters")
    def characters():
        c = conn()
        characters_ = c.execute(
            "SELECT p.*, t.expires_at, t.scopes FROM pool_character p "
            "LEFT JOIN esi_token t USING (character_id)"
        ).fetchall()
        return render_template(
            "characters.html",
            characters=characters_,
            # v1.27.0: which scopes each stored login still lacks (a token
            # records the JWT's scp claim and a refresh never widens it).
            missing_scopes={
                r["character_id"]: esi.missing_scopes(r["scopes"]) for r in characters_
            },
            sales_prov=store.sales_pull_state(c),
            character_names={r["character_id"]: r["character_name"] for r in characters_},
            corps=c.execute(
                "SELECT ec.*, pa.character_name AS assets_via_name, "
                "pj.character_name AS jobs_via_name, "
                "pw.character_name AS wallet_via_name "
                "FROM esi_corp ec "
                "LEFT JOIN pool_character pa ON pa.character_id = ec.assets_via "
                "LEFT JOIN pool_character pj ON pj.character_id = ec.jobs_via "
                "LEFT JOIN pool_character pw ON pw.character_id = ec.wallet_via "
                "ORDER BY ec.corporation_name"
            ).fetchall(),
        )

    @app.post("/characters/<int:character_id>/toggle/<flag>")
    def character_toggle(character_id, flag):
        if flag not in (
            "include_assets", "include_job_slots", "count_assets",
            "count_sales", "count_buys", "count_net_worth",
        ):
            abort(400)
        c = conn()
        c.execute(
            f"UPDATE pool_character SET {flag} = 1 - {flag} "
            "WHERE character_id = ?",
            (character_id,),
        )
        c.commit()
        if flag == "count_buys":
            _rematch_after_buys_toggle(c)
        return redirect(url_for("characters"))

    @app.post("/characters/<int:character_id>/delete")
    def character_delete(character_id):
        """Remove a character from the pool: its token and its row.

        esi_corp records which character's token last pulled each corp feed,
        so references to this one are cleared too — a deleted id would
        otherwise render as a blank "via" until the next refresh re-derives
        it.

        This does NOT revoke the authorisation at CCP's end. That lives in
        the user's EVE account settings, and a network call that can hang or
        fail has no business standing between someone and deleting their own
        local data.
        """
        c = conn()
        row = c.execute(
            "SELECT character_name FROM pool_character WHERE character_id = ?",
            (character_id,),
        ).fetchone()
        if row is None:
            abort(404)

        # Warn before the update, while the references still exist: losing
        # the only character with corp roles silently stops corp data.
        stranded = [
            r["corporation_name"]
            for r in c.execute(
                "SELECT corporation_name FROM esi_corp "
                "WHERE ? IN (assets_via, jobs_via, wallet_via)",
                (character_id,),
            )
        ]

        sales_stranded = [
            r["corporation_name"]
            for r in c.execute(
                "SELECT DISTINCT ec.corporation_name FROM sales_pull sp "
                "JOIN esi_corp ec ON ec.corporation_id = sp.owner_id "
                "WHERE sp.owner_kind = 'corporation' AND sp.via_character_id = ? "
                "AND sp.status = 'ok'",
                (character_id,),
            )
            if r["corporation_name"] and r["corporation_name"] not in stranded
        ]

        c.execute("DELETE FROM esi_token WHERE character_id = ?", (character_id,))
        c.execute(
            "DELETE FROM pool_character WHERE character_id = ?", (character_id,)
        )
        c.execute(
            "UPDATE esi_corp SET "
            "assets_via = CASE WHEN assets_via = ? THEN NULL ELSE assets_via END, "
            "jobs_via   = CASE WHEN jobs_via   = ? THEN NULL ELSE jobs_via   END, "
            "wallet_via = CASE WHEN wallet_via = ? THEN NULL ELSE wallet_via END",
            (character_id, character_id, character_id),
        )
        # v1.27.0: the Ledger's provenance columns are informational; the
        # rows and the sales they cover stay (item fetches pick a token at
        # fetch time, so nothing depended on this character).
        c.execute(
            "UPDATE sales_pull SET via_character_id = NULL WHERE via_character_id = ?",
            (character_id,),
        )
        c.execute(
            "UPDATE sale_contract SET via_character_id = NULL WHERE via_character_id = ?",
            (character_id,),
        )
        # v1.29 revision 3 (C9): the bought side keeps the same column.
        c.execute(
            "UPDATE buy_contract SET via_character_id = NULL WHERE via_character_id = ?",
            (character_id,),
        )
        c.commit()
        # A character that left the pool no longer counts its buys
        # (store.buys_enabled_owners) and no longer makes a contract
        # internal, exactly like a Count buys toggle: re-match now, or its
        # lines keep costing runs until the next ESI update (review
        # 2026-09-28).
        _rematch_after_buys_toggle(c)

        message = f"removed {row['character_name']}"
        if stranded:
            message += (
                " — it was pulling corporation data for "
                + ", ".join(stranded)
                + "; another character with the same corp roles must be "
                "logged in for that to keep updating"
            )
        if sales_stranded:
            message += (
                " — it was also reading the sales feeds of "
                + ", ".join(sales_stranded)
                + "; another member with the same roles keeps the Ledger current"
            )
        flash(message)
        return redirect(url_for("characters"))

    @app.post("/corps/<int:corporation_id>/toggle/<flag>")
    def corp_toggle(corporation_id, flag):
        if flag not in (
            "count_assets", "count_wallet", "count_jobs", "count_sales",
            "count_buys", "count_net_worth",
        ):
            abort(400)
        c = conn()
        c.execute(
            f"UPDATE esi_corp SET {flag} = 1 - {flag} "
            "WHERE corporation_id = ?",
            (corporation_id,),
        )
        c.commit()
        if flag == "count_buys":
            _rematch_after_buys_toggle(c)
        return redirect(url_for("characters"))

    def _rematch_after_buys_toggle(c) -> None:
        """Count buys is honoured when purchases are matched (contract
        review C7: buys are always stored), so the runs' purchase lines —
        and the realized cost they feed — only follow the toggle on a
        matching pass. Matching reads local rows only, so run it now rather
        than leave the Buy tab stale until the next ESI update. A failure
        is flashed; the toggle itself has already committed."""
        message, ok = _assign_purchases(c)
        if not ok and message:
            flash(message)

    @app.route("/sso/login")
    def sso_login():
        """Start an EVE login in the user's OWN browser.

        RFC 8252 is explicit that a native app must not run authorization
        in an embedded view: the host app can read the credentials and the
        DOM. Sending people to their real browser also means they can see
        they are on login.eveonline.com — which EVE players are rightly
        trained to check — and their password manager works.
        """
        url, verifier, state = esi.authorize_url()
        logins.begin(state, verifier)
        try:
            opened = bool(webbrowser.open(url))
        except OSError:
            opened = False
        if not opened:
            log.warning("could not open a browser for EVE SSO")
        return render_template(
            "sso_waiting.html",
            auth_url=url,
            opened=opened,
            baseline=logins.status()["completed"],
        )

    @app.get("/sso/status")
    def sso_status():
        """Polled by the waiting page. The login completes in a different
        browser from the one showing that page, so this is how the window
        finds out it succeeded."""
        return jsonify(logins.status())

    @app.route("/sso/callback")
    def sso_callback():
        """Lands in the SYSTEM browser, not the Magoo window — so it must
        stand on its own rather than redirect into the app."""
        error = request.args.get("error_description") or request.args.get(
            "error"
        )
        if error:
            logins.failed(error)
            return render_template("sso_done.html", error=error), 400
        verifier = logins.take(request.args.get("state", ""))
        if not verifier:
            message = (
                "This login has expired or was already used. Start it again "
                "from Magoo."
            )
            logins.failed(message)
            return render_template("sso_done.html", error=message), 400
        try:
            _id, name = esi.complete_login(
                conn(), request.args.get("code", ""), verifier
            )
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            log.exception("SSO token exchange failed")
            logins.failed(str(exc))
            return render_template("sso_done.html", error=str(exc)), 400
        logins.succeeded(name)
        return render_template("sso_done.html", character=name)

    # -- index runs -----------------------------------------------------

    @app.post("/esi/refresh")
    def esi_refresh():
        """Six independently guarded steps: the slow snapshot pull
        (assets, jobs, wallets), the Ledger's sales pull (v1.27.0 — since
        v1.29 revision 3 it also stores the pool's wallet BUYS and the item
        exchanges it accepted), the alchemy settle (user rulings
        2026-10-31: the sales just pulled are matched against the for-sale
        holds, which the loader reads from the job rows the snapshot step
        just wrote), the price refresh (user request 2026-09-08 — one
        button keeps the Ledger's quotes, undercut verdicts and contract
        splits current), purchase matching (buying.assign_purchases,
        contract review C1): it runs AFTER the prices so a bought
        contract's reference prices (R7) come from this refresh, and even
        when ESI is down, since it reads local rows only — and, since
        schema 15, the net worth capture (_capture_net_worth).

        It does NOT plan (user ruling 2026-12-04, replacing v1.29 revision
        6's R1 "every update re-plans the open run"): the open run keeps
        its plan until ▶ Re-plan on the Index Runs pages (run_plan), which
        reads the snapshot and prices stored here. The flash says so when
        a run is open, and the run pages show the plan as behind the
        update (_stale_since).

        The snapshot has
        committed before the sales step starts, the sales step never
        raises for scope, role, token, rate-limit or network trouble (each
        owner × family records its own status), a failed settle rolls
        back and is said in the flash, a price failure only leaves the
        cache unchanged, and a matching failure leaves every run's
        purchases as they were, so no step can lose another's data. One
        flash carries every outcome; `next=ledger` / `next=networth`
        return to that tab instead of the dashboard."""
        import time as _time

        if request.form.get("next") == "ledger":
            target = url_for("ledger", window=request.form.get("window") or None)
        elif request.form.get("next") == "networth":
            target = url_for(
                "networth_tab",
                window=request.form.get("window") or None,
                show=request.form.get("show") or None,
            )
        else:
            target = url_for("dashboard")
        if not sde_ready():
            flash(
                "download the game data first (dashboard checklist) — the "
                "refresh classifies assets and jobs against its item data"
            )
            return redirect(target)
        parts = []
        esi_down = False
        snapshot_fresh = False
        t0 = _time.monotonic()
        # Net Worth (schema 15): the payloads this pull reads are kept for
        # the capture at the end, which values the same asset pages.
        # Review 2026-12-05: the block spans the sales step too — the
        # Ledger files the open orders and contracts listings it read, and
        # the capture used to fetch both again seconds later, where one
        # 429 cost the whole snapshot. Each step keeps its own guard, so
        # nothing escapes the block and `raw` holds whatever was filed
        # before a step failed.
        with esi.raw_capture() as raw:
            try:
                state = esi.refresh_state(conn(), ref())
                snapshot_fresh = True
                parts.append(
                    f"ESI refreshed in {_time.monotonic() - t0:.0f}s: "
                    f"{len(state['on_hand'])} types on hand, "
                    f"{sum(state['active_jobs'].values())} active jobs"
                )
            except httpx.TransportError as exc:
                # ESI unreachable: the sales pull would only stack failures.
                parts.append(
                    f"ESI refresh failed ({exc}) — the previous snapshot is "
                    "unchanged; try again once ESI recovers"
                )
                esi_down = True
            except httpx.HTTPError as exc:
                parts.append(
                    f"ESI refresh failed ({exc}) — the previous snapshot is "
                    "unchanged; try again once ESI recovers"
                )
            except RuntimeError as exc:
                # A dead refresh token: retrying cannot help, so surface the
                # re-auth guidance alone without the "once ESI recovers" tail.
                # Other characters' sales feeds may still answer, so step 2 runs.
                parts.append(f"{exc} — the previous snapshot is unchanged")
            if esi_down:
                ledger.mark_skipped(conn(), "ESI unavailable — sales pull skipped")
                parts.append("sales pull skipped — ESI unavailable")
            else:
                try:
                    parts.append(ledger.summary_line(ledger.pull_sales(conn(), ref())))
                except Exception as exc:  # noqa: BLE001 — the _after_sde_import precedent
                    # A bug in the sales step must not 500 a request whose
                    # snapshot already saved; the stored ledger is untouched.
                    # Review 2026-12-05: a writer that raised mid-transaction
                    # (anything but sqlite3.Error, which it rolls back itself)
                    # left its rows pending on this connection, and the next
                    # step's commit would have stored them.
                    log.exception("sales pull failed")
                    try:
                        conn().rollback()
                    except sqlite3.Error:
                        pass
                    parts.append(
                        f"sales pull failed ({exc}) — the stored ledger is unchanged"
                    )
        # User rulings 2026-10-31: the sales just pulled release the
        # for-sale holds — for the Ledger now and for the next ▶ Re-plan
        # (run_plan settles again itself; the update never plans, ruling
        # 2026-12-04). The loader sees the snapshot step's job rows; a
        # failed settle is said.
        _matched, settle_clause = _settle_holds(conn())
        if settle_clause:
            parts.append(settle_clause)
        if esi_down:
            parts.append("prices not refreshed — ESI unavailable")
        else:
            try:
                price_message, _ok = _refresh_prices_now()
            except Exception as exc:  # noqa: BLE001 — same guard as the sales step
                log.exception("price refresh failed")
                try:
                    conn().rollback()  # review 2026-12-05, as the sales step
                except sqlite3.Error:
                    pass
                price_message = f"price refresh failed ({exc}) — cached prices are unchanged"
            parts.append(price_message)
        # User ruling 2026-12-04: the update no longer re-plans the open
        # run — ▶ Re-plan on the Index Runs page does, from the snapshot
        # and prices stored here. The flash says the plan is now behind.
        if snapshot_fresh:
            pending = _plan_action()
            if pending["open_id"] is not None:
                parts.append(
                    f"run {pending['open_number']} not re-planned — "
                    "▶ Update stock on Index Runs applies this update"
                )
        match_message, _ok = _assign_purchases(conn())
        if match_message:
            parts.append(match_message)
        worth_clause = _capture_net_worth(conn(), raw, snapshot_fresh)
        if worth_clause:
            parts.append(worth_clause)
        flash(" — ".join(parts))
        return redirect(target)

    def _capture_net_worth(c, raw: dict, snapshot_fresh: bool) -> str | None:
        """The update's last step (schema 15): one whole-account net worth
        snapshot, valued at Jita sell (networth.capture). It runs last so
        the structure market's rows are this update's, and only on top of
        a snapshot pull that succeeded — a capture is whole or it is not
        written, so a failure here costs a point on the graph and nothing
        else. Returns the flash clause, None when there is nothing to say
        (no character logged in, or no owner counted)."""
        if not c.execute("SELECT 1 FROM pool_character LIMIT 1").fetchone():
            return None
        if not snapshot_fresh:
            return "net worth not recorded — the ESI snapshot did not refresh"
        try:
            return networth.summary_line(networth.capture(c, ref(), raw))
        except networth.CaptureSkipped as exc:
            return f"net worth not recorded — {exc}"
        except Exception as exc:  # noqa: BLE001 — the sales step's guard
            log.exception("net worth capture failed")
            c.rollback()
            return (
                f"net worth not recorded ({exc}) — a snapshot is whole or "
                "not written; the next update records one"
            )

    def _refresh_prices_now():
        """The price pull (parallel, ESI-guideline compliant), shared by
        the ⟳ Refresh prices button and — since v1.27.0 (user request) —
        the third step of ⟳ Update from ESI. Returns (message, ok): ok is
        False when nothing was refreshed and the message says why. Callers
        check sde_ready() first."""
        import time as _time

        c = conn()
        r = ref()
        # Two id sets (review 2026-09-01): the per-type order-book pull
        # takes the MARKET set; the adjusted-price store also takes the
        # invention EIV bases, which only CCP's bulk adjusted feed prices.
        # Capable INACTIVE pipelines contribute invention ids by design, so
        # an empty market set means there is nothing at all to price.
        type_ids = engine.demand_type_ids(c, r)
        market_ids = engine.market_type_ids(c, r)
        # v1.29 revision 3 (contract review C10.1): a bought contract's
        # items are priced by reference (R7) — Jita's best sell, else CCP's
        # adjusted price. Only the demand set has sell rows, so every item
        # outside the plan leans on the adjusted fallback; without its
        # adjusted price it would be unpriced and the contract's whole ISK
        # would land on the plan's items. CCP's bulk feed already carries
        # every type: widening the stored set costs no extra call.
        adjusted_ids = set(type_ids) | {
            row[0] for row in c.execute(
                "SELECT DISTINCT type_id FROM buy_contract_item"
            )
        }
        if not market_ids:
            return "nothing to price — add or activate a pipeline first", False
        settings_ = store.get_settings(c)
        t0 = _time.monotonic()
        # v1.9: raw leaves (no blueprint) with no hub-station order fall
        # back to the region-wide best order — in the price region itself
        # (one region setting since 2026-08-23; same pull, no extra call).
        raw_leaves = {
            t for t in market_ids if r.blueprint_for_product(t) is None
        }
        # v1.25 fill pricing: every input the plan may buy (compressed
        # candidates included) also persists its hub SELL ladder — the
        # depth the sourcing pass walks. Same paged pull, rows only.
        ladder_ids = set(market_ids)
        # v1.29 revision 4 (contract §5, review A14): the contract items
        # still waiting to be priced get a Jita order-book pull too, so k
        # spreads a contract of ore the plan never considered over a real
        # Jita sell quote rather than CCP's adjusted price. Order books
        # only: NOT raw_leaves (R7 drops region-wide rows anyway, C10.2)
        # and NOT ladder_ids (a kit's items need no stored ladder). Bounded
        # to unfrozen contracts' received non-BPC items — each id is one
        # more pull, and a priced contract never re-prices. The ESI update
        # pulls the ledger, then prices, then matches, so a contract
        # pulled in an update is quoted before it is priced and frozen.
        # Known limit: under the Max Buy Order hub basis the pull is the
        # 'buy' side only, so there is no sell row and R7 keeps the
        # adjusted fallback.
        contract_ids = {
            row[0] for row in c.execute(
                "SELECT DISTINCT i.type_id FROM buy_contract_item i "
                "JOIN buy_contract bc USING (contract_id) "
                "WHERE bc.priced_at IS NULL AND bc.items_status = 'ok' "
                "AND i.is_included = 1 "
                "AND COALESCE(i.raw_quantity, 0) != -2"
            )
        }
        try:
            fetched, skipped, fresh = market.refresh_prices(
                c,
                settings_.price_region_id,
                sorted(set(market_ids) | contract_ids),
                settings_.price_source,
                fallback_type_ids=raw_leaves,
                fallback_region_id=settings_.price_region_id,
                ladder_type_ids=ladder_ids,
            )
        except httpx.HTTPError as exc:
            return (
                f"price refresh failed ({exc}) — cached prices are "
                "unchanged; try again once ESI recovers"
            ), False
        try:
            n_adjusted = market.store_adjusted_prices(
                c, adjusted_ids, market.fetch_adjusted_prices()
            )
        except httpx.HTTPError as exc:
            return (
                f"regional prices refreshed ({fetched} fetched, {skipped} "
                f"skipped) but the adjusted-price pull failed ({exc}) — "
                "install-fee bases keep their previous values"
            ), False
        message = (
            f"prices refreshed in {_time.monotonic() - t0:.0f}s: "
            f"{fetched} fetched, {fresh} already current, "
            f"{n_adjusted} adjusted prices"
        )
        if skipped:
            message += f" — {skipped} skipped (throttled), refresh again later"
        region_priced = market.region_wide_types(
            c, settings_.price_region_id, raw_leaves, settings_.price_source
        )
        if region_priced:
            message += (
                f" — {len(region_priced)} raw input(s) priced region-wide "
                "(no hub-station order)"
            )
        if ladder_ids:
            n_ladders = len(
                market.cached_hub_ladders(
                    c, settings_.price_region_id, ladder_ids
                )
            )
            message += (
                f" — Jita sell ladders for {n_ladders}/{len(ladder_ids)} "
                "inputs"
            )

        # One structure-market pull (the whole book comes down regardless)
        # serves three consumers: v1.6 capital-class finals' SELL quotes,
        # v1.10 buy quotes + sell ladders for every input the plan may buy
        # (the Jita-vs-structure landed comparison at plan time), and since
        # v1.27.0 the SELL quote of every other pipeline final — the Ledger
        # judges an open order against the book it sits in, and most
        # sub-capital orders sit at the structure market too (Planning
        # still prices sub-caps at Jita; this only keeps rows the pull
        # already downloaded). Finals of every pipeline, active or not: the
        # Ledger tracks them all.
        finals = {
            p["final_product_type_id"] for p in store.active_pipelines(c)
        }
        all_finals = {
            r_["final_product_type_id"]
            for r_ in c.execute("SELECT final_product_type_id FROM pipeline")
        }
        capital_finals = [
            t for t in finals if costing.is_capital_priced(r, t)
        ]
        subcap_finals = [
            t for t in all_finals if t not in capital_finals
        ]
        # Inputs are wanted whenever the book is pulled at all — even with
        # the comparison switched off — so turning it on later works from
        # the existing cache instead of silently comparing against nothing.
        inputs = [t for t in type_ids if t not in all_finals]
        wanted = capital_finals + subcap_finals + inputs  # disjoint by construction
        if settings_.structure_buy_enabled or capital_finals:
            structure_id = settings_.structure_market()
            character_id = esi.character_with_scope(
                c, esi.STRUCTURE_MARKETS_SCOPE
            )
            if character_id is None:
                message += (
                    " — structure market skipped: no character has the "
                    "structure-markets scope (log one in again via Characters)"
                )
            else:
                try:
                    market.refresh_structure_prices(
                        c, structure_id, wanted, character_id
                    )
                except Exception as exc:
                    # 403 = no docking access; keep the regional refresh.
                    # Review 2026-12-05: the structure refresh deletes the
                    # structure's rows before it re-inserts them and
                    # commits last, so a failure in between is rolled back
                    # here (the regional refresh has already committed) —
                    # a later step's commit must not store the deletion.
                    try:
                        c.rollback()
                    except sqlite3.Error:
                        pass
                    message += f" — structure market failed: {exc}"
                else:
                    if capital_finals:
                        n_caps = len(market.cached_prices(
                            c, structure_id, capital_finals,
                            market.STRUCTURE_SOURCE,
                        ))
                        message += (
                            f", {n_caps}/{len(capital_finals)} capital hulls "
                            "quoted from the structure market"
                        )
                    if inputs and settings_.structure_buy_enabled:
                        n_inputs = len(market.cached_prices(
                            c, structure_id, inputs, market.STRUCTURE_SOURCE
                        ))
                        message += (
                            f", {n_inputs}/{len(inputs)} inputs quoted at "
                            "the structure market"
                        )
                    if subcap_finals:
                        n_sub = len(market.cached_prices(
                            c, structure_id, subcap_finals, market.STRUCTURE_SOURCE
                        ))
                        message += (
                            f", {n_sub}/{len(subcap_finals)} sub-capital hulls "
                            "quoted there for the Ledger"
                        )
        return message, True

    @app.post("/prices/refresh")
    def prices_refresh():
        """The slow price pull, decoupled from planning like the ESI
        snapshot refresh (and folded into it since v1.27.0)."""
        if not sde_ready():
            flash(
                "download the game data first — the dashboard checklist "
                "has the button"
            )
            return redirect(url_for("dashboard"))
        message, ok = _refresh_prices_now()
        flash(message)
        if not ok and message.startswith("nothing to price"):
            return redirect(url_for("pipelines"))
        # The Planning → Profit view's refresh button lands back on the
        # numbers it just refreshed ("profit" kept for old form values).
        if request.form.get("next") in ("planning", "profit"):
            return redirect(url_for("planning"))
        return redirect(url_for("dashboard"))

    def _price_maps(c, r, settings_, type_ids):
        """The cached price maps for one id set — (prices, buy_venue,
        structure_units_cheaper, region_wide, adjusted): the block /run,
        Planning and Invention share (review 2026-09-01)."""
        prices, buy_venue, structure_units_cheaper, region_wide = (
            market.quote_maps(market.buy_quotes(c, r, settings_, type_ids))
        )
        adjusted = market.cached_adjusted_prices(c, type_ids)
        return prices, buy_venue, structure_units_cheaper, region_wide, adjusted

    @app.route("/invention")
    def invention():
        """Invention — the live BPC stockpile workbench (v1.23): what to
        invent, copy and buy, from CURRENT stock, in-flight lab jobs and
        today's cached prices. Never persisted; index runs keep only the
        amortized invention cost vintage."""
        c = conn()
        settings_ = store.get_settings(c) if sde_ready() else None

        def empty(reason):
            return render_template(
                "invention.html", data=None, settings=settings_, reason=reason
            )

        if not sde_ready():
            return empty(
                "Download the game data first — the Dashboard checklist "
                "has the button"
            )
        r = ref()
        # Empty states first — no pricing for a tab with nothing to show,
        # and "enabled but inactive/stale" named as such (review 2026-09-01).
        if not engine._invention_configs(c, r) and not engine._order_invention_demand(c, r)[0]:
            enabled = c.execute(
                "SELECT SUM(is_active = 0) AS inactive, "
                "SUM(is_active = 1) AS active FROM pipeline "
                "WHERE use_invention = 1"
            ).fetchone()
            if enabled["inactive"]:
                return empty(
                    f"invention is enabled on {enabled['inactive']} inactive "
                    "pipeline(s) — activate them on the Pipelines page"
                )
            if enabled["active"]:
                return empty(
                    f"{enabled['active']} invention pipeline(s) no longer "
                    "resolve (source or decryptor gone since the SDE "
                    "changed) — pick the choice again or turn invention "
                    "Off on the Pipelines page"
                )
            return empty(
                "no invention-enabled pipelines — enable invention on "
                "the Pipelines page"
            )
        # Only the invention inputs and their EIV bases need pricing here.
        type_ids = engine.invention_type_ids(c, r)
        prices, buy_venue, structure_units_cheaper, region_wide, adjusted = (
            _price_maps(c, r, settings_, type_ids)
        )
        if not prices:
            return empty("no price data yet — run a price refresh first")
        snapshot = engine.snapshot_from_state(
            c,
            prices=prices,
            adjusted=adjusted,
            region_wide=region_wide,
            buy_venue=buy_venue,
            structure_units_cheaper=structure_units_cheaper,
        )
        if snapshot is None:
            return empty("no ESI data yet — run an ESI update first")
        return render_template(
            "invention.html",
            data=engine.invention_stockpile(
                c, r, snapshot, cycle_cut=_cycle_cut(c)
            ),
            settings=settings_,
            reason=None,
        )

    def _whatif_cards(c, r, settings_) -> list:
        """The today's-prices what-if, one card per ACTIVE pipeline at its
        requested units (costing.current_hull_cost against the cached
        prices, inputs at the cheaper landed venue — v1.10; finals keep
        the hub quote, their sell side is sell_quote's business), best
        margin first. Planning → Profit's table, and since the user's
        ruling of 2026-10-24 the Index Runs list's estimate for the open
        run."""
        type_ids = engine.demand_type_ids(c, r)
        prices, venues, _units, region_wide, adjusted = _price_maps(
            c, r, settings_, type_ids
        )
        region_wide = frozenset(region_wide)
        cards = []
        for p in store.active_pipelines(c):
            cost = costing.current_hull_cost(
                c, r, settings_, p, prices, adjusted,
                region_wide=region_wide, venues=venues,
            )
            info = r.type_info(p["final_product_type_id"])
            price, net, capital = sell_quote(
                c, settings_, p["final_product_type_id"]
            )
            cards.append(
                {
                    "pipeline": p,
                    "name": info.name,
                    "cost": cost,
                    "price": price,
                    "net": net,
                    "capital": capital,
                    "margin": (
                        net - cost.total if net is not None else None
                    ),
                }
            )
        cards.sort(
            key=lambda card: card["margin"]
            if card["margin"] is not None
            else float("-inf"),
            reverse=True,
        )
        return cards

    @app.route("/planning")
    def planning():
        """Planning — today's estimates, nothing persisted. Two views:
        Profit (default; what-if margins at TODAY'S cached prices, one
        row per active pipeline — moved here from the old top-level
        Profit page) and Slot Planner (?view=slots; the steady-state
        cycle: slot demand vs pools and the replacement materials, with
        alchemy assumed off). Both recompute on every load; realized
        costing lives on each executed run's Profit tab."""
        c = conn()
        if not sde_ready():
            return render_template(
                "planning_slots.html",
                rows=None,
                reason=(
                    "Download the game data first (the Dashboard "
                    "checklist has the button), then add pipelines"
                ),
            )
        r = ref()
        settings_ = store.get_settings(c)
        if request.args.get("view") != "slots":
            cards = _whatif_cards(c, r, settings_)
            _count, prices_at = market.price_cache_state(
                c, settings_.price_region_id, settings_.price_source
            )
            _count, structure_prices_at = market.structure_cache_state(
                c, settings_.structure_market()
            )
            return render_template(
                "planning_profit.html",
                cards=cards,
                totals=costing.cycle_totals(cards),
                prices_at=prices_at,
                structure_prices_at=structure_prices_at,
                broker_rate=costing.broker_fee_rate(settings_),
                sales_tax=costing.sales_tax_rate(settings_),
                settings=settings_,
            )
        # Explicit active check: demand_type_ids is no longer a proxy for
        # it — a capable INACTIVE pipeline contributes invention price ids.
        type_ids = engine.demand_type_ids(c, r)
        if not store.active_pipelines(c):
            return render_template(
                "planning_slots.html",
                rows=None,
                settings=settings_,
                reason="no active pipelines — add one and this page shows "
                "its steady-state cycle",
            )
        prices, buy_venue, structure_units_cheaper, region_wide, adjusted = (
            _price_maps(c, r, settings_, type_ids)
        )
        if not prices:
            return render_template(
                "planning_slots.html",
                rows=None,
                settings=settings_,
                reason="no price data yet — run a price refresh first",
            )
        # The settings' pools — what snapshot_from_state also hands the
        # index run since v1.29 revision 6 (ruling R2): steady state
        # assumes the pools are free each cycle.
        snapshot = engine.Snapshot(
            slots_available={
                config.ACTIVITY_MANUFACTURING: settings_.manufacturing_slots,
                config.ACTIVITY_REACTION: settings_.reaction_slots,
            },
            prices=prices,
            adjusted_prices=adjusted,
            region_wide=region_wide,
            buy_venue=buy_venue,
            structure_units_cheaper=structure_units_cheaper,
        )
        plan = engine.plan_steady_state(c, r, snapshot)
        return render_template(
            "planning_slots.html", **_planning_context(r, plan, settings_)
        )

    def _plan_inputs(c, r, settings_):
        """(snapshot, skip, notes): everything plan_index_run reads, built
        ONE way for the ▶ Plan button — the one planner since the user's
        ruling of 2026-12-04 (until then the ESI update's re-plan shared
        it: v1.29 revision 6, contract review A4). `skip` is None, or (kind, message) — kind
        'pipelines' / 'prices' / 'esi' — when there is nothing to plan
        from; `notes` are warnings to flash beside the plan (the Max Buy
        structure basis with no cached buy orders). Local rows only: no
        network."""
        # Explicit active check: demand_type_ids is no longer a proxy for
        # it — a capable INACTIVE pipeline contributes invention price ids,
        # and planning a run against zero active pipelines would persist an
        # empty run.
        type_ids = engine.demand_type_ids(c, r)
        active = store.active_pipelines(c)
        # An open special order is something to plan too (2026-12-17).
        if not active and not engine.order_plan_lines(c):
            return None, ("pipelines", "no active pipelines — add one first"), []
        # v1.10: per type, the cheaper LANDED of the hub quote and the
        # structure market's sell ladder (finals always keep the hub quote).
        prices, buy_venue, structure_units_cheaper, region_wide, adjusted = (
            _price_maps(c, r, settings_, type_ids)
        )
        if not prices:
            return None, (
                "prices", "no price data yet — run a price refresh first"
            ), []
        notes = []
        # v1.25: every demanded type's sell ladders, per venue, for the
        # sourcing pass (fill pricing + compressed substitution).
        sell_ladders = market.sell_ladders(c, settings_, type_ids)
        # Review 2026-09-05 (C5): the cached Jita quote per type, kept even
        # where the structure venue won Phase 1 — `prices` then holds the
        # structure's quote, and the sourcing pass's synthetic hub rung
        # (an item with a hub price but no stored hub ladder) needs the
        # hub figure, not the winner's.
        hub_prices = {
            t: price
            for t, (price, _region_wide) in market.cached_hub_quotes(
                c, settings_.price_region_id, type_ids, settings_.price_source
            ).items()
        }
        # v1.26: the structure market's quote per type at ITS basis —
        # the synthetic rung a 'min_sell' / 'max_buy' structure basis
        # stands in with (empty when the structure comparison is off).
        structure_prices = (
            market.cached_structure_quotes(
                c, settings_.structure_market(), type_ids,
                settings_.structure_price_basis,
            )
            if settings_.structure_buy_enabled
            else {}
        )
        if (
            settings_.structure_buy_enabled
            and settings_.structure_price_basis == store.PRICE_BASIS_MAX_BUY
            and not structure_prices
        ):
            # The buy side of the structure book is cached only by a
            # structure refresh made since the basis existed: say so
            # rather than let the venue vanish from the plan silently.
            notes.append(
                f"{settings_.structure_market_label()} has no cached buy "
                "orders yet — refresh the structure market for the Max Buy "
                "Order basis; this plan priced nothing there"
            )
        snapshot = engine.snapshot_from_state(
            c,
            prices=prices,
            adjusted=adjusted,
            region_wide=region_wide,
            buy_venue=buy_venue,
            structure_units_cheaper=structure_units_cheaper,
            sell_ladders=sell_ladders,
            hub_prices=hub_prices,
            structure_prices=structure_prices,
            # v1.27.1: each active final's SELL reference for the install
            # check's ranking — the Planning / Ledger quote (the hub for
            # sub-capitals, the capital structure's sell quote for
            # capital-class hulls, which `prices` never carries).
            sell_quotes={
                t: price
                for t in {p["final_product_type_id"] for p in active}
                for price in (ledger.final_quote(c, r, settings_, t)[0],)
                if price is not None
            },
        )
        if snapshot is None:
            return None, ("esi", "no ESI data yet — run an ESI update first"), notes
        return snapshot, None, notes

    def _plan_stamps(c, settings_) -> list[str]:
        """How old each cache that drove a plan's buy quotes is — the
        prices, and the structure market when the comparison is on."""
        _n, latest = market.price_cache_state(
            c, settings_.price_region_id, settings_.price_source
        )
        stamps = []
        if latest:
            stamps.append(f"prices as of {latest[:16].replace('T', ' ')} UTC")
        if settings_.structure_buy_enabled:
            _n, latest_structure = market.structure_cache_state(
                c, settings_.structure_market()
            )
            label = settings_.structure_market_label()
            stamps.append(
                f"{label} as of {latest_structure[:16].replace('T', ' ')} UTC"
                if latest_structure
                else f"{label} market never pulled"
            )
        return stamps

    def _plan_action() -> dict:
        """What the ▶ Plan / ▶ Re-plan button does right now (user ruling
        2026-12-04: planning is its own button on the Index Runs pages,
        never a step of the ESI update). `open_id` / `open_number` — the
        open run it would re-plan in place (buying.collecting_run_id),
        None when the next press plans a new cycle; `blocked` — why it
        cannot plan yet, else None; `stale_since` — the newest ESI
        update's time when it is newer than the open run's plan (the plan
        nets nothing pulled since), else None. Local rows only."""
        c = conn()
        open_id = buying.collecting_run_id(c)
        number = planned = None
        if open_id is not None:
            number, planned = c.execute(
                "SELECT run_number, planned_start FROM index_run "
                "WHERE index_run_id = ?", (open_id,),
            ).fetchone()
        if not sde_ready():
            blocked = "download the game data first — step 1 of setup"
        elif not store.active_pipelines(c) and not engine.order_plan_lines(c):
            blocked = "add an active pipeline first"
        elif store.latest_esi_snapshot(c) is None:
            blocked = "run an ESI update first"
        else:
            blocked = None
        return {
            "open_id": open_id,
            "open_number": number,
            "planned_start": planned,
            "blocked": blocked,
            "stale_since": (
                _stale_since(c, planned) if open_id is not None else None
            ),
            # User ruling 2026-12-11: when the open run's decisions were
            # last made at the then-current prices (None: planned before
            # price sets were kept — its first ▶ Update stock re-decides).
            "priced_at": (
                store.run_priced_at(c, open_id) if open_id is not None else None
            ),
        }

    # The run pages' macro (m.plan_button) calls it lazily, so only the
    # pages that draw the button pay for it.
    app.jinja_env.globals["plan_action"] = _plan_action

    @app.post("/run")
    def run_plan():
        """▶ Plan index run — from the last stored ESI snapshot and the
        price cache: fast, no network at all.

        v1.29 revision 6 (user ruling R1 2026-09-28: one run per buying
        cycle, kept live): while a run is open (buying.collecting_run_id —
        the newest run, not executed) the button re-plans it IN PLACE
        (engine.plan_index_run's replace_index_run_id: same id and run
        number, planned_start moved to the stored snapshot's fetched_at —
        costing's pre-plan cut, so purchases made since that snapshot stay
        post-plan (review 2026-09-28) — purchases kept); a NEW run is
        created only when none is open, i.e. after Mark executed.

        Revision 7 (user ruling 2026-09-29): it passes the same
        _cycle_cut on every press, so final jobs started
        inside the current buying cycle count as this cycle's wave and
        the plan sizes only the rest.

        User ruling 2026-12-11 — two buttons on the open run, told apart
        by the form's `mode`:

        * ▶ Update stock (`mode` = 'stock'): the re-plan in place above,
          but its DECISIONS — build or buy, the slot allocation,
          the alchemy routes and the for-sale tail — are taken at the
          prices the run was last decided at (store.run_price_set through
          engine.with_price_inputs), so the stock that landed is counted
          and nothing is re-decided; what is still to buy is filled at
          today's book (plan_index_run's fill_snapshot). A run with no
          saved set (planned before the table, or an unreadable set) is
          decided at today's prices once, and says so.
        * Re-Plan @ Today's $$$ (`mode` = 'prices', and the route's
          default — what it always did): every decision again at today's
          prices, as ▶ Re-plan did until this ruling. The button opens
          the /run/preview pop-up first; this POST is its Apply.

        A new run (none open) is always decided at today's prices. Every
        plan decided at today's prices saves its price set."""
        c = conn()
        if not sde_ready():
            flash(
            "download the game data first — the dashboard checklist "
            "has the button"
        )
            return redirect(url_for("dashboard"))
        r = ref()
        settings_ = store.get_settings(c)
        snapshot, skip, notes = _plan_inputs(c, r, settings_)
        for note in notes:
            flash(note)
        if skip is not None:
            kind, message = skip
            flash(message)
            return redirect(
                url_for("pipelines") if kind == "pipelines"
                else url_for("dashboard")
            )
        open_id = buying.collecting_run_id(c)
        # User rulings 2026-10-31: sales observed since the last pull
        # release the for-sale holds before the plan reads them; a settle
        # that failed is said, not swallowed (review #34).
        _matched, settle_clause = _settle_holds(c)
        if settle_clause:
            flash(settle_clause)
        # Review 2026-12-05: a press that found no open run plans a NEW
        # cycle — the engine refuses it (ValueError, below) when another
        # press opened a run in the meantime, instead of adding a second.
        reprice = request.form.get("mode") != "stock"
        decision, fill, saved, gaps = snapshot, None, None, 0
        if open_id is not None and not reprice:
            saved = store.run_price_set(c, open_id)
            if saved is not None:
                try:
                    decision, gaps = engine.with_price_inputs(
                        snapshot, saved["payload"], priced_at=saved["priced_at"]
                    )
                    fill = snapshot
                except ValueError:
                    saved = None  # unreadable: decide at today's, say so below
        # Both caches drive a plan's buy quotes: how old each is rides
        # the flash and, for a plan decided at them, the saved set.
        stamps = _plan_stamps(c, settings_)
        # The price set is written INSIDE the plan's transaction (review
        # 2026-12-11): a plan decided at today's prices records them and
        # its build / buy splits; an ▶ Update stock that priced new types
        # at today's saves the merged set under its own decision time; an
        # ▶ Update stock that changed no price leaves the set alone.
        if saved is None:
            price_set = {"stamps": "; ".join(stamps) or None, "decided": True}
        elif gaps:
            price_set = {
                "stamps": saved["stamps"], "priced_at": saved["priced_at"],
                "decided": False,
            }
        else:
            price_set = None
        try:
            plan = engine.plan_index_run(
                c, r, decision, replace_index_run_id=open_id,
                cycle_cut=_cycle_cut(c), require_no_open_run=open_id is None,
                fill_snapshot=fill, save_price_set=price_set,
            )
        except ValueError as exc:
            # The open run was executed (or a newer one made) while this
            # plan ran: nothing changed — say so and show the runs.
            flash(
                f"run not {'re-planned' if open_id is not None else 'planned'}"
                f" — {exc}; nothing changed"
            )
            return redirect(url_for("runs"))
        except Exception as exc:  # noqa: BLE001 — the sales-step precedent
            # User ruling 2026-12-04: this button is the only thing that
            # plans now, so it carries the guard the ESI update's re-plan
            # step had — the engine rolled its own write back; say what
            # failed and leave the run's previous plan in place.
            log.exception("planning failed")
            try:
                c.rollback()
            except sqlite3.Error:
                pass
            flash(
                f"re-plan failed ({exc}) — "
                + ("the open run keeps its previous plan"
                   if open_id is not None else "no run was planned")
            )
            return redirect(url_for("runs"))
        # A plan moves the buying windows (a new run opens its own, R2; a
        # re-plan moves planned_start, which the windows no longer read
        # but the pre-plan cut does): re-file the purchases now, before
        # either tab is viewed (review 2026-09-28).
        match_message, match_ok = _assign_purchases(c, settings_)
        stamp_text = f" ({'; '.join(stamps)})" if stamps else ""
        if open_id is None:
            what = f"index run {plan.run_number} planned{stamp_text}"
        elif reprice:
            what = (
                f"index run {plan.run_number} re-planned in place at today's "
                f"prices{stamp_text}"
            )
        elif saved is None:
            what = (
                f"index run {plan.run_number} had no saved prices — decided "
                f"at today's{stamp_text}; ▶ Update stock keeps these "
                "decisions from now on"
            )
        else:
            what = (
                f"index run {plan.run_number}: stock updated — its decisions "
                f"stand as priced {saved['priced_at'][:16]} UTC; what is left "
                "to buy is filled at today's book"
                + (
                    f"; {gaps} item{'s' if gaps != 1 else ''} it had no price "
                    "for took today's"
                    if gaps else ""
                )
            )
        flash(
            what
            + (f" — {match_message}" if not match_ok and match_message else "")
        )
        return redirect(url_for("run_detail", index_run_id=plan.index_run_id))

    @app.get("/run/preview")
    def run_plan_preview():
        """The Re-Plan @ Today's $$$ pop-up (user ruling 2026-12-11): what
        deciding the open run again at today's prices would change, as an
        HTML fragment the button's dialog loads — the purchases it adds
        and drops against the plan on the page, the decisions that flip,
        and the for-sale alchemy's worth at today's prices either way.
        Plans with persist=False and writes NOTHING (no hold settle, no
        purchase pass): Apply is the POST /run with mode=prices."""
        c = conn()

        def cannot(message):
            return render_template("_replan_preview.html", error=message)

        if not sde_ready():
            return cannot("download the game data first")
        r = ref()
        settings_ = store.get_settings(c)
        open_id = buying.collecting_run_id(c)
        if open_id is None:
            return cannot("no run is open — ▶ Plan index run plans the next one")
        snapshot, skip, notes = _plan_inputs(c, r, settings_)
        if skip is not None:
            return cannot(skip[1])
        try:
            plan = engine.plan_index_run(
                c, r, snapshot, persist=False, cycle_cut=_cycle_cut(c),
            )
        except Exception as exc:  # noqa: BLE001 — a fragment, never a 500 page
            log.exception("re-plan preview failed")
            try:
                c.rollback()
            except sqlite3.Error:
                pass
            return cannot(f"could not work out the re-plan ({exc})")
        run = c.execute(
            "SELECT run_number, planned_start FROM index_run WHERE index_run_id = ?",
            (open_id,),
        ).fetchone()
        current = c.execute(
            "SELECT * FROM index_run_item WHERE index_run_id = ?", (open_id,)
        ).fetchall()
        return render_template(
            "_replan_preview.html",
            error=None,
            run_number=run["run_number"],
            diff=_replan_diff(r, current, plan),
            notes=notes,
            stamps=_plan_stamps(c, settings_),
            priced_at=store.run_priced_at(c, open_id),
            stale_since=_stale_since(c, run["planned_start"]),
        )

    # -- purchases from ESI (v1.29 revision 3, user rulings 2026-09-28) ------
    #
    # buying.assign_purchases derives every run's run_purchase lines from
    # the stored wallet buys and accepted item exchanges (R1/R2). It runs
    # from web.py only — never from ledger.pull_sales, which has no
    # settings and which buying imports (contract review C1):
    #   * as the fourth step of the ESI update;
    #   * after every call that moves a cycle window or changes who counts
    #     — planning a run, discarding one, run_complete / run_reopen, a
    #     Count buys toggle, removing a character (review 2026-09-28);
    #   * on a Buy tab view of a run with no derived lines, but only when
    #     the pass's inputs changed since the last successful pass (the
    #     stamp below) — a safety net for a pass that failed or a process
    #     restart, never a write on every view.
    # Every call is guarded: matching reads local rows only, and a fault in
    # it must never cost the refresh, the completion or the page that
    # triggered it. buying is imported with the other modules: an import
    # error is a packaging bug that must fail at start-up, not hide as a
    # silently skipped step.
    purchase_pass = {"stamp": None}

    def _purchase_inputs_stamp(c) -> tuple:
        """Everything a matching pass reads, bar what the pass itself
        writes (a contract's k / priced_at / excluded, the run_purchase
        lines): the ingest tables' extent, the runs and their windows,
        who counts, who is internal and the price cache's age. Equal
        stamps mean a new pass would change nothing.

        Revision 4 (contract review A12): plus the settings the pass reads
        — the price region and source and the structure market (purchase
        venues, reference prices), the compressed yields and refining tax
        (the unplanned-ore conversion) and the three live inbound rates
        (runs planned before their columns fall back to them)."""
        return (
            tuple(c.execute(
                "SELECT price_region_id, price_source, capital_market_mode, "
                "capital_structure_id, compressed_ore_yield, "
                "compressed_gas_yield, compressed_reprocess_tax, "
                "freight_in_isk_per_m3, structure_freight_in_isk_per_m3, "
                "freight_in_default_isk_per_m3 FROM settings WHERE id = 1"
            ).fetchone() or ()),
            tuple(c.execute(
                "SELECT COUNT(*), MAX(transaction_id), MAX(fetched_at) "
                "FROM buy_transaction").fetchone()),
            tuple(c.execute(
                "SELECT COUNT(*), MAX(last_seen_at), MAX(items_fetched_at), "
                "SUM(items_status = 'ok') FROM buy_contract").fetchone()),
            tuple(c.execute("SELECT COUNT(*) FROM buy_contract_item").fetchone()),
            tuple(
                tuple(r) for r in c.execute(
                    "SELECT index_run_id, run_number, status, planned_start, "
                    "completed_at FROM index_run ORDER BY index_run_id")
            ),
            tuple(sorted(store.buys_enabled_owners(c))),
            tuple(sorted(ledger.internal_ids(c))),
            tuple(c.execute("SELECT MAX(fetched_at) FROM market_price").fetchone()),
        )

    def _assign_purchases(c, settings_=None) -> tuple[str | None, bool]:
        """Run buying.assign_purchases once; (flash text, ok). The text is
        None when there is nothing worth saying (no game data yet to
        resolve venues against)."""
        if not sde_ready():
            return None, True
        try:
            summary = buying.assign_purchases(
                c, ref(), settings_ or store.get_settings(c)
            )
        except Exception as exc:  # noqa: BLE001 — the sales-step precedent
            log.exception("purchase matching failed")
            try:
                c.rollback()
            except sqlite3.Error:
                pass
            return (
                f"purchase matching failed ({exc}) — each run keeps the "
                "purchases it had"
            ), False
        try:
            purchase_pass["stamp"] = _purchase_inputs_stamp(c)
        except sqlite3.Error:  # the stamp only saves a later view a pass
            purchase_pass["stamp"] = None
        return buying.summary_line(summary), True

    def _assign_on_first_view(c, index_run_id, settings_) -> None:
        """§4: match purchases when a Buy tab opens on a run that has no
        derived lines yet, provided ESI has delivered any purchase at all
        — so an empty pool never writes on a page view — and provided the
        pass's inputs changed since the last successful pass (review
        2026-09-28). Without that last test every view of a run whose
        window simply holds no costed purchase (an executed run older than
        ESI's wallet history, the newest plan before anything is bought)
        re-ran a BEGIN IMMEDIATE pass over every run."""
        if c.execute(
            "SELECT 1 FROM run_purchase WHERE index_run_id = ? "
            "AND esi_kind IS NOT NULL LIMIT 1",
            (index_run_id,),
        ).fetchone() is not None:
            return
        if (
            c.execute("SELECT 1 FROM buy_transaction LIMIT 1").fetchone() is None
            and c.execute("SELECT 1 FROM buy_contract LIMIT 1").fetchone() is None
        ):
            return
        if (
            purchase_pass["stamp"] is not None
            and purchase_pass["stamp"] == _purchase_inputs_stamp(c)
        ):
            return
        _assign_purchases(c, settings_)

    def _run_purchase_records(c, index_run_id):
        """buying.run_purchase_records for the Buy tab's Purchases section,
        or None when the reader fails — the tab then lists the run's
        derived lines instead of failing."""
        try:
            return buying.run_purchase_records(c, index_run_id)
        except Exception:  # noqa: BLE001 — the page still renders
            log.exception("reading the run's purchase records failed")
            return None

    def _purchases_owner(c, index_run_id):
        """The run a SUPERSEDED run's buying cycle went to (C4): the newest
        run while it is still a plan, else None — purchases after the last
        executed run wait for the next plan. The run comes from
        buying.collecting_run_id, so the pointer and the matcher can never
        disagree about where the purchases went."""
        owner_id = buying.collecting_run_id(c)
        if owner_id is None or owner_id == index_run_id:
            return None
        return c.execute(
            "SELECT index_run_id, run_number, status FROM index_run "
            "WHERE index_run_id = ?",
            (owner_id,),
        ).fetchone()

    def _mark_superseded(rows):
        """Derived, never stored: a non-complete run is superseded when any
        newer run exists — only the newest plan is actionable. Rows must be
        ordered index_run_id DESC (newest first)."""
        newest_id = rows[0]["index_run_id"] if rows else None
        out = []
        for r in rows:
            r = dict(r)
            r["superseded"] = (
                r["status"] != "complete"
                and r["index_run_id"] != newest_id
            )
            out.append(r)
        return out

    def _run_figures(totals, kind: str, hulls_from_esi=None) -> dict:
        """One row's revenue / profit cell pair from a costing.CycleTotals:
        net proceeds per cycle, profit per cycle, how many finals had no
        sell quote (left out of both), whether the pair is realized (an
        executed run's Profit tab) or an estimate (the open run), and —
        realized only — whether the units came from the ESI job record
        or the plan's started figure (HullCost.hulls_from_esi, one value
        per run), so the tooltip says which."""
        return {
            "revenue": totals.proceeds,
            "profit": totals.profit,
            "unquoted": totals.unpriced,
            "priced": totals.priced,
            "kind": kind,
            "hulls_from_esi": hulls_from_esi,
            # User ruling 2026-10-31: the alchemy-for-sale share inside
            # the two figures, for the tooltips.
            "alchemy_revenue": totals.alchemy_proceeds,
            "alchemy_profit": totals.alchemy_profit,
            "alchemy_units": totals.alchemy_units,
            # D7: composites whose units are sold without a price or held
            # without a quote (badged apart from the hull count), and the
            # units an ended hold returned to stock (valued at 0).
            "alchemy_unpriced": totals.alchemy_unpriced,
            "alchemy_returned_units": totals.alchemy_returned_units,
        }

    @app.route("/runs")
    def runs():
        """The Index Runs list. Since the user's ruling of 2026-10-24 each
        row carries: the Buy total the run's OPENING plan asked for
        (`index_run.opening_buy_total_isk`, frozen by the engine's INSERT —
        the live sum, which the run's own pages keep showing, shrinks as
        the in-place re-plans net bought stock; a run opened before the
        columns falls back to the live sum and is badged), and revenue and
        profit per cycle: an executed run's are its Profit tab's cycle
        totals (net proceeds at today's quotes for the hulls ESI shows
        installed, and that less the lagged chain cost), the open run's
        the today's-prices what-if Planning → Profit shows (badged est.),
        a superseded plan's none."""
        c = conn()
        all_runs = _mark_superseded(
            c.execute(
                "SELECT r.*, COUNT(i.index_run_item_id) AS items, "
                "SUM(i.recommended_buy_qty * i.price_snapshot) AS live_buy_total, "
                "SUM(CASE WHEN i.recommended_buy_qty > 0 "
                "  AND i.price_snapshot IS NULL THEN 1 ELSE 0 END) "
                "  AS live_buys_unpriced "
                "FROM index_run r LEFT JOIN index_run_item i USING (index_run_id) "
                "GROUP BY r.index_run_id ORDER BY r.index_run_id DESC"
            ).fetchall()
        )
        whatif = None  # the open run's what-if cards, built once if needed
        estimate_failed = False
        for r in all_runs:
            frozen = r.get("opening_buy_total_isk")
            r["buy_total_opening"] = frozen is not None
            r["buy_total"] = frozen if frozen is not None else r["live_buy_total"]
            r["buys_unpriced"] = (
                r.get("opening_buys_unpriced") if frozen is not None
                else r["live_buys_unpriced"]
            ) or 0
            r["figures"] = None
            r["figures_failed"] = False
            r["failed_part"] = None
            # User rulings 2026-10-31 (D2 rule 4): the discard confirm says
            # when the server will refuse — a for-sale hold with installs
            # or releases (run_delete).
            r["discard_blocked"] = (
                bool(_hold_blockers(c, r["index_run_id"]))
                if r["status"] != "complete" else False
            )
            if r["status"] == "complete":
                # One uncostable run (a final whose type left the SDE, say)
                # must not take down the page ▶ Plan and discard redirect
                # to (review 2026-10-24; the _run_purchase_records
                # precedent): that row shows a dash and its Profit tab the
                # error. A run with nothing attributable (no cards) is a
                # dash too — its Profit tab shows no totals, not 0 / 0.
                try:
                    cards = _profit_cards(c, r["index_run_id"])
                    # User rulings 2026-10-31: the run's alchemy for sale
                    # rides in the same figures.
                    alchemy = _alchemy_profit(c, r["index_run_id"])
                except Exception:  # noqa: BLE001 — logged; the list stays up
                    log.exception(
                        "Index Runs list: costing run %s failed", r["index_run_id"]
                    )
                    r["figures_failed"] = True
                    r["failed_part"] = "costing"
                else:
                    if cards or alchemy:
                        r["figures"] = _run_figures(
                            costing.cycle_totals(cards, alchemy),
                            "realized",
                            hulls_from_esi=(
                                bool(cards[0]["cost"].hulls_from_esi) if cards else None
                            ),
                        )
            elif not r["superseded"]:
                if (
                    whatif is None
                    and not estimate_failed
                    and sde_ready()
                    and store.active_pipelines(c)
                ):
                    try:
                        whatif = _whatif_cards(c, ref(), store.get_settings(c))
                    except Exception:  # noqa: BLE001 — logged; the list stays up
                        log.exception("Index Runs list: the open run's estimate failed")
                        estimate_failed = True
                # The open run's own for-sale hold — the units ESI shows
                # installed for sale, at today's quote less the route
                # cost — joins the what-if, computed in its own try so it
                # stands without an active pipeline and survives a failed
                # what-if (review #99).
                alchemy = []
                alchemy_failed = False
                if sde_ready():
                    try:
                        alchemy = _alchemy_profit(c, r["index_run_id"])
                    except Exception:  # noqa: BLE001 — logged; the list stays up
                        log.exception(
                            "Index Runs list: the open run's alchemy estimate failed"
                        )
                        alchemy_failed = True
                if whatif is not None or alchemy:
                    r["figures"] = _run_figures(
                        costing.cycle_totals(whatif or [], alchemy), "estimate",
                    )
                    r["figures"]["hulls_missing"] = (
                        None if whatif is not None
                        else "the hull what-if failed" if estimate_failed
                        else "no active pipeline"
                    )
                    r["figures"]["alchemy_failed"] = alchemy_failed
                else:
                    r["figures_failed"] = estimate_failed or alchemy_failed
                    r["failed_part"] = (
                        "the hull what-if and the alchemy estimate"
                        if estimate_failed and alchemy_failed
                        else "the hull what-if" if estimate_failed
                        else "the alchemy estimate" if alchemy_failed
                        else None
                    )
        show_all = request.args.get("all") == "1"
        return render_template(
            "runs.html",
            runs=(
                all_runs if show_all
                else [r for r in all_runs if not r["superseded"]]
            ),
            superseded_count=sum(1 for r in all_runs if r["superseded"]),
            show_all=show_all,
        )

    @app.post("/runs/<int:index_run_id>/delete")
    def run_delete(index_run_id):
        c = conn()
        run = c.execute(
            "SELECT * FROM index_run WHERE index_run_id = ?", (index_run_id,)
        ).fetchone()
        if run is None:
            abort(404)
        # Executed runs are cost history — never deletable, from any path.
        if run["status"] == "complete":
            abort(400)
        # User rulings 2026-10-31 (D2 rule 4): a run whose for-sale hold
        # shows installed jobs or any release is history the next run
        # builds on — deleting it would drop the sale matches (ON DELETE
        # CASCADE) and hand the installs to the next run's baseline as
        # chain stock.
        blockers = _hold_blockers(c, index_run_id)
        if blockers:
            names = ", ".join(
                sorted({_type_name(ref(), h.composite_type_id) for h in blockers})
            )
            flash(
                f"run {run['run_number']} not discarded — its for-sale hold ({names}) "
                "shows installed jobs or recorded sales; re-plan it instead"
            )
            return redirect(url_for("runs"))
        # v1.29: the run's purchase lines go first — connections open with
        # PRAGMA foreign_keys = ON, and run_purchase references index_run
        # (A29; only planned/active runs ever reach here).
        store.delete_run_purchases(c, index_run_id)
        c.execute(
            "DELETE FROM index_run_item_pipeline WHERE index_run_item_id IN "
            "(SELECT index_run_item_id FROM index_run_item "
            " WHERE index_run_id = ?)",
            (index_run_id,),
        )
        # Schema 16: the run's special-order shares reference its items.
        store.delete_run_order_rows(c, index_run_id)
        c.execute(
            "DELETE FROM index_run_item WHERE index_run_id = ?",
            (index_run_id,),
        )
        c.execute(
            "DELETE FROM index_run_invention WHERE index_run_id = ?",
            (index_run_id,),
        )
        c.execute(
            "DELETE FROM index_run WHERE index_run_id = ?", (index_run_id,)
        )
        store.delete_run_price_set(c, index_run_id)
        c.commit()
        # Discarding the newest plan makes the previous run the newest
        # again, which moves its window (R2): re-file now (review
        # 2026-09-28), as run_complete / run_reopen do.
        message = f"run {run['run_number']} discarded"
        match_message, ok = _assign_purchases(c)
        if not ok and match_message:
            message += f" — {match_message}"
        message += _orders_follow_run(c)
        flash(message)
        return redirect(url_for("runs"))

    def _profit_cards(c, index_run_id) -> list:
        """An EXECUTED run's realized profit cards, one per pipeline
        ATTRIBUTABLE to the run (not the currently-active ones:
        deactivating a pipeline later must not hide the intact cost
        history of its past executed runs), best margin first — the
        Profit tab's table and, since the user's ruling of 2026-10-24,
        what the Index Runs list rolls up into revenue and profit."""
        settings_ = store.get_settings(c)
        attributable = c.execute(
            "SELECT DISTINCT p.* FROM pipeline p "
            "JOIN index_run_item_pipeline a "
            "  ON a.pipeline_id = p.pipeline_id "
            "JOIN index_run_item i "
            "  ON i.index_run_item_id = a.index_run_item_id "
            "WHERE i.index_run_id = ?",
            (index_run_id,),
        ).fetchall()
        cards = []
        for p in attributable:
            cost = costing.hull_cost(
                c, ref(), settings_, index_run_id, p["pipeline_id"]
            )
            if cost is None:
                continue
            info = ref().type_info(p["final_product_type_id"])
            price, net, capital = sell_quote(
                c, settings_, p["final_product_type_id"]
            )
            cards.append(
                {
                    "name": info.name,
                    "cost": cost,
                    "price": price,
                    "net": net,
                    "capital": capital,
                    "margin": (
                        net - cost.total if net is not None else None
                    ),
                }
            )
        cards.sort(
            key=lambda card: card["margin"]
            if card["margin"] is not None
            else float("-inf"),
            reverse=True,
        )
        return cards

    def _alchemy_profit(c, index_run_id) -> list[dict]:
        """A run's alchemy-for-sale rows (user rulings 2026-10-31, D7), one
        per hold of the run with installs or releases, from the loader
        (holds.load — the job record, never the plan's proposal; review
        #1): Planned = the composite units ESI vouches for (badged "plan
        figure" where the record cannot cover an executed window); Sold =
        observed units, the by-hand marks apart, so Planned = Sold + By
        hand + Still held; Realized = Σ observed priced releases' net at
        the sale's venue + Σ priced by-hand price × qty (ruling d: as
        entered, no fee or freight term — the Ledger books the same; a contract sale pays no market
        fees, only the movement term — user ruling 2026-12-11);
        Est. net = units sold in contracts with no attributable price at
        today's net quote (live or not: the sale happened) + the
        remainder at today's quote while the hold is live, 0 once it
        ended (ruling c: "returned to stock"); Cost = the route cost on
        every unit except by-hand marks without a price and, for a live
        hold with no quote, the unsold remainder (a missing quote must
        not read as a loss — review #17); Profit = Realized + Est −
        Cost. Shape for costing.cycle_totals(alchemy=…): cost / proceeds
        / profit / units plus unpriced_units / no_quote /
        returned_units."""
        settings_ = store.get_settings(c)
        r = ref()
        rows = []
        for hold in holds.load(c, r, settings_, run_id=index_run_id):
            if hold.for_sale_qty <= 0 and not hold.releases:
                continue  # a proposal nothing was installed for: no line yet
            type_id = hold.composite_type_id
            info = r.type_info(type_id)
            realized = 0.0
            unpriced_units = 0
            for x in hold.releases:
                qty = int(x["qty"])
                if x["source"] == "manual":
                    if x["unit_price"] is not None:
                        realized += x["unit_price"] * qty
                    continue
                if x["unit_price"] is None:
                    unpriced_units += qty
                    continue
                realized += costing.net_proceeds_at_venue(
                    x["unit_price"], info.freight_volume, settings_,
                    costing.sale_venue(x["location_id"]),
                    capital=False, freight_exempt=costing.freight_out_exempt(type_id),
                    contract=x["source"] == "contract",
                ) * qty
            price, net_unit, _capital = sell_quote(c, settings_, type_id)
            remaining = hold.remaining
            live = hold.live
            no_quote = live and remaining > 0 and net_unit is None
            returned_units = remaining if (not live and remaining > 0) else 0
            if net_unit is None:
                est_unpriced = None if unpriced_units else 0.0
                est_held = None if no_quote else 0.0
            else:
                est_unpriced = unpriced_units * net_unit
                est_held = remaining * net_unit if live else 0.0
            estimate = (
                est_unpriced + est_held
                if est_unpriced is not None and est_held is not None else None
            )
            costed_units = hold.for_sale_qty - hold.manual_unpriced_qty
            if no_quote:
                costed_units -= remaining
            if net_unit is None and unpriced_units:
                # No quote values them either: their cost comes out as the
                # held remainder's does (review 2026-10-31).
                costed_units -= unpriced_units
            costed_units = max(0, costed_units)
            cost = (
                costed_units * hold.route_unit_cost
                if hold.route_unit_cost is not None else None
            )
            proceeds = realized + (estimate or 0.0)
            rows.append({
                "type_id": type_id,
                "name": info.name,
                "run_number": hold.run_number,
                "units": hold.for_sale_qty,
                "plan_figure": hold.plan_figure,
                "sold": hold.observed_qty,
                "manual_priced": hold.manual_priced_qty,
                "manual_unpriced": hold.manual_unpriced_qty,
                "manual": hold.manual_priced_qty + hold.manual_unpriced_qty,
                "remaining": remaining,
                "unpriced_units": unpriced_units,
                "realized": realized,
                "quote": price,
                "net_unit": net_unit,
                "est_unpriced": est_unpriced,
                "estimate": estimate,
                "route_unit": hold.route_unit_cost,
                "costed_units": costed_units,
                "cost": cost,
                "proceeds": proceeds,
                "profit": proceeds - cost if cost is not None else None,
                "no_quote": no_quote,
                "returned": returned_units > 0,
                "returned_units": returned_units,
                "expires_after": hold.expires_after,
                "expiry_words": holds.expiry_words(hold),
                "delivered_at": hold.delivered_at,
                "jobs_end": hold.jobs_end,
                "live": live,
                "status": hold.status,
            })
        rows.sort(key=lambda row: -(row["profit"] or 0.0))
        return rows

    def _settle_holds(c) -> tuple[int | None, str | None]:
        """Account observed sales against the for-sale holds
        (ledger.settle_alchemy_holds) — after a sales pull, before a plan,
        before Mark executed and before Mark sold; GET pages never settle
        (review #95: a page must not sit out the write lock). Returns
        (units matched, flash clause): the clause names the matches, or
        the failure — None matched — so a stale hold is visible rather
        than silent (reviews #34, #96: the connection is rolled back
        first, so no partial release row survives in an open write
        transaction). Never raises."""
        if not sde_ready():
            return 0, None
        try:
            matched = ledger.settle_alchemy_holds(c, ref(), store.get_settings(c))
        except Exception as exc:  # noqa: BLE001 — logged; the page or plan goes on
            log.exception("settling the alchemy holds failed")
            try:
                c.rollback()
            except sqlite3.Error:
                pass
            return None, (
                f"alchemy holds not settled ({exc}) — hold figures lag until the "
                "next update"
            )
        if matched:
            return matched, (
                f"alchemy: {matched:,} units sold matched against the for-sale holds"
            )
        return 0, None

    def _live_holds(c) -> list:
        """The live for-sale holds (holds.live), oldest run first; [] without
        game data or on a failure — a flash clause must never cost the
        page."""
        if not sde_ready():
            return []
        try:
            return holds.live(c, ref(), store.get_settings(c))
        except Exception:  # noqa: BLE001 — logged
            log.exception("reading the alchemy holds failed")
            return []

    def _hold_blockers(c, index_run_id) -> list:
        """The run's holds that refuse a Discard (holds.holds_blocking_delete);
        [] without game data or on a failure."""
        if not sde_ready():
            return []
        try:
            return holds.holds_blocking_delete(
                c, ref(), store.get_settings(c), index_run_id
            )
        except Exception:  # noqa: BLE001 — logged
            log.exception("reading run %s's alchemy holds failed", index_run_id)
            return []

    def _run_profit_context(run, index_run_id) -> dict:
        """run_detail's Profit-view context: realized cost cards for an
        executed run (planned runs show an empty list), plus the run's
        alchemy-for-sale rows (user ruling 2026-10-31)."""
        c = conn()
        settings_ = store.get_settings(c)
        complete = run["status"] == "complete"
        cards = _profit_cards(c, index_run_id) if complete else []
        alchemy = _alchemy_profit(c, index_run_id) if complete else []
        return dict(
            cards=cards,
            alchemy=alchemy,
            totals=costing.cycle_totals(cards, alchemy),
            completed_history=len(costing.completed_sequence(c)),
            broker_rate=costing.broker_fee_rate(settings_),
            sales_tax=costing.sales_tax_rate(settings_),
            settings=settings_,
            # What the ESI-sourced Units are "as of" (user ruling
            # 2026-10-24; review the same day): the last pull that
            # refreshed the job record, None before the first.
            jobs_as_of=store.last_job_pull(c),
        )

    @app.route("/runs/<int:index_run_id>")
    def run_detail(index_run_id):
        c = conn()
        run = c.execute(
            "SELECT * FROM index_run WHERE index_run_id = ?", (index_run_id,)
        ).fetchone()
        if run is None:
            abort(404)
        superseded = (
            run["status"] != "complete"
            and c.execute(
                "SELECT 1 FROM index_run WHERE index_run_id > ? LIMIT 1",
                (index_run_id,),
            ).fetchone()
            is not None
        )
        if request.args.get("view") == "profit":
            return render_template(
                "run_profit.html",
                run=run,
                superseded=superseded,
                **_run_profit_context(run, index_run_id),
            )
        items = c.execute(
            "SELECT i.*, t.name, t.group_id, t.category_id, "
            # (the units the special orders buy on the row — the Buy
            # tab's over-bought cue reads costing.purchase_basis)
            f"g.name AS category, {costing.order_buy_qty_sql('i')} "
            "FROM index_run_item i "
            "JOIN ref_type t ON t.type_id = i.type_id "
            "JOIN ref_group g ON g.group_id = t.group_id "
            "WHERE i.index_run_id = ? ORDER BY i.depth, t.name",
            (index_run_id,),
        ).fetchall()
        settings_ = store.get_settings(c)
        bc = _buy_context(items, ref())
        # Special orders (2026-12-17): which orders share which rows — the
        # tag on the Industry Jobs, Buy and Stockpile lines.
        order_tags = _order_tags(c, index_run_id)
        if request.args.get("view") == "buy":
            # §4 / C1: a run with no derived lines is matched on view —
            # only when there is anything to match and the inputs moved
            # since the last pass (_assign_on_first_view).
            if not superseded:
                _assign_on_first_view(c, index_run_id, settings_)
            return render_template(
                "run_buy.html",
                run=run,
                superseded=superseded,
                purchases_owner=(
                    _purchases_owner(c, index_run_id) if superseded else None
                ),
                settings=settings_,
                order_tags=order_tags,
                **_buy_tab_context(
                    run, items, ref(), settings_, c, bc,
                    esi_records=_run_purchase_records(c, index_run_id),
                    superseded=superseded,
                ),
            )
        unmet = [i for i in items if _unmet_row(i)]
        unmet_qty = {i["type_id"]: _unmet_qty(i) for i in unmet}
        # User rulings 2026-10-31: this run's for-sale holds as the job
        # record shows them (holds.load — read, never settled on a GET:
        # review #95) and the live holds of every run — what a Mark sold
        # releases (delivered, units left), which composites' stock is
        # hidden and until when, which holds this run's Mark executed
        # would end (expires_after == this run's number).
        r = ref()
        run_holds = holds.load(c, r, settings_, run_id=index_run_id)
        all_live = _live_holds(c)
        targets: dict[int, list] = {}
        # The Stockpile note names the latest-ending live hold of each
        # composite (an in-flight one outlasts a delivered one), and only
        # on the open run: an executed plan's hide has no current end.
        hold_until = {
            composite: holds.expiry_words(h)
            for composite, h in holds.latest_ending(all_live).items()
        }
        for h in all_live:
            if h.delivered_at is not None and h.remaining > 0:
                targets.setdefault(h.composite_type_id, []).append(h)
        hold_quotes = {
            h.composite_type_id: sell_quote(c, settings_, h.composite_type_id)[1]
            for h in run_holds
        }
        alchemy = _alchemy_section(
            r, settings_, items, {h.composite_type_id: h for h in run_holds},
            quotes=hold_quotes,
        )
        live_by_composite: dict[int, list] = {}
        for h in all_live:
            live_by_composite.setdefault(h.composite_type_id, []).append(h)
        alchemy_sales = _alchemy_sales(
            alchemy, run_holds, targets=targets, quotes=hold_quotes,
            names={h.composite_type_id: _type_name(r, h.composite_type_id) for h in run_holds},
            all_live=live_by_composite,
        )
        counted = [s for s in alchemy_sales if s["counted"]]
        ending_holds = [
            {
                "run_number": h.run_number,
                "remaining": h.remaining,
                "name": _type_name(r, h.composite_type_id),
                "plan_figure": h.plan_figure,
            }
            for h in all_live
            if h.remaining > 0 and h.expires_after == run["run_number"]
        ] if run["status"] != "complete" else []
        final_ids, final_net_margin = _final_margin_badges(
            c, r, settings_, items
        )
        # Revision 7 (contract review amendment 9): a final whose whole
        # wave is installed this cycle builds nothing, so it would drop
        # out of both job tables — exactly when its "installed N/M" cue
        # matters. _job_rows keeps it, with no job to run.
        builds_mfg = _job_rows(items, 1, final_ids)
        builds_reaction = _job_rows(items, 11, final_ids)
        window = buying.run_window(c, index_run_id)
        template = (
            "run_chain.html" if request.args.get("view") == "chain"
            else "run_detail.html"
        )
        return render_template(
            template,
            run=run,
            superseded=superseded,
            final_ids=final_ids,
            items=items,
            order_tags=order_tags,
            final_net_margin=final_net_margin,
            # v1.29 (ruling 2026-09-24): purchasing lives on the Buy tab.
            # `buys` survives here for the wallet stat alone (its count and
            # the "exceeds wallets" badge); every other buy-side key —
            # venue_qty, the Multibuy blocks, the compressed section, the
            # unpriced / split / unsourced / via-compressed counts — is
            # passed to run_buy.html instead and nothing on this page or
            # the Stockpile tab reads it any more.
            buys=bc["buys"],
            builds=builds_mfg,
            reactions=builds_reaction,
            builds_grouped=_group_by_category(ref(), builds_mfg),
            reactions_grouped=_group_by_category(ref(), builds_reaction),
            cycle_cut_label=_cut_label(window.lo) if window else None,
            struct_builds=bc["struct_builds"],
            struct_buys=bc["struct_buys"],
            struct_slots=bc["struct_slots"],
            alchemy=alchemy,
            # The run's holds carry the yield the figures were frozen at
            # (D1); the intro's percentage follows them (test writers
            # 2026-10-31), the Settings value only where no hold exists.
            alchemy_yield=next(
                (h.yield_ for h in run_holds if h.yield_), settings_.alchemy_reprocess_yield
            ),
            **_chain_context(r, items, hold_until if run["status"] != "complete" else None),
            **_install_context(r, settings_, items),
            unmet=unmet,
            low_stock=[i for i in items if i["low_stock"]],
            buy_total=bc["buy_total"],
            # User ruling 2026-12-20: the special orders' "To have ready"
            # items this plan counts on — not in the Buy total.
            order_ready=bc["order_ready"],
            settings=settings_,
            # v1.27.1: the strip counts the jobs to RUN NOW, the plan's
            # allocation beside it where stock feeds fewer — against the
            # pool the run was planned against (schema 11; the settings'
            # figure on runs planned before it was persisted).
            mfg_pool=_run_pool(run, "manufacturing_slots_available", settings_.manufacturing_slots),
            reaction_pool=_run_pool(run, "reaction_slots_available", settings_.reaction_slots),
            mfg_slots_used=sum(_jobs_to_run(i) for i in builds_mfg),
            mfg_slots_planned=sum(
                i["jobs_allocated"] or 0 for i in builds_mfg
            ),
            reaction_slots_used=sum(_jobs_to_run(i) for i in builds_reaction),
            reaction_slots_planned=sum(
                i["jobs_allocated"] or 0 for i in builds_reaction
            ),
            alchemy_slots_used=sum(_jobs_to_run(a["item"]) for a in alchemy),
            alchemy_slots_planned=sum(
                a["item"]["jobs_allocated"] or 0 for a in alchemy
            ),
            # Schema 14: the for-sale alchemy — the "Sell in Jita" panel
            # and the For sale stat (both absent without for-sale jobs or
            # a hold). The stat and the Total sum only the rows in
            # flight, delivered or not installed (D7); the job count is
            # the cut-adjusted one, the plan's beside it on hover (#35).
            alchemy_sales=alchemy_sales,
            # The stat: what is still to sell (active quantities); the Total
            # row: the counted rows' Sell qty (pile + new jobs).
            for_sale_qty=sum(s["active_qty"] for s in counted),
            for_sale_total_qty=sum(s["sell_qty"] for s in counted),
            for_sale_profit=sum(s["profit_isk"] or 0.0 for s in counted),
            for_sale_unquoted=any(
                s["active_qty"] > 0 and s["profit_isk"] is None for s in counted
            ),
            for_sale_jobs=sum(s["jobs"] for s in counted),
            for_sale_jobs_planned=sum(s["jobs_planned"] for s in counted),
            for_sale_hold_qty=sum(s["held_active"] for s in counted),
            for_sale_plan_figure=any(s.get("plan_figure") for s in counted),
            ending_holds=ending_holds,
        )

    def sell_quote(c, settings_, type_id):
        """(sell price, net proceeds/hull, is_capital) for one final —
        capital-class hulls quote from the structure market cache with
        their own fees and movement cost, everything else from the Jita
        region cache (v1.6)."""
        # v1.27.0: hoisted to ledger.final_quote so the Ledger prices its
        # finals the same way; this closure is the profit pages' name for it.
        return ledger.final_quote(c, ref(), settings_, type_id)

    # -- ledger ------------------------------------------------------------

    # -- special orders (schema 16, user rulings 2026-12-17) ----------------
    #
    # One-off ship orders, built beside the pipelines. The tab issues no
    # buy or build instruction of its own: what an order needs in a run is
    # on that run's Industry Jobs and Buy lists, tagged with its name.
    # Saving an order re-works the SCHEDULE (the forward ledger and each
    # line's earliest index, scheduled index and warnings) and never a
    # run — the open run takes a change in on its next ▶ Update stock or
    # Re-Plan @ Today's $$$ (user ruling 2026-12-04).

    def _order_prices(c, r, settings_) -> costing.OrderPrices:
        """Today's cached prices for everything planning may price —
        what the stages still ahead are estimated at."""
        type_ids = engine.demand_type_ids(c, r)
        prices, venues, _units, _region_wide, adjusted = _price_maps(
            c, r, settings_, type_ids
        )
        # ... and the cached order books, so a purchase still ahead is
        # priced at the fill of what the open orders buy (review
        # 2026-12-18) — the same walk the plan's sourcing pass makes.
        fill = None
        snapshot, skip, _notes = _plan_inputs(c, r, settings_)
        if skip is None:
            ladders = engine._LadderLookup(snapshot, settings_, r)

            def fill(type_id, units):
                if not ladders.has_ladder(type_id):
                    return None
                return ladders.direct_fill(type_id, units)

        return costing.OrderPrices(
            prices=prices, adjusted=adjusted, venues=venues, fill=fill,
            buy_totals=costing.order_estimate_totals(c),
        )

    def _refresh_orders(c) -> str | None:
        """Work the open orders' schedule out again and write it. None on
        success, else why it could not be done (nothing was written)."""
        # (the open orders, and a delivered one the open run still
        # carries — engine.order_plan_lines)
        if not engine.order_plan_lines(c):
            engine.write_order_ledger(c, None)
            c.commit()
            return None
        if not sde_ready():
            return _behind(c, "download the game data first")
        r = ref()
        snapshot, skip, _notes = _plan_inputs(c, r, store.get_settings(c))
        if skip is not None:
            return _behind(c, f"the schedule is not worked out yet — {skip[1]}")
        snapshot = _at_run_prices(c, snapshot)
        try:
            engine.refresh_order_schedule(c, r, snapshot, cycle_cut=_cycle_cut(c))
        except Exception as exc:  # noqa: BLE001 — a save must not 500 on it
            log.exception("special-order schedule failed")
            try:
                c.rollback()
            except sqlite3.Error:
                pass
            return _behind(c, f"the schedule could not be worked out ({exc})")
        return None

    def _behind(c, note: str) -> str:
        """The schedule could not be worked out after a change: leave the
        mark the Special Orders page reads (store.set_orders_dirty), so
        the stored schedule and build-ahead list are not shown as
        current once the message is gone (third check 2026-12-19: a
        whole order deleted with the refresh failing left no trace —
        the reasons on the page are read from the orders that remain).
        Returns `note`."""
        try:
            store.set_orders_dirty(c)
            c.commit()
        except sqlite3.Error:
            log.exception("could not mark the special-order schedule as behind")
        return note

    def _at_run_prices(c, snapshot):
        """`snapshot` priced as the open run was last DECIDED — the set
        ▶ Update stock decides at (engine.with_price_inputs) — or as it
        is where no run is open or the run has no readable set (a plan
        made now would be decided at today's prices too).

        The orders' schedule is a decision of the run like any other:
        which units the market beats building is judged against the
        chain cost and the order book of those prices. Worked out at
        today's prices instead, Recalculate and every order save
        disagreed with the run's own ▶ Update stock whenever the two
        price sets differed at all — once "the market beats building" is
        counted in units of book depth, on the user's own data with no
        price move — and the "not on the run yet" banner came back after
        every save (second check of the 2026-12-18 review's fixes).
        Only Re-Plan @ Today's $$$ moves the run, and the schedule with
        it, to today's prices (user ruling 2026-12-11) — kept by the
        user's ruling of 2026-12-20 (review question B)."""
        open_id = buying.collecting_run_id(c)
        saved = store.run_price_set(c, open_id) if open_id is not None else None
        if saved is None:
            return snapshot
        try:
            decision, _gaps = engine.with_price_inputs(
                snapshot, saved["payload"], priced_at=saved["priced_at"]
            )
        except ValueError:
            return snapshot  # unreadable: today's, as the next plan decides
        return decision

    def _mark_removed(c, line_ids) -> tuple[int | None, bool]:
        """Before order lines are deleted: mark the NEWEST run where its
        plan holds a share of any of them (the delete cascades those
        shares away). (the open run's id, does the OPEN run carry them)
        — an executed newest run is marked too: reopened, it is open
        again with the deleted order still on its lists (second check
        2026-12-19), and the mark is read only while a run is open."""
        newest = c.execute(
            "SELECT index_run_id FROM index_run ORDER BY index_run_id DESC LIMIT 1"
        ).fetchone()
        open_id = buying.collecting_run_id(c)
        if newest is None:
            return open_id, False
        # (every run that carries them: with the next run already
        # planned, the executed one before it holds the order's shares
        # too — discard the new run and reopen that one, and its lists
        # still carry what was deleted; third check 2026-12-19)
        for run in c.execute("SELECT index_run_id FROM index_run").fetchall():
            if store.run_carries_lines(c, run["index_run_id"], line_ids):
                store.set_orders_removed(c, run["index_run_id"], True)
        carried = store.run_carries_lines(c, newest["index_run_id"], line_ids)
        return open_id, carried and open_id == newest["index_run_id"]

    def _still_listed(c, open_id, carried: bool) -> str:
        """What a delete adds to its message when the open run's lists
        carry what was deleted (they are not touched: saving an order
        never re-plans a run)."""
        if not carried:
            return ""
        number = c.execute(
            "SELECT run_number FROM index_run WHERE index_run_id = ?", (open_id,)
        ).fetchone()["run_number"]
        return (
            f" — index run {number} still lists its jobs and purchases until "
            "▶ Update stock on the run page"
        )

    def _orders_follow_run(c) -> str:
        """After a run is executed, reopened or discarded the index a
        plan would be made for has changed: work the open orders'
        schedule out again, so the forward ledger, the build-ahead list
        and the lines' costs do not go on describing the run as it was
        (review 2026-12-18). The schedule only — no run is re-planned.
        What to add to the route's message when that could not be done.
        The run's own change is committed by now: nothing here may turn
        it into an error page."""
        try:
            note = _refresh_orders(c)
        except Exception as exc:  # noqa: BLE001 — the route has succeeded
            log.exception("special-order schedule failed after a run change")
            try:
                c.rollback()
            except sqlite3.Error:
                pass
            note = _behind(c, f"the schedule could not be worked out ({exc})")
        return f" — special orders: {note}" if note else ""

    def _order_hull(r, name) -> int:
        """The ship a line names; ValueError saying what is wrong."""
        name = (name or "").strip()
        if not name:
            raise ValueError("name the hull")
        try:
            type_id = r.type_id(name)
        except KeyError:
            raise ValueError(f"unknown item {name!r} — use the name as in game")
        info = r.type_info(type_id)
        if (
            info.category_id != config.CATEGORY_SHIP
            or r.blueprint_for_product(type_id) is None
        ):
            raise ValueError(f"{info.name} is not a ship that can be built")
        return type_id

    def _order_number(form, key, cast=float, minimum=None):
        """An optional numeric field: None when blank; ValueError naming
        the field when it is not a number or below `minimum`."""
        if not (form.get(key) or "").strip():
            return None
        value = _form_number(form, key, cast)
        if minimum is not None and value < minimum:
            raise ValueError(key)
        return value

    def _order_blueprint_setup(c, r, line_id, new: bool = False) -> None:
        """Give a line the blueprint figures it starts from. Every one of
        them is the LINE's own from then on (user ruling 2026-12-18): an
        order reads nothing from the Pipelines page after this, and it
        writes nothing there or on the blueprint's own setting — an
        explicit blueprint_setting beats the intermediate defaults for
        every plan, so a pin written from an order changed the standard
        runs and outlived the order (review 2026-12-17).

        A NEW line of a hull one of the pipelines makes starts from that
        pipeline's figures — its invention choice, or its Runs / BPC and
        BPC cost — copied once: the likeliest blueprint for the same
        hull. Any line: an invented hull with more than one source (a
        relic tier) starts from the first, highest-chance one — what the
        Invention select shows — so it resolves from the start; a bought
        copy with nothing entered takes the figures last entered for
        that hull; and ME / TE are written where the line has none
        (engine.order_default_me_te)."""
        line = store.special_order_line(c, line_id)
        if line is None:
            return
        pipeline = engine.order_hull_pipeline(c, line["type_id"]) if new else None
        if pipeline is not None:
            capable = bool(r.invention_sources_for_product(line["type_id"]))
            fill: dict = {}
            if costing.resolve_invention(r, pipeline) is not None:
                fill["blueprint_mode"] = "invented"
                fill["decryptor_type_id"] = pipeline["decryptor_type_id"]
                fill["invention_source_blueprint_id"] = pipeline[
                    "invention_source_blueprint_id"
                ]
            else:
                if line["runs_per_bpc"] is None and pipeline["runs_per_bpc"]:
                    fill["runs_per_bpc"] = pipeline["runs_per_bpc"]
                if line["bpc_cost_isk"] is None and pipeline["bpc_cost_isk"]:
                    fill["bpc_cost_isk"] = pipeline["bpc_cost_isk"]
                cost_now = fill.get("bpc_cost_isk", line["bpc_cost_isk"])
                mode = "bpc" if (cost_now or 0) > 0 else ("bpo" if capable else None)
                if mode is not None:
                    fill["blueprint_mode"] = mode
            if fill:
                store.update_special_order_line(c, line_id, **fill)
                line = store.special_order_line(c, line_id)
        mode = engine.order_blueprint_mode(r, line)
        fill = {}
        if mode == "invented" and line["invention_source_blueprint_id"] is None:
            sources = r.invention_sources_for_product(line["type_id"])
            if len(sources) > 1:
                fill["invention_source_blueprint_id"] = sources[0].t1_blueprint_id
        if mode == "bpc":
            remembered = store.order_bpc_default(c, line["type_id"])
            if remembered is not None:
                fill.update(
                    {
                        key: remembered[key]
                        for key in ("bpc_cost_isk", "runs_per_bpc")
                        if line[key] is None and remembered[key] is not None
                    }
                )
        if line["me"] is None or line["te"] is None:
            me, te = engine.order_default_me_te(c, r, line)
            if line["me"] is None:
                fill["me"] = me
            if line["te"] is None:
                fill["te"] = te
        if fill:
            store.update_special_order_line(c, line_id, **fill)

    def _order_line_from_form(c, r, order_id, form) -> int:
        """Add the hull a form describes to an order — the ship and the
        quantity; the line takes the order's target index (user ruling
        2026-12-17). The new line's id."""
        type_id = _order_hull(r, form.get("hull"))
        quantity = _order_number(form, "quantity", int, 1)
        if quantity is None:
            raise ValueError("quantity")
        bpc_cost = _order_number(form, "bpc_cost", float, 0)
        runs_per_bpc = _order_number(form, "runs_per_bpc", int, 1)
        line_id = store.add_special_order_line(
            c, order_id, type_id, quantity,
            sale_price_isk=_order_number(form, "sale_price", float, 0),
            bpc_cost_isk=bpc_cost,
            runs_per_bpc=runs_per_bpc,
        )
        if bpc_cost is not None or runs_per_bpc is not None:
            store.remember_order_bpc_default(c, type_id, bpc_cost, runs_per_bpc)
        _order_blueprint_setup(c, r, line_id, new=True)
        return line_id

    def _orders_done(message, note=None, anchor=None):
        flash(message + (f" — {note}" if note else ""))
        return redirect(url_for("special_orders", _anchor=anchor))

    def _bad_field(exc) -> str:
        words = {
            "quantity": "the quantity must be a whole number of at least 1",
            "target": "the target index must be a whole number of at least 1",
            "sale_price": "the sale price must be a number, 0 or more",
            "bpc_cost": "the BPC cost must be a number, 0 or more",
            "decryptor": "pick a decryptor from the list",
            "runs_per_bpc": "runs per BPC must be a whole number of at least 1",
            "me": "ME must be 0 to 10",
            "te": "TE must be 0 to 20",
        }
        return words.get(str(exc), str(exc))

    @app.get("/orders", endpoint="special_orders")
    def special_orders_tab():
        c = conn()
        if not sde_ready():
            return render_template("special_orders.html", ready=False)
        r = ref()
        settings_ = store.get_settings(c)
        today = _order_prices(c, r, settings_)
        invention_rows = []
        if engine._order_invention_demand(c, r)[0]:
            snapshot = engine.snapshot_from_state(
                c, prices=today.prices, adjusted=today.adjusted,
                buy_venue=today.venues,
            )
            if snapshot is not None:
                invention_rows = engine.invention_stockpile(
                    c, r, snapshot, cycle_cut=_cycle_cut(c)
                )["orders"]
        return render_template(
            "special_orders.html",
            ready=True,
            settings=settings_,
            decryptors=r.decryptors(),
            blueprint_names={
                source.t1_blueprint_id: r.type_info(source.t1_blueprint_id).name
                for line in store.special_order_lines(c)
                for source in r.invention_sources_for_product(line["type_id"])
            },
            **_orders_context(
                c, r, settings_, today,
                lambda type_id: sell_quote(c, settings_, type_id)[0],
                invention_rows,
            ),
        )

    @app.post("/orders")
    def special_order_create():
        """Open an order: its name, its nickname and its target index
        (user ruling 2026-12-17). Its hulls are added afterwards, on the
        order itself — an order with none yet commits nothing."""
        c = conn()
        if not sde_ready():
            return _orders_done("download the game data first")
        try:
            target = _order_number(request.form, "target", int, 1)
            if target is None:
                raise ValueError("target")
            order_id = store.create_special_order(
                c, request.form.get("name"), request.form.get("note"),
                nickname=request.form.get("nickname"), target_run_number=target,
            )
        except ValueError as exc:
            c.rollback()
            return _orders_done(f"order not added — {_bad_field(exc)}")
        c.commit()
        return _orders_done(
            "order added — now add its hulls", anchor=f"order-{order_id}"
        )

    @app.post("/orders/<int:order_id>/lines")
    def special_order_line_add(order_id):
        c = conn()
        if store.special_order(c, order_id) is None:
            abort(404)
        try:
            _order_line_from_form(c, ref(), order_id, request.form)
        except ValueError as exc:
            c.rollback()
            return _orders_done(
                f"hull not added — {_bad_field(exc)}", anchor=f"order-{order_id}"
            )
        c.commit()
        return _orders_done("hull added", _refresh_orders(c), f"order-{order_id}")

    @app.post("/orders/lines/<int:line_id>")
    def special_order_line_save(line_id):
        c = conn()
        line = store.special_order_line(c, line_id)
        if line is None:
            abort(404)
        r = ref()
        form = request.form
        anchor = f"order-{line['order_id']}"
        try:
            quantity = _order_number(form, "quantity", int, 1)
            if quantity is None:
                raise ValueError("quantity")
            bpc_cost = _order_number(form, "bpc_cost", float, 0)
            runs_per_bpc = _order_number(form, "runs_per_bpc", int, 1)
            me = _order_number(form, "me", int, 0)
            te = _order_number(form, "te", int, 0)
            if me is not None and me > 10:
                raise ValueError("me")
            if te is not None and te > 20:
                raise ValueError("te")
            fields = {
                "quantity": quantity,
                "sale_price_isk": _order_number(form, "sale_price", float, 0),
            }
            # The blueprint, set up like a Pipelines row (user ruling
            # 2026-12-17) and the LINE's own in every figure (user ruling
            # 2026-12-18 — nothing is read from a pipeline of the same
            # hull, and nothing is written there or on the blueprint's
            # own setting): the Invention select decides — a decryptor
            # (or none) = invented, its runs / ME / TE and cost computed;
            # Off = the figures typed beside it, a bought copy where a
            # BPC cost is entered, else an original. A control the form
            # did not carry (disabled while invention is on, or an older
            # page) leaves its figure as it is; so does a blank ME / TE.
            capable = bool(r.invention_sources_for_product(line["type_id"]))
            choice = (form.get("decryptor") or "").strip()
            if "bpc_cost" in form:
                fields["bpc_cost_isk"] = bpc_cost
            if "runs_per_bpc" in form:
                fields["runs_per_bpc"] = runs_per_bpc
            if me is not None:
                fields["me"] = me
            if te is not None:
                fields["te"] = te
            cost_now = bpc_cost if "bpc_cost" in form else line["bpc_cost_isk"]
            manual = "bpc" if (cost_now or 0) > 0 else ("bpo" if capable else None)
            if capable and "decryptor" in form and choice != "off":
                fields["blueprint_mode"] = "invented"
                try:
                    fields["decryptor_type_id"] = (
                        None if choice in ("", "none") else int(choice)
                    )
                except ValueError:
                    raise ValueError("decryptor") from None
                source = _order_number(form, "source", int, 1)
                if source is not None:
                    fields["invention_source_blueprint_id"] = source
            elif capable and "decryptor" in form:
                fields["blueprint_mode"] = manual
                fields["decryptor_type_id"] = None
            elif "bpc_cost" in form and (
                engine.order_blueprint_mode(r, line) != "invented"
            ):
                fields["blueprint_mode"] = manual
            store.update_special_order_line(c, line_id, **fields)
        except ValueError as exc:
            c.rollback()
            return _orders_done(f"line not saved — {_bad_field(exc)}", anchor=anchor)
        if bpc_cost is not None or runs_per_bpc is not None:
            store.remember_order_bpc_default(
                c, line["type_id"], bpc_cost, runs_per_bpc
            )
        _order_blueprint_setup(c, r, line_id)
        c.commit()
        return _orders_done("line saved", _refresh_orders(c), anchor)

    @app.post("/orders/lines/<int:line_id>/delete")
    def special_order_line_delete(line_id):
        c = conn()
        line = store.special_order_line(c, line_id)
        if line is None:
            abort(404)
        open_id, carried = _mark_removed(c, [line_id])
        store.delete_special_order_line(c, line_id)
        c.commit()
        return _orders_done(
            "line removed" + _still_listed(c, open_id, carried),
            _refresh_orders(c), f"order-{line['order_id']}",
        )

    @app.post("/orders/<int:order_id>")
    def special_order_save(order_id):
        c = conn()
        if store.special_order(c, order_id) is None:
            abort(404)
        status = (request.form.get("status") or "").strip() or None
        try:
            # The target index is the order's (user ruling 2026-12-17):
            # changing it moves every hull of the order. A form that does
            # not carry the field (a closed order's) leaves it alone; one
            # that posts it blank is refused — an order always has one.
            target = _order_number(request.form, "target", int, 1)
            if target is None and "target" in request.form:
                raise ValueError("target")
            store.update_special_order(
                c, order_id,
                name=request.form.get("name"),
                note=request.form.get("note"),
                nickname=request.form.get("nickname"),
                status=status,
                target_run_number=target,
            )
        except ValueError as exc:
            c.rollback()
            return _orders_done(
                f"order not saved — {_bad_field(exc)}", anchor=f"order-{order_id}"
            )
        c.commit()
        words = {
            "delivered": "order marked delivered — it commits nothing more",
            "cancelled": "order cancelled — its slots and stock are released",
            "open": "order reopened",
        }.get(status, "order saved")
        if status == "cancelled":
            # User ruling 2026-12-20 (question I): the books only — and
            # only the hulls a pipeline was making in the run that
            # started them (_order_hull_books).
            books = _order_hull_books(c)
            taken = plain = 0
            shared = False
            for line in store.special_order_lines(c):
                if line["order_id"] == order_id:
                    units = books.get(line["line_id"], (0, 0, False))
                    taken += units[0]
                    plain += units[1]
                    shared = shared or units[2]
            both = taken + plain

            def one(count, singular, plural):
                return singular if count == 1 else plural

            if taken and not plain:
                words += (
                    f"; its {taken:,} started hull{one(taken, '', 's')} now "
                    f"count{one(taken, 's', '')} as the pipelines' on the Profit "
                    "tab and the Index Runs list"
                )
            elif taken:
                words += (
                    f"; of its {both:,} started hulls, {taken:,} now "
                    f"count{one(taken, 's', '')} as the pipelines' on the Profit "
                    f"tab and the Index Runs list — the other {plain:,} "
                    f"{one(plain, 'is', 'are')} on no pipeline's books for the run "
                    f"that started {one(plain, 'it', 'them')}, and "
                    f"stay{one(plain, 's', '')} plain hangar stock"
                )
            elif plain:
                words += (
                    f"; its {plain:,} started hull{one(plain, '', 's')} "
                    f"{one(plain, 'is', 'are')} on no pipeline's books for the run "
                    f"that started {one(plain, 'it', 'them')}: plain hangar stock, "
                    "in no pipeline's figures"
                )
            if taken and shared:
                words += (
                    " (another pipeline shares that hull's row: each pipeline "
                    "that makes the hull counts its share of them, so the cards "
                    "can move by more or by fewer)"
                )
        if status == "delivered":
            # The open run keeps what it already lists for the order
            # (engine.order_plan_lines) — its record of the order's cost.
            carried = {line["order_id"] for line in engine.order_plan_lines(c)}
            if order_id in carried:
                words += (
                    f"; index run {engine.planning_run_number(c)} keeps what it "
                    "lists for it until it is executed"
                )
        return _orders_done(words, _refresh_orders(c), f"order-{order_id}")

    @app.post("/orders/<int:order_id>/delete")
    def special_order_delete(order_id):
        c = conn()
        if store.special_order(c, order_id) is None:
            abort(404)
        open_id, carried = _mark_removed(
            c,
            [line["line_id"] for line in store.special_order_lines(c)
             if line["order_id"] == order_id],
        )
        store.delete_special_order(c, order_id)
        c.commit()
        return _orders_done(
            "order deleted" + _still_listed(c, open_id, carried), _refresh_orders(c)
        )

    @app.post("/orders/recalculate")
    def special_orders_recalculate():
        c = conn()
        note = _refresh_orders(c)
        open_id = buying.collecting_run_id(c)
        used = _schedule_prices(
            c,
            c.execute(
                "SELECT * FROM index_run WHERE index_run_id = ?", (open_id,)
            ).fetchone() if open_id is not None else None,
        )
        prices = (
            f"the prices index {used['run_number']} was decided at" if used
            else "today's prices"
        )
        return _orders_done(
            f"schedule recalculated from the last ESI update and {prices}"
            if note is None else "schedule not recalculated",
            note,
        )

    @app.route("/ledger", endpoint="ledger")
    def ledger_tab():
        """Sales of pipeline finals (v1.27.0): wallet transactions, orders
        and contracts persisted by the ESI refresh, each costed against
        the latest priced run executed on or before it (v1.27.1,
        ledger.CostVintages) — recomputed on every load, nothing saved.
        Named ledger_tab: a nested `def ledger` would make `ledger` a local
        of create_app and shadow the module for every closure here."""
        c = conn()
        window = request.args.get("window") or str(ledger.DEFAULT_WINDOW)
        pool_size = c.execute("SELECT COUNT(*) FROM pool_character").fetchone()[0]
        if not sde_ready():
            return render_template(
                "ledger.html", view=None, window=window, sde_build=None,
                pool_size=pool_size, settings=None,
            )
        settings_ = store.get_settings(c)
        view = ledger.build_view(
            c, ref(), settings_, window,
            fmt_isk=isk_sig,
            fmt_qty=app.jinja_env.filters["qty"],
            show_all_rows=request.args.get("rows") == "all",
        )
        return render_template(
            "ledger.html",
            view=view,
            window=view["window"].key,
            settings=settings_,
            broker_rate=costing.broker_fee_rate(settings_),
            sales_tax=costing.sales_tax_rate(settings_),
            sde_build=ref().sde_build(),
            pool_size=pool_size,
        )

    # -- net worth -----------------------------------------------------------

    @app.route("/networth", endpoint="networth_tab")
    def networth_tab():
        """Net worth over time (schema 15): the snapshots every ESI update
        records, drawn from stored rows alone. ?window= 1 / 7 / 30 / 365 /
        all; ?show= the components the chart draws (absent = all)."""
        c = conn()
        pool_size = c.execute("SELECT COUNT(*) FROM pool_character").fetchone()[0]
        window = networth.normalise_window(request.args.get("window"))
        if not sde_ready():
            return render_template(
                "networth.html", view=None, window=window, sde_build=None,
                pool_size=pool_size,
            )
        view = networth.build_view(
            c, ref(), window, networth.parse_shown(request.args.get("show")),
            fmt_isk=isk_sig,
        )
        return render_template(
            "networth.html",
            view=view,
            window=window,
            settings=store.get_settings(c),
            sde_build=ref().sde_build(),
            pool_size=pool_size,
        )

    @app.post("/networth/import-jeve")
    def networth_import_jeve():
        """Import jEveAssets' tracker history from the file the user
        picked (user requests 2026-12-04 / 12-05): an upload, so nothing
        is assumed about where jEveAssets keeps it. The owners Magoo
        knows by name, points before Magoo's own first capture,
        replacing any earlier import (networth.import_jeve). A
        successful import ends the tab's first-use offer; from then on
        the import lives under Settings."""
        c = conn()
        back = (
            url_for("settings") + "#networth"
            if request.form.get("next") == "settings"
            else url_for("networth_tab", window="all")
        )
        upload = request.files.get("tracker")
        if upload is None or not upload.filename:
            flash("jEveAssets history not imported — choose the tracker.json file first")
            return redirect(back)
        # Review 2026-12-05: the upload is read with a cap (years of
        # tracker history are a few MB; the app sets no global
        # MAX_CONTENT_LENGTH because other forms post without a bound).
        body = upload.read(_TRACKER_MAX_BYTES + 1)
        if len(body) > _TRACKER_MAX_BYTES:
            flash(
                "jEveAssets history not imported — that file is larger than "
                f"{_TRACKER_MAX_BYTES // (1024 * 1024)} MB, which no "
                "tracker.json is"
            )
            return redirect(back)
        try:
            result = networth.import_jeve(c, networth.parse_jeve(body))
        except (ValueError, OverflowError, OSError, sqlite3.IntegrityError) as exc:
            # import_jeve skips a malformed point itself and rolls back on
            # anything else; the wider catch is the backstop that keeps a
            # damaged file a flash instead of a 500 (review 2026-12-05).
            flash(f"jEveAssets history not imported — {exc}")
            return redirect(back)
        if not result.owners:
            flash(
                "jEveAssets history not imported — none of the "
                f"{result.ignored_owners} owners in that file is a character or "
                "corporation logged in here (they are matched by name; a "
                "corporation appears after the first ESI update)"
            )
            return redirect(back)
        if not result.snapshots:
            flash(
                "jEveAssets history not imported — that file holds no point "
                "older than Magoo's own first snapshot"
            )
            return redirect(back)
        networth.hide_import_prompt(c)
        flash(
            f"imported {result.snapshots} jEveAssets points for "
            f"{', '.join(result.owners)} ({result.first[:10]} to "
            f"{result.last[:10]}), at jEveAssets' own prices — "
            f"{result.ignored_owners} other owners in the file were left out. "
            "Import again or remove them under Settings › Net Worth"
        )
        return redirect(url_for("networth_tab", window="all"))

    @app.post("/networth/import-jeve/hide")
    def networth_import_jeve_hide():
        """End the Net Worth tab's first-use offer without importing."""
        networth.hide_import_prompt(conn())
        return redirect(url_for("networth_tab", window=request.form.get("window") or None))

    @app.post("/networth/import-jeve/remove")
    def networth_import_jeve_remove():
        c = conn()
        removed = networth.remove_jeve_import(c)
        c.commit()
        flash(f"removed {removed} imported jEveAssets points")
        return redirect(url_for("settings") + "#networth")

    @app.route("/profit")
    def profit():
        """The today's-prices what-if moved to Planning → Profit
        (2026-08-24); this endpoint stays as a redirect for bookmarks."""
        return redirect(url_for("planning"))

    @app.post("/runs/<int:index_run_id>/alchemy/<int:composite_id>/sold")
    def alchemy_hold_sold(index_run_id, composite_id):
        """Mark units of a composite's for-sale pile sold by hand (user
        rulings 2026-10-31, D4): a sale ESI cannot see (a direct trade, a
        hand-over). The quantity is spread oldest run first over the
        composite's LIVE holds whose jobs have DELIVERED and still have
        units — the pile that exists, whichever run's page posted it
        (review #101) — one 'manual' row per hold touched, after a settle
        so a sale already pulled is never marked twice (review #33). An
        optional price (ISK received per unit, ruling d) books the units
        as revenue as entered, with no fee or freight term; blank books
        neither revenue nor cost. Every row can be undone
        (alchemy_release_undo)."""
        c = conn()
        run = c.execute(
            "SELECT run_number FROM index_run WHERE index_run_id = ?", (index_run_id,)
        ).fetchone()
        if run is None:
            abort(404)
        back = redirect(url_for("run_detail", index_run_id=index_run_id))
        if not sde_ready():
            flash("download the game data first — the holds read the game's routes")
            return back
        r = ref()
        settings_ = store.get_settings(c)
        name = _type_name(r, composite_id)
        raw_qty = (request.form.get("qty") or "").strip().replace(",", "")
        raw_price = (request.form.get("price") or "").strip().replace(",", "")
        try:
            qty = int(raw_qty) if raw_qty else None
            price = float(raw_price) if raw_price else None
        except ValueError:
            flash(f"{name}: invalid number in qty or price — nothing changed")
            return back
        if price is not None and (not math.isfinite(price) or price < 0):
            flash(f"{name}: the price is ISK received per unit, 0 or more — nothing changed")
            return back
        _matched, settle_clause = _settle_holds(c)
        if settle_clause:
            flash(settle_clause)
        # The room is read and the marks are written under ONE write lock
        # (ledger._begin, as the settle does — review 2026-10-31): two
        # overlapping submits, or an ESI update's settle in between, can
        # otherwise both mark the same pile.
        ledger._begin(c)
        try:
            composite_holds = [
                h for h in holds.load(c, r, settings_) if h.composite_type_id == composite_id
            ]
            live_ = [h for h in composite_holds if h.live]
            targets = [h for h in live_ if h.delivered_at is not None and h.remaining > 0]
            if not targets:
                c.rollback()
                # D4's refusals, by what the record shows.
                running = [h for h in live_ if h.delivered_at is None and h.installed]
                standing = [h for h in live_ if h.plan_figure]
                if not live_:
                    flash(f"no live for-sale hold of {name} — nothing changed")
                elif running:
                    h = running[0]
                    end = (
                        f"run {h.run_number}'s jobs end {h.jobs_end:%Y-%m-%d %H:%M}"
                        if h.jobs_end else f"run {h.run_number}'s jobs are still running"
                    )
                    if h.delivered_units:
                        # Staggered batches: Mark sold waits for the last job
                        # (delivered_at is set only once none is in flight).
                        flash(
                            f"{name}: run {h.run_number}'s for-sale jobs are still "
                            f"delivering — mark sold once the last one lands ({end})"
                        )
                    else:
                        flash(f"{name}: nothing delivered to mark sold yet — {end}")
                elif standing:
                    # A live hold is for_sale_qty > 0; with no job installed it
                    # can only be the plan's figure standing in for an
                    # uncovered executed window.
                    h = standing[0]
                    flash(
                        f"{name}: run {h.run_number}'s hold stands at the plan's figure — "
                        "nothing to mark sold until an ESI update shows its jobs delivered"
                    )
                else:
                    flash(
                        f"{name}: nothing left to mark sold — every delivered unit is "
                        "accounted for"
                    )
                return back
            room = sum(h.remaining for h in targets)
            if qty is None or qty < 1:
                c.rollback()
                flash(f"{name}: enter at least 1 — {room:,} still held")
                return back
            applied: list[tuple[int, int]] = []
            left = qty
            for h in targets:  # oldest run first (holds.live's order)
                take = min(h.remaining, left)
                if take <= 0:
                    continue
                store.add_alchemy_release(
                    c, h.index_run_id, composite_id, take, "manual",
                    unit_price=price, unit_cost=h.route_unit_cost,
                )
                applied.append((h.run_number, take))
                left -= take
                if left <= 0:
                    break
            c.commit()
        except BaseException:
            c.rollback()
            raise
        words = "; ".join(f"{take:,} marked sold — run {n}'s hold" for n, take in applied)
        message = f"{name}: {words}"
        if left > 0:
            message += f"; {left:,} not applied: nothing else delivered"
        message += (
            f" (booked as revenue at {price:,.2f} ISK per unit, as entered — no fees "
            "deducted)"
            if price is not None
            else " (no price: these units book neither revenue nor cost)"
        )
        flash(message)
        return back

    @app.post("/runs/<int:index_run_id>/alchemy/release/<int:release_id>/undo")
    def alchemy_release_undo(index_run_id, release_id):
        """Undo one by-hand mark (user rulings 2026-10-31, D4): the units
        are held for sale again. Only a 'manual' row on a LIVE hold — an
        observed sale stays matched, and an ended hold's history stays
        as it was."""
        c = conn()
        back = redirect(url_for("run_detail", index_run_id=index_run_id))
        row = c.execute(
            "SELECT * FROM alchemy_hold_release WHERE release_id = ?", (release_id,)
        ).fetchone()
        if row is None:
            flash("that by-hand mark is already gone — nothing changed")
            return back
        if row["source"] != "manual":
            flash("only a by-hand mark can be undone — an observed sale stays matched")
            return back
        if not sde_ready():
            flash("download the game data first — the holds read the game's routes")
            return back
        r = ref()
        hold = next(
            (
                h for h in holds.load(c, r, store.get_settings(c), run_id=row["index_run_id"])
                if h.composite_type_id == row["composite_type_id"]
            ),
            None,
        )
        if hold is None or not hold.live:
            flash(
                "that hold is no longer live — its by-hand mark stays as history; "
                "nothing changed"
            )
            return back
        store.delete_release(c, release_id)
        c.commit()
        flash(
            f"{_type_name(r, row['composite_type_id'])}: the by-hand mark of "
            f"{int(row['qty']):,} on run {hold.run_number}'s hold is undone — "
            f"{hold.remaining + int(row['qty']):,} held for sale again"
        )
        return back

    @app.post("/runs/<int:index_run_id>/complete")
    def run_complete(index_run_id):
        c = conn()
        run = c.execute(
            "SELECT * FROM index_run WHERE index_run_id = ?", (index_run_id,)
        ).fetchone()
        if run is None:
            abort(404)
        # A second POST (a stale page, a second window) would move
        # completed_at — the open run's buying window — and with it every
        # hold the window anchors (review 2026-10-31): refuse it, and a run
        # that is not the newest (a superseded plan) with it.
        if run["status"] == "complete":
            flash(f"run {run['run_number']} is already executed — nothing changed")
            return redirect(url_for("run_detail", index_run_id=index_run_id))
        # costing.completed_sequence orders by run_number: completing a
        # run OLDER than an already-executed one would splice it mid-
        # cost-history and silently reprice every later completed run's
        # lagged inputs. (Reopen + re-complete of the LATEST completed
        # run stays fine — only strictly-older run_numbers are blocked.)
        newer = c.execute(
            "SELECT 1 FROM index_run WHERE status = 'complete' "
            "AND run_number > ? LIMIT 1",
            (run["run_number"],),
        ).fetchone()
        if newer is not None:
            flash(
                "a newer run is already executed — completing this one "
                "would rewrite cost history (reopen the newer executed "
                "runs first if that is really the intent)"
            )
            return redirect(url_for("run_detail", index_run_id=index_run_id))
        # A newer PLANNED run (a superseded plan beside the open one): only
        # the newest run can be marked executed (review 2026-10-31).
        newest = c.execute("SELECT MAX(run_number) FROM index_run").fetchone()[0]
        if newest is not None and run["run_number"] < newest:
            flash(
                f"run {run['run_number']} is not the newest run — only the newest run "
                f"can be marked executed (discard or execute run {newest} first)"
            )
            return redirect(url_for("run_detail", index_run_id=index_run_id))
        # User rulings 2026-10-31 (D4): settle BEFORE the status change,
        # so a sale pulled late lands on this run's hold while its window
        # is still open; then name the holds this Mark executed ends
        # (ruling b: a hold lives one full run after its jobs deliver —
        # review #125).
        _matched, settle_clause = _settle_holds(c)
        before = _live_holds(c)
        # What the run built as the orders' stages, kept with the run
        # (store.run_stage_built): the shares it is read from go with an
        # order that is deleted later.
        store.stamp_run_stages(c, index_run_id)
        c.execute(
            "UPDATE index_run SET status = 'complete', "
            "completed_at = datetime('now'), "
            "actual_start = COALESCE(actual_start, datetime('now')) "
            "WHERE index_run_id = ?",
            (index_run_id,),
        )
        c.commit()
        after = _live_holds(c)
        # Executing closes this run's buying cycle at completed_at (R2):
        # re-file the purchases now, not at the next ESI update (C1).
        message = (
            "run marked executed — it now feeds cost history; "
            "▶ Plan index run opens the next cycle"
        )
        # The Profit tab's Units read the ESI job record, which only an
        # update refreshes (review 2026-10-24): the run's cycle has just
        # closed AFTER every logged pull, so the tab keeps the plan's
        # started figure until the next update records the jobs installed
        # through Mark executed (pre-release review 2026-10-25) — say so,
        # so the plan's figure is not mistaken for ESI's.
        jobs_as_of = store.last_job_pull(c)
        if jobs_as_of:
            message += (
                f" — Profit-tab Units keep the plan's started figure until the "
                f"next ⟳ Update from ESI records the jobs installed through Mark "
                f"executed (the job record is as of {jobs_as_of})"
            )
        for words in holds.changed_words(ref(), before, after):
            message += f" — {words}"
        if settle_clause:
            message += f" — {settle_clause}"
        match_message, ok = _assign_purchases(c)
        if not ok:
            message += f" — {match_message}"
        message += _orders_follow_run(c)
        flash(message)
        return redirect(url_for("run_detail", index_run_id=index_run_id))

    @app.post("/runs/<int:index_run_id>/reopen")
    def run_reopen(index_run_id):
        c = conn()
        run = c.execute(
            "SELECT run_number, status FROM index_run "
            "WHERE index_run_id = ?",
            (index_run_id,),
        ).fetchone()
        if run is None:
            abort(404)
        # Symmetric with run_complete's guard: reopening a MID-history
        # executed run is the splice that actually reprices every later
        # run's lagged inputs — reopen newest-first instead.
        if run["status"] == "complete":
            newer = c.execute(
                "SELECT 1 FROM index_run WHERE status = 'complete' "
                "AND run_number > ? LIMIT 1",
                (run["run_number"],),
            ).fetchone()
            if newer is not None:
                flash(
                    "a newer run is still executed — reopen the newest "
                    "executed run first (reopening this one mid-history "
                    "would silently reprice every later run's costs)"
                )
                return redirect(
                    url_for("run_detail", index_run_id=index_run_id)
                )
            # User rulings 2026-10-31 (the plan's forced consequence): a
            # reopened run that is not the newest has no buying window, so
            # its for-sale hold could neither be read from the job record
            # nor expire — the newer plan goes first.
            newer_planned = c.execute(
                "SELECT run_number FROM index_run WHERE status != 'complete' "
                "AND run_number > ? ORDER BY run_number LIMIT 1",
                (run["run_number"],),
            ).fetchone()
            if newer_planned is not None:
                flash(
                    f"discard run {newer_planned['run_number']} first — a reopened "
                    "run that is not the newest has no buying window, so its "
                    "for-sale hold could neither be read from ESI nor expire"
                )
                return redirect(
                    url_for("run_detail", index_run_id=index_run_id)
                )
        before = _live_holds(c)
        c.execute(
            "UPDATE index_run SET status = 'planned', completed_at = NULL "
            "WHERE index_run_id = ?",
            (index_run_id,),
        )
        c.commit()
        after = _live_holds(c)
        # Reopening moves the window bound back (R2): re-file now (C1).
        message = "run reopened — excluded from cost history"
        # v1.29 revision 6 (contract review A6): reopening the newest run
        # makes it the OPEN run again, and the next ▶ Re-plan re-plans it
        # in place (user ruling 2026-12-04: an ESI update no longer does)
        # — its executed plan is then not kept. Say so.
        if buying.collecting_run_id(c) == index_run_id:
            message += (
                "; it is the open run again — ▶ Update stock re-plans it "
                "from current stock"
            )
        # User rulings 2026-10-31: a hold the ending run's Mark executed
        # dropped is live again (ruling b) — say so (review #125).
        for words in holds.changed_words(ref(), before, after, reopened=index_run_id):
            message += f" — {words}"
        match_message, ok = _assign_purchases(c)
        if not ok:
            message += f" — {match_message}"
        message += _orders_follow_run(c)
        flash(message)
        return redirect(url_for("run_detail", index_run_id=index_run_id))

    return app
