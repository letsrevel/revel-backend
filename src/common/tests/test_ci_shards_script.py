"""Tests for scripts/ci_shards.py (unit test shards in CI, #2068). No database."""

import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import types
import typing as t

import pytest

_SCRIPT = pathlib.Path(__file__).resolve().parents[3] / "scripts" / "ci_shards.py"
_spec = importlib.util.spec_from_file_location("ci_shards", _SCRIPT)
assert _spec is not None and _spec.loader is not None
ci_shards: types.ModuleType = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ci_shards)

SUITE = {
    "test_a.py": """
import pytest
from freezegun import freeze_time

def test_pass(): pass

@pytest.mark.skip
def test_skip(): pass

@pytest.mark.xfail
def test_xfail(): assert False

@freeze_time("2001-01-01")
def test_frozen(): pass

@pytest.mark.parametrize("value", ["x::y", "two words"])
def test_param(value): pass

@pytest.mark.slow
def test_deselected(): pass
""",
    "test_b.py": """
def test_subtests(subtests):
    for i in range(3):
        with subtests.test(i=i):
            pass
""",
    "sub/test_new.py": "def test_new(): pass",
}
TESTS = [
    "sub/test_new.py::test_new",
    "test_a.py::test_frozen",
    "test_a.py::test_param[two words]",
    "test_a.py::test_param[x::y]",
    "test_a.py::test_pass",
    "test_a.py::test_skip",
    "test_a.py::test_xfail",
    "test_b.py::test_subtests",
]


@pytest.fixture
def suite(tmp_path: pathlib.Path) -> pathlib.Path:
    (tmp_path / "pytest.ini").write_text("[pytest]\nmarkers = slow\n")
    for name, source in SUITE.items():
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text(source)
    (tmp_path / ".test_durations").write_text(
        json.dumps({"test_a.py::test_pass": 5.0, "test_b.py::test_subtests": 3.0, "test_gone.py::test_x": 99.0})
    )
    return tmp_path


def _pytest(suite: pathlib.Path, *args: str) -> dict[str, t.Any]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST", "DJANGO", "COV"))}
    command = [sys.executable, "-m", "pytest", "-p", "ci_shards", "-p", "no:django", "-m", "not slow"]
    result = subprocess.run(
        [*command, "--ci-record", "record.json", *args, "."],
        cwd=suite,
        env=env | {"PYTHONPATH": str(_SCRIPT.parent)},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return t.cast(dict[str, t.Any], json.loads((suite / "record.json").read_text()))


def test_the_collection_lists_each_selected_test(suite: pathlib.Path) -> None:
    assert sorted(_pytest(suite, "--collect-only")["tests"]) == TESTS


def test_the_shards_run_each_test_once_with_xdist(suite: pathlib.Path) -> None:
    """Skipped, xfailed, frozen-time, subtest and new (no duration) tests are all recorded, one time each."""
    records = [_pytest(suite, "-n", "2", "--ci-shard", f"{shard}/2") for shard in (1, 2)]

    assert [record["shard"] for record in records] == [[1, 2], [2, 2]]
    assert all(record["tests"] for record in records)
    assert sorted(records[0]["tests"] + records[1]["tests"]) == TESTS


def test_a_shard_does_not_import_the_files_of_other_shards(suite: pathlib.Path) -> None:
    (suite / "test_b.py").write_text("raise RuntimeError('imported')")

    record = _pytest(suite, "--ci-shard", "1/3")  # test_a.py is the longest file, so it goes to shard 1

    assert {test.split("::")[0] for test in record["tests"]} == {"test_a.py"}


def test_files_are_balanced_and_a_new_file_counts_as_an_average_one() -> None:
    durations = {"a::1": 6.0, "a::2": 4.0, "b::1": 6.0, "c::1": 2.0, "gone::1": 100.0}

    # new = (10 + 6 + 2) / 3 = 6
    assert ci_shards.assign_files(["new", "c", "b", "a"], durations, 2) == {"a": 1, "b": 2, "new": 2, "c": 1}


def test_the_assignment_does_not_depend_on_the_order_of_the_files() -> None:
    files = [f"f{i}" for i in range(20)]

    assert ci_shards.assign_files(files, {}, 3) == ci_shards.assign_files(files[::-1], {}, 3)


@pytest.mark.parametrize("value", ["0/8", "9/8", "3", "a/b", "1/2/3"])
def test_a_wrong_shard_is_refused(value: str) -> None:
    with pytest.raises(ci_shards.argparse.ArgumentTypeError):
        ci_shards.parse_shard(value)


def _check(tmp_path: pathlib.Path, expected: list[str], *ran: tuple[list[int] | None, list[str]]) -> int:
    (tmp_path / "expected.json").write_text(json.dumps({"shard": None, "tests": expected}))
    files = []
    for number, (shard, tests) in enumerate(ran):
        files.append(tmp_path / f"ran.{number}.json")
        files[-1].write_text(json.dumps({"shard": shard, "tests": tests}))
    return t.cast(int, ci_shards.main(["check", str(tmp_path / "expected.json"), *map(str, files)]))


def test_check_passes_when_each_test_ran_once(tmp_path: pathlib.Path) -> None:
    assert _check(tmp_path, ["a", "b", "c"], ([2, 2], ["b"]), ([1, 2], ["c", "a"])) == 0


@pytest.mark.parametrize(
    ("expected", "ran", "message"),
    [
        (["a", "b"], [([1, 2], ["a"]), ([2, 2], [])], "Did not run: b"),
        (["a"], [([1, 2], ["a"]), ([2, 2], ["b"])], "Ran, but is not in the full collection: b"),
        (["a"], [([1, 2], ["a"]), ([2, 2], ["a"])], "Ran 2 times: a"),
        (["a"], [([1, 1], ["a", "a"])], "Ran 2 times: a"),
        ([], [([1, 1], [])], "The full collection is empty"),
        (["a"], [([1, 2], ["a"])], "Expected one record from each shard"),
        (["a"], [([1, 2], ["a"]), ([1, 2], [])], "Expected one record from each shard"),
        (["a"], [(None, ["a"])], "Expected one record from each shard"),
    ],
)
def test_check_fails(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    expected: list[str],
    ran: list[tuple[list[int] | None, list[str]]],
    message: str,
) -> None:
    assert _check(tmp_path, expected, *ran) == 1
    assert message in capsys.readouterr().out
