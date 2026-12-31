# Monitoring

Two watchers, both sending push alerts to the ntfy app (https://ntfy.sh, no account) on one
private topic:

1. **`watchdog.sh`, on the VPS, every minute** (root's crontab):
   API, workbench, website, database, Qdrant, embedder, disk (≥ 90%) and memory (< 400 MB).
   - **Speed:** 5 random real requests from `sample_paths.txt` each minute; "SLOW" alert when
     their median stays over 2 s for 5 minutes (`SLOW_SECONDS`, `SLOW_MINUTES`).
   - **Sign-in:** "BROKEN" alert when none of the last 8 people who asked for an emailed code used
     it (`SIGNIN_PEOPLE`): the emails are not arriving, even if the provider accepted them.
   - **Chatbot:** "BROKEN" alert as soon as the last 5 questions all failed (`CHAT_QUESTIONS`), with
     the reason (quota, credit, overload), and "REACHED" when our own daily limit is used up.
   - **Stores (Plus):** "FAILING" alert when the talk with Apple or Google failed 3 times in a row:
     purchases, notifications or the hourly checks (table `store_health`), with the last reason.
     One "purchase refused" message, at most every 6 hours, for purchases of another app id or
     unknown to the store (each user counts once).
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

## Request statistics (GoAccess)

https://stats.thaqalaynlibrary.com (login `admin`, password set by the owner) shows live
requests per second, top pages, bots and AI crawlers, status codes and response times, from
the proxy's access log. Files in `goaccess/`; runs from `/root/goaccess` on the server.

- **Access log:** turned on in Coolify (Servers > localhost > Proxy) with these lines in the
  proxy's `command:` list. Keep them when Coolify's proxy configuration is reset:
  ```
  - '--accesslog=true'
  - '--accesslog.format=json'
  - '--accesslog.filepath=/traefik/access/access.log'
  - '--accesslog.fields.headers.names.User-Agent=keep'
  - '--accesslog.fields.headers.names.Referer=keep'
  ```
  The file is `/data/coolify/proxy/access/access.log` on the server, rotated daily and kept
  14 days by `/etc/logrotate.d/traefik-access` (`goaccess/logrotate.conf`).
- **Login:** `/data/coolify/proxy/stats.htpasswd`, made with
  `htpasswd -nB admin | ssh root@<server> 'cat > /data/coolify/proxy/stats.htpasswd'`.
- **History:** GoAccess keeps 30 days in `/root/goaccess/data`.
- **Visitors:** the website is behind Cloudflare, so its visitors show Cloudflare's addresses;
  page and bot counts are right, unique-visitor counts for the website are not.

## Totals for the admin statistics page (`traffic_stats.py`)

`/admin/stats` (admin panel) shows requests, speed, errors, app users per day, downloads and the
server's load. They come from `traffic_stats.py`, which reads the new lines of the access log
every minute and writes totals to the database (`traffic_hours`, `traffic_people`,
`traffic_errors`, `book_downloads`, `server_samples`). Addresses are only kept as salted hashes in
its state file, for two days, to count different people; they never reach the database.

- **Install:** copy it to `/root/monitor/traffic_stats.py` and add to root's crontab:
  `* * * * * nice -n 19 /usr/bin/python3 /root/monitor/traffic_stats.py >> /root/monitor/traffic.log 2>&1`
- **First run, once, before the crontab line:** `traffic_stats.py --backfill <older logs, oldest
  first>` (`.gz` too) counts the days already logged.
- **State:** `/root/monitor/traffic.state` (how far the log was read, and today's and
  yesterday's totals). Without it the next run counts the current log again from its start and
  replaces those days' totals with what that log holds.
