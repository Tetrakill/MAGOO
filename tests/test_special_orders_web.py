"""The Special Orders tab and what the other pages show of an order
(user rulings 2026-12-17).

conftest.seeded_client: a populated app — the real SDE attached read-only,
a seeded price cache and ESI snapshot, one Hulk x 8 pipeline, ample slots.
Orders are added through the routes, exactly as the page's forms post them.
"""

import html as html_mod
import json
import re
import sqlite3
from datetime import datetime, timezone

import pytest

from conftest import FairValuePrices
from magoo import config, engine, store


# The warning badge, not the words in the page's help text.
TIGHT = ">tight date</span>"


def _state():
    c = sqlite3.connect(config.DB_PATH)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys = ON")
    return c


def _text(resp) -> str:
    assert resp.status_code == 200, resp.status_code
    return html_mod.unescape(resp.get_data(as_text=True))


def _seed_prices(ref) -> None:
    """A cached quote for every type planning may price now — an order
    adds its chain to that set, as a price refresh would then pull it."""
    c = _state()
    prices = FairValuePrices(ref)
    settings_ = store.get_settings(c)
    now = datetime.now(timezone.utc).isoformat()
    c.executemany(
        "INSERT OR REPLACE INTO market_price "
        "(type_id, region_id, source, price, fetched_at, hub) VALUES (?, ?, ?, ?, ?, 1)",
        [
            (t, settings_.price_region_id, settings_.price_source, prices.get(t), now)
            for t in engine.demand_type_ids(c, ref)
        ],
    )
    c.commit()
    c.close()


def _open(client, name="Bob", target=1, nickname="") -> int:
    """Post the New order form — name, nickname, target index; the new
    order's id. An order is opened first and has no hulls yet."""
    resp = client.post(
        "/orders", data={"name": name, "nickname": nickname, "target": str(target)}
    )
    assert resp.status_code == 302, resp.status_code
    c = _state()
    order_id = c.execute("SELECT MAX(order_id) FROM special_order").fetchone()[0]
    c.close()
    return order_id


def _add(client, ref, hull, qty, name="Bob", target=1, nickname="", order_id=None,
         **extra) -> int:
    """Open an order (unless `order_id` names one) and add a hull to it,
    as the page's two forms do; the new line's id. The chain is priced
    first (as after a price refresh), then the schedule worked out again
    through Recalculate so it saw the prices."""
    if order_id is None:
        order_id = _open(client, name, target, nickname)
    resp = client.post(
        f"/orders/{order_id}/lines",
        data={"hull": hull, "quantity": str(qty), **extra},
    )
    assert resp.status_code == 302, resp.status_code
    _seed_prices(ref)
    assert client.post("/orders/recalculate").status_code == 302
    c = _state()
    line_id = c.execute("SELECT MAX(line_id) FROM special_order_line").fetchone()[0]
    c.close()
    return line_id


def _retarget(client, order_id, target, name="Bob") -> None:
    """Save the order's own form with a new target index."""
    resp = client.post(f"/orders/{order_id}", data={"name": name, "target": str(target)})
    assert resp.status_code == 302, resp.status_code


def _add_at_earliest(client, ref, hull, qty, name="Bob") -> int:
    """An order whose target index is the earliest its hull can make with
    nothing bought for the date: added, then moved to the index the page
    shows as its earliest."""
    line_id = _add(client, ref, hull, qty, name=name, target=1)
    line = _line(line_id)
    _retarget(client, line["order_id"], line["earliest_run_number"], name)
    return line_id


def _line(line_id):
    c = _state()
    row = store.special_order_line(c, line_id)
    c.close()
    return row


def _plan(client, mode=None) -> int:
    resp = client.post("/run", data={"mode": mode} if mode else {})
    assert resp.status_code == 302, resp.status_code
    return int(resp.headers["Location"].rstrip("/").rsplit("/", 1)[-1])


# --- the tab ------------------------------------------------------------------


def test_the_tab_renders_with_no_orders(seeded_client):
    page = _text(seeded_client.get("/orders"))
    assert "No special orders yet" in page
    assert "Forward commitments" not in page


def test_the_nav_carries_the_tab(seeded_client):
    page = _text(seeded_client.get("/"))
    assert 'href="/orders"' in page and "Special Orders" in page


def test_the_ten_tab_bar_sheds_the_sde_build_before_it_wraps(seeded_client):
    """Measured 2026-12-18 on a copy of production: with a corp wallet
    chip and a stale mark the ten-tab bar needed 1,396px and the app's
    default window lays out 1,349, so "Settings" fell to a second row
    inside the fixed 44px bar. Below the width the full bar is sure to
    fit, the SDE build (the Dashboard shows it too) and the tagline give
    way. A browser measures the widths; this pins the mechanism — the
    chip carries the class the rule names, inside the same breakpoint."""
    page = _text(seeded_client.get("/"))
    assert '<span class="sde" title="SDE build">' in page
    rule = re.search(r"@media \(max-width: (\d+)px\) \{([^@]*?nav \.status \.sde[^@]*?)\n\}", page)
    assert rule, "the breakpoint that hides the SDE chip is gone"
    assert int(rule.group(1)) >= 1540
    assert "nav .status .sde { display: none; }" in rule.group(2)
    assert "nav .brand .wordmark small { display: none; }" in rule.group(2)


def test_an_order_is_opened_with_a_name_a_nickname_and_a_target(seeded_client, ref):
    """User ruling 2026-12-17: opening an order takes its name, a
    nickname and the target index — nothing else. It has no hulls yet,
    commits nothing, and offers the form to add them."""
    resp = seeded_client.post(
        "/orders",
        data={"name": "Doctrine restock for Bob", "nickname": "DRB", "target": "4"},
        follow_redirects=True,
    )
    page = _text(resp)
    assert "order added — now add its hulls" in page
    c = _state()
    (order,) = store.special_orders(c)
    assert (order["name"], order["nickname"], order["target_run_number"], order["status"]) == (
        "Doctrine restock for Bob", "DRB", 4, "open",
    )
    assert store.special_order_lines(c) == []
    assert store.order_commitments(c) == []
    c.close()
    assert "Doctrine restock for Bob" in page and "order: DRB" in page
    assert "target index <b>4</b>" in page
    assert "No hulls yet" in page and "Add a hull" in page
    assert "Forward commitments" not in page
    # The form that opens an order asks for neither a hull nor a quantity.
    form = re.search(r'<form method="post" action="/orders" class="orderform">.*?</form>', page, re.S).group(0)
    assert [name for name in re.findall(r'<input name="(\w+)"', form)] == ["name", "nickname", "target"]


def test_hulls_are_added_to_the_order_and_share_its_target(seeded_client, ref):
    """The hulls come after: each is a ship and a quantity, and every one
    takes the order's target index."""
    order_id = _open(seeded_client, name="Fleet", target=3)
    first = _add(seeded_client, ref, "Covetor", 2, order_id=order_id)
    second = _add(seeded_client, ref, "Zealot", 4, order_id=order_id)
    c = _state()
    lines = store.special_order_lines(c, order_id)
    c.close()
    assert [(l["line_id"], l["quantity"], l["target_run_number"]) for l in lines] == [
        (first, 2, 3), (second, 4, 3),
    ]
    page = _text(seeded_client.get("/orders"))
    assert "2 hull lines" in page and "Forward commitments" in page
    # No line carries a target of its own to edit.
    assert 'aria-label="Target index' not in page


