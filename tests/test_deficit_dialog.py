"""The deficit dialog's own script, run.

One shared <dialog> explains every plan row's quantity from the row's
data-* attributes (magoo/templates/_deficit_dialog.html): the arithmetic
lives in JavaScript, where a Python test can only grep for strings — and
a row that stops summing, or a sentence that is no longer true, changes
no string (third check 2026-12-20). These tests run the template's
script in node with a stub document and read the rows it builds and the
sentence under them. Skipped where node is not installed.
"""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

import magoo

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node is not installed")

HARNESS = """
const els = {};
const el = id => els[id] || (els[id] = {
  textContent: "", children: [], appendChild(c) { this.children.push(c); }, showModal() {},
});
globalThis.document = {
  getElementById: el,
  createElement: () => ({
    textContent: "", children: [],
    appendChild(c) { this.children.push(c); }, append(...c) { this.children.push(...c); },
  }),
};
%s
const cases = JSON.parse(require("fs").readFileSync(0, "utf8"));
const out = {};
for (const [name, data] of Object.entries(cases)) {
  el("deficit-math").children = [];
  openDeficit({dataset: data});
  out[name] = {
    rows: el("deficit-math").children.map(tr => [
      tr.children[0].children.length ? tr.children[0].children[0].textContent
                                     : tr.children[0].textContent,
      tr.children[1].textContent,
    ]),
    answer: el("deficit-answer").textContent,
  };
}
process.stdout.write(JSON.stringify(out));
"""

BASE = {
    "name": "X", "type": "1", "need": "0", "buy": "0", "build": "0", "covered": "0",
    "alchemy": "0", "installed": "0", "held": "0", "order": "0", "orderhold": "0",
    "ships": "0", "orderdraw": "0", "requested": "", "wave": "",
}


def dialog(cases: dict) -> dict:
    """{case: {"rows": [[label, value], ...], "answer": text}} — the
    dialog as it would open on a button carrying each case's data."""
    template = (
        Path(magoo.__file__).parent / "templates" / "_deficit_dialog.html"
    ).read_text(encoding="utf-8")
    script = template[template.index("<script>") + 8:template.rindex("</script>")]
    script = re.sub(r"\{\{[^}]*\}\}", "/x", script)  # (the one Jinja expression: a URL)
    run = subprocess.run(
        [NODE, "-e", HARNESS % script],
        input=json.dumps(
            {name: {**BASE, **{k: str(v) for k, v in data.items()}}
             for name, data in cases.items()}
        ),
        capture_output=True, text=True, encoding="utf-8",
    )
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


def total(rows) -> int:
    """The rows as the equation they print: the first is the base, a
    row led by + or − adds or takes, the last (=) is the answer."""
    figure = lambda text: int(text.replace(",", ""))  # noqa: E731
    out = figure(rows[0][1])
    for label, value in rows[1:-1]:
        out += -figure(value) if label.startswith("−") else figure(value)
    return out


