"""Tests for scripts/compat_range.py (frontend compatibility range, infra#106). No database."""

import importlib.util
import pathlib
import types

import pytest

_SCRIPT = pathlib.Path(__file__).resolve().parents[3] / "scripts" / "compat_range.py"
_spec = importlib.util.spec_from_file_location("compat_range", _SCRIPT)
assert _spec is not None and _spec.loader is not None
compat_range: types.ModuleType = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(compat_range)


def test_valid_two_comparators() -> None:
    assert compat_range.parse_range(">=2.44.0 <3.0.0") == [(">=", (2, 44, 0)), ("<", (3, 0, 0))]


@pytest.mark.parametrize("op", [">=", ">", "<=", "<", "=="])
def test_every_operator_is_accepted(op: str) -> None:
    assert compat_range.parse_range(f"{op}1.2.3") == [(op, (1, 2, 3))]


def test_four_comparators_are_accepted() -> None:
    assert len(compat_range.parse_range(">=1.0.0 >1.0.1 <=2.0.0 <3.0.0")) == 4


def test_extra_spaces_are_accepted() -> None:
    assert compat_range.parse_range("  >=2.44.0    <3.0.0  ") == [(">=", (2, 44, 0)), ("<", (3, 0, 0))]


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "=2.44.0",  # bad operator
        "~2.44.0",
        "^2.44.0",
        "!=2.44.0",
        ">=2.44",  # two-part version
        ">=v2.44.0",  # v prefix
        ">=2.44.0-rc.1",  # prerelease suffix
        ">=2.44.0+build",
        ">= 2.44.0",  # space between operator and version
        "2.44.0",  # no operator
        ">=2.44.0,<3.0.0",  # comma separator
        ">=2.44.0 <3.0.0 >=1.0.0 <4.0.0 <5.0.0",  # five comparators
        ">=2.44.0\t<3.0.0",  # tab is not a space
        ">=٢.0.0",  # non-ASCII digit
    ],
)
def test_bad_ranges_raise(text: str) -> None:
    with pytest.raises(ValueError):
        compat_range.parse_range(text)


def test_real_pyproject_range_is_valid() -> None:
    text = compat_range.read_range(_SCRIPT.parents[1] / "pyproject.toml")
    assert compat_range.parse_range(text)


def test_main_prints_range_and_label(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    f = tmp_path / "pyproject.toml"
    f.write_text('[tool.revel]\nfrontend = ">=2.44.0  <3.0.0"\n', encoding="utf-8")
    assert compat_range.main(["--pyproject", str(f)]) == 0
    assert capsys.readouterr().out == ">=2.44.0 <3.0.0\n"
    assert compat_range.main(["--label", "--pyproject", str(f)]) == 0
    assert capsys.readouterr().out == "io.letsrevel.requires.frontend=>=2.44.0 <3.0.0\n"


def test_main_missing_key_exits_1(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    f = tmp_path / "pyproject.toml"
    f.write_text("[tool.other]\nx = 1\n", encoding="utf-8")
    assert compat_range.main(["--pyproject", str(f)]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "frontend" in captured.err


def test_main_bad_range_exits_1(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    f = tmp_path / "pyproject.toml"
    f.write_text('[tool.revel]\nfrontend = ">=v2.0.0"\n', encoding="utf-8")
    assert compat_range.main(["--pyproject", str(f)]) == 1
    assert "bad comparator" in capsys.readouterr().err
