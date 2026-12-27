"""Per-client bandwidth usage monitor for the Omada controller.

Polls per-client traffic counters from the Omada Open API, turns consecutive
snapshots into rates and rolling 24h totals, and posts to a Discord webhook
when a client crosses a threshold. Also posts a daily top-talkers report.

Standard library only, so the image is just a stock python base plus this
file.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import math
import os
import re
import socket
import sqlite3
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional

__version__ = "1.8.0"  # x-release-please-version

DAY = 24 * 60 * 60
RETENTION_SECONDS = 35 * DAY
ALERT_COOLDOWN_SECONDS = 6 * 60 * 60
SUSTAINED_POLLS = 3
# Consecutive failed polls before posting a "monitor can't reach the
# controller" alert, so a silent monitor isn't mistaken for a quiet network.
FAILURE_ALERT_POLLS = 6
DISCORD_LIMIT = 2000
# On a 429, wait as long as Discord asks, up to this long, this many times.
DISCORD_MAX_RETRY_WAIT_SECONDS = 60
DISCORD_RATE_LIMIT_RETRIES = 3
# Undelivered messages wait in the outbox for the next poll. Past this many,
# the oldest are dropped, so a long Discord outage doesn't end in a flood.
MAX_QUEUED_MESSAGES = 100
# Devices first seen this soon after the monitor's very first poll were
# already on the network, so they're never treated as new.
NEW_DEVICE_GRACE_SECONDS = 600
# Baseline alerts compare a client's last 24h with its average day over the
# previous week. Days measured less than BASELINE_FULL_DAY_FRACTION of the
# time (first day, offline stretches) are left out of the average, and
# there's no baseline until BASELINE_MIN_DAYS full days exist. Days under
# BASELINE_MIN_GB never alert, however big the jump. Defaults were picked
# from a week of real home-network data: normal days stayed under 5× average.
BASELINE_DAYS = 7
BASELINE_MIN_DAYS = 3
BASELINE_FULL_DAY_FRACTION = 0.9
BASELINE_MIN_GB = 1
# A changed baseline stays changed for days, so repeat at most daily.
BASELINE_COOLDOWN_SECONDS = DAY

LIMIT_KINDS = ("sustained_mbps", "daily_gb", "baseline_multiplier")
VLAN_FLAGS = ("report_top_uploaders", "alert_new_devices", "alert_vlan_changes")
VLAN_KEYS = {"label", "quiet_hours", "alert_offline_minutes", *VLAN_FLAGS, *LIMIT_KINDS}
CLIENT_KEYS = {"note", "quiet_hours", "alert_offline_minutes", "snooze_until", *LIMIT_KINDS}
QUIET_HOURS_KEYS = {"hours", "sustained_mbps"}
QUIET_HOURS_PATTERN = re.compile(r"([01]\d|2[0-3]):([0-5]\d)-([01]\d|2[0-3]):([0-5]\d)", re.ASCII)
# A gateway WAN IP in these is behind another router (double NAT or carrier-
# grade NAT), so it isn't the public IP: RFC 1918 and RFC 6598.
PRIVATE_WAN_NETWORKS = tuple(
    ipaddress.ip_network(network) for network in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10")
)
MAC_PATTERN = re.compile(r"[0-9A-F]{2}(-[0-9A-F]{2}){5}")


@dataclass
class Config:
    base_url: str
    client_id: str
    client_secret: str
    omadac_id: str
    site_id: str
    strict_ssl: bool
    webhook_url: Optional[str]
    db_path: str
    heartbeat_path: str
    thresholds_path: str
    poll_interval: int
    report_hour: int
    metrics_port: Optional[int] = None
    wan_ip_alerts: bool = False
    expected_wan_ip: Optional[str] = None
    wan_ip_hint: Optional[str] = None
    wan_ip_hostname: Optional[str] = None

    @classmethod
    def from_env(cls) -> "Config":
        def required(key: str) -> str:
            value = os.environ.get(key)
            if not value:
                sys.exit(f"{key} is required")
            return value

        data_dir = os.environ.get("DATA_DIR", "/data")
        return cls(
            base_url=required("OMADA_BASE_URL").rstrip("/"),
            client_id=required("OMADA_CLIENT_ID"),
            client_secret=required("OMADA_CLIENT_SECRET"),
            omadac_id=required("OMADA_OMADAC_ID"),
            site_id=required("OMADA_SITE_ID"),
            strict_ssl=os.environ.get("OMADA_STRICT_SSL", "false").lower() == "true",
            webhook_url=os.environ.get("DISCORD_WEBHOOK_URL") or None,
            db_path=os.path.join(data_dir, "usage.sqlite3"),
            heartbeat_path=os.path.join(data_dir, "heartbeat"),
            thresholds_path=default_thresholds_path(),
            poll_interval=int(os.environ.get("POLL_INTERVAL_SECONDS", "300")),
            report_hour=int(os.environ.get("DAILY_REPORT_HOUR", "8")),
            metrics_port=int(os.environ["METRICS_PORT"]) if os.environ.get("METRICS_PORT") else None,
            # Setting an expected IP turns the check on by itself.
            wan_ip_alerts=os.environ.get("WAN_IP_ALERTS", "false").lower() == "true" or bool(os.environ.get("EXPECTED_WAN_IP")),
            expected_wan_ip=os.environ.get("EXPECTED_WAN_IP") or None,
            wan_ip_hint=os.environ.get("WAN_IP_HINT") or None,
            wan_ip_hostname=os.environ.get("WAN_IP_HOSTNAME") or None,
        )


def default_thresholds_path() -> str:
    here = os.path.dirname(os.path.abspath(__file__))
    return os.environ.get("THRESHOLDS_PATH", os.path.join(here, "thresholds.json"))


# --- Omada Open API ---------------------------------------------------------


class OmadaClient:
    def __init__(self, config: Config):
        self.config = config
        self.ssl_context = ssl.create_default_context()
        if not config.strict_ssl:
            # The controller uses a self-signed certificate on the LAN.
            self.ssl_context.check_hostname = False
            self.ssl_context.verify_mode = ssl.CERT_NONE

    def _request(self, method: str, path: str, params: dict, body: Optional[dict] = None, token: Optional[str] = None) -> dict:
        url = f"{self.config.base_url}{path}?{urllib.parse.urlencode(params)}"
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"AccessToken={token}"
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        with urllib.request.urlopen(request, context=self.ssl_context, timeout=30) as response:
            payload = json.load(response)
        if payload.get("errorCode") != 0:
            raise RuntimeError(f"Omada API error {payload.get('errorCode')} on {path}: {payload.get('msg')}")
        return payload.get("result") or {}

    def _token(self) -> str:
        # A fresh client_credentials token per poll; simpler than tracking
        # expiry/refresh, and cheap at one request every few minutes.
        result = self._request(
            "POST",
            "/openapi/authorize/token",
            {"grant_type": "client_credentials"},
            {"omadacId": self.config.omadac_id, "client_id": self.config.client_id, "client_secret": self.config.client_secret},
        )
        return result["accessToken"]

    def list_clients(self) -> list[dict]:
        token = self._token()
        path = f"/openapi/v1/{self.config.omadac_id}/sites/{self.config.site_id}/clients"
        clients: list[dict] = []
        page = 1
        while True:
            result = self._request("GET", path, {"page": page, "pageSize": 1000}, token=token)
            clients.extend(result.get("data") or [])
            if len(clients) >= result.get("totalRows", 0) or not result.get("data"):
                return clients
            page += 1

    def wan_ips(self) -> list[str]:
        """The site gateways' current WAN IPv4 addresses, from their WAN port
        status. Not the device's `publicIp` or the site's `sitePublicIp`: some
        controllers report the gateway's LAN IP there. Empty when there's no
        gateway or no WAN port has an address."""
        token = self._token()
        base = f"/openapi/v1/{self.config.omadac_id}/sites/{self.config.site_id}"
        devices = self._request("GET", f"{base}/devices", {"page": 1, "pageSize": 1000}, token=token)
        ips = set()
        for device in devices.get("data") or []:
            if device.get("type") != "gateway":
                continue
            ports = self._request("GET", f"{base}/gateways/{device['mac']}/wan-status", {}, token=token)
            for port in ports if isinstance(ports, list) else []:
                ip = (port.get("wanPortIpv4Config") or {}).get("ip") or port.get("ip")
                if ip and ip != "0.0.0.0":
                    ips.add(ip)
        return sorted(ips)


# --- Storage ----------------------------------------------------------------


SCHEMA = """
CREATE TABLE IF NOT EXISTS counters (
    mac TEXT PRIMARY KEY, ts INTEGER, up INTEGER, down INTEGER, uptime INTEGER
);
CREATE TABLE IF NOT EXISTS samples (
    ts INTEGER, mac TEXT, name TEXT, ip TEXT, vid INTEGER,
    up_bytes INTEGER, down_bytes INTEGER, seconds INTEGER
);
CREATE INDEX IF NOT EXISTS samples_mac_ts ON samples (mac, ts);
CREATE INDEX IF NOT EXISTS samples_ts ON samples (ts);
CREATE TABLE IF NOT EXISTS first_seen (
    mac TEXT PRIMARY KEY, ts INTEGER, name TEXT, ip TEXT, vid INTEGER
);
CREATE TABLE IF NOT EXISTS last_seen (
    mac TEXT PRIMARY KEY, ts INTEGER, name TEXT, ip TEXT, vid INTEGER
);
CREATE TABLE IF NOT EXISTS alerts (
    mac TEXT, kind TEXT, ts INTEGER, PRIMARY KEY (mac, kind)
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS outbox (id INTEGER PRIMARY KEY AUTOINCREMENT, content TEXT);
"""


def open_db(path: str) -> sqlite3.Connection:
    db = sqlite3.connect(path)
    db.executescript(SCHEMA)
    return db


def get_meta(db: sqlite3.Connection, key: str) -> Optional[str]:
    row = db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def set_meta(db: sqlite3.Connection, key: str, value: str) -> None:
    db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value))


# --- Usage math -------------------------------------------------------------


def compute_delta(prev: Optional[tuple], up: int, down: int, uptime: int, now: int, max_gap: int) -> Optional[tuple]:
    """Bytes moved since the previous snapshot, as (up, down, seconds).

    Returns None when there's no usable baseline: first sighting, a gap too
    long to attribute to one interval, or a counter reset (the client
    reconnected, so its counters or uptime went backwards).
    """
    if prev is None:
        return None
    prev_ts, prev_up, prev_down, prev_uptime = prev
    seconds = now - prev_ts
    if seconds <= 0 or seconds > max_gap:
        return None
    if up < prev_up or down < prev_down or uptime < prev_uptime:
        return None
    return up - prev_up, down - prev_down, seconds


def mbps(byte_count: int, seconds: int) -> float:
    return byte_count * 8 / seconds / 1_000_000


def gb(byte_count: int) -> float:
    return byte_count / 1_000_000_000


def load_thresholds(path: str) -> tuple[dict, list[str]]:
    """The thresholds file, cleaned up, plus a list of problems found in it.

    Problems never stop a poll. A missing or unreadable file means no limits
    (usage is still recorded and reported), and an unusable entry or limit is
    dropped rather than left to crash the alert checks. Client MACs are
    normalized to Omada's AA-BB-CC-DD-EE-FF format.
    """
    report_only = "running report-only (no alerts)"
    try:
        with open(path) as f:
            thresholds = json.load(f)
    except FileNotFoundError:
        return {}, [f"file not found; {report_only}"]
    except IsADirectoryError:
        return {}, [
            "is a directory, not a file. With Docker, this usually means the host file didn't exist "
            f"when the container started, so Docker created a folder in its place; {report_only}"
        ]
    except OSError as error:
        return {}, [f"can't be read ({error.strerror or error}); {report_only}"]
    except ValueError as error:
        return {}, [f"not valid JSON ({error}); {report_only}"]
    if not isinstance(thresholds, dict):
        return {}, [f"must be a JSON object; {report_only}"]

    problems = [f'unknown top-level key "{key}"; ignored' for key in sorted(thresholds.keys() - {"vlans", "clients"})]
    vlans, clients = {}, {}
    for section, entries in (("vlans", vlans), ("clients", clients)):
        raw = thresholds.get(section, {})
        if not isinstance(raw, dict):
            problems.append(f"{section}: must be an object; ignored")
            continue
        for key, entry in raw.items():
            where = f'{section}["{key}"]'
            if section == "vlans":
                if not key.isdigit():
                    problems.append(f'{where}: key must be a VLAN ID like "20"')
                entries[key] = check_entry(where, entry, VLAN_KEYS, problems)
            else:
                mac = key.strip().upper().replace(":", "-")
                if not MAC_PATTERN.fullmatch(mac):
                    problems.append(f'{where}: not a MAC address like "AA-BB-CC-DD-EE-FF"')
                entries[mac] = check_entry(where, entry, CLIENT_KEYS, problems)
    return {"vlans": vlans, "clients": clients}, problems


def check_entry(where: str, entry: object, allowed: set, problems: list[str]) -> dict:
    """One VLAN or client entry with unusable values dropped, appending what
    was wrong to `problems`."""
    if not isinstance(entry, dict):
        problems.append(f"{where}: must be an object; ignored")
        return {}
    problems += [f'{where}: unknown key "{key}"; ignored' for key in sorted(entry.keys() - allowed)]
    clean = {key: value for key, value in entry.items() if key in allowed}
    if "label" in clean and not isinstance(clean["label"], str):
        problems.append(f"{where}.label: must be a string; ignored")
        del clean["label"]
    if "snooze_until" in clean and not is_date(clean["snooze_until"]):
        problems.append(f'{where}.snooze_until: must be a date like "2026-12-28"; ignored')
        del clean["snooze_until"]
    minutes = clean.get("alert_offline_minutes")
    if minutes is not None and (isinstance(minutes, bool) or not isinstance(minutes, (int, float)) or minutes <= 0):
        problems.append(f"{where}.alert_offline_minutes: must be a positive number or null; ignored")
        del clean["alert_offline_minutes"]
    for flag in VLAN_FLAGS:
        if flag in clean and not isinstance(clean[flag], bool):
            problems.append(f"{where}.{flag}: must be true or false; ignored")
            del clean[flag]
    for kind in LIMIT_KINDS:
        if kind not in clean:
            continue
        limits = check_limits(f"{where}.{kind}", clean[kind], problems)
        if limits is None:
            del clean[kind]
        else:
            clean[kind] = limits
    if "quiet_hours" in clean:
        quiet = check_quiet_hours(f"{where}.quiet_hours", clean["quiet_hours"], problems)
        if quiet is None:
            del clean["quiet_hours"]
        else:
            clean["quiet_hours"] = quiet
    return clean


def check_limits(where: str, limits: object, problems: list[str]) -> Optional[dict]:
    """An up/down limits object with unusable values dropped, or None if it
    isn't an object."""
    if not isinstance(limits, dict):
        problems.append(f'{where}: must be an object like {{"up": 10, "down": 100}}; ignored')
        return None
    clean = {}
    for direction, limit in limits.items():
        if direction not in ("up", "down"):
            problems.append(f'{where}: unknown key "{direction}"; ignored')
        elif limit is not None and (isinstance(limit, bool) or not isinstance(limit, (int, float)) or limit < 0):
            problems.append(f"{where}.{direction}: must be a non-negative number or null; ignored")
        else:
            clean[direction] = limit
    return clean


def check_quiet_hours(where: str, quiet: object, problems: list[str]) -> Optional[dict]:
    """A quiet_hours object with unusable values dropped, or None if it can't
    be used at all."""
    if not isinstance(quiet, dict):
        problems.append(f"{where}: must be an object; ignored")
        return None
    problems += [f'{where}: unknown key "{key}"; ignored' for key in sorted(quiet.keys() - QUIET_HOURS_KEYS)]
    hours = quiet.get("hours")
    if not isinstance(hours, str) or not QUIET_HOURS_PATTERN.fullmatch(hours) or hours[:5] == hours[6:]:
        problems.append(f'{where}.hours: must be a time range like "01:00-06:00"; quiet_hours ignored')
        return None
    if "sustained_mbps" not in quiet:
        problems.append(f"{where}: needs sustained_mbps limits; ignored")
        return None
    limits = check_limits(f"{where}.sustained_mbps", quiet["sustained_mbps"], problems)
    return None if limits is None else {"hours": hours, "sustained_mbps": limits}


def is_date(value: object) -> bool:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value, re.ASCII):
        return False
    try:
        time.strptime(value, "%Y-%m-%d")
    except ValueError:
        return False
    return True


