"""Regression tests for the 2026-12-05 review's remaining findings.

Task A — the net worth capture does not re-pull what the Ledger's sales
pull just fetched: inside esi.raw_capture() the pull files each owner's
OPEN orders listing and contracts listing (ESI's own rows, only when the
fetcher returned the whole listing), networth.gather reuses them and
fetches only what is absent, and POST /esi/refresh keeps one raw dict
across the snapshot step and the sales step.

Task B — a stored net worth quote counts for networth.PRICE_MAX_AGE (7
days) from its fetch, not for good: past it the type moves on to the
structure quote, or to unpriced.

Task C — the Ledger's 1-day view is the last 24 hours, not "since
midnight UTC"; the other views keep their day-aligned bounds."""

from datetime import datetime, timedelta, timezone

import httpx

from magoo import config, esi, ledger, market, networth, store

import test_ledger as tl
import test_networth as tn
from test_ledger import conn  # noqa: F401  (fixture)
from test_networth import update_world  # noqa: F401  (fixture)

A, B, CORP = tl.A, tl.B, tl.PLAYER_CORP
_REAL_CHARACTER_CONTRACTS = esi.fetch_character_contracts

_LISTING_KINDS = (
    "char_orders", "char_contracts", "corp_orders", "corp_contracts",
    "corp_contracts_via",
)


def _listing_calls(calls):
    return [c for c in calls if c[0] in _LISTING_KINDS]


def _filed(raw):
    return {k for k in raw if k[0] in _LISTING_KINDS}


# --- Task A: the Ledger files, the capture reuses ---------------------------


def test_the_sales_pull_files_whole_raw_listings_and_gather_reuses_them(
    conn, ref, monkeypatch  # noqa: F811
):
    tl.add_owner(conn, A)
    tl.add_owner(conn, B)
    tn.Feeds(monkeypatch)  # wallets, assets, jobs: the feeds the Ledger never reads
    char_orders = [
        tl.order(1, remain=3),
        {**tl.order(2, is_buy=True), "escrow": 777.0},  # the ledger drops buys
    ]
    char_contracts = [
        {**tl.contract(10, issuer=A, type="courier", status="outstanding"),
         "collateral": 5e6},
    ]
    corp_orders = [{**tl.order(3, is_buy=True), "escrow": 111.0}]
    corp_contracts = [
        {**tl.contract(11, issuer=A, for_corp=True, type="courier",
                       status="in_progress"), "collateral": 9e6},
    ]
    calls = tl.patch_sales(
        monkeypatch, conn,
        char_orders={A: char_orders}, char_contracts={A: char_contracts},
        # A lacks the corporation roles (None = 403): B answers.
        corp_orders={A: None, B: corp_orders}, corp_history={B: []},
        corp_contracts={A: None, B: corp_contracts},
    )
    with esi.raw_capture() as raw:
        ledger.pull_sales(conn, ref)
    # ESI's own rows, the very objects — not the ledger's normalised ones
    assert raw[("char_orders", A)] is char_orders
    assert raw[("char_contracts", A)] is char_contracts
    assert raw[("corp_orders", CORP)] is corp_orders
    assert raw[("corp_contracts", CORP)] is corp_contracts
    assert raw[("corp_contracts_via", CORP)] == B
    assert ("char_orders", B) in raw and ("char_contracts", B) in raw

    before = len(calls)
    raw.update({("corp_of", A): CORP, ("corp_of", B): CORP})
    h = networth.gather(conn, ref, raw)
    assert _listing_calls(calls[before:]) == []  # not one orders/contracts call
    assert h.gaps == []
    assert h.isk[(("character", A), "buy_escrow")] == 777.0
    assert h.isk[(("corporation", CORP), "buy_escrow")] == 111.0
    assert h.isk[(("character", A), "couriers")] == 5e6
    assert h.isk[(("corporation", CORP), "couriers")] == 9e6
    assert h.items[(("character", A), "sell_orders", tl.HULK)] == 3


