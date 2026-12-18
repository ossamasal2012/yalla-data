#!/usr/bin/env python3
"""Synchronize every literal channel in PITA-TV-PRIVATE/channels.js into yalla-data/channels.json."""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

from update_alwan import match_array_end, parse_literal_at

ROOT = Path(__file__).resolve().parents[1]
DEST = ROOT / "channels.json"
SOURCE_API = "https://api.github.com/repos/ossamasal2012/PITA-TV-PRIVATE/contents/channels.js?ref=main"
TOKEN_ENV = "PITA_PRIVATE_READ_TOKEN"
MAX_BYTES = 2_000_000
MIN_BYTES = 20_000
MANAGED_PREFIX = "PITA sync "
PITA_PROXY_BASE = "https://pita-proxy.khaled26101992.workers.dev/"
ELAHMAD_BASE = "https://www.elahmad.ru/tv/"
ELAHMAD_TEMPLATES = {
    "glarb": "mobiletv/glarb.php?id=",
    "radiant": "radiant.php?id=",
    "watchtv": "watchtv.php?id=",
    "algeria": "algeria_live.php?id=",
    "arabic": "arabic-tv-online.php?id=",
    "shahid": "live/shahid_shaka.php?id=",
}
GROUP_LABELS = {
    "algerian": "جزائرية", "moroccan": "مغربية", "egyptian": "مصرية",
    "palestinian": "فلسطينية", "tunisian": "تونسية", "french": "فرنسية",
    "saudi": "سعودية", "iraqi": "عراقية", "news": "أخبار",
    "sports": "رياضة", "sports_fr": "رياضة فرنسية",
    "sports_other": "رياضة أخرى", "islamic": "إسلامية", "docs": "وثائقية",
    "movies": "أفلام ومسلسلات", "kids": "أطفال",
}
# These two source labels are the same existing Alwan channels in yalla-data.
NAME_MAP = {
    "ALWAN SPORTS 1": "Alwan Sport 1",
    "ALWAN SPORTS 2": "Alwan Sport 2",
}


def log(message: str) -> None:
    print(message, flush=True)


def normalize_name(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip().casefold())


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
            "User-Agent": "YallaData-PITA-Sync/2.0",
        },
    )
    with urllib.request.urlopen(request, timeout=35) as response:
        raw = response.read(MAX_BYTES + 1)
        if response.status != 200:
            raise RuntimeError(f"GitHub returned HTTP {response.status}")
    if len(raw) < MIN_BYTES or len(raw) > MAX_BYTES:
        raise ValueError(f"Unexpected source size: {len(raw)} bytes")
    text = raw.decode("utf-8-sig", errors="strict")
    if "<html" in text[:500].lower():
        raise ValueError("Private source returned HTML instead of channels.js")
    return text


def parse_channels(source: str) -> list[dict[str, Any]]:
    match = re.search(r"\b(?:var|let|const)\s+CHANNELS\s*=\s*\[", source)
    if not match:
        raise ValueError("CHANNELS array declaration not found")
    start = source.find("[", match.start())
    end = match_array_end(source, start)
    if end < 0:
        raise ValueError("CHANNELS array has unbalanced brackets")
    parsed = parse_literal_at(source, start)
    if not parsed or not isinstance(parsed[0], list) or parsed[1] != end + 1:
        raise ValueError("CHANNELS could not be parsed as literal data")
    channels = parsed[0]
    if len(channels) < 200 or len(channels) > 1000:
        raise ValueError(f"Unexpected source channel count: {len(channels)}")
    names = []
    for channel in channels:
        if not isinstance(channel, dict) or not isinstance(channel.get("name"), str):
            raise ValueError("Malformed source channel record")
        names.append(channel["name"].strip())
    duplicates = sorted({name for name in names if names.count(name) > 1})
    if duplicates:
        raise ValueError("Duplicate source channel names: " + ", ".join(duplicates[:20]))
    return channels


