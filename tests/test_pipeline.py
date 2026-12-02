"""Fast checks that run on every push (about 15 seconds, no solver licence needed)."""
import pytest

from repositioning import lp
from repositioning.baseline import run_baseline
from repositioning.checker import check
from repositioning.data import load_instance
from repositioning.tours import readme_check

MAIN, SIMPLE = "data/project2_main.xlsx", "data/project2_simplified.xlsx"


def test_readme_example_tour_costs_1030():
    # The brief's worked example: T01 leaves D01 at 06:00 on Day 0 and moves an empty F05 -> F01
    assert readme_check(load_instance(MAIN)) == pytest.approx(1030)


def test_baseline_matches_report():
    *_, summary = run_baseline(load_instance(MAIN))
    assert summary["total_cost"] == pytest.approx(277_778.62, abs=0.01)
    assert summary["excess_trailer_hours"] == pytest.approx(5_919.25)
    assert summary["empty_moves"] == 76


def test_baseline_plan_passes_the_checker(tmp_path):
    from repositioning.model import write_plan
    path = tmp_path / "baseline.xlsx"
    write_plan(path, *run_baseline(load_instance(MAIN)))
    assert check(MAIN, str(path))["verdict"] == "ACCEPTED"


@pytest.mark.parametrize("data,plan,total", [
    (MAIN, "results/plan_main.xlsx", 165_704.78),
    (SIMPLE, "results/plan_simplified.xlsx", 20_116.55),
])
def test_published_plans_pass_the_checker(data, plan, total):
    res = check(data, plan)
    assert res["verdict"] == "ACCEPTED", res["violations"][:3]
    assert res["cost"]["total_cost"] == pytest.approx(total, abs=0.01)


def test_highs_adapter_on_a_small_problem():
    # pick at most 2 of 3 items, maximise value 5, 4, 3 (minimise the negative) -> items 0 and 1
    m = lp.Model()
    x = m.addVars(range(3), vtype=lp.BINARY)
    m.addConstrs((x[0] + x[1] + x[2] <= 2,))
    m.setObjective(lp.quicksum(-v * x[i] for i, v in enumerate([5, 4, 3])) + 10, lp.MINIMIZE)
    m.optimize(verbose=False)
    assert m.Status == lp.OPTIMAL
    assert m.ObjVal == pytest.approx(1.0)
    assert [round(x[i].X) for i in range(3)] == [1, 1, 0]
