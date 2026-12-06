"""Review 2026-12-05, the web side: regressions for findings that have no
better home — the session secret's read, and the Alchemy section's
float-safe floors."""

import dataclasses
import math

from magoo import config, web
from test_alchemy_profit_web import _unrefined_row


# --- the session secret (web._persistent_secret) ------------------------------


def test_a_damaged_secret_key_file_is_replaced_not_fatal(tmp_path, monkeypatch):
    """create_app() calls this before any route exists, so it must never
    raise: a secret_key holding bytes the locale codec cannot decode
    raised UnicodeDecodeError on every launch, and a zero-filled one was
    accepted as an all-NUL secret."""
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    path = tmp_path / "secret_key"
    for damaged in (bytes([0x81, 0x8D, 0x90]) * 20, b"\x00" * 64, b"", b"short", b"not hex " * 8):
        path.write_bytes(damaged)
        secret = web._persistent_secret()
        assert len(secret) == 64 and set(secret) <= set("0123456789abcdef"), damaged
        # ... and the file was rewritten: the next start reads the same one
        assert path.read_bytes() == secret.encode()
        assert web._persistent_secret() == secret


def test_a_good_secret_key_file_is_kept(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    good = "0123456789abcdef" * 4
    (tmp_path / "secret_key").write_bytes(good.encode() + b"\r\n")
    assert web._persistent_secret() == good
    assert (tmp_path / "secret_key").read_bytes() == good.encode() + b"\r\n"


# --- the Alchemy section's floors ---------------------------------------------


def test_alchemy_section_floors_survive_float_noise(ref):
    """quantity x base x yield is a float product (100 x 0.57 reads
    56.99999999999999): a bare int() showed one unit fewer than the
    reprocess yields, for the expected composite, the for-sale share and
    the recovered inputs alike."""
    from test_web_lifecycle import _settings

    from magoo.web import _alchemy_section

    route = ref.alchemy_routes()[sorted(ref.alchemy_routes())[0]]
    exact = lambda units, base, pct: units * base * pct // 100  # integer math
    # A (runs per job, yield %) whose composite product carries the noise
    # — 75 runs x 36 x 0.57 reads 1538.9999999999998 on today's data.
    case = next(
        ((per_job, pct) for pct in range(50, 100) for per_job in range(1, 300)
         if int(per_job * route.composite_qty * (pct / 100))
         != exact(per_job, route.composite_qty, pct)),
        None,
    )
    assert case is not None, "no float-noise case for this route"
    per_job, pct = case
    settings = dataclasses.replace(_settings(), alchemy_reprocess_yield=pct / 100)
    # two jobs, one of them for sale: the chain's share and the for-sale
    # share are each one job's output
    row, _route = _unrefined_row(ref, jobs=2, profit_jobs=1, runs_per_job=per_job)
    (a,) = _alchemy_section(ref, settings, [row])
    assert a["expected_qty"] == exact(per_job, route.composite_qty, pct)
    assert a["sale_qty"] == exact(per_job, route.composite_qty, pct)
    assert [qty for _name, qty in a["recovered"]] == [
        math.floor(round(2 * per_job * base * (pct / 100), 9))
        for _m, base in route.recovered
    ]
