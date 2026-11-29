#!/usr/bin/env python3
"""
Poll New Zealand CAP (Common Alerting Protocol) feeds and post alerts that
affect your location to a Discord webhook.

Stdlib only. Python 3.9+.

Feeds:
  - MetService severe weather watches/warnings
  - NEMA / Civil Defence Emergency Mobile Alerts
  - GeoNet earthquakes

Usage:
  DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/... python3 capbot.py --loop 120
  python3 capbot.py --once            # single pass (for cron)
  python3 capbot.py --once --dry-run  # print what would be posted
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

# ---------------------------------------------------------------- config ---

FEEDS = {
    "MetService": "https://alerts.metservice.com/cap/rss",
    "Civil Defence": "https://alerthub.civildefence.govt.nz/rss/pwp",
    "GeoNet": "https://api.geonet.org.nz/cap/1.2/GPA1.0/feed/atom1.0/quake",
}

# Points you care about (lat, lon). Defaults cover Auckland broadly.
# Override with CAP_LOCATIONS="-36.85,174.76;-36.90,174.80"
DEFAULT_LOCATIONS = [
    (-36.8485, 174.7633),  # Auckland CBD
    (-36.7300, 174.7000),  # North Shore / Albany
    (-36.9900, 174.8800),  # Manukau
    (-36.8700, 174.6300),  # West Auckland
]

# An alert matches if its area is within this many km of any location.
BUFFER_KM = float(os.environ.get("CAP_BUFFER_KM", "10"))

# GeoNet emits CAP for lots of small quakes. Ignore below this magnitude.
MIN_QUAKE_MAG = float(os.environ.get("CAP_MIN_QUAKE_MAG", "3.5"))

# Optional ping for serious alerts (embeds alone never notify anyone).
# CAP_PING = a role ID (e.g. 123456789012345678), or "here" / "everyone".
CAP_PING = os.environ.get("CAP_PING", "").strip()
PING_SEVERITIES = set(os.environ.get("CAP_PING_SEVERITIES", "Severe,Extreme").split(","))

USER_AGENT = "nz-cap-discord/1.0"
NS_CAP = "{urn:oasis:names:tc:emergency:cap:1.2}"
NS_ATOM = "{http://www.w3.org/2005/Atom}"

SEVERITY_COLOURS = {
    "Extreme": 0x8B0000,
    "Severe": 0xE53935,
    "Moderate": 0xFB8C00,
    "Minor": 0xFDD835,
    "Unknown": 0x9E9E9E,
}

# ------------------------------------------------------------------ http ---


def http_get(url: str, timeout: int = 20) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def discord_post(webhook: str, payload: dict) -> None:
    data = json.dumps(payload).encode()
    for attempt in range(5):
        req = urllib.request.Request(
            webhook,
            data=data,
            headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
            method="POST",
        )
        try:
            urllib.request.urlopen(req, timeout=20).read()
            return
        except urllib.error.HTTPError as e:
            if e.code == 429:  # rate limited
                retry = float(json.loads(e.read() or b"{}").get("retry_after", 2))
                time.sleep(retry + 0.5)
                continue
            raise
    raise RuntimeError("Discord rate limit retries exhausted")


# ------------------------------------------------------------- geometry ---


def km_between(a: tuple[float, float], b: tuple[float, float]) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (*a, *b))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 6371 * 2 * math.asin(math.sqrt(h))


def point_in_polygon(pt, poly) -> bool:
    y, x = pt
    inside = False
    for (y1, x1), (y2, x2) in zip(poly, poly[1:] + poly[:1]):
        if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
            inside = not inside
    return inside


def km_to_segment(pt, a, b) -> float:
    # local equirectangular projection around pt; fine at these distances
    k = math.cos(math.radians(pt[0]))
    def xy(p):
        return ((p[1] - pt[1]) * k * 111.32, (p[0] - pt[0]) * 110.57)
    (ax, ay), (bx, by) = xy(a), xy(b)
    dx, dy = bx - ax, by - ay
    t = 0.0 if dx == dy == 0 else max(0.0, min(1.0, -(ax * dx + ay * dy) / (dx * dx + dy * dy)))
    return math.hypot(ax + t * dx, ay + t * dy)


def km_to_polygon(pt, poly) -> float:
    if point_in_polygon(pt, poly):
        return 0.0
    return min(km_to_segment(pt, a, b) for a, b in zip(poly, poly[1:] + poly[:1]))


# ------------------------------------------------------------------ CAP ---


@dataclass
class Alert:
    source: str
    identifier: str
    msg_type: str
    status: str
    sent: str
    event: str = ""
    headline: str = ""
    description: str = ""
    instruction: str = ""
    severity: str = "Unknown"
    urgency: str = ""
    certainty: str = ""
    onset: str = ""
    expires: str = ""
    web: str = ""
    area_desc: list[str] = field(default_factory=list)
    polygons: list[list[tuple[float, float]]] = field(default_factory=list)
    circles: list[tuple[tuple[float, float], float]] = field(default_factory=list)
    params: dict[str, str] = field(default_factory=dict)

    def distance_km(self, pt) -> float | None:
        ds = [km_to_polygon(pt, p) for p in self.polygons]
        ds += [max(0.0, km_between(pt, c) - r) for c, r in self.circles]
        return min(ds) if ds else None


def _t(el, tag) -> str:
    x = el.find(NS_CAP + tag)
    return (x.text or "").strip() if x is not None else ""


def parse_cap(xml: bytes, source: str) -> Alert:
    root = ET.fromstring(xml)
    a = Alert(
        source=source,
        identifier=_t(root, "identifier"),
        msg_type=_t(root, "msgType"),
        status=_t(root, "status"),
        sent=_t(root, "sent"),
    )
    info = root.find(NS_CAP + "info")  # NZ feeds use one English <info>
    if info is None:
        return a
    for f in ("event", "headline", "description", "instruction", "urgency",
              "certainty", "onset", "expires", "web"):
        setattr(a, f, _t(info, f))
    a.severity = _t(info, "severity") or "Unknown"
    for p in info.findall(NS_CAP + "parameter"):
        a.params[_t(p, "valueName")] = _t(p, "value")
    for area in info.findall(NS_CAP + "area"):
        if d := _t(area, "areaDesc"):
            a.area_desc.append(d)
        for poly in area.findall(NS_CAP + "polygon"):
            pts = [tuple(map(float, c.split(","))) for c in (poly.text or "").split()]
            if len(pts) >= 3:
                a.polygons.append(pts)
        for circ in area.findall(NS_CAP + "circle"):
            centre, radius = (circ.text or "").split()
            a.circles.append((tuple(map(float, centre.split(","))), float(radius)))
    return a


def feed_entries(xml: bytes) -> list[tuple[str, str]]:
    """Return [(guid, cap_url)] for an RSS or Atom feed."""
    root = ET.fromstring(xml)
    out = []
    for item in root.iter("item"):  # RSS
        link = (item.findtext("link") or "").strip()
        guid = (item.findtext("guid") or link).strip()
        if link:
            out.append((guid, link))
    for entry in root.iter(NS_ATOM + "entry"):  # Atom
        guid = (entry.findtext(NS_ATOM + "id") or "").strip()
        for link in entry.findall(NS_ATOM + "link"):
            if link.get("type") == "application/cap+xml":
                out.append((guid, link.get("href")))
    return out


# -------------------------------------------------------------- discord ---


def clip(s: str, n: int) -> str:
    return s if len(s) <= n else s[: n - 1] + "…"


def build_embed(a: Alert, dist: float) -> dict:
    colour = SEVERITY_COLOURS.get(a.severity, 0x9E9E9E)
    if hexc := a.params.get("ColourCodeHex"):
        try:
            colour = int(hexc.lstrip("#"), 16)
        except ValueError:
            pass
    prefix = {"Update": "[UPDATE] ", "Cancel": "[CANCELLED] "}.get(a.msg_type, "")
    fields = [
        {"name": "Severity", "value": a.severity or "-", "inline": True},
        {"name": "Urgency", "value": a.urgency or "-", "inline": True},
        {"name": "Certainty", "value": a.certainty or "-", "inline": True},
    ]
    if a.onset:
        fields.append({"name": "From", "value": discord_time(a.onset), "inline": True})
    if a.expires:
        fields.append({"name": "Until", "value": discord_time(a.expires), "inline": True})
    if a.area_desc:
        fields.append({"name": "Area", "value": clip("; ".join(a.area_desc), 1024), "inline": False})
    if a.instruction:
        fields.append({"name": "What to do", "value": clip(a.instruction, 1024), "inline": False})
    near = "inside alert area" if dist == 0 else f"{max(dist, 1):.0f} km from alert area"
    return {
        "title": clip(prefix + (a.headline or a.event or "Alert"), 256),
        "description": clip(a.description, 4000),
        "url": a.web or None,
        "color": colour,
        "fields": fields,
        "footer": {"text": f"{a.source} · {near}"},
        "timestamp": a.sent or None,
    }


def discord_time(iso: str) -> str:
    from datetime import datetime
    try:
        ts = int(datetime.fromisoformat(iso).timestamp())
        return f"<t:{ts}:f> (<t:{ts}:R>)"
    except ValueError:
        return iso


# ----------------------------------------------------------------- main ---


def load_locations() -> list[tuple[float, float]]:
    env = os.environ.get("CAP_LOCATIONS")
    if not env:
        return DEFAULT_LOCATIONS
    return [tuple(map(float, p.split(","))) for p in env.split(";") if p.strip()]


def run_once(state_path: Path, webhook: str | None, dry_run: bool, post_existing: bool) -> None:
    first_run = not state_path.exists()
    seen: dict[str, float] = json.loads(state_path.read_text()) if not first_run else {}
    locations = load_locations()
    now = time.time()

    for source, url in FEEDS.items():
        try:
            entries = feed_entries(http_get(url))
        except Exception as e:
            print(f"[{source}] feed error: {e}", file=sys.stderr)
            continue

        for guid, cap_url in entries:
            key = f"{source}|{guid}"
            if key in seen:
                continue
            try:
                alert = parse_cap(http_get(cap_url), source)
            except Exception as e:
                print(f"[{source}] CAP error {cap_url}: {e}", file=sys.stderr)
                continue  # retry next poll

            seen[key] = now
            if first_run and not post_existing:
                continue  # seed state without spamming the channel
            if alert.status != "Actual":
                continue
            if source == "GeoNet":
                # GeoNet re-issues CAP as a quake's solution is revised; post once per quake
                qkey = f"GeoNet-quake|{alert.params.get('PublicID', guid)}"
                if qkey in seen:
                    continue
                try:
                    if float(alert.params.get("Magnitude", "0")) < MIN_QUAKE_MAG:
                        continue
                except ValueError:
                    pass
                seen[qkey] = now

            dists = [d for pt in locations if (d := alert.distance_km(pt)) is not None]
            if not dists:
                # No geometry: fall back to matching area text
                if not any("auckland" in d.lower() for d in alert.area_desc):
                    continue
                dist = 0.0
            else:
                dist = min(dists)
                if dist > BUFFER_KM:
                    continue

            embed = build_embed(alert, dist)
            print(f"[{source}] MATCH: {embed['title']} ({embed['footer']['text']})")
            if not dry_run and webhook:
                payload = {"username": "NZ Alerts", "embeds": [embed],
                           "allowed_mentions": {"parse": []}}
                if CAP_PING and alert.severity in PING_SEVERITIES and alert.msg_type != "Cancel":
                    if CAP_PING in ("here", "everyone"):
                        payload["content"] = f"@{CAP_PING}"
                        payload["allowed_mentions"] = {"parse": ["everyone"]}
                    else:
                        payload["content"] = f"<@&{CAP_PING}>"
                        payload["allowed_mentions"] = {"roles": [CAP_PING]}
                discord_post(webhook, payload)
                time.sleep(1)

    # forget entries older than 14 days
    seen = {k: v for k, v in seen.items() if now - v < 14 * 86400}
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(seen))
    tmp.replace(state_path)
    if first_run and not post_existing:
        print(f"First run: recorded {len(seen)} existing alerts; new ones will be posted from now on.")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--once", action="store_true", help="single pass then exit (default)")
    g.add_argument("--loop", type=int, metavar="SECONDS", help="poll forever at this interval")
    ap.add_argument("--dry-run", action="store_true", help="print matches, don't post")
    ap.add_argument("--post-existing", action="store_true",
                    help="on first run, post currently active matching alerts too")
    ap.add_argument("--state", default=os.environ.get("CAP_STATE", "state.json"))
    args = ap.parse_args()

    webhook = os.environ.get("DISCORD_WEBHOOK_URL")
    if not webhook and not args.dry_run:
        sys.exit("Set DISCORD_WEBHOOK_URL (or use --dry-run)")

    state = Path(args.state)
    while True:
        try:
            run_once(state, webhook, args.dry_run, args.post_existing)
        except Exception as e:
            print(f"poll failed: {e}", file=sys.stderr)
        if not args.loop:
            break
        time.sleep(args.loop)


if __name__ == "__main__":
    main()
