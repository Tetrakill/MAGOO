"""Net Worth (schema 15, user request 2026-12-03): what the whole account
is worth over time, split by where the value sits.

Every ESI update ends with one *capture*: for each counted owner (every
authed character and every corporation a pool character belongs to, each
with its own Count net worth toggle on the ESI tab) it reads

- ``wallet``        ISK in the character wallet / every corp division
- ``assets``        every asset wherever it sits (no tracked-system
                    filter, fitted and deployed items included; blueprint
                    copies are worth nothing on a market and count 0)
- ``sell_orders``   the units still on the owner's open sell orders
- ``buy_escrow``    the ISK escrowed behind its open buy orders
- ``manufacturing`` the output of running manufacturing / reaction jobs
- ``contracts``     the items inside outstanding item exchanges and
                    auctions the owner issued
- ``couriers``      collateral of courier contracts: the goods of a
                    courier the owner issued (outstanding or in transit —
                    ESI lists no items for a courier, so its collateral
                    stands in for them) and the ISK the owner posted on a
                    courier it accepted and is hauling

and values every item at **Jita 4-4's cheapest sell order** (user ruling
2026-12-03: Jita sell for everything, never CCP's average price) —
except unrefined reaction products and compressed ore / gas, which are
worth what they refine into at the Settings yields (ruling 2026-12-05;
refine_recipes). One
paged pull of The Forge's sell book prices every held type. A type Jita
does not sell (capital hulls cannot enter high-sec) falls back to the
configured structure market's cheapest sell; a type with a quote on
neither is valued 0 and counted as unpriced. A quote is kept for
PRICE_MAX_AGE (7 days) after it was fetched: a type whose last Jita order
was bought out stays at its last known price rather than dropping the
graph to 0 for a day, and past that age the quote no longer counts, so
the type moves on to the structure quote or to unpriced (review
2026-12-05).

A capture is all-or-nothing. Any feed that fails for a reason other
than "this login may not read it" (403), or a price pull that fails,
writes no snapshot at all — a point on the graph is never a partial sum.
A 403 is steady state (no role, missing scope): the feed is recorded as
a gap on the snapshot and the page says which.

The figures are frozen at capture time. Stored per owner, so the toggle
is honoured at read time as well: switching an owner off removes it from
the whole graph instead of drawing a cliff on the day it was switched.
An owner that is off is not pulled; each snapshot taken meanwhile carries
its last stored figures forward (save_snapshot), so switching it back on
draws a flat stretch, not a dip, across the time it was off.
"""

from __future__ import annotations

import json
import logging
import math
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import httpx

from . import config, esi, market, store

log = logging.getLogger(__name__)

# Display order; the chart's line order and the legend's.
COMPONENTS = (
    "wallet",
    "assets",
    "sell_orders",
    "buy_escrow",
    "manufacturing",
    "contracts",
    "couriers",
)
# The chart's lines: the total, then the components. Each can be hidden
# (?show=), the total included — with it gone the scale follows the
# components, which is the only way a 2 B line reads beside a 700 B one.
TOTAL = "total"
LINES = (TOTAL, *COMPONENTS)
LABELS = {
    "wallet": "Wallet",
    "assets": "Assets",
    "sell_orders": "Sell orders",
    "buy_escrow": "Buy orders",
    "manufacturing": "Manufacturing",
    "contracts": "Contracts",
    "couriers": "Couriers",
}
# base.html's series tokens (DESIGN.md, the Series-Hue Rule): identity
# hues in a fixed order — a component keeps its hue whatever is shown.
TONES = {
    "wallet": "s1",
    "assets": "s2",
    "sell_orders": "s3",
    "buy_escrow": "s4",
    "manufacturing": "s5",
    "contracts": "s6",
    "couriers": "dim",
}
HELP = {
    "wallet": "ISK in the character wallets and every corporation wallet division",
    "assets": "every asset wherever it sits, fitted and deployed items included, "
              "at Jita sell; blueprint copies count 0",
    "sell_orders": "units still on open sell orders, at Jita sell (not the listed price)",
    "buy_escrow": "ISK escrowed behind open buy orders",
    "manufacturing": "output of running manufacturing and reaction jobs, at Jita sell",
    "contracts": "items inside outstanding item exchanges and auctions you issued, at Jita sell",
    "couriers": "collateral of couriers you issued (the goods in the package) plus "
                "collateral you posted on couriers you are hauling",
}
# Components made of items (priced), as opposed to plain ISK.
ITEM_COMPONENTS = ("assets", "sell_orders", "manufacturing", "contracts")

# The views of the page's drop-down (user ruling 2026-12-05, replacing
# the 1 Year / All tabs): the last N days, rolling to now, or everything
# (the default is 1 year since 2026-12-06).
WINDOWS = (1, 7, 30, 365)
WINDOW_LABELS = {"1": "1 day", "7": "7 days", "30": "30 days", "365": "1 year", "all": "All"}
# User ruling 2026-12-06: both tabs open on 1 year, not All.
DEFAULT_WINDOW = "365"

JITA_SOURCE = "jita_sell"
STRUCTURE_SOURCE = "nw_structure"
# How long a stored quote keeps pricing a type no pull quotes any more
# (review 2026-12-05). Without a bound the last known price never
# expired: a type listed once at Jita 4-4, even at an absurd price, kept
# that price for good AND never reached the structure fallback, which
# only types with no Jita row at all were offered. A week still bridges
# the bought-out-for-a-day case the last known price exists for.
PRICE_MAX_AGE = timedelta(days=7)

FAMILY_LABEL = {
    "wallet": "wallet",
    "assets": "assets",
    "jobs": "industry jobs",
    "orders": "market orders",
    "contracts": "contracts",
    # Review 2026-12-05: the contract list answered but the items of a
    # listed contract did not — a gap of its own, so the note does not
    # claim the whole contracts feed was unreadable.
    "contract_items": "the items inside a listed contract",
}
CORP_ROLE = {
    "wallet": "Accountant",
    "assets": "Director",
    "jobs": "Factory Manager",
    "orders": "Accountant or Trader",
    "contracts": "a corporation member",
    "contract_items": "a corporation member",
}