def snoozed_until(thresholds: dict, mac: str, now: int) -> Optional[str]:
    """The client's `snooze_until` date while it's still in the future (local
    time), else None. A snooze ends at the start of that day."""
    until = thresholds.get("clients", {}).get(mac, {}).get("snooze_until")
    return until if until and time.strftime("%Y-%m-%d", time.localtime(now)) < until else None


def report_threshold_problems(db: sqlite3.Connection, webhook_url: Optional[str], path: str, problems: list[str]) -> None:
    """Log and post thresholds file problems when they change, rather than on
    every poll, and post again once they're fixed."""
    current = "\n".join(problems)
    if current == (get_meta(db, "threshold_problems") or ""):
        return
    if problems:
        message = f"⚠️ Problems in the thresholds file `{path}`:\n" + "\n".join(f"• {problem}" for problem in problems)
    else:
        message = f"✅ The thresholds file `{path}` has no more problems."
    if webhook_url:  # In dry-run mode post_discord already prints it.
        print(message, file=sys.stderr, flush=True)
    queue_message(db, message)
    set_meta(db, "threshold_problems", current)


def vlan_label(thresholds: dict, vid: int) -> str:
    return thresholds.get("vlans", {}).get(str(vid), {}).get("label", f"VLAN {vid}")


def limits_for(thresholds: dict, mac: str, vid: int) -> dict:
    """Effective limits for a client: its VLAN's, with per-MAC overrides on top.

    Shape: {"sustained_mbps": {"up": x, "down": y}, "daily_gb": {...}, ...}
    (one entry per LIMIT_KINDS), where a missing or null value means "don't
    alert on this".
    """
    vlan = thresholds.get("vlans", {}).get(str(vid), {})
    client = thresholds.get("clients", {}).get(mac, {})
    limits = {}
    for kind in LIMIT_KINDS:
        limits[kind] = {**vlan.get(kind, {}), **client.get(kind, {})}
    return limits


