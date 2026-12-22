"""Net Worth (schema 15): the whole-account capture, its Jita-sell pricing,
the all-or-nothing snapshot, the read-time owner toggle and the page.

Every network call is monkeypatched. The request-level tests drive the
real POST /esi/refresh with the real esi.refresh_state over stubbed
fetchers (user guidance 2026-10-30: verify a figure through the update
that produces it).
"""

import json
import sqlite3
from datetime import datetime, timezone

import httpx
import pytest

from magoo import config, esi, ledger, market, networth, store

A, B, C = 2001, 2002, 2003  # pool characters
CORP = 98000001
OTHER_CORP = 98000002
NPC_CORP = 1000001
STATION = 60003760
FORGE = config.THE_FORGE_REGION_ID


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    c = sqlite3.connect(tmp_path / "state.sqlite")
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys = ON")
    store.ensure_schema(c)
    yield c
    c.close()


@pytest.fixture
def ids(ref):
    return {
        "trit": ref.type_id("Tritanium"),
        "pyer": ref.type_id("Pyerite"),
        "hulk": ref.type_id("Hulk"),
        "hulk_bp": ref.type_id("Hulk Blueprint"),
    }


def add_character(conn, character_id, name=None, worth=1):
    conn.execute(
        "INSERT INTO pool_character (character_id, character_name, count_net_worth) "
        "VALUES (?, ?, ?)",
        (character_id, name or f"char {character_id}", worth),
    )
    conn.commit()


def add_corp(conn, corporation_id=CORP, name="Test Holdings", worth=1):
    conn.execute(
        "INSERT INTO esi_corp (corporation_id, corporation_name, count_net_worth) "
        "VALUES (?, ?, ?)",
        (corporation_id, name, worth),
    )
    conn.commit()


def http_error(status):
    request = httpx.Request("GET", "https://esi.test/x")
    return httpx.HTTPStatusError(
        str(status), request=request, response=httpx.Response(status, request=request)
    )


def refuse(*_args, **_kwargs):
    raise http_error(403)


def asset(item_id, type_id, qty, **extra):
    return {
        "item_id": item_id, "type_id": type_id, "quantity": qty,
        "location_id": STATION, "location_type": "station",
        "location_flag": "Hangar", "is_singleton": False, **extra,
    }


def job(job_id, product, runs, status="active", activity=1):
    return {"job_id": job_id, "product_type_id": product, "runs": runs,
            "status": status, "activity_id": activity}


def order(order_id, type_id, remain, *, buy=False, escrow=0.0, corp=False):
    return {"order_id": order_id, "type_id": type_id, "volume_remain": remain,
            "is_buy_order": buy, "escrow": escrow, "is_corporation": corp, "price": 1.0}


def contract(contract_id, kind, status, issuer=A, *, for_corp=False, issuer_corp=CORP,
             acceptor=0, collateral=0.0):
    return {"contract_id": contract_id, "type": kind, "status": status,
            "issuer_id": issuer, "issuer_corporation_id": issuer_corp,
            "for_corporation": for_corp, "acceptor_id": acceptor,
            "collateral": collateral}


class Feeds:
    """Stub every ESI fetcher networth.gather may call; each feed is a
    dict keyed by owner id (a missing key = an empty feed). `calls`
    records every fetch as (feed, owner id, via character)."""

    def __init__(self, monkeypatch):
        self.calls = []
        self.char = {k: {} for k in ("wallet", "assets", "jobs", "orders", "contracts")}
        self.corp = {k: {} for k in ("wallet", "assets", "jobs", "orders", "contracts")}
        self.items = {}
        self.denied = set()  # (family, corporation_id, character_id)

        def char_fetch(family, default):
            def fetch(conn, character_id):
                self.calls.append((f"char_{family}", character_id, character_id))
                value = self.char[family].get(character_id, default)
                if isinstance(value, Exception):
                    raise value
                return value
            return fetch

        def corp_fetch(family, default):
            def fetch(conn, character_id, corporation_id):
                self.calls.append((f"corp_{family}", corporation_id, character_id))
                if (family, corporation_id, character_id) in self.denied:
                    return None
                value = self.corp[family].get(corporation_id, default)
                if isinstance(value, Exception):
                    raise value
                return value
            return fetch

        monkeypatch.setattr(esi, "fetch_character_wallet", char_fetch("wallet", 0.0))
        monkeypatch.setattr(esi, "fetch_assets", char_fetch("assets", []))
        monkeypatch.setattr(esi, "fetch_industry_jobs", char_fetch("jobs", []))
        monkeypatch.setattr(esi, "fetch_character_orders", char_fetch("orders", []))
        monkeypatch.setattr(esi, "fetch_character_contracts", char_fetch("contracts", []))
        monkeypatch.setattr(esi, "fetch_corp_wallets", corp_fetch("wallet", 0.0))
        monkeypatch.setattr(esi, "fetch_corp_assets", corp_fetch("assets", []))
        monkeypatch.setattr(esi, "fetch_corp_industry_jobs", corp_fetch("jobs", []))
        monkeypatch.setattr(esi, "fetch_corp_orders", corp_fetch("orders", []))
        monkeypatch.setattr(esi, "fetch_corp_contracts", corp_fetch("contracts", []))

        def items_of(contract_id):
            value = self.items.get(contract_id)
            if isinstance(value, Exception):
                raise value
            return value

        def char_items(conn, character_id, contract_id):
            self.calls.append(("char_items", contract_id, character_id))
            return items_of(contract_id)

        def corp_items(conn, character_id, corporation_id, contract_id):
            self.calls.append(("corp_items", contract_id, character_id))
            return items_of(contract_id)

        monkeypatch.setattr(esi, "fetch_character_contract_items", char_items)
        monkeypatch.setattr(esi, "fetch_corp_contract_items", corp_items)

    def fetched(self, feed):
        return [c for c in self.calls if c[0] == feed]


@pytest.fixture
def feeds(monkeypatch):
    return Feeds(monkeypatch)


def membership(**corp_of):
    return {("corp_of", int(k[1:])): v for k, v in corp_of.items()}


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------


def test_schema_15_tables_toggles_and_the_pinned_stamp(conn):
    """Schema 15's tables and toggles. The schema NUMBER is pinned in one
    place only, and that moved on with schema 16
    (test_special_orders_engine.test_schema_16_tables_columns_and_the_pinned_stamp)."""
    assert conn.execute("PRAGMA user_version").fetchone()[0] == store.SCHEMA_VERSION >= 15
    tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert {"net_worth_snapshot", "net_worth_value", "net_worth_holding"} <= tables
    add_character(conn, A)
    conn.execute("INSERT INTO pool_character (character_id, character_name) VALUES (?, 'x')", (B,))
    conn.execute("INSERT INTO esi_corp (corporation_id) VALUES (?)", (CORP,))
    assert conn.execute(
        "SELECT count_net_worth FROM pool_character WHERE character_id = ?", (B,)
    ).fetchone()[0] == 1
    assert conn.execute("SELECT count_net_worth FROM esi_corp").fetchone()[0] == 1


