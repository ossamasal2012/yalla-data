#!/usr/bin/env python3
"""Import selected channel definitions from the private PITA-TV source into yalla-data/channels.json.

Requires PITA_PRIVATE_READ_TOKEN in the environment. The token is used only to
read the private repository's channels.js. Existing destination channels and
servers are retained; imported servers are tagged so later runs can refresh
only this import's entries.
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from update_alwan import JSParser, parse_literal_at, match_array_end

ROOT = Path(__file__).resolve().parents[1]
DEST = ROOT / "channels.json"
SOURCE_API = "https://api.github.com/repos/ossamasal2012/PITA-TV-PRIVATE/contents/channels.js?ref=main"
TOKEN_ENV = "PITA_PRIVATE_READ_TOKEN"
MAX_BYTES = 2_000_000
MIN_BYTES = 20_000
MANAGED_PREFIX = "PITA sync "

TARGETS = [
    *((f"Sport {i}", f"Alwan Sport {i}") for i in range(1, 9)),
    ("AVA SPORT", "AVA SPORT"),
    ("NRT SPORT", "NRT SPORT"),
    ("ASO SPORT", "ASO SPORT"),
    *((f"Thmanyah {i}", f"Thmanyah {i}") for i in range(1, 4)),
    *((f"FALCON EYE {i}", f"FALCON EYE {i}") for i in range(1, 4)),
]


def fetch_private_source() -> str:
    token = os.environ.get(TOKEN_ENV, "").strip()
    if not token:
        raise RuntimeError(f"Missing GitHub Actions secret: {TOKEN_ENV}")
    request = urllib.request.Request(
        SOURCE_API,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github.raw+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "YallaData-PITA-Sync/1.0",
        },
    )
    with urllib.request.urlopen(request, timeout=35) as response:
        raw = response.read(MAX_BYTES + 1)
        if response.status != 200:
            raise RuntimeError(f"GitHub returned HTTP {response.status}")
    if len(raw) > MAX_BYTES or len(raw) < MIN_BYTES:
        raise RuntimeError(f"Unexpected source size: {len(raw)} bytes")
    text = raw.decode("utf-8-sig", errors="strict")
    if "<html" in text[:500].lower():
        raise RuntimeError("Private source returned HTML, not channels.js")
    return text


def parse_channels(source: str) -> list[dict[str, Any]]:
    match = re.search(r"\b(?:var|let|const)\s+CHANNELS\s*=\s*\[", source)
    if not match:
        raise ValueError("CHANNELS array not found")
    start = source.find("[", match.start())
    end = match_array_end(source, start)
    if end < 0:
        raise ValueError("CHANNELS array has unbalanced brackets")
    parsed = parse_literal_at(source, start)
    if not parsed or not isinstance(parsed[0], list) or parsed[1] != end + 1:
        raise ValueError("Could not safely parse CHANNELS as literal data")
    channels = parsed[0]
    if len(channels) < 100:
        raise ValueError(f"Source contains only {len(channels)} channels")
    names = [c.get("name") for c in channels if isinstance(c, dict)]
    for source_name, _ in TARGETS:
        if names.count(source_name) != 1:
            raise ValueError(f"Expected exactly one source channel named {source_name!r}")
    return channels


def convert_channel(source_channel: dict[str, Any], destination_name: str) -> list[dict[str, str]]:
    raw_servers = source_channel.get("servers")
    candidates: list[dict[str, Any]] = []
    if isinstance(raw_servers, list):
        candidates.extend(s for s in raw_servers if isinstance(s, dict))
    fallback_url = source_channel.get("url")
    if isinstance(fallback_url, str) and fallback_url.strip():
        candidates.append({
            "name": "Primary URL",
            "url": fallback_url.strip(),
            "type": source_channel.get("type", "hls"),
        })

    output: list[dict[str, str]] = []
    seen: set[str] = set()
    for server in candidates:
        url = server.get("url")
        if not isinstance(url, str) or not url.strip():
            continue
        url = url.strip()
        if url in seen:
            continue
        try:
            parsed = urllib.request.urlparse(url)
        except Exception:
            from urllib.parse import urlsplit
            parsed = urlsplit(url)
        from urllib.parse import urlsplit
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            continue
        typ = str(server.get("type") or "hls").lower()
        if typ in ("hls", "ts", "tsaac"):
            player_type = "v"
        elif typ in ("iframe", "capture"):
            player_type = "i"
        else:
            continue
        seen.add(url)
        output.append({
            "n": f"{MANAGED_PREFIX}{len(output) + 1}",
            "u": url,
            "t": player_type,
        })
    if not output:
        raise ValueError(f"No supported HTTP(S) servers found for {destination_name}")
    return output


def validate_destination(data: Any) -> list[dict[str, Any]]:
    if not isinstance(data, list) or len(data) < 100:
        raise ValueError("channels.json is not a valid channel array")
    target_names = {name.casefold() for _, name in TARGETS}
    target_counts: dict[str, int] = {}
    for channel in data:
        if not isinstance(channel, dict) or not isinstance(channel.get("n"), str):
            raise ValueError("Invalid channel record")
        key = channel["n"].strip().casefold()
        if key in target_names:
            target_counts[key] = target_counts.get(key, 0) + 1
        servers = channel.get("s", [])
        if not isinstance(servers, list):
            raise ValueError(f"Invalid server list for {channel['n']}")
        urls: set[str] = set()
        for server in servers:
            if not isinstance(server, dict) or not isinstance(server.get("u"), str):
                raise ValueError(f"Invalid server entry for {channel['n']}")
            if server["u"] in urls:
                raise ValueError(f"Duplicate server URL in {channel['n']}")
            urls.add(server["u"])
    duplicates = [name for name, count in target_counts.items() if count > 1]
    if duplicates:
        raise ValueError("Duplicate target channel names: " + ", ".join(duplicates))
    return data


def atomic_write(data: list[dict[str, Any]]) -> None:
    fd, tmp = tempfile.mkstemp(prefix="channels.json.", suffix=".tmp", dir=ROOT)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
        Path(tmp).replace(DEST)
    except Exception:
        Path(tmp).unlink(missing_ok=True)
        raise


def run(dry_run: bool) -> int:
    source = fetch_private_source()
    source_channels = parse_channels(source)
    source_by_name = {c["name"]: c for c in source_channels if isinstance(c, dict)}
    destination = validate_destination(json.loads(DEST.read_text(encoding="utf-8")))

    changed = 0
    summary = []
    for source_name, dest_name in TARGETS:
        imported = convert_channel(source_by_name[source_name], dest_name)
        current = next((c for c in destination if c["n"].strip().casefold() == dest_name.casefold()), None)
        if current is None:
            current = {"n": dest_name, "c": "كرة قدم", "s": []}
            destination.append(current)
        if not isinstance(current.get("s"), list):
            raise ValueError(f"Destination servers are malformed for {dest_name}")

        # Replace only entries owned by this sync; keep every unrelated/manual server.
        retained = [
            s for s in current["s"]
            if not (isinstance(s, dict) and str(s.get("n", "")).startswith(MANAGED_PREFIX))
        ]
        retained_urls = {s.get("u") for s in retained if isinstance(s, dict)}
        imported = [s for s in imported if s["u"] not in retained_urls]
        current["s"] = imported + retained
        changed += 1
        summary.append(f"{dest_name}: {len(imported)} imported, {len(retained)} existing retained")

    validate_destination(destination)
    print(f"Source channels parsed: {len(source_channels)}")
    print(f"Target channels checked: {len(TARGETS)}")
    print("\n".join(summary))
    if dry_run:
        print("DRY RUN: no files changed.")
        return 0
    atomic_write(destination)
    print(f"SUCCESS: channels.json updated; total channels now {len(destination)}.")
    return 0


def main() -> int:
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    try:
        return run(args.dry_run)
    except Exception as exc:
        print(f"SYNC FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        print("channels.json was not written.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