def in_hours(hours: str, ts: int) -> bool:
    """Whether `ts` falls in a local time range like "01:00-06:00". The end is
    exclusive, and a range that ends before it starts runs past midnight."""
    start, end = hours.split("-")
    at = time.strftime("%H:%M", time.localtime(ts))
    return start <= at < end if start < end else at >= start or at < end


def quiet_limit(thresholds: dict, mac: str, vid: int, direction: str, since: int, now: int) -> Optional[tuple[Optional[float], str]]:
    """The quiet-hours sustained limit covering `since` to `now`, as (limit,
    hours), or None if the regular limit applies. Both ends must be in quiet
    hours, so traffic from just before they start isn't held to their limit.

    A client's regular limit beats its VLAN's quiet hours, so a client
    exempted from a limit stays exempt overnight.
    """
    client = thresholds.get("clients", {}).get(mac, {})
    vlan = thresholds.get("vlans", {}).get(str(vid), {})
    for entry in (client, vlan):
        quiet = entry.get("quiet_hours")
        if quiet and direction in quiet["sustained_mbps"] and in_hours(quiet["hours"], since) and in_hours(quiet["hours"], now):
            return quiet["sustained_mbps"][direction], quiet["hours"]
        if direction in entry.get("sustained_mbps", {}):
            return None
    return None