def test_a_target_at_the_earliest_index_buys_nothing_to_make_the_date(seeded_client, ref):
    """The page shows each hull's earliest index; an order targeted there
    is scheduled with nothing bought to make the date."""
    line_id = _add_at_earliest(seeded_client, ref, "Zealot", 2)
    line = _line(line_id)
    assert line["earliest_run_number"] == line["target_run_number"] > 1
    assert line["scheduled_run_number"] == line["target_run_number"]
    assert json.loads(line["warnings"]) == []
    page = _text(seeded_client.get("/orders"))
    assert "Bob" in page and "Zealot" in page
    assert "Forward commitments" in page
    assert TIGHT not in page


def test_a_tight_date_is_warned_and_still_scheduled(seeded_client, ref):
    line_id = _add(seeded_client, ref, "Zealot", 2, target=1)
    line = _line(line_id)
    assert (line["target_run_number"], line["scheduled_run_number"]) == (1, 1)
    assert line["earliest_run_number"] > 1
    assert [w[0] for w in json.loads(line["warnings"])] == ["tight"]
    page = _text(seeded_client.get("/orders"))
    assert TIGHT in page
    assert "to be bought or built ahead to make it" in page


def test_bad_input_is_refused_in_words(seeded_client):
    for data, words in (
        ({"name": "", "target": "2"}, "needs a name"),
        ({"name": "X", "target": ""}, "target index must be a whole number"),
        ({"name": "X"}, "target index must be a whole number"),
        ({"name": "X", "target": "0"}, "target index must be a whole number"),
        ({"name": "X", "target": "soon"}, "target"),
    ):
        resp = seeded_client.post("/orders", data=data, follow_redirects=True)
        page = _text(resp)
        assert "order not added" in page and words in page, words
    c = _state()
    assert c.execute("SELECT COUNT(*) FROM special_order").fetchone()[0] == 0
    c.close()

    order_id = _open(seeded_client, name="X", target=2)
    for data, words in (
        ({"hull": "Not A Ship", "quantity": "1"}, "unknown item"),
        ({"hull": "Tritanium", "quantity": "1"}, "not a ship"),
        ({"hull": "Zealot", "quantity": "0"}, "quantity"),
        ({"hull": "", "quantity": "1"}, "name the hull"),
    ):
        resp = seeded_client.post(
            f"/orders/{order_id}/lines", data=data, follow_redirects=True
        )
        page = _text(resp)
        assert "hull not added" in page and words in page, words
    # An open order cannot lose its target index.
    resp = seeded_client.post(
        f"/orders/{order_id}", data={"name": "X", "target": ""}, follow_redirects=True
    )
    assert "order not saved" in _text(resp)
    c = _state()
    assert store.special_order(c, order_id)["target_run_number"] == 2
    assert c.execute("SELECT COUNT(*) FROM special_order_line").fetchone()[0] == 0
    c.close()


def test_a_line_is_edited_and_the_schedule_follows(seeded_client, ref):
    line_id = _add_at_earliest(seeded_client, ref, "Zealot", 2)
    target = _line(line_id)["target_run_number"]
    resp = seeded_client.post(
        f"/orders/lines/{line_id}",
        # (a target posted on the line's form is not the line's to set)
        data={"quantity": "5", "target": str(target + 7), "sale_price": "250000000"},
    )
    assert resp.status_code == 302
    line = _line(line_id)
    assert (line["quantity"], line["target_run_number"]) == (5, target)
    assert line["sale_price_isk"] == 250000000
    c = _state()
    hull, = [
        row for row in store.order_commitments(c, line_id) if row["role"] == "hull"
    ]
    assert (hull["run_number"], hull["qty"]) == (target, 5)
    c.close()
    # Clearing the price falls back to the market quote.
    seeded_client.post(f"/orders/lines/{line_id}", data={"quantity": "5"})
    assert _line(line_id)["sale_price_isk"] is None


def test_changing_the_orders_target_moves_every_hull(seeded_client, ref):
    """The target index is the order's: saving a new one on the order
    moves all of its hulls and the schedule follows. A closed order's
    form does not carry the field, and its target stays."""
    order_id = _open(seeded_client, name="Fleet", target=1)
    first = _add(seeded_client, ref, "Covetor", 2, order_id=order_id)
    second = _add(seeded_client, ref, "Zealot", 1, order_id=order_id)
    _retarget(seeded_client, order_id, 6, name="Fleet")
    c = _state()
    assert store.special_order(c, order_id)["target_run_number"] == 6
    assert [l["target_run_number"] for l in store.special_order_lines(c, order_id)] == [6, 6]
    hulls = {
        row["line_id"]: row["run_number"]
        for row in store.order_commitments(c) if row["role"] == "hull"
    }
    assert hulls == {first: 6, second: 6}
    c.close()
    page = _text(seeded_client.get("/orders"))
    assert "target index <b>6</b>" in page

    seeded_client.post(f"/orders/{order_id}", data={"name": "Fleet", "status": "delivered"})
    c = _state()
    order = store.special_order(c, order_id)
    c.close()
    assert (order["status"], order["target_run_number"]) == ("delivered", 6)


def test_the_nickname_is_the_tag_on_the_run_lists(seeded_client, ref):
    """User ruling 2026-12-17: the nickname is the short tag an order's
    work carries on the Industry Jobs, Buy and Stockpile rows and on the
    Invention tab; the full name is the tooltip and stays on the Special
    Orders tab. An order with no nickname is tagged with its name."""
    order_id = _open(seeded_client, name="Doctrine restock for Bob", target=1, nickname="DRB")
    _add(seeded_client, ref, "Covetor", 2, order_id=order_id)
    _add(seeded_client, ref, "Zealot", 1, order_id=order_id)
    _add(seeded_client, ref, "Covetor", 1, name="Plain order", target=1)
    run_id = _plan(seeded_client)
    for view in ("", "?view=buy", "?view=chain"):
        page = _text(seeded_client.get(f"/runs/{run_id}{view}"))
        assert ">order: DRB</span>" in page, view
        assert "special order “Doctrine restock for Bob”" in page, view
        assert ">order: Doctrine restock for Bob</span>" not in page, view
        assert ">order: Plain order</span>" in page, view
    invention = _text(seeded_client.get("/invention"))
    assert ">order: DRB</span>" in invention
    orders_page = _text(seeded_client.get("/orders"))
    assert "Doctrine restock for Bob" in orders_page and "order: DRB" in orders_page

    # Clearing the nickname falls back to the name.
    seeded_client.post(
        f"/orders/{order_id}",
        data={"name": "Doctrine restock for Bob", "nickname": "", "target": "1"},
    )
    page = _text(seeded_client.get(f"/runs/{run_id}"))
    assert ">order: Doctrine restock for Bob</span>" in page
    assert ">order: DRB</span>" not in page


def test_closing_and_deleting_release_the_ledger(seeded_client, ref):
    line_id = _add(seeded_client, ref, "Zealot", 2)
    order_id = _line(line_id)["order_id"]
    c = _state()
    assert store.order_commitments(c)
    seeded_client.post(f"/orders/{order_id}", data={"name": "Bob", "status": "cancelled"})
    assert store.order_commitments(c) == []
    assert store.special_order(c, order_id)["status"] == "cancelled"
    seeded_client.post(f"/orders/{order_id}", data={"name": "Bob", "status": "open"})
    assert store.order_commitments(c)
    seeded_client.post(f"/orders/{order_id}/delete")
    assert store.special_order(c, order_id) is None
    assert store.order_commitments(c) == []
    c.close()


# --- the Index Runs pages stay the master list -----------------------------------


