#!/usr/bin/env python3
"""Totals for /admin/stats from the proxy's access log, run every minute by cron on the server
(see tools/monitor/README.md). Standard library only.

Reads the lines added since the last run, adds them to this run's totals and writes the totals
of the hours and days still open to the database. Whole totals are written, not differences, so
a run that failed halfway is repaired by the next one. Addresses never leave this script: they
are kept as salted hashes, for at most two days, only to count different people.

    traffic_stats.py                 one run
    traffic_stats.py --backfill F... read these older logs first (oldest first, .gz too);
                                     only for the first run, before there is any state
"""

from __future__ import annotations

import datetime as dt
import fcntl
import gzip
import hashlib
import json
import os
import pickle
import re
import secrets
import shutil
import subprocess
import sys
import time
from bisect import bisect_left
from collections import defaultdict

LOG = os.environ.get("TRAFFIC_LOG", "/data/coolify/proxy/access/access.log")
STATE = os.environ.get("TRAFFIC_STATE", "/root/monitor/traffic.state")
PSQL = os.environ.get(
    "TRAFFIC_PSQL",
    "docker exec -i huf6d33j3nrd4wr9mx5wn4bv psql -U thaqalayn -d thaqalayn",
).split()
API_HOST = "api.thaqalaynlibrary.com"
MAX_SECONDS = 45  # a run stops reading after this and goes on in the next minute
# upper bounds (ms) of the `times` slots; one more slot for anything slower.
# app/services/admin_stats.py has the same list.
BOUNDS = (50, 100, 200, 300, 500, 750, 1000, 1500, 2000, 3000, 5000, 10000)

BOT = re.compile(r"bot|crawl|spider|slurp|externalhit|preview|python|scrapy|go-http|wget", re.I)
DOWNLOAD = re.compile(r"/api/books/(\d+)/download/?$")


def source_of(agent: str) -> str:
    if agent.startswith("okhttp"):
        return "android"
    if "CFNetwork" in agent and agent.startswith("Thaq"):
        return "ios"
    if agent.startswith("ThaqalaynWebsite") or agent == "node":
        return "website"  # the website's own server asking for its pages
    if BOT.search(agent):
        return "bot"
    return "browser" if agent.startswith("Mozilla") else "other"


def route_of(method: str, path: str) -> str:
    """The path without what is specific to one request (ids, names), so errors add up."""
    parts = path.split("/")[:6]
    known = [p if re.fullmatch(r"[a-z][a-z_-]{0,24}", p) or not p else ":id" for p in parts]
    return f"{method[:8]} {'/'.join(known)}"


class Totals:
    def __init__(self) -> None:
        self.salt = secrets.token_bytes(16)
        self.offset = 0
        self.cpu: tuple[int, int, int] | None = None
        self.hours: dict = {}  # (hour, source) -> [requests, errors, downloads, bytes, times]
        self.errors: dict = defaultdict(int)  # (hour, route, status) -> n
        self.people: dict = defaultdict(set)  # (day, source) -> hashes
        self.books: dict = {}  # (day, book) -> [downloads, hashes]

    def add(self, line: bytes) -> None:
        try:
            d = json.loads(line)
            if d["RequestHost"] != API_HOST:
                return
            at, ip = d["StartUTC"], d["ClientHost"]
            status, method = d["DownstreamStatus"], d["RequestMethod"]
            path = d["RequestPath"].split("?", 1)[0]
            took, size = d["Duration"] / 1e6, d["DownstreamContentSize"]
        except (ValueError, KeyError, TypeError, AttributeError):
            return  # a line cut by the rotation, or not a request
        agent = d.get("request_User-Agent") or ""
        if agent.startswith("curl") or path.startswith("/admin/stats"):
            return  # the watchdog's own checks, and this page
        hour, day, source = at[:13] + ":00Z", at[:10], source_of(agent)
        h = self.hours.get((hour, source))
        if h is None:
            h = self.hours[hour, source] = [0, 0, 0, 0, [0] * (len(BOUNDS) + 1)]
        h[0] += 1
        h[3] += size
        if status >= 500:
            h[1] += 1
            self.errors[hour, route_of(method, path), status] += 1
        who = None
        if source in ("android", "ios", "browser"):
            who = hashlib.blake2b(ip.encode(), digest_size=6, key=self.salt).digest()
            self.people[day, source].add(who)
        m = DOWNLOAD.search(path)  # 302: the file itself comes from Cloudflare (book_files.py)
        if m:
            if status in (200, 302) and method == "GET" and len(m[1]) < 10:
                h[2] += 1
                b = self.books.get((day, int(m[1])))
                if b is None:
                    b = self.books[day, int(m[1])] = [0, set()]
                b[0] += 1
                if who:
                    b[1].add(who)
        elif status < 400 and not path.startswith("/api/chat"):
            h[4][bisect_left(BOUNDS, took)] += 1

    def forget(self, today: dt.date) -> None:
        """Drop what no new line can change: days before yesterday."""
        keep = str(today - dt.timedelta(days=1))
        for name in ("hours", "errors", "people", "books"):
            kept = {k: v for k, v in getattr(self, name).items() if k[0] >= keep}
            old = getattr(self, name)
            old.clear()
            old.update(kept)


def read_new(t: Totals, deadline: float) -> None:
    """The lines after t.offset. The log is rotated by copying it to .1 and emptying it, so a
    log shorter than the offset means the rest of the old one is in .1."""
    if os.path.getsize(LOG) < t.offset:
        if read_from(t, LOG + ".1", deadline):
            t.offset = 0
        else:
            return  # out of time: the rest of .1 in the next run
    read_from(t, LOG, deadline)


