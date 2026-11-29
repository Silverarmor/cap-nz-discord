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
| `CAP_MIN_QUAKE_MAG` | `3.5` | Ignore smaller quakes |
| `CAP_PING` | off | `here`, `everyone`, or a role ID. Pings on serious alerts |
| `CAP_PING_SEVERITIES` | `Severe,Extreme` | Which severities trigger the ping |
| `CAP_STATE` | `state.json` | Where seen alert IDs are stored |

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