def test_saving_an_order_never_replans_the_open_run(seeded_client, ref):
    """User ruling 2026-12-04: only the run's own buttons re-plan it. An
    order added while a run is open changes the ledger and says the run
    does not carry it; ▶ Update stock takes it in."""
    run_id = _plan(seeded_client)
    c = _state()
    before = c.execute(
        "SELECT COUNT(*), SUM(recommended_buy_qty), SUM(runs_allocated) "
        "FROM index_run_item WHERE index_run_id = ?", (run_id,),
    ).fetchone()
    _add(seeded_client, ref, "Covetor", 2, target=1)
    assert tuple(c.execute(
        "SELECT COUNT(*), SUM(recommended_buy_qty), SUM(runs_allocated) "
        "FROM index_run_item WHERE index_run_id = ?", (run_id,),
    ).fetchone()) == tuple(before)
    assert c.execute("SELECT COUNT(*) FROM index_run_item_order").fetchone()[0] == 0
    assert "not on the run yet" in _text(seeded_client.get("/orders"))

    assert _plan(seeded_client, mode="stock") == run_id
    assert c.execute("SELECT COUNT(*) FROM index_run_item_order").fetchone()[0] > 0
    assert "not on the run yet" not in _text(seeded_client.get("/orders"))
    c.close()


def test_order_lines_are_tagged_on_the_runs_own_lists(seeded_client, ref):
    """The order's hull job is on the run's Industry Jobs list and its
    purchases on the run's Buy list — the same lists, the same slot
    counts — each tagged with the order's name."""
    covetor = ref.type_id("Covetor")
    _add(seeded_client, ref, "Covetor", 2, name="Bob's barges", target=1)
    run_id = _plan(seeded_client)
    c = _state()
    row = c.execute(
        "SELECT * FROM index_run_item WHERE index_run_id = ? AND type_id = ?",
        (run_id, covetor),
    ).fetchone()
    assert row["order_qty"] == 2
    # The pipeline's own Covetors (one per Hulk) ride on the same row.
    assert row["recommended_build_qty"] > 2
    c.close()

    jobs = _text(seeded_client.get(f"/runs/{run_id}"))
    assert "order: Bob's barges" in jobs
    assert re.search(r"the hull job — 2 units", jobs)
    buy = _text(seeded_client.get(f"/runs/{run_id}?view=buy"))
    assert "order: Bob's barges" in buy
    chain = _text(seeded_client.get(f"/runs/{run_id}?view=chain"))
    assert "order: Bob's barges" in chain


def test_a_later_order_is_not_on_the_run_until_it_comes_due(seeded_client, ref):
    line_id = _add_at_earliest(seeded_client, ref, "Zealot", 2, name="Later")
    assert _line(line_id)["target_run_number"] > 2
    first = min(
        row["run_number"] for row in store.order_commitments(_state(), line_id)
    )
    _add(seeded_client, ref, "Covetor", 1, name="Now", target=1)
    run_id = _plan(seeded_client)
    jobs = _text(seeded_client.get(f"/runs/{run_id}"))
    assert "order: Now" in jobs
    assert ("order: Later" in jobs) == (first <= 1)


def test_a_run_with_order_shares_can_be_discarded(seeded_client, ref):
    _add(seeded_client, ref, "Covetor", 2, target=1)
    run_id = _plan(seeded_client)
    resp = seeded_client.post(f"/runs/{run_id}/delete")
    assert resp.status_code == 302
    c = _state()
    assert c.execute("SELECT COUNT(*) FROM index_run").fetchone()[0] == 0
    assert c.execute("SELECT COUNT(*) FROM index_run_item_order").fetchone()[0] == 0
    c.close()


def test_orders_alone_can_be_planned(seeded_client, ref):
    """No active pipeline, one open order: there is something to plan."""
    c = _state()
    c.execute("UPDATE pipeline SET is_active = 0")
    c.commit()
    _add(seeded_client, ref, "Covetor", 2, target=1)
    run_id = _plan(seeded_client)
    built = c.execute(
        "SELECT type_id, recommended_build_qty FROM index_run_item "
        "WHERE index_run_id = ? AND recommended_build_qty > 0", (run_id,),
    ).fetchall()
    assert [tuple(r) for r in built] == [(ref.type_id("Covetor"), 2)]
    c.close()


def test_an_executed_hull_run_finishes_the_line(seeded_client, ref):
    line_id = _add(seeded_client, ref, "Covetor", 2, target=1)
    run_id = _plan(seeded_client)
    assert seeded_client.post(f"/runs/{run_id}/complete").status_code == 302
    page = _text(seeded_client.get("/orders"))
    assert "hull jobs started" in page and "2/2 started" in page
    c = _state()
    assert engine.order_started(c) == {line_id: 2}
    c.close()
    # The next run plans nothing more for it.
    next_id = _plan(seeded_client)
    c = _state()
    assert c.execute(
        "SELECT COUNT(*) FROM index_run_item_order a JOIN index_run_item i "
        "USING (index_run_item_id) WHERE i.index_run_id = ?", (next_id,),
    ).fetchone()[0] == 0
    c.close()


# --- blueprints -------------------------------------------------------------------


def test_a_bought_copy_hull_asks_for_its_cost_and_remembers_it(seeded_client, ref):
    """A pirate hull has no original and no invention path: the line
    shows a BPC-cost input, warns while it is blank (the profit then
    excludes the blueprint), and the figure entered is the default of
    the next line that orders the hull."""
    line_id = _add(seeded_client, ref, "Machariel", 2, name="First")
    page = _text(seeded_client.get("/orders"))
    assert "BPC cost (ISK)" in page
    assert "no BPC cost entered" in page and "excl. BPC" in page
    assert ">BPC cost</span>" in _flags(page, line_id)
    line = _line(line_id)
    assert line["bpc_cost_isk"] is None

    seeded_client.post(
        f"/orders/lines/{line_id}",
        data={"quantity": "2", "bpc_cost": "75000000", "runs_per_bpc": "2"},
    )
    saved = _line(line_id)
    assert (saved["bpc_cost_isk"], saved["runs_per_bpc"]) == (75000000, 2)
    page = _text(seeded_client.get("/orders"))
    assert "no BPC cost entered" not in page and "excl. BPC" not in page
    assert ">BPC cost</span>" not in _flags(page, line_id)

    second = _add(seeded_client, ref, "Machariel", 1, name="Second")
    again = _line(second)
    assert (again["bpc_cost_isk"], again["runs_per_bpc"]) == (75000000, 2)
    # A T1 hull builds from an original: no input, no warning.
    third = _line(_add(seeded_client, ref, "Covetor", 1, name="Third"))
    assert engine.order_blueprint_mode(ref, third) == "bpo"
    assert third["bpc_cost_isk"] is None


def test_a_bought_copy_hull_starts_at_me_zero_on_the_line(seeded_client, ref):
    """A faction copy comes unresearched: the line starts at ME 0 / TE 0
    — its own figures (user ruling 2026-12-18), not the intermediate
    defaults — and nothing is written on the blueprint itself."""
    c = _state()
    c.execute("UPDATE settings SET default_intermediate_me = 10, default_intermediate_te = 20")
    c.commit()
    c.close()
    line = _line(_add(seeded_client, ref, "Machariel", 1))
    assert (line["me"], line["te"]) == (0, 0)
    c = _state()
    assert engine.order_me_te(c, ref, line) == (0, 0)
    c.close()
    assert _blueprint_figures(ref, "Machariel")[0] is None


