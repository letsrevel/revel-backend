"""Post a What's New edition to Discord through a webhook.

Usage: whats_new_discord.py <edition.md> [--dry-run]

The webhook URL comes from DISCORD_WHATS_NEW_WEBHOOK. Without it, the script warns and exits 0.
The text splits on paragraph boundaries, so each message stays under Discord's 2000-character limit.
The first message starts with ``@here`` and is the only one that may ping (``parse: ["everyone"]``).
Later messages use ``parse: []``, so a name or role in the edition text never pings.
"""

import argparse
import json
import os
import pathlib
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

LIMIT = 1900  # Discord allows 2000; keep a margin (it also covers the "@here" prefix).
PING = "@here"


def _split_long(paragraph: str, limit: int) -> list[str]:
    """Split one paragraph that is too long, first on lines, then on a hard cut."""
    pieces: list[str] = []
    current = ""
    for line in paragraph.split("\n"):
        while len(line) > limit:
            if current:
                pieces.append(current)
                current = ""
            pieces.append(line[:limit])
            line = line[limit:]
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > limit:
            pieces.append(current)
            current = line
        else:
            current = candidate
    if current:
        pieces.append(current)
    return pieces


def chunk_text(text: str, limit: int = LIMIT) -> list[str]:
    """Split text on paragraph boundaries into chunks of at most ``limit`` characters."""
    chunks: list[str] = []
    current = ""
    for paragraph in text.strip().split("\n\n"):
        for piece in _split_long(paragraph, limit) if len(paragraph) > limit else [paragraph]:
            candidate = f"{current}\n\n{piece}" if current else piece
            if len(candidate) > limit:
                chunks.append(current)
                current = piece
            else:
                current = candidate
    if current:
        chunks.append(current)
    return chunks


def build_messages(text: str) -> list[tuple[str, list[str]]]:
    """Return (content, allowed_mentions.parse) per message. Only the first one pings @here."""
    chunks = chunk_text(text)
    if chunks:
        chunks[0] = f"{PING}\n\n{chunks[0]}"
    return [(chunk, ["everyone"] if i == 0 else []) for i, chunk in enumerate(chunks)]


def _wait_url(webhook: str) -> str:
    """Add ``wait=true``, so Discord answers only after it saved the message (else it can drop one silently)."""
    parts = urllib.parse.urlsplit(webhook)
    query = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query) if k != "wait"] + [("wait", "true")]
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(query)))


def _post(webhook: str, content: str, parse: list[str]) -> None:
    body = json.dumps({"content": content, "allowed_mentions": {"parse": parse}}).encode()
    request = urllib.request.Request(  # noqa: S310 - the webhook is an https URL from a secret
        _wait_url(webhook),
        data=body,
        headers={"Content-Type": "application/json", "User-Agent": "revel-whats-new/1.0"},
        method="POST",
    )
    for attempt in range(3):
        try:
            urllib.request.urlopen(request, timeout=15).close()  # noqa: S310
            return
        except urllib.error.HTTPError as exc:
            if exc.code == 429 and attempt < 2:
                time.sleep(float(json.loads(exc.read() or b"{}").get("retry_after", 2)))
                continue
            raise


def _mark_posted() -> None:
    """Tell the workflow that a message went out, so a partial failure still gets a repost marker."""
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as handle:
            handle.write("posted=true\n")


def main(argv: list[str]) -> int:
    """Run the CLI. Return the exit code."""
    parser = argparse.ArgumentParser()
    parser.add_argument("file")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    chunks = build_messages(pathlib.Path(args.file).read_text(encoding="utf-8"))
    if args.dry_run:
        for number, (chunk, parse) in enumerate(chunks, 1):
            head = f"--- chunk {number}/{len(chunks)} ({len(chunk)} chars, allowed_mentions.parse={parse}) ---"
            sys.stdout.write(f"{head}\n{chunk}\n\n")
        return 0
    webhook = os.environ.get("DISCORD_WHATS_NEW_WEBHOOK", "")
    if not webhook:
        sys.stdout.write("::warning::DISCORD_WHATS_NEW_WEBHOOK is not set. Nothing was posted.\n")
        return 0
    for chunk, parse in chunks:
        _post(webhook, chunk, parse)
        _mark_posted()
    sys.stdout.write(f"Posted {len(chunks)} message(s).\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
