"""The confirmation guard's own script, run.

One listener in base.html holds back a form — or the one submit button —
that carries data-confirm and asks through the shared <dialog id="confirm">
(never window.confirm(), which embedded browsers answer "no" unasked:
DESIGN.md, Confirmation Dialog). It is JavaScript, where a Python test can
only grep for strings: the Special Orders form's "mark delivered" and
"reopen" moved their question onto the button (2026-12-20), and the only
test of it was that a substring was in the page (independent check of
ruling I's build).

These tests run base.html's two submit listeners — the guard and the
spinner that follows it — in node against a stand-in document that behaves
as a browser does where the guard depends on it (second and third check,
2026-12-21: a stand-in whose dialog answered at once, or that handed back
an element for any selector, passed guards that are broken in a browser):

* the dialog is built from base.html's own <dialog id="confirm"> markup:
  its ids, and the value each of its buttons closes it with — a selector
  the markup does not have finds nothing;
* showModal() returns at once; the answer comes later, as the dialog's
  close — through one of its buttons (returnValue = that button's value)
  or Escape (returnValue untouched);
* a submit event runs the document's capture listeners, then — unless one
  of them stopped it — its bubble listeners;
* a form the browser will not submit (a required field left empty) fires
  no submit event at all, and Enter in a text field submits through the
  form's first button;
* an exception inside the guard is recorded for the case it happened in,
  and fails the test that reads the case — so the stand-in also carries
  what a correct guard may reach for (fourth check): the dialog is an
  HTMLDialogElement with close listeners, and its parts are found by id
  through the document as well.

Skipped where node is not installed.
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

HARNESS = r"""
const MARKUP = %s;
class HTMLFormElement {
  constructor(attrs, buttons) {
    this.dataset = Object.assign({}, attrs); this.sent = []; this.invalid = false;
    this.buttons = buttons || [];
    this.buttons.forEach(b => { b.form = this; });
  }
  querySelector() { return this.buttons[0] || null; }
  requestSubmit(submitter) {
    if (submitter && submitter.form !== this) throw new Error("not this form's button");
    if (this.invalid) return;                    // (no submit event for a form the browser refuses)
    dispatch(this, submitter || null);
  }
  enter() { this.requestSubmit(this.buttons[0]); }   // (implicit submission: the default button)
}
class Button {
  constructor(name, value, text, question, danger) {
    this.name = name; this.value = value; this.textContent = text;
    this.dataset = question ? {confirm: question} : {};
    this.classes = new Set(danger ? ["danger"] : []);
    this.classList = {
      contains: c => this.classes.has(c), add: c => this.classes.add(c),
      remove: c => this.classes.delete(c),
    };
    this.focused = 0;
  }
  focus() { this.focused += 1; }
}
const listeners = [];
let asked = [], native = [], dialog = "modal", nativeAnswer = false;
const parts = {};
for (const id of MARKUP.ids) parts["#" + id] = {textContent: "", className: ""};
class HTMLDialogElement {}
const closers = [];
const dlg = Object.assign(new HTMLDialogElement(), {
  returnValue: "", onclose: null, open: false,
  addEventListener(type, fn, opts) {
    if (type === "close") closers.push({fn, once: !!(opts && opts.once)});
  },
  removeEventListener(type, fn) {
    const at = closers.findIndex(c => c.fn === fn);
    if (type === "close" && at >= 0) closers.splice(at, 1);
  },
  querySelector(sel) { return parts[sel] || null; },   // (what the markup does not have is not there)
  showModal() {                                  // returns at once: the page goes on
    this.open = true;
    asked.push({question: parts["#" + MARKUP.msg].textContent,
                label: parts["#" + MARKUP.yes].textContent, cls: parts["#" + MARKUP.yes].className});
  },
  answer(reply) {                                // a button of the dialog, or Escape
    if (!this.open) throw new Error("no dialog is open");
    this.open = false;
    if (reply !== "escape") this.returnValue = MARKUP.closes[reply];
    const close = this.onclose; if (close) close();
    for (const c of closers.slice()) {
      if (c.once) closers.splice(closers.indexOf(c), 1);
      c.fn({target: this});
    }
  },
});
const old = {querySelector: sel => dlg.querySelector(sel)};   // (an element with no showModal)
const document = {
  addEventListener(type, fn, capture) {
    if (type === "submit") listeners.push({fn, capture: capture === true});
  },
  getElementById(id) {
    if (id !== MARKUP.dialog) return dialog === "none" ? null : parts["#" + id] || null;
    return dialog === "modal" ? dlg : dialog === "old" ? old : null;
  },
};
const window = {confirm(q) { native.push(q); return nativeAnswer; }};
function dispatch(form, submitter) {
  let prevented = false, stopped = false, now = false;
  const e = {
    target: form, submitter,
    preventDefault() { prevented = true; }, stopPropagation() { stopped = true; },
    stopImmediatePropagation() { stopped = true; now = true; },
  };
  for (const l of listeners) { if (l.capture && !now) l.fn(e); }
  if (!stopped) for (const l of listeners) { if (!l.capture && !now) l.fn(e); }
  if (!prevented) {
    const data = {};
    if (submitter && submitter.name) data[submitter.name] = submitter.value;
    form.sent.push(data);
  }
}
%s
const loading = form => form.buttons.some(b => b.classes.has("loading"));
function run(form, submitter, reply, opts) {
  opts = opts || {};
  asked = []; native = []; dialog = opts.dialog || "modal"; nativeAnswer = reply === "yes";
  dlg.open = false; dlg.onclose = null; closers.length = 0;
  form.sent = []; form.invalid = false;
  form.buttons.forEach(b => { b.focused = 0; b.classes.delete("loading"); });
  if (opts.enter) form.enter(); else form.requestSubmit(submitter);
  const held = {sent: form.sent.length, loading: loading(form), open: dlg.open};
  if (dlg.open) {
    if (opts.refuse) form.invalid = true;        // (the form turns invalid while the question is up)
    dlg.answer(reply || "yes");
  }
  return {asked, native, held, sent: form.sent, loading: loading(form),
          focused: submitter ? submitter.focused : 0, left: "confirmed" in form.dataset};
}
const out = {};
function attempt(name, form, submitter, reply, opts) {
  try { out[name] = run(form, submitter, reply, opts); }
  catch (err) { out[name] = {error: String(err && err.message || err)}; }
}
// A form-level question (Mark executed, delete).
const mark = new Button(null, null, "  Mark executed ");
const f1 = new HTMLFormElement({confirm: "Mark run 4 executed?"}, [mark]);
attempt("form_yes", f1, mark, "yes");
attempt("form_escape", f1, mark, "escape");      // (right after a "yes": its answer must not linger)
attempt("form_no", f1, mark, "no");
attempt("form_no_submitter", new HTMLFormElement({confirm: "Q?"}, []), undefined, "yes");
attempt("form_label", new HTMLFormElement({confirm: "Q?", confirmLabel: "Delete it"}, [mark]), undefined, "yes");
// The Special Orders order form: one form, three buttons, ONE of them asks.
const save = new Button(null, null, "save");
const delivered = new Button("status", "delivered", "mark delivered", "Jobs are still in build. Mark it delivered?");
const cancel = new Button("status", "cancelled", "cancel order", null, true);
const f2 = new HTMLFormElement({}, [save, delivered, cancel]);
attempt("save", f2, save);
attempt("enter", f2, undefined, "yes", {enter: true});
attempt("delivered_yes", f2, delivered, "yes");
attempt("delivered_no", f2, delivered, "no");
attempt("cancel", f2, cancel);
// An inline edit: requestSubmit() with no button, on a form with no question.
attempt("inline", new HTMLFormElement({}, []), undefined);
// Both levels: the button's own question is the one asked.
const both = new Button("x", "1", "go", "the button's question", true);
attempt("both", new HTMLFormElement({confirm: "the form's question"}, [both]), both, "yes");
// The confirmed submit is refused (the form turned invalid meanwhile): the
// form must not stay marked as confirmed, or its next submit would not ask.
const f5 = new HTMLFormElement({confirm: "Q?"}, []);
attempt("refused", f5, undefined, "yes", {refuse: true});
attempt("refused_then", f5, undefined, "yes");
// No <dialog> element, or one the browser cannot open: the native
// question, as a last resort.
attempt("native_yes", f2, delivered, "yes", {dialog: "none"});
attempt("native_no", f2, delivered, "no", {dialog: "none"});
attempt("old_browser", f2, delivered, "yes", {dialog: "old"});
process.stdout.write(JSON.stringify(out));
"""


def _dialog_markup(base: str) -> dict:
    """What the guard's dialog is, read from base.html: the dialog's id,
    the ids inside it, the one the question goes in, the confirming
    button's, and the value each button closes the dialog with."""
    # (the element itself: the script's comment names it too, further up)
    start = base.rindex('<dialog id="confirm"')
    block = base[start:base.index("</dialog>", start)]
    buttons = re.findall(r"<button\b[^>]*>", block)
    closes = [
        (re.search(r'\bid="([^"]+)"', tag), re.search(r"\.close\('([^']*)'\)", tag))
        for tag in buttons
    ]
    assert len(buttons) == 2 and all(close for _id, close in closes), block
    (yes_id, yes_close), = [(i, c) for i, c in closes if i is not None]
    (_none, no_close), = [(i, c) for i, c in closes if i is None]
    return {
        "dialog": re.search(r'<dialog id="([^"]+)"', block).group(1),
        "ids": re.findall(r'\bid="([^"]+)"', block)[1:],
        "msg": re.search(r'<p id="([^"]+)"', block).group(1),
        "yes": yes_id.group(1),
        "closes": {"yes": yes_close.group(1), "no": no_close.group(1)},
    }