def test_an_invented_order_is_a_demand_line_on_the_invention_tab(seeded_client, ref):
    """T2 line: the Invention tab carries its copies — the blueprint, the
    runs, the index the hull job starts in and the order's name — and the
    line's cost carries the expected invention cost per run."""
    line_id = _add(seeded_client, ref, "Zealot", 3, name="Zealots for Ann")
    line = _line(line_id)
    page = _text(seeded_client.get("/invention"))
    assert "Special orders" in page
    assert "Zealots for Ann" in page and "Zealot Blueprint" in page
    row = re.search(
        r"<tr[^>]*data-order-line=\"%d\".*?</tr>" % line_id, page, re.S
    ).group(0)
    cells = [re.sub(r"<[^>]+>", "", cell).strip() for cell in re.findall(r"<td.*?</td>", row, re.S)]
    assert cells[2] == "3"  # runs needed: one hull a run
    assert cells[4] == str(line["target_run_number"])  # needed by

    orders_page = _text(seeded_client.get("/orders"))
    # The row's Invention select says where the copies go.
    assert "puts the copies on the Invention tab" in orders_page
    c = _state()
    from magoo import costing
    prices = FairValuePrices(ref)
    cost = costing.order_line_cost(
        c, ref, store.get_settings(c), store.special_order_line(c, line_id),
        costing.OrderPrices(prices, prices, {}),
    )
    assert cost.blueprint_mode == "invented" and cost.blueprint > 0
    c.close()


def test_an_invented_hull_due_now_with_no_copy_is_flagged(seeded_client, ref):
    _add(seeded_client, ref, "Zealot", 3, name="Rush", target=1)
    page = _text(seeded_client.get("/invention"))
    assert "too close" in page
    assert "too close to invent in time" in _text(seeded_client.get("/orders"))


# --- a hull row is set up like a Pipelines row (user ruling 2026-12-17) ------------


def _row(page, line_id) -> str:
    """The hull's own table row (not its detail row)."""
    return re.search(
        r'<tr[^>]*>(?:(?!</tr>).)*?form="line-%d" name="quantity".*?</tr>' % line_id,
        page, re.S,
    ).group(0)


def _flags(page, line_id) -> str:
    """The hull's flags: the slim line under its row ('' where the line
    has none)."""
    after = page[re.search(r'form="line-%d" name="quantity"' % line_id, page).end():]
    after = after[after.index("</tr>"):]
    nxt = re.search(r'name="quantity"|</table>', after)
    block = after[: nxt.start()] if nxt else after
    found = re.search(r'<tr class="orderflags">(.*?)</tr>', block, re.S)
    return found.group(1) if found else ""


def _save(client, line_id, **fields):
    resp = client.post(
        f"/orders/lines/{line_id}", data={k: str(v) for k, v in fields.items()}
    )
    assert resp.status_code == 302, resp.status_code


def _blueprint_cost(ref, line_id) -> float:
    from magoo import costing

    c = _state()
    prices = FairValuePrices(ref)
    cost = costing.order_line_cost(
        c, ref, store.get_settings(c), store.special_order_line(c, line_id),
        costing.OrderPrices(prices, prices, {}),
    )
    c.close()
    return cost.blueprint


def test_the_hull_table_has_the_pipelines_columns(seeded_client, ref):
    """Quantity, Runs / BPC, ME, TE, Invention and BPC cost sit on the
    hull's row, each saved as it is changed — no separate blueprint
    panel, no mode to pick."""
    line_id = _add(seeded_client, ref, "Raven", 1, target=1)
    page = _text(seeded_client.get("/orders"))
    head = re.search(r'<table class="orders">.*?</thead>', page, re.S).group(0)
    assert [re.sub(r"<[^>]+>", "", th).strip() for th in re.findall(r"<th.*?</th>", head, re.S)][:8] == [
        "Hull", "Qty", "Runs / BPC", "ME", "TE", "Invention", "BPC cost (ISK)", "Sale / unit",
    ]
    row = _row(page, line_id)
    for name in ("quantity", "runs_per_bpc", "me", "te", "bpc_cost", "sale_price"):
        control = re.search(r'<input[^>]*name="%s"[^>]*>' % name, row).group(0)
        assert 'form="line-%d"' % line_id in control, name
        assert "requestSubmit()" in control, name
    assert 'name="blueprint_mode"' not in page
    # A T1 hull has nothing to invent.
    assert 'name="decryptor"' not in row


def test_an_invented_hull_shows_its_invention_choice_like_a_pipeline(seeded_client, ref):
    """A T2 hull is invented from the start (its copies are on the
    Invention tab): the Invention select shows the choice, Runs / BPC,
    ME and TE come from it, and the BPC cost is the computed one."""
    line_id = _add(seeded_client, ref, "Zealot", 2, target=1)
    row = _row(_text(seeded_client.get("/orders")), line_id)
    select = re.search(r'<select[^>]*name="decryptor".*?</select>', row, re.S).group(0)
    options = re.findall(r'<option value="([^"]*)"\s*(selected)?', select)
    assert [value for value, _sel in options][:2] == ["off", "none"]
    assert len(options) > 5  # ... and every decryptor
    assert [value for value, sel in options if sel] == ["none"]
    assert row.count(">inv</span>") == 3  # runs, ME, TE are the choice's
    assert 'name="runs_per_bpc"' not in row and 'name="me"' not in row
    assert re.search(r'<input[^>]*name="bpc_cost"[^>]*disabled', row)
    invented = _blueprint_cost(ref, line_id)
    assert invented > 0
    assert "Zealot Blueprint" in _text(seeded_client.get("/invention"))

    # A decryptor changes the copy: its runs, and the cost per run.
    decryptor = next(d for d in ref.decryptors() if d.run_mod > 0)
    _save(seeded_client, line_id, quantity=2, decryptor=decryptor.type_id)
    line = _line(line_id)
    assert (line["blueprint_mode"], line["decryptor_type_id"]) == ("invented", decryptor.type_id)
    c = _state()
    runs = engine.order_bpc_runs(c, ref, line)
    c.close()
    assert runs == 1 + decryptor.run_mod
    row = _row(_text(seeded_client.get("/orders")), line_id)
    assert re.search(r'<option value="%d"\s+selected' % decryptor.type_id, row)
    assert _blueprint_cost(ref, line_id) != pytest.approx(invented)


def test_invention_off_takes_the_figures_typed_on_the_row(seeded_client, ref):
    """Invention Off, as on the Pipelines page: the hull is built from an
    original — or, with a BPC cost entered, from bought copies whose cost
    is spread over Runs / BPC. Its copies leave the Invention tab."""
    line_id = _add(seeded_client, ref, "Zealot", 2, target=1)
    _save(seeded_client, line_id, quantity=2, decryptor="off")
    line = _line(line_id)
    assert (line["blueprint_mode"], line["decryptor_type_id"]) == ("bpo", None)
    assert _blueprint_cost(ref, line_id) == 0
    page = _text(seeded_client.get("/orders"))
    row = _row(page, line_id)
    assert re.search(r'<option value="off"\s+selected', row)
    assert ">inv</span>" not in row
    for name in ("runs_per_bpc", "me", "te", "bpc_cost"):
        control = re.search(r'<input[^>]*name="%s"[^>]*>' % name, row).group(0)
        assert "disabled" not in control, name
    flags = _flags(page, line_id)
    assert "excl. BPC" not in row and "excl. BPC" not in flags
    assert ">BPC cost</span>" not in flags and ">invention</span>" not in flags
    assert "Zealot Blueprint" not in _text(seeded_client.get("/invention"))

    # Bought copies: 40M for a 4-run copy is 10M a hull, 4 runs a job.
    _save(seeded_client, line_id, quantity=2, decryptor="off",
          bpc_cost=40000000, runs_per_bpc=4, me=2, te=4)
    line = _line(line_id)
    assert (line["blueprint_mode"], line["bpc_cost_isk"], line["runs_per_bpc"]) == ("bpc", 40000000, 4)
    assert _blueprint_cost(ref, line_id) == pytest.approx(10_000_000)
    c = _state()
    assert engine.order_bpc_runs(c, ref, line) == 4
    assert engine.order_me_te(c, ref, line) == (2, 4)  # as typed on the row
    c.close()
    assert (line["me"], line["te"]) == (2, 4)
    assert _blueprint_figures(ref, "Zealot")[0] is None  # never the blueprint's
    # Clearing the cost makes it an original again; the runs still cap.
    _save(seeded_client, line_id, quantity=2, decryptor="off", bpc_cost="", runs_per_bpc=4)
    line = _line(line_id)
    assert (line["blueprint_mode"], line["bpc_cost_isk"]) == ("bpo", None)
    # ... and a decryptor turns invention back on.
    _save(seeded_client, line_id, quantity=2, decryptor="none")
    assert _line(line_id)["blueprint_mode"] == "invented"
    assert "Zealot Blueprint" in _text(seeded_client.get("/invention"))