def test_an_owner_the_ledger_did_not_read_is_fetched_by_the_capture(
    conn, ref, monkeypatch  # noqa: F811
):
    """Count sales off: the Ledger never asks for that owner's orders, so
    nothing is filed and the capture reads them itself."""
    tl.add_owner(conn, A, count_sales=0)
    tn.Feeds(monkeypatch)
    calls = tl.patch_sales(
        monkeypatch, conn, corp_of={A: tn.NPC_CORP},
        char_orders={A: [{**tl.order(2, is_buy=True), "escrow": 42.0}]},
    )
    with esi.raw_capture() as raw:
        ledger.pull_sales(conn, ref)
    assert ("char_orders", A) not in raw
    assert not [c for c in calls if c[0] == "char_orders"]
    raw[("corp_of", A)] = tn.NPC_CORP
    h = networth.gather(conn, ref, raw)
    assert [c for c in calls if c[0] == "char_orders"] == [("char_orders", A)]
    assert h.isk[(("character", A), "buy_escrow")] == 42.0


def test_a_listing_cut_short_is_not_filed(conn, ref, monkeypatch):  # noqa: F811
    tl.add_owner(conn, A)
    limited = tl.raiser(tl.http_error(429, {"Retry-After": "600"}))
    # a 429 on the listing itself
    tl.patch_sales(monkeypatch, conn, char_orders={A: limited},
                   char_contracts={A: limited})
    with esi.raw_capture() as raw:
        ledger.pull_sales(conn, ref)
    assert _filed(raw) == set()
    assert tl.status_of(conn, "character", A, "orders")["status"] == "skipped"

    # the rate budget spent before the listing was asked for
    monkeypatch.setattr(config, "LEDGER_RATE_BUDGET_FRACTION", 0.0)
    tl.patch_sales(monkeypatch, conn, char_contracts={A: [tl.contract(10)]})
    with esi.raw_capture() as raw:
        ledger.pull_sales(conn, ref)
    assert tl.status_of(conn, "character", A, "contracts")["status"] == "partial"
    assert ("char_contracts", A) not in raw


def test_a_corporation_nobody_may_read_files_nothing_and_stays_a_gap(
    conn, ref, monkeypatch  # noqa: F811
):
    """Every member is refused (None = 403): the Ledger stamps no_role and
    files nothing — an absent key, never an empty listing — so the capture
    asks for itself and records the gap it always did."""
    tl.add_owner(conn, A)
    tn.Feeds(monkeypatch)
    calls = tl.patch_sales(monkeypatch, conn)  # corp fetchers answer None
    with esi.raw_capture() as raw:
        ledger.pull_sales(conn, ref)
    assert tl.status_of(conn, "corporation", CORP, "orders")["status"] == "no_role"
    assert tl.status_of(conn, "corporation", CORP, "contracts")["status"] == "no_role"
    assert not [k for k in raw if k[0].startswith("corp_")]
    before = len(calls)
    raw[("corp_of", A)] = CORP
    h = networth.gather(conn, ref, raw)
    assert [c[0] for c in _listing_calls(calls[before:])] == ["corp_orders", "corp_contracts"]
    assert ("corporation", CORP, "orders") in h.gaps
    assert ("corporation", CORP, "contracts") in h.gaps
    assert not [g for g in h.gaps if g[0] == "character"]  # A's own were reused


