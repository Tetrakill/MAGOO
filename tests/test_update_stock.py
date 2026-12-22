"""▶ Update stock and Re-Plan @ Today's $$$ (user ruling 2026-12-11).

The open run has two buttons where it had ▶ Re-plan:

* ▶ Update stock (POST /run, mode=stock) re-plans it in place against the
  stored ESI snapshot with every DECISION taken at the prices the run was
  last decided at — the saved price set (store.index_run_price_set through
  engine.with_price_inputs) — so stock that landed is counted and nothing
  is re-decided, while what is still to buy is filled at today's book
  (plan_index_run's fill_snapshot).
* Re-Plan @ Today's $$$ (POST /run, mode=prices, the route's default)
  decides everything again at today's prices and saves them. Its button
  opens a pop-up fed by GET /run/preview, which plans with persist=False
  and writes nothing.

The user's complaint this answers: a re-plan before an install session
flipped build / buy and route choices on price noise and listed new
purchases for a plan already bought for. Every test drives the real
routes over the seeded app.
"""

import html as html_mod
import json
import sqlite3
from dataclasses import fields

import pytest

from magoo import config, engine, store
from magoo.web import _replan_diff


def _state():
    c = sqlite3.connect(config.DB_PATH)
    c.row_factory = sqlite3.Row
    return c


def _plan(client, mode=None) -> str:
    """POST /run (with `mode` when given) and return the page it lands on."""
    data = {"mode": mode} if mode else None
    resp = client.post("/run", data=data, follow_redirects=True)
    assert resp.status_code == 200
    return html_mod.unescape(resp.get_data(as_text=True))


def _rows(c) -> dict[int, sqlite3.Row]:
    run_id = c.execute(
        "SELECT index_run_id FROM index_run ORDER BY run_number DESC LIMIT 1"
    ).fetchone()[0]
    return {
        row["type_id"]: row
        for row in c.execute(
            "SELECT * FROM index_run_item WHERE index_run_id = ?", (run_id,)
        )
    }


_DECISION_COLUMNS = (
    "recommended_action", "jobs_allocated", "runs_allocated",
    "recommended_build_qty", "recommended_buy_qty", "market_buy_qty",
    "deficit_qty", "target_stock_qty",
)


def _decisions(rows) -> dict[int, tuple]:
    return {t: tuple(row[k] for k in _DECISION_COLUMNS) for t, row in rows.items()}


def _set_price(c, type_id: int, price: float) -> None:
    c.execute("UPDATE market_price SET price = ? WHERE type_id = ?", (price, type_id))
    c.commit()


def _price(c, type_id: int) -> float:
    return c.execute(
        "SELECT price FROM market_price WHERE type_id = ?", (type_id,)
    ).fetchone()[0]


def _a_built_intermediate(rows, ref) -> int:
    """A built, non-final stage whose own inputs the plan buys — crashing
    its market price flips it to 'buy' at today's prices."""
    hulk = ref.type_id("Hulk")
    built = [
        row for t, row in rows.items()
        if row["recommended_action"] == "build" and t != hulk
        and row["alchemy_for_type_id"] is None
    ]
    assert built, "the seeded Hulk plan builds its intermediates"
    return max(built, key=lambda row: (row["depth"], row["type_id"]))["type_id"]


def _price_set(c, run_id=None):
    row = c.execute(
        "SELECT * FROM index_run_price_set"
        + (" WHERE index_run_id = ?" if run_id is not None else ""),
        (run_id,) if run_id is not None else (),
    ).fetchone()
    return row


# --- the two buttons ------------------------------------------------------------


def test_update_stock_keeps_every_decision_when_prices_move(seeded_client, ref):
    """Plan, then crash the market price of a stage the plan builds — at
    today's prices buying it wins. ▶ Update stock leaves the plan exactly
    as it was; Re-Plan @ Today's $$$ flips the stage to 'buy' and saves
    the new prices, which the next ▶ Update stock then keeps."""
    assert "index run 1 planned" in _plan(seeded_client)
    c = _state()
    before = _rows(c)
    stage = _a_built_intermediate(before, ref)
    assert _price_set(c)["run_number"] == 1
    _set_price(c, stage, _price(c, stage) / 1000.0)

    flash = _plan(seeded_client, "stock")
    assert "index run 1: stock updated — its decisions stand as priced" in flash
    assert "what is left to buy is filled at today's book" in flash
    kept = _rows(c)
    assert kept[stage]["recommended_action"] == "build"
    assert _decisions(kept) == _decisions(before)

    flash = _plan(seeded_client, "prices")
    assert "index run 1 re-planned in place at today's prices" in flash
    flipped = _rows(c)
    assert flipped[stage]["recommended_action"] == "buy"
    assert flipped[stage]["recommended_buy_qty"] > 0 and not flipped[stage]["jobs_allocated"]
    assert _decisions(flipped) != _decisions(before)

    # The re-plan's prices are the run's saved set now: Update stock keeps
    # the flip even with the price put back.
    _set_price(c, stage, _price(c, stage) * 1000.0)
    _plan(seeded_client, "stock")
    assert _decisions(_rows(c)) == _decisions(flipped)
    # ... and a bare POST /run is the route's old behaviour: today's prices.
    _plan(seeded_client)
    assert _rows(c)[stage]["recommended_action"] == "build"
    c.close()