def test_a_fourteen_stamped_database_upgrades_in_place_with_a_backup(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    c = sqlite3.connect(tmp_path / "old.sqlite")
    c.row_factory = sqlite3.Row
    store.ensure_schema(c)
    c.executescript(
        "DROP TABLE net_worth_value; DROP TABLE net_worth_holding; DROP TABLE net_worth_snapshot;"
        "ALTER TABLE pool_character DROP COLUMN count_net_worth;"
        "ALTER TABLE esi_corp DROP COLUMN count_net_worth;"
    )
    c.execute("INSERT INTO pool_character (character_id, character_name, count_sales) VALUES (?, 'Old', 0)", (A,))
    c.execute("INSERT INTO esi_corp (corporation_id, count_assets) VALUES (?, 0)", (CORP,))
    c.commit()
    c.execute("PRAGMA user_version = 14")
    store.ensure_schema(c)
    assert c.execute("PRAGMA user_version").fetchone()[0] == store.SCHEMA_VERSION
    row = c.execute("SELECT * FROM pool_character").fetchone()
    assert (row["count_sales"], row["count_net_worth"]) == (0, 1)
    row = c.execute("SELECT * FROM esi_corp").fetchone()
    assert (row["count_assets"], row["count_net_worth"]) == (0, 1)
    assert c.execute("SELECT COUNT(*) FROM net_worth_snapshot").fetchone()[0] == 0
    assert (tmp_path / "backups" / f"magoo-pre-{store.__version__}-s14.sqlite").exists()
    c.close()


# ---------------------------------------------------------------------------
# Gather
# ---------------------------------------------------------------------------


def test_assets_count_everywhere_fitted_included_copies_excluded(conn, ref, ids, feeds):
    """Whole account: no tracked-system filter and no fitted-stock rule —
    the planning snapshot's two filters must not leak in."""
    add_character(conn, A)
    conn.execute("INSERT INTO tracked_system VALUES (30000142)")
    conn.commit()
    feeds.char["wallet"][A] = 1_500.0
    feeds.char["assets"][A] = [
        asset(1, ids["trit"], 100),
        asset(2, ids["trit"], 50, location_id=1_030_000_000_001, location_type="other"),
        asset(3, ids["pyer"], 7, location_flag="HiSlot0", is_singleton=True),
        asset(4, ids["hulk"], 1, location_id=30_099_999, location_type="solar_system",
              is_singleton=True),
        asset(5, ids["hulk_bp"], 1, is_blueprint_copy=True),
        asset(6, ids["hulk_bp"], 1, is_blueprint_copy=False),
    ]
    h = networth.gather(conn, ref, membership(c2001=NPC_CORP))
    owner = ("character", A)
    assert h.owners == [owner] and h.gaps == []
    assert h.isk == {(owner, "wallet"): 1_500.0}
    assert h.items == {
        (owner, "assets", ids["trit"]): 150,
        (owner, "assets", ids["pyer"]): 7,
        (owner, "assets", ids["hulk"]): 1,
        (owner, "assets", ids["hulk_bp"]): 1,  # the original only
    }


def test_the_refresh_payloads_are_reused_and_only_the_rest_is_fetched(conn, ref, ids, feeds):
    add_character(conn, A)
    add_corp(conn)
    raw = {
        **membership(c2001=CORP),
        ("corp_assets", CORP): [asset(1, ids["trit"], 10)],
        ("corp_jobs", CORP): [job(1, ids["hulk"], 2)],
        ("corp_wallet", CORP): 5.0,
        ("char_jobs", A): [],
    }
    feeds.char["assets"][A] = [asset(9, ids["pyer"], 3)]
    feeds.char["wallet"][A] = 2.0
    h = networth.gather(conn, ref, raw)
    assert not feeds.fetched("corp_assets") and not feeds.fetched("corp_jobs")
    assert not feeds.fetched("corp_wallet") and not feeds.fetched("char_jobs")
    assert len(feeds.fetched("char_assets")) == 1 and len(feeds.fetched("char_wallet")) == 1
    corp = ("corporation", CORP)
    assert h.isk[(corp, "wallet")] == 5.0 and h.isk[(("character", A), "wallet")] == 2.0
    assert h.items[(corp, "assets", ids["trit"])] == 10
    assert h.items[(corp, "manufacturing", ids["hulk"])] == 2
    assert h.items[(("character", A), "assets", ids["pyer"])] == 3


def test_a_corp_feed_falls_back_across_members_and_a_refused_one_is_a_gap(conn, ref, ids, feeds):
    add_character(conn, A)
    add_character(conn, B)
    add_corp(conn)
    feeds.denied = {("assets", CORP, A), ("wallet", CORP, A), ("wallet", CORP, B)}
    feeds.corp["assets"][CORP] = [asset(1, ids["trit"], 4)]
    feeds.corp["wallet"][CORP] = 9e9
    h = networth.gather(conn, ref, membership(c2001=CORP, c2002=CORP))
    assert [c[2] for c in feeds.fetched("corp_assets")] == [A, B]
    assert h.items[(("corporation", CORP), "assets", ids["trit"])] == 4
    assert (("corporation", CORP), "wallet") not in h.isk
    assert h.gaps == [("corporation", CORP, "wallet")]


def test_a_character_feed_without_the_scope_is_a_gap_not_a_failure(conn, ref, feeds):
    add_character(conn, A)
    feeds.char["orders"][A] = http_error(403)
    h = networth.gather(conn, ref, membership(c2001=NPC_CORP))
    assert h.gaps == [("character", A, "orders")]


def test_any_other_feed_error_stops_the_capture(conn, ref, feeds):
    add_character(conn, A)
    feeds.char["assets"][A] = http_error(502)
    with pytest.raises(httpx.HTTPStatusError):
        networth.gather(conn, ref, membership(c2001=NPC_CORP))


def test_owners_switched_off_are_not_pulled(conn, ref, ids, feeds):
    add_character(conn, A, worth=0)
    add_character(conn, B)
    add_corp(conn, worth=0)
    raw = {**membership(c2001=CORP, c2002=CORP), ("corp_jobs", CORP): [job(7, ids["hulk"], 1)]}
    # B's own feed repeats the uncounted corporation's job: it must not
    # land on B.
    feeds.char["jobs"][B] = [job(7, ids["hulk"], 1), job(8, ids["hulk"], 3)]
    feeds.char["orders"][B] = [order(1, ids["trit"], 5, corp=True), order(2, ids["trit"], 6)]
    h = networth.gather(conn, ref, raw)
    assert h.owners == [("character", B)]
    assert {c[1] for c in feeds.calls} == {B}
    assert h.items == {
        (("character", B), "manufacturing", ids["hulk"]): 3,
        (("character", B), "sell_orders", ids["trit"]): 6,
    }


def test_without_the_refresh_membership_the_capture_is_skipped(conn, ref, feeds):
    add_character(conn, A)
    with pytest.raises(networth.CaptureSkipped):
        networth.gather(conn, ref, {})
    assert feeds.calls == []


def test_nobody_counted_gathers_nothing(conn, ref, feeds):
    add_character(conn, A, worth=0)
    h = networth.gather(conn, ref, membership(c2001=NPC_CORP))
    assert h.owners == [] and feeds.calls == []


def test_jobs_running_manufacturing_and_reactions_only_corp_first(conn, ref, ids, feeds):
    add_character(conn, A)
    add_corp(conn)
    reaction = next(
        r["product_id"] for r in ref.conn.execute(
            "SELECT product_id FROM ref_blueprint WHERE activity_id = ? AND portion_size > 1 LIMIT 1",
            (config.ACTIVITY_REACTION,),
        )
    )
    portion = ref.blueprint_for_product(reaction).portion_size
    feeds.corp["jobs"][CORP] = [
        job(1, ids["hulk"], 2),
        job(2, reaction, 10, activity=11),
        job(3, ids["hulk"], 5, status="delivered"),
        job(4, ids["hulk"], 5, status="cancelled"),
        job(5, ids["hulk_bp"], 1, activity=5),
        job(6, ids["hulk"], 1, status="ready"),
    ]
    feeds.char["jobs"][A] = [job(1, ids["hulk"], 2), job(9, ids["hulk"], 4, status="paused")]
    h = networth.gather(conn, ref, membership(c2001=CORP))
    corp, char = ("corporation", CORP), ("character", A)
    assert h.items == {
        (corp, "manufacturing", ids["hulk"]): 3,
        (corp, "manufacturing", reaction): 10 * portion,
        (char, "manufacturing", ids["hulk"]): 4,
    }


def test_orders_escrow_for_bids_units_for_asks_corp_orders_to_the_corp(conn, ref, ids, feeds):
    add_character(conn, A)
    add_corp(conn)
    feeds.corp["orders"][CORP] = [
        order(1, ids["trit"], 100),
        order(2, ids["pyer"], 0, buy=True, escrow=750.0),
    ]
    feeds.char["orders"][A] = [
        order(1, ids["trit"], 100, corp=True),      # already the corp's
        order(3, ids["trit"], 40, corp=True),       # corp order the corp feed missed
        order(4, ids["trit"], 9),
        order(5, ids["pyer"], 500, buy=True, escrow=20.0),
    ]
    h = networth.gather(conn, ref, membership(c2001=CORP))
    corp, char = ("corporation", CORP), ("character", A)
    assert h.items == {
        (corp, "sell_orders", ids["trit"]): 140,
        (char, "sell_orders", ids["trit"]): 9,
    }
    assert h.isk == {(corp, "buy_escrow"): 750.0, (char, "buy_escrow"): 20.0}


def test_contracts_listed_items_and_courier_collateral(conn, ref, ids, feeds):
    add_character(conn, A)
    add_character(conn, B)
    add_corp(conn)
    # 11 is on the Ledger's file already: its items are read from there.
    conn.execute(
        "INSERT INTO sale_contract (contract_id, owner_kind, owner_id, issuer_id, "
        "issuer_corporation_id, for_corporation, type, status, date_issued, date_expired, "
        "first_seen_at, last_seen_at, items_status) VALUES (11, 'corporation', ?, ?, ?, 1, "
        "'item_exchange', 'outstanding', 'x', 'x', 'x', 'x', 'ok')", (CORP, A, CORP),
    )
    conn.executemany(
        "INSERT INTO sale_contract_item (contract_id, record_id, type_id, quantity, raw_quantity, "
        "is_included, is_singleton) VALUES (11, ?, ?, ?, ?, ?, 0)",
        [(1, ids["hulk"], 2, None, 1), (2, ids["trit"], 999, None, 0), (3, ids["hulk_bp"], 1, -2, 1)],
    )
    conn.commit()
    feeds.items[12] = [
        {"type_id": ids["pyer"], "quantity": 30, "is_included": True},
        {"type_id": ids["trit"], "quantity": 5, "is_included": False},
    ]
    feeds.corp["contracts"][CORP] = [
        contract(11, "item_exchange", "outstanding", for_corp=True),
        contract(13, "courier", "outstanding", for_corp=True, collateral=4e9),
        contract(14, "item_exchange", "finished", for_corp=True),
        contract(15, "courier", "finished", for_corp=True, collateral=1e9),
    ]
    feeds.char["contracts"][A] = [
        contract(11, "item_exchange", "outstanding", for_corp=True),  # the corp's, again
        contract(12, "auction", "outstanding"),
        # A's own courier, being hauled by B: goods for A, locked ISK for B.
        contract(16, "courier", "in_progress", acceptor=B, collateral=2e9),
        # somebody else's courier A accepted for the corporation
        contract(17, "courier", "in_progress", issuer=555, issuer_corp=OTHER_CORP,
                 acceptor=CORP, collateral=3e9),
        # an outstanding courier nobody of ours issued: nothing
        contract(18, "courier", "outstanding", issuer=555, issuer_corp=OTHER_CORP,
                 collateral=8e9),
    ]
    feeds.char["contracts"][B] = [
        contract(16, "courier", "in_progress", acceptor=B, collateral=2e9),
    ]
    h = networth.gather(conn, ref, membership(c2001=CORP, c2002=NPC_CORP))
    corp, a, b = ("corporation", CORP), ("character", A), ("character", B)
    assert h.items == {(corp, "contracts", ids["hulk"]): 2, (a, "contracts", ids["pyer"]): 30}
    assert h.isk == {
        (corp, "couriers"): 4e9 + 3e9,
        (a, "couriers"): 2e9,
        (b, "couriers"): 2e9,
    }
    assert [c[1] for c in feeds.fetched("corp_items")] == []  # 11 came from the Ledger
    assert [c[1] for c in feeds.fetched("char_items")] == [12]


# ---------------------------------------------------------------------------
# Prices
# ---------------------------------------------------------------------------


class Pages:
    def __init__(self, monkeypatch, pages, status=None):
        self.requested = []
        status = status or {}

        def fake(url, params=None, headers=None, client=None, retry_429=True):
            page = params["page"]
            self.requested.append((url, params["order_type"], page))
            request = httpx.Request("GET", url)
            if page in status:
                return httpx.Response(status[page], request=request, json={"error": "x"})
            return httpx.Response(
                200, request=request, json=pages[page - 1],
                headers={"X-Pages": str(len(pages))},
            )

        monkeypatch.setattr(esi, "esi_request", fake)


def sell(type_id, price, location=config.JITA_44_STATION_ID, remain=10, buy=False):
    return {"type_id": type_id, "price": price, "location_id": location,
            "volume_remain": remain, "is_buy_order": buy}


def test_jita_sells_cheapest_order_at_jita_44_from_the_whole_book(monkeypatch):
    pages = Pages(monkeypatch, [
        [sell(34, 5.0), sell(34, 4.0, location=60008494), sell(35, 9.0, remain=0)],
        [sell(34, 4.5), sell(35, 12.0), sell(36, 1.0), sell(34, 0.1, buy=True)],
        [sell(35, 11.0), sell(37, 3.0, location=1_030_000_000_000)],
    ])
    assert networth.fetch_jita_sells({34, 35, 37, 99}) == {34: 4.5, 35: 11.0}
    assert sorted(p[2] for p in pages.requested) == [1, 2, 3]
    assert {p[1] for p in pages.requested} == {"sell"}
    assert all(p[0].endswith(f"/markets/{FORGE}/orders/") for p in pages.requested)


def test_jita_sells_nothing_wanted_means_no_pull(monkeypatch):
    pages = Pages(monkeypatch, [[sell(34, 5.0)]])
    assert networth.fetch_jita_sells(set()) == {}
    assert pages.requested == []


def test_jita_sells_tolerate_a_book_that_shrank_but_no_failed_page(monkeypatch):
    Pages(monkeypatch, [[sell(34, 5.0)], [sell(34, 4.0)], []], status={3: 404})
    assert networth.fetch_jita_sells({34}) == {34: 4.0}
    Pages(monkeypatch, [[sell(34, 5.0)], [sell(34, 4.0)]], status={2: 502})
    with pytest.raises(httpx.HTTPStatusError):
        networth.fetch_jita_sells({34})
    Pages(monkeypatch, [[sell(34, 5.0)], [sell(34, 4.0)]], status={2: 429})
    with pytest.raises(RuntimeError, match="rate-limiting"):
        networth.fetch_jita_sells({34})
    Pages(monkeypatch, [[sell(34, 5.0)]], status={1: 404})
    with pytest.raises(httpx.HTTPStatusError):
        networth.fetch_jita_sells({34})


def test_prices_keep_the_last_known_quote_and_fall_back_to_the_structure(conn, monkeypatch):
    settings = store.get_settings(conn)
    structure = settings.structure_market()
    conn.execute(
        "INSERT INTO market_price (type_id, region_id, source, price, fetched_at) "
        "VALUES (3, ?, ?, 300.0, ?)",
        # a real stamp: a quote counts only within PRICE_MAX_AGE of its
        # fetch (review 2026-12-05), so a row needs a readable one
        (structure, market.STRUCTURE_SOURCE, datetime.now(timezone.utc).isoformat()),
    )
    asked = []
    monkeypatch.setattr(networth, "fetch_jita_sells", lambda t: {1: 10.0, 2: 20.0})
    monkeypatch.setattr(
        networth, "fetch_structure_sells",
        lambda conn, s, t: (asked.append(set(t)), {4: 400.0})[1],
    )
    first = networth.price_holdings(conn, settings, {1, 2, 3, 4, 5})
    assert first == {1: (10.0, "jita"), 2: (20.0, "jita"), 3: (300.0, "structure"),
                     4: (400.0, "structure")}
    assert asked == [{4, 5}]  # 3 was on the plan's own structure rows
    # Next capture: Jita no longer lists 2, the structure pull fails, and
    # the plan's structure cache was replaced without 3.
    conn.execute("DELETE FROM market_price WHERE source = ?", (market.STRUCTURE_SOURCE,))
    monkeypatch.setattr(networth, "fetch_jita_sells", lambda t: {1: 11.0})
    monkeypatch.setattr(networth, "fetch_structure_sells", lambda conn, s, t: {})
    assert networth.price_holdings(conn, settings, {1, 2, 3, 4, 5}) == {
        1: (11.0, "jita"), 2: (20.0, "jita"), 3: (300.0, "structure"), 4: (400.0, "structure"),
    }
    # A Jita quote, once there is one, beats the structure's.
    monkeypatch.setattr(networth, "fetch_jita_sells", lambda t: {3: 290.0})
    assert networth.price_holdings(conn, settings, {3})[3] == (290.0, "jita")


def test_the_structure_pull_is_best_effort(conn, monkeypatch):
    settings = store.get_settings(conn)
    monkeypatch.setattr(esi, "character_with_scope", lambda conn, scope: None)
    assert networth.fetch_structure_sells(conn, settings, {1}) == {}
    monkeypatch.setattr(esi, "character_with_scope", lambda conn, scope: A)
    monkeypatch.setattr(esi, "fetch_structure_orders", refuse)
    assert networth.fetch_structure_sells(conn, settings, {1}) == {}
    monkeypatch.setattr(
        esi, "fetch_structure_orders",
        lambda conn, cid, sid: [
            {"type_id": 1, "price": 9.0, "volume_remain": 1, "is_buy_order": False},
            {"type_id": 1, "price": 7.0, "volume_remain": 1, "is_buy_order": False},
            {"type_id": 1, "price": 1.0, "volume_remain": 1, "is_buy_order": True},
            {"type_id": 2, "price": 5.0, "volume_remain": 1, "is_buy_order": False},
        ],
    )
    assert networth.fetch_structure_sells(conn, settings, {1}) == {1: 7.0}
    assert networth.fetch_structure_sells(conn, settings, set()) == {}


# ---------------------------------------------------------------------------
# Capture
# ---------------------------------------------------------------------------


def _world(conn, ids, feeds):
    add_character(conn, A, "Alice")
    add_corp(conn)
    feeds.char["wallet"][A] = 1_000.0
    feeds.char["assets"][A] = [asset(1, ids["trit"], 100), asset(2, ids["hulk_bp"], 1)]
    feeds.corp["wallet"][CORP] = 50_000.0
    feeds.corp["assets"][CORP] = [asset(3, ids["trit"], 1_000)]
    feeds.corp["jobs"][CORP] = [job(1, ids["hulk"], 2)]
    feeds.corp["orders"][CORP] = [order(1, ids["pyer"], 10), order(2, ids["trit"], 0, buy=True, escrow=300.0)]
    feeds.corp["contracts"][CORP] = [contract(13, "courier", "outstanding", for_corp=True, collateral=7_000.0)]
    return membership(c2001=CORP)


def _values(conn, snapshot_id):
    return {
        (r["owner_kind"], r["owner_id"], r["component"]): r["isk"]
        for r in conn.execute("SELECT * FROM net_worth_value WHERE snapshot_id = ?", (snapshot_id,))
    }


def test_capture_values_every_component_at_the_quotes_and_files_the_holdings(
    conn, ref, ids, feeds, monkeypatch
):
    raw = _world(conn, ids, feeds)
    monkeypatch.setattr(
        networth, "fetch_jita_sells", lambda t: {ids["trit"]: 5.0, ids["pyer"]: 8.0}
    )
    monkeypatch.setattr(networth, "fetch_structure_sells", lambda conn, s, t: {ids["hulk"]: 300e6})
    result = networth.capture(conn, ref, raw)
    assert _values(conn, result.snapshot_id) == {
        ("character", A, "wallet"): 1_000.0,
        ("character", A, "assets"): 500.0,
        ("corporation", CORP, "wallet"): 50_000.0,
        ("corporation", CORP, "assets"): 5_000.0,
        ("corporation", CORP, "manufacturing"): 600e6,
        ("corporation", CORP, "sell_orders"): 80.0,
        ("corporation", CORP, "buy_escrow"): 300.0,
        ("corporation", CORP, "couriers"): 7_000.0,
    }
    assert result.total == pytest.approx(600e6 + 63_880.0)
    assert (result.owners, result.unpriced_types, result.gaps) == (2, 1, 0)
    snapshot = conn.execute("SELECT * FROM net_worth_snapshot").fetchone()
    assert snapshot["unpriced_types"] == 1 and json.loads(snapshot["gaps"]) == []
    datetime.strptime(snapshot["captured_at"], "%Y-%m-%d %H:%M:%S")
    holding = {
        (r["owner_id"], r["component"], r["type_id"]): (r["quantity"], r["price"], r["price_source"])
        for r in conn.execute("SELECT * FROM net_worth_holding")
    }
    assert holding[(A, "assets", ids["hulk_bp"])] == (1, None, None)
    assert holding[(CORP, "manufacturing", ids["hulk"])] == (2, 300e6, "structure")
    assert holding[(CORP, "assets", ids["trit"])] == (1_000, 5.0, "jita")
    assert "net worth recorded: 600,063,880 ISK across 2 owners, 1 item types without a price" == (
        networth.summary_line(result)
    )
    # A second capture adds a snapshot and REPLACES the holdings.
    feeds.corp["assets"][CORP] = []
    second = networth.capture(conn, ref, raw)
    assert second.snapshot_id != result.snapshot_id
    assert conn.execute("SELECT COUNT(*) FROM net_worth_snapshot").fetchone()[0] == 2
    assert (CORP, "assets", ids["trit"]) not in {
        (r["owner_id"], r["component"], r["type_id"])
        for r in conn.execute("SELECT * FROM net_worth_holding")
    }
    assert ("corporation", CORP, "assets") not in _values(conn, second.snapshot_id)
    assert ("corporation", CORP, "assets") in _values(conn, result.snapshot_id)  # history kept


def test_a_failed_price_pull_writes_nothing_at_all(conn, ref, ids, feeds, monkeypatch):
    raw = _world(conn, ids, feeds)
    monkeypatch.setattr(networth, "fetch_jita_sells", lambda t: (_ for _ in ()).throw(http_error(503)))
    with pytest.raises(httpx.HTTPStatusError):
        networth.capture(conn, ref, raw)
    assert conn.execute("SELECT COUNT(*) FROM net_worth_snapshot").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM net_worth_value").fetchone()[0] == 0
    assert not conn.in_transaction


def test_a_failure_while_saving_rolls_the_quotes_back_too(conn, ref, ids, feeds, monkeypatch):
    raw = _world(conn, ids, feeds)
    monkeypatch.setattr(networth, "fetch_jita_sells", lambda t: {ids["trit"]: 5.0})
    monkeypatch.setattr(networth, "fetch_structure_sells", lambda conn, s, t: {})
    monkeypatch.setattr(networth, "save_snapshot", lambda *a, **k: (_ for _ in ()).throw(ValueError("x")))
    with pytest.raises(ValueError):
        networth.capture(conn, ref, raw)
    assert conn.execute(
        "SELECT COUNT(*) FROM market_price WHERE source = ?", (networth.JITA_SOURCE,)
    ).fetchone()[0] == 0


def test_capture_with_nobody_counted_records_nothing_and_says_nothing(conn, ref, feeds, monkeypatch):
    add_character(conn, A, worth=0)
    monkeypatch.setattr(networth, "fetch_jita_sells", refuse)
    assert networth.capture(conn, ref, membership(c2001=NPC_CORP)) is None
    assert networth.summary_line(None) is None
    assert conn.execute("SELECT COUNT(*) FROM net_worth_snapshot").fetchone()[0] == 0


def test_a_gap_is_recorded_on_the_snapshot_and_in_the_summary(conn, ref, ids, feeds, monkeypatch):
    raw = _world(conn, ids, feeds)
    feeds.denied = {("orders", CORP, A)}
    monkeypatch.setattr(networth, "fetch_jita_sells", lambda t: {})
    monkeypatch.setattr(networth, "fetch_structure_sells", lambda conn, s, t: {})
    result = networth.capture(conn, ref, raw)
    assert json.loads(conn.execute("SELECT gaps FROM net_worth_snapshot").fetchone()[0]) == [
        ["corporation", CORP, "orders"]
    ]
    assert networth.summary_line(result).endswith("1 feed not readable")


# ---------------------------------------------------------------------------
# View
# ---------------------------------------------------------------------------

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)


