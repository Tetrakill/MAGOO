"""No special orders, no difference.

The user's condition for the feature (2026-12-17): "with no special orders
active, standard engine output must be identical to today". The golden
file was captured from the commit BEFORE the planner knew about special
orders (v1.33.0, 18c23bc — tests/golden_plans.py); every scenario is
replayed here and compared field for field, persisted rows included.

Closed orders — delivered, cancelled — and an order whose first stage is
not due yet must leave the plan identical too; those live beside the
order tests in test_special_orders_engine.py, which compare a plan with
such an order against the same plan without it.
"""

import json

import pytest

import golden_plans
from magoo import config


@pytest.fixture(scope="module")
def golden(ref):
    data = json.loads(golden_plans.GOLDEN_PATH.read_text(encoding="utf-8"))
    if data["sde_build"] != ref.sde_build():
        pytest.skip(
            f"golden plans were captured on SDE build {data['sde_build']}, "
            f"this database holds {ref.sde_build()} — regenerate with "
            "`python tests/golden_plans.py` and review the diff"
        )
    return golden_plans.expand(data)


@pytest.mark.parametrize("name", sorted(golden_plans.SCENARIOS))
def test_standard_plan_is_identical_to_the_pre_orders_engine(
    name, golden, ref, tmp_path, monkeypatch
):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    actual = json.loads(
        json.dumps(golden_plans.run_scenario(name, ref, tmp_path))
    )
    different = golden_plans.differences(golden[name], actual)
    assert not different, (
        f"{len(different)} figure(s) moved in scenario {name!r}:\n  "
        + "\n  ".join(different[:25])
    )


def test_the_golden_file_covers_every_scenario(golden):
    assert set(golden) == set(golden_plans.SCENARIOS)