_ACTIVE_JOB_STATUSES = ("active", "paused", "ready")
_REACTION_ACTIVITIES = (9, 11)
_LISTED_CONTRACT_TYPES = ("item_exchange", "auction")
NPC_CORP_MAX = 2_000_000

Owner = tuple[str, int]  # ("character" | "corporation", id)


class CaptureSkipped(Exception):
    """The capture cannot run at all; the message says why."""


@dataclass
class Holdings:
    """What the counted owners hold, before pricing."""

    isk: dict[tuple[Owner, str], float] = field(default_factory=dict)
    items: dict[tuple[Owner, str, int], int] = field(default_factory=dict)
    gaps: list[tuple[str, int, str]] = field(default_factory=list)
    owners: list[Owner] = field(default_factory=list)

    def add_isk(self, owner: Owner, component: str, amount: float) -> None:
        if amount:
            key = (owner, component)
            self.isk[key] = self.isk.get(key, 0.0) + float(amount)

    def add_item(self, owner: Owner, component: str, type_id: int, qty: int) -> None:
        if qty > 0:
            key = (owner, component, int(type_id))
            self.items[key] = self.items.get(key, 0) + int(qty)

    def type_ids(self) -> set[int]:
        return {type_id for (_owner, _component, type_id) in self.items}


@dataclass(frozen=True)
class Capture:
    snapshot_id: int
    total: float
    owners: int
    unpriced_types: int
    gaps: int


# ---------------------------------------------------------------------------
# Owners
# ---------------------------------------------------------------------------


def counted_owners(conn) -> set[Owner]:
    """Owners whose net worth counts NOW: pool characters and recorded
    corporations with Count net worth on. Read by the capture (whom to
    pull) and by the page (whose stored history to show)."""
    owners: set[Owner] = {
        ("character", row["character_id"])
        for row in conn.execute(
            "SELECT character_id FROM pool_character WHERE count_net_worth = 1"
        )
    }
    owners |= {
        ("corporation", row["corporation_id"])
        for row in conn.execute(
            "SELECT corporation_id FROM esi_corp WHERE count_net_worth = 1"
        )
    }
    return owners


def owner_names(conn) -> dict[Owner, str]:
    names: dict[Owner, str] = {
        ("character", row["character_id"]): row["character_name"]
        for row in conn.execute(
            "SELECT character_id, character_name FROM pool_character"
        )
    }
    for row in conn.execute("SELECT corporation_id, corporation_name FROM esi_corp"):
        names[("corporation", row["corporation_id"])] = (
            row["corporation_name"] or f"corporation {row['corporation_id']}"
        )
    return names


# ---------------------------------------------------------------------------
# Gather (network): what every counted owner holds
# ---------------------------------------------------------------------------


def _none_on_403(fetch):
    """None = this login may not read the feed (no role, missing scope):
    a steady state the snapshot records as a gap. Anything else raises
    and stops the capture."""
    try:
        return fetch()
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 403:
            return None
        raise


def gather(conn, ref, raw: dict | None = None) -> Holdings:
    """Read every counted owner's wallet, assets, jobs, orders and
    contracts. ``raw`` is esi.raw_capture()'s dict from the refresh_state
    pass and the Ledger's sales pull that just ran: their payloads are
    reused, the rest is fetched (review 2026-12-05: the open orders and
    contracts listings too — the Ledger files them only for the owners it
    read in full, so a Count-sales-off owner is still fetched here).
    Corporation membership comes from ``raw`` alone — the capture only
    ever follows a real ESI refresh (CaptureSkipped otherwise)."""
    raw = raw or {}
    pool = store.pool_characters(conn)
    counted = counted_owners(conn)
    corp_rows = store.corp_settings(conn)
    members: dict[int, list[int]] = {}
    corp_of: dict[int, int] = {}
    for character in pool:
        character_id = character["character_id"]
        corporation_id = raw.get(("corp_of", character_id))
        if corporation_id is None:
            raise CaptureSkipped(
                "the ESI snapshot did not read the pool's corporations"
            )
        corp_of[character_id] = corporation_id
        if corporation_id >= NPC_CORP_MAX:
            members.setdefault(corporation_id, []).append(character_id)

    def corp_counted(corporation_id: int) -> bool:
        row = corp_rows.get(corporation_id)
        return corporation_id in members and (
            row is None or bool(row["count_net_worth"])
        )

    characters = [
        c["character_id"] for c in pool if ("character", c["character_id"]) in counted
    ]
    corps = [k for k in members if corp_counted(k)]
    holdings = Holdings(
        owners=[("character", c) for c in characters]
        + [("corporation", k) for k in corps]
    )
    if not holdings.owners:
        return holdings

    answered: dict[tuple[int, str], int] = {}

    def corp_feed(corporation_id: int, family: str, raw_kind: str | None, fetch):
        """The first pool member's answer that is not a 403; None after
        every member was refused (recorded as a gap)."""
        if raw_kind is not None and (raw_kind, corporation_id) in raw:
            return raw[(raw_kind, corporation_id)]
        for character_id in members[corporation_id]:
            payload = _none_on_403(lambda: fetch(conn, character_id, corporation_id))
            if payload is not None:
                answered[(corporation_id, family)] = character_id
                return payload
        holdings.gaps.append(("corporation", corporation_id, family))
        return None

    def char_feed(character_id: int, family: str, raw_kind: str | None, fetch):
        if raw_kind is not None and (raw_kind, character_id) in raw:
            return raw[(raw_kind, character_id)]
        payload = _none_on_403(lambda: fetch(conn, character_id))
        if payload is None:
            holdings.gaps.append(("character", character_id, family))
        return payload

    # -- wallets and assets -------------------------------------------------
    for corporation_id in corps:
        owner = ("corporation", corporation_id)
        isk = corp_feed(corporation_id, "wallet", "corp_wallet", esi.fetch_corp_wallets)
        if isk is not None:
            holdings.add_isk(owner, "wallet", isk)
        assets = corp_feed(corporation_id, "assets", "corp_assets", esi.fetch_corp_assets)
        _add_assets(holdings, owner, assets)
    for character_id in characters:
        owner = ("character", character_id)
        isk = char_feed(character_id, "wallet", "char_wallet", esi.fetch_character_wallet)
        if isk is not None:
            holdings.add_isk(owner, "wallet", isk)
        assets = char_feed(character_id, "assets", "char_assets", esi.fetch_assets)
        _add_assets(holdings, owner, assets)

    # -- industry jobs: corporation feeds claim their jobs first -----------
    seen_jobs: set[int] = set()
    for corporation_id in members:
        if corporation_id in corps:
            jobs = corp_feed(
                corporation_id, "jobs", "corp_jobs", esi.fetch_corp_industry_jobs
            )
            _add_jobs(holdings, ("corporation", corporation_id), jobs, seen_jobs, ref)
        else:
            # Not counted: its jobs must still never land on a character
            # whose own feed repeats them.
            for job in raw.get(("corp_jobs", corporation_id)) or ():
                seen_jobs.add(job.get("job_id"))
    for character_id in characters:
        jobs = char_feed(character_id, "jobs", "char_jobs", esi.fetch_industry_jobs)
        _add_jobs(holdings, ("character", character_id), jobs, seen_jobs, ref)

    # -- market orders ------------------------------------------------------
    seen_orders: set[int] = set()
    for corporation_id in corps:
        orders = corp_feed(
            corporation_id, "orders", "corp_orders", esi.fetch_corp_orders
        )
        for order in orders or ():
            _add_order(holdings, ("corporation", corporation_id), order, seen_orders)
    for character_id in characters:
        orders = char_feed(
            character_id, "orders", "char_orders", esi.fetch_character_orders
        )
        for order in orders or ():
            if order.get("is_corporation"):
                # Placed for the corporation: its escrow and its goods.
                corporation_id = corp_of[character_id]
                if corporation_id not in corps:
                    continue
                owner = ("corporation", corporation_id)
            else:
                owner = ("character", character_id)
            _add_order(holdings, owner, order, seen_orders)

    # -- contracts ------------------------------------------------------------
    seen_sides: set[tuple[int, str]] = set()
    owner_set = set(holdings.owners)
    for corporation_id in corps:
        contracts = corp_feed(
            corporation_id, "contracts", "corp_contracts", esi.fetch_corp_contracts
        )
        # The login that read the listing reads its items: this pass's own
        # answer, else the member the Ledger's pull filed with the listing
        # (review 2026-12-05 — the first pool member may lack the role and
        # its 403 would leave the contract's goods out as a gap).
        via = (
            answered.get((corporation_id, "contracts"))
            or raw.get(("corp_contracts_via", corporation_id))
            or members[corporation_id][0]
        )
        for contract in contracts or ():
            _add_contract(
                conn, holdings, contract, owner_set, seen_sides,
                lambda cid, v=via, k=corporation_id: esi.fetch_corp_contract_items(
                    conn, v, k, cid
                ),
            )
    for character_id in characters:
        contracts = char_feed(
            character_id, "contracts", "char_contracts", esi.fetch_character_contracts
        )
        for contract in contracts or ():
            _add_contract(
                conn, holdings, contract, owner_set, seen_sides,
                lambda cid, c=character_id: esi.fetch_character_contract_items(
                    conn, c, cid
                ),
            )
    return holdings