def test_a_hull_with_a_relic_tier_starts_from_the_best_one(seeded_client, ref):
    """A hull invented from relics has more than one source: the line
    starts from the first (highest-chance) one, as the Pipelines select
    shows it, so its cost and its copies resolve at once; the source
    select on the row changes it."""
    hull = next(
        ref.type_info(t).name for t in (ref.type_id(n) for n in ("Tengu", "Loki", "Proteus", "Legion"))
        if len(ref.invention_sources_for_product(t)) > 1
    )
    sources = ref.invention_sources_for_product(ref.type_id(hull))
    line_id = _add(seeded_client, ref, hull, 1, target=1)
    line = _line(line_id)
    assert line["invention_source_blueprint_id"] == sources[0].t1_blueprint_id
    page = _text(seeded_client.get("/orders"))
    assert "more than one invention source" not in page
    row = _row(page, line_id)
    select = re.search(r'<select[^>]*name="source".*?</select>', row, re.S).group(0)
    assert len(re.findall(r"<option", select)) == len(sources)
    assert re.search(r'<option value="%d"\s+selected' % sources[0].t1_blueprint_id, select)
    assert _blueprint_cost(ref, line_id) > 0

    _save(seeded_client, line_id, quantity=1, decryptor="none",
          source=sources[-1].t1_blueprint_id)
    assert _line(line_id)["invention_source_blueprint_id"] == sources[-1].t1_blueprint_id


def test_a_pipelines_hull_has_its_own_inputs_on_the_order(seeded_client, ref):
    """User ruling 2026-12-18: an order pulls nothing from the Pipelines
    page — every input is entered on the order. A hull one of the
    pipelines makes starts from that pipeline's figures (copied once),
    shows the same inputs as any other hull, and from then on neither
    side moves the other: not the pipeline's row, not the blueprint's
    own ME / TE."""
    c = _state()
    blueprint = ref.blueprint_for_product(ref.type_id("Hulk"))
    c.execute("UPDATE pipeline SET runs_per_bpc = 7, bpc_cost_isk = 21000000")
    store.set_blueprint_setting(c, blueprint.blueprint_id, 6, 14)
    c.commit()
    c.close()

    line_id = _add(seeded_client, ref, "Hulk", 2, target=1)
    line = _line(line_id)
    assert (
        line["blueprint_mode"], line["runs_per_bpc"], line["bpc_cost_isk"],
        line["me"], line["te"],
    ) == ("bpc", 7, 21000000, 6, 14)
    row = _row(_text(seeded_client.get("/orders")), line_id)
    assert ">pipeline</span>" not in row and "pipeline's blueprint" not in row
    for name, value in (
        ("runs_per_bpc", "7"), ("me", "6"), ("te", "14"), ("bpc_cost", "21000000"),
    ):
        control = re.search(r'<input[^>]*name="%s"[^>]*>' % name, row).group(0)
        assert 'value="%s"' % value in control, name
        assert "disabled" not in control and "requestSubmit()" in control, name
    assert re.search(r'<select[^>]*name="decryptor"', row)  # a T2 hull: Off, here

    # Typed on the order: the order's, and only the order's.
    _save(seeded_client, line_id, quantity=3, decryptor="off", bpc_cost=9000000,
          runs_per_bpc=3, me=2, te=4)
    line = _line(line_id)
    assert (
        line["quantity"], line["runs_per_bpc"], line["bpc_cost_isk"], line["me"], line["te"],
    ) == (3, 3, 9000000, 2, 4)
    c = _state()
    pipeline = c.execute("SELECT runs_per_bpc, bpc_cost_isk FROM pipeline").fetchone()
    assert tuple(pipeline) == (7, 21000000)
    assert _blueprint_figures(ref, "Hulk")[0] == (6, 14)
    assert engine.order_bpc_runs(c, ref, line) == 3
    assert engine.order_me_te(c, ref, line) == (2, 4)
    assert _blueprint_cost(ref, line_id) == pytest.approx(3_000_000)  # 9M over 3 runs

    # ... and a change on the Pipelines side later leaves the order alone.
    c.execute("UPDATE pipeline SET runs_per_bpc = 9, bpc_cost_isk = 1")
    store.set_blueprint_setting(c, blueprint.blueprint_id, 10, 20)
    c.commit()
    line = _line(line_id)
    assert engine.order_bpc_runs(c, ref, line) == 3
    assert engine.order_me_te(c, ref, line) == (2, 4)
    c.close()
    assert _blueprint_cost(ref, line_id) == pytest.approx(3_000_000)


def test_a_new_line_starts_from_an_invented_pipelines_choice(seeded_client, ref):
    """A pipeline that invents its hull: a new order line of that hull
    starts invented at the same decryptor — once. The pipeline's choice
    changing later does not follow onto the order."""
    decryptor = next(d for d in ref.decryptors() if d.run_mod > 0)
    other = next(d for d in ref.decryptors() if d.type_id != decryptor.type_id)
    c = _state()
    c.execute(
        "UPDATE pipeline SET use_invention = 1, decryptor_type_id = ?", (decryptor.type_id,)
    )
    c.commit()
    c.close()
    line_id = _add(seeded_client, ref, "Hulk", 2, target=1)
    line = _line(line_id)
    assert (line["blueprint_mode"], line["decryptor_type_id"]) == ("invented", decryptor.type_id)
    row = _row(_text(seeded_client.get("/orders")), line_id)
    assert re.search(r'<option value="%d"\s+selected' % decryptor.type_id, row)
    assert row.count(">inv</span>") == 3

    c = _state()
    c.execute("UPDATE pipeline SET decryptor_type_id = ?", (other.type_id,))
    c.commit()
    assert engine.order_invention_choice(c, ref, _line(line_id))[1].type_id == decryptor.type_id
    c.close()


# --- what has to be on hand by the next index (user rulings 2026-12-18) -----------


def _prebuild(page):
    """The "To have ready by index" section, or None where the page has
    none: its heading, the three tables' rows as lists of cell texts
    (short items, jobs, materials) and the Multibuy lines."""
    start = page.find('<details class="section" open id="prebuild"')
    if start < 0:
        return None
    ends = [
        i for i in (
            page.find('<details class="section" open data-key="commitments">', start),
            page.find('<details class="muted" style="margin-top:.8rem">', start),
        ) if i > 0
    ]
    block = page[start:min(ends)]

    def text(fragment):
        return " ".join(re.sub(r"<[^>]+>", " ", fragment).split())

    tables, headers = [], []
    for table in re.findall(r'<table class="sortable prebuild">(.*?)</table>', block, re.S):
        head, body = table.split("</thead>", 1)
        headers.append([text(th) for th in re.findall(r"<th.*?</th>", head, re.S)])
        tables.append(
            [
                [text(cell) for cell in re.findall(r"<td.*?</td>", row, re.S)]
                for row in re.findall(r"<tr>(.*?)</tr>", body, re.S)
            ]
        )
    # Two paste blocks since the ruling of 2026-12-20: the short items
    # themselves (they are on no run's Buy list), then the materials of
    # the builds.
    blocks = [
        found.strip().splitlines()
        for found in re.findall(
            r'<textarea class="multibuy"[^>]*>(.*?)</textarea>', block, re.S
        )
    ]
    return {
        "heading": text(re.search(r"<summary><h2>(.*?)</h2></summary>", block, re.S).group(1)),
        "short": tables[0] if tables else [],
        "short_headers": headers[0] if headers else [],
        "jobs": tables[1] if len(tables) > 1 else [],
        "buys": tables[2] if len(tables) > 2 else [],
        "multibuy": blocks[-1] if blocks else [],
        "short_multibuy": blocks[0] if len(blocks) > 1 else [],
        "text": text(block),
    }