def test_update_stock_counts_stock_that_landed_and_decides_nothing(seeded_client, ref):
    """The reason for the button: a purchase that reached the hangar comes
    off the buy list while the decisions — here against a price move that
    would flip one — stay as they were."""
    _plan(seeded_client)
    c = _state()
    before = _rows(c)
    stage = _a_built_intermediate(before, ref)
    raw = max(
        (row for row in before.values() if row["recommended_action"] == "buy"),
        key=lambda row: row["recommended_buy_qty"],
    )
    landed = raw["recommended_buy_qty"]
    assert landed > 0
    store.save_esi_snapshot(c, {raw["type_id"]: landed}, {}, {}, 0.0, 0.0)
    _set_price(c, stage, _price(c, stage) / 1000.0)

    _plan(seeded_client, "stock")
    after = _rows(c)
    assert after[raw["type_id"]]["on_hand_qty"] == landed
    assert after[raw["type_id"]]["recommended_buy_qty"] == 0
    assert after[stage]["recommended_action"] == "build"
    changed = {
        t for t in before
        if _decisions(before)[t][:4] != _decisions(after).get(t, ())[:4]
    }
    assert changed <= {raw["type_id"]}  # nothing else was re-decided
    c.close()


def test_what_is_left_to_buy_is_priced_at_todays_book(seeded_client, ref):
    """Only the decisions are frozen: a raw the plan still buys shows
    today's quote after ▶ Update stock (Phase 7.5 fills on the live book),
    and the quantities do not move."""
    _plan(seeded_client)
    c = _state()
    before = _rows(c)
    raw = max(
        (row for row in before.values()
         if row["recommended_action"] == "buy" and row["price_snapshot"]),
        key=lambda row: row["recommended_buy_qty"],
    )
    today = raw["price_snapshot"] * 1.25
    _set_price(c, raw["type_id"], today)
    # The book the fill walks: one Jita rung at today's price, deep enough
    # for the whole purchase (a type with no ladder keeps its single quote).
    c.execute(
        "INSERT INTO hub_sell_order (region_id, type_id, price, volume_remain) "
        "VALUES (?, ?, ?, ?)",
        (store.get_settings(c).price_region_id, raw["type_id"], today,
         raw["recommended_buy_qty"] * 10),
    )
    c.commit()
    _plan(seeded_client, "stock")
    after = _rows(c)
    assert after[raw["type_id"]]["price_snapshot"] == pytest.approx(today)
    assert after[raw["type_id"]]["hub_fill_price"] == pytest.approx(today)
    assert _decisions(after) == _decisions(before)
    # The decision prices themselves did not move: the saved set still
    # holds the price the run was decided at.
    saved = json.loads(_price_set(c)["payload"])
    assert saved["prices"][str(raw["type_id"])] == pytest.approx(raw["price_snapshot"])
    c.close()


# --- the saved price set ------------------------------------------------------------


def test_every_plan_at_todays_prices_saves_its_set_and_a_discard_drops_it(seeded_client):
    _plan(seeded_client)
    c = _state()
    first = _price_set(c)
    run = c.execute("SELECT * FROM index_run").fetchone()
    assert (first["index_run_id"], first["run_number"]) == (run["index_run_id"], 1)
    assert first["run_opened"] == run["opened_at"]
    payload = json.loads(first["payload"])
    assert payload["v"] == 1 and payload["prices"]
    # An Update stock that changed no price leaves the set and its date alone.
    c.execute("UPDATE index_run_price_set SET priced_at = '2026-01-01 00:00:00'")
    c.commit()
    _plan(seeded_client, "stock")
    assert _price_set(c)["priced_at"] == "2026-01-01 00:00:00"
    assert store.run_priced_at(c, run["index_run_id"]) == "2026-01-01 00:00:00"
    # Re-Plan @ Today's $$$ re-dates it.
    _plan(seeded_client, "prices")
    assert _price_set(c)["priced_at"] > "2026-01-01 00:00:00"
    resp = seeded_client.post(f"/runs/{run['index_run_id']}/delete", follow_redirects=True)
    assert resp.status_code == 200
    assert _price_set(c) is None
    c.close()


def test_a_run_with_no_saved_set_is_decided_at_todays_prices_once(seeded_client, ref):
    """A run planned before the table existed: its first ▶ Update stock
    has nothing to hold the decisions to — it decides at today's prices,
    says so, and saves them; the second holds."""
    _plan(seeded_client)
    c = _state()
    stage = _a_built_intermediate(_rows(c), ref)
    c.execute("DELETE FROM index_run_price_set")
    c.commit()
    page = html_mod.unescape(seeded_client.get("/runs").get_data(as_text=True))
    assert "this run has no saved prices yet" in page
    _set_price(c, stage, _price(c, stage) / 1000.0)
    flash = _plan(seeded_client, "stock")
    assert "index run 1 had no saved prices — decided at today's" in flash
    assert "▶ Update stock keeps these decisions from now on" in flash
    assert _rows(c)[stage]["recommended_action"] == "buy"
    assert _price_set(c) is not None
    _set_price(c, stage, _price(c, stage) * 1000.0)
    assert "stock updated — its decisions stand as priced" in _plan(seeded_client, "stock")
    assert _rows(c)[stage]["recommended_action"] == "buy"
    c.close()