@pytest.fixture(scope="module")
def guard() -> dict:
    base = (Path(magoo.__file__).parent / "templates" / "base.html").read_text(
        encoding="utf-8"
    )
    # The guard and the spinner listener that follows it — up to the next
    # block of the script, whatever phase each is registered for.
    start = base.index('document.addEventListener("submit", function (e) {')
    end = base.index("// Restore buttons when a page is revived", start)
    run = subprocess.run(
        [NODE, "-e", HARNESS % (json.dumps(_dialog_markup(base)), base[start:end])],
        capture_output=True, text=True, encoding="utf-8",
    )
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


def test_the_guard_runs_through_every_case(guard):
    """No case threw — a guard that asks the dialog for an element its
    markup does not have dies after it has held the form back, and no
    confirmed form can be sent again."""
    assert {name: case["error"] for name, case in guard.items() if "error" in case} == {}


def test_a_forms_question_is_asked_before_it_is_sent(guard):
    yes = guard["form_yes"]
    assert [a["question"] for a in yes["asked"]] == ["Mark run 4 executed?"]
    assert yes["asked"][0]["label"] == "Mark executed"  # (the button's own words)
    assert yes["asked"][0]["cls"] == "mini primary"
    # While the question is up nothing has been sent and no spinner runs ...
    assert yes["held"] == {"sent": 0, "loading": False, "open": True}
    # ... and "yes" sends it once, spinner and all.
    assert yes["sent"] == [{}] and yes["loading"] and not yes["native"]
    no = guard["form_no"]
    assert len(no["asked"]) == 1 and no["held"]["sent"] == 0
    assert no["sent"] == [] and not no["loading"] and no["focused"] == 1
    # Submitted from a script, with no button: still asked.
    bare = guard["form_no_submitter"]
    assert [a["question"] for a in bare["asked"]] == ["Q?"] and bare["sent"] == [{}]
    assert bare["asked"][0]["label"] == "Confirm"
    assert guard["form_label"]["asked"][0]["label"] == "Delete it"


