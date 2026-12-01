"""Tests for scripts/whats_new_discord.py (chunking for the What's New Discord post)."""

import importlib.util
import pathlib
import types

import pytest

_SCRIPT = pathlib.Path(__file__).resolve().parents[3] / "scripts" / "whats_new_discord.py"
_spec = importlib.util.spec_from_file_location("whats_new_discord", _SCRIPT)
assert _spec is not None and _spec.loader is not None
whats_new_discord: types.ModuleType = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(whats_new_discord)


def test_short_text_is_one_chunk() -> None:
    assert whats_new_discord.chunk_text("a\n\nb") == ["a\n\nb"]


def test_split_on_paragraph_boundaries_under_limit() -> None:
    text = "\n\n".join(f"paragraph {i} " + "x" * 80 for i in range(40))
    chunks = whats_new_discord.chunk_text(text, limit=500)
    assert len(chunks) > 1
    assert all(len(c) <= 500 for c in chunks)
    assert "\n\n".join(chunks) == text  # nothing lost, cut only between paragraphs


def test_long_paragraph_splits_on_lines_then_hard_cut() -> None:
    lines = "\n".join(f"- line {i} " + "y" * 40 for i in range(50))
    chunks = whats_new_discord.chunk_text(lines, limit=300)
    assert all(len(c) <= 300 for c in chunks)
    assert "\n".join(chunks) == lines
    blob = "z" * 1000
    assert [len(c) for c in whats_new_discord.chunk_text(blob, limit=400)] == [400, 400, 200]


def test_real_edition_file_fits_discord_limit() -> None:
    edition = _SCRIPT.parents[1] / "docs" / "whats-new" / "discord" / "2026-11.md"
    chunks = whats_new_discord.chunk_text(edition.read_text(encoding="utf-8"))
    assert chunks and all(len(c) <= 2000 for c in chunks)


def test_only_first_message_pings_here() -> None:
    text = "\n\n".join(f"@here paragraph {i} " + "x" * 80 for i in range(40))
    messages = whats_new_discord.build_messages(text)
    assert len(messages) > 1
    assert messages[0][0].startswith("@here\n\n")
    assert messages[0][1] == ["everyone"]
    assert all(parse == [] for _, parse in messages[1:])
    assert all(not content.startswith("@here\n\n") for content, _ in messages[1:])
    assert all(len(content) <= 2000 for content, _ in messages)
    assert whats_new_discord.build_messages("") == []


def test_main_dry_run_prints_and_missing_secret_is_noop(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    f = tmp_path / "e.md"
    f.write_text("hello\n\nworld", encoding="utf-8")
    monkeypatch.delenv("DISCORD_WHATS_NEW_WEBHOOK", raising=False)
    assert whats_new_discord.main([str(f), "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "chunk 1/1" in out and "@here" in out and "['everyone']" in out
    assert whats_new_discord.main([str(f)]) == 0
    assert "not set" in capsys.readouterr().out


def test_posted_flag_is_written_after_each_message(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    """A failure after message 1 must still leave `posted=true`, so the workflow writes the marker."""
    f = tmp_path / "e.md"
    f.write_text("\n\n".join("p" * 1000 for _ in range(4)), encoding="utf-8")
    out = tmp_path / "gh_output"
    sent: list[str] = []

    def fake_post(webhook: str, content: str, parse: list[str]) -> None:
        if sent:
            raise RuntimeError("boom")
        sent.append(content)

    monkeypatch.setenv("DISCORD_WHATS_NEW_WEBHOOK", "https://example.invalid/hook")
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setattr(whats_new_discord, "_post", fake_post)
    with pytest.raises(RuntimeError):
        whats_new_discord.main([str(f)])
    assert out.read_text() == "posted=true\n"


def test_wait_url_always_asks_discord_to_confirm() -> None:
    assert whats_new_discord._wait_url("https://discord.com/api/webhooks/1/abc") == (
        "https://discord.com/api/webhooks/1/abc?wait=true"
    )
    assert whats_new_discord._wait_url("https://discord.com/api/webhooks/1/abc?wait=false&thread_id=9") == (
        "https://discord.com/api/webhooks/1/abc?thread_id=9&wait=true"
    )