def _add_assets(holdings: Holdings, owner: Owner, assets) -> None:
    for asset in assets or ():
        if asset.get("is_blueprint_copy"):
            continue  # a copy has no market; an original is priced like any item
        holdings.add_item(owner, "assets", asset["type_id"], asset.get("quantity") or 0)


def _add_jobs(holdings: Holdings, owner: Owner, jobs, seen: set[int], ref) -> None:
    for job in jobs or ():
        job_id = job.get("job_id")
        if job_id in seen:
            continue
        seen.add(job_id)
        if job.get("status") not in _ACTIVE_JOB_STATUSES:
            continue
        activity = job.get("activity_id")
        if activity != 1 and activity not in _REACTION_ACTIVITIES:
            continue  # lab jobs: the blueprint is still an asset
        product_id = job.get("product_type_id")
        if not product_id:
            continue
        blueprint = ref.blueprint_for_product(product_id)
        portion = blueprint.portion_size if blueprint else 1
        holdings.add_item(
            owner, "manufacturing", product_id, (job.get("runs") or 0) * portion
        )


def _add_order(holdings: Holdings, owner: Owner, order: dict, seen: set[int]) -> None:
    order_id = order.get("order_id")
    if order_id in seen:
        return
    seen.add(order_id)
    if order.get("is_buy_order"):
        holdings.add_isk(owner, "buy_escrow", order.get("escrow") or 0.0)
    else:
        holdings.add_item(
            owner, "sell_orders", order["type_id"], order.get("volume_remain") or 0
        )


def _stored_contract_items(conn, contract_id: int):
    """The Ledger already keeps the items of issued contracts: read them
    instead of spending a contract-group call. None = not on file."""
    row = conn.execute(
        "SELECT items_status FROM sale_contract WHERE contract_id = ?",
        (contract_id,),
    ).fetchone()
    if row is None or row["items_status"] != "ok":
        return None
    return [
        {
            "type_id": r["type_id"],
            "quantity": r["quantity"],
            "raw_quantity": r["raw_quantity"],
            "is_included": bool(r["is_included"]),
        }
        for r in conn.execute(
            "SELECT type_id, quantity, raw_quantity, is_included "
            "FROM sale_contract_item WHERE contract_id = ?",
            (contract_id,),
        )
    ]


def _add_contract(conn, holdings, contract, owners, seen, fetch_items) -> None:
    contract_id = contract.get("contract_id")
    kind = contract.get("type")
    status = contract.get("status")
    if contract.get("for_corporation"):
        issuer: Owner = ("corporation", contract.get("issuer_corporation_id"))
    else:
        issuer = ("character", contract.get("issuer_id"))
    collateral = contract.get("collateral") or 0.0
    if issuer in owners and (contract_id, "issuer") not in seen:
        if kind == "courier" and status in ("outstanding", "in_progress"):
            seen.add((contract_id, "issuer"))
            holdings.add_isk(issuer, "couriers", collateral)
        elif kind in _LISTED_CONTRACT_TYPES and status == "outstanding":
            seen.add((contract_id, "issuer"))
            items = _stored_contract_items(conn, contract_id)
            if items is None:
                try:
                    items = fetch_items(contract_id)
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code != 403:
                        raise
                    items = None  # this login may not read the items
                    # Review 2026-12-05: a 403 is a gap like any other
                    # refused feed — recorded (once per owner) so the page
                    # says the contract's goods were left out.
                    gap = (issuer[0], issuer[1], "contract_items")
                    if gap not in holdings.gaps:
                        holdings.gaps.append(gap)
            for item in items or ():
                if not item.get("is_included") or item.get("raw_quantity") == -2:
                    continue  # asked for in return, or a blueprint copy
                holdings.add_item(
                    issuer, "contracts", item["type_id"], item.get("quantity") or 0
                )
    if kind == "courier" and status == "in_progress":
        acceptor_id = contract.get("acceptor_id")
        for acceptor in (("character", acceptor_id), ("corporation", acceptor_id)):
            if acceptor in owners and (contract_id, "acceptor") not in seen:
                seen.add((contract_id, "acceptor"))
                holdings.add_isk(acceptor, "couriers", collateral)