def test_a_429_on_a_later_page_files_nothing(conn, ref, monkeypatch):  # noqa: F811
    """The real paged fetcher: page 1 answers, page 2 is rate limited —
    the half listing never reaches the capture."""
    tl.add_owner(conn, A)
    tl.patch_sales(monkeypatch, conn, corp_of={A: tn.NPC_CORP})
    monkeypatch.setattr(esi, "fetch_character_contracts", _REAL_CHARACTER_CONTRACTS)
    monkeypatch.setattr(esi, "access_token", lambda c, cid: "token")
    pages = []

    def fake_request(url, params=None, headers=None, **kwargs):
        assert url.endswith(f"/characters/{A}/contracts/")
        assert kwargs.get("retry_429") is False  # still the ledger's rule
        page = (params or {}).get("page", 1)
        pages.append(page)
        request = httpx.Request("GET", url)
        if page == 1:
            return httpx.Response(
                200, json=[tl.contract(10)], headers={"X-Pages": "2"}, request=request
            )
        return httpx.Response(429, headers={"Retry-After": "600"}, request=request)

    monkeypatch.setattr(esi, "esi_request", fake_request)
    with esi.raw_capture() as raw:
        ledger.pull_sales(conn, ref)
    assert pages == [1, 2]
    assert tl.status_of(conn, "character", A, "contracts")["status"] == "skipped"
    assert ("char_contracts", A) not in raw
    assert ("char_orders", A) in raw  # the orders listing was whole


def test_filing_outside_a_capture_is_a_no_op(conn, ref, monkeypatch):  # noqa: F811
    tl.add_owner(conn, A)
    tl.patch_sales(monkeypatch, conn, char_orders={A: [tl.order(1)]})
    ledger.pull_sales(conn, ref)  # no raw_capture: nothing to file into
    assert esi._RAW.get() is None
    assert tl.status_of(conn, "character", A, "orders")["status"] == "ok"


def test_a_429_in_the_captures_own_fetch_is_still_a_failure_not_a_gap(
    conn, ref, monkeypatch  # noqa: F811
):
    """Decision log: only a 403 is a gap. With nothing filed the capture
    fetches, and a 429 there still stops it."""
    tl.add_owner(conn, A)
    feeds = tn.Feeds(monkeypatch)
    feeds.char["orders"][A] = tn.http_error(429)
    try:
        networth.gather(conn, ref, {("corp_of", A): tn.NPC_CORP})
    except httpx.HTTPStatusError as exc:
        assert exc.response.status_code == 429
    else:
        raise AssertionError("a 429 was swallowed")


def test_filed_corp_contract_items_are_read_by_the_member_that_listed_them(
    conn, ref, monkeypatch  # noqa: F811
):
    """The first pool member may lack the role: the login the Ledger's
    listing came from is the one asked for a listed contract's items."""
    tl.add_owner(conn, A)
    tl.add_owner(conn, B)
    feeds = tn.Feeds(monkeypatch)
    trit = ref.type_id("Tritanium")
    feeds.items[20] = [{"type_id": trit, "quantity": 7, "is_included": True}]
    raw = {
        ("corp_of", A): CORP, ("corp_of", B): CORP,
        ("corp_contracts", CORP): [
            tn.contract(20, "item_exchange", "outstanding", for_corp=True)
        ],
        ("corp_contracts_via", CORP): B,
    }
    h = networth.gather(conn, ref, raw)
    assert not feeds.fetched("corp_contracts")
    assert feeds.fetched("corp_items") == [("corp_items", 20, B)]
    assert h.items[(("corporation", CORP), "contracts", trit)] == 7


# --- Task A: POST /esi/refresh keeps one raw dict across both steps ---------


def _filing_pull(escrow, then_raise=None):
    def pull_sales(conn, ref):
        esi._remember("char_orders", tn.A, [tn.order(1, 34, 0, buy=True, escrow=escrow)])
        esi._remember("char_contracts", tn.A, [])
        esi._remember("corp_orders", tn.CORP, [])
        esi._remember("corp_contracts", tn.CORP, [])
        if then_raise is not None:
            raise then_raise
        return ledger.PullSummary()
    return pull_sales


def test_the_update_hands_the_sales_pulls_listings_to_the_capture(
    update_world, monkeypatch  # noqa: F811
):
    client, feeds, _ids, c, _quotes = update_world
    monkeypatch.setattr(ledger, "pull_sales", _filing_pull(777.0))
    html = client.post("/esi/refresh", follow_redirects=True).get_data(as_text=True)
    assert "net worth recorded" in html
    for feed in ("char_orders", "char_contracts", "corp_orders", "corp_contracts"):
        assert feeds.fetched(feed) == [], feed
    escrow = c.execute(
        "SELECT isk FROM net_worth_value WHERE owner_kind = 'character' "
        "AND component = 'buy_escrow'"
    ).fetchone()
    assert escrow is not None and escrow["isk"] == 777.0
    assert esi._RAW.get() is None  # the block closed with the sales step


