#!/usr/bin/env python3
"""Read, validate and print the frontend compatibility range (infra#106).

The range lives in ``[tool.revel].frontend`` in ``pyproject.toml``. The release
workflows stamp it into the image label ``io.letsrevel.requires.frontend``.
``revelctl`` (infra repo) reads that label.

Grammar (shared with the infra parser, keep both in step): 1 to 4 comparators
separated by ASCII spaces. Each comparator is one operator from ``>=``, ``>``,
``<=``, ``<``, ``==`` followed directly by ``X.Y.Z`` (ASCII digits only).
Nothing else is valid.

Usage: compat_range.py [--label] [--pyproject PATH]
"""

# ruff: noqa: T201  -- this is a CLI; printing the range and errors is the whole point.

import argparse
import pathlib
import re
import sys
import tomllib

LABEL_NAME = "io.letsrevel.requires.frontend"
MAX_COMPARATORS = 4

_COMPARATOR = re.compile(r"(>=|>|<=|<|==)([0-9]+)\.([0-9]+)\.([0-9]+)", re.ASCII)

Comparator = tuple[str, tuple[int, int, int]]


def parse_range(text: str) -> list[Comparator]:
    """Parse a range string into (operator, (major, minor, patch)) pairs.

    Raises:
        ValueError: If the text does not match the grammar.
    """
    parts = text.strip(" ").split(" ")
    parts = [p for p in parts if p]
    if not parts:
        raise ValueError("range is empty")
    if len(parts) > MAX_COMPARATORS:
        raise ValueError(f"range has {len(parts)} comparators; the maximum is {MAX_COMPARATORS}")
    result: list[Comparator] = []
    for part in parts:
        match = _COMPARATOR.fullmatch(part)
        if match is None:
            raise ValueError(f"bad comparator {part!r}: expected an operator (>=, >, <=, <, ==) followed by X.Y.Z")
        major, minor, patch = (int(g) for g in match.groups()[1:])
        result.append((match.group(1), (major, minor, patch)))
    return result


def read_range(pyproject: pathlib.Path) -> str:
    """Return the raw ``[tool.revel].frontend`` value.

    Raises:
        ValueError: If the file or the key is missing, or the value is not a string.
    """
    try:
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ValueError(f"cannot read {pyproject}: {exc}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"cannot parse {pyproject}: {exc}") from exc
    value = data.get("tool", {}).get("revel", {}).get("frontend")
    if value is None:
        raise ValueError(f"{pyproject} has no [tool.revel] frontend key")
    if not isinstance(value, str):
        raise ValueError("[tool.revel] frontend must be a string")
    return value


def main(argv: list[str] | None = None) -> int:
    """Print the validated range, or the label line with ``--label``."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--label", action="store_true", help=f"print {LABEL_NAME}=<range>")
    parser.add_argument(
        "--pyproject",
        type=pathlib.Path,
        default=pathlib.Path(__file__).resolve().parents[1] / "pyproject.toml",
        help="path to pyproject.toml (default: the repo root one)",
    )
    args = parser.parse_args(argv)
    try:
        text = read_range(args.pyproject)
        parse_range(text)
    except ValueError as exc:
        print(f"compat_range: {exc}", file=sys.stderr)
        return 1
    text = " ".join(text.split())
    print(f"{LABEL_NAME}={text}" if args.label else text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