def _forced_by_item(ref):
    """{(index, item name): {order tag: units}} — every purchase the date
    forces in the forward ledger, over ALL open orders."""
    c = _state()
    out = {}
    for row in c.execute(
        "SELECT c.run_number, c.type_id, c.qty, "
        "COALESCE(NULLIF(TRIM(o.nickname), ''), o.name) AS tag "
        "FROM special_order_commitment c "
        "JOIN special_order_line l USING (line_id) JOIN special_order o USING (order_id) "
        "WHERE c.role = 'buy' AND c.forced = 1"
    ):
        split = out.setdefault((row["run_number"], ref.type_info(row["type_id"]).name), {})
        split[row["tag"]] = split.get(row["tag"], 0) + row["qty"]
    c.close()
    return out


def _number(cell: str) -> int:
    return int(cell.replace(",", ""))


def test_one_list_for_all_orders_of_what_must_be_on_hand_by_the_next_index(seeded_client, ref):
    """User rulings 2026-12-18. Large orders may be built from scratch
    outside the index cycle, so the page says — once, for every open
    order together, traced back to the next index — what has to be on
    hand that the index runs cannot make in time: the items, who they are
    for, what buying them costs, and every job that builds them from raw
    materials with what those jobs have to buy. No list per order, none
    per hull."""
    rush = _open(seeded_client, name="Rush", nickname="RSH", target=1)
    _add(seeded_client, ref, "Zealot", 2, order_id=rush)
    other = _open(seeded_client, name="Other", target=1)
    _add(seeded_client, ref, "Zealot", 3, order_id=other)
    _add(seeded_client, ref, "Raven", 1, order_id=other)
    page = _text(seeded_client.get("/orders"))
    assert "orderbuys" not in page and 'data-key="line-' not in page
    assert page.count('id="prebuild"') == 1

    forced = _forced_by_item(ref)
    assert forced, "index 1 must force purchases on a T2 hull"
    assert {index for index, _item in forced} == {1}  # all at the next index
    section = _prebuild(page)
    assert section["heading"].startswith("To have ready by index 1")
    assert f"{len(forced)} item" in section["heading"]

    # The short items: one row an index and item, the orders' units summed
    # and split by order — its nickname, or its name where it has none.
    shown = {
        (_number(cells[1]), cells[0]): (_number(cells[2]), cells[3])
        for cells in section["short"]
    }
    assert set(shown) == set(forced) and len(section["short"]) == len(forced)
    shared = 0
    for key, split in forced.items():
        units, tags = shown[key]
        assert units == sum(split.values())
        for tag, qty in split.items():
            assert f"{tag} {qty:,}" in tags
        shared += len(split) > 1
    assert shared, "no item is needed by both orders — the test proves nothing"

    # The jobs that build them from raw materials: every short item is
    # there, a built input always in an earlier step than what it feeds.
    c = _state()
    stored = store.order_prebuild(c)
    c.close()
    steps = {cells[1].replace(" short", ""): _number(cells[0]) for cells in section["jobs"]}
    assert len(steps) == len(section["jobs"]) == len(stored["jobs"])
    for (_index, item), split in forced.items():
        assert item in steps
    for job in stored["jobs"]:
        name = ref.type_info(job["type_id"]).name
        blueprint = ref.blueprint_for_product(job["type_id"])
        for material_id, _qty in ref.materials(blueprint.blueprint_id, blueprint.activity_id):
            fed_by = ref.type_info(material_id).name
            if fed_by in steps and fed_by != name:
                assert steps[fed_by] < steps[name], (fed_by, name)
    assert min(steps.values()) == 1

    # What those jobs buy: nothing that is built above, and ONE Multibuy.
    bought = {cells[0]: _number(cells[2]) for cells in section["buys"]}
    assert bought and not set(bought) & set(steps)
    assert sorted(section["multibuy"]) == sorted(f"{item} {qty}" for item, qty in bought.items())
    # ... and one for buying the short items themselves (user ruling
    # 2026-12-20: they are on no run's Buy list — this list is the one
    # place that asks for them, and says so).
    assert sorted(section["short_multibuy"]) == sorted(
        f"{item} {units}" for (_index, item), (units, _tags) in shown.items()
    )
    assert page.count('<textarea class="multibuy"') == 2
    assert "They are on no index's Buy list" in section["text"]


def test_nothing_short_says_so(seeded_client, ref):
    """Every stage fits the index runs left: the section says nothing has
    to be bought or built ahead, and no list is stored."""
    _add_at_earliest(seeded_client, ref, "Zealot", 2)
    section = _prebuild(_text(seeded_client.get("/orders")))
    assert "nothing: every stage of every open order can be built" in section["heading"]
    assert section["short"] == [] and section["jobs"] == [] and section["multibuy"] == []
    c = _state()
    assert store.order_prebuild(c) is None
    assert c.execute(
        "SELECT COUNT(*) FROM special_order_commitment WHERE forced = 1"
    ).fetchone()[0] == 0
    c.close()


def test_an_input_the_market_beats_is_bought_for_the_builds_not_built(seeded_client, ref):
    """The standing rule holds under the short items too: an input the
    market sells for less than building it costs is bought — it moves
    from the jobs to the materials, and nothing under it is built."""
    _add(seeded_client, ref, "Zealot", 2, target=1)
    c = _state()
    stored = store.order_prebuild(c)
    short = {row["type_id"] for row in stored["short"]}
    deep = next(job for job in stored["jobs"] if job["type_id"] not in short)
    name = ref.type_info(deep["type_id"]).name
    c.execute("UPDATE market_price SET price = 0.01 WHERE type_id = ?", (deep["type_id"],))
    c.commit()
    c.close()
    assert seeded_client.post("/orders/recalculate").status_code == 302
    section = _prebuild(_text(seeded_client.get("/orders")))
    assert name not in {cells[1].replace(" short", "") for cells in section["jobs"]}
    why = {cells[0]: cells[1] for cells in section["buys"]}
    assert why[name] == "cheaper to buy than to build"


def test_a_closed_order_leaves_the_list(seeded_client, ref):
    """Cancelled, an order commits nothing: its items leave the list —
    and with no open order left there is no section at all."""
    line_id = _add(seeded_client, ref, "Zealot", 2, name="Done", target=1)
    order_id = _line(line_id)["order_id"]
    assert _prebuild(_text(seeded_client.get("/orders")))["short"]
    resp = seeded_client.post(f"/orders/{order_id}", data={"name": "Done", "status": "cancelled"})
    assert resp.status_code == 302
    assert _prebuild(_text(seeded_client.get("/orders"))) is None
    c = _state()
    assert store.order_prebuild(c) is None
    c.close()


