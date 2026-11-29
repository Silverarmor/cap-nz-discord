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
import urllib.error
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

# Quakes at or above this magnitude are posted wherever they are in NZ,
# even if the felt area doesn't reach your locations. Set to 0 to turn off.
NATIONWIDE_QUAKE_MAG = float(os.environ.get("CAP_NATIONWIDE_QUAKE_MAG", "6.5"))

# Optional ping for serious alerts (embeds alone never notify anyone).
# CAP_PING = a role ID (e.g. 123456789012345678), or "here" / "everyone".
CAP_PING = os.environ.get("CAP_PING", "").strip()
PING_SEVERITIES = set(os.environ.get("CAP_PING_SEVERITIES", "Severe,Extreme").split(","))

USER_AGENT = "nz-cap-discord/1.0"
NS_CAP = "{urn:oasis:names:tc:emergency:cap:1.2}"
NS_ATOM = "{http://www.w3.org/2005/Atom}"

# Embed stripe colours, picked to stay distinct with red-green colour blindness:
# they differ in lightness and on the blue-yellow axis, not just red vs green.
# Colour is only a hint. Every embed also names the alert type and level in words.
COLOURS = {
    "watch": 0x56B4E9,      # light sky blue (yellow watch)
    "warning": 0xE69F00,    # orange (orange warning)
    "red": 0xB2182B,        # dark red (red warning)
    "quake": 0x5E3C99,      # deep purple (any earthquake)
    "emergency": 0xB2182B,  # dark red (Civil Defence)
    "other": 0x9E9E9E,      # grey (advisories, cancellations, unknown)
}

# Embed thumbnails: OpenMoji icons (https://openmoji.org, CC BY-SA 4.0), by hexcode.
# E09B and E09C are OpenMoji extras, not Unicode emoji. Pinned to a release tag.
ICON_URL = "https://cdn.jsdelivr.net/gh/hfg-gmuend/openmoji@17.0.0/color/618x618/{}.png"
WEATHER_ICONS = [  # first keyword found in event/headline wins
    ("thunder", "26C8"),   # cloud with lightning and rain
    ("snow", "2744"),      # snowflake
    ("wind", "1F4A8"),     # dash (wind)
    ("rain", "1F327"),     # cloud with rain
    ("swell", "1F30A"),    # water wave
]
WEATHER_DEFAULT_ICON = "1F326"  # sun behind rain cloud
QUAKE_ICON = "E09C"             # earthquake (cracked house over seismic waves)
TSUNAMI_ICON = "E09B"           # tsunami (wave over house)
EMERGENCY_ICON = "1F6A8"        # police car light (siren)
DOT = " \u00b7 "

EMBED_MAX = 6000  # Discord rejects embeds whose text adds up to more than this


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
            body = e.read()
            if e.code == 429:  # rate limited
                try:
                    retry = float(json.loads(body or b"{}").get("retry_after", 2))
                except ValueError:
                    retry = 2.0
                time.sleep(retry + 0.5)
                continue
            if e.code >= 500:
                time.sleep(2 ** attempt)
                continue
            raise RuntimeError(f"Discord HTTP {e.code}: {body[:300]!r}") from e
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if attempt == 4:
                raise
            time.sleep(2 ** attempt)
    raise RuntimeError("Discord retries exhausted")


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
            try:
                pts = [tuple(map(float, c.split(","))) for c in (poly.text or "").split()]
            except ValueError:
                continue
            if len(pts) >= 3:
                a.polygons.append(pts)
        for circ in area.findall(NS_CAP + "circle"):
            try:
                centre, radius = (circ.text or "").split()
                a.circles.append((tuple(map(float, centre.split(","))), float(radius)))
            except ValueError:
                pass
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


def classify(a: Alert) -> tuple[str, str, str]:
    """Return (colour key, OpenMoji hexcode, label), e.g. ("warning", "1F327", "WEATHER WARNING · ORANGE")."""
    if a.source == "GeoNet":
        bits = ["EARTHQUAKE"]
        if mag := a.params.get("Magnitude"):
            bits.append(f"M{mag}")
        if inten := a.params.get("Intensity"):
            bits.append(f"{inten} shaking".upper())
        return "quake", QUAKE_ICON, DOT.join(bits)

    text = f"{a.event} {a.headline}".lower()
    if a.source == "Civil Defence":
        icon = TSUNAMI_ICON if "tsunami" in text else EMERGENCY_ICON
        return "emergency", icon, ("EMERGENCY ALERT" + DOT + (a.event or "Civil Defence")).upper()

    # MetService: ColourCode is Yellow (watch), Orange or Red (warnings)
    icon = next((i for k, i in WEATHER_ICONS if k in text), WEATHER_DEFAULT_ICON)
    code = a.params.get("ColourCode", "").lower()
    if code == "red":
        return "red", icon, "WEATHER WARNING" + DOT + "RED"
    if code == "orange" or (not code and "warning" in text):
        return "warning", icon, "WEATHER WARNING" + DOT + "ORANGE"
    if code == "yellow" or (not code and "watch" in text):
        return "watch", icon, "WEATHER WATCH"
    return "other", icon, "WEATHER" + DOT + (a.event or "advisory").upper()