def recent_rates(db: sqlite3.Connection, mac: str, direction: str, polls: int, max_gap: int) -> Optional[list[float]]:
    """Per-poll rates (Mbps) of the last `polls` samples, or None if there
    aren't that many contiguous samples. Their minimum is a sustained rate
    (every poll was at least that fast, not a single spike), and their
    maximum says whether a client has stayed under a limit."""
    column = "up_bytes" if direction == "up" else "down_bytes"
    rows = db.execute(
        f"SELECT ts, {column}, seconds FROM samples WHERE mac = ? ORDER BY ts DESC LIMIT ?",
        (mac, polls),
    ).fetchall()
    if len(rows) < polls:
        return None
    for newer, older in zip(rows, rows[1:]):
        if newer[0] - older[0] > max_gap:
            return None
    return [mbps(byte_count, seconds) for _, byte_count, seconds in rows]


def daily_totals(db: sqlite3.Connection, mac: str, now: int) -> tuple[int, int]:
    row = db.execute(
        "SELECT COALESCE(SUM(up_bytes), 0), COALESCE(SUM(down_bytes), 0) FROM samples WHERE mac = ? AND ts > ?",
        (mac, now - DAY),
    ).fetchone()
    return row[0], row[1]


def baseline_daily(db: sqlite3.Connection, mac: str, now: int) -> Optional[tuple[float, float]]:
    """A client's average (up, down) bytes per day over the BASELINE_DAYS
    24h windows before the current one, counting only well-measured windows.
    None until there are BASELINE_MIN_DAYS of them."""
    rows = db.execute(
        """
        SELECT (? - ts) / ? AS day, SUM(up_bytes), SUM(down_bytes), SUM(seconds)
        FROM samples WHERE mac = ? AND ts <= ? AND ts > ?
        GROUP BY day
        """,
        (now, DAY, mac, now - DAY, now - (BASELINE_DAYS + 1) * DAY),
    ).fetchall()
    full = [(up, down) for _, up, down, seconds in rows if seconds >= BASELINE_FULL_DAY_FRACTION * DAY]
    if len(full) < BASELINE_MIN_DAYS:
        return None
    return sum(up for up, _ in full) / len(full), sum(down for _, down in full) / len(full)


# --- Discord ----------------------------------------------------------------


def post_discord(webhook_url: Optional[str], content: str) -> None:
    if not webhook_url:
        print(f"[discord dry-run]\n{content}", flush=True)
        return
    for chunk in split_message(content):
        post_chunk(webhook_url, chunk)


def post_chunk(webhook_url: str, chunk: str) -> None:
    """Post one message, waiting out Discord's rate limit (HTTP 429) if it
    asks for a reasonable wait."""
    request = urllib.request.Request(
        webhook_url,
        data=json.dumps({"content": chunk}).encode(),
        # Discord's edge rejects urllib's default User-Agent.
        headers={"Content-Type": "application/json", "User-Agent": f"omada-usage-monitor/{__version__}"},
        method="POST",
    )
    for attempt in range(DISCORD_RATE_LIMIT_RETRIES + 1):
        try:
            urllib.request.urlopen(request, timeout=30).close()
            return
        except urllib.error.HTTPError as error:
            wait = retry_after(error) if error.code == 429 else None
            if wait is None or wait > DISCORD_MAX_RETRY_WAIT_SECONDS or attempt == DISCORD_RATE_LIMIT_RETRIES:
                raise
            time.sleep(wait)


def retry_after(error: urllib.error.HTTPError) -> Optional[float]:
    """Seconds Discord asks us to wait: `retry_after` in the JSON body, else
    the Retry-After header."""
    try:
        return float(json.loads(error.read())["retry_after"])
    except (ValueError, KeyError, TypeError):
        header = error.headers.get("Retry-After") if error.headers else None
        try:
            return float(header) if header else None
        except ValueError:
            return None


def queue_message(db: sqlite3.Connection, content: str) -> None:
    """Queue a message for Discord inside the caller's transaction, so it's
    sent only if the poll that produced it commits. Chunks are queued
    separately, so a failure partway through a long message resends only
    the rest of it."""
    for chunk in split_message(content):
        db.execute("INSERT INTO outbox (content) VALUES (?)", (chunk,))
    # When full, drop the oldest: during a long outage the newest messages
    # describe the current state (ongoing problems re-alert after their
    # cooldowns). deliver_queued says how many were dropped.
    excess = queued_count(db) - MAX_QUEUED_MESSAGES
    if excess > 0:
        db.execute("DELETE FROM outbox WHERE id IN (SELECT id FROM outbox ORDER BY id LIMIT ?)", (excess,))
        set_meta(db, "outbox_dropped", str(int(get_meta(db, "outbox_dropped") or 0) + excess))
        print(f"discord outbox full: dropped the {excess} oldest queued messages", file=sys.stderr, flush=True)


def deliver_queued(db: sqlite3.Connection, webhook_url: Optional[str]) -> None:
    """Post queued messages oldest-first, committing after each one, so a
    failure never resends what already went out. Stops at the first failure;
    the rest wait for the next call. Never raises for Discord errors, so a
    Discord outage doesn't count as a failed poll."""
    dropped = int(get_meta(db, "outbox_dropped") or 0)
    if dropped:
        try:
            post_discord(webhook_url, f"⚠️ {dropped} older messages were dropped while Discord was unreachable.")
        except Exception as error:
            print(f"discord post failed ({queued_count(db)} messages queued): {error}", file=sys.stderr, flush=True)
            return
        set_meta(db, "outbox_dropped", "0")
        db.commit()
    for message_id, content in db.execute("SELECT id, content FROM outbox ORDER BY id").fetchall():
        try:
            post_discord(webhook_url, content)
        except Exception as error:
            print(f"discord post failed ({queued_count(db)} messages queued): {error}", file=sys.stderr, flush=True)
            return
        db.execute("DELETE FROM outbox WHERE id = ?", (message_id,))
        db.commit()


def queued_count(db: sqlite3.Connection) -> int:
    return db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0]


def split_message(content: str) -> list[str]:
    """Split on line boundaries to stay under Discord's per-message limit,
    re-opening a code block if a split lands inside one."""
    chunks, current, in_code = [], "", False
    for line in content.split("\n"):
        if len(current) + len(line) + 5 > DISCORD_LIMIT:
            chunks.append(current + ("```" if in_code else ""))
            current = "```\n" if in_code else ""
        current += line + "\n"
        if line.startswith("```"):
            in_code = not in_code
    if current.strip():
        chunks.append(current)
    return chunks


def describe(client: dict, thresholds: dict) -> str:
    vid = client.get("vid") or 0
    return f"**{client.get('name') or client['mac']}** ({vlan_label(thresholds, vid)}, `{client.get('ip')}`, `{client['mac']}`)"


# --- Poll -------------------------------------------------------------------