def unwrap_elahmad(raw_url: str) -> str | None:
    """Convert PITA's local helper page into its actual Elahmad destination URL."""
    query = urlsplit(raw_url).query
    params = parse_qs(query, keep_blank_values=True)
    page = (params.get("url") or params.get("src") or params.get("page") or [""])[0].strip()
    if params.get("url") or params.get("src"):
        parsed = urlsplit(page)
        page = parsed.path + (("?" + parsed.query) if parsed.query else "")
    elif params.get("id"):
        template = ELAHMAD_TEMPLATES.get((params.get("tpl") or ["glarb"])[0], ELAHMAD_TEMPLATES["glarb"])
        page = template + quote(params["id"][0], safe="")
    page = re.sub(r"^https?://[^/]+", "", page, flags=re.I)
    page = re.sub(r"^/?tv/", "", page, flags=re.I).lstrip("/")
    if not page or page.startswith(("..", "//")):
        return None
    return ELAHMAD_BASE + page


def convert_url(raw_url: Any) -> str | None:
    if not isinstance(raw_url, str) or not raw_url.strip():
        return None
    url = raw_url.strip()
    if url.startswith("{proxy}"):
        url = PITA_PROXY_BASE + url[len("{proxy}"):]
    elif re.match(r"^watch-elahmad(?:-popup)?\.html\?", url, flags=re.I):
        url = unwrap_elahmad(url) or ""
    elif re.match(r"^(?:watch|watch-beinnews-popup)\.html\?", url, flags=re.I):
        # These are PITA-app-only helper pages. Their channels have separate
        # absolute/proxy servers; do not publish a dead relative path.
        return None
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    return url


def player_type(raw_type: Any) -> str | None:
    kind = str(raw_type or "hls").lower()
    if kind in ("hls", "ts", "tsaac", "auto"):
        return "v"
    if kind == "iframe":
        return "i"
    return None


def destination_name(source_channel: dict[str, Any]) -> str:
    name = str(source_channel["name"]).strip()
    return NAME_MAP.get(name, name)


def categories_for(source_channel: dict[str, Any]) -> list[str]:
    groups = source_channel.get("groups")
    if not isinstance(groups, list):
        return []
    return list(dict.fromkeys(GROUP_LABELS.get(str(group), str(group)) for group in groups if str(group).strip()))


def merge_categories(existing: Any, additions: list[str]) -> str:
    values = [part.strip() for part in str(existing or "").split(";") if part.strip()]
    for value in additions:
        if value and value not in values:
            values.append(value)
    return ";".join(values) if values else "عام"


def source_servers(channel: dict[str, Any]) -> tuple[list[dict[str, str]], int]:
    raw = channel.get("servers")
    entries = raw if isinstance(raw, list) else ([{"url": channel.get("url"), "type": channel.get("type")}] if channel.get("url") else [])
    converted = []
    seen: set[str] = set()
    for server in entries:
        if not isinstance(server, dict):
            continue
        url = convert_url(server.get("url"))
        kind = player_type(server.get("type") or channel.get("type"))
        if not url or not kind or url in seen:
            continue
        seen.add(url)
        converted.append({"u": url, "t": kind})
    return converted, len(entries)


def validate_destination(data: Any) -> list[dict[str, Any]]:
    if not isinstance(data, list) or len(data) < 200:
        raise ValueError("channels.json is not a valid channel array")
    for channel in data:
        if not isinstance(channel, dict) or not isinstance(channel.get("n"), str):
            raise ValueError("Invalid destination channel record")
        servers = channel.get("s", [])
        if not isinstance(servers, list):
            raise ValueError(f"Invalid server list for {channel['n']}")
        for server in servers:
            if not isinstance(server, dict) or not isinstance(server.get("u"), str):
                raise ValueError(f"Invalid server entry for {channel['n']}")
    return data


def validate_managed_servers(data: list[dict[str, Any]]) -> int:
    count = 0
    for channel in data:
        for server in channel.get("s", []):
            if not str(server.get("n", "")).startswith(MANAGED_PREFIX):
                continue
            parts = urlsplit(server["u"])
            if parts.scheme not in ("http", "https") or not parts.hostname:
                raise ValueError(f"Invalid imported URL in {channel['n']}")
            if server.get("t") not in ("v", "i"):
                raise ValueError(f"Invalid imported player type in {channel['n']}")
            count += 1
    return count


def atomic_write(data: list[dict[str, Any]]) -> None:
    fd, temporary = tempfile.mkstemp(prefix="channels.json.", suffix=".tmp", dir=ROOT)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        Path(temporary).replace(DEST)
    except Exception:
        Path(temporary).unlink(missing_ok=True)
        raise