def snap(conn, at, values, unpriced=0, gaps=()):
    """values: {(owner_kind, owner_id, component): isk}"""
    holdings = networth.Holdings(gaps=list(gaps))
    for (kind, owner_id, component), isk in values.items():
        holdings.add_isk((kind, owner_id), component, isk)
    result = networth.save_snapshot(conn, holdings, {}, captured_at=at)
    conn.execute(
        "UPDATE net_worth_snapshot SET unpriced_types = ? WHERE snapshot_id = ?",
        (unpriced, result.snapshot_id),
    )
    conn.commit()
    return result.snapshot_id


def line(view, name):
    """One line's values in the graph's data, by its label."""
    return next(ln for ln in view["plot"]["lines"] if ln["label"] == name)["values"]


def epoch(text):
    return int(datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp())


def test_view_before_any_snapshot(conn, ref):
    view = networth.build_view(conn, ref, "90", now=NOW)
    assert view["latest"] is None and view["plot"] is None and view["total_snapshots"] == 0


def test_view_latest_change_buckets_and_lines(conn, ref):
    add_character(conn, A, "Alice")
    add_corp(conn)
    snap(conn, "2026-11-30 08:00:00", {("character", A, "wallet"): 100.0,
                                       ("corporation", CORP, "assets"): 900.0})
    snap(conn, "2026-12-02 09:00:00", {("character", A, "wallet"): 111.0})   # its own dot
    snap(conn, "2026-12-02 21:00:00", {("character", A, "wallet"): 150.0,
                                       ("corporation", CORP, "assets"): 1_050.0,
                                       ("corporation", CORP, "couriers"): 300.0}, unpriced=4)
    view = networth.build_view(conn, ref, "365", now=NOW)
    latest = view["latest"]
    assert latest["total"] == 1_500.0 and latest["change"] == 500.0
    assert latest["change_pct"] == pytest.approx(50.0) and latest["since"] == "2026-11-30"
    assert latest["unpriced_types"] == 4 and view["snapshots"] == 3
    by_key = {c["key"]: c for c in view["components"]}
    assert [c["key"] for c in view["components"]] == list(networth.COMPONENTS)
    assert by_key["assets"]["value"] == 1_050.0 and by_key["assets"]["change"] == 150.0
    assert by_key["couriers"]["value"] == 300.0 and by_key["sell_orders"]["value"] == 0.0
    plot = view["plot"]
    # one point per ESI update, two on the same day included, at its own time
    assert plot["t"] == [epoch("2026-11-30 08:00:00"), epoch("2026-12-02 09:00:00"),
                         epoch("2026-12-02 21:00:00")]
    assert [ln["key"] for ln in plot["lines"]] == list(networth.LINES)
    assert [ln["label"] for ln in plot["lines"]] == ["Net worth"] + [
        networth.LABELS[c] for c in networth.COMPONENTS]
    assert [ln["tone"] for ln in plot["lines"]] == ["accent", "s1", "s2", "s3", "s4", "s5", "s6", "dim"]
    assert all(ln["shown"] for ln in plot["lines"]) and plot["imported"] == 0
    assert line(view, "Net worth") == [1_000.0, 111.0, 1_500.0]
    assert line(view, "Wallet") == [100.0, 111.0, 150.0]
    assert line(view, "Couriers") == [0.0, 0.0, 300.0]
    # the axis spans the view — the last 365 days, rolling — to now
    assert plot["t0"] == epoch("2025-12-03 12:00:00") and plot["t1"] == int(NOW.timestamp())
    json.dumps(plot)  # it goes to the page as JSON
    assert [o["name"] for o in view["owners"]] == ["Test Holdings", "Alice"]
    assert view["owners"][0]["values"] == {"assets": 1_050.0, "couriers": 300.0}