# ---------------------------------------------------------------------------
# Prices (network): Jita sell for every held type
# ---------------------------------------------------------------------------


def fetch_jita_sells(type_ids, workers: int = market.FETCH_WORKERS) -> dict[int, float]:
    """{type_id: Jita 4-4's cheapest sell order with volume left} for the
    wanted types, from ONE paged pull of The Forge's whole sell book —
    the per-type pull the planner uses would be one request per held type,
    and a whole account holds thousands. Types Jita does not sell are
    absent. Raises on any failed page: a partial book would misprice."""
    wanted = {int(t) for t in type_ids}
    if not wanted:
        return {}
    url = f"{esi.ESI_BASE}/markets/{config.THE_FORGE_REGION_ID}/orders/"
    best: dict[int, float] = {}
    lock = threading.Lock()

    def reduce(orders) -> None:
        with lock:
            for order in orders:
                type_id = order["type_id"]
                if (
                    type_id not in wanted
                    or order.get("is_buy_order")
                    or order.get("location_id") != config.JITA_44_STATION_ID
                    or int(order.get("volume_remain") or 0) <= 0
                ):
                    continue
                price = order["price"]
                if type_id not in best or price < best[type_id]:
                    best[type_id] = price

    def page(client, number: int):
        resp = esi.esi_request(
            url, params={"order_type": "sell", "page": number}, client=client
        )
        if resp.status_code in (420, 429):
            raise RuntimeError("ESI is rate-limiting the market pull")
        if resp.status_code == 404 and number > 1:
            return None  # the book shrank while it was being read
        resp.raise_for_status()
        return resp

    with httpx.Client(timeout=60.0) as client:
        first = page(client, 1)
        reduce(first.json())
        pages = esi._int_header(first.headers, "X-Pages", 1)
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(page, client, n) for n in range(2, pages + 1)]
            for future in as_completed(futures):
                resp = future.result()
                if resp is not None:
                    reduce(resp.json())
    return best


def fetch_structure_sells(conn, settings, type_ids) -> dict[int, float]:
    """Cheapest sell at the configured structure market for types Jita
    does not sell. Best effort: no login with the structure-markets scope,
    no docking access or a failed pull returns {} and the types keep
    whatever quote is already on file."""
    wanted = {int(t) for t in type_ids}
    if not wanted:
        return {}
    character_id = esi.character_with_scope(conn, esi.STRUCTURE_MARKETS_SCOPE)
    if character_id is None:
        return {}
    try:
        orders = esi.fetch_structure_orders(
            conn, character_id, settings.structure_market()
        )
    except (httpx.HTTPError, RuntimeError, ValueError) as exc:
        log.warning("net worth: structure market pull failed (%s)", exc)
        return {}
    return market._min_sell_by_type(orders, wanted)


def _store_quotes(conn, region_id: int, source: str, quotes: dict[int, tuple[float, str]]) -> None:
    """File {type_id: (price, fetched_at)}. Each quote keeps the time it
    was really fetched: PRICE_MAX_AGE is measured from it, so a copied
    row must not be re-stamped younger than its source."""
    conn.executemany(
        "INSERT OR REPLACE INTO market_price "
        "(type_id, region_id, source, price, fetched_at, hub) VALUES (?, ?, ?, ?, ?, 1)",
        [
            (type_id, region_id, source, price, fetched_at)
            for type_id, (price, fetched_at) in quotes.items()
        ],
    )


def _quote_fresh(fetched_at, now: datetime) -> bool:
    """True when a stored quote was fetched within PRICE_MAX_AGE of
    ``now`` (review 2026-12-05). A stamp that does not parse has no known
    age and does not count; one from the future (a clock set back) does."""
    try:
        at = datetime.fromisoformat(str(fetched_at))
    except ValueError:
        return False
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return now - at <= PRICE_MAX_AGE


def _cached(conn, region_id: int, source: str, type_ids, now: datetime) -> dict[int, tuple[float, str]]:
    """{type_id: (price, fetched_at)} of the stored quotes still within
    PRICE_MAX_AGE — an older row is as good as no row."""
    wanted = set(type_ids)
    if not wanted:
        return {}
    return {
        row["type_id"]: (row["price"], row["fetched_at"])
        for row in conn.execute(
            "SELECT type_id, price, fetched_at FROM market_price "
            "WHERE region_id = ? AND source = ? AND price IS NOT NULL",
            (region_id, source),
        )
        if row["type_id"] in wanted and _quote_fresh(row["fetched_at"], now)
    }