def test_a_failed_sales_step_keeps_its_message_and_what_it_had_filed(
    update_world, monkeypatch  # noqa: F811
):
    client, feeds, _ids, c, _quotes = update_world
    monkeypatch.setattr(ledger, "pull_sales", _filing_pull(55.0, ValueError("boom")))
    html = client.post("/esi/refresh", follow_redirects=True).get_data(as_text=True)
    assert "sales pull failed (boom) — the stored ledger is unchanged" in html
    assert "net worth recorded" in html
    assert feeds.fetched("char_orders") == []
    assert c.execute(
        "SELECT isk FROM net_worth_value WHERE component = 'buy_escrow'"
    ).fetchone()["isk"] == 55.0


# --- Task B: a stored quote counts for PRICE_MAX_AGE, not for good ----------

_B_NOW = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)


def _quote(conn, type_id, region, source, price, age):  # noqa: F811
    conn.execute(
        "INSERT OR REPLACE INTO market_price "
        "(type_id, region_id, source, price, fetched_at, hub) VALUES (?, ?, ?, ?, ?, 1)",
        (type_id, region, source, price, (_B_NOW - age).isoformat()),
    )


def _no_pulls(monkeypatch, jita=None, structure=None):
    monkeypatch.setattr(networth, "fetch_jita_sells", lambda t: dict(jita or {}))
    monkeypatch.setattr(
        networth, "fetch_structure_sells", lambda conn, s, t: dict(structure or {})
    )


def test_a_jita_quote_older_than_seven_days_gives_way_to_the_structure(
    conn, monkeypatch  # noqa: F811
):
    assert networth.PRICE_MAX_AGE == timedelta(days=7)
    settings = store.get_settings(conn)
    forge, structure = config.THE_FORGE_REGION_ID, settings.structure_market()
    old = timedelta(days=7, seconds=1)
    # 1: an absurd Jita listing from 8 days ago; the structure sells it today
    _quote(conn, 1, forge, networth.JITA_SOURCE, 9e15, timedelta(days=8))
    # 2: stale at Jita, and only a 3-day-old structure quote of our own
    _quote(conn, 2, forge, networth.JITA_SOURCE, 9e15, old)
    _quote(conn, 2, structure, networth.STRUCTURE_SOURCE, 200.0, timedelta(days=3))
    # 3: stale on both, quoted by nobody now
    _quote(conn, 3, forge, networth.JITA_SOURCE, 9e15, old)
    _quote(conn, 3, structure, networth.STRUCTURE_SOURCE, 300.0, old)
    # 4: a 3-day-old Jita quote still counts — and still beats the structure
    _quote(conn, 4, forge, networth.JITA_SOURCE, 40.0, timedelta(days=3))
    # 5: exactly at the bound
    _quote(conn, 5, forge, networth.JITA_SOURCE, 50.0, timedelta(days=7))
    # 6: stale at Jita; the PLAN's structure row is stale too
    _quote(conn, 6, forge, networth.JITA_SOURCE, 9e15, old)
    _quote(conn, 6, structure, market.STRUCTURE_SOURCE, 600.0, old)
    asked = []
    monkeypatch.setattr(networth, "fetch_jita_sells", lambda t: {})
    monkeypatch.setattr(
        networth, "fetch_structure_sells",
        lambda conn, s, t: (asked.append(set(t)), {1: 100.0, 4: 1.0})[1],
    )
    prices = networth.price_holdings(conn, settings, {1, 2, 3, 4, 5, 6}, now=_B_NOW)
    assert prices == {
        1: (100.0, "structure"), 2: (200.0, "structure"),
        4: (40.0, "jita"), 5: (50.0, "jita"),
    }
    # the stale-Jita types reached the structure lookup at all
    assert asked == [{1, 2, 3, 6}]