def test_view_window_and_all(conn, ref):
    add_character(conn, A)
    snap(conn, "2025-06-01 08:00:00", {("character", A, "wallet"): 10.0})
    snap(conn, "2026-12-01 08:00:00", {("character", A, "wallet"): 30.0})
    recent = networth.build_view(conn, ref, "365", now=NOW)
    assert recent["snapshots"] == 1 and recent["latest"]["change"] is None
    assert recent["total_snapshots"] == 2
    everything = networth.build_view(conn, ref, "all", now=NOW)
    assert everything["snapshots"] == 2 and everything["latest"]["change"] == 20.0
    # All: the axis starts at the first snapshot
    assert everything["plot"]["t0"] == epoch("2025-06-01 08:00:00") == everything["plot"]["t"][0]
    assert len(recent["plot"]["t"]) == 1 and len(everything["plot"]["t"]) == 2
    # 1 year is the default (user ruling 2026-12-06)
    for other in ("bogus", "90", "", None):
        assert networth.build_view(conn, ref, other, now=NOW)["window"] == "365"
    assert networth.build_view(conn, ref, now=NOW)["window"] == "365"
    assert recent["windows"] == [("1", "1 day"), ("7", "7 days"), ("30", "30 days"),
                                 ("365", "1 year"), ("all", "All")]
    assert recent["window_label"] == "1 year"
    # rolling windows, to the second: 12-01 08:00 is 52 h before NOW
    for key, seen in (("1", 0), ("7", 1), ("30", 1)):
        assert networth.build_view(conn, ref, key, now=NOW)["snapshots"] == seen
    week = networth.build_view(conn, ref, "7", now=NOW)["plot"]
    assert week["t1"] - week["t0"] == 7 * 86_400
    old_only = networth.build_view(conn, ref, "365", now=datetime(2028, 6, 1, tzinfo=timezone.utc))
    assert old_only["latest"] is None and old_only["total_snapshots"] == 2


def test_the_owner_toggle_is_honoured_at_read_time_over_the_whole_history(conn, ref):
    add_character(conn, A, "Alice")
    add_corp(conn)
    snap(conn, "2026-12-01 08:00:00", {("character", A, "wallet"): 100.0,
                                       ("corporation", CORP, "wallet"): 900.0})
    snap(conn, "2026-12-02 08:00:00", {("character", A, "wallet"): 120.0,
                                       ("corporation", CORP, "wallet"): 880.0})
    conn.execute("UPDATE esi_corp SET count_net_worth = 0")
    conn.commit()
    view = networth.build_view(conn, ref, "365", now=NOW)
    assert line(view, "Net worth") == [100.0, 120.0]
    assert view["latest"]["total"] == 120.0 and [o["name"] for o in view["owners"]] == ["Alice"]
    assert view["owners_counted"] == 1
    conn.execute("UPDATE esi_corp SET count_net_worth = 1")
    conn.commit()
    view = networth.build_view(conn, ref, "365", now=NOW)
    assert line(view, "Net worth") == [1_000.0, 1_000.0]
    # an owner that left the pool is no longer counted either
    conn.execute("DELETE FROM pool_character")
    conn.commit()
    assert networth.build_view(conn, ref, "365", now=NOW)["latest"]["total"] == 880.0


def test_show_picks_the_lines_and_each_key_carries_its_toggle(conn, ref):
    add_character(conn, A)
    snap(conn, "2026-12-01 08:00:00", {("character", A, "wallet"): 5.0, ("character", A, "assets"): 7.0})
    assert networth.parse_shown(None) == networth.LINES == networth.parse_shown("")
    assert networth.LINES == ("total", *networth.COMPONENTS)
    assert networth.parse_shown("assets,wallet,bogus") == ("wallet", "assets")
    assert networth.parse_shown("none") == ()
    view = networth.build_view(conn, ref, "365", networth.parse_shown("wallet,assets"), now=NOW)
    # every line travels to the page; `shown` says which start visible
    assert [ln["key"] for ln in view["plot"]["lines"] if ln["shown"]] == ["wallet", "assets"]
    assert len(view["plot"]["lines"]) == 8
    assert view["show_param"] == "wallet,assets"
    assert view["total_line"] == {"shown": False, "toggle": "total,wallet,assets"}
    keys = {c["key"]: c for c in view["components"]}
    assert keys["wallet"]["shown"] and not keys["couriers"]["shown"]
    assert keys["wallet"]["toggle"] == "assets" and keys["couriers"]["toggle"] == "wallet,assets,couriers"
    # the total still sums every component, shown or not
    assert view["latest"]["total"] == 12.0
    everything = networth.build_view(conn, ref, "365", now=NOW)
    assert everything["show_param"] is None
    assert {c["key"]: c for c in everything["components"]}["wallet"]["toggle"] == ",".join(
        ("total", *networth.COMPONENTS[1:])
    )
    assert everything["total_line"] == {"shown": True, "toggle": ",".join(networth.COMPONENTS)}
    only = networth.build_view(conn, ref, "365", ("wallet",), now=NOW)
    assert {c["key"]: c for c in only["components"]}["wallet"]["toggle"] == "none"
    nothing = networth.build_view(conn, ref, "365", (), now=NOW)
    assert nothing["show_param"] == "none" and not any(ln["shown"] for ln in nothing["plot"]["lines"])
    six = networth.build_view(conn, ref, "365", ("total", *networth.COMPONENTS[1:]), now=NOW)
    assert {c["key"]: c for c in six["components"]}["wallet"]["toggle"] is None