def build_embed(a: Alert, dist: float) -> dict:
    kind, icon, label = classify(a)
    prefix = {"Update": "UPDATED" + DOT, "Cancel": "CANCELLED" + DOT}.get(a.msg_type, "")
    if kind == "quake" and a.msg_type == "Update":
        prefix = ""  # GeoNet sends nearly every quake as an Update; we only post one per quake
    if a.params.get("_upgraded"):
        prefix = "UPGRADED" + DOT  # re-post: a revision raised the shaking to a ping severity
    p = a.params

    if kind == "quake":
        shaking = (p.get("Intensity") or "").capitalize()
        if mmi := p.get("MMI", "").removesuffix(".0"):  # GeoNet sends e.g. "4.0"
            shaking = f"{shaking} (MMI {mmi})" if shaking else f"MMI {mmi}"
        fields = [
            {"name": "Magnitude", "value": p.get("Magnitude") or "-", "inline": True},
            {"name": "Depth", "value": f"{p['Depth']} km" if p.get("Depth") else "-", "inline": True},
            {"name": "Shaking", "value": shaking or "-", "inline": True},
        ]
        if a.onset:
            fields.append({"name": "When", "value": discord_time(a.onset), "inline": False})
        # GeoNet's instruction is the same long drop-cover-hold text every time, so it's left out.
        # We post once per quake and never edit it, so say the figures may be out of date.
        quality = (p.get("Quality") or "unknown").lower()
        if quality == "preliminary":
            note = "*Quality: `preliminary` automatic estimate. May be revised; click title for latest.*"
        else:
            note = f"*Quality: `{quality}`. May have been revised since; click title for latest.*"
        near = "you're inside the felt area" if dist == 0 else f"{max(dist, 1):.0f} km from felt area"
        if p.get("_nationwide"):
            label += DOT + "NATIONWIDE"
            if a.circles:  # GeoNet's circle is centred on the epicentre
                epi = min(km_between(pt, a.circles[0][0]) for pt in load_locations())
                near = f"large quake elsewhere in NZ · epicentre {epi:.0f} km from you"
    else:
        note = ""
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
        # MetService's yellow/orange advice is stock text; red alerts (red warnings and
        # severe thunderstorm warnings) carry advice specific to the event.
        code = a.params.get("ColourCode", "").lower()
        text = f"{a.event} {a.headline}".lower()
        specific = code == "red" or (not code and "thunderstorm warning" in text)
        stock = a.source == "MetService" and not specific
        if a.instruction and not stock:
            fields.append({"name": "What to do", "value": clip(a.instruction, 1024), "inline": False})
        near = "inside alert area" if dist == 0 else f"{max(dist, 1):.0f} km from alert area"
        if p.get("_nationwide") and dist == 0:
            near = "elsewhere in NZ"  # no geometry and the area text doesn't mention Auckland

    embed = {
        "author": {"name": clip(prefix + label, 256)},
        "thumbnail": {"url": ICON_URL.format(icon)},
        "title": clip(a.headline or a.event or "Alert", 256),
        "color": COLOURS["other"] if a.msg_type == "Cancel" else COLOURS[kind],
        "fields": fields,
        "footer": {"text": a.source + DOT + near},
    }
    if a.web:
        embed["url"] = a.web
    if a.sent:
        embed["timestamp"] = a.sent

    # Fit the description into what's left of Discord's 6000-char embed limit
    used = len(embed["author"]["name"]) + len(embed["title"]) + len(embed["footer"]["text"])
    used += sum(len(f["name"]) + len(f["value"]) for f in fields)
    room = min(4000, EMBED_MAX - used - 20) - (len(note) + 2 if note else 0)
    desc = clip(a.description, room) if a.description and room > 1 else ""
    if note:
        desc = f"{desc}\n\n{note}" if desc else note
    if desc:
        embed["description"] = desc
    return embed



def discord_time(iso: str) -> str:
    from datetime import datetime
    try:
        ts = int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp())
        return f"<t:{ts}:f> (<t:{ts}:R>)"
    except ValueError:
        return iso


# ----------------------------------------------------------------- main ---


def load_locations() -> list[tuple[float, float]]:
    env = os.environ.get("CAP_LOCATIONS")
    if not env:
        return DEFAULT_LOCATIONS
    return [tuple(map(float, p.split(","))) for p in env.split(";") if p.strip()]