@pytest.mark.parametrize("tamper", [
    "UPDATE index_run_price_set SET run_number = run_number + 1",
    "UPDATE index_run_price_set SET run_opened = '2020-01-01 00:00:00'",
    "UPDATE index_run_price_set SET payload = 'not json'",
    "UPDATE index_run_price_set SET payload = '{\"v\": 99}'",
])
def test_a_set_that_is_not_this_runs_or_not_readable_is_never_used(
    seeded_client, ref, tamper,
):
    """index_run_id is reused when the newest run is discarded and the
    next planned: a set stamped with another run's number or opening must
    not price this one, and neither may a document the build cannot read.
    Update stock then decides at today's prices and says so."""
    _plan(seeded_client)
    c = _state()
    stage = _a_built_intermediate(_rows(c), ref)
    c.execute(tamper)
    c.commit()
    _set_price(c, stage, _price(c, stage) / 1000.0)
    flash = _plan(seeded_client, "stock")
    assert "had no saved prices — decided at today's" in flash
    assert _rows(c)[stage]["recommended_action"] == "buy"
    fresh = _price_set(c)
    run = c.execute("SELECT * FROM index_run").fetchone()
    assert (fresh["run_number"], fresh["run_opened"]) == (run["run_number"], run["opened_at"])
    assert json.loads(fresh["payload"])["v"] == 1
    c.close()


def test_a_type_the_set_never_priced_takes_todays_price_and_joins_the_set(seeded_client, ref):
    """A pipeline added, or an input with no quote when the run was
    decided: the saved set knows nothing about it, so today's price
    stands in — counted in the flash — and the merged set is saved back
    under its ORIGINAL decision time."""
    _plan(seeded_client)
    c = _state()
    rows = _rows(c)
    raw = max(
        (row for row in rows.values() if row["recommended_action"] == "buy"),
        key=lambda row: row["recommended_buy_qty"],
    )["type_id"]
    saved = json.loads(_price_set(c)["payload"])
    for name in ("prices", "adjusted_prices", "hub_prices", "buy_venue",
                 "structure_units_cheaper", "structure_prices"):
        saved[name].pop(str(raw), None)
    c.execute(
        "UPDATE index_run_price_set SET payload = ?, priced_at = '2026-01-01 00:00:00'",
        (json.dumps(saved),),
    )
    c.commit()
    _set_price(c, raw, 123.0)
    flash = _plan(seeded_client, "stock")
    assert "1 item it had no price for took today's" in flash
    again = _price_set(c)
    assert json.loads(again["payload"])["prices"][str(raw)] == 123.0
    assert again["priced_at"] == "2026-01-01 00:00:00"
    # Frozen from now on: a later move of that price changes no decision price.
    _set_price(c, raw, 456.0)
    flash = _plan(seeded_client, "stock")
    assert "took today's" not in flash
    assert json.loads(_price_set(c)["payload"])["prices"][str(raw)] == 123.0
    c.close()


def test_only_the_two_newest_runs_keep_a_price_set(seeded_client):
    _plan(seeded_client)
    c = _state()
    for number in (2, 3):
        run_id = c.execute(
            "SELECT index_run_id FROM index_run ORDER BY run_number DESC LIMIT 1"
        ).fetchone()[0]
        assert seeded_client.post(f"/runs/{run_id}/complete").status_code == 302
        assert f"index run {number} planned" in _plan(seeded_client)
    kept = [row[0] for row in c.execute(
        "SELECT run_number FROM index_run_price_set ORDER BY run_number"
    )]
    assert kept == [2, 3] and store.PRICE_SETS_KEPT == 2
    c.close()


# --- a row the plan splits between the market and its own jobs ------------------------------


_SPLIT_COLUMNS = ("recommended_action", "market_buy_qty", "recommended_buy_qty",
                  "recommended_build_qty", "jobs_allocated")


def _split_world(client, ref, cheap_of=(1, 3)):
    """Run 1 decided with ONE row split by the fill-aware rule: a built
    manufacturing stage gets a Jita book of one cheap rung (a third of
    its need — `cheap_of`, as a fraction — far below its build cost) and
    a deep dear one, so the plan buys the cheap part and builds the
    rest. Returns (connection, type id, cheap units, the cheap price,
    the decided row)."""
    _plan(client)
    c = _state()
    rows = _rows(c)
    hulk = ref.type_id("Hulk")
    stage = max(
        (row for t, row in rows.items()
         if row["recommended_action"] == "build" and t != hulk and row["activity_id"] == 1
         and row["alchemy_for_type_id"] is None and row["unit_chain_cost"]
         and "Fuel Block" not in ref.type_info(t).name
         and row["total_runs_needed"] * row["portion_size"] >= 30),
        key=lambda row: row["total_runs_needed"] * row["portion_size"],
    )
    type_id = stage["type_id"]
    units = stage["total_runs_needed"] * stage["portion_size"]
    cheap_units = units * cheap_of[0] // cheap_of[1]
    cheap = stage["unit_chain_cost"] * 0.2
    region = store.get_settings(c).price_region_id
    c.executemany(
        "INSERT INTO hub_sell_order (region_id, type_id, price, volume_remain) VALUES (?, ?, ?, ?)",
        [(region, type_id, cheap, cheap_units), (region, type_id, stage["price_snapshot"], units * 100)],
    )
    c.commit()
    _plan(client, "prices")
    decided = _rows(c)[type_id]
    assert decided["recommended_action"] == "both"
    assert decided["market_buy_qty"] == decided["recommended_buy_qty"] == cheap_units
    assert decided["recommended_build_qty"] >= units - cheap_units and decided["jobs_allocated"] > 0
    saved = json.loads(_price_set(c)["payload"])
    assert saved["splits"] == {str(type_id): [cheap_units, units - cheap_units, 0]}
    # Nothing changed, nothing moves: an Update stock straight after the
    # decision reproduces the split to the unit (the cap is taken against
    # the exact build share, not the jobs' rounded output).
    _plan(client, "stock")
    assert _figures(_rows(c)[type_id]) == _figures(decided)
    return c, type_id, cheap_units, cheap, decided