def self_test() -> int:
    assert convert_url("{proxy}?c=sample") == PITA_PROXY_BASE + "?c=sample"
    assert convert_url("watch-elahmad-popup.html?url=https%3A%2F%2Fwww.elahmad.ru%2Ftv%2Fmobiletv%2Fglarb.php%3Fid%3Dtest") == ELAHMAD_BASE + "mobiletv/glarb.php?id=test"
    assert convert_url("watch.html?id=sport1") is None
    assert player_type("hls") == "v" and player_type("iframe") == "i"
    log("SELF-TEST PASSED")
    return 0


def run(dry_run: bool) -> int:
    source = fetch_private_source()
    source_channels = parse_channels(source)
    destination = validate_destination(json.loads(DEST.read_text(encoding="utf-8")))

    removed_old = 0
    had_managed: set[int] = set()
    for channel in destination:
        servers = channel.get("s", [])
        if any(str(server.get("n", "")).startswith(MANAGED_PREFIX) for server in servers):
            had_managed.add(id(channel))
        kept = [server for server in servers if not str(server.get("n", "")).startswith(MANAGED_PREFIX)]
        removed_old += len(servers) - len(kept)
        channel["s"] = kept

    # Remove the orphan created by the original 17-name-only importer.
    destination[:] = [
        channel for channel in destination
        if not (normalize_name(channel.get("n")) == "alwan sport 8" and id(channel) in had_managed and not channel.get("s"))
    ]

    by_name: dict[str, list[dict[str, Any]]] = {}
    for channel in destination:
        by_name.setdefault(normalize_name(channel["n"]), []).append(channel)

    created = updated = imported = skipped = 0
    no_portable: list[str] = []
    for source_channel in source_channels:
        name = destination_name(source_channel)
        key = normalize_name(name)
        candidates = by_name.get(key, [])
        target = next((item for item in candidates if str(item.get("n", "")).strip() == name), None) or (candidates[0] if candidates else None)
        groups = categories_for(source_channel)
        if target is None:
            target = {"n": name, "c": ";".join(groups) or "عام", "s": []}
            if isinstance(source_channel.get("logo"), str):
                target["logo"] = source_channel["logo"]
            destination.append(target)
            by_name.setdefault(key, []).append(target)
            created += 1
        else:
            updated += 1
            target["c"] = merge_categories(target.get("c"), groups)
            if not target.get("logo") and isinstance(source_channel.get("logo"), str):
                target["logo"] = source_channel["logo"]

        if not isinstance(target.get("s"), list):
            raise ValueError(f"Malformed destination servers for {name}")
        servers, raw_count = source_servers(source_channel)
        skipped += raw_count - len(servers)
        if not servers:
            no_portable.append(name)
        existing_urls = {server.get("u") for server in target["s"] if isinstance(server, dict)}
        sequence = 1
        for server in servers:
            if server["u"] in existing_urls:
                continue
            target["s"].insert(0, {
                "n": f"{MANAGED_PREFIX}{sequence}",
                "u": server["u"],
                "t": server["t"],
            })
            existing_urls.add(server["u"])
            sequence += 1
            imported += 1

    if no_portable:
        raise ValueError("Source channels without portable servers: " + ", ".join(no_portable))
    managed_count = validate_managed_servers(destination)
    if managed_count < 250:
        raise ValueError(f"Only {managed_count} imported servers validated; refusing to write")
    if len(destination) < len(source_channels):
        raise ValueError("Destination channel count is unexpectedly smaller than source")

    log(f"Source channels parsed: {len(source_channels)}")
    log(f"Destination channels after sync: {len(destination)}")
    log(f"New channel records: {created}")
    log(f"Existing channel records updated: {updated}")
    log(f"Imported portable servers: {imported}")
    log(f"PITA helper-only fallback links skipped: {skipped}")
    log(f"Previous PITA-managed entries replaced: {removed_old}")
    log(f"Validated PITA-managed servers in output: {managed_count}")
    if dry_run:
        log("DRY RUN: channels.json was not changed.")
        return 0
    atomic_write(destination)
    log("SUCCESS: all source channel records synchronized.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    try:
        return self_test() if args.self_test else run(args.dry_run)
    except Exception as exc:
        log(f"SYNC FAILED: {type(exc).__name__}: {exc}")
        log("channels.json was not written.")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
