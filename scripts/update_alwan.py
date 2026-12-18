#!/usr/bin/env python3
"""Conservative automatic refresh of authorized Alwan links in yalla-data/channels.json."""
from __future__ import annotations
import argparse
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
CHANNELS_FILE = ROOT / "channels.json"
SOURCE_HOME = "https://alwanlive.stream/"
SOURCE_APP_JS = "https://alwanlive.stream/app.js?v=20261009-PREMIUM"
USER_AGENT = "Mozilla/5.0 (compatible; YallaGoalChannelUpdater/1.0)"
MAX_SOURCE_BYTES = 3_000_000
MAX_VERIFIED_SERVERS = 3
TIMEOUT = 15
URL_FIELDS = ("url", "stream", "stream_url", "hls", "m3u8", "src", "link", "source", "playback")
NAME_FIELDS = ("name", "title", "label", "channel")
ID_FIELDS = ("id", "key", "slug", "channel_id", "num", "number")

TARGETS: dict[str, dict[str, Any]] = {}
for n in range(1, 9):
    TARGETS[f"alwan{n}"] = {
        "source_names": [f"ALWAN SPORT {n}", f"ALWAN SPORT {n:02d}"],
        "display": f"Alwan Sport {n}",
        "aliases": [f"Alwan Sport {n}", f"ALWAN SPORT {n:02d}"],
        "category": "كرة قدم",
    }
TARGETS.update({
    "ava": {"source_names": ["AVA", "AVA SPORT"], "display": "AVA SPORT", "aliases": ["AVA SPORT"], "category": "كرة قدم"},
    "nrt": {"source_names": ["NRT", "NRT SPORT"], "display": "NRT SPORT", "aliases": ["NRT SPORT"], "category": "كرة قدم"},
    "aso": {"source_names": ["ASO SPORT"], "display": "ASO SPORT", "aliases": ["ASO SPORT"], "category": "كرة قدم"},
})
for n in range(1, 4):
    TARGETS[f"falcon{n}"] = {
        "source_names": [f"FALCON EYE {n}"], "display": f"FALCON EYE {n}",
        "aliases": [f"FALCON EYE {n}"], "category": "كرة قدم",
    }
    TARGETS[f"thamania{n}"] = {
        "source_names": [f"Thamanya {n}", f"Thmaniya {n}", f"Thmanyah {n}"],
        "display": f"Thmanyah {n}",
        "aliases": [f"Thmanyah {n}", f"Thamanya {n}", f"Thmaniya {n}"],
        "category": "كرة قدم",
    }


def log(msg: str) -> None:
    print(msg, flush=True)


def normalize_name(value: Any) -> str:
    text = re.sub(r"\s+", " ", str(value or "").strip().casefold())
    return re.sub(r"\bsport\s+0+(\d+)\b", r"sport \1", text)