def price_holdings(conn, settings, type_ids, now: datetime | None = None) -> dict[int, tuple[float, str]]:
    """{type_id: (price, 'jita' | 'structure')} for the held types: pull
    Jita's sell book and store what it quotes, then read every held type
    back from the store — so a type quoted on an earlier capture and not
    on this one keeps its last known price, for PRICE_MAX_AGE from the
    pull that quoted it and no longer (review 2026-12-05: it used to keep
    it for good, which also shut the type out of the structure fallback).
    Types without a Jita quote that young take the structure market's
    cheapest sell (the plan's own structure rows first, then a pull of
    our own for the rest), under the same age bound; a type with neither
    is absent — the caller values it 0 and counts it unpriced. Writes
    market_price rows; the caller commits. ``now`` is the capture's
    clock (tests pass it)."""
    now = now or datetime.now(timezone.utc)
    stamp = now.isoformat()
    type_ids = set(type_ids)
    forge = config.THE_FORGE_REGION_ID
    _store_quotes(
        conn, forge, JITA_SOURCE,
        {t: (p, stamp) for t, p in fetch_jita_sells(type_ids).items()},
    )
    prices = {
        t: (p, "jita")
        for t, (p, _at) in _cached(conn, forge, JITA_SOURCE, type_ids, now).items()
    }
    missing = type_ids - set(prices)
    if missing:
        structure_id = settings.structure_market()
        # The plan's rows carry their own fetch time into our store: a
        # plan cache nobody refreshed must not look fetched today.
        plan_rows = _cached(conn, structure_id, market.STRUCTURE_SOURCE, missing, now)
        pulled = fetch_structure_sells(conn, settings, missing - set(plan_rows))
        _store_quotes(
            conn, structure_id, STRUCTURE_SOURCE,
            {**plan_rows, **{t: (p, stamp) for t, p in pulled.items()}},
        )
        for t, (p, _at) in _cached(conn, structure_id, STRUCTURE_SOURCE, missing, now).items():
            prices[t] = (p, "structure")
    return prices


def refine_recipes(ref, settings, type_ids) -> dict[int, list[tuple[int, float]]]:
    """{held type: [(output type, units out per unit held), ...]} for the
    held types that are worth what they REFINE into, not what they list
    for (user ruling 2026-12-05): unrefined reaction products (alchemy —
    the composite plus the recovered inputs, at the Settings alchemy
    reprocess yield) and compressed ore / moon ore / ice / gas (at the
    Settings ore or gas yield; ore less the Settings reprocessing tax,
    which is charged on the value of what comes out — gas decompression
    is untaxed). Per unit and fractional: this is a valuation, so no
    batch is floored away. A yield of 0 leaves the type at its own
    market price."""
    wanted = set(type_ids)
    recipes: dict[int, list[tuple[int, float]]] = {}
    alchemy = float(settings.alchemy_reprocess_yield or 0.0)
    if alchemy > 0:
        for route in ref.alchemy_routes().values():
            if route.unrefined_id in wanted:
                recipes[route.unrefined_id] = [
                    (type_id, base * alchemy)
                    for type_id, base in (
                        (route.composite_id, route.composite_qty), *route.recovered
                    )
                ]
    keep = 1.0 - float(settings.compressed_reprocess_tax or 0.0)
    for type_id, source in ref.compressed_sources().items():
        if type_id not in wanted:
            continue
        if source.kind == "gas":
            factor = float(settings.compressed_gas_yield or 0.0)
        else:
            factor = float(settings.compressed_ore_yield or 0.0) * keep
        if factor > 0:
            recipes[type_id] = [
                (m, base * factor / source.portion_size) for m, base in source.outputs
            ]
    return recipes


def apply_refined_values(prices: dict, recipes: dict) -> dict:
    """Replace each refinable type's quote by the value of its outputs at
    their quotes, source 'refined' — only when EVERY output is quoted
    (review 2026-12-05: a sum over the quoted outputs alone was a partial
    value under the 'refined' label). A type with an unquoted output
    keeps its own market quote (or stays unpriced, and is counted so)."""
    out = dict(prices)
    for type_id, outputs in recipes.items():
        if any(m not in prices for m, _qty in outputs):
            continue
        value = sum(qty * prices[m][0] for m, qty in outputs)
        if value > 0:
            out[type_id] = (value, "refined")
    return out


# ---------------------------------------------------------------------------
# Capture: gather, price, persist — or nothing at all
# ---------------------------------------------------------------------------


def _now_text() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def save_snapshot(conn, holdings: Holdings, prices: dict, captured_at: str | None = None) -> Capture:
    """Persist one snapshot: a value row per owner x component and the
    holdings detail of the latest capture (replaced wholesale). The
    caller commits.

    An owner switched off is not in ``holdings`` (gather skips its
    pulls); its value rows are carried forward instead (_carry_uncounted)
    — outside the returned Capture, which describes what was read."""
    values: dict[tuple[Owner, str], float] = dict(holdings.isk)
    for (owner, component, type_id), qty in holdings.items.items():
        quote = prices.get(type_id)
        if quote is not None:
            key = (owner, component)
            values[key] = values.get(key, 0.0) + qty * quote[0]
    unpriced = {t for t in holdings.type_ids() if t not in prices}
    cur = conn.execute(
        "INSERT INTO net_worth_snapshot (captured_at, unpriced_types, gaps) "
        "VALUES (?, ?, ?)",
        (captured_at or _now_text(), len(unpriced), json.dumps(holdings.gaps)),
    )
    snapshot_id = cur.lastrowid
    conn.executemany(
        "INSERT INTO net_worth_value (snapshot_id, owner_kind, owner_id, component, isk) "
        "VALUES (?, ?, ?, ?, ?)",
        [
            (snapshot_id, owner[0], owner[1], component, isk)
            for (owner, component), isk in values.items()
            if isk
        ],
    )
    _carry_uncounted(conn, snapshot_id, {owner for owner, _component in values})
    conn.execute("DELETE FROM net_worth_holding")
    conn.executemany(
        "INSERT INTO net_worth_holding "
        "(owner_kind, owner_id, component, type_id, quantity, price, price_source) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            (owner[0], owner[1], component, type_id, qty,
             *(prices.get(type_id) or (None, None)))
            for (owner, component, type_id), qty in holdings.items.items()
        ],
    )
    return Capture(
        snapshot_id=snapshot_id,
        total=sum(values.values()),
        owners=len(holdings.owners),
        unpriced_types=len(unpriced),
        gaps=len(holdings.gaps),
    )