def test_view_notes_top_holdings_and_the_unpriced_list(conn, ref, ids):
    add_character(conn, A, "Alice")
    add_character(conn, B, "Bob", worth=0)
    add_corp(conn)
    holdings = networth.Holdings(gaps=[("corporation", CORP, "assets"), ("character", A, "orders"),
                                       ("character", B, "orders")])
    holdings.add_item(("character", A), "assets", ids["trit"], 100)
    holdings.add_item(("corporation", CORP), "sell_orders", ids["trit"], 50)
    holdings.add_item(("character", A), "assets", ids["hulk"], 1)
    holdings.add_item(("character", A), "assets", ids["hulk_bp"], 3)
    holdings.add_item(("character", B), "assets", ids["pyer"], 9)
    networth.save_snapshot(
        conn, holdings, {ids["trit"]: (5.0, "jita"), ids["hulk"]: (300e6, "structure"),
                         ids["pyer"]: (8.0, "jita")},
        captured_at="2026-12-02 08:00:00",
    )
    conn.commit()
    view = networth.build_view(conn, ref, "365", now=NOW)
    assert view["notes"] == [
        "Test Holdings — assets: not readable (needs Director on a logged-in member) — left out",
        "Alice — market orders: not readable (re-login the character from the ESI tab to grant "
        "the scope) — left out",
    ]
    assert [(e["name"], e["quantity"], e["value"], e["where"]) for e in view["top"]] == [
        ("Hulk", 1, 300e6, ["Assets"]),
        ("Tritanium", 150, 750.0, ["Assets", "Sell orders"]),
    ]
    assert [(e["name"], e["quantity"]) for e in view["unpriced"]] == [("Hulk Blueprint", 3)]
    assert view["structure_priced"] == 1 and view["holding_types"] == 3  # Bob's Pyerite is not counted


def test_every_update_is_a_point_and_a_one_point_all_view_still_spans_a_day(conn, ref):
    add_character(conn, A)
    for day in range(1, 29):
        for hour in (2, 10, 18):
            snap(conn, f"2026-11-{day:02d} {hour:02d}:00:00", {("character", A, "wallet"): float(day)})
    view = networth.build_view(conn, ref, "365", now=NOW)
    assert len(view["plot"]["t"]) == 84 == len(line(view, "Net worth"))
    assert view["plot"]["t"] == sorted(view["plot"]["t"]) and len(set(view["plot"]["t"])) == 84
    conn.execute("DELETE FROM net_worth_value")
    conn.execute("DELETE FROM net_worth_snapshot")
    snap(conn, "2026-12-03 11:00:00", {("character", A, "wallet"): 1.0})
    one = networth.build_view(conn, ref, "all", now=NOW)["plot"]
    assert one["t1"] - one["t0"] == 86_400 and one["t0"] == one["t"][0]


# ---------------------------------------------------------------------------
# Through the ESI update (request level)
# ---------------------------------------------------------------------------


def _findall(pattern, text):
    import re
    return re.findall(pattern, text)


def _state():
    c = sqlite3.connect(config.DB_PATH)
    c.row_factory = sqlite3.Row
    return c


@pytest.fixture
def update_world(seeded_client, monkeypatch, ref):
    """The real POST /esi/refresh with the real refresh_state: one
    character in a player corporation, every fetcher stubbed."""
    ids = {"trit": ref.type_id("Tritanium"), "hulk": ref.type_id("Hulk")}
    feeds = Feeds(monkeypatch)
    c = _state()
    add_character(c, A, "Alice")
    c.execute("UPDATE pool_character SET include_assets = 1 WHERE character_id = ?", (A,))
    c.execute(
        "INSERT INTO location_system (location_id, solar_system_id) VALUES (?, 30000142)", (STATION,)
    )
    c.commit()
    monkeypatch.setattr(esi, "character_corporation_id", lambda cid: CORP)
    monkeypatch.setattr(esi, "corporation_name", lambda kid: "Test Holdings")
    monkeypatch.setattr(esi, "character_with_scope", lambda conn, scope: None)
    monkeypatch.setattr(ledger, "pull_sales", lambda conn, ref: ledger.PullSummary())
    monkeypatch.setattr(market, "refresh_prices", lambda *a, **k: (0, 0, 0))
    monkeypatch.setattr(market, "fetch_adjusted_prices", lambda: {})
    quotes = {ids["trit"]: 5.0, ids["hulk"]: 250e6}
    monkeypatch.setattr(networth, "fetch_jita_sells", lambda t: {k: v for k, v in quotes.items() if k in t})
    feeds.char["wallet"][A] = 1_000.0
    feeds.char["assets"][A] = [asset(1, ids["trit"], 10)]
    feeds.corp["wallet"][CORP] = 2e9
    feeds.corp["assets"][CORP] = [asset(2, ids["trit"], 1_000_000, location_flag="CorpSAG1")]
    feeds.corp["jobs"][CORP] = [
        {**job(1, ids["hulk"], 4), "installer_id": A, "output_location_id": STATION,
         "start_date": "2026-12-01T00:00:00Z", "end_date": "2099-01-01T00:00:00Z"},
    ]
    feeds.corp["contracts"][CORP] = [contract(13, "courier", "in_progress", for_corp=True, collateral=3e9)]
    yield seeded_client, feeds, ids, c, quotes
    c.close()


def test_an_esi_update_records_one_whole_snapshot_and_reuses_what_it_pulled(update_world):
    client, feeds, ids, c, _quotes = update_world
    resp = client.post("/esi/refresh", data={"next": "networth", "window": "all", "show": "wallet"})
    assert resp.status_code == 302
    assert resp.headers["Location"].endswith("/networth?window=all&show=wallet")
    # each of the planning snapshot's feeds was pulled ONCE and shared
    for feed in ("corp_assets", "corp_jobs", "corp_wallet", "char_wallet", "char_jobs"):
        assert len(feeds.fetched(feed)) == 1, feed
    # Alice's personal hangar is off for planning, so only the capture read it
    assert len(feeds.fetched("char_assets")) == 1
    values = {(r["owner_kind"], r["component"]): r["isk"] for r in c.execute("SELECT * FROM net_worth_value")}
    assert values == {
        ("character", "wallet"): 1_000.0,
        ("character", "assets"): 50.0,
        ("corporation", "wallet"): 2e9,
        ("corporation", "assets"): 5e6,
        ("corporation", "manufacturing"): 1e9,
        ("corporation", "couriers"): 3e9,
    }
    html = client.get("/networth").get_data(as_text=True)
    # the view drop-down: five choices, 1 year the default (user ruling 2026-12-06), no tabs
    assert 'id="window-pick"' in html and 'class="subnav"' not in html
    assert [m for m in _findall(r'<option value="(\w+)" (selected)?', html)] == [
        ("1", ""), ("7", ""), ("30", ""), ("365", "selected"), ("all", "")]
    assert '<option value="30" selected>30 days</option>' in client.get(
        "/networth?window=30").get_data(as_text=True)
    assert "net worth recorded: 6,005,001,050 ISK across 2 owners" in html
    assert "6.005B" in html and "Test Holdings" in html and "Alice" in html
    # the graph: uPlot from the app's own static files, fed the points as JSON
    assert 'id="nw-plot"' in html and 'id="zoom-reset"' in html
    assert 'id="zoom-in"' in html and 'id="zoom-out"' in html and "e.ctrlKey" in html
    assert "/static/vendor/uplot/uPlot.iife.min.js" in html and "/static/vendor/uplot/uPlot.min.css" in html
    import re as _re
    plot = json.loads(_re.search(r'<script type="application/json" id="nw-data">(.*?)</script>', html, _re.S).group(1))
    assert len(plot["t"]) == 1 and len(plot["lines"]) == 8
    assert plot["lines"][0]["values"] == [pytest.approx(6_005_001_050.0)]
    assert plot["t1"] - plot["t0"] == 365 * 86_400  # the default view: the last year
    all_html = client.get("/networth?window=all").get_data(as_text=True)
    all_plot = json.loads(_re.search(r'<script type="application/json" id="nw-data">(.*?)</script>', all_html, _re.S).group(1))
    assert all_plot["t1"] - all_plot["t0"] == 86_400  # All, one snapshot: the axis still spans a day
    assert html.count('data-line="') == 8 and "<svg" not in html.split('id="nw-plot"')[1].split("By owner")[0]
    for name in ("uPlot.iife.min.js", "uPlot.min.css"):
        resp = client.get(f"/static/vendor/uplot/{name}")
        assert resp.status_code == 200 and len(resp.data) > 1_000
        resp.close()
    assert "Largest holdings" in html and "Hulk" in html and "Without a price" not in html
    # planning's own snapshot still honours ITS filters (personal hangar off)
    snapshot = store.latest_esi_snapshot(c)
    assert snapshot["on_hand"] == {ids["trit"]: 1_000_000}


def test_a_second_update_adds_a_point_and_past_points_keep_their_prices(update_world):
    client, feeds, ids, c, quotes = update_world
    client.post("/esi/refresh")
    quotes[ids["trit"]] = 10.0
    feeds.corp["wallet"][CORP] = 1e9
    client.post("/esi/refresh")
    rows = c.execute(
        "SELECT s.snapshot_id, SUM(v.isk) AS total FROM net_worth_snapshot s "
        "JOIN net_worth_value v USING (snapshot_id) GROUP BY s.snapshot_id ORDER BY s.snapshot_id"
    ).fetchall()
    assert [r["total"] for r in rows] == [
        pytest.approx(6_005_001_050.0), pytest.approx(5_010_001_100.0),
    ]


