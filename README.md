# nz-cap-discord

Posts New Zealand emergency alerts to a Discord channel, but only alerts whose area covers your location (Auckland by default).

It's one Python file with no dependencies (Python 3.9+).

| Source | Feed | What |
|---|---|---|
| MetService | `https://alerts.metservice.com/cap/rss` | Severe weather watches/warnings (rain, wind, snow, thunderstorms) |
| Civil Defence (NEMA) | `https://alerthub.civildefence.govt.nz/rss/pwp` | Emergency Mobile Alerts (tsunami, evacuations, etc.) |
| GeoNet | `https://api.geonet.org.nz/cap/1.2/GPA1.0/feed/atom1.0/quake` | Earthquakes |

## How filtering works

Each CAP alert carries polygons or circles. An alert is posted if any of your locations is inside an alert area or within `CAP_BUFFER_KM` of one. If an alert has no geometry, it is posted when its area text mentions "Auckland".

Civil Defence alerts are the exception: they're posted from anywhere in NZ. Ones outside your area say how far away they are (or "elsewhere in NZ") in the footer.

## What the posts look like

Each post's top line says what kind of alert it is in words, so you don't need the colour or icon to tell them apart. Each post also has an icon in the top-right corner:

| Top line | Icon | Stripe colour |
|---|---|---|
| `WEATHER WATCH` | thunderstorm / snow / wind / rain / swell, or sun-and-rain by default | light blue |
| `WEATHER WARNING · ORANGE` | same as above | orange |
| `WEATHER WARNING · RED` | same as above | dark red |
| `EARTHQUAKE · M4.8 · LIGHT SHAKING` | earthquake (cracked house over seismic waves) | purple |
| `EMERGENCY ALERT · …` | tsunami, or a siren for anything else | dark red |
| `CANCELLED · …` | same icon as the alert it cancels | grey |

Icons are from [OpenMoji](https://openmoji.org/) (CC BY-SA 4.0), loaded from jsDelivr. The earthquake and tsunami icons are OpenMoji extras, not standard emoji.

MetService posts only include "What to do" for red alerts (`ColourCode` Red: red warnings and severe thunderstorm warnings), whose advice is specific to the event. Yellow watches and orange warnings get stock text, so it's left out. Civil Defence alerts always include it. Quake posts show the shaking as both GeoNet's word and its MMI value (e.g. `Light (MMI 4)`), and end with GeoNet's quality value (`preliminary` or `best`) and a reminder that the figures may have been revised since. Quakes GeoNet marks `deleted` (withdrawn events) are skipped.

The colours are chosen to stay distinct with red-green colour blindness. They're in `COLOURS` at the top of `capbot.py` if you want to change them.

## Setup

1. In Discord, go to Channel → Edit Channel → Integrations → Webhooks → New Webhook and copy the URL.
2. Run:

```bash
export DISCORD_WEBHOOK_URL='https://discord.com/api/webhooks/...'
python3 capbot.py --dry-run --post-existing   # preview what currently matches
python3 capbot.py --loop 120                  # poll every 2 minutes
```

On the first run it records alerts that are already active without posting them (use `--post-existing` to post them too). After that, only new alerts and updates are posted.

## Config (env vars)

| Var | Default | Meaning |
|---|---|---|
| `DISCORD_WEBHOOK_URL` | required | Webhook URL |
| `CAP_LOCATIONS` | 4 points across Auckland | `lat,lon;lat,lon;...` e.g. your house: `-36.88,174.75` |
| `CAP_BUFFER_KM` | `10` | How close an alert area must be |
| `CAP_MIN_QUAKE_MAG` | `3.5` | Ignore smaller quakes near your locations |
| `CAP_NATIONWIDE_QUAKE_MAG` | `6.5` | Post quakes this big from anywhere in NZ, even if they're nowhere near you. `0` turns it off |
| `CAP_PING` | off | `here`, `everyone`, or a role ID. Pings on serious alerts |
| `CAP_PING_SEVERITIES` | `Severe,Extreme` | Which CAP severities trigger the ping (see below) |
| `CAP_STATE` | `state.json` | Where seen alert IDs are stored |

### What pings

Nothing pings unless `CAP_PING` is set, and cancellations never ping. Civil Defence alerts in your area always ping. Everything else pings only if its CAP `severity` is in `CAP_PING_SEVERITIES`. Every source sets that severity itself:

- **MetService:** watches are `Minor` and orange warnings are `Moderate`. So by default only red warnings ping.
- **Civil Defence:** alerts in your area ping whatever their severity. Alerts elsewhere in NZ are posted, but ping only if they're `Severe` or `Extreme`.
- **GeoNet:** severity follows the strongest shaking (MMI) near the epicentre, not the magnitude. MMI 7 and above is `Severe` or `Extreme` and pings, so a quake that's strong near the epicentre pings even if you're far away. The quake still has to pass `CAP_MIN_QUAKE_MAG` or `CAP_NATIONWIDE_QUAKE_MAG` to be posted at all.
  GeoNet revises its estimates in the first few minutes. If a quake was posted without a ping and a revision later puts it at MMI 7+, it's posted once more marked `UPGRADED`, with the ping.

## Running it

**pm2 (e.g. on a Raspberry Pi)**

Copy the example config and put your webhook URL in it (the copy is gitignored), then:

```bash
cp ecosystem.example.config.js ecosystem.config.js
```

```bash
pm2 start ecosystem.config.js
pm2 save
pm2 startup   # run the command it prints, so it starts on boot
pm2 logs capbot
```

After changing settings in `ecosystem.config.js`, restart with `--update-env`. Without it, pm2 keeps running with the old environment variables:

```bash
pm2 restart ecosystem.config.js --update-env
pm2 save                 # so the new settings survive a reboot
pm2 env 0                # optional: check what the app sees (0 = its id in `pm2 ls`)
```

After updating `capbot.py` itself (e.g. `git pull`), a plain `pm2 restart capbot` is enough.

**Always-on box (Pi, VPS, NAS): systemd**

```ini
# /etc/systemd/system/capbot.service
[Unit]
Description=NZ CAP -> Discord
After=network-online.target

[Service]
Environment=DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/...
WorkingDirectory=/opt/capbot
ExecStart=/usr/bin/python3 /opt/capbot/capbot.py --loop 120
Restart=always

[Install]
WantedBy=multi-user.target
```

**Cron:** `*/2 * * * * cd /opt/capbot && DISCORD_WEBHOOK_URL=... python3 capbot.py --once`

**GitHub Actions (free, no server):** see `.github/workflows/capbot.yml`. Add the webhook as a repo secret named `DISCORD_WEBHOOK_URL`. GitHub cron runs every 5 min at best and is often delayed by 5–15 min, so use a real box if you need tsunami or evacuation alerts quickly. Don't rely on this as your only warning; Emergency Mobile Alerts reach your phone directly.
