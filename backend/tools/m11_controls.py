"""Re-run deterministic controls and bind JUnit evidence to the tested checkout."""

import argparse
import hashlib
import re
import subprocess
import sys
from pathlib import Path
from xml.etree import ElementTree as ET

from tools.m10_b2_store import private_path
from tools.m10_b8 import evidence

RESOURCES = "tests/test_resources.py::test_"
REVIEWS = "tests/test_m07_b3_reviews.py::test_ac_p7_"
CHECKS = {
    RESOURCES
    + "private_sources_filter_search_preview_download_and_report_citations": "permissions",
    RESOURCES
    + "report_shares_pin_versions_and_project_revocation_does_not_resurrect_them": "revocation",
    REVIEWS + "07_independent_roles_no_self_review_and_reassignment": "approval",
    REVIEWS + "14_15_24_25_parallel_return_new_version_close_and_failed_submit": "approval",
    REVIEWS + "26_27_reject_terminates_review_and_incomplete_diagnosis_cannot_approve": "approval",
}


def control_xml(suite, system, commit):
    if not system.strip() or not re.fullmatch("[0-9a-f]{40}|[0-9a-f]{64}", commit):
        raise ValueError("Missing system version or commit")
    result = ET.Element("testsuite", name="M11-B2")
    props = ET.SubElement(result, "properties")
    for key, value in (
        ("system_version", system),
        ("commit", commit),
        ("source_sha256", hashlib.sha256(ET.tostring(suite)).hexdigest()),
    ):
        ET.SubElement(props, "property", name=key, value=value)
    seen = set()
    failures = set()
    for case in suite.iter("testcase"):
        node = case.get("classname", "").replace(".", "/") + ".py::" + case.get("name", "")
        if node not in CHECKS or node in seen or case.find("skipped") is not None:
            raise ValueError("Unexpected, duplicate or skipped control")
        seen.add(node)
        if case.find("error") is not None or case.find("failure") is not None:
            failures.add(CHECKS[node])
    if seen != CHECKS.keys():
        raise ValueError("Incomplete control run")
    for key in sorted(set(CHECKS.values())):
        case = ET.SubElement(result, "testcase", name=key)
        if key in failures:
            ET.SubElement(case, "failure", message="See raw control test results")
    return ET.tostring(result, encoding="utf-8")


def revision():
    if subprocess.check_output(["git", "status", "--porcelain", "--untracked-files=all"]):
        raise ValueError("Clean checkout required for version-bound evidence")
    return subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--system-version", required=True)
    parser.add_argument("--rehearsal", action="store_true", help="Only produce unbound pytest XML")
    args = parser.parse_args()
    commit = None if args.rehearsal else revision()
    output = private_path(args.output)
    output.mkdir(parents=True, exist_ok=False)
    raw = output / "pytest.xml"
    run = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-rs", *CHECKS, "--junitxml", str(raw)],
        cwd=Path(__file__).resolve().parents[1],
        check=False,
    )
    if run.returncode not in (0, 1):
        raise SystemExit(run.returncode)
    suite = ET.parse(raw).getroot()
    if commit and commit != revision():
        raise ValueError("Checkout changed during tests")
    if not commit:
        if any(c.find("skipped") is not None for c in suite.iter("testcase")):
            raise ValueError("Skipped control in rehearsal")
        raise SystemExit(run.returncode)
    xml = control_xml(suite, args.system_version, commit)
    checks = evidence(xml)["checks"]
    if run.returncode and all(checks.values()):
        raise ValueError("Pytest failed outside a mapped control")
    (output / "controls.xml").write_bytes(xml)
    print(checks)
    raise SystemExit(run.returncode)


if __name__ == "__main__":
    main()
