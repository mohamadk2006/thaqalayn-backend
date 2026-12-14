#!/bin/bash
# Server watchdog, run every minute by cron on the production VPS (see tools/monitor/README.md).
#
# Checks the API, the workbench, the website, the database, Qdrant, the embedder, disk and
# memory. A check that fails 3 runs in a row (3 minutes) sends a push alert through ntfy, then
# a reminder every hour while it stays down, and a "back up" message when it recovers.
# The API and the workbench are restarted when they stop answering (at most once per 15 min);
# a database outage is only reported -- restarting the API would not fix it.
#
# The ntfy topic lives in /root/monitor/topic (root-only), never in this repository.

set -u
DIR=/root/monitor
STATE=$DIR/state
TOPIC=$(cat "$DIR/topic" 2>/dev/null)
mkdir -p "$STATE"

API_APP=jxrrpybwb0mijjrq8qd1j7fs
WORKBENCH_APP=llcjpdqrnpmidnlwkxbvkimq
FAILS_BEFORE_ALERT=3
REMIND_EVERY=3600
RESTART_GAP=900

notify() {  # title, message, priority
  [ -n "$TOPIC" ] || return 0
  curl -s -m 15 -H "Title: $1" -H "Priority: ${3:-default}" -H "Tags: rotating_light" \
       -d "$2" "https://ntfy.sh/$TOPIC" > /dev/null || true
}

# record(name, ok, detail): count failures, alert at the threshold, remind hourly, report recovery
record() {
  local name=$1 ok=$2 detail=$3 f="$STATE/$1" now count last
  now=$(date +%s)
  if [ "$ok" = 1 ]; then
    if [ -f "$f" ]; then
      read -r count last < "$f"
      [ "$count" -ge "$FAILS_BEFORE_ALERT" ] && notify "Thaqalayn: $name is back" "$name works again." low
      rm -f "$f"
    fi
    return 0
  fi
  count=0; last=0
  [ -f "$f" ] && read -r count last < "$f"
  count=$((count + 1))
  if [ "$count" -eq "$FAILS_BEFORE_ALERT" ] || { [ "$count" -gt "$FAILS_BEFORE_ALERT" ] && [ $((now - last)) -ge $REMIND_EVERY ]; }; then
    notify "Thaqalayn: $name is DOWN" "$detail (failing for $count min)" high
    last=$now
  fi
  echo "$count $last" > "$f"
  return 0
}

container_of() {  # the running container of a Coolify app (its name changes on every deploy)
  docker ps --filter "label=coolify.name=$1" --format '{{.Names}}' | head -1
}

ip_of() {
  docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}' "$1" 2>/dev/null | awk '{print $1}'
}

http_code() {  # url [curl options...]
  local url=$1; shift
  curl -s -o /dev/null -m 20 -w '%{http_code}' "$@" "$url" 2>/dev/null || echo 000
}

restart_if_due() {  # container, check name
  local c=$1 f="$STATE/$2.restarted" now
  now=$(date +%s)
  [ -f "$f" ] && [ $((now - $(cat "$f"))) -lt $RESTART_GAP ] && return
  echo "$now" > "$f"
  docker restart "$c" > /dev/null 2>&1
  notify "Thaqalayn: restarted $2" "$2 stopped answering; the watchdog restarted container $c." high
}

# the API: 200 = fine, 503 = running but the database is unreachable
c=$(container_of $API_APP)
if [ -z "$c" ]; then
  record api 0 "the API container is not running"
else
  code=$(http_code "http://$(ip_of "$c"):8000/api/health")
  case $code in
    200) record api 1 "" ;;
    503) record api 0 "the API answers, but cannot reach the database" ;;
    *)   record api 0 "the API does not answer (HTTP $code)"
         n=$(awk '{print $1}' "$STATE/api" 2>/dev/null || echo 0)
         [ "${n:-0}" -ge "$FAILS_BEFORE_ALERT" ] && restart_if_due "$c" api ;;
  esac
fi

# the workbench (convert.*)
c=$(container_of $WORKBENCH_APP)
if [ -z "$c" ]; then
  record workbench 0 "the workbench container is not running"
else
  code=$(http_code "http://$(ip_of "$c"):8000/health")
  if [ "$code" = 200 ]; then record workbench 1 ""; else
    record workbench 0 "the workbench does not answer (HTTP $code)"
    n=$(awk '{print $1}' "$STATE/workbench" 2>/dev/null || echo 0)
    [ "${n:-0}" -ge "$FAILS_BEFORE_ALERT" ] && restart_if_due "$c" workbench
  fi
fi

# the website, through the proxy on this server
code=$(http_code "https://thaqalaynlibrary.com/" --resolve thaqalaynlibrary.com:443:127.0.0.1)
[ "$code" = 200 ] && record website 1 "" || record website 0 "the website answers HTTP $code"

# the database and the chatbot's services
st=$(docker inspect -f '{{.State.Health.Status}}' huf6d33j3nrd4wr9mx5wn4bv 2>/dev/null)
[ "$st" = healthy ] && record database 1 "" || record database 0 "the database container is '${st:-missing}'"
for name in thaqalayn-qdrant thaqalayn-embedder; do
  st=$(docker inspect -f '{{.State.Status}}' "$name" 2>/dev/null)
  [ "$st" = running ] && record "$name" 1 "" || record "$name" 0 "$name is '${st:-missing}'"
done

# disk and memory
used=$(df --output=pcent / | tail -1 | tr -dc 0-9)
[ "$used" -lt 90 ] && record disk 1 "" || record disk 0 "the disk is ${used}% full"
avail=$(awk '/MemAvailable/ {print int($2/1024)}' /proc/meminfo)
[ "$avail" -ge 400 ] && record memory 1 "" || record memory 0 "only ${avail} MB of memory left"
