# Monitoring

Two watchers, both sending push alerts to the ntfy app (https://ntfy.sh, no account) on one
private topic:

1. **`watchdog.sh`, on the VPS, every minute** (root's crontab):
   API, workbench, website, database, Qdrant, embedder, disk (≥ 90%) and memory (< 400 MB).
   - **Speed:** 5 random real requests from `sample_paths.txt` each minute; "SLOW" alert when
     their median stays over 2 s for 5 minutes (`SLOW_SECONDS`, `SLOW_MINUTES`).
   - **Alerts:** after 3 failing minutes; reminds every hour; says when the problem clears.
   - **Restarts:** the API or workbench container when it stops answering (at most every 15 min).
2. **`.github/workflows/uptime.yml`, on GitHub, every 5 minutes:** the site and the API from
   outside, so a dead server still raises an alert.

## Setup

- **Topic:** `/root/monitor/topic` on the server (root-only), and the repository secret
  `NTFY_TOPIC`. Not committed: anyone with the topic can read and send to it.
- **Script:** installed at `/root/monitor/watchdog.sh`, with `sample_paths.txt` beside it. The crontab line is:
  `* * * * * /root/monitor/watchdog.sh >> /root/monitor/watchdog.log 2>&1`
- **State:** a file per failing check in `/root/monitor/state/`. Delete one to reset it.

## Dashboard (Beszel)

https://monitor.thaqalaynlibrary.com shows CPU, memory, disk, network and each Docker container,
with history. Hub and agent use about 16 MB of memory together. The compose file is
`beszel/docker-compose.yml`, run from `/root/beszel` on the server (outside Coolify):
`cd /root/beszel && docker compose up -d`. The agent talks to the hub over a Unix socket
(`/beszel_socket/beszel.sock`, the "host" of the system in Beszel) and opens no port.