def record_poll(db: sqlite3.Connection, clients: list[dict], now: int, max_gap: int) -> None:
    for client in clients:
        mac = client["mac"]
        up, down, uptime = client.get("trafficUp") or 0, client.get("trafficDown") or 0, client.get("uptime") or 0
        vid = client.get("vid") or 0
        prev = db.execute("SELECT ts, up, down, uptime FROM counters WHERE mac = ?", (mac,)).fetchone()
        delta = compute_delta(prev, up, down, uptime, now, max_gap)
        if delta is not None:
            db.execute(
                "INSERT INTO samples VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (now, mac, client.get("name"), client.get("ip"), vid, *delta),
            )
        db.execute("INSERT OR REPLACE INTO counters VALUES (?, ?, ?, ?, ?)", (mac, now, up, down, uptime))
        db.execute(
            "INSERT OR IGNORE INTO first_seen VALUES (?, ?, ?, ?, ?)",
            (mac, now, client.get("name"), client.get("ip"), vid),
        )
        db.execute(
            "INSERT OR REPLACE INTO last_seen VALUES (?, ?, ?, ?, ?)",
            (mac, now, client.get("name"), client.get("ip"), vid),
        )
    db.execute("DELETE FROM samples WHERE ts < ?", (now - RETENTION_SECONDS,))
    db.execute("DELETE FROM last_seen WHERE ts < ?", (now - RETENTION_SECONDS,))


def check_alerts(db: sqlite3.Connection, clients: list[dict], thresholds: dict, now: int, poll_interval: int) -> list[str]:
    max_gap = poll_interval * 2
    messages = []
    arrows = {"up": "uploading", "down": "downloading"}
    for client in clients:
        mac, vid = client["mac"], client.get("vid") or 0
        if snoozed_until(thresholds, mac, now):
            # Skipped before claiming, so no cooldown starts: still over a
            # limit when the snooze ends means an alert right away.
            continue
        limits = limits_for(thresholds, mac, vid)
        up_24h, down_24h = daily_totals(db, mac, now)
        totals = {"up": up_24h, "down": down_24h}
        footer = f"24h so far: ↑ {gb(up_24h):.1f} GB  ↓ {gb(down_24h):.1f} GB"

        for direction in ("up", "down"):
            since = now - SUSTAINED_POLLS * poll_interval
            quiet = quiet_limit(thresholds, mac, vid, direction, since, now)
            limit, hours = quiet or (limits["sustained_mbps"].get(direction), None)
            # Set when a sustained alert posts, so its ✅ follows exactly one ⚠️.
            over = f"sustained_over_{direction}"
            rates = recent_rates(db, mac, direction, SUSTAINED_POLLS, max_gap)
            # A separate kind, so an evening alert's cooldown doesn't hide a quiet-hours one.
            kind = f"quiet_{direction}" if hours else f"sustained_{direction}"
            if limit is not None and rates and min(rates) > limit and claim_alert(db, mac, kind, now):
                when = f"quiet hours {hours} " if hours else ""
                minutes = SUSTAINED_POLLS * poll_interval // 60
                messages.append(
                    f"⚠️ {describe(client, thresholds)} has been {arrows[direction]} at ≥ {min(rates):.1f} Mbps "
                    f"for ~{minutes} min ({when}limit {limit} Mbps).\n{footer}"
                )
                db.execute("INSERT OR REPLACE INTO alerts VALUES (?, ?, ?)", (mac, over, now))
            elif limit is None or (rates and max(rates) <= limit):
                # Back under for as many polls as it took to alert, or no
                # limit anymore (then quietly, since there's nothing to be under).
                row = db.execute("SELECT ts FROM alerts WHERE mac = ? AND kind = ?", (mac, over)).fetchone()
                if row:
                    db.execute("DELETE FROM alerts WHERE mac = ? AND kind = ?", (mac, over))
                    if limit is not None:
                        messages.append(
                            f"✅ {describe(client, thresholds)} is {arrows[direction]} under {limit} Mbps again, "
                            f"{format_duration(now - row[0])} after the alert."
                        )

            limit = limits["daily_gb"].get(direction)
            if limit is not None and gb(totals[direction]) > limit and claim_alert(db, mac, f"daily_{direction}", now):
                messages.append(
                    f"📈 {describe(client, thresholds)} has {'uploaded' if direction == 'up' else 'downloaded'} "
                    f"{gb(totals[direction]):.1f} GB in the last 24h (limit {limit} GB).\n{footer}"
                )

        if any(limits["baseline_multiplier"].get(direction) is not None for direction in ("up", "down")):
            baseline = baseline_daily(db, mac, now)
            for d, direction in enumerate(("up", "down")):
                multiplier = limits["baseline_multiplier"].get(direction)
                if multiplier is None or baseline is None:
                    continue
                usual, today = baseline[d], totals[direction]
                if (
                    gb(today) > BASELINE_MIN_GB
                    and today > multiplier * usual
                    and claim_alert(db, mac, f"baseline_{direction}", now, BASELINE_COOLDOWN_SECONDS)
                ):
                    times = "far above" if not usual else format_ratio(today / usual)
                    messages.append(
                        f"🔺 {describe(client, thresholds)} has {'uploaded' if direction == 'up' else 'downloaded'} "
                        f"{gb(today):.1f} GB in the last 24h, {times} its usual {gb(usual):.1f} GB/day "
                        f"(limit {multiplier}×).\n{footer}"
                    )
    return messages


def new_device_alerts(db: sqlite3.Connection, clients: list[dict], thresholds: dict, now: int) -> list[str]:
    """A post for each client first seen in this poll on a VLAN with
    `alert_new_devices` set. Call after record_poll, which records first
    sightings."""
    started = db.execute("SELECT MIN(ts) FROM first_seen").fetchone()[0]
    if started is None or now <= started + NEW_DEVICE_GRACE_SECONDS:
        return []
    watched = {vid for vid, vlan in thresholds.get("vlans", {}).items() if vlan.get("alert_new_devices")}
    messages = []
    for client in clients:
        if str(client.get("vid") or 0) not in watched:
            continue
        first_seen = db.execute("SELECT ts FROM first_seen WHERE mac = ?", (client["mac"],)).fetchone()[0]
        if first_seen == now:
            note = (
                "\nIts MAC is randomized (locally administered), so it may be a known device using a private address."
                if is_randomized_mac(client["mac"]) else ""
            )
            messages.append(f"🆕 New device joined: {describe(client, thresholds)}{note}")
    return messages


