"""Plan a disjoint pytest matrix and verify the tests actually run by each job."""
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import sys

import pytest


BOUNDARY = "tests/test_v2_three_mode_orders_v6.py::test_normal_fill_limit_database"
# Minimum inventory at T06-A. New tests are included automatically.
MINIMUM = {"regression": 1048, "foundation": 253, "sets": 149, "orders": 227, "boundary": 1}
TIMEOUT = {"regression": 10, "foundation": 15, "sets": 15, "orders": 15, "boundary": 35}


def group(nodeid):
    if nodeid == BOUNDARY:
        return "boundary"
    module = nodeid.partition("::")[0]
    if not module.startswith("tests/test_v2_three_mode_"):
        return "regression"
    if module.endswith(("_split_v6.py", "_merge_v6.py")):
        return "sets"
    if module.endswith(("_orders_v6.py", "_reconciliation_v6.py")):
        return "orders"
    return "foundation"


def plan(nodeids):
    if len(set(nodeids)) != len(nodeids):
        raise ValueError("duplicate node IDs")
    buckets = {key: [] for key in MINIMUM}
    for nodeid in nodeids:
        buckets[group(nodeid)].append(nodeid)
    for key, minimum in MINIMUM.items():
        if len(buckets[key]) < minimum:
            raise ValueError(f"{key}: collected {len(buckets[key])}, expected at least {minimum}")
    return buckets


def digest(buckets):
    data = {k: sorted(v) for k, v in buckets.items()}
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


class Suite:
    def __init__(self, job, expected):
        self.job = job
        self.expected = expected
        self.selected = []
        self.passed = Counter()
        self.incomplete = set()
        self.buckets = None

    @pytest.hookimpl(trylast=True)
    def pytest_collection_modifyitems(self, config, items):
        try:
            self.buckets = plan([item.nodeid for item in items])
        except ValueError as exc:
            raise pytest.UsageError(str(exc)) from exc
        if self.job == "plan":
            return
        if digest(self.buckets) != self.expected:
            raise pytest.UsageError("collection differs from the planned matrix")
        self.selected = self.buckets[self.job]
        keep = set(self.selected)
        removed = [item for item in items if item.nodeid not in keep]
        items[:] = [item for item in items if item.nodeid in keep]
        config.hook.pytest_deselected(items=removed)

    def pytest_runtest_logreport(self, report):
        if report.skipped or hasattr(report, "wasxfail"):
            self.incomplete.add(report.nodeid)
        if report.when == "call" and report.passed:
            self.passed[report.nodeid] += 1

    def complete(self):
        return bool(self.selected) and not self.incomplete and self.passed == Counter(self.selected)


def main(argv):
    if len(argv) != 1 or argv[0] not in (*MINIMUM, "plan"):
        raise SystemExit("usage: python -m scripts.ci_suite plan|" + "|".join(MINIMUM))
    job = argv[0]
    suite = Suite(job, os.environ.get("EXPECTED_COLLECTION"))
    options = ["--collect-only", "-qq"] if job == "plan" else [
        "-q", "--durations=0", "--durations-min=0", f"--junitxml={Path(os.environ.get('RUNNER_TEMP', '.')) / (job + '.xml')}"
    ]
    status = pytest.main(options, plugins=[suite])
    if status:
        return status
    if job == "plan":
        checksum = digest(suite.buckets)
        matrix = {"include": [
            {"group": key, "minutes": TIMEOUT[key]} for key in suite.buckets
        ]}
        for key, ids in suite.buckets.items():
            print(f"{key}: {len(ids)} tests")
        print("collection:", checksum)
        if "GITHUB_OUTPUT" in os.environ:
            with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
                print(f"matrix={json.dumps(matrix)}", file=output)
                print(f"collection={checksum}", file=output)
        return 0
    if not suite.complete():
        print("Missing, repeated, skipped or unexpected test results", file=sys.stderr)
        return 1
    print(f"Verified {len(suite.selected)} distinct passing tests in {job}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