def _carry_uncounted(conn, snapshot_id: int, written: set[Owner]) -> None:
    """Copy each switched-off owner's value rows from the latest snapshot
    that has any into this one (review 2026-12-05). The read-time filter
    hides them while the owner is off; once it is back on, the snapshots
    taken meanwhile hold its last known figures — a flat stretch — where
    they used to hold nothing, which drew a dip of the owner's whole
    worth that never healed. The rule import_jeve applies to an owner a
    jEveAssets update skipped. Only owners whose row still exists with
    Count net worth off: a removed character is not carried."""
    off = [
        ("character", row[0]) for row in conn.execute(
            "SELECT character_id FROM pool_character WHERE count_net_worth = 0"
        )
    ] + [
        ("corporation", row[0]) for row in conn.execute(
            "SELECT corporation_id FROM esi_corp WHERE count_net_worth = 0"
        )
    ]
    for owner in off:
        if owner in written:
            continue
        latest = conn.execute(
            "SELECT s.snapshot_id FROM net_worth_snapshot s "
            "WHERE s.snapshot_id != ? AND EXISTS ("
            "  SELECT 1 FROM net_worth_value v WHERE v.snapshot_id = s.snapshot_id"
            "  AND v.owner_kind = ? AND v.owner_id = ?) "
            "ORDER BY s.captured_at DESC, s.snapshot_id DESC LIMIT 1",
            (snapshot_id, *owner),
        ).fetchone()
        if latest is None:
            continue
        conn.execute(
            "INSERT INTO net_worth_value "
            "(snapshot_id, owner_kind, owner_id, component, isk) "
            "SELECT ?, owner_kind, owner_id, component, isk FROM net_worth_value "
            "WHERE snapshot_id = ? AND owner_kind = ? AND owner_id = ?",
            (snapshot_id, latest[0], *owner),
        )


def capture(conn, ref, raw: dict | None = None) -> Capture | None:
    """One whole-account snapshot after an ESI update. None when no owner
    is counted. Raises (CaptureSkipped, httpx errors, RuntimeError) when
    it cannot be whole — nothing is written then."""
    holdings = gather(conn, ref, raw)
    if not holdings.owners:
        return None
    try:
        settings = store.get_settings(conn)
        held = holdings.type_ids()
        recipes = refine_recipes(ref, settings, held)
        outputs = {m for parts in recipes.values() for m, _qty in parts}
        prices = apply_refined_values(
            price_holdings(conn, settings, held | outputs), recipes
        )
        result = save_snapshot(conn, holdings, prices)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return result


def summary_line(result: Capture | None) -> str | None:
    """The ESI update's flash clause for a finished capture."""
    if result is None:
        return None
    line = (
        f"net worth recorded: {result.total:,.0f} ISK across "
        f"{result.owners} owner{'' if result.owners == 1 else 's'}"
    )
    if result.unpriced_types:
        line += f", {result.unpriced_types} item types without a price"
    if result.gaps:
        line += f", {result.gaps} feed{'' if result.gaps == 1 else 's'} not readable"
    return line


# ---------------------------------------------------------------------------
# jEveAssets history import (user request 2026-12-04)
# ---------------------------------------------------------------------------
# jEveAssets keeps its Tracker history in a tracker.json beside its other
# data (<user folder>/.jeveassets/data/ by default): {owner name: [{date
# (ms), walletbalance, assets, sellorders, escrows, escrowstocover,
# manufacturing, contractvalue, contractcollateral, implants,
# skillpoints, ...}, ...]}. The user PICKS the file (an upload — nothing
# about where it lives is assumed, so it works on any machine and for a
# file copied from another one; user request 2026-12-05). The import
# turns it into snapshots so the graph does not start empty:
# - only the owners Magoo knows by name (user ruling: "only the three" —
#   the pool characters and their recorded corporations); the rest of the
#   file is ignored;
# - one snapshot per distinct jEveAssets timestamp, each owner carried at
#   its latest point at or before it (an update that skipped an owner
#   must not draw a dip);
# - only points dated before Magoo's first own capture: the two are
#   valued on different price bases (jEveAssets' own settings vs Jita
#   sell) and interleaving them would draw a sawtooth;
# - escrowstocover (ISK still owed on buy orders), implants and
#   skillpoints are not net worth here and are left out;
# - an import replaces every imported row, so it is idempotent.
# The Net Worth tab offers it on first use only (settings.
# networth_import_prompt); afterwards it lives under Settings.

JEVE_SOURCE = "jeveassets"
# Points dated before EVE existed (2003-01-01, in ms) are not dates: a 0,
# a negative or a stamp in seconds would otherwise import as a 1970 point
# and stretch the All view's axis over decades (review 2026-12-05).
_JEVE_EARLIEST_MS = 1_041_379_200_000
JEVE_FIELDS = {
    "walletbalance": "wallet",
    "assets": "assets",
    "sellorders": "sell_orders",
    "escrows": "buy_escrow",
    "manufacturing": "manufacturing",
    "contractvalue": "contracts",
    "contractcollateral": "couriers",
}


@dataclass(frozen=True)
class JeveImport:
    snapshots: int
    owners: tuple[str, ...]
    ignored_owners: int
    first: str | None
    last: str | None


def parse_jeve(raw: bytes | str) -> dict:
    """The tracker file's content as a dict, or ValueError saying why it
    is not one (the wrong file picked, a truncated copy)."""
    try:
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8-sig")
        data = json.loads(raw)
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError(f"that file is not JSON ({exc})") from None
    if not isinstance(data, dict) or not all(
        isinstance(points, list) for points in data.values()
    ):
        raise ValueError("that file is not a jEveAssets tracker.json")
    return data


def import_prompt(conn) -> bool:
    """Whether the Net Worth tab still offers the import (first use)."""
    return bool(
        conn.execute(
            "SELECT networth_import_prompt FROM settings WHERE id = 1"
        ).fetchone()[0]
    )


def hide_import_prompt(conn) -> None:
    conn.execute("UPDATE settings SET networth_import_prompt = 0 WHERE id = 1")
    conn.commit()


def imported_count(conn) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM net_worth_snapshot WHERE source = ?", (JEVE_SOURCE,)
    ).fetchone()[0]


def remove_jeve_import(conn) -> int:
    """Delete every imported snapshot (their values cascade). The caller
    commits."""
    ids = [
        row[0] for row in conn.execute(
            "SELECT snapshot_id FROM net_worth_snapshot WHERE source = ?", (JEVE_SOURCE,)
        )
    ]
    conn.executemany(
        "DELETE FROM net_worth_value WHERE snapshot_id = ?", [(i,) for i in ids]
    )
    conn.execute("DELETE FROM net_worth_snapshot WHERE source = ?", (JEVE_SOURCE,))
    return len(ids)