def is_hls_url(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    low = value.strip().lower()
    return low.startswith(("http://", "https://")) and (".m3u8" in low or "mpegurl" in low)


def mask_url(value: str) -> str:
    try:
        p = urllib.parse.urlsplit(value)
        return f"{p.scheme}://{p.hostname or 'unknown-host'}{'/…' if p.path else ''}"
    except Exception:
        return "[URL hidden]"


class JSParseError(ValueError):
    pass


class JSParser:
    """Parse literal JS data only. Never evaluate or execute source code."""
    def __init__(self, source: str):
        self.s, self.i, self.n = source, 0, len(source)

    def space(self):
        while self.i < self.n:
            if self.s[self.i].isspace():
                self.i += 1
            elif self.s.startswith("//", self.i):
                end = self.s.find("\n", self.i + 2)
                self.i = self.n if end < 0 else end + 1
            elif self.s.startswith("/*", self.i):
                end = self.s.find("*/", self.i + 2)
                if end < 0:
                    raise JSParseError("unterminated comment")
                self.i = end + 2
            else:
                break

    def string(self) -> str:
        quote = self.s[self.i]
        self.i += 1
        out = []
        while self.i < self.n:
            ch = self.s[self.i]
            self.i += 1
            if ch == quote:
                return "".join(out)
            if ch != "\\":
                out.append(ch)
                continue
            if self.i >= self.n:
                break
            esc = self.s[self.i]
            self.i += 1
            table = {"n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f", "v": "\v", "0": "\0"}
            if esc in table:
                out.append(table[esc])
            elif esc == "u" and self.i + 4 <= self.n:
                try:
                    out.append(chr(int(self.s[self.i:self.i + 4], 16)))
                    self.i += 4
                except ValueError:
                    out.append("u")
            elif esc == "x" and self.i + 2 <= self.n:
                try:
                    out.append(chr(int(self.s[self.i:self.i + 2], 16)))
                    self.i += 2
                except ValueError:
                    out.append("x")
            else:
                out.append(esc)
        raise JSParseError("unterminated string")

    def value(self):
        self.space()
        if self.i >= self.n:
            raise JSParseError("unexpected end")
        ch = self.s[self.i]
        if ch in "\"'`":
            return self.string()
        if ch == "{":
            return self.object()
        if ch == "[":
            return self.array()
        m = re.match(r"-?(?:0[xX][0-9a-fA-F]+|\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)", self.s[self.i:])
        if m:
            token = m.group(0)
            self.i += len(token)
            try:
                return int(token, 0) if token.lower().startswith("0x") or re.fullmatch(r"-?\d+", token) else float(token)
            except ValueError:
                return token
        m = re.match(r"[A-Za-z_$][A-Za-z0-9_$]*", self.s[self.i:])
        if m:
            token = m.group(0)
            self.i += len(token)
            if token == "true": return True
            if token == "false": return False
            if token in ("null", "undefined", "NaN"): return None
            return token
        raise JSParseError(f"unsupported literal at {self.i}")

    def key(self):
        self.space()
        if self.i >= self.n:
            raise JSParseError("missing key")
        if self.s[self.i] in "\"'`":
            return self.string()
        m = re.match(r"(?:[A-Za-z_$][A-Za-z0-9_$]*|\d+)", self.s[self.i:])
        if not m:
            raise JSParseError("bad key")
        self.i += len(m.group(0))
        return m.group(0)

    def object(self):
        self.i += 1
        result = {}
        while True:
            self.space()
            if self.i >= self.n:
                raise JSParseError("unterminated object")
            if self.s[self.i] == "}":
                self.i += 1
                return result
            key = self.key()
            self.space()
            if self.i >= self.n or self.s[self.i] != ":":
                raise JSParseError("expected colon")
            self.i += 1
            result[key] = self.value()
            self.space()
            if self.i < self.n and self.s[self.i] == ",":
                self.i += 1
                continue
            if self.i < self.n and self.s[self.i] == "}":
                continue
            raise JSParseError("expected comma or }")

    def array(self):
        self.i += 1
        result = []
        while True:
            self.space()
            if self.i >= self.n:
                raise JSParseError("unterminated array")
            if self.s[self.i] == "]":
                self.i += 1
                return result
            result.append(self.value())
            self.space()
            if self.i < self.n and self.s[self.i] == ",":
                self.i += 1
                continue
            if self.i < self.n and self.s[self.i] == "]":
                continue
            raise JSParseError("expected comma or ]")


def match_array_end(source: str, start: int) -> int:
    depth, i, n = 0, start, len(source)
    while i < n:
        ch = source[i]
        if ch in "\"'`":
            quote = ch
            i += 1
            while i < n:
                if source[i] == "\\":
                    i += 2
                    continue
                if source[i] == quote:
                    i += 1
                    break
                i += 1
            continue
        if source.startswith("//", i):
            end = source.find("\n", i + 2)
            i = n if end < 0 else end + 1
            continue
        if source.startswith("/*", i):
            end = source.find("*/", i + 2)
            if end < 0:
                return -1
            i = end + 2
            continue
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def parse_literal_at(source: str, start: int):
    try:
        parser = JSParser(source[start:])
        value = parser.value()
        return value, start + parser.i
    except (JSParseError, RecursionError):
        return None


def extract_candidates(source: str) -> dict[str, list[str]]:
    urls_by_name: dict[str, list[str]] = {}
    ids_by_name: dict[str, set[str]] = {}
    i = 0
    while i < len(source):
        if source[i] in "\"'`":
            quote = source[i]
            i += 1
            while i < len(source):
                if source[i] == "\\":
                    i += 2
                    continue
                if source[i] == quote:
                    i += 1
                    break
                i += 1
            continue
        if source.startswith("//", i):
            end = source.find("\n", i + 2)
            i = len(source) if end < 0 else end + 1
            continue
        if source.startswith("/*", i):
            end = source.find("*/", i + 2)
            i = len(source) if end < 0 else end + 2
            continue
        if source[i] == "[":
            end = match_array_end(source, i)
            if end > i:
                parsed = parse_literal_at(source, i)
                if parsed and parsed[1] <= end + 1 and isinstance(parsed[0], list):
                    for item in parsed[0]:
                        if not isinstance(item, dict):
                            continue
                        name = next((item.get(k) for k in NAME_FIELDS if isinstance(item.get(k), str) and item.get(k).strip()), None)
                        if not name:
                            continue
                        norm = normalize_name(name)
                        cid = next((item.get(k) for k in ID_FIELDS if item.get(k) is not None), None)
                        if cid is not None:
                            ids_by_name.setdefault(norm, set()).add(str(cid))
                        for field in URL_FIELDS:
                            url = item.get(field)
                            if is_hls_url(url):
                                urls_by_name.setdefault(norm, []).append(url.strip())
                                break
                i = end + 1
                continue
        i += 1

    found = re.search(r"\bchannelServers\s*=\s*", source)
    if found:
        parsed = parse_literal_at(source, found.end())
        if parsed and isinstance(parsed[0], dict):
            names_by_id = {}
            for name, ids in ids_by_name.items():
                for cid in ids:
                    names_by_id.setdefault(cid, []).append(name)
            for cid, servers in parsed[0].items():
                if not isinstance(servers, list):
                    continue
                for name in names_by_id.get(str(cid), []):
                    for server in servers:
                        candidate = server
                        if isinstance(server, dict):
                            candidate = next((server.get(k) for k in URL_FIELDS if isinstance(server.get(k), str)), None)
                        if is_hls_url(candidate):
                            urls_by_name.setdefault(name, []).append(candidate.strip())

    return {name: list(dict.fromkeys(urls)) for name, urls in urls_by_name.items()}


def fetch_text(url: str, limit: int = MAX_SOURCE_BYTES) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        raw = response.read(limit + 1)
        if len(raw) > limit:
            raise ValueError("source file exceeds size limit")
        return raw.decode("utf-8-sig", errors="replace")


def find_source() -> tuple[str, str]:
    failures = []
    try:
        text = fetch_text(SOURCE_APP_JS)
        if "ALWAN" in text.upper() and ("channelServers" in text or "channels" in text):
            return SOURCE_APP_JS, text
        failures.append("versioned script did not contain expected data")
    except Exception as exc:
        failures.append(f"versioned script unavailable ({type(exc).__name__})")
    try:
        html = fetch_text(SOURCE_HOME, 1_000_000)
        scripts = []
        for src in re.findall(r"<script\b[^>]*\bsrc\s*=\s*['\"]([^'\"]+)['\"]", html, re.I):
            url = urllib.parse.urljoin(SOURCE_HOME, src)
            parts = urllib.parse.urlsplit(url)
            if parts.scheme in ("http", "https") and parts.netloc == urllib.parse.urlsplit(SOURCE_HOME).netloc and parts.path.lower().endswith(".js"):
                scripts.append(url)
        scripts.sort(key=lambda u: (0 if "app" in urllib.parse.urlsplit(u).path.lower() else 1, u))
        for url in scripts[:20]:
            try:
                text = fetch_text(url)
            except Exception:
                continue
            if "ALWAN" in text.upper() and ("channelServers" in text or "channels" in text):
                return url, text
        failures.append("no same-origin script contained expected channel data")
    except Exception as exc:
        failures.append(f"source home unavailable ({type(exc).__name__})")
    raise RuntimeError("; ".join(failures))


def verify_hls(url: str) -> tuple[bool, str]:
    # No proxy fallback or spoofed origin/referer: only links the app can request directly.
    request = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "application/vnd.apple.mpegurl,application/x-mpegURL,*/*",
        "Range": "bytes=0-2047",
    })
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            status = response.status
            head = response.read(2048).decode("utf-8", errors="replace").lstrip("\ufeff\r\n\t ")
            content_type = (response.headers.get("Content-Type") or "").lower()
        if status not in (200, 206):
            return False, f"HTTP {status}"
        if head.startswith("#EXTM3U") or "mpegurl" in content_type:
            return True, "valid HLS playlist"
        return False, "not an HLS playlist"
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code}"
    except Exception as exc:
        return False, type(exc).__name__


