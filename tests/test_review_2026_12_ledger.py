"""Regression tests for the 2026-12-05 review's Ledger findings: an open
sell order past its own expiry is not a listing (and an ok pull closes
it), a thin stacked chart segment keeps a drawable height, a 429 on an
orders call stops the remaining owners of that kind, a rate budget spent
by a failed corp candidate is that family's partial and never the pull's
failure, and the all-off note is decided from the toggles and says what
is still read."""

from datetime import datetime, timezone

from magoo import charts, config, ledger

from test_ledger import (  # noqa: F401  (conn is a fixture)
    A, B, HULK, NOW, NOW_DT, PLAYER_CORP, STATION,
    add_owner, add_pipeline, conn, fake_basis, http_error, order, patch_sales,
    pull_rows, raiser, status_of, tx, view,
)

LATER = "2026-12-20T12:00:00Z"
LATER_DT = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)


# --- an open order past its expiry ------------------------------------------


def seed_open_order(conn, oid, issued, duration, missing_since=None, remain=5):
    conn.execute(
        "INSERT INTO sale_order (order_id, owner_kind, owner_id, source_feed, type_id, "
        "price, volume_total, volume_remain, location_id, duration, issued, state, "
        "first_seen_at, last_seen_at, missing_since) VALUES (?, 'character', ?, "
        "'character', ?, 310e6, 5, ?, ?, ?, ?, 'open', ?, ?, ?)",
        (oid, A, HULK, remain, STATION, duration, issued, NOW, NOW, missing_since),
    )
    conn.commit()


def test_order_lapsed_rule():
    lapsed = ledger._order_lapsed
    assert lapsed("2026-05-01T00:00:00Z", 30, NOW_DT)
    assert not lapsed("2026-09-01T00:00:00Z", 90, NOW_DT)
    # The fetch stores 0 for a missing duration: that proves nothing.
    assert not lapsed("2026-05-01T00:00:00Z", 0, NOW_DT)
    assert not lapsed("2026-05-01T00:00:00Z", None, NOW_DT)
    assert not lapsed("not a date", 30, NOW_DT)
    # Exactly at the expiry instant the order still counts.
    assert not lapsed("2026-08-08T12:00:00Z", 30, NOW_DT)


def test_readers_skip_an_open_row_past_its_expiry(conn, ref, monkeypatch):
    """No missing_since needed: an owner whose orders feed never answers ok
    again is never stamped, and its past-expiry row is just as impossible."""
    add_owner(conn, A)
    add_pipeline(conn)
    fake_basis(monkeypatch, {})
    seed_open_order(conn, 1, "2026-05-01T00:00:00Z", 30)   # expired 2026-05-31
    seed_open_order(conn, 2, "2026-09-01T00:00:00Z", 90)   # live
    seed_open_order(conn, 3, "2026-05-01T00:00:00Z", 0)    # duration unknown: kept
    v = view(conn, ref)
    assert {o.order_id for o in v["open_orders"]} == {2, 3}
    assert (v["unrealized"].orders, v["unrealized"].units) == (2, 10)
    assert v["unrealized"].value == 2 * 5 * 310e6
    lots = ledger.listed_lots(conn, [HULK], NOW_DT)
    assert sorted(lots[HULK]) == [("2026-05-01T00:00:00Z", 5), ("2026-09-01T00:00:00Z", 5)]
    assert ledger.listed_lots(conn, [HULK], LATER_DT)[HULK] == [("2026-05-01T00:00:00Z", 5)]