def test_a_failed_capture_is_said_in_the_flash_and_leaves_the_rest_of_the_update(update_world, monkeypatch):
    client, _feeds, _ids, c, _quotes = update_world
    monkeypatch.setattr(networth, "fetch_jita_sells", lambda t: (_ for _ in ()).throw(http_error(503)))
    html = client.post("/esi/refresh", follow_redirects=True).get_data(as_text=True)
    assert "ESI refreshed in" in html and "net worth not recorded (503)" in html
    assert c.execute("SELECT COUNT(*) FROM net_worth_snapshot").fetchone()[0] == 0
    assert c.execute("SELECT COUNT(*) FROM esi_snapshot").fetchone()[0] == 2  # seeded + this update


def test_no_capture_when_the_esi_snapshot_did_not_refresh(update_world, monkeypatch):
    client, feeds, _ids, c, _quotes = update_world
    monkeypatch.setattr(esi, "refresh_state", lambda conn, ref: (_ for _ in ()).throw(httpx.ConnectError("down")))
    monkeypatch.setattr(ledger, "mark_skipped", lambda conn, message: None)
    html = client.post("/esi/refresh", follow_redirects=True).get_data(as_text=True)
    assert "net worth not recorded — the ESI snapshot did not refresh" in html
    assert c.execute("SELECT COUNT(*) FROM net_worth_snapshot").fetchone()[0] == 0
    assert feeds.calls == []


def test_a_stubbed_refresh_never_sends_the_capture_to_the_network(update_world, monkeypatch):
    """Every other request-level test stubs refresh_state wholesale: the
    capture must then skip rather than fetch on its own."""
    client, feeds, _ids, c, _quotes = update_world

    def fake_state(conn, ref):
        store.save_esi_snapshot(conn, {}, {}, {}, 0.0, 0.0, {})
        return {"on_hand": {}, "in_progress": {}, "active_jobs": {}}

    monkeypatch.setattr(esi, "refresh_state", fake_state)
    html = client.post("/esi/refresh", follow_redirects=True).get_data(as_text=True)
    assert "net worth not recorded — the ESI snapshot did not read" in html
    assert feeds.calls == [] and c.execute("SELECT COUNT(*) FROM net_worth_snapshot").fetchone()[0] == 0


def test_an_empty_pool_says_nothing_about_net_worth(seeded_client, monkeypatch):
    monkeypatch.setattr(esi, "refresh_state", lambda conn, ref: {"on_hand": {}, "active_jobs": {}})
    monkeypatch.setattr(ledger, "pull_sales", lambda conn, ref: ledger.PullSummary())
    monkeypatch.setattr(market, "refresh_prices", lambda *a, **k: (0, 0, 0))
    monkeypatch.setattr(market, "fetch_adjusted_prices", lambda: {})
    monkeypatch.setattr(esi, "character_with_scope", lambda conn, scope: None)
    html = seeded_client.post("/esi/refresh", follow_redirects=True).get_data(as_text=True)
    assert "ESI refreshed" in html
    assert "net worth recorded" not in html and "net worth not recorded" not in html


def test_the_page_before_any_snapshot_and_its_windows(seeded_client):
    html = seeded_client.get("/networth").get_data(as_text=True)
    assert "No snapshot yet" in html and ">Net Worth</a>" in html
    for path in ("/networth?window=30", "/networth?window=all", "/networth?window=x&show=bogus"):
        assert seeded_client.get(path).status_code == 200, path


def test_the_esi_tab_toggles_count_net_worth_for_characters_and_corporations(update_world):
    client, _feeds, _ids, c, _quotes = update_world
    client.post("/esi/refresh")
    html = client.get("/characters").get_data(as_text=True)
    assert html.count("<th>Count net worth</th>") == 2
    assert client.post(f"/corps/{CORP}/toggle/count_net_worth").status_code == 302
    assert c.execute("SELECT count_net_worth FROM esi_corp").fetchone()[0] == 0
    html = client.get("/networth").get_data(as_text=True)
    assert "Test Holdings" not in html.split("By owner")[1] and "1,050 ISK" in html
    assert client.post(f"/characters/{A}/toggle/count_net_worth").status_code == 302
    assert c.execute("SELECT count_net_worth FROM pool_character").fetchone()[0] == 0
    # the corporation's toggle survives the next update's corp upsert
    client.post("/esi/refresh")
    assert c.execute("SELECT count_net_worth FROM esi_corp").fetchone()[0] == 0
    assert c.execute("SELECT COUNT(*) FROM net_worth_snapshot").fetchone()[0] == 1


# ---------------------------------------------------------------------------
# jEveAssets history import
# ---------------------------------------------------------------------------


def jeve_point(ms, **fields):
    base = {"date": ms, "assets": 0.0, "implants": 9e9, "escrows": 0.0, "escrowstocover": 7e9,
            "sellorders": 0.0, "walletbalance": 0.0, "manufacturing": 0.0,
            "contractcollateral": 0.0, "contractvalue": 0.0, "skillpoints": 5_000_000}
    return {**base, **fields}


T1 = 1_760_000_000_000  # 2025-10-09 08:53:20 UTC
DAY = 86_400_000


def _snapshots(conn):
    out = []
    for s in conn.execute("SELECT * FROM net_worth_snapshot ORDER BY captured_at"):
        values = {
            (r["owner_kind"], r["owner_id"], r["component"]): r["isk"]
            for r in conn.execute("SELECT * FROM net_worth_value WHERE snapshot_id = ?", (s["snapshot_id"],))
        }
        out.append((s["captured_at"], s["source"], values))
    return out


def test_jeve_import_known_owners_only_mapped_components_carried_forward(conn, tmp_path):
    add_character(conn, A, "Alice")
    add_corp(conn, name="Test Holdings")
    data = {
        "Alice": [
            jeve_point(T1, walletbalance=100.0, assets=50.0),
            jeve_point(T1 + 2 * DAY, walletbalance=120.0),
        ],
        "Test Holdings": [
            jeve_point(T1 + DAY, assets=1_000.0, sellorders=10.0, escrows=20.0, manufacturing=30.0,
                       contractvalue=40.0, contractcollateral=50.0),
            {"date": "junk"},
        ],
        "Stranger": [jeve_point(T1, walletbalance=9e12)],
    }
    result = networth.import_jeve(conn, networth.parse_jeve(json.dumps(data).encode()))
    assert result == networth.JeveImport(
        snapshots=3, owners=("Alice", "Test Holdings"), ignored_owners=1,
        first="2025-10-09 08:53:20", last="2025-10-11 08:53:20",
    )
    a, k = ("character", A), ("corporation", CORP)
    corp_values = {
        (*k, "assets"): 1_000.0, (*k, "sell_orders"): 10.0, (*k, "buy_escrow"): 20.0,
        (*k, "manufacturing"): 30.0, (*k, "contracts"): 40.0, (*k, "couriers"): 50.0,
    }
    assert _snapshots(conn) == [
        ("2025-10-09 08:53:20", "jeveassets", {(*a, "wallet"): 100.0, (*a, "assets"): 50.0}),
        # the corporation's update skipped Alice: she is carried, not dropped
        ("2025-10-10 08:53:20", "jeveassets",
         {(*a, "wallet"): 100.0, (*a, "assets"): 50.0, **corp_values}),
        ("2025-10-11 08:53:20", "jeveassets", {(*a, "wallet"): 120.0, **corp_values}),
    ]
    # idempotent: a second import replaces, never doubles
    assert networth.import_jeve(conn, data).snapshots == 3
    assert conn.execute("SELECT COUNT(*) FROM net_worth_snapshot").fetchone()[0] == 3
    assert networth.imported_count(conn) == 3


def test_jeve_import_stops_at_magoos_first_own_snapshot_and_remove_keeps_ours(conn, ref, tmp_path):
    add_character(conn, A, "Alice")
    own = snap(conn, "2025-10-10 00:00:00", {("character", A, "wallet"): 777.0})
    result = networth.import_jeve(conn, {"Alice": [
        jeve_point(T1, walletbalance=100.0), jeve_point(T1 + DAY, walletbalance=200.0),
    ]})
    assert (result.snapshots, result.last) == (1, "2025-10-09 08:53:20")
    view = networth.build_view(conn, ref, "all", now=datetime(2025, 10, 12, tzinfo=timezone.utc))
    assert line(view, "Net worth") == [100.0, 777.0] and view["plot"]["imported"] == 1
    assert view["imported"] == 1 and view["imported_until"] == "2025-10-09 08:53:20"
    assert view["latest"]["total"] == 777.0
    assert networth.remove_jeve_import(conn) == 1
    conn.commit()
    assert [r[0] for r in conn.execute("SELECT snapshot_id FROM net_worth_snapshot")] == [own]
    assert conn.execute("SELECT COUNT(*) FROM net_worth_value").fetchone()[0] == 1


def test_jeve_parse_refuses_what_is_not_a_tracker_file_and_nothing_is_written(conn):
    add_character(conn, A, "Alice")
    with pytest.raises(ValueError, match="not JSON"):
        networth.parse_jeve(b"{not json")
    with pytest.raises(ValueError, match="not JSON"):
        networth.parse_jeve(bytes([0xFF, 0xFE, 0x00]) + b"binary")
    for foreign in (b"[1, 2]", b'{"settings": {"a": 1}}', b'"text"'):
        with pytest.raises(ValueError, match="not a jEveAssets tracker.json"):
            networth.parse_jeve(foreign)
    # a BOM (a file saved by a Windows editor) and a str are both fine
    assert networth.parse_jeve(bytes([0xEF, 0xBB, 0xBF]) + b"{}") == {} == networth.parse_jeve("{}")
    nobody = networth.import_jeve(conn, {"Stranger": [jeve_point(T1)]})
    assert (nobody.snapshots, nobody.owners, nobody.ignored_owners) == (0, (), 1)
    assert conn.execute("SELECT COUNT(*) FROM net_worth_snapshot").fetchone()[0] == 0


def _upload(client, data, **form):
    import io

    body = data if isinstance(data, bytes) else json.dumps(data).encode()
    return client.post(
        "/networth/import-jeve",
        data={"tracker": (io.BytesIO(body), "tracker.json"), **form},
        content_type="multipart/form-data", follow_redirects=True,
    ).get_data(as_text=True)


