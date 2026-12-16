"""Offline acceptance checks for two B0 captures, independent of target answers."""

import json
import sys
from pathlib import Path


def check(folder, reference=None):
    first, second = [
        json.loads((folder / name).read_text(encoding="utf-8"))
        for name in ("legacy.json", "repeat.json")
    ]
    assert list(first) == list(second) == [f"D{i:02}" for i in range(1, 11)]
    frozen = json.loads(reference.read_text(encoding="utf-8")) if reference else None
    for name, case in first.items():
        assert case.pop("ms") > 0 and second[name].pop("ms") > 0
        assert case == second[name], name
        if frozen is not None:
            frozen[name].pop("ms")
            assert case == frozen[name], f"{name} differs from frozen legacy result"
        assert case["request"]["card"]["project_codes"] == ["rd_a", "prod_b"]
        assert case["rounds"][0]["experts"].keys() == {"assets", "solutions", "compliance"}
        assert case["attempts"] == case["cost_cny"] == 0
        assert case["tool_count"] >= 5
        assert case["judgment"]["solution_fit"]["evidence"]
        observations = [
            obs
            for current in case["rounds"]
            for expert in current["experts"].values()
            for obs in expert["tools"]
        ]
        assert len(observations) == case["tool_count"]
        for obs in observations:
            for ref in obs["result"]["evidence_refs"]:
                assert ref in case["allowed_refs"], name
        assert len(case["rounds"]) == 1 + len(case["judgment"]["lookup"]["history"])
    assert first["D01"]["judgment"]["solution_fit"]["recommendations"]
    assert first["D08"]["request"]["card"]["items"][-1]["priority"] == "required"
    assert any(
        obs["tool"] == "statistics" and obs["result"]["status"] == "insufficient"
        for obs in first["D09"]["rounds"][0]["experts"]["assets"]["tools"]
    )
    assert first["D10"]["fixture"]["mapped"] == 23
    print("10 legacy cases reproduced")


if __name__ == "__main__":
    check(Path(sys.argv[1]), Path(sys.argv[2]) if len(sys.argv) > 2 else None)