def vlan_change_alerts(db: sqlite3.Connection, clients: list[dict], thresholds: dict, now: int) -> list[str]:
    """One post for clients seen on a different VLAN than last time, when
    either VLAN has `alert_vlan_changes` set. Call before record_poll, which
    overwrites the last-seen VLAN."""
    watched = {vid for vid, vlan in thresholds.get("vlans", {}).items() if vlan.get("alert_vlan_changes")}
    moved = []
    for client in clients:
        if client.get("vid") is None:  # Unknown, not a move to VLAN 0.
            continue
        row = db.execute("SELECT vid FROM last_seen WHERE mac = ?", (client["mac"],)).fetchone()
        old, new = (str(row[0]) if row else None), str(client["vid"])
        if old is None or old == new or not {old, new} & watched:
            continue
        if claim_alert(db, client["mac"], "vlan_change", now):
            moved.append((describe(client, thresholds), f"{vlan_label(thresholds, int(old))} → {vlan_label(thresholds, int(new))}"))
    return [grouped("🔀", "moved to a different VLAN", "devices moved to a different VLAN", moved)] if moved else []


def offline_minutes(thresholds: dict, mac: str, vid: int) -> Optional[float]:
    """How long a client can be unseen before an offline alert: its own
    `alert_offline_minutes` if it has the key (null opts it out), else its
    VLAN's."""
    client = thresholds.get("clients", {}).get(mac, {})
    if "alert_offline_minutes" in client:
        return client["alert_offline_minutes"]
    return thresholds.get("vlans", {}).get(str(vid), {}).get("alert_offline_minutes")


def offline_alerts(db: sqlite3.Connection, clients: list[dict], thresholds: dict, now: int) -> list[str]:
    """Posts for clients unseen longer than their `alert_offline_minutes`,
    once per absence, and for those clients coming back. Each poll's are
    grouped into one post, so a VLAN dropping at once doesn't flood the
    channel. Call after record_poll, which records sightings.

    Only clients seen since this feature shipped can alert (last_seen starts
    empty), so turning it on doesn't post about devices long gone. A poll
    that sees no clients at all is more likely a controller glitch than
    everything going offline, so it changes nothing."""
    if not clients:
        return []
    present = {client["mac"] for client in clients}
    back = []
    for mac, last in db.execute("SELECT mac, ts FROM alerts WHERE kind = 'offline'").fetchall():
        if mac in present:
            db.execute("DELETE FROM alerts WHERE mac = ? AND kind = 'offline'", (mac,))
            client = next(client for client in clients if client["mac"] == mac)
            back.append((describe(client, thresholds), f"after {format_duration(now - last)}"))

    gone = []
    rows = db.execute(
        """
        SELECT mac, ts, name, ip, vid FROM last_seen
        WHERE ts < ? AND mac NOT IN (SELECT mac FROM alerts WHERE kind = 'offline')
        ORDER BY ts
        """,
        (now,),
    ).fetchall()
    for mac, last, name, ip, vid in rows:
        minutes = offline_minutes(thresholds, mac, vid)
        if minutes is None or now - last < minutes * 60:
            continue
        # The alert's ts is when the client was last seen, for the "back" post.
        db.execute("INSERT OR REPLACE INTO alerts VALUES (?, 'offline', ?)", (mac, last))
        client = {"mac": mac, "name": name, "ip": ip, "vid": vid}
        gone.append((describe(client, thresholds), f"last seen {format_duration(now - last)} ago"))

    messages = []
    if gone:
        messages.append(grouped("📴", "has gone offline", "devices have gone offline", gone))
    if back:
        messages.append(grouped("✅", "is back online", "devices are back online", back))
    return messages


def grouped(icon: str, one: str, many: str, items: list[tuple[str, str]]) -> str:
    """One post for (client description, detail) pairs: a sentence for one
    client, a list for several."""
    if len(items) == 1:
        (client, detail), = items
        return f"{icon} {client} {one} ({detail})."
    return f"{icon} {len(items)} {many}:\n" + "\n".join(f"• {client} ({detail})" for client, detail in items)


def format_duration(seconds: int) -> str:
    minutes = seconds // 60
    if not minutes:
        return "under 1 min"
    if minutes < 60:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h {minutes}m" if minutes else f"{hours}h"
    days, hours = divmod(hours, 24)
    return f"{days}d {hours}h" if hours else f"{days}d"


def is_randomized_mac(mac: str) -> bool:
    """Phones and laptops use random, "locally administered" MACs for privacy;
    those have the second-lowest bit of the first octet set."""
    return mac[1:2].upper() in ("2", "6", "A", "E")


def format_ratio(ratio: float) -> str:
    """Rounded up, so a ratio just over its limit never reads as the limit
    ("5.0× (limit 5×)"): to a tenth below 10×, to a whole number above."""
    # round() first so float noise (2.1 / 0.3 = 7.000000000000001) doesn't round 7.0 up to 7.1.
    if ratio < 10:
        return f"{math.ceil(round(ratio * 10, 6)) / 10:.1f}×"
    return f"{math.ceil(round(ratio, 6))}×"


def claim_alert(db: sqlite3.Connection, mac: str, kind: str, now: int, cooldown: int = ALERT_COOLDOWN_SECONDS) -> bool:
    """True (and records the alert) unless the same alert fired within the cooldown."""
    row = db.execute("SELECT ts FROM alerts WHERE mac = ? AND kind = ?", (mac, kind)).fetchone()
    if row and now - row[0] < cooldown:
        return False
    db.execute("INSERT OR REPLACE INTO alerts VALUES (?, ?, ?)", (mac, kind, now))
    return True


def check_wan_ip(db: sqlite3.Connection, ips: list[str], expected: Optional[str], hint: Optional[str], now: int) -> list[str]:
    """Posts for the gateway's WAN IPs: when they change from the last poll,
    and (with `expected`) while it isn't among them, repeating daily as a
    reminder, plus once more when it matches again. The last-seen IPs are
    kept in the DB, so a restart neither re-alerts nor misses a change. No
    IPs (WAN down, gateway offline) changes nothing."""
    if not ips:
        return []
    current = ", ".join(f"`{ip}`" for ip in ips)
    suffix = f"\n{hint}" if hint else ""
    messages = []
    last = get_meta(db, "wan_ips")
    set_meta(db, "wan_ips", ",".join(ips))
    changed = last is not None and last != ",".join(ips)
    if changed:
        previous = ", ".join(f"`{ip}`" for ip in last.split(","))
        messages.append(f"🌐 The gateway's WAN IP changed: {previous} → {current}.{suffix}")
    if expected is None:
        return messages
    if expected not in ips:
        set_meta(db, "wan_ip_mismatch", "1")
        # A change message already says it; claiming still starts the daily repeat.
        if claim_alert(db, "gateway", "wan_ip_mismatch", now, DAY) and not changed:
            messages.append(f"🌐 The gateway's WAN IP is {current}, not the expected `{expected}` (EXPECTED_WAN_IP).{suffix}")
    elif get_meta(db, "wan_ip_mismatch") == "1":
        set_meta(db, "wan_ip_mismatch", "0")
        db.execute("DELETE FROM alerts WHERE mac = 'gateway' AND kind = 'wan_ip_mismatch'")
        messages.append(f"✅ The gateway's WAN IP matches EXPECTED_WAN_IP (`{expected}`) again.")
    return messages