def test_the_import_is_offered_on_first_use_then_lives_in_settings(seeded_client):
    c = _state()
    add_character(c, A, "Alice")
    data = {"Alice": [jeve_point(T1, walletbalance=5e9)], "Stranger": [jeve_point(T1, walletbalance=1.0)]}
    html = seeded_client.get("/networth").get_data(as_text=True)
    assert 'id="jeve-offer"' in html and 'type="file"' in html and "No snapshot yet" in html
    assert 'id="networth"' in seeded_client.get("/settings").get_data(as_text=True)
    # nothing chosen, the wrong file, a file with nobody we know: the offer stays
    resp = seeded_client.post("/networth/import-jeve", data={}, follow_redirects=True)
    assert "choose the tracker.json file first" in resp.get_data(as_text=True)
    assert "that file is not a jEveAssets tracker.json" in _upload(seeded_client, b"[1]")
    html = _upload(seeded_client, {"Stranger": [jeve_point(T1)]})
    assert "none of the 1 owners in that file" in html and 'id="jeve-offer"' in html
    # the import itself
    html = _upload(seeded_client, data)
    assert "imported 1 jEveAssets points for Alice (2025-10-09 to 2025-10-09)" in html
    assert "1 other owners in the file were left out" in html
    assert "5.000B" in html and "keep <b>its</b> valuation" in html
    assert 'id="jeve-offer"' not in html and 'type="file"' not in html
    assert networth.import_prompt(c) is False
    # ... and from Settings: import again (replaces), then remove
    settings_html = seeded_client.get("/settings").get_data(as_text=True)
    assert "1 imported point on the" in settings_html and 'type="file"' in settings_html
    html = _upload(seeded_client, data, next="settings")
    assert c.execute("SELECT COUNT(*) FROM net_worth_snapshot").fetchone()[0] == 1
    resp = seeded_client.post("/networth/import-jeve/remove")
    assert resp.status_code == 302 and resp.headers["Location"].endswith("/settings#networth")
    assert c.execute("SELECT COUNT(*) FROM net_worth_snapshot").fetchone()[0] == 0
    assert "Nothing imported." in seeded_client.get("/settings").get_data(as_text=True)
    # removed, but the tab's offer does not come back
    assert 'id="jeve-offer"' not in seeded_client.get("/networth").get_data(as_text=True)
    c.close()


def test_hide_ends_the_offer_without_importing(seeded_client):
    c = _state()
    assert 'id="jeve-offer"' in seeded_client.get("/networth").get_data(as_text=True)
    resp = seeded_client.post("/networth/import-jeve/hide", data={"window": "all"})
    assert resp.status_code == 302 and resp.headers["Location"].endswith("/networth?window=all")
    assert 'id="jeve-offer"' not in seeded_client.get("/networth").get_data(as_text=True)
    assert 'type="file"' in seeded_client.get("/settings").get_data(as_text=True)
    assert c.execute("SELECT COUNT(*) FROM net_worth_snapshot").fetchone()[0] == 0
    c.close()


# ---------------------------------------------------------------------------
# Unrefined and compressed items at their refined value (ruling 2026-12-05)
# ---------------------------------------------------------------------------


def _refinables(ref):
    route = next(iter(ref.alchemy_routes().values()))
    sources = ref.compressed_sources()
    ore = next(s for s in sources.values() if s.kind == "ore" and s.portion_size > 1)
    gas = next(s for s in sources.values() if s.kind == "gas")
    return route, ore, gas


def test_refine_recipes_per_unit_at_the_settings_yields(conn, ref, ids):
    route, ore, gas = _refinables(ref)
    conn.execute(
        "UPDATE settings SET alchemy_reprocess_yield = 0.5, compressed_ore_yield = 0.8, "
        "compressed_gas_yield = 0.9, compressed_reprocess_tax = 0.25"
    )
    settings = store.get_settings(conn)
    held = {route.unrefined_id, ore.compressed_id, gas.compressed_id, ids["trit"]}
    recipes = networth.refine_recipes(ref, settings, held)
    assert set(recipes) == held - {ids["trit"]}
    assert dict(recipes[route.unrefined_id]) == pytest.approx({
        route.composite_id: route.composite_qty * 0.5,
        **{m: q * 0.5 for m, q in route.recovered},
    })
    # ore: yield, less the tax on what comes out, per ONE unit of a batch
    assert dict(recipes[ore.compressed_id]) == pytest.approx(
        {m: base * 0.8 * 0.75 / ore.portion_size for m, base in ore.outputs}
    )
    # gas decompression is untaxed
    assert dict(recipes[gas.compressed_id]) == pytest.approx(
        {m: base * 0.9 / gas.portion_size for m, base in gas.outputs}
    )
    # only what is held; a zero yield leaves the type at its market price
    assert networth.refine_recipes(ref, settings, {ids["trit"]}) == {}
    conn.execute("UPDATE settings SET alchemy_reprocess_yield = 0, compressed_ore_yield = 0")
    assert set(networth.refine_recipes(ref, store.get_settings(conn), held)) == {gas.compressed_id}


def test_refined_value_replaces_the_market_quote_only_when_every_output_is_quoted():
    """Review 2026-12-05: a type with ANY output unquoted keeps its own
    quote (or stays unpriced) — the sum over the quoted outputs alone
    was a partial value under the 'refined' label (type 1 read 11.0)."""
    prices = {1: (100.0, "jita"), 10: (5.0, "jita"), 11: (2.0, "structure"), 3: (7.0, "jita")}
    recipes = {1: [(10, 2.0), (11, 0.5), (12, 9.0)], 2: [(10, 4.0)], 3: [(12, 1.0)],
               4: [(12, 1.0)], 5: [(10, 2.0), (11, 0.5)], 6: [(10, 1.0), (12, 1.0)]}
    assert networth.apply_refined_values(prices, recipes) == {
        1: (100.0, "jita"),        # output 12 has no quote: its own quote stands
        2: (20.0, "refined"),      # no market quote of its own: now priced
        3: (7.0, "jita"),          # no output quoted: keeps its own quote
        5: (11.0, "refined"),      # 2 x 5 + 0.5 x 2, every output quoted
        10: (5.0, "jita"), 11: (2.0, "structure"),
    }                              # 4 and 6: no whole refined value, no own quote — unpriced
    assert 1 in prices and prices[1] == (100.0, "jita")  # the input map is not mutated


def test_capture_values_unrefined_and_compressed_at_what_they_refine_into(
    conn, ref, ids, feeds, monkeypatch
):
    route, ore, _gas = _refinables(ref)
    add_character(conn, A)
    conn.execute(
        "UPDATE settings SET alchemy_reprocess_yield = 0.5, compressed_ore_yield = 0.8, "
        "compressed_reprocess_tax = 0.25"
    )
    conn.commit()
    feeds.char["assets"][A] = [asset(1, ore.compressed_id, 1_000), asset(2, ids["trit"], 10)]
    feeds.char["jobs"][A] = [job(1, route.unrefined_id, 1, activity=11)]
    asked = []

    def jita(type_ids):
        asked.append(set(type_ids))
        quotes = {m: 10.0 for m, _ in ore.outputs}
        # every output quoted (review 2026-12-05: a refined value is whole
        # or the type keeps its own quote), the recovered inputs included
        quotes.update({m: 3.0 for m, _ in route.recovered})
        quotes.update({route.composite_id: 1_000.0, ore.compressed_id: 999_999.0,
                       route.unrefined_id: 999_999.0, ids["trit"]: 4.0})
        return {t: p for t, p in quotes.items() if t in type_ids}

    monkeypatch.setattr(networth, "fetch_jita_sells", jita)
    monkeypatch.setattr(networth, "fetch_structure_sells", lambda conn, s, t: {})
    result = networth.capture(conn, ref, membership(c2001=NPC_CORP))
    # the outputs were priced too, though none of them is held
    assert {m for m, _ in ore.outputs} | {route.composite_id} <= asked[0]
    ore_unit = sum(base for _m, base in ore.outputs) * 10.0 * 0.8 * 0.75 / ore.portion_size
    job_units = ref.blueprint_for_product(route.unrefined_id).portion_size
    values = _values(conn, result.snapshot_id)
    assert values[("character", A, "assets")] == pytest.approx(1_000 * ore_unit + 40.0)
    assert values[("character", A, "manufacturing")] == pytest.approx(
        job_units * 0.5 * (
            route.composite_qty * 1_000.0 + sum(q for _m, q in route.recovered) * 3.0
        )
    )
    holding = {r["type_id"]: (r["price"], r["price_source"]) for r in conn.execute(
        "SELECT * FROM net_worth_holding")}
    assert holding[ore.compressed_id] == (pytest.approx(ore_unit), "refined")
    assert holding[route.unrefined_id][1] == "refined" and holding[ids["trit"]] == (4.0, "jita")
    assert result.unpriced_types == 0


def test_isk_at_four_significant_figures():
    """The Net Worth and Ledger tabs' abbreviated figure (ruling 2026-12-05)."""
    from magoo.web import isk_sig

    assert [isk_sig(v) for v in (
        2_071_009_705_720, 775.4e9, 45.52e9, 5.8e9, 535.3e6, 12_500, 376, 0,
    )] == ["2,071B", "775.4B", "45.52B", "5.800B", "535.3M", "12.50K", "376", "0"]
    # rounded to the significant figures first, so a carry changes the unit
    assert isk_sig(999.96e6) == "1.000B" and isk_sig(999.94e6) == "999.9M"
    assert isk_sig(99_995) == "100.0K" and isk_sig(999.96) == "1.000K"
    assert isk_sig(-1_234_567) == "\u22121.235M" and isk_sig(None) == "\u2014"
    assert isk_sig(123_456_789_012_345) == "123,500B" and isk_sig(0.4) == "0"


# ---------------------------------------------------------------------------
# Review 2026-12-05
# ---------------------------------------------------------------------------


