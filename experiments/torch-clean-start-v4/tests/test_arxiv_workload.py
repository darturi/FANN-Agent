import pytest
from fannclean.arxiv_preflight import probe
from fannclean.core import ARXIV_FILTERS, prepare, read
from fannclean.engine import bindings
from fannproto3.compiler import compile_programs

from fannagent.api.broad_policy import condition_name


def test_arxiv_task_and_compiler_keep_date_programs_with_their_workload(tmp_path):
    cases = [
        {
            "handle": f"{role}-{condition}",
            "group": role,
            "role": role,
            "filter": condition,
            "vector": [1.0 if role == "development" else 2.0] + [0.0] * 383,
        }
        for role in ("development", "test")
        for condition in ARXIV_FILTERS
    ]
    date_ranges = {str(t): [100 - t, 100 + t] for t in ARXIV_FILTERS[1:]}
    stage = tmp_path / "stage"
    task = prepare(stage, cases, date_ranges=date_ranges)
    assert task["conditions"] == list(ARXIV_FILTERS)
    assert task["update_date_ts_inclusive_ranges"] == date_ranges
    assert read(stage / "config.json")["conditions"] == task["conditions"]
    assert len(task["queries"]) == len(ARXIV_FILTERS)
    assert all("vector" not in case for case in task["queries"])
    assert {case["role"] for case in read(stage / "private/cases.json")} == {"development", "test"}

    with pytest.raises(ValueError, match="outside the sealed workload"):
        bindings(probe())
    profile = {
        "kind": "profile",
        "checkpoints": [1, 3],
        "features": ["qualifying_count"],
    }
    capture, force = bindings(profile, ARXIV_FILTERS)["capture"]
    assert set(capture["programs"]) == {condition_name(t) for t in ARXIV_FILTERS}
    code, _ = compile_programs([{"arm": 60, "policy": capture, "force_continue": force}])
    assert all(f"{{60,{t}," in code for t in ARXIV_FILTERS)
