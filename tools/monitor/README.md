# Monitoring

Two watchers, both sending push alerts to the ntfy app (https://ntfy.sh, no account) on one
private topic:

1. **`watchdog.sh`, on the VPS, every minute** (root's crontab):
   API, workbench, website, database, Qdrant, embedder, disk (≥ 90%) and memory (< 400 MB).
   - **Alerts:** after 3 failing minutes; reminds every hour; says when the problem clears.
   - **Restarts:** the API or workbench container when it stops answering (at most every 15 min).
2. **`.github/workflows/uptime.yml`, on GitHub, every 5 minutes:** the site and the API from
   outside, so a dead server still raises an alert.

## Setup

- **Topic:** `/root/monitor/topic` on the server (root-only), and the repository secret
  `NTFY_TOPIC`. Not committed: anyone with the topic can read and send to it.
- **Script:** installed at `/root/monitor/watchdog.sh`. The crontab line is:
  `* * * * * /root/monitor/watchdog.sh >> /root/monitor/watchdog.log 2>&1`
- **State:** a file per failing check in `/root/monitor/state/`. Delete one to reset it.