def _figures(row) -> tuple:
    return tuple(row[k] for k in _SPLIT_COLUMNS)


def test_update_stock_never_buys_again_the_cheap_orders_a_split_row_already_took(
    seeded_client, ref,
):
    """Review 2026-12-11. The saved Jita book still holds the cheap rung
    this cycle's own purchase took. Walked again over the smaller
    deficit, ▶ Update stock listed the same units a second time and cut
    the jobs — and after that purchase landed too, flipped the row to
    'buy' outright, filled far above the build cost. The decided build
    stands instead: once the bought third is in the hangar, nothing more
    is bought and the jobs are the decided ones, press after press."""
    c, type_id, cheap_units, cheap, decided = _split_world(seeded_client, ref)
    # The cheap rung is bought: it lands, and it is gone from today's book.
    store.save_esi_snapshot(c, {type_id: cheap_units}, {}, {}, 0.0, 0.0)
    c.execute("DELETE FROM hub_sell_order WHERE type_id = ? AND price = ?", (type_id, cheap))
    c.commit()
    for _press in range(3):
        assert "stock updated" in _plan(seeded_client, "stock")
        row = _rows(c)[type_id]
        assert row["on_hand_qty"] == cheap_units
        assert (row["recommended_action"], row["market_buy_qty"], row["recommended_buy_qty"]) == (
            "build", 0, 0,
        )
        assert (row["recommended_build_qty"], row["jobs_allocated"]) == (
            decided["recommended_build_qty"], decided["jobs_allocated"],
        )
    # Re-Plan @ Today's $$$ reads the real book and agrees.
    _plan(seeded_client, "prices")
    assert _figures(_rows(c)[type_id]) == _figures(row)
    c.close()


def test_a_split_rows_purchase_still_in_transit_is_relisted_not_built(seeded_client, ref):
    """The other half of the rule: until the bought third reaches a
    tracked hangar the row stands exactly as decided — the purchase is
    listed again (the known in-transit limit), and no extra job is
    planned to make up for it, whatever today's book holds."""
    c, type_id, _cheap_units, cheap, decided = _split_world(seeded_client, ref)
    c.execute("DELETE FROM hub_sell_order WHERE type_id = ? AND price = ?", (type_id, cheap))
    c.commit()
    _plan(seeded_client, "stock")
    assert _figures(_rows(c)[type_id]) == _figures(decided)
    c.close()


def test_a_split_rows_jobs_installed_leave_only_its_purchase(seeded_client, ref):
    """The decided build counts what this cycle installed of it: with the
    row's jobs running and the bought third not landed yet, ▶ Update
    stock lists that third to buy and plans no second set of jobs."""
    c, type_id, cheap_units, _cheap, decided = _split_world(seeded_client, ref)
    built = decided["recommended_build_qty"]
    c.execute("UPDATE index_run SET opened_at = '2026-01-01 00:00:00'")
    c.execute("UPDATE index_run_price_set SET run_opened = '2026-01-01 00:00:00'")
    c.commit()
    store.save_esi_snapshot(
        c, {}, {type_id: built}, {}, 0.0, 0.0,
        job_starts={type_id: [["2026-06-01T00:00:00Z", built]]},
    )
    _plan(seeded_client, "stock")
    row = _rows(c)[type_id]
    assert (row["in_progress_qty"], row["installed_qty"]) == (built, built)
    assert row["jobs_allocated"] == 0 and row["recommended_build_qty"] == 0
    assert 0 < row["recommended_buy_qty"] <= cheap_units
    c.close()