def test_ok_pull_closes_an_unconfirmed_order_past_its_expiry(conn, ref, monkeypatch):
    add_owner(conn, A)
    patch_sales(monkeypatch, conn, char_orders={A: [
        order(1, issued="2026-05-01T00:00:00Z", duration=30),
        order(2, issued="2026-09-01T00:00:00Z", duration=90),
        order(3, issued="2026-05-01T00:00:00Z", duration=0),
    ]})
    ledger.pull_sales(conn, ref)
    # Both feeds answer ok and list none of them: the close has aged out of
    # ESI's 90-day history.
    patch_sales(monkeypatch, conn, char_orders={A: []}, char_history={A: []})
    ledger.pull_sales(conn, ref)
    rows = {r["order_id"]: r for r in conn.execute("SELECT * FROM sale_order")}
    assert rows[1]["state"] == "expired"
    assert rows[1]["history_seen_at"] == "2026-05-31T00:00:00Z"
    assert rows[1]["volume_remain"] == 5          # filled or lapsed is unknowable
    # Inside its duration it is only unconfirmed (cache skew), as before.
    assert (rows[2]["state"], rows[2]["missing_since"]) == ("open", NOW)
    assert (rows[3]["state"], rows[3]["missing_since"]) == ("open", NOW)
    # A failed feed closes nothing.
    conn.execute("UPDATE sale_order SET state = 'open', history_seen_at = NULL WHERE order_id = 1")
    conn.commit()
    patch_sales(monkeypatch, conn, char_orders={A: raiser(http_error(400))})
    ledger.pull_sales(conn, ref)
    assert conn.execute("SELECT state FROM sale_order WHERE order_id = 1").fetchone()[0] == "open"


def test_history_feed_still_corrects_a_row_the_pull_closed(conn, ref, monkeypatch):
    add_owner(conn, A)
    old = dict(issued="2026-05-01T00:00:00Z", duration=30)
    patch_sales(monkeypatch, conn, char_orders={A: [order(1, **old)]})
    ledger.pull_sales(conn, ref)
    patch_sales(monkeypatch, conn, char_orders={A: []}, char_history={A: []})
    ledger.pull_sales(conn, ref)
    patch_sales(monkeypatch, conn, char_orders={A: []},
                char_history={A: [order(1, remain=0, state="expired", **old)]})
    ledger.pull_sales(conn, ref)
    row = conn.execute("SELECT * FROM sale_order WHERE order_id = 1").fetchone()
    assert (row["state"], row["volume_remain"], row["missing_since"]) == ("expired", 0, None)


def test_unconfirmed_badge_does_not_promise_the_hour(conn, ref, monkeypatch):
    add_owner(conn, A)
    add_pipeline(conn)
    fake_basis(monkeypatch, {})
    seed_open_order(conn, 1, "2026-09-01T00:00:00Z", 90, missing_since=NOW)
    badge = [b for b in view(conn, ref)["open_orders"][0].badges if b[0] == "unconfirmed"][0]
    assert "within the hour" not in badge[2] and "expiry" in badge[2]


# --- charts: a thin stacked segment ------------------------------------------


def test_thin_stack_segment_keeps_a_positive_height():
    chart = charts.build_chart(
        "u", ["a", "b"],
        [("market", "accent", "stack", [1, 0]), ("contract", "dim", "stack", [500, 0])],
        fmt=str,
    )
    market, contract = chart.series
    assert market.bars[0].h > 0
    assert all(b.h >= 0 for s in chart.series for b in s.bars)
    # the stack's top edge stays exact and the segments do not overlap
    top = contract.bars[0]
    assert top.y + top.h <= market.bars[0].y + 1e-9
    # a segment taller than the gap still gives the whole gap away
    tall = charts.build_chart(
        "u", ["a"],
        [("market", "accent", "stack", [250]), ("contract", "dim", "stack", [250])],
        fmt=str,
    )
    low, high = tall.series[0].bars[0], tall.series[1].bars[0]
    assert round(low.y - (high.y + high.h), 1) == charts.GAP
    # a zero segment under a non-zero one took the full gap too (h = -1.0)
    none = charts.build_chart(
        "u", ["a"],
        [("market", "accent", "stack", [0]), ("contract", "dim", "stack", [500])],
        fmt=str,
    )
    assert none.series[0].bars[0].h == 0 and none.series[1].bars[0].h > 0


# --- a 429 on an orders call --------------------------------------------------


def test_429_on_orders_stops_the_remaining_owners_of_that_kind(conn, ref, monkeypatch):
    add_owner(conn, A)
    add_owner(conn, B)
    limited = raiser(http_error(429, {"Retry-After": "600"}))
    calls = patch_sales(monkeypatch, conn, char_orders={A: limited, B: limited},
                        char_tx={A: [tx(1)], B: [tx(2)]})
    ledger.pull_sales(conn, ref)
    for cid in (A, B):
        row = status_of(conn, "character", cid, "orders")
        assert row["status"] == "skipped" and "retry after 10 min" in row["message"]
    # Only the first owner called; the second was stamped without a call.
    assert len([c for c in calls if c[0] == "char_orders"]) == 1
    # The stop is the orders routes' alone: the wallets still pull.
    assert status_of(conn, "character", A, "transactions")["status"] == "ok"
    assert status_of(conn, "character", B, "transactions")["status"] == "ok"