def test_a_type_with_no_quote_young_enough_is_unpriced_valued_zero_and_counted(
    conn, monkeypatch  # noqa: F811
):
    settings = store.get_settings(conn)
    forge = config.THE_FORGE_REGION_ID
    _quote(conn, 34, forge, networth.JITA_SOURCE, 9e15, timedelta(days=30))
    _quote(conn, 35, forge, networth.JITA_SOURCE, 7.0, timedelta(days=3))
    _no_pulls(monkeypatch)
    prices = networth.price_holdings(conn, settings, {34, 35}, now=_B_NOW)
    assert prices == {35: (7.0, "jita")}
    owner = ("character", A)
    holdings = networth.Holdings(owners=[owner])
    holdings.items[(owner, "assets", 34)] = 1000
    holdings.items[(owner, "assets", 35)] = 10
    result = networth.save_snapshot(conn, holdings, prices)
    assert (result.total, result.unpriced_types) == (70.0, 1)
    row = conn.execute(
        "SELECT quantity, price, price_source FROM net_worth_holding WHERE type_id = 34"
    ).fetchone()
    assert tuple(row) == (1000, None, None)  # listed, without a price


def test_the_age_runs_from_the_fetch_not_from_the_last_capture(conn, monkeypatch):  # noqa: F811
    """Reading a kept quote must not renew it, and a plan structure row
    copied into the net worth store keeps the plan's fetch time — else a
    capture every few days would keep a dead price alive for good."""
    settings = store.get_settings(conn)
    forge, structure = config.THE_FORGE_REGION_ID, settings.structure_market()
    _no_pulls(monkeypatch, jita={1: 10.0})
    assert networth.price_holdings(conn, settings, {1, 2}, now=_B_NOW) == {1: (10.0, "jita")}
    _quote(conn, 2, structure, market.STRUCTURE_SOURCE, 20.0, timedelta(days=-1))  # plan row, fetched day 1
    _no_pulls(monkeypatch)
    for day in (1, 4, 6, 7):  # captures in between do not move the clock
        at = _B_NOW + timedelta(days=day)
        assert networth.price_holdings(conn, settings, {1, 2}, now=at) == {
            1: (10.0, "jita"), 2: (20.0, "structure")}, day
    # the plan's cache is replaced without 2; our copy still carries day 1
    conn.execute("DELETE FROM market_price WHERE source = ?", (market.STRUCTURE_SOURCE,))
    at = _B_NOW + timedelta(days=7, hours=1)   # 1 is past its week, 2 is not
    assert networth.price_holdings(conn, settings, {1, 2}, now=at) == {2: (20.0, "structure")}
    at = _B_NOW + timedelta(days=8, hours=1)
    assert networth.price_holdings(conn, settings, {1, 2}, now=at) == {}
    # a fresh pull prices it again, stamped with that capture's clock
    _no_pulls(monkeypatch, jita={1: 12.0})
    assert networth.price_holdings(conn, settings, {1}, now=at) == {1: (12.0, "jita")}
    stamp = conn.execute(
        "SELECT fetched_at FROM market_price WHERE type_id = 1 AND source = ?",
        (networth.JITA_SOURCE,),
    ).fetchone()[0]
    assert datetime.fromisoformat(stamp) == at


def test_the_net_worth_page_states_the_seven_day_bound():
    import pathlib

    text = " ".join(
        (pathlib.Path(networth.__file__).parent / "templates" / "networth.html")
        .read_text(encoding="utf-8").split()
    )
    assert "A quote is kept for 7 days after it was fetched" in text
    assert "A quote is kept once seen" not in text


# --- Task C: the Ledger's 1-day view is the last 24 hours -------------------

_C_NOW = datetime(2026, 9, 7, 1, 0, tzinfo=timezone.utc)   # 01:00 UTC