def test_the_ready_list_says_how_much_building_saves_over_buying(seeded_client, ref):
    """User requests 2026-12-18: "a percent difference between build and
    buy" on the ready-by-index list, then "remove the built after, and
    add build saves isk wise and clarify the columns" — per item and for
    the whole list, what building saves over buying, in ISK and as a
    percent of the buy cost, under headings that say what they are."""
    from magoo import web

    assert web._build_saving_pct(100.0, 60.0) == pytest.approx(40.0)
    assert web._build_saving_pct(100.0, 130.0) == pytest.approx(-30.0)
    assert web._build_saving_pct(None, 60.0) is None
    assert web._build_saving_pct(100.0, None) is None
    assert web._build_saving_pct(0.0, 60.0) is None

    _add(seeded_client, ref, "Zealot", 2, target=1)
    c = _state()
    stored = store.order_prebuild(c)
    c.close()
    section = _prebuild(_text(seeded_client.get("/orders")))
    assert section["short_headers"] == [
        "Item", "Needed by index", "Quantity needed", "For order",
        "Cost to buy", "Cost to build", "Build saves (ISK)", "Build saves (%)",
    ]
    short = seeded_client.application.jinja_env.filters["isk_short"]
    by_name = {ref.type_info(row["type_id"]).name: row for row in stored["short"]}
    assert section["short"]
    for cells in section["short"]:
        row = by_name[cells[0]]
        saving = row["buy_isk"] - row["build_isk"]
        assert len(cells) == 8
        assert cells[4:6] == [short(row["buy_isk"]), short(row["build_isk"])]
        assert cells[6] == short(saving)
        assert cells[7] == "%.1f%%" % (saving / row["buy_isk"] * 100)
    whole = stored["buy_isk"] - stored["build_isk"]
    assert "building saves %s (%.1f%%)" % (
        short(whole), whole / stored["buy_isk"] * 100
    ) in section["heading"]


def _line_figures(row):
    """(line sale, line cost, the margin printed under the profit) of a
    hull row — the sale and cost to the ISK from the profit cell's
    tooltip, so the percentage can be checked against them."""
    cell = re.search(
        r'<td class="num[^"]*"\s+title="[^"]*?; sale ([\d,.]+), cost ([\d,.]+)">(.*?)</td>',
        row, re.S,
    )
    sale, cost = (float(figure.replace(",", "")) for figure in cell.group(1, 2))
    shown = re.search(r'<span class="sub"[^>]*>(-?[\d.]+)%</span>', cell.group(3))
    return sale, cost, (float(shown.group(1)) if shown else None)


def test_margin_is_on_each_line_each_order_and_the_total(seeded_client, ref):
    """User request 2026-12-18: the profit margin on the line items and
    on the orders' totals. Profit ÷ cost — the figure every other profit
    view of the app calls the margin — under each line's profit, in each
    order's heading, and for all open orders in the strip at the top."""
    first = _open(seeded_client, name="First", target=1)
    raven = _add(seeded_client, ref, "Raven", 2, order_id=first)
    zealot = _add(seeded_client, ref, "Zealot", 1, order_id=first)
    second = _open(seeded_client, name="Second", target=1)
    covetor = _add(seeded_client, ref, "Covetor", 3, order_id=second)
    _save(seeded_client, raven, quantity=2, sale_price="400000000")
    _save(seeded_client, covetor, quantity=3, sale_price="1")  # sold at a loss
    page = _text(seeded_client.get("/orders"))

    figures = {line: _line_figures(_row(page, line)) for line in (raven, zealot, covetor)}
    for sale, cost, shown in figures.values():
        assert cost > 0 and shown == pytest.approx((sale - cost) / cost * 100, abs=0.051)
    assert figures[covetor][2] < 0 < figures[raven][2]
    assert len({shown for _sale, _cost, shown in figures.values()}) == 3

    def margin_of(lines):
        sale = sum(figures[line][0] for line in lines)
        cost = sum(figures[line][1] for line in lines)
        return (sale - cost) / cost * 100

    for order_id, lines in ((first, (raven, zealot)), (second, (covetor,))):
        heading = re.search(
            r'<details class="section" id="order-%d".*?</summary>' % order_id, page, re.S
        ).group(0)
        shown = re.search(r"margin\s*<span[^>]*>(-?[\d.]+)%</span>", heading)
        assert float(shown.group(1)) == pytest.approx(margin_of(lines), abs=0.051)
    total = re.search(
        r'<span class="label">Margin</span>\s*<span class="value[^"]*"[^>]*>(-?[\d.]+)%</span>',
        page,
    )
    assert float(total.group(1)) == pytest.approx(
        margin_of((raven, zealot, covetor)), abs=0.051
    )


def test_a_sale_price_is_shown_whole(seeded_client, ref):
    """A capital hull's price is ten digits and more: the input shows it
    without a trailing ".00" (it read 209000000 for 2,090,000,000.00 in
    the six-rem input), and a price with cents keeps them."""
    line_id = _add(seeded_client, ref, "Raven", 1, target=1)
    _save(seeded_client, line_id, quantity=1, sale_price="2090000000")
    assert _line(line_id)["sale_price_isk"] == 2090000000
    row = _row(_text(seeded_client.get("/orders")), line_id)
    sale = re.search(r'<input[^>]*name="sale_price"[^>]*>', row).group(0)
    assert 'value="2090000000"' in sale

    _save(seeded_client, line_id, quantity=1, sale_price="1234.5")
    row = _row(_text(seeded_client.get("/orders")), line_id)
    assert 'value="1234.5"' in re.search(r'<input[^>]*name="sale_price"[^>]*>', row).group(0)
    _save(seeded_client, line_id, quantity=1, sale_price="100")
    row = _row(_text(seeded_client.get("/orders")), line_id)
    assert 'value="100"' in re.search(r'<input[^>]*name="sale_price"[^>]*>', row).group(0)
    # Cleared: back to the market quote, shown as the placeholder.
    _save(seeded_client, line_id, quantity=1, sale_price="")
    row = _row(_text(seeded_client.get("/orders")), line_id)
    assert 'value=""' in re.search(r'<input[^>]*name="sale_price"[^>]*>', row).group(0)


# --- review 2026-12-17 -------------------------------------------------------------


def _blueprint_figures(ref, hull):
    """(the explicit blueprint_setting row or None, what a plan reads)."""
    c = _state()
    blueprint = ref.blueprint_for_product(ref.type_id(hull))
    row = c.execute(
        "SELECT me_level, te_level FROM blueprint_setting WHERE blueprint_id = ?",
        (blueprint.blueprint_id,),
    ).fetchone()
    read = store.me_te_resolver(c)(blueprint.blueprint_id, blueprint.activity_id)
    c.close()
    return (tuple(row) if row else None), tuple(read)


def test_an_order_never_writes_on_a_blueprint_a_standard_chain_builds(seeded_client, ref):
    """Covetor is a stage of the seeded Hulk line, built at the
    intermediate defaults. A Covetor order once pinned its blueprint at
    ME 0 / TE 0 — an explicit setting beats the defaults for every plan,
    so the standard runs drew more minerals from then on, even after the
    order was deleted. The order's ME / TE are its own columns now (user
    ruling 2026-12-18): typed on its row, and never on the blueprint."""
    import golden_plans as g

    c = _state()
    before_plan = g.dump_plan(engine.plan_index_run(c, ref, g.snapshot(ref), persist=False))
    c.close()
    before = _blueprint_figures(ref, "Covetor")
    assert before[0] is None

    line_id = _add(seeded_client, ref, "Covetor", 2, target=1)
    assert _blueprint_figures(ref, "Covetor") == before
    line = _line(line_id)
    assert (line["me"], line["te"]) == before[1]  # starts at the blueprint's figure
    page = _text(seeded_client.get("/orders"))
    assert f'id="line-{line_id}-me"' in page and "as your chains build it" not in page
    # ME / TE typed on the order are the order's.
    seeded_client.post(
        f"/orders/lines/{line_id}",
        data={"quantity": "2", "me": "0", "te": "0"},
    )
    line = _line(line_id)
    assert (line["me"], line["te"]) == (0, 0)
    assert _blueprint_figures(ref, "Covetor") == before

    seeded_client.post(f"/orders/{line['order_id']}/delete")
    assert _blueprint_figures(ref, "Covetor") == before
    c = _state()
    after_plan = g.dump_plan(engine.plan_index_run(c, ref, g.snapshot(ref), persist=False))
    c.close()
    assert after_plan == before_plan