def apply_verified(channels: list[dict[str, Any]], spec: dict[str, Any], verified: list[str]) -> bool:
    if not verified:
        return False
    aliases = {normalize_name(name) for name in spec["aliases"]}
    channel = next((c for c in channels if normalize_name(c.get("n")) in aliases), None)
    if channel is None:
        channel = {"n": spec["display"], "c": spec["category"], "s": []}
        channels.append(channel)
    if not isinstance(channel.get("s"), list):
        channel["s"] = []
    old_servers = channel["s"]
    old_urls = {str(s.get("u", "")) for s in old_servers if isinstance(s, dict)}
    new_servers = [
        {"n": f"Alwan تلقائي {i}", "u": url, "t": "v"}
        for i, url in enumerate(verified, 1) if url not in old_urls
    ]
    if not new_servers:
        return False
    channel["s"] = new_servers + old_servers
    return True


def atomic_write(path: Path, data: Any) -> None:
    fd, temp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        Path(temp_name).replace(path)
    except Exception:
        Path(temp_name).unlink(missing_ok=True)
        raise


def self_test() -> int:
    sample = r'''const channels = [
      { id: 1, name: "ALWAN SPORT 1", url: "https://media.example/main.m3u8" },
      { id: 9, name: "NRT SPORT", url: "https://media.example/nrt.m3u8" },
      { id: 10, name: 'Thamanya 1', url: 'https://media.example/thamanya.m3u8' },
    ];
    const channelServers = {
      1: ["https://media.example/backup1.m3u8", "https://media.example/backup2.m3u8"],
      9: ["https://media.example/nrt-backup.m3u8"],
    };'''
    found = extract_candidates(sample)
    assert len(found.get(normalize_name("ALWAN SPORT 1"), [])) == 3
    assert len(found.get(normalize_name("NRT SPORT"), [])) == 2
    assert found.get(normalize_name("Thamanya 1")) == ["https://media.example/thamanya.m3u8"]
    log("SELF-TEST PASSED")
    return 0