def import_jeve(conn, data: dict) -> JeveImport:
    """Import jEveAssets' tracker history (parse_jeve's dict) for the
    owners Magoo knows. Replaces any earlier import and commits — unless
    the file yields no snapshot at all (no known owner, or no point older
    than Magoo's first own capture): then nothing is touched and the
    earlier import stays (review 2026-12-05 — the route reports such a
    file as "not imported", and it used to wipe the earlier one)."""

    # Review 2026-12-05: every stamp is turned into its text while the
    # point is parsed, so a date no calendar holds (Infinity, a value in
    # microseconds, year 30000 — OverflowError / OSError on Windows) skips
    # that point instead of failing the whole upload later.
    texts: dict[int, str] = {}

    def text(stamp_ms: int) -> str:
        if stamp_ms not in texts:
            texts[stamp_ms] = datetime.fromtimestamp(
                stamp_ms / 1000, timezone.utc
            ).strftime("%Y-%m-%d %H:%M:%S")
        return texts[stamp_ms]

    by_name = {name: owner for owner, name in owner_names(conn).items()}
    series: dict[Owner, list[tuple[int, dict[str, float]]]] = {}
    for name, points in data.items():
        owner = by_name.get(name)
        if owner is None or not isinstance(points, list):
            continue
        rows = []
        for point in points:
            try:
                stamp = int(point["date"])
                if stamp < _JEVE_EARLIEST_MS:
                    continue  # 0, negative, seconds for ms: not a date here
                text(stamp)
                values = {
                    component: float(point.get(field_) or 0.0)
                    for field_, component in JEVE_FIELDS.items()
                }
            except (KeyError, TypeError, ValueError, OverflowError, OSError,
                    AttributeError):
                continue  # a malformed point is skipped, not fatal
            if not all(math.isfinite(v) for v in values.values()):
                # JSON's NaN / Infinity / 1e999: NaN is NULL to SQLite and
                # an infinite total breaks the page (review 2026-12-05).
                continue
            rows.append((stamp, values))
        if rows:
            series[owner] = sorted(rows, key=lambda r: r[0])

    first_own = conn.execute(
        "SELECT MIN(captured_at) FROM net_worth_snapshot WHERE source IS NULL"
    ).fetchone()[0]

    stamps = sorted({stamp for rows in series.values() for stamp, _ in rows})
    if first_own is not None:
        stamps = [s for s in stamps if text(s) < first_own]
    if not stamps:
        # Nothing to write (covers "no known owner" too): leave the
        # earlier import alone. owners / ignored_owners still say which
        # of the route's two "not imported" messages applies.
        names = owner_names(conn)
        return JeveImport(
            snapshots=0,
            owners=tuple(sorted(names[o] for o in series)),
            ignored_owners=len(data) - len(series),
            first=None,
            last=None,
        )
    try:
        remove_jeve_import(conn)
        cursor = dict.fromkeys(series, -1)  # index of each owner's current point
        written = 0
        for stamp in stamps:
            values: list[tuple[Owner, str, float]] = []
            for owner, rows in series.items():
                i = cursor[owner]
                while i + 1 < len(rows) and rows[i + 1][0] <= stamp:
                    i += 1
                cursor[owner] = i
                if i >= 0:
                    values += [
                        (owner, component, isk)
                        for component, isk in rows[i][1].items() if isk
                    ]
            snapshot_id = conn.execute(
                "INSERT INTO net_worth_snapshot (captured_at, source) VALUES (?, ?)",
                (text(stamp), JEVE_SOURCE),
            ).lastrowid
            conn.executemany(
                "INSERT INTO net_worth_value "
                "(snapshot_id, owner_kind, owner_id, component, isk) VALUES (?, ?, ?, ?, ?)",
                [(snapshot_id, o[0], o[1], c, isk) for o, c, isk in values],
            )
            written += 1
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    names = owner_names(conn)
    return JeveImport(
        snapshots=written,
        owners=tuple(sorted(names[o] for o in series)),
        ignored_owners=len(data) - len(series),
        first=text(stamps[0]) if stamps else None,
        last=text(stamps[-1]) if stamps else None,
    )


# ---------------------------------------------------------------------------
# View (cache-only): the Net Worth tab
# ---------------------------------------------------------------------------


def _parse(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)


def normalise_window(value) -> str:
    """'1' / '7' / '30' / '365' / 'all' — anything else is the default (1 year)."""
    text = str(value or "").strip().lower()
    if text == "all" or text in {str(w) for w in WINDOWS}:
        return text
    return DEFAULT_WINDOW


def parse_shown(value) -> tuple[str, ...]:
    """The lines the chart draws, from the ?show= list. Absent or empty =
    all of them; unknown names are dropped ("none" = no line at all)."""
    if value is None or not str(value).strip():
        return LINES
    names = {name.strip() for name in str(value).split(",")}
    return tuple(c for c in LINES if c in names)


def _snapshot_totals(conn, counted: set[Owner], since: str | None):
    """[(snapshot row, {component: isk}, {owner: {component: isk}})] in
    time order, counted owners only."""
    where, args = ("WHERE captured_at >= ?", (since,)) if since else ("", ())
    snapshots = conn.execute(
        f"SELECT * FROM net_worth_snapshot {where} ORDER BY captured_at, snapshot_id",
        args,
    ).fetchall()
    by_snapshot: dict[int, dict[Owner, dict[str, float]]] = {}
    if snapshots:
        for row in conn.execute(
            "SELECT * FROM net_worth_value WHERE snapshot_id >= ? ",
            (min(s["snapshot_id"] for s in snapshots),),
        ):
            owner = (row["owner_kind"], row["owner_id"])
            if owner in counted:
                by_snapshot.setdefault(row["snapshot_id"], {}).setdefault(owner, {})[
                    row["component"]
                ] = row["isk"]
    out = []
    for snapshot in snapshots:
        per_owner = by_snapshot.get(snapshot["snapshot_id"], {})
        totals = dict.fromkeys(COMPONENTS, 0.0)
        for components in per_owner.values():
            for component, isk in components.items():
                totals[component] = totals.get(component, 0.0) + isk
        out.append((snapshot, totals, per_owner))
    return out