def is_private_wan_ip(ip: str) -> bool:
    try:
        return any(ipaddress.ip_address(ip) in network for network in PRIVATE_WAN_NETWORKS)
    except ValueError:
        return False


def public_wan_ips(ips: list[str], hostname: Optional[str]) -> list[str]:
    """The gateway's WAN IPs, with private ones (it's behind another router)
    replaced by what `hostname`, e.g. a DDNS name kept up to date with the
    public IP, resolves to. Unchanged without a hostname or private IPs."""
    if not hostname or not any(is_private_wan_ip(ip) for ip in ips):
        return ips
    try:
        resolved = {info[4][0] for info in socket.getaddrinfo(hostname, None, socket.AF_INET)}
    except OSError as error:
        raise RuntimeError(f"WAN_IP_HOSTNAME lookup failed: {getattr(error, 'strerror', None) or error}") from error
    return sorted({ip for ip in ips if not is_private_wan_ip(ip)} | resolved)


def wan_ip_alerts(db: sqlite3.Connection, client: OmadaClient, config: Config, now: int) -> list[str]:
    """check_wan_ip on the gateway's live WAN IPs, or the public IP behind
    them with WAN_IP_HOSTNAME. A failed read (e.g. the API client isn't
    allowed to see gateway status, or the hostname doesn't resolve) doesn't
    fail the poll or count as a change; it's posted once per distinct error."""
    try:
        ips = public_wan_ips(client.wan_ips(), config.wan_ip_hostname)
    except Exception as error:
        print(f"WAN IP check failed: {error}", file=sys.stderr, flush=True)
        if get_meta(db, "wan_ip_error") == str(error):
            return []
        set_meta(db, "wan_ip_error", str(error))
        return [f"⚠️ Can't read the gateway's WAN IP, so WAN IP alerts are paused: `{error}`"]
    set_meta(db, "wan_ip_error", "")
    return check_wan_ip(db, ips, config.expected_wan_ip, config.wan_ip_hint, now)


# --- Daily report -----------------------------------------------------------


def build_report(db: sqlite3.Connection, thresholds: dict, now: int) -> str:
    since = now - DAY
    oldest = db.execute("SELECT MIN(ts - seconds) FROM samples WHERE ts > ?", (since,)).fetchone()[0]
    if oldest is None:
        return "📊 **Daily usage report** — no usage samples in the last 24h yet."
    hours = (now - max(oldest, since)) / 3600

    rows = db.execute(
        """
        SELECT mac, name, vid, SUM(up_bytes) AS up, SUM(down_bytes) AS down
        FROM samples WHERE ts > ?
        GROUP BY mac ORDER BY up + down DESC
        """,
        (since,),
    ).fetchall()

    def table(selected: list) -> str:
        lines = [f"{'Device':<26} {'VLAN':<8} {'Up GB':>7} {'Down GB':>8}"]
        for _, name, vid, up, down in selected:
            lines.append(f"{(name or '?')[:26]:<26} {vlan_label(thresholds, vid)[:8]:<8} {gb(up):>7.1f} {gb(down):>8.1f}")
        return "```\n" + "\n".join(lines) + "\n```"

    watched_vids = {int(vid) for vid, vlan in thresholds.get("vlans", {}).items() if vlan.get("report_top_uploaders")}
    top_uploaders = sorted((r for r in rows if r[2] in watched_vids), key=lambda r: r[3], reverse=True)[:5]
    total_up = sum(r[3] for r in rows)
    total_down = sum(r[4] for r in rows)

    parts = [
        f"📊 **Daily usage report** — last {hours:.0f}h, all clients: ↑ {gb(total_up):.1f} GB  ↓ {gb(total_down):.1f} GB",
        "_Per-client counters include LAN traffic (e.g. streaming from a local media server), not just internet._",
        "**Top 10 by total traffic**",
        table(rows[:10]),
    ]
    if top_uploaders:
        labels = "/".join(vlan_label(thresholds, vid) for vid in sorted(watched_vids))
        parts += [f"**Top {labels} uploaders**", table(top_uploaders)]

    new_devices = db.execute(
        "SELECT name, ip, mac, vid FROM first_seen WHERE ts > ? AND ts > (SELECT MIN(ts) FROM first_seen) + ? ORDER BY ts",
        (since, NEW_DEVICE_GRACE_SECONDS),
    ).fetchall()
    if new_devices:
        parts.append("**New devices seen**")
        parts += [
            f"• {name or '?'} — `{ip}` `{mac}` ({vlan_label(thresholds, vid)})" + (" — randomized MAC" if is_randomized_mac(mac) else "")
            for name, ip, mac, vid in new_devices
        ]
    snoozed = sorted(
        (until, mac) for mac in thresholds.get("clients", {}) if (until := snoozed_until(thresholds, mac, now))
    )
    if snoozed:
        parts.append("**Snoozed** (no usage alerts)")
        for until, mac in snoozed:
            row = db.execute("SELECT name FROM first_seen WHERE mac = ?", (mac,)).fetchone()
            parts.append(f"• {(row and row[0]) or mac} `{mac}` — until {until}")
    return "\n".join(parts)


def report_due(db: sqlite3.Connection, report_hour: int, now: int) -> bool:
    local = time.localtime(now)
    return local.tm_hour >= report_hour and get_meta(db, "last_report_date") != time.strftime("%Y-%m-%d", local)


# --- Prometheus metrics -----------------------------------------------------