def run(args: argparse.Namespace) -> int:
    try:
        channels = json.loads(CHANNELS_FILE.read_text(encoding="utf-8"))
    except Exception as exc:
        log(f"ERROR: channels.json could not be read ({type(exc).__name__})")
        return 2
    if not isinstance(channels, list):
        log("ERROR: channels.json must be a JSON array")
        return 2
    selected = [k.strip().lower() for k in (args.only.split(",") if args.only else TARGETS)]
    unknown = [k for k in selected if k and k not in TARGETS]
    if unknown:
        log("ERROR: unknown channel key(s): " + ", ".join(unknown))
        return 2
    selected = list(dict.fromkeys(k for k in selected if k))
    try:
        source_url, source_text = find_source()
    except Exception as exc:
        log(f"SOURCE UNAVAILABLE: {exc}")
        log("No changes written; all previous channel URLs were preserved.")
        return 1

    url_map = extract_candidates(source_text)
    if not url_map:
        log("No direct HLS candidates found; no files were changed.")
        return 1

    changed = 0
    for key in selected:
        spec = TARGETS[key]
        candidates = []
        for source_name in spec["source_names"]:
            candidates.extend(url_map.get(normalize_name(source_name), []))
        candidates = list(dict.fromkeys(candidates))
        if not candidates:
            log(f"{key}: no candidates; keeping existing data")
            continue
        verified = []
        for url in candidates:
            ok, reason = verify_hls(url)
            log(f"{key}: {mask_url(url)} -> {'OK' if ok else 'rejected'} ({reason})")
            if ok:
                verified.append(url)
                if len(verified) >= MAX_VERIFIED_SERVERS:
                    break
            time.sleep(0.2)
        if apply_verified(channels, spec, verified):
            changed += 1
            log(f"{key}: added {len(verified)} verified server(s); existing servers kept as fallback")
        elif not verified:
            log(f"{key}: every candidate failed; old links retained")
        else:
            log(f"{key}: verified links already present; no change")

    if changed and not args.dry_run:
        atomic_write(CHANNELS_FILE, channels)
        log(f"channels.json updated for {changed} channel(s)")
    elif changed:
        log(f"DRY RUN: {changed} channel(s) would change; no file written")
    else:
        log("No verified changes; channels.json was not written")
    log(f"Source checked: {urllib.parse.urlsplit(source_url).hostname or 'unknown'}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--only", default="", help="comma-separated keys: alwan1..8,ava,nrt,aso,falcon1..3,thamania1..3")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    return self_test() if args.self_test else run(args)


if __name__ == "__main__":
    sys.exit(main())
