# omada-usage-monitor

Per-client bandwidth usage alerts for TP-Link Omada controllers, posted to
Discord.

The Omada controller doesn't alert on per-client traffic volume. This small
service polls every client's traffic counters through the Omada Open API,
turns consecutive readings into rates and rolling 24-hour totals (stored in
SQLite), and posts to a Discord channel when a client crosses a limit you set.

It's a single Python script with no dependencies beyond the standard library,
published as a multi-arch (`linux/amd64`, `linux/arm64`) container image:

```
ghcr.io/jimmymultani/omada-usage-monitor
```

## What it posts

- **⚠️ Sustained rate:** a client's upload or download stays above its
  `sustained_mbps` limit for 3 consecutive polls (~15 min at the default
  interval). A single spike never alerts. A ✅ follows once it's been back
  under the limit for 3 polls in a row. The limit can be different
  overnight (see [Quiet hours](#quiet-hours)).
- **📈 Daily volume:** a client's rolling 24-hour upload or download passes its
  `daily_gb` limit.
- **🔺 Unusual volume:** a client's rolling 24-hour upload or download is more
  than `baseline_multiplier` times its usual day (see
  [Baseline alerts](#baseline-alerts)). Catches a device whose behavior
  changes even when it stays under fixed limits. At most once a day per
  client and direction.
- **🆕 New device:** a device joins a VLAN marked `alert_new_devices` for the
  first time. Devices already on the network when the monitor first starts
  don't count, and a device that leaves and comes back isn't new.
- **📴 / ✅ Offline device** (opt-in per VLAN): a device on a VLAN with
  `alert_offline_minutes` hasn't been seen for that long, and again when it's
  back. Catches a camera or sensor going dark. Devices that go offline in the
  same poll share one post.
- **🔀 VLAN change** (opt-in per VLAN): a known device shows up on a
  different VLAN than last time, moving into or out of a VLAN with
  `alert_vlan_changes`. Catches an IoT device landing on your main network,
  e.g. from a misconfigured port or SSID, or a copied MAC.
- **📊 Daily report** (once a day, after `DAILY_REPORT_HOUR` local time): the
  top 10 clients by total traffic, the top uploaders on VLANs marked
  `report_top_uploaders`, and any device first seen in the last 24 hours.

New devices with a randomized MAC address (phones and laptops use these for
privacy) are flagged as such, since they may be a known device on a new
private address rather than a new device.
- **🛑 / ✅ Monitor health:** a post when 6 polls in a row fail (~30 min of
  not seeing traffic), and another when polling recovers.
- **⚠️ / ✅ Thresholds file problems:** a post listing problems in the
  thresholds file when they first appear, and another once they're fixed.
- **🌐 WAN IP** (opt-in, see [WAN IP alerts](#wan-ip-alerts)): the gateway's
  WAN IP changed, or doesn't match the one you expect.

Each (client, alert type) pair posts at most once every 6 hours.

Messages are queued with the poll that produced them, then sent one at a
time, so each is posted once even if Discord fails partway. If Discord is
unreachable or rate-limiting, unsent messages wait and retry on the next poll.
Up to 100 can wait; past that, the oldest are dropped, and a ⚠️ post says
how many once Discord is back. Discord problems are logged but don't count as
failed polls.

With no `DISCORD_WEBHOOK_URL` set, it runs in dry-run mode and prints messages
to stdout instead.

## Caveats: reading the numbers

- **Counters include LAN traffic.** Omada counts every byte a client sends or
  receives, including traffic to other devices on the LAN. A TV streaming
  from a local media server, or cameras recording to a local hub, will show
  high numbers that aren't internet usage. Use per-client overrides to turn
  off limits for these.
- **Reconnects lose one interval.** Counters reset when a client reconnects.
  The monitor skips that interval rather than guessing, so 24-hour totals can
  slightly undercount devices that reconnect often.
- **"Up" means the client is sending.** For a camera, a high upload with no
  matching rise in a local hub's download suggests it's streaming to the
  cloud.

## Setup

### 1. Create an Omada Open API client

In the controller: **Global View → Settings → Platform Integration → Open
API → Add New App**. Choose **Client** mode and the read-only **Viewer**
role, and give it access to the site you want to monitor. Note the
**Client ID** and **Client Secret**.

Then look up the controller ID (`omadacId`) and site ID. `-k` skips
certificate verification for a self-signed controller cert.

```sh
OMADA=https://omada.example.lan:8043
CLIENT_ID=...
CLIENT_SECRET=...

# Controller ID: no auth needed.
OMADAC_ID=$(curl -sk "$OMADA/api/info" | python3 -c 'import json, sys; print(json.load(sys.stdin)["result"]["omadacId"])')
echo "OMADA_OMADAC_ID=$OMADAC_ID"

# Access token for the Open API client.
TOKEN=$(curl -sk -X POST "$OMADA/openapi/authorize/token?grant_type=client_credentials" \
  -H 'Content-Type: application/json' \
  -d "{\"omadacId\": \"$OMADAC_ID\", \"client_id\": \"$CLIENT_ID\", \"client_secret\": \"$CLIENT_SECRET\"}" \
  | python3 -c 'import json, sys; print(json.load(sys.stdin)["result"]["accessToken"])')

# Sites this client can see: use the siteId as OMADA_SITE_ID.
curl -sk "$OMADA/openapi/v1/$OMADAC_ID/sites?page=1&pageSize=100" \
  -H "Authorization: AccessToken=$TOKEN" \
  | python3 -c 'import json, sys; [print(s["siteId"], s["name"]) for s in json.load(sys.stdin)["result"]["data"]]'
```

If a step prints a `KeyError`, run its `curl` alone to see the API's
`errorCode` and `msg`.

### 2. Create a Discord webhook

In Discord: **Server → channel ⚙️ (Edit Channel) → Integrations → Webhooks →
New Webhook → Copy Webhook URL**.

Treat the webhook URL as a secret: anyone who has it can post to the channel.
Keep it in your deployment's environment or secrets store, not in version
control.

### 3. Write a thresholds file

Copy [`thresholds.example.json`](thresholds.example.json) and adjust it (see
[Thresholds](#thresholds)). Mount it at `/config/thresholds.json`. The file is
re-read on every poll, so edits take effect without a restart. Without the
file, the monitor runs report-only: it records usage and posts the daily
report, but sends no alerts.

### 4. Run it

```yaml
# docker-compose.yml
services:
  omada-usage-monitor:
    image: ghcr.io/jimmymultani/omada-usage-monitor:1
    container_name: omada-usage-monitor
    restart: unless-stopped
    environment:
      TZ: America/New_York
      OMADA_BASE_URL: https://omada.example.lan:8043
      OMADA_CLIENT_ID: ${OMADA_CLIENT_ID}
      OMADA_CLIENT_SECRET: ${OMADA_CLIENT_SECRET}
      OMADA_OMADAC_ID: ${OMADA_OMADAC_ID}
      OMADA_SITE_ID: ${OMADA_SITE_ID}
      DISCORD_WEBHOOK_URL: ${DISCORD_WEBHOOK_URL}
    volumes:
      - ./data:/data
      - ./thresholds.json:/config/thresholds.json:ro
```

The container runs as a non-root user, **UID 10001 / GID 10001**. A
bind-mounted data directory must be writable by that user:

```sh
mkdir -p data && sudo chown 10001:10001 data
```

Named volumes need no extra steps.

To run as your own user instead (common on Synology and other NAS setups,
to match an existing user's permissions), set `user:` in compose. Any UID/GID
works, as long as it can write to the data directory. The thresholds file
only needs to be readable.

```yaml
    user: "1028:100"   # e.g. a NAS user and its group, which owns ./data
```

## Configuration

| Env var | Default | Purpose |
|---|---|---|
| `OMADA_BASE_URL` | required | Controller URL, e.g. `https://omada.example.lan:8043` |
| `OMADA_CLIENT_ID` | required | Open API client ID (Viewer role) |
| `OMADA_CLIENT_SECRET` | required | Open API client secret |
| `OMADA_OMADAC_ID` | required | Controller ID (`omadacId`) |
| `OMADA_SITE_ID` | required | ID of the site to monitor |
| `OMADA_STRICT_SSL` | `false` | Verify the controller's TLS certificate. Off by default because controller certs are usually self-signed |
| `DISCORD_WEBHOOK_URL` | unset | Discord webhook. Unset = dry run (print messages to stdout) |
| `POLL_INTERVAL_SECONDS` | `300` | Seconds between polls |
| `DAILY_REPORT_HOUR` | `8` | Local hour (per `TZ`) after which the daily report is posted |
| `DATA_DIR` | `/data` | SQLite history (35-day retention) and the healthcheck heartbeat |
| `THRESHOLDS_PATH` | `/config/thresholds.json` | Thresholds file |
| `METRICS_PORT` | unset | Serve [Prometheus metrics](#prometheus-metrics) at `/metrics` on this port. Unset = no HTTP server |
| `WAN_IP_ALERTS` | `false` | `true` = post when the gateway's WAN IP changes. See [WAN IP alerts](#wan-ip-alerts) |
| `EXPECTED_WAN_IP` | unset | Also post (daily) while the WAN IP isn't this. Turns on `WAN_IP_ALERTS` by itself |
| `WAN_IP_HINT` | unset | Extra line for WAN IP alerts, e.g. what to update |
| `WAN_IP_HOSTNAME` | unset | For a gateway behind another router: a hostname, e.g. DDNS, that resolves to your public IP. See [Behind another router](#behind-another-router) |

The image's healthcheck passes while the last successful poll is more recent
than `max(15 min, 3 × POLL_INTERVAL_SECONDS)`.

## Thresholds

```json
{
  "vlans": {
    "<vlan id>": {
      "label": "IoT",
      "report_top_uploaders": true,
      "alert_new_devices": true,
      "alert_offline_minutes": 30,
      "alert_vlan_changes": true,
      "baseline_multiplier": { "up": 5, "down": 5 },
      "sustained_mbps": { "up": 10, "down": 100 },
      "quiet_hours": { "hours": "01:00-06:00", "sustained_mbps": { "up": 5 } },
      "daily_gb": { "up": 100, "down": 500 }
    }
  },
  "clients": {
    "AA-BB-CC-DD-EE-FF": {
      "note": "why this override exists",
      "sustained_mbps": { "down": null },
      "daily_gb": { "down": null }
    }
  }
}
```

- **`vlans`** is keyed by VLAN ID as a string (`"0"` is the default
  network). `label` is used in messages.
- **`report_top_uploaders`** adds a "top uploaders" table for that VLAN to the
  daily report.
- **`alert_new_devices`** posts as soon as a new device joins that VLAN,
  instead of waiting for the daily report. Useful for VLANs where new
  devices should be rare, like IoT.
- **`alert_offline_minutes`** posts when a device on that VLAN hasn't been
  seen for that many minutes, and again when it comes back. Each absence
  posts once, however long it lasts. Suits VLANs of always-on devices, like
  cameras. A client override can set its own value, or `null` to opt out
  (e.g. a phone on that VLAN). Only devices seen since the monitor was
  upgraded to a version with this setting count, so turning it on doesn't
  post about devices that left long ago. Keep it above
  `POLL_INTERVAL_SECONDS`, or a device missing from one poll alerts.
- **`alert_vlan_changes`** posts when a device moves into or out of that
  VLAN, compared with the VLAN it was last seen on. Each device posts at most
  once every 6 hours, so one that flips between SSIDs doesn't flood the
  channel, and devices moving in the same poll share one post.
- **`sustained_mbps`** is the per-poll rate limit, which must be exceeded for 3
  polls in a row. **`daily_gb`** is the rolling 24-hour total limit.
  **`baseline_multiplier`** alerts when the last 24 hours exceed that multiple
  of the client's usual day. All three take separate `up` and `down` values.
- **`snooze_until`** (clients only) mutes a client's usage alerts until the
  start of that local date, e.g. `"2026-12-28"` for a big game update or
  backup today. 📴 offline and 🔀 VLAN change alerts still post. Muted alerts
  don't start a cooldown, so a client still over a limit when the snooze ends
  alerts right away. Active snoozes are listed in the daily report, and an
  expired one does nothing, so there's no need to rush to remove it.
- **`quiet_hours`** sets different `sustained_mbps` limits for part of the day
  (see [Quiet hours](#quiet-hours)). Works on VLANs and clients.
- **`clients`** is keyed by MAC address. Lowercase and colons are fine; they're
  normalized to Omada's `AA-BB-CC-DD-EE-FF`. A client's keys override its
  VLAN's limits per direction. Anything not overridden is inherited.
- A missing or `null` limit means "don't alert on this". A VLAN with no
  limits only appears in the daily report.
- `note` is free text for your own records.

The file is checked on every poll. Problems are logged and posted to Discord
once, when they first appear (and again when they're fixed). These include
unknown keys (e.g. a typo like `sustained_mpbs`), a malformed MAC, or a limit
that isn't a non-negative number. A problem never stops polling: unknown
keys and unusable limits are ignored, and an unreadable file means
report-only until it's fixed.

Start with loose limits that only catch obvious runaways, then tighten them
once a week of daily reports shows real baselines.

### Quiet hours

A camera uploading at 6 Mbps may be normal at 3pm and suspicious at 3am.
`quiet_hours` replaces the `sustained_mbps` limits during a daily time range:

```json
"quiet_hours": { "hours": "01:00-06:00", "sustained_mbps": { "up": 5 } }
```

- `hours` is `HH:MM-HH:MM` in local time (set `TZ` on the container). The end
  is exclusive, and a range like `22:00-06:00` runs past midnight.
- A direction you leave out keeps its regular limit. `null` turns that
  direction off during quiet hours, e.g. for a device that backs up overnight.
- A client's own `sustained_mbps` override beats its VLAN's quiet hours, so a
  client you've exempted stays exempt overnight. To change that, give the
  client its own `quiet_hours`.
- All 3 polls must fall inside the range, so the first alert comes ~15 min
  after it starts, and a range shorter than that never applies.
- Quiet-hours alerts have their own 6-hour cooldown, so an alert from the
  evening doesn't hide one overnight.

Only sustained rates have quiet hours. `daily_gb` and `baseline_multiplier`
cover a rolling 24 hours, so at 1am they'd mostly be measuring the day before.

### Baseline alerts

`baseline_multiplier` compares each client with itself instead of a fixed
number, so one setting suits a camera that uploads 0.5 GB a day and one that
uploads 50 GB. A client's **usual day** is its average 24 hours over the
previous week. The alert fires when the last 24 hours exceed
`baseline_multiplier` × the usual day, but only if:

- there are at least 3 days of history. Days the client was measured less
  than 90% of the time (its first day, long offline stretches) don't count
  toward the average, so new devices stay quiet for their first few days.
- the last 24 hours are over 1 GB, so a device going from 10 MB to 100 MB
  doesn't alert.

`5` is a good starting point. On a week of real home-network data, devices'
busiest normal days stayed under 5× their average, and the alerts at 5× were
a real change in a camera's behavior plus work laptops coming back after a
long weekend. That's why this suits VLANs with steady devices, like IoT, more
than ones with weekly patterns, like work machines.

## WAN IP alerts

Useful when something allowlists your own WAN IP, like a reverse proxy that
sees LAN clients arrive from the WAN IP through NAT loopback. If your ISP
assigns a new address, that setup breaks quietly. With `WAN_IP_ALERTS=true`,
the monitor reads the gateway's WAN IP each poll and posts when it changes:

> 🌐 The gateway's WAN IP changed: `203.0.113.10` → `198.51.100.20`.

Set `EXPECTED_WAN_IP` to the address your config uses, and it also posts
while the two differ: at startup, and again daily until they match. A ✅
follows once they do. Point it at the same variable the rest of your config
uses, so there's one value to update:

```yaml
    environment:
      EXPECTED_WAN_IP: ${MY_ALLOWLISTED_WAN_IP}
      WAN_IP_HINT: Update MY_ALLOWLISTED_WAN_IP in .env, then recreate the proxy and this container.
```

Environment variables are read at container start, so after changing the
value, recreate this container too.

The IP comes from the gateway's WAN port status (`/gateways/{mac}/wan-status`),
not the device or site "public IP" fields, which some controllers fill with
the gateway's LAN IP. The last-seen IP is kept in `/data`, so a restart
neither re-alerts nor misses a change. If the API client can't read the WAN
status, one ⚠️ post says so and polling carries on.

### Behind another router

If the gateway sits behind another router (double NAT, e.g. an ISP modem
that can't be bridged) or carrier-grade NAT, its WAN IP is a private address
(`10.x`, `172.16–31.x`, `192.168.x`, `100.64–127.x`) that never changes,
while the public IP lives on the router in front of it. Set
`WAN_IP_HOSTNAME` to a hostname that resolves to the public IP, usually a
DDNS name your gateway or router keeps updated:

```yaml
      WAN_IP_HOSTNAME: home.example.net
```

While the gateway's WAN IP is private, alerts track what the hostname
resolves to instead. A gateway with a public WAN IP is used as is, and the
hostname isn't looked up. Keep in mind:

- The alerts are only as current as the DDNS record. If its updater stops
  working, the hostname keeps the old IP and a real change goes unnoticed.
  DNS caching can also delay a change by up to the record's TTL.
- A failed lookup doesn't fail the poll or count as a change. One ⚠️ post
  says so, and checks carry on once the hostname resolves again.
- The first poll after setting it posts one change, from the private IP to
  the public one.

## Prometheus metrics

Set `METRICS_PORT` (e.g. `9877`) to serve metrics at `/metrics` for
Prometheus and Grafana. Publish the port in compose (`ports: ["9877:9877"]`)
if Prometheus runs outside the container's network.

| Metric | Type | Labels |
|---|---|---|
| `omada_client_upload_bytes_total` | counter | `mac`, `name`, `vlan` |
| `omada_client_download_bytes_total` | counter | `mac`, `name`, `vlan` |
| `omada_usage_monitor_polls_total` | counter | `result` (`success`, `failure`) |
| `omada_usage_monitor_consecutive_poll_failures` | gauge | |
| `omada_usage_monitor_last_success_timestamp_seconds` | gauge | |
| `omada_usage_monitor_clients` | gauge | |
| `omada_usage_monitor_queued_messages` | gauge | |
| `omada_usage_monitor_info` | gauge | `version` |

The client metrics are Omada's own per-client counters from the latest
poll, so they share the [caveats](#caveats-reading-the-numbers):
they include LAN traffic and reset when a client reconnects. `rate()` and
`increase()` handle the resets. Values only change once per poll, so use a
range of at least twice `POLL_INTERVAL_SECONDS`:

```promql
# Upload rate in Mbps, per client
rate(omada_client_upload_bytes_total[15m]) * 8 / 1e6

# Top 10 downloaders over the last day, in GB
topk(10, increase(omada_client_download_bytes_total[1d]) / 1e9)

# Monitor stopped seeing traffic
time() - omada_usage_monitor_last_success_timestamp_seconds > 900
```

Clients that drop off the network disappear from the output, and their
series go stale. After a failed poll, all client metrics are left out until
the next successful one, so an outage shows as a gap in graphs rather than
as zero traffic. The `omada_usage_monitor_*` metrics are always present, so
failures stay visible.

The endpoint has no authentication and exposes client names and MAC
addresses, so only publish it on a trusted network.

## CLI

```sh
python3 monitor.py                         # poll forever
python3 monitor.py --once                  # poll once and exit (errors are raised, not retried)
python3 monitor.py --report-now            # post/print the daily report from stored data and exit
python3 monitor.py --check-thresholds [F]  # check a thresholds file and exit (default: $THRESHOLDS_PATH)
python3 monitor.py --version
```

In the container:

```sh
docker compose run --rm omada-usage-monitor --report-now
```

`--check-thresholds` needs no controller or webhook settings. It prints
`OK` with a summary, or each problem (the same ones the monitor would post to
Discord), and exits non-zero if there are any. Every problem means part of the
file is being ignored. That makes it a pre-deploy check, e.g. in the CI of
the repo that holds your thresholds file:

```sh
docker run --rm -v "$PWD/thresholds.json:/config/thresholds.json:ro" \
  ghcr.io/jimmymultani/omada-usage-monitor:1 --check-thresholds
```

The version is also logged at startup (`omada-usage-monitor 1.3.0 starting`).

## Troubleshooting

Start with the container logs (`docker logs omada-usage-monitor`). Each
successful poll logs `polled N clients`; each failure logs
`poll failed (N in a row): <error>`.

| Symptom | Likely cause | Fix |
|---|---|---|
| Exits at startup with `sqlite3.OperationalError: unable to open database file` | The bind-mounted data dir isn't writable by the container user (UID 10001, or your `user:` override) | `sudo chown 10001:10001 <data dir>` (or the `user:` override's UID/GID), or grant that user write access, e.g. with Synology ACLs. Needed when moving from a setup that ran as root |
| `⚠️ Problems in the thresholds file` | The file is missing, unreadable, isn't valid JSON, or has entries the monitor can't use. The message lists each one | Fix the listed entries, or mount the file at `/config/thresholds.json` (or set `THRESHOLDS_PATH`). A ✅ follows once it's fixed |
| `⚠️ … is a directory, not a file` | The host file didn't exist when the container started, so Docker created an empty folder in its place | Remove that folder on the host, create the real file, and restart the container |
| `poll failed ... Omada API error ... on /openapi/authorize/token` | Wrong client ID, secret, or `OMADA_OMADAC_ID` | Re-check the Open API client and the [ID lookup](#1-create-an-omada-open-api-client) |
| `poll failed ... Omada API error ... on /openapi/v1/.../clients` | Wrong `OMADA_SITE_ID`, or the Open API client has no access to that site | Check the site list from the ID lookup, and the client's site access in the controller |
| `poll failed ... CERTIFICATE_VERIFY_FAILED` | `OMADA_STRICT_SSL=true` with a self-signed controller cert | Unset `OMADA_STRICT_SSL`, or give the controller a trusted cert |
| `discord post failed (N messages queued): HTTP Error 401/403/404` | Webhook deleted or URL wrong. Polling carries on, and messages wait in the queue (`omada_usage_monitor_queued_messages`) | Create a new webhook and update `DISCORD_WEBHOOK_URL`. Queued messages go out on the next poll |
| `discord post failed (N messages queued): HTTP Error 429` | Discord kept rate-limiting after the monitor waited out its `retry_after` | Nothing; the queue retries next poll. If it keeps happening, check that nothing else is posting to the same webhook |
| Container is `unhealthy` | No successful poll in `max(15 min, 3 × POLL_INTERVAL_SECONDS)` | See the `poll failed` lines in the logs |
| Messages appear in the logs as `[discord dry-run]` instead of in Discord | `DISCORD_WEBHOOK_URL` is unset or empty | Set it |
| A client never alerts | No limit applies to it: check its VLAN ID in the controller matches a `vlans` key, and any override's MAC matches the client | Fix `thresholds.json`. It's re-read every poll |

After 6 failed polls in a row (~30 min at the default interval), the monitor
posts a 🛑 alert to Discord (if the webhook works), and a ✅ when polling
recovers.

## Versioning and releases

Releases follow [semantic versioning](https://semver.org/). Pin a major
version (e.g. `:1`) to get fixes and features without breaking changes.

| Tag | Updated on |
|---|---|
| `1.2.3`, `1.2`, `1`, `latest` | Each release |
| `edge`, `sha-<short>` | Every push to `main` |

A **breaking change** (major bump) is anything that can break an existing
deployment on upgrade:

- renaming or removing an env var, or changing its default
- an incompatible change to the thresholds file format
- changing the container user's UID/GID, or the `/data` / `/config` paths
- a SQLite schema change that loses existing history

Releases are automated with
[release-please](https://github.com/googleapis/release-please), driven by
[Conventional Commits](https://www.conventionalcommits.org/) on `main`:

1. Merge PRs to `main` with Conventional Commit titles (squash-merge). `fix:`
   makes a patch release, `feat:` a minor release, and `feat!:` or a
   `BREAKING CHANGE:` footer a major release. `docs:`, `chore:`, `ci:`,
   etc. don't trigger a release.
2. release-please keeps a `chore: Release X.Y.Z` PR open that bumps the
   version and updates [`CHANGELOG.md`](CHANGELOG.md). Review the changelog
   there. The PR is opened by GitHub Actions, so CI doesn't run on it, but
   every commit in it has already passed CI on `main`.
3. Merge the release PR. CI tags `vX.Y.Z`, creates the GitHub Release, and
   publishes the image tags above.

## Development

Python 3.9+ with no dependencies:

```sh
python3 -m unittest test_monitor   # unit tests
ci/smoke_test.sh                   # build the image and run it against a fake Omada API (needs Docker)
```

The smoke test checks that the container polls, raises a dry-run alert,
serves `/metrics`, runs as UID/GID 10001, and reports healthy. It also runs a
second container with a `user:` override (`1028:100`) to check that setup
keeps working. CI runs both on every PR and push, and only releases or
publishes once both pass. Unit
tests run on Python 3.9 and on the Dockerfile's base image, so the shipped
Python version is set in one place: the `FROM` line.

Dependabot opens weekly PRs for GitHub Actions updates (`ci:`) and for the
base image, which is pinned by digest (`fix:`). Base image updates include
security rebuilds of the same Python version, and each merged one becomes a
patch release.

## License

[MIT](LICENSE)
