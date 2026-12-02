"""The broken-plan suite: the checker must accept every valid plan and reject every broken one."""
from repositioning.checker_tests import main


def test_every_broken_plan_gets_the_expected_verdict(tmp_path):
    import shutil
    for name in ["plan_main.xlsx", "plan_simplified.xlsx"]:
        shutil.copy(f"results/{name}", tmp_path / name)
    out = main("data", str(tmp_path))
    for suite in out.values():
        failures = suite[suite["pass"] != "yes"]
        assert failures.empty, failures.to_string()