# --- the rate budget spent by a candidate that then fails ---------------------


def test_budget_hit_on_second_contracts_candidate_is_partial_not_a_raise(conn, ref, monkeypatch):
    add_owner(conn, A)
    add_owner(conn, B)
    monkeypatch.setattr(config, "LEDGER_RATE_BUDGET_FRACTION", 1 / 600 + 1e-6)  # corp-contract: 1 call
    assert ledger._group_budget("corporation", "contracts")[1] == 1
    # A has no role (None = 403) after spending the only token; B is refused.
    calls = patch_sales(monkeypatch, conn, corp_contracts={A: None, B: []})
    ledger.pull_sales(conn, ref)                      # must not raise
    row = status_of(conn, "corporation", PLAYER_CORP, "contracts")
    assert row["status"] == "partial" and "budget" in row["message"]
    assert [c for c in calls if c[0] == "corp_contracts"] == [("corp_contracts", A)]
    # Owners after the corporation were still read.
    assert status_of(conn, "character", A, "orders")["status"] == "ok"
    assert status_of(conn, "character", B, "orders")["status"] == "ok"


def test_budget_hit_before_any_wallet_page_is_not_ok(conn, ref, monkeypatch):
    add_owner(conn, A)
    add_owner(conn, B)
    monkeypatch.setattr(config, "LEDGER_RATE_BUDGET_FRACTION", 1 / 300 + 1e-6)  # corp-wallet: 1 call
    assert ledger._group_budget("corporation", "transactions")[1] == 1
    corp_tx = {(A, 1): None}
    corp_tx.update({(B, d): [tx(100 + d)] for d in range(1, 8)})
    calls = patch_sales(monkeypatch, conn, corp_tx=corp_tx)
    ledger.pull_sales(conn, ref)
    assert [c for c in calls if c[0] == "corp_tx"] == [("corp_tx", A, 1, None)]
    rows = {r["division"]: r for r in pull_rows(conn, "transactions", PLAYER_CORP)}
    assert rows[1]["status"] == "partial" and "budget" in rows[1]["message"]
    assert rows[1]["rows"] == 0
    assert (rows[1]["oldest_id"], rows[1]["newest_id"], rows[1]["backfilled"]) == (None, None, 0)
    # With the budget back, the division reads from the top as a first pull.
    monkeypatch.setattr(config, "LEDGER_RATE_BUDGET_FRACTION", 0.4)
    patch_sales(monkeypatch, conn, corp_tx=corp_tx)
    ledger.pull_sales(conn, ref)
    row = status_of(conn, "corporation", PLAYER_CORP, "transactions", 1)
    assert (row["status"], row["newest_id"], row["backfilled"]) == ("ok", 101, 1)


# --- the all-off note ----------------------------------------------------------


def test_all_off_note_is_decided_from_the_toggles_and_says_what_is_read(conn, ref, monkeypatch):
    add_owner(conn, A, count_sales=0)                 # Count buys stays on
    calls = patch_sales(monkeypatch, conn, char_tx={A: [tx(1)]})
    ledger.pull_sales(conn, ref)
    assert ("char_tx", A, None) in calls              # the wallet IS read
    add_pipeline(conn)
    fake_basis(monkeypatch, {})
    notes = view(conn, ref)["notes"]
    off = [n for n in notes if "Count sales is off for every character and corporation" in n]
    assert len(off) == 1
    assert "nothing is read" not in off[0] and "Count buys" in off[0]
    # A character added with Count sales on, not pulled yet: it is not off.
    add_owner(conn, B)
    notes = view(conn, ref)["notes"]
    assert not [n for n in notes if "Count sales is off for every" in n]
    assert any("has been read yet" in n and "next ESI update" in n for n in notes)
    # Once it has been pulled neither note shows.
    patch_sales(monkeypatch, conn)
    ledger.pull_sales(conn, ref)
    notes = view(conn, ref)["notes"]
    assert not [n for n in notes if "Count sales is off" in n or "has been read yet" in n]