def test_an_import_that_yields_nothing_leaves_the_earlier_import_alone(conn):
    """A file with no known owner, an empty file, or one whose points are
    all newer than Magoo's first capture is reported as not imported —
    and used to delete the earlier import before finding that out."""
    add_character(conn, A, "Alice")
    good = {"Alice": [jeve_point(T1, walletbalance=1.0), jeve_point(T1 + DAY, walletbalance=2.0)]}
    assert networth.import_jeve(conn, good).snapshots == 2
    before = _snapshots(conn)
    nobody = networth.import_jeve(conn, {"Stranger": [jeve_point(T1)], "Other": []})
    assert (nobody.snapshots, nobody.owners, nobody.ignored_owners) == (0, (), 2)
    assert networth.imported_count(conn) == 2
    empty = networth.import_jeve(conn, networth.parse_jeve(b"{}"))
    assert (empty.snapshots, empty.owners, empty.ignored_owners) == (0, (), 0)
    assert networth.imported_count(conn) == 2
    snap(conn, "2025-10-20 00:00:00", {("character", A, "wallet"): 5.0})
    newer = networth.import_jeve(conn, {"Alice": [jeve_point(T1 + 30 * DAY, walletbalance=9.0)]})
    assert (newer.snapshots, newer.owners, newer.first, newer.last) == (0, ("Alice",), None, None)
    assert networth.imported_count(conn) == 2 and not conn.in_transaction
    assert _snapshots(conn)[:2] == before


@pytest.mark.parametrize("bad", [
    '{"date": Infinity}',                    # int(inf): OverflowError
    '{"date": 1e400}',
    '{"date": 1e30}',                        # no calendar holds it
    '{"date": 1e17}',                        # OSError [Errno 22] on Windows
    '{"date": 253402300800000}',             # year 10000
    '{"date": -100000000000000}',
    '{"date": -1}',                          # used to import as a 1969 point
    '{"date": 1760000000}',                  # seconds for milliseconds: 1970
    '{"date": %d, "walletbalance": NaN}' % (T1 + DAY),       # NULL to SQLite
    '{"date": %d, "walletbalance": Infinity}' % (T1 + DAY),  # breaks the page
    '{"date": %d, "assets": 1e999}' % (T1 + DAY),
    '{"date": %d, "assets": [1]}' % (T1 + DAY),
    '"not a point"',
])
def test_a_point_no_snapshot_can_hold_is_skipped_not_fatal(conn, bad):
    add_character(conn, A, "Alice")
    raw = '{"Alice": [%s, {"date": %d, "walletbalance": 7.0}]}' % (bad, T1)
    result = networth.import_jeve(conn, networth.parse_jeve(raw))
    assert (result.snapshots, result.first, result.last) == (
        1, "2025-10-09 08:53:20", "2025-10-09 08:53:20")
    assert _snapshots(conn) == [
        ("2025-10-09 08:53:20", "jeveassets", {("character", A, "wallet"): 7.0})]


def test_a_refused_import_through_the_route_keeps_the_earlier_one(seeded_client, monkeypatch):
    """The same through POST /networth/import-jeve, with the route's two
    "not imported" messages, a damaged file and the size cap."""
    from magoo import web

    c = _state()
    add_character(c, A, "Alice")
    good = {"Alice": [jeve_point(T1, walletbalance=5e9), jeve_point(T1 + DAY, walletbalance=6e9)]}
    assert "imported 2 jEveAssets points" in _upload(seeded_client, good)
    html = _upload(seeded_client, {"Stranger": [jeve_point(T1)]}, next="settings")
    assert "none of the 1 owners in that file" in html and "Nothing imported." not in html
    assert networth.imported_count(c) == 2
    assert "none of the 0 owners in that file" in _upload(seeded_client, b"{}")
    assert networth.imported_count(c) == 2
    snap(c, "2025-10-20 00:00:00", {("character", A, "wallet"): 5.0})
    html = _upload(seeded_client, {"Alice": [jeve_point(T1 + 30 * DAY, walletbalance=9.0)]})
    assert "holds no point older than Magoo" in html
    assert networth.imported_count(c) == 2
    # a damaged point: skipped, the rest imported, and the tab still renders
    raw = ('{"Alice": [{"date": 1e30}, {"date": %d, "walletbalance": 1e999}, '
           '{"date": %d, "walletbalance": 4e9}]}' % (T1, T1 + DAY)).encode()
    html = _upload(seeded_client, raw)
    assert "imported 1 jEveAssets points for Alice (2025-10-10 to 2025-10-10)" in html
    assert seeded_client.get("/networth").status_code == 200
    # the backstop: whatever import_jeve raises is a flash, not a 500
    def boom(conn, data):
        raise OSError(22, "Invalid argument")
    monkeypatch.setattr(networth, "import_jeve", boom)
    assert "jEveAssets history not imported — [Errno 22]" in _upload(seeded_client, good)
    # the cap: an oversized upload is refused before it is parsed
    monkeypatch.setattr(web, "_TRACKER_MAX_BYTES", 64)
    monkeypatch.setattr(networth, "parse_jeve", lambda raw: pytest.fail("parsed"))
    html = _upload(seeded_client, b" " * 65)
    assert "jEveAssets history not imported — that file is larger than" in html
    assert networth.imported_count(c) == 1
    c.close()


def test_an_owner_switched_off_and_back_on_reads_flat_not_as_a_dip(conn, ref):
    """#21: a snapshot taken while an owner is off carries its value rows
    forward from the latest snapshot that has any. Hidden while it is off;
    back on, the stretch reads flat — it used to hold nothing for the
    owner and draw a dip of its whole worth."""
    add_character(conn, A, "Alice")
    add_character(conn, B, "Bob")
    add_corp(conn)
    a, b, k = ("character", A), ("character", B), ("corporation", CORP)
    snap(conn, "2026-11-30 08:00:00", {(*a, "wallet"): 100.0, (*k, "assets"): 900.0,
                                       (*k, "couriers"): 50.0})
    conn.execute("UPDATE esi_corp SET count_net_worth = 0")
    conn.execute("UPDATE pool_character SET count_net_worth = 0 WHERE character_id = ?", (B,))
    first = snap(conn, "2026-12-01 08:00:00", {(*a, "wallet"): 110.0})
    second = snap(conn, "2026-12-02 08:00:00", {(*a, "wallet"): 120.0})

    def stored(snapshot_id):
        return {
            (r["owner_kind"], r["owner_id"], r["component"]): r["isk"]
            for r in conn.execute(
                "SELECT * FROM net_worth_value WHERE snapshot_id = ?", (snapshot_id,))
        }

    carried = {(*k, "assets"): 900.0, (*k, "couriers"): 50.0}
    assert stored(first) == {(*a, "wallet"): 110.0, **carried}
    # carried again from the carry; Bob never had a row, so there is none to carry
    assert stored(second) == {(*a, "wallet"): 120.0, **carried}
    assert not any(key[:2] == b for key in stored(second))
    # off: the read-time filter hides the corporation over the whole graph
    view = networth.build_view(conn, ref, "all", now=NOW)
    assert line(view, "Net worth") == [100.0, 110.0, 120.0]
    # back on: flat across the time it was off, then valued afresh
    conn.execute("UPDATE esi_corp SET count_net_worth = 1")
    last = snap(conn, "2026-12-03 08:00:00", {(*a, "wallet"): 130.0, (*k, "assets"): 990.0})
    assert stored(last) == {(*a, "wallet"): 130.0, (*k, "assets"): 990.0}
    view = networth.build_view(conn, ref, "all", now=NOW)
    assert line(view, "Net worth") == [1_050.0, 1_060.0, 1_070.0, 1_120.0]
    assert line(view, "Assets") == [900.0, 900.0, 900.0, 990.0]
    assert line(view, "Couriers") == [50.0, 50.0, 50.0, 0.0]


def test_the_carry_is_outside_the_capture_figures_and_skips_a_removed_owner(conn):
    """The Capture describes what was READ (the flash's total and owner
    count); an owner whose row is gone is not carried."""
    add_character(conn, A, "Alice")
    add_character(conn, B, "Bob")
    snap(conn, "2026-11-30 08:00:00", {("character", A, "wallet"): 100.0,
                                       ("character", B, "wallet"): 40.0,
                                       ("character", C, "wallet"): 7.0})  # C: no pool row
    conn.execute("UPDATE pool_character SET count_net_worth = 0 WHERE character_id = ?", (B,))
    holdings = networth.Holdings(owners=[("character", A)])
    holdings.add_isk(("character", A), "wallet", 110.0)
    result = networth.save_snapshot(conn, holdings, {}, captured_at="2026-12-01 08:00:00")
    assert (result.total, result.owners) == (110.0, 1)
    assert {
        (r["owner_id"], r["isk"]) for r in conn.execute(
            "SELECT * FROM net_worth_value WHERE snapshot_id = ?", (result.snapshot_id,))
    } == {(A, 110.0), (B, 40.0)}


def test_a_refused_contract_items_call_is_a_gap_of_its_own(conn, ref, ids, feeds):
    """#30: the contract list answered, the items call did not (403): the
    goods are left out AND the snapshot says so — once per owner, under a
    family that does not claim the whole contracts feed was unreadable."""
    add_character(conn, A, "Alice")
    feeds.char["contracts"][A] = [
        contract(10, "item_exchange", "outstanding"),
        contract(11, "auction", "outstanding"),
        contract(12, "item_exchange", "outstanding"),
    ]
    feeds.items[10] = http_error(403)
    feeds.items[11] = http_error(403)
    feeds.items[12] = [{"type_id": ids["trit"], "quantity": 5, "is_included": True}]
    h = networth.gather(conn, ref, membership(c2001=NPC_CORP))
    assert h.gaps == [("character", A, "contract_items")]
    assert h.items == {(("character", A), "contracts", ids["trit"]): 5}
    snap(conn, "2026-12-02 09:00:00", {("character", A, "wallet"): 1.0}, gaps=h.gaps)
    (note,) = networth.build_view(conn, ref, "all", now=NOW)["notes"]
    assert note.startswith("Alice — the items inside a listed contract: not readable")
    # anything but a 403 still stops the capture
    feeds.items[10] = http_error(502)
    with pytest.raises(httpx.HTTPStatusError):
        networth.gather(conn, ref, membership(c2001=NPC_CORP))