def _ledger_world(conn, monkeypatch):  # noqa: F811
    tl.add_owner(conn, A)
    pid = tl.add_pipeline(conn)
    tl.fake_basis(monkeypatch, {pid: 200e6})
    tl.seed_tx(conn, 1, date="2026-09-07T00:30:00Z")   # today, half an hour ago
    tl.seed_tx(conn, 2, date="2026-09-06T20:00:00Z")   # yesterday evening, 5 h ago
    tl.seed_tx(conn, 3, date="2026-09-06T01:00:00Z")   # exactly 24 h ago: inside
    tl.seed_tx(conn, 4, date="2026-09-06T00:59:59Z")   # a second more: outside
    tl.seed_tx(conn, 5, date="2026-09-05T23:00:00Z")   # 26 h ago


def test_the_one_day_view_is_the_last_24_hours_not_since_midnight(
    conn, ref, monkeypatch  # noqa: F811
):
    _ledger_world(conn, monkeypatch)
    v = tl.view(conn, ref, "1", now=_C_NOW)
    win = v["window"]
    assert {s.ref_id for s in v["sales"]} == {1, 2, 3}
    assert v["totals"].units == 3
    assert (win.key, win.days, win.rolling, win.label) == ("1", 1, True, "last 24 hours")
    assert win.since_ts == "2026-09-06T01:00:00Z"
    assert (win.since.isoformat(), win.until.isoformat()) == ("2026-09-06", "2026-09-07")
    # the charts: the two UTC dates the 24 hours touch, and the caption says so
    units = v["charts"][1]
    assert units.buckets == 2
    (stack,) = [s for s in units.series if s.kind == "stack" and s.name == "market"]
    assert [b.label[:10] for b in stack.bars] == ["2026-09-06", "2026-09-07"]
    for chart in v["charts"]:
        assert "the last 24 hours, one bar per UTC date they touch" in chart.caption
        assert "daily buckets" not in chart.caption
    # two sales on yesterday's date, one on today's: nothing dropped or moved
    assert abs(stack.bars[0].h - 2 * stack.bars[1].h) < 1e-6 and stack.bars[1].h > 0
    assert v["totals"].revenue == 3 * 300e6


def test_the_other_views_keep_their_day_aligned_bounds(conn, ref, monkeypatch):  # noqa: F811
    _ledger_world(conn, monkeypatch)
    for key, since, buckets in (
        ("7", "2026-09-01", 7), ("30", "2026-08-09", 30),
        ("90", "2026-06-10", 13), ("365", "2025-09-08", 13),
    ):
        v = tl.view(conn, ref, key, now=_C_NOW)
        win = v["window"]
        assert not win.rolling
        assert win.since.isoformat() == since and win.since_ts == since + "T00:00:00Z"
        assert v["charts"][0].buckets == buckets
        assert "the last 24 hours" not in v["charts"][0].caption
        assert {s.ref_id for s in v["sales"]} == {1, 2, 3, 4, 5}
    everything = tl.view(conn, ref, "all", now=_C_NOW)["window"]
    assert (everything.since, everything.since_ts, everything.rolling) == (None, None, False)
    assert [ledger.window_bounds(k, _C_NOW).label for k in ("7", "30", "90", "365", "all")] == [
        "last 7 days", "last 30 days", "last 90 days", "last year", "all time"]


def _seed_closed_order(conn, order_id, seen_at):  # noqa: F811
    conn.execute(
        "INSERT INTO sale_order (order_id, owner_kind, owner_id, source_feed, type_id, "
        "price, volume_total, volume_remain, location_id, duration, issued, state, "
        "first_seen_at, last_seen_at, history_seen_at) "
        "VALUES (?, 'character', ?, 'character', ?, 310e6, 5, 0, ?, 90, ?, 'expired', ?, ?, ?)",
        (order_id, A, tl.HULK, tl.STATION, "2026-08-01T00:00:00Z", seen_at, seen_at, seen_at),
    )
    conn.commit()