class Metrics:
    """What the optional /metrics endpoint serves. The poll loop records into
    it and the HTTP server thread renders it, so the server never touches
    SQLite (whose connection belongs to the poll thread)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.clients: list[dict] = []
        self.client_count = 0
        self.polls = {"success": 0, "failure": 0}
        self.consecutive_failures = 0
        self.last_success: Optional[int] = None
        self.queued = 0

    def record_queued(self, count: int) -> None:
        with self.lock:
            self.queued = count

    def record_success(self, clients: list[dict], now: int) -> None:
        with self.lock:
            self.clients = clients
            self.client_count = len(clients)
            self.polls["success"] += 1
            self.consecutive_failures = 0
            self.last_success = now

    def record_failure(self) -> None:
        with self.lock:
            # Drop the per-client series so an outage shows as a gap in
            # graphs, rather than stale counters that read as zero traffic.
            self.clients = []
            self.polls["failure"] += 1
            self.consecutive_failures += 1

    def render(self) -> str:
        with self.lock:
            clients, client_count, polls = list(self.clients), self.client_count, dict(self.polls)
            consecutive_failures, last_success, queued = self.consecutive_failures, self.last_success, self.queued

        lines = []

        def metric(name: str, kind: str, help_text: str, samples: list[tuple[dict, float]]) -> None:
            lines.append(f"# HELP {name} {help_text}")
            lines.append(f"# TYPE {name} {kind}")
            for labels, value in samples:
                label_text = ",".join(f'{key}="{escape_label(str(val))}"' for key, val in labels.items())
                lines.append(f"{name}{{{label_text}}} {value}" if labels else f"{name} {value}")

        metric("omada_usage_monitor_info", "gauge", "Monitor version.", [({"version": __version__}, 1)])
        metric(
            "omada_usage_monitor_polls_total", "counter", "Polls of the Omada controller, by result.",
            [({"result": result}, count) for result, count in polls.items()],
        )
        metric(
            "omada_usage_monitor_consecutive_poll_failures", "gauge", "Failed polls since the last successful one.",
            [({}, consecutive_failures)],
        )
        if last_success is not None:
            metric(
                "omada_usage_monitor_last_success_timestamp_seconds", "gauge", "Unix time of the last successful poll.",
                [({}, last_success)],
            )
        metric("omada_usage_monitor_clients", "gauge", "Clients seen in the last successful poll.", [({}, client_count)])
        metric(
            "omada_usage_monitor_queued_messages", "gauge", "Discord messages waiting to be delivered.",
            [({}, queued)],
        )

        def client_labels(client: dict) -> dict:
            return {"mac": client["mac"], "name": client.get("name") or "", "vlan": client.get("vid") or 0}

        for direction, field, verb in (("upload", "trafficUp", "sent"), ("download", "trafficDown", "received")):
            metric(
                f"omada_client_{direction}_bytes_total", "counter",
                f"Bytes the client has {verb}, including LAN traffic. Omada resets it when the client reconnects.",
                [(client_labels(client), client.get(field) or 0) for client in clients],
            )
        return "\n".join(lines) + "\n"


def escape_label(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def serve_metrics(metrics: Metrics, port: int) -> ThreadingHTTPServer:
    """Serve `metrics` at /metrics on a background thread."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.split("?")[0] != "/metrics":
                self.send_error(404)
                return
            body = metrics.render().encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass  # One line per scrape would drown out the poll log.

    server = ThreadingHTTPServer(("", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


# --- Main loop --------------------------------------------------------------


def run_once(config: Config, client: OmadaClient, db: sqlite3.Connection, now: int) -> list[dict]:
    """One poll; returns the clients it saw."""
    max_gap = config.poll_interval * 2
    thresholds, problems = load_thresholds(config.thresholds_path)
    clients = client.list_clients()
    moves = vlan_change_alerts(db, clients, thresholds, now)
    record_poll(db, clients, now, max_gap)
    report_threshold_problems(db, config.webhook_url, config.thresholds_path, problems)
    alerts = check_alerts(db, clients, thresholds, now, config.poll_interval) + new_device_alerts(db, clients, thresholds, now)
    alerts += offline_alerts(db, clients, thresholds, now) + moves
    if config.wan_ip_alerts:
        alerts += wan_ip_alerts(db, client, config, now)
    for message in alerts:
        queue_message(db, message)
    if report_due(db, config.report_hour, now):
        # Skip (but still mark as sent) when there's nothing to report yet, e.g.
        # the first poll after a fresh start past the report hour.
        if db.execute("SELECT 1 FROM samples WHERE ts > ? LIMIT 1", (now - DAY,)).fetchone():
            queue_message(db, build_report(db, thresholds, now))
        set_meta(db, "last_report_date", time.strftime("%Y-%m-%d", time.localtime(now)))
    db.commit()
    with open(config.heartbeat_path, "w") as f:
        f.write(str(now))
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} polled {len(clients)} clients", flush=True)
    deliver_queued(db, config.webhook_url)
    return clients


def send_now(db: sqlite3.Connection, webhook_url: Optional[str], message: str) -> None:
    """Queue and deliver a message outside a poll, e.g. monitor health."""
    queue_message(db, message)
    db.commit()
    deliver_queued(db, webhook_url)


def check_thresholds(path: str) -> int:
    """Print what a thresholds file configures, or its problems. Every problem
    means part of the file is being ignored, so any problem fails the check.
    Returns the exit code."""
    thresholds, problems = load_thresholds(path)
    if problems:
        for problem in problems:
            print(f"{path}: {problem}")
        return 1
    print(f"{path}: OK ({len(thresholds['vlans'])} VLANs, {len(thresholds['clients'])} client overrides)")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--version", action="version", version=f"omada-usage-monitor {__version__}")
    parser.add_argument("--once", action="store_true", help="poll once and exit")
    parser.add_argument("--report-now", action="store_true", help="print/post the daily report from stored data and exit")
    parser.add_argument(
        "--check-thresholds", nargs="?", const="", metavar="PATH",
        help="check a thresholds file (default: $THRESHOLDS_PATH) and exit; non-zero if it has problems",
    )
    args = parser.parse_args()

    if args.check_thresholds is not None:
        sys.exit(check_thresholds(args.check_thresholds or default_thresholds_path()))

    config = Config.from_env()
    db = open_db(config.db_path)

    if args.report_now:
        thresholds, problems = load_thresholds(config.thresholds_path)
        for problem in problems:
            print(f"thresholds file {config.thresholds_path}: {problem}", file=sys.stderr, flush=True)
        post_discord(config.webhook_url, build_report(db, thresholds, int(time.time())))
        return

    print(f"omada-usage-monitor {__version__} starting", flush=True)
    client = OmadaClient(config)
    metrics = Metrics()
    if config.metrics_port is not None and not args.once:
        serve_metrics(metrics, config.metrics_port)
        print(f"serving Prometheus metrics on :{config.metrics_port}/metrics", flush=True)
    failures = 0
    while True:
        try:
            now = int(time.time())
            metrics.record_success(run_once(config, client, db, now), now)
            if failures >= FAILURE_ALERT_POLLS:
                send_now(db, config.webhook_url, "✅ Usage monitor is reaching the Omada controller again.")
            failures = 0
        except Exception as error:  # Keep polling through transient controller/network failures.
            if args.once:
                raise
            db.rollback()
            metrics.record_failure()
            failures += 1
            print(f"poll failed ({failures} in a row): {error}", file=sys.stderr, flush=True)
            if failures == FAILURE_ALERT_POLLS:
                try:
                    send_now(
                        db, config.webhook_url,
                        f"🛑 Usage monitor has failed {failures} polls in a row and isn't seeing traffic. Last error: `{error}`",
                    )
                except Exception as queue_error:
                    print(f"failed to queue failure alert: {queue_error}", file=sys.stderr, flush=True)
        metrics.record_queued(queued_count(db))
        if args.once:
            return
        time.sleep(config.poll_interval)


if __name__ == "__main__":
    main()