def load_state(state_path: Path) -> dict[str, float] | None:
    """Seen-alert map, or None if there's no state yet (first run)."""
    if not state_path.exists():
        return None
    try:
        return json.loads(state_path.read_text())
    except (ValueError, OSError) as e:
        # A corrupt file (e.g. SD card trouble on a Pi) shouldn't stop the bot forever.
        # Treat it as a first run so active alerts are re-seeded, not re-posted.
        print(f"state file unreadable ({e}); re-seeding", file=sys.stderr)
        state_path.replace(state_path.with_suffix(".corrupt"))
        return None


def save_state(state_path: Path, seen: dict[str, float], now: float) -> dict[str, float]:
    seen = {k: v for k, v in seen.items() if now - v < 14 * 86400}  # forget after 14 days
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(seen))
    tmp.replace(state_path)
    return seen


def is_expired(a: Alert, now: float) -> bool:
    from datetime import datetime
    if not a.expires:
        return False
    try:
        return datetime.fromisoformat(a.expires.replace("Z", "+00:00")).timestamp() < now
    except ValueError:
        return False


def run_once(state_path: Path, webhook: str | None, dry_run: bool, post_existing: bool) -> None:
    loaded = load_state(state_path)
    first_run = loaded is None
    seen: dict[str, float] = loaded or {}
    locations = load_locations()
    now = time.time()
    try:
        poll_feeds(seen, locations, now, webhook, dry_run, first_run and not post_existing)
    finally:
        # Always save, so alerts already posted this pass aren't posted again next pass
        seen = save_state(state_path, seen, now)
    if first_run and not post_existing:
        print(f"First run: recorded {len(seen)} existing alerts; new ones will be posted from now on.")


def poll_feeds(seen, locations, now, webhook, dry_run, seed_only) -> None:
    discord_down = False  # after one failed post, don't block on the rest this pass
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
            qkey = skey = None
            if source == "GeoNet":
                qid = alert.params.get("PublicID", guid)
                qkey = f"GeoNet-quake|{qid}"            # quake has been posted
                skey = f"GeoNet-quake-serious|{qid}"    # quake has been posted at a ping severity
            serious = alert.severity in PING_SEVERITIES
            if seed_only:
                if qkey:
                    seen[qkey] = seen[skey] = now  # so later revisions of an old quake aren't posted
                continue  # seed state without spamming the channel
            if alert.status != "Actual" or is_expired(alert, now):
                continue
            nationwide = False
            if qkey:
                if alert.params.get("Quality", "").lower() == "deleted":
                    continue  # GeoNet withdrew this event (e.g. a false detection)
                # GeoNet re-issues CAP as a quake's solution is revised. Post once per quake,
                # plus once more if a revision first reaches a ping severity (GeoNet: MMI 7+),
                # so an early "moderate" estimate can't swallow the ping.
                if qkey in seen:
                    if not serious or skey in seen:
                        continue
                    alert.params["_upgraded"] = "1"
                try:
                    mag = float(alert.params.get("Magnitude", "0"))
                except ValueError:
                    mag = 0.0
                nationwide = NATIONWIDE_QUAKE_MAG > 0 and mag >= NATIONWIDE_QUAKE_MAG
                if mag < MIN_QUAKE_MAG and not nationwide:
                    continue

            if source == "Civil Defence":
                nationwide = True  # Civil Defence alerts are posted from anywhere in NZ

            dists = [d for pt in locations if (d := alert.distance_km(pt)) is not None]
            if dists:
                dist = min(dists)
                local = dist <= BUFFER_KM
            else:
                # No geometry: fall back to matching area text
                local = any("auckland" in d.lower() for d in alert.area_desc)
                dist = 0.0
            if not local:
                if not nationwide:
                    continue
                alert.params["_nationwide"] = "1"  # outside your area: label it as such
            elif source == "Civil Defence":
                serious = True  # Civil Defence alerts in your area always ping

            embed = build_embed(alert, dist)
            print(f"[{source}] MATCH: {embed['author']['name']} | {embed['title']} ({embed['footer']['text']})")
            if dry_run or not webhook:
                if qkey:
                    seen[qkey] = now
                    if serious:
                        seen[skey] = now
                continue
            payload = {"username": "NZ Alerts", "embeds": [embed],
                       "allowed_mentions": {"parse": []}}
            if CAP_PING and serious and alert.msg_type != "Cancel":
                if CAP_PING in ("here", "everyone"):
                    payload["content"] = f"@{CAP_PING}"
                    payload["allowed_mentions"] = {"parse": ["everyone"]}
                else:
                    payload["content"] = f"<@&{CAP_PING}>"
                    payload["allowed_mentions"] = {"roles": [CAP_PING]}
            if discord_down:
                del seen[key]  # retry next poll
                continue
            try:
                discord_post(webhook, payload)
            except Exception as e:
                print(f"[{source}] Discord post failed, will retry next poll: {e}", file=sys.stderr)
                del seen[key]
                discord_down = True
                continue
            if qkey:
                seen[qkey] = now
                if serious:
                    seen[skey] = now
            time.sleep(1)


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
