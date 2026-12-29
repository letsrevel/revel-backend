"""Split the unit tests over the CI shards by file, and prove that each test ran exactly once.

The module is a pytest plugin (``PYTHONPATH=scripts pytest -p ci_shards``) and a command:

- ``--ci-shard 3/8`` collects only the test files of shard 3, so a worker does not import the whole suite.
- ``--ci-record FILE`` writes the ids of the tests that ran, or with ``--collect-only`` of the tests that exist.
- ``ci_shards.py check EXPECTED RAN...`` compares the two and fails on a missing, unknown or repeated test.
"""

import argparse
import heapq
import json
import sys
import typing as t
from collections import Counter, defaultdict
from pathlib import Path

import pytest

PATTERNS = ("test_*.py", "*_test.py")  # pytest's default `python_files`


def assign_files(files: t.Iterable[str], durations: dict[str, float], shards: int) -> dict[str, int]:
    """Give each file to a shard (from 1): the longest file first, always to the shard with the least work."""
    seconds: defaultdict[str, float] = defaultdict(float)
    for node_id, duration in durations.items():
        seconds[node_id.split("::", 1)[0]] += duration
    files = sorted(files)
    known = [seconds[file] for file in files if file in seconds]
    # A file without durations is new: assume an average one.
    average = sum(known) / len(known) if known else 1.0
    cost = {file: seconds.get(file, average) for file in files}
    heap = [(0.0, shard) for shard in range(1, shards + 1)]
    result = {}
    for file in sorted(files, key=lambda file: (-cost[file], file)):
        load, shard = heapq.heappop(heap)
        result[file] = shard
        heapq.heappush(heap, (load + cost[file], shard))
    return result


def parse_shard(value: str) -> tuple[int, int]:
    """Read ``3/8`` as (3, 8)."""
    try:
        shard, shards = (int(part) for part in value.split("/"))
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected SHARD/SHARDS, got {value!r}") from None
    if not 1 <= shard <= shards:
        raise argparse.ArgumentTypeError(f"shard {shard} is not between 1 and {shards}")
    return shard, shards


def pytest_addoption(parser: pytest.Parser) -> None:
    """Add the two options."""
    group = parser.getgroup("CI shards")
    group.addoption("--ci-shard", type=parse_shard, metavar="SHARD/SHARDS", help="Collect only this shard's files.")
    group.addoption("--ci-record", metavar="FILE", help="Write the ids of the tests that ran (or were collected).")


def pytest_configure(config: pytest.Config) -> None:
    """Turn on the parts that the options ask for."""
    if config.getoption("ci_shard"):
        config.pluginmanager.register(ShardPlugin(config))
    # With xdist, the main process gets the reports of all workers.
    if config.getoption("ci_record") and not hasattr(config, "workerinput"):
        config.pluginmanager.register(RecordPlugin(config))


class ShardPlugin:
    """Ignore the test files of the other shards, before pytest imports them."""

    def __init__(self, config: pytest.Config) -> None:
        """Assign all test files to shards; each worker gets the same result."""
        self.root = config.rootpath
        self.shard, shards = config.getoption("ci_shard")
        durations_file = self.root / ".test_durations"
        durations = json.loads(durations_file.read_text()) if durations_file.exists() else {}
        roots = [config.invocation_params.dir / arg for arg in config.args]
        files = {path.relative_to(self.root).as_posix() for root in roots for p in PATTERNS for path in root.rglob(p)}
        if not files:
            raise pytest.UsageError("--ci-shard found no test files; give it directories")
        self.assigned = assign_files(files, durations, shards)

    def pytest_ignore_collect(self, collection_path: Path) -> bool | None:
        """Ignore a file that belongs to another shard."""
        if not collection_path.is_relative_to(self.root):
            return None
        shard = self.assigned.get(collection_path.relative_to(self.root).as_posix())
        # A test file that is not assigned runs in every shard, so `check` reports it.
        return True if shard not in {None, self.shard} else None


class RecordPlugin:
    """Record each test once, from its setup report: skipped tests have one too, and subtests do not add one."""

    def __init__(self, config: pytest.Config) -> None:
        """Start with an empty record."""
        self.config = config
        self.tests: list[str] = []

    def pytest_collection_finish(self, session: pytest.Session) -> None:
        """Record the selected tests when none of them will run."""
        if self.config.option.collectonly:
            self.tests = [item.nodeid for item in session.items]

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        """Record a test that ran."""
        if report.when == "setup":
            self.tests.append(report.nodeid)

    def pytest_sessionfinish(self) -> None:
        """Write the record."""
        record = {"shard": self.config.getoption("ci_shard"), "tests": self.tests}
        Path(self.config.getoption("ci_record")).write_text(json.dumps(record))


def find_problems(expected: dict[str, t.Any], records: list[dict[str, t.Any]]) -> list[str]:
    """Compare the full collection with what the shards ran; an empty list means that each test ran once."""
    if not expected["tests"]:
        return ["The full collection is empty."]
    shards = sorted(tuple(record["shard"] or (0, 0)) for record in records)
    total = shards[0][1] if shards else 0
    if not total or shards != [(shard, total) for shard in range(1, total + 1)]:
        return [f"Expected one record from each shard, got: {shards}"]
    wanted = Counter(expected["tests"])
    ran = Counter(test for record in records for test in record["tests"])
    return [
        *(f"Did not run: {test}" for test in sorted(wanted.keys() - ran.keys())),
        *(f"Ran, but is not in the full collection: {test}" for test in sorted(ran.keys() - wanted.keys())),
        *(f"Ran {count} times: {test}" for test, count in sorted(ran.items()) if count > 1),
    ]


def main(argv: list[str] | None = None) -> int:
    """Run the `check` command and return the exit code."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    check = parser.add_subparsers(required=True).add_parser("check")
    check.add_argument("expected", type=Path)
    check.add_argument("ran", type=Path, nargs="+")
    args = parser.parse_args(argv)
    expected = json.loads(args.expected.read_text())
    problems = find_problems(expected, [json.loads(path.read_text()) for path in args.ran])
    for problem in problems[:50]:
        print(f"::error::{problem}")  # noqa: T201
    if problems:
        print(f"{len(problems)} problem(s): the shards did not run each test exactly once.")  # noqa: T201
        return 1
    print(f"Each of the {len(expected['tests'])} tests ran exactly once in {len(args.ran)} shards.")  # noqa: T201
    return 0


if __name__ == "__main__":
    sys.exit(main())