def test_a_final_an_order_holds_is_not_drawn_by_other_pipelines():
    """Second and third check (2026-12-20). The user's Archon row at
    index 5: the pipeline asks for 6, an order's Salvations need 18
    more held, and the 40 in jobs are another order's ships. The 18
    read "+ other pipelines' draw beyond free stock" on a hull no
    pipeline draws, and the sentence said stock on hand was not netted
    beside a hold that was."""
    seen = dialog({
        "hold": dict(kind="final", target=24, need=6, onhand=0, injobs=40, deficit=24,
                     build=24, requested=6, wave=6, orderhold=18, ships=40),
        "hold and a draw": dict(kind="final", target=28, need=10, onhand=0, injobs=0,
                                deficit=28, build=28, requested=6, wave=6, orderhold=18),
        "an order's draw": dict(kind="final", target=6, need=6, onhand=18, injobs=0,
                                deficit=24, build=24, requested=6, wave=6, ships=40,
                                orderdraw=1),
        "both draw": dict(kind="final", target=10, need=10, onhand=0, injobs=0,
                          deficit=30, build=30, requested=6, wave=6, orderdraw=1),
        "plain": dict(kind="final", target=6, need=6, onhand=3, injobs=0, deficit=6,
                      build=6, requested=6, wave=6),
        "installed": dict(kind="final", target=24, need=6, onhand=0, injobs=6, deficit=18,
                          build=18, requested=6, wave=6, installed=6, orderhold=18),
        "order installed": dict(kind="final", target=6, need=6, onhand=0, injobs=40,
                                deficit=6, build=6, requested=6, wave=46, order=40,
                                installed=40),
        "whole copies": dict(kind="final", target=6, need=6, onhand=0, injobs=8,
                             deficit=2, build=2, requested=6, wave=10, installed=8),
    })
    hold = seen["hold"]
    assert hold["rows"] == [
        ["requested this cycle", "6"],
        ["+ held for a special order's later job, beyond free stock", "18"],
        ["= to build", "24"],
    ]
    assert "is built on top" in hold["answer"]
    assert "other jobs" not in hold["answer"] and "pipelines' jobs draw" not in hold["answer"]
    assert "stock on hand is not netted" not in hold["answer"]
    assert (
        "40 of this item are set aside as open special orders' own hulls until those "
        "orders are marked delivered, on hand or in jobs: no job may draw them"
    ) in hold["answer"]
    assert "18 of the target are held for a special order's later job" in hold["answer"]

    # A hold, and another pipeline that draws the final (its cycle need
    # stands above the request): each is named for what it is.
    both = seen["hold and a draw"]
    assert both["rows"][1:3] == [
        ["+ held for a special order's later job, beyond free stock", "18"],
        ["+ other pipelines' draw beyond free stock", "4"],
    ]
    assert "the share other pipelines' jobs draw is netted" in both["answer"]
    assert "is built on top" in both["answer"]

    # The Archons an order's Salvations are built from this run: a
    # special order's jobs draw them, not another pipeline's — and of
    # the 40 set aside only 18 are still here (handed over, not marked).
    drawn = seen["an order's draw"]
    assert drawn["rows"][1] == ["+ special orders' draw beyond free stock", "18"]
    assert "the share special orders' jobs draw is netted" in drawn["answer"]
    assert "other pipelines" not in drawn["answer"]
    assert "— 18 of them on hand or in jobs, the rest no longer here:" in drawn["answer"]
    mixed = seen["both draw"]
    assert mixed["rows"][1] == [
        "+ other pipelines' and special orders' draw beyond free stock", "24"
    ]
    assert "the share other pipelines' and special orders' jobs draw is netted" in (
        mixed["answer"]
    )

    plain = seen["plain"]
    assert plain["rows"] == [["cycle quantity — finals always build", "6"]]
    assert plain["answer"].startswith(
        "Finals build the full cycle quantity every cycle, less what this cycle's own "
        "jobs already installed — stock on hand is not netted."
    )
    # (fourth check 2026-12-20: a wave above the request by an ORDER's
    # exact units is no whole-copy remainder; one above both is)
    assert "whole blueprint copies" not in seen["order installed"]["answer"]
    assert "whole blueprint copies" in seen["whole copies"]["answer"]
    done = seen["installed"]
    assert ["− already installed this cycle", "6"] in done["rows"]
    assert "Final jobs started since this buying cycle opened" in done["answer"]
    assert "is built on top" in done["answer"] and "Other" not in done["answer"]
    for case in ("hold", "hold and a draw", "an order's draw", "both draw", "installed"):
        rows = seen[case]["rows"]
        assert total(rows) == int(rows[-1][1]), case


def test_a_rows_stock_names_the_orders_hulls_standing_in_it():
    """An open order's hulls on a row are no stock of the row: its
    deficit is sized without them — a stage's, and a hull's the
    pipelines buy — and the rows say so and still add up. Ships beyond
    what the row holds (handed over, the order not marked) are capped at
    what is there."""
    seen = dialog({
        "stage": dict(kind="build", target=4, need=3, onhand=2, injobs=0, deficit=7,
                      build=7, ships=2),
        "stage, gone": dict(kind="build", target=4, need=3, onhand=2, injobs=0, deficit=7,
                            build=7, ships=5),
        "stage, none": dict(kind="build", target=4, need=3, onhand=2, injobs=0, deficit=5,
                            build=5),
        "bought": dict(kind="raw", target=10, onhand=5, injobs=0, deficit=10, buy=10,
                       ships=5),
        "bought, none": dict(kind="raw", target=10, onhand=5, injobs=0, deficit=5, buy=5),
    })
    stage = seen["stage"]["rows"]
    assert stage == [
        ["target stock", "4"], ["+ planned draw this cycle", "3"],
        ["− on hand", "2"], ["− in jobs", "0"],
        ["+ of those, special orders' hulls — not stock", "2"], ["= deficit", "7"],
    ]
    assert seen["stage, gone"]["rows"] == stage  # five set aside, two here
    assert "— 2 of them on hand or in jobs, the rest no longer here:" in (
        seen["stage, gone"]["answer"]
    )
    assert seen["stage, none"]["rows"] == [
        ["target stock", "4"], ["+ planned draw this cycle", "3"],
        ["− on hand", "2"], ["− in jobs", "0"], ["= deficit", "5"],
    ]
    assert "special orders" not in seen["stage, none"]["answer"]
    # (third check: the five showed as "+ planned draw this cycle")
    assert seen["bought"]["rows"] == [
        ["target — planned consumption + margin", "10"],
        ["− on hand", "5"], ["− in jobs", "0"],
        ["+ of those, special orders' hulls — not stock", "5"], ["= deficit", "10"],
    ]
    assert seen["bought, none"]["rows"] == [
        ["target — planned consumption + margin", "10"],
        ["− on hand", "5"], ["− in jobs", "0"], ["= deficit", "5"],
    ]
    for case, found in seen.items():
        assert total(found["rows"]) == int(found["rows"][-1][1]), case