def read_from(t: Totals, path: str, deadline: float) -> bool:
    """Whole lines from t.offset to the end; False when it had to stop earlier."""
    try:
        f = open(path, "rb")
    except FileNotFoundError:
        return True
    with f:
        f.seek(t.offset)
        for i, line in enumerate(f):
            if not line.endswith(b"\n"):
                break  # still being written
            t.offset += len(line)
            t.add(line)
            if i % 2000 == 0 and time.monotonic() > deadline:
                return False
    return True


def server_sample(t: Totals) -> str:
    v = [int(x) for x in open("/proc/stat").readline().split()[1:9]]
    now = (sum(v), v[3] + v[4], v[7])  # all, idle + waiting, steal
    before, t.cpu = t.cpu, now
    if not before or now[0] <= before[0]:
        return ""
    span = now[0] - before[0]
    idle, steal = now[1] - before[1], now[2] - before[2]
    mem = dict(line.split(":", 1) for line in open("/proc/meminfo"))
    total, free = (int(mem[k].split()[0]) for k in ("MemTotal", "MemAvailable"))
    disk = shutil.disk_usage("/")
    values = (100 * (span - idle - steal) / span, 100 * steal / span, 100 * (1 - free / total),
              100 * disk.used / (disk.used + disk.free))
    return (
        "INSERT INTO server_samples (at, cpu, steal, memory, disk, disk_free) VALUES (now(), "
        + ", ".join(f"{max(0.0, x):.1f}" for x in values) + f", {disk.free})"
        " ON CONFLICT DO NOTHING;\n"
        "DELETE FROM server_samples WHERE at < now() - interval '15 days';\n"
        "DELETE FROM book_downloads WHERE day < current_date - 100;\n"
    )


def upsert(table: str, key: tuple, columns: tuple, rows: list[str]) -> str:
    """COPY into a temporary table, then into the real one, replacing the same keys."""
    if not rows:
        return ""
    names = ", ".join(key + columns)
    changes = ", ".join(f"{c} = EXCLUDED.{c}" for c in columns)
    differs = f"({', '.join(f'{table}.{c}' for c in columns)}) IS DISTINCT FROM " \
              f"({', '.join(f'EXCLUDED.{c}' for c in columns)})"
    return (
        f"CREATE TEMP TABLE new_{table} (LIKE {table}) ON COMMIT DROP;\n"
        f"COPY new_{table} ({names}) FROM stdin;\n" + "\n".join(rows) + "\n\\.\n"
        f"INSERT INTO {table} ({names}) SELECT {names} FROM new_{table}"
        f" ON CONFLICT ({', '.join(key)}) DO UPDATE SET {changes} WHERE {differs};\n"
    )


def sql_of(t: Totals) -> str:
    # route_of leaves only letters, "/", ":" and "-": nothing COPY would need escaped, but the
    # method comes from the client
    def clean(s: str) -> str:
        return re.sub(r"[^A-Za-z0-9 /:_-]", "", s)

    return (
        upsert("traffic_hours", ("hour", "source"),
               ("requests", "errors", "downloads", "bytes", "times"),
               [f"{h}\t{s}\t{v[0]}\t{v[1]}\t{v[2]}\t{v[3]}\t{{{','.join(map(str, v[4]))}}}"
                for (h, s), v in t.hours.items()])
        + upsert("traffic_people", ("day", "source"), ("people",),
                 [f"{d}\t{s}\t{len(v)}" for (d, s), v in t.people.items()])
        + upsert("traffic_errors", ("hour", "route", "status"), ("n",),
                 [f"{h}\t{clean(r)}\t{int(s)}\t{n}" for (h, r, s), n in t.errors.items()])
        + upsert("book_downloads", ("day", "book_id"), ("downloads", "people"),
                 [f"{d}\t{b}\t{v[0]}\t{len(v[1])}" for (d, b), v in t.books.items()])
    )


def save(t: Totals) -> None:
    tmp = STATE + ".tmp"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as f:
        pickle.dump(t.__dict__, f)
    os.replace(tmp, STATE)


def main(backfill: list[str]) -> int:
    lock = open(STATE + ".lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return 0  # the last run is still reading
    t = Totals()
    if os.path.exists(STATE):
        if backfill:
            sys.exit(f"{STATE} exists: these logs may already be counted")
        with open(STATE, "rb") as f:
            t.__dict__.update(pickle.load(f))
    for path in backfill:
        with gzip.open(path, "rb") if path.endswith(".gz") else open(path, "rb") as f:
            for line in f:
                t.add(line)
        print(path, "read", flush=True)
    read_new(t, time.monotonic() + (1e9 if backfill else MAX_SECONDS))
    sql = "BEGIN;\n" + sql_of(t) + server_sample(t) + "COMMIT;\n"
    done = subprocess.run([*PSQL, "-q", "-v", "ON_ERROR_STOP=1"], input=sql.encode(),
                          capture_output=True, timeout=120)
    if done.returncode:
        print(dt.datetime.now(dt.UTC), done.stderr.decode()[:500], file=sys.stderr)
    else:
        t.forget(dt.datetime.now(dt.UTC).date())
    save(t)
    return done.returncode


if __name__ == "__main__":
    args = sys.argv[1:]
    sys.exit(main(args[1:] if args[:1] == ["--backfill"] else []))