def build_view(conn, ref, window=DEFAULT_WINDOW, shown=None, now: datetime | None = None,
               fmt_isk=None) -> dict:
    """Everything networth.html renders, from stored rows alone."""
    now = now or datetime.now(timezone.utc)
    window = normalise_window(window)
    shown = LINES if shown is None else tuple(shown)
    fmt_isk = fmt_isk or (lambda v: f"{v:,.0f}")
    counted = counted_owners(conn)
    names = owner_names(conn)
    total_snapshots = conn.execute(
        "SELECT COUNT(*) FROM net_worth_snapshot"
    ).fetchone()[0]
    since_text = None
    if window != "all":
        since_text = (now - timedelta(days=int(window))).strftime("%Y-%m-%d %H:%M:%S")
    rows = _snapshot_totals(conn, counted, since_text)
    view = {
        "window": window,
        "windows": [(str(w), WINDOW_LABELS[str(w)]) for w in WINDOWS] + [("all", "All")],
        "window_label": WINDOW_LABELS[window],
        "shown": shown,
        "show_param": None if shown == LINES else ",".join(shown) or "none",
        "total_snapshots": total_snapshots,
        "snapshots": len(rows),
        "owners_counted": len(counted),
        "components": [],
        "plot": None,
        "latest": None,
        "imported": imported_count(conn),
        "imported_until": conn.execute(
            "SELECT MAX(captured_at) FROM net_worth_snapshot WHERE source = ?",
            (JEVE_SOURCE,),
        ).fetchone()[0],
        "import_prompt": import_prompt(conn),
    }
    if not rows:
        return view

    latest_snapshot, latest_totals, latest_owners = rows[-1]
    first_totals = rows[0][1]
    latest_total = sum(latest_totals.values())
    first_total = sum(first_totals.values())
    view["latest"] = {
        "captured_at": latest_snapshot["captured_at"].replace(" ", "T") + "+00:00",
        "total": latest_total,
        "change": latest_total - first_total if len(rows) > 1 else None,
        "change_pct": (
            (latest_total - first_total) / first_total * 100
            if len(rows) > 1 and first_total
            else None
        ),
        "since": rows[0][0]["captured_at"][:10],
        "unpriced_types": latest_snapshot["unpriced_types"],
    }

    def toggled(key: str) -> str | None:
        """?show= value with this line flipped (None = all shown)."""
        new = tuple(c for c in LINES if (c in shown) != (c == key))
        return None if new == LINES else ",".join(new) or "none"

    view["total_line"] = {"shown": TOTAL in shown, "toggle": toggled(TOTAL)}

    view["components"] = [
        {
            "key": c,
            "label": LABELS[c],
            "tone": TONES[c],
            "help": HELP[c],
            "value": latest_totals.get(c, 0.0),
            "change": (
                latest_totals.get(c, 0.0) - first_totals.get(c, 0.0)
                if len(rows) > 1 else None
            ),
            "shown": c in shown,
            "toggle": toggled(c),
        }
        for c in COMPONENTS
    ]

    # -- the graph's data: one point per ESI update (user ruling
    # 2026-12-05), at its own timestamp; uPlot draws it in the page (user
    # ruling 2026-12-05: zoom, pan, a crosshair readout). The axis spans
    # the view, not just the points.
    first = _parse(rows[0][0]["captured_at"])
    if window == "all":
        since = first
    else:
        since = now - timedelta(days=int(window))
    span = max((now - since).total_seconds(), 86_400.0)
    view["plot"] = {
        "t": [int(_parse(snapshot["captured_at"]).timestamp()) for snapshot, _t, _o in rows],
        "t0": int(since.timestamp()),
        "t1": int(since.timestamp() + span),
        "lines": [
            {
                "key": TOTAL, "label": "Net worth", "tone": "accent",
                "shown": TOTAL in shown,
                "values": [sum(t.values()) for _s, t, _o in rows],
            }
        ] + [
            {
                "key": c, "label": LABELS[c], "tone": TONES[c], "shown": c in shown,
                "values": [t.get(c, 0.0) for _s, t, _o in rows],
            }
            for c in COMPONENTS
        ],
        "imported": sum(1 for snapshot, _t, _o in rows if snapshot["source"]),
    }

    # -- the latest snapshot, owner by owner ------------------------------
    view["owners"] = sorted(
        (
            {
                "kind": owner[0],
                "name": names.get(owner, f"{owner[0]} {owner[1]}"),
                "values": components,
                "total": sum(components.values()),
            }
            for owner, components in latest_owners.items()
        ),
        key=lambda o: -o["total"],
    )

    # -- what the latest capture could not read or price -----------------
    notes = []
    for kind, owner_id, family in json.loads(latest_snapshot["gaps"] or "[]"):
        owner = (kind, owner_id)
        if owner not in counted:
            continue
        need = (
            f"needs {CORP_ROLE.get(family, 'a role')} on a logged-in member"
            if kind == "corporation"
            else "re-login the character from the ESI tab to grant the scope"
        )
        notes.append(
            f"{names.get(owner, f'{kind} {owner_id}')} — "
            f"{FAMILY_LABEL.get(family, family)}: not readable ({need}) — left out"
        )
    view["notes"] = notes

    # -- holdings of the latest capture (counted owners) -----------------
    merged: dict[int, dict] = {}
    for row in conn.execute("SELECT * FROM net_worth_holding"):
        if (row["owner_kind"], row["owner_id"]) not in counted:
            continue
        entry = merged.setdefault(
            row["type_id"],
            {
                "type_id": row["type_id"], "quantity": 0, "price": row["price"],
                "source": row["price_source"], "components": set(),
            },
        )
        entry["quantity"] += row["quantity"]
        entry["components"].add(row["component"])
    for entry in merged.values():
        try:
            entry["name"] = ref.type_info(entry["type_id"]).name
        except KeyError:
            entry["name"] = f"type {entry['type_id']}"
        entry["value"] = (
            None if entry["price"] is None else entry["quantity"] * entry["price"]
        )
        entry["where"] = [LABELS[c] for c in COMPONENTS if c in entry["components"]]
    priced = [e for e in merged.values() if e["value"] is not None]
    view["top"] = sorted(priced, key=lambda e: -e["value"])[:25]
    view["unpriced"] = sorted(
        (e for e in merged.values() if e["value"] is None),
        key=lambda e: (-e["quantity"], e["name"]),
    )
    view["structure_priced"] = sum(1 for e in priced if e["source"] == "structure")
    view["holding_types"] = len(merged)
    return view