def test_escape_after_an_earlier_yes_sends_nothing(guard):
    """Escape closes the dialog and leaves its returnValue as it was: the
    "yes" of the question before must not answer this one."""
    assert guard["form_yes"]["sent"] == [{}]
    escaped = guard["form_escape"]
    assert len(escaped["asked"]) == 1
    assert escaped["sent"] == [] and not escaped["loading"] and escaped["focused"] == 1


def test_nothing_is_left_on_a_form_that_would_let_its_next_submit_through(guard):
    assert not any(case["left"] for case in guard.values())
    # The confirmed submit refused by the browser: the next one asks again.
    refused = guard["refused"]
    assert len(refused["asked"]) == 1 and refused["sent"] == []
    again = guard["refused_then"]
    assert len(again["asked"]) == 1 and again["sent"] == [{}]


def test_only_the_button_that_carries_a_question_asks(guard):
    """The Special Orders order form: "save" and "cancel order" go
    straight through, "mark delivered" asks — and its confirmed submit
    still carries the button's own value."""
    assert guard["save"]["asked"] == [] and guard["save"]["sent"] == [{}]
    assert guard["save"]["held"] == {"sent": 1, "loading": True, "open": False}
    assert guard["cancel"]["asked"] == []
    assert guard["cancel"]["sent"] == [{"status": "cancelled"}]
    yes = guard["delivered_yes"]
    assert [a["question"] for a in yes["asked"]] == [
        "Jobs are still in build. Mark it delivered?"
    ]
    assert yes["asked"][0]["label"] == "mark delivered"
    assert yes["held"] == {"sent": 0, "loading": False, "open": True}
    assert yes["sent"] == [{"status": "delivered"}]
    no = guard["delivered_no"]
    assert len(no["asked"]) == 1 and no["sent"] == [] and no["focused"] == 1
    assert not no["loading"]
    assert guard["inline"]["asked"] == [] and guard["inline"]["sent"] == [{}]
    # Enter in a text field of the form submits through its first button,
    # "save": no question.
    assert guard["enter"]["asked"] == [] and guard["enter"]["sent"] == [{}]


def test_a_buttons_question_beats_the_forms(guard):
    both = guard["both"]
    assert [a["question"] for a in both["asked"]] == ["the button's question"]
    assert both["asked"][0]["cls"] == "mini danger"
    assert both["sent"] == [{"x": "1"}]


def test_without_a_dialog_the_native_question_is_the_last_resort(guard):
    yes, no = guard["native_yes"], guard["native_no"]
    assert yes["native"] == ["Jobs are still in build. Mark it delivered?"]
    assert yes["asked"] == [] and yes["sent"] == [{"status": "delivered"}]
    assert no["native"] == yes["native"] and no["sent"] == []
    # A <dialog> the browser cannot open as a modal is no dialog either.
    old = guard["old_browser"]
    assert old["native"] == yes["native"] and old["asked"] == []
    assert old["sent"] == [{"status": "delivered"}]