def test_a_ship_nothing_is_known_about_starts_at_zero(seeded_client, ref):
    """User ruling 2026-12-20: a hull with no ME / TE on record that no
    pipeline's chain builds starts at 0 / 0 — as a ship pasted on the
    Pipelines page does — whatever the intermediate defaults are (it
    started at them: ME 10 for a blueprint that is really ME 0 buys a
    tenth too little). A hull a chain builds as a stage starts at the
    figure that chain builds it at, and one with a figure on record at
    that figure."""
    c = _state()
    c.execute("UPDATE settings SET default_intermediate_me = 10, default_intermediate_te = 20")
    c.commit()
    c.close()
    assert _blueprint_figures(ref, "Raven") == (None, (10, 20))
    raven = _line(_add(seeded_client, ref, "Raven", 1, target=1))
    assert engine.order_blueprint_mode(ref, raven) == "bpo"
    assert (raven["me"], raven["te"]) == (0, 0)
    c = _state()
    assert engine.order_me_te(c, ref, raven) == (0, 0)
    # The Hulk line's chain builds the Covetor at the defaults.
    assert ref.type_id("Covetor") in engine.pipeline_chain_types(c, ref)
    assert ref.type_id("Raven") not in engine.pipeline_chain_types(c, ref)
    c.close()
    covetor = _line(_add(seeded_client, ref, "Covetor", 1, name="Second", target=1))
    assert (covetor["me"], covetor["te"]) == (10, 20)
    # ... and a figure on record wins over both.
    blueprint = ref.blueprint_for_product(ref.type_id("Scorpion"))
    c = _state()
    c.execute(
        "INSERT INTO blueprint_setting (blueprint_id, me_level, te_level) VALUES (?, 4, 8)",
        (blueprint.blueprint_id,),
    )
    c.commit()
    c.close()
    scorpion = _line(_add(seeded_client, ref, "Scorpion", 1, name="Third", target=1))
    assert (scorpion["me"], scorpion["te"]) == (4, 8)


def test_me_te_typed_on_the_row_are_the_lines_own(seeded_client, ref):
    """A Raven line starts at 0 / 0 — nothing is on record for its
    blueprint and no chain builds it (user ruling 2026-12-20) — and
    keeps what is typed on its row — as the line's own columns; the
    blueprint's setting is never written. A figure out of range is
    refused in words."""
    line_id = _add(seeded_client, ref, "Raven", 1, target=1)
    pinned, read = _blueprint_figures(ref, "Raven")
    assert pinned is None
    shown = (0, 0)
    line = _line(line_id)
    assert (line["me"], line["te"]) == shown
    page = _text(seeded_client.get("/orders"))
    assert f'id="line-{line_id}-me"' in page

    form = {"quantity": "1"}
    me, te = (shown[0] + 3) % 11, (shown[1] + 4) % 21
    seeded_client.post(
        f"/orders/lines/{line_id}", data={**form, "me": str(me), "te": str(te)}
    )
    line = _line(line_id)
    assert (line["me"], line["te"]) == (me, te)
    assert _blueprint_figures(ref, "Raven") == (None, read)
    row = _row(_text(seeded_client.get("/orders")), line_id)
    assert 'value="%d"' % me in re.search(r'<input[^>]*name="me"[^>]*>', row).group(0)
    assert 'value="%d"' % te in re.search(r'<input[^>]*name="te"[^>]*>', row).group(0)
    # A blank ME / TE leaves the figure as it is; one out of range is refused.
    seeded_client.post(f"/orders/lines/{line_id}", data={**form, "me": "", "te": ""})
    assert (_line(line_id)["me"], _line(line_id)["te"]) == (me, te)
    resp = seeded_client.post(
        f"/orders/lines/{line_id}", data={**form, "me": "11", "te": str(te)},
        follow_redirects=True,
    )
    assert "line not saved" in _text(resp)
    assert (_line(line_id)["me"], _line(line_id)["te"]) == (me, te)


def test_marking_delivered_keeps_the_open_runs_record(seeded_client, ref):
    """Delivered while the run that built the order is still open: the
    run keeps its shares through ▶ Update stock (they are the order's
    cost record), the page says so, and the next run carries nothing."""
    line_id = _add(seeded_client, ref, "Covetor", 2, target=1)
    run_id = _plan(seeded_client)
    order_id = _line(line_id)["order_id"]

    def shares(of_run) -> int:
        c = _state()
        count = c.execute(
            "SELECT COUNT(*) FROM index_run_item_order a JOIN index_run_item i "
            "USING (index_run_item_id) WHERE i.index_run_id = ?", (of_run,),
        ).fetchone()[0]
        c.close()
        return count

    planned = shares(run_id)
    assert planned > 0
    resp = seeded_client.post(
        f"/orders/{order_id}", data={"name": "Bob", "status": "delivered"},
        follow_redirects=True,
    )
    page = _text(resp)
    assert "index run 1 keeps what it lists for it until it is executed" in page
    assert "not on the run yet" not in page

    assert _plan(seeded_client, mode="stock") == run_id
    assert shares(run_id) == planned
    assert "not on the run yet" not in _text(seeded_client.get("/orders"))

    assert seeded_client.post(f"/runs/{run_id}/complete").status_code == 302
    c = _state()
    assert engine.order_started(c) == {line_id: 2}
    c.close()
    assert shares(_plan(seeded_client)) == 0


def test_spare_stock_held_for_a_later_index_is_on_the_runs_record(seeded_client, ref):
    """An order wanted two runs out claims stock nobody needs; the open
    run holds it and says so on its Stockpile rows — and the page does
    not read that record as a schedule the run has yet to take in."""
    from test_special_orders_engine import hull_inputs

    c = _state()
    inputs = hull_inputs(c, ref, "Zealot", 2)
    store.save_esi_snapshot(c, dict(inputs), {}, {}, 0.0, 0.0)
    c.commit()
    c.close()
    line_id = _add(seeded_client, ref, "Zealot", 2, name="Ann", target=3)
    run_id = _plan(seeded_client)
    c = _state()
    held = c.execute(
        "SELECT a.need_run, a.qty, i.type_id FROM index_run_item_order a "
        "JOIN index_run_item i USING (index_run_item_id) "
        "WHERE i.index_run_id = ? AND a.line_id = ? AND a.role = 'held'",
        (run_id, line_id),
    ).fetchall()
    chain_types = engine.pipeline_chain_types(c, ref)
    c.close()
    assert held and {row["need_run"] for row in held} == {3}
    # Every component only the Zealots use is held whole; one the Hulk
    # line also draws (its working stock) is not spare, so not claimed.
    assert {row["type_id"]: row["qty"] for row in held} == {
        t: q for t, q in inputs.items()
        if ref.blueprint_for_product(t) is not None and t not in chain_types
    }
    assert "not on the run yet" not in _text(seeded_client.get("/orders"))
    chain = _text(seeded_client.get(f"/runs/{run_id}?view=chain"))
    assert "order: Ann" in chain
    assert "of the spare stock kept for it until index 3" in chain
    # Held stock is neither a job nor a purchase of this run: its tag
    # stays off the Industry Jobs and Buy rows.
    from magoo import web

    c = _state()
    tags = web._order_tags(c, run_id)
    c.close()
    for row in held:
        (tag,) = tags[row["type_id"]]
        assert (tag["order"], tag["jobs"], tag["buys"]) == ("Ann", False, False)
        assert tag["words"].endswith("kept for it until index 3")