def test_the_one_day_bound_filters_every_windowed_read(conn, ref, monkeypatch):  # noqa: F811
    """Order history, the feed-overlap tripwire and the alchemy releases
    read the same since_ts as the sales: at 01:00 UTC a row from 20:00
    yesterday is inside each of them (day-aligned, all three began at
    midnight and dropped it) and one from 26 hours ago is outside."""
    tl.add_owner(conn, A)
    tl.add_pipeline(conn)
    tl.fake_basis(monkeypatch, {})
    inside, outside = "2026-09-06T20:00:00Z", "2026-09-05T23:00:00Z"
    # order history
    _seed_closed_order(conn, 71, inside)
    _seed_closed_order(conn, 72, outside)
    # the tripwire: one sale under two ids on two feeds, once inside, once outside
    for tid, date in ((81, inside), (83, outside)):
        pair = dict(date=date, owner=("corporation", CORP))
        tl.seed_tx(conn, tid, feed="character", **pair)
        tl.seed_tx(conn, tid + 1, feed="corporation", **pair)
    # alchemy releases
    conn.execute("INSERT INTO index_run (run_number) VALUES (1)")
    run_id = conn.execute("SELECT index_run_id FROM index_run").fetchone()[0]
    conn.execute(
        "INSERT INTO alchemy_hold (index_run_id, composite_type_id, planned_qty, "
        "route_unit_cost) VALUES (?, 16670, 100, 50.0)", (run_id,),
    )
    store.add_alchemy_release(conn, run_id, 16670, 4, "manual", released_at=inside)
    store.add_alchemy_release(conn, run_id, 16670, 6, "manual", released_at=outside)
    conn.commit()

    v = tl.view(conn, ref, "1", now=_C_NOW)
    win = v["window"]
    assert win.since_ts == "2026-09-06T01:00:00Z"
    assert [h.order_id for h in v["history"]] == [71]
    assert ledger.feed_overlap_suspects(conn, ledger.finals(conn), win) == 1
    assert [x["qty"] for x in store.alchemy_releases(conn, win.since_ts)] == [4]
    week = tl.view(conn, ref, "7", now=_C_NOW)
    assert [h.order_id for h in week["history"]] == [71, 72]
    assert ledger.feed_overlap_suspects(conn, ledger.finals(conn), week["window"]) == 2
    assert [x["qty"] for x in store.alchemy_releases(conn, week["window"].since_ts)] == [4, 6]


def test_the_one_day_bound_at_midnight_on_other_clocks_and_under_a_pinned_pull_clock(
    conn, monkeypatch  # noqa: F811
):
    win = ledger.window_bounds("1", _C_NOW)
    assert win.since_ts == "2026-09-06T01:00:00Z"
    # at midnight exactly the span still starts on yesterday's date
    midnight = ledger.window_bounds("1", datetime(2026, 9, 7, 0, 0, tzinfo=timezone.utc))
    assert (midnight.since.isoformat(), midnight.since_ts) == ("2026-09-06", "2026-09-06T00:00:00Z")
    # a non-UTC clock is the same instant
    local = _C_NOW.astimezone(timezone(timedelta(hours=-5)))
    assert ledger.window_bounds("1", local) == win
    assert ledger.window_bounds("7", local) == ledger.window_bounds("7", _C_NOW)
    # The bound is a function of the ``now`` given: the pull tests replace
    # ledger._now_iso (the pull's clock) with one fixed instant, and a
    # bound formatted through it was that instant whatever ``now`` said.
    tl.patch_sales(monkeypatch, conn, now="2020-01-01T00:00:00Z")
    assert ledger.window_bounds("1", _C_NOW) == win


def test_the_ledger_page_says_rolling_for_one_day_and_today_included_otherwise(
    seeded_client,
):
    one = seeded_client.get("/ledger?window=1").get_data(as_text=True)
    week = seeded_client.get("/ledger?window=7").get_data(as_text=True)
    if "last 7 days" not in week:   # the page has no view without a pool/SDE
        import pytest
        pytest.skip("the seeded app renders no ledger view")
    assert "last 24 hours (rolling, to now)" in one and "today included" not in one
    assert "last 7 days (UTC, today included)" in week