def test_a_split_row_that_buys_more_than_it_builds_is_not_bought_again(seeded_client, ref):
    """Third check of the special-order review (2026-12-19), in the rule
    as shipped: the cheap units the cycle's purchases took were counted
    over TODAY's deficit. On a row whose bought share exceeds its build
    share the deficit, once the whole purchase has landed, is the build
    share alone — so only that many cheap units were skipped, the walk
    found as many "new" ones behind them, bought those and dropped the
    build (Capital Sensor Cluster, 134 bought and 18 to build: 18 more
    bought, none built). The decided build stands, press after press —
    and so it does on any row that was over-bought."""
    c, type_id, cheap_units, _cheap, decided = _split_world(
        seeded_client, ref, cheap_of=(2, 3)
    )
    build = decided["total_runs_needed"] * decided["portion_size"]
    assert cheap_units > build > 0
    store.save_esi_snapshot(c, {type_id: cheap_units}, {}, {}, 0.0, 0.0)
    c.commit()
    for _press in range(3):
        assert "stock updated" in _plan(seeded_client, "stock")
        row = _rows(c)[type_id]
        assert (row["recommended_action"], row["market_buy_qty"], row["recommended_buy_qty"]) == (
            "build", 0, 0,
        )
        assert (row["recommended_build_qty"], row["jobs_allocated"]) == (
            decided["recommended_build_qty"], decided["jobs_allocated"],
        )
    # Half the build share bought on top of the list: still nothing more
    # to buy, and the jobs are sized for what is left.
    store.save_esi_snapshot(c, {type_id: cheap_units + build // 2}, {}, {}, 0.0, 0.0)
    c.commit()
    _plan(seeded_client, "stock")
    row = _rows(c)[type_id]
    assert (row["market_buy_qty"], row["recommended_buy_qty"]) == (0, 0)
    assert 0 < row["recommended_build_qty"] <= decided["recommended_build_qty"]
    c.close()


def test_a_row_first_split_by_update_stock_keeps_that_split(seeded_client, ref):
    """Third check of the special-order review (2026-12-19). A row with
    no split on record — bought outright when the run was decided, or
    not in the plan at all — that ▶ Update stock splits (its need
    outgrew the book's cheap units: a line raised, a special order
    added) was decided at that press, at the run's saved prices. With
    nothing recorded the saved book was walked from the top at every
    later press, so each purchase that landed was found there again and
    took a unit off the BUILD (Capital Capacitor Battery under the
    user's orders: 233 to buy and 227 to build, 123 still asked after
    337 were bought, none built). The split joins the run's price set
    and is kept like the ones made when the run was decided."""
    _plan(seeded_client)
    c = _state()
    rows = _rows(c)
    hulk = ref.type_id("Hulk")
    stage = max(
        (row for t, row in rows.items()
         if row["recommended_action"] == "build" and t != hulk and row["activity_id"] == 1
         and row["alchemy_for_type_id"] is None and row["unit_chain_cost"]
         and "Fuel Block" not in ref.type_info(t).name
         and row["total_runs_needed"] * row["portion_size"] >= 30),
        key=lambda row: row["total_runs_needed"] * row["portion_size"],
    )
    type_id = stage["type_id"]
    units = stage["total_runs_needed"] * stage["portion_size"]
    cheap_units, cheap = units * 2, stage["unit_chain_cost"] * 0.2
    region = store.get_settings(c).price_region_id
    c.executemany(
        "INSERT INTO hub_sell_order (region_id, type_id, price, volume_remain) VALUES (?, ?, ?, ?)",
        [(region, type_id, cheap, cheap_units), (region, type_id, stage["price_snapshot"], units * 100)],
    )
    c.commit()
    _plan(seeded_client, "prices")
    decided = _rows(c)[type_id]
    assert (decided["recommended_action"], decided["recommended_build_qty"]) == ("buy", 0)
    assert str(type_id) not in json.loads(_price_set(c)["payload"])["splits"]

    # The line is raised: the row needs more than the cheap rung holds.
    c.execute("UPDATE pipeline SET output_qty_per_run = output_qty_per_run * 4")
    c.commit()
    _plan(seeded_client, "stock")
    split = _rows(c)[type_id]
    assert split["recommended_action"] == "both"
    assert split["market_buy_qty"] == cheap_units and split["recommended_build_qty"] > 0
    build = split["total_runs_needed"] * split["portion_size"]
    saved = json.loads(_price_set(c)["payload"])["splits"]
    assert saved[str(type_id)][0] == cheap_units and saved[str(type_id)][1] > 0

    # The cheap units are bought and land.
    store.save_esi_snapshot(c, {type_id: cheap_units}, {}, {}, 0.0, 0.0)
    c.commit()
    for _press in range(2):
        _plan(seeded_client, "stock")
        row = _rows(c)[type_id]
        assert (row["market_buy_qty"], row["recommended_buy_qty"]) == (0, 0)
        assert row["total_runs_needed"] * row["portion_size"] == build
        assert json.loads(_price_set(c)["payload"])["splits"][str(type_id)] == saved[str(type_id)]
    c.close()


def test_a_plan_and_its_price_set_land_in_one_transaction(seeded_client, ref, monkeypatch):
    """Review 2026-12-11: the set was saved after the plan committed, so
    a save that failed left the PREVIOUS prices stamped on a run decided
    at today's — and the next ▶ Update stock quietly undid the re-plan.
    They are one write now: a failure keeps the old plan and the old set
    together, and says the re-plan failed."""
    _plan(seeded_client)
    c = _state()
    before = _rows(c)
    stage = _a_built_intermediate(before, ref)
    old_set = tuple(_price_set(c))
    _set_price(c, stage, _price(c, stage) / 1000.0)

    def locked(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    write = store.write_run_price_set
    monkeypatch.setattr(store, "write_run_price_set", locked)
    flash = _plan(seeded_client, "prices")
    assert "re-plan failed (database is locked) — the open run keeps its previous plan" in flash
    assert _decisions(_rows(c)) == _decisions(before)
    assert tuple(_price_set(c)) == old_set
    # Put the one function back — never monkeypatch.undo(): it would also
    # undo the fixture's database redirection for the rest of the test.
    monkeypatch.setattr(store, "write_run_price_set", write)
    # ... so ▶ Update stock still holds the run to the decisions on the page.
    _plan(seeded_client, "stock")
    assert _rows(c)[stage]["recommended_action"] == "build"
    # And when it does land, both are new.
    _plan(seeded_client, "prices")
    assert _rows(c)[stage]["recommended_action"] == "buy"
    assert tuple(_price_set(c)) != old_set
    c.close()


# --- the pop-up ----------------------------------------------------------------------


def _dump(c) -> list[str]:
    return list(c.iterdump())


def test_the_preview_writes_nothing_and_lists_what_todays_prices_would_change(
    seeded_client, ref,
):
    _plan(seeded_client)
    c = _state()
    stage = _a_built_intermediate(_rows(c), ref)
    name = ref.type_info(stage).name
    same = html_mod.unescape(seeded_client.get("/run/preview").get_data(as_text=True))
    assert "Today's prices change nothing" in same
    assert 'name="mode" value="prices"' in same and "Keep current plan" in same

    _set_price(c, stage, _price(c, stage) / 1000.0)
    before = _dump(c)
    resp = seeded_client.get("/run/preview")
    assert resp.status_code == 200
    assert _dump(c) == before  # no plan, no price set, no purchase pass was written
    fragment = html_mod.unescape(resp.get_data(as_text=True))
    flat = " ".join(fragment.split())
    assert "Re-Plan @ Today's $$$" in flat and "run 1" in flat
    assert "Nothing changes until you press Apply" in flat
    assert "Today's prices change nothing" not in flat
    assert "New purchases" in flat and "Decisions that change" in flat
    decisions = flat[flat.index("Decisions that change"):]
    assert f"<td>{name}</td> <td>build</td> <td>buy</td>" in decisions
    assert "buying is" in decisions and "/unit cheaper" in decisions
    added = flat[flat.index("<h3", flat.index("New purchases</span>")):]
    assert name in added[:added.index("</table>")]
    # Apply is the POST the fragment carries.
    assert 'action="/run"' in fragment and 'name="mode" value="prices"' in fragment
    _plan(seeded_client, "prices")
    assert _rows(c)[stage]["recommended_action"] == "buy"
    after = html_mod.unescape(seeded_client.get("/run/preview").get_data(as_text=True))
    assert "Today's prices change nothing" in after
    c.close()


def test_the_preview_says_when_the_plan_on_the_page_is_behind_the_newest_esi_update(
    seeded_client,
):
    _plan(seeded_client)
    fragment = html_mod.unescape(seeded_client.get("/run/preview").get_data(as_text=True))
    assert "stock not counted yet" not in fragment
    c = _state()
    c.execute("UPDATE index_run SET planned_start = '2026-01-01 00:00:00'")
    c.commit()
    c.close()
    flat = " ".join(html_mod.unescape(
        seeded_client.get("/run/preview").get_data(as_text=True)
    ).split())
    assert "stock not counted yet" in flat
    assert "press ▶ Update stock first for a like-for-like comparison" in flat


def test_the_preview_says_why_it_cannot_run(seeded_client):
    fragment = html_mod.unescape(seeded_client.get("/run/preview").get_data(as_text=True))
    assert "no run is open" in fragment and "Nothing was changed" in fragment
    assert 'name="mode"' not in fragment


def test_the_open_run_draws_both_buttons_and_the_dialog(seeded_client):
    page = html_mod.unescape(seeded_client.get("/runs").get_data(as_text=True))
    assert "▶ Plan index run</button>" in page
    assert "Update stock" not in page and 'id="replan"' not in page
    _plan(seeded_client)
    for path in ("/runs", "/", "/runs/1", "/runs/1?view=buy"):
        page = html_mod.unescape(seeded_client.get(path).get_data(as_text=True))
        assert "▶ Update stock</button>" in page, path
        assert "Re-Plan @ Today's $$$</button>" in page, path
        assert 'name="mode" value="stock"' in page, path
        assert '<dialog id="replan"' in page and '"/run/preview"' in page, path
        assert "▶ Plan index run</button>" not in page, path
        assert "it does not pull ESI" in page, path


# --- the engine seams -------------------------------------------------------------------


def _snapshot(**overrides) -> engine.Snapshot:
    base = dict(
        on_hand={34: 5}, in_progress={35: 2}, slots_available={1: 10, 11: 20},
        prices={34: 4.0, 35: 9.5, 36: 70.0},
        adjusted_prices={34: 3.9, 35: 9.0},
        region_wide={36},
        buy_venue={35: store.BUY_VENUE_STRUCTURE},
        structure_units_cheaper={35: 1000},
        sell_ladders={
            store.BUY_VENUE_HUB: {34: [(4.0, 100, 1), (4.2, 50, 1)]},
            store.BUY_VENUE_STRUCTURE: {35: [(9.5, 1000)]},
        },
        hub_prices={34: 4.0, 35: 10.0},
        structure_prices={35: 9.5},
        sell_quotes={999: 1e9},
        fetched_at="2026-12-01 00:00:00",
    )
    base.update(overrides)
    return engine.Snapshot(**base)


def test_a_saved_set_round_trips_to_the_same_price_side():
    live = _snapshot()
    saved = json.loads(json.dumps(engine.price_inputs(live)))
    back, gaps = engine.with_price_inputs(live, saved)
    assert gaps == 0
    for f in fields(engine.Snapshot):
        assert getattr(back, f.name) == getattr(live, f.name), f.name


def test_the_saved_set_wins_per_type_and_todays_prices_fill_what_it_never_priced():
    saved = json.loads(json.dumps(engine.price_inputs(_snapshot())))
    today = _snapshot(
        on_hand={34: 500},                       # stock is today's, always
        prices={34: 8.0, 35: 1.0, 36: 7.0, 37: 55.0},
        adjusted_prices={34: 7.0, 35: 1.0, 36: 6.0, 37: 50.0},
        region_wide={34, 37},
        buy_venue={34: store.BUY_VENUE_STRUCTURE, 37: store.BUY_VENUE_STRUCTURE},
        structure_units_cheaper={34: 5, 37: 9},
        sell_ladders={
            store.BUY_VENUE_HUB: {34: [(8.0, 1, 1)], 36: [(7.0, 3, 1)], 37: [(55.0, 9, 1)]},
        },
        hub_prices={34: 8.0, 36: 7.0, 37: 55.0},
        structure_prices={34: 7.5},
        sell_quotes={999: 5.0, 1000: 6.0},
    )
    decision, gaps = engine.with_price_inputs(today, saved)
    assert gaps == 2  # type 37 is new, and final 1000 had no saved sell quote
    assert decision.on_hand == {34: 500} and decision.fetched_at == today.fetched_at
    assert decision.prices == {34: 4.0, 35: 9.5, 36: 70.0, 37: 55.0}
    # A field the set lacks for a type it priced stays absent — never today's.
    assert decision.adjusted_prices == {34: 3.9, 35: 9.0, 37: 50.0}
    assert decision.region_wide == {36, 37}
    assert decision.buy_venue == {35: store.BUY_VENUE_STRUCTURE, 37: store.BUY_VENUE_STRUCTURE}
    assert decision.structure_units_cheaper == {35: 1000, 37: 9}
    assert decision.hub_prices == {34: 4.0, 35: 10.0, 37: 55.0}
    assert decision.structure_prices == {35: 9.5}
    assert decision.sell_ladders == {
        store.BUY_VENUE_HUB: {34: [(4.0, 100, 1), (4.2, 50, 1)], 37: [(55.0, 9, 1)]},
        store.BUY_VENUE_STRUCTURE: {35: [(9.5, 1000)]},
    }
    assert decision.sell_quotes == {999: 1e9, 1000: 6.0}
    with pytest.raises(ValueError):
        engine.with_price_inputs(today, {"v": 2})
    with pytest.raises(ValueError):
        engine.with_price_inputs(today, [])
    # A v1 document of the wrong shape is unreadable too — never a 500.
    for broken in ({"v": 1, "prices": [1, 2]}, {"v": 1, "prices": {"x": 1.0}},
                   {"v": 1, "splits": {"34": [1, 2]}}, {"v": 1, "sell_ladders": {"hub": 5}}):
        with pytest.raises(ValueError):
            engine.with_price_inputs(today, broken)


def test_an_adjusted_price_the_set_recorded_never_floats():
    """CCP's adjusted prices (the install-fee basis) go by their own
    keys: one recorded for a type with NO market quote then still stands
    after the type gains a quote, and after CCP moves the figure."""
    then = _snapshot(prices={34: 4.0}, adjusted_prices={34: 3.9, 77: 12.0},
                     hub_prices={}, buy_venue={}, structure_units_cheaper={},
                     structure_prices={}, sell_ladders={}, region_wide=set())
    saved = json.loads(json.dumps(engine.price_inputs(then)))
    today = _snapshot(prices={34: 5.0, 77: 20.0}, adjusted_prices={34: 9.9, 77: 99.0, 78: 1.0},
                      hub_prices={}, buy_venue={}, structure_units_cheaper={},
                      structure_prices={}, sell_ladders={}, region_wide=set())
    decision, gaps = engine.with_price_inputs(today, saved)
    assert decision.adjusted_prices == {34: 3.9, 77: 12.0, 78: 1.0}
    assert decision.prices == {34: 4.0, 77: 20.0} and gaps == 1


def test_the_decided_splits_ride_the_set_and_come_back_on_the_snapshot():
    items = {
        # 100 bought, 195 left to build (jobs round that up to 200), 30 installed
        1: _item(1, market_buy_qty=100, split_build_units=195, total_runs_needed=20,
                 portion_size=10, installed_qty=30),
        2: _item(2, market_buy_qty=0, total_runs_needed=5, portion_size=1),      # built outright
        3: _item(3, market_buy_qty=50, total_runs_needed=0, portion_size=1),     # bought outright
        4: _item(4, market_buy_qty=9, split_build_units=3, total_runs_needed=3, portion_size=1,
                 alchemy_for_type_id=44),
    }
    assert engine.decided_splits(items) == {"1": [100, 195, 30]}
    saved = json.loads(json.dumps(engine.price_inputs(_snapshot(), items)))
    assert saved["splits"] == {"1": [100, 195, 30]}
    decision, _gaps = engine.with_price_inputs(_snapshot(), saved)
    assert decision.decided_splits == {1: (100, 195, 30)}
    # An Update stock that saves its set back keeps the splits it was decided with.
    assert engine.price_inputs(decision)["splits"] == {"1": [100, 195, 30]}
    assert engine.price_inputs(_snapshot())["splits"] == {}


# --- the pop-up's figures ------------------------------------------------------------------


class _Ref:
    class _Info:
        def __init__(self, name):
            self.name = name

    def type_info(self, type_id):
        return self._Info(f"type {type_id}")


def _item(type_id, **values) -> engine.PlanItem:
    item = engine.PlanItem(type_id=type_id, name=f"type {type_id}", item_class="other", depth=1)
    for key, value in values.items():
        setattr(item, key, value)
    return item


def _row(type_id, **values) -> dict:
    return {"type_id": type_id, **values}


def test_the_diff_counts_a_raw_at_its_whole_purchase_and_values_the_for_sale_jobs():
    current = [
        # a raw part-covered by compressed ore: 100 direct + 400 covered
        _row(1, recommended_buy_qty=100, compressed_covered_qty=400, price_snapshot=2.0,
             recommended_action="buy"),
        # the compressed ore itself is never a line
        _row(2, recommended_buy_qty=50, price_snapshot=900.0, compressed_outputs='{"1": 400}',
             recommended_action="buy"),
        _row(3, recommended_buy_qty=10, price_snapshot=5.0, recommended_action="buy"),
        _row(4, recommended_action="build", jobs_allocated=1),
        _row(5, recommended_action="buy", recommended_buy_qty=7, price_snapshot=1.0),
        # routes: 10 holds 4 chain jobs + 6 for sale; 11 none yet
        _row(10, alchemy_for_type_id=110, jobs_allocated=10, alchemy_profit_jobs=6,
             recommended_action="build"),
        _row(6, recommended_action=None),
    ]
    plan = engine.Plan(
        index_run_id=None, run_number=1,
        items={
            1: _item(1, recommended_buy_qty=700, price_snapshot=3.0, recommended_action="buy"),
            3: _item(3, recommended_buy_qty=4, recommended_action="buy"),  # no price today
            4: _item(4, recommended_action="buy", recommended_buy_qty=20, price_snapshot=10.0,
                     build_savings_per_unit=-2.5),
            5: _item(5, recommended_action="build", jobs_allocated=1, build_savings_per_unit=4.0),
            10: _item(10, alchemy_for_type_id=110, jobs_allocated=4, alchemy_profit_jobs=0,
                      recommended_action="build"),
            11: _item(11, alchemy_for_type_id=111, jobs_allocated=9, alchemy_profit_jobs=8,
                      recommended_action="build"),
            6: _item(6, recommended_action="build"),  # None -> build: stock, not a decision flip
        },
        alchemy_sale_candidates={
            10: {"profit_per_job": 80.0},
            11: {"profit_per_job": 120.0},
        },
    )
    diff = _replan_diff(_Ref(), current, plan)
    assert [(l["type_id"], l["now"], l["after"], l["isk"]) for l in diff["added"]] == [
        (1, 500, 700, 600.0), (4, 0, 20, 200.0),
    ]
    assert [(l["type_id"], l["now"], l["after"], l["isk"]) for l in diff["dropped"]] == [
        (3, 10, 4, 30.0),   # priced at the current row's price: the re-plan has none
        (5, 7, 0, 7.0),
    ]
    assert (diff["added_isk"], diff["dropped_isk"], diff["unpriced"]) == (800.0, 37.0, 0)
    assert [(f["type_id"], f["now"], f["after"], f["saving_per_unit"]) for f in diff["flips"]] == [
        (4, "build", "buy", -2.5), (5, "buy", "build", 4.0),
    ]
    assert [(l["type_id"], l["now"], l["after"], l["profit_per_job"]) for l in diff["for_sale"]] == [
        (10, 6, 0, 80.0), (11, 0, 8, 120.0),
    ]
    assert diff["for_sale_changed"]
    assert (diff["for_sale_now"], diff["for_sale_after"]) == (480.0, 960.0)
    # chain jobs: route 10 keeps its 4; route 11 gains 1
    assert [(l["type_id"], l["now"], l["after"]) for l in diff["chain_alchemy"]] == [(11, 0, 1)]
    assert not diff["unchanged"]

    # A route the tail could not price leaves the side that counts it unknown.
    plan.alchemy_sale_candidates = {11: {"profit_per_job": 120.0}}
    diff = _replan_diff(_Ref(), current, plan)
    assert diff["for_sale_now"] is None and diff["for_sale_after"] == 960.0

    same = engine.Plan(index_run_id=None, run_number=1, items={
        1: _item(1, recommended_buy_qty=500, price_snapshot=2.0, recommended_action="buy"),
    })
    diff = _replan_diff(_Ref(), [current[0]], same)
    assert diff["unchanged"] and diff["added"] == [] and diff["dropped"] == []
    assert diff["resourced"] == 1  # 400 of it came through compressed ore, now none does


def test_the_diff_reports_a_change_of_sourcing_no_purchase_line_shows():
    """Review 2026-12-11: the same 500 units of a raw, bought direct now
    and four-fifths through a new compressed ore after — one line at the
    same quantity, so the pop-up read "today's prices change nothing"."""
    current = [_row(1, recommended_buy_qty=500, price_snapshot=2.0, recommended_action="buy")]
    plan = engine.Plan(index_run_id=None, run_number=1, items={
        1: _item(1, recommended_buy_qty=100, compressed_covered_qty=400, price_snapshot=2.0,
                 recommended_action="buy"),
        2: _item(2, recommended_buy_qty=40, price_snapshot=900.0, compressed_outputs={1: 400},
                 recommended_action="buy"),
    })
    diff = _replan_diff(_Ref(), current, plan)
    assert diff["added"] == [] and diff["dropped"] == [] and diff["unchanged"]
    assert diff["resourced"] == 2  # the raw's covered share, and the ore row
    assert _replan_diff(_Ref(), current, engine.Plan(
        index_run_id=None, run_number=1,
        items={1: _item(1, recommended_buy_qty=500, price_snapshot=2.0, recommended_action="buy")},
    ))["resourced"] == 0
