#!/bin/bash
# Server watchdog, run every minute by cron on the production VPS (see tools/monitor/README.md).
#
# Checks the API, the workbench, the website, the database, Qdrant, the embedder, disk and
# memory, whether the API is slow, whether people can sign in with an emailed code, and whether
# the chatbot answers, and whether the talk with the stores (Plus) works. A check
# that fails 3 runs in a row (3 minutes; the speed check 5) sends a push alert through ntfy,
# then a reminder every hour while it stays down, and a "back" message when it recovers.
# The API and the workbench are restarted when they stop answering (at most once per 15 min);
# a database outage is only reported -- restarting the API would not fix it.
#
# The ntfy topic lives in /root/monitor/topic (root-only), never in this repository.

set -u
DIR=${MONITOR_DIR:-/root/monitor}
STATE=$DIR/state
TOPIC=$(cat "$DIR/topic" 2>/dev/null)
mkdir -p "$STATE"

API_APP=jxrrpybwb0mijjrq8qd1j7fs
WORKBENCH_APP=llcjpdqrnpmidnlwkxbvkimq
FAILS_BEFORE_ALERT=3
SLOW_SECONDS=2     # the API counts as slow when its typical (median) answer takes longer
SLOW_MINUTES=5     # ... for this many minutes in a row
SIGNIN_PEOPLE=8    # sign-in counts as broken when none of the last 8 people used their code
CHAT_QUESTIONS=5   # the chatbot counts as broken when the last 5 questions all failed
REMIND_EVERY=3600
RESTART_GAP=900

notify() {  # title, message, priority
  [ -n "$TOPIC" ] || return 0
  curl -s -m 15 -H "Title: $1" -H "Priority: ${3:-default}" -H "Tags: rotating_light" \
       -d "$2" "https://ntfy.sh/$TOPIC" > /dev/null || true
}

# record(name, ok, detail [, fails before alert [, word]]): count failures, alert at the
# threshold, remind hourly, report recovery
record() {
  local name=$1 ok=$2 detail=$3 limit=${4:-$FAILS_BEFORE_ALERT} word=${5:-DOWN} f="$STATE/$1" now count last
  now=$(date +%s)
  if [ "$ok" = 1 ]; then
    if [ -f "$f" ]; then
      read -r count last < "$f"
      [ "$count" -ge "$limit" ] && notify "Thaqalayn: $name is back" "$name works normally again." low
      rm -f "$f"
    fi
    return 0
  fi
  count=0; last=0
  [ -f "$f" ] && read -r count last < "$f"
  count=$((count + 1))
  if [ "$count" -eq "$limit" ] || { [ "$count" -gt "$limit" ] && [ $((now - last)) -ge $REMIND_EVERY ]; }; then
    notify "Thaqalayn: $name is $word" "$detail (for $count min)" high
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

# the API's speed: 5 real requests (random pages, works, contents, catalogue lists from
# sample_paths.txt) through the proxy on this server; slow when their median is over 2 s.
# Only judged while the API is up, so an outage does not also report "slow".
if [ -s "$DIR/sample_paths.txt" ] && [ ! -f "$STATE/api" ]; then
  med=$(shuf -n 5 "$DIR/sample_paths.txt" | while read -r _ path; do
          curl -s -o /dev/null -m 30 -w '%{time_total}\n' \
               --resolve api.thaqalaynlibrary.com:443:127.0.0.1 "https://api.thaqalaynlibrary.com$path" \
            || true
        done | sort -n | sed -n 3p)
  if awk -v t="${med:-30}" -v max=$SLOW_SECONDS 'BEGIN { exit !(t <= max) }'; then
    record api-speed 1 ""
  else
    record api-speed 0 "the API is slow: a typical request takes ${med:-30} s" $SLOW_MINUTES SLOW
  fi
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

# sign-in: codes are requested but nobody manages to use one (the emails do not arrive: a
# provider can accept an email and drop it, as Brevo does past its daily credits). Judged on the
# last SIGNIN_PEOPLE people who asked, leaving out the last 5 minutes; about 3 in 4 normally
# use their code. Not judged when the database does not answer or too few people asked.
signin=$(timeout 20 docker exec huf6d33j3nrd4wr9mx5wn4bv psql -U thaqalayn -d thaqalayn -AtF' ' -c "
  SELECT count(*), count(*) FILTER (WHERE used) FROM (
    SELECT bool_or(used_at IS NOT NULL) AS used FROM email_codes
    WHERE created_at BETWEEN now() - interval '1 day' AND now() - interval '5 minutes'
    GROUP BY email ORDER BY max(created_at) DESC LIMIT $SIGNIN_PEOPLE) p" 2>/dev/null)
if [ -n "$signin" ]; then
  read -r asked entered <<< "$signin"
  if [ "$asked" -ge "$SIGNIN_PEOPLE" ] && [ "$entered" -eq 0 ]; then
    record sign-in 0 "the last $asked people who asked for a sign-in code could not use it: check the email providers (Cloudflare, Brevo) and their daily limits" 3 BROKEN
  else
    record sign-in 1 ""
  fi
fi

# the chatbot: the last CHAT_QUESTIONS questions of the past 2 hours all failed (Gemini's quota
# or credit is used up, Gemini is overloaded, or our search is down). Alerts at once: five
# failures in a row are proof enough. With too few questions to judge, the last state stays.
chat=$(timeout 20 docker exec huf6d33j3nrd4wr9mx5wn4bv psql -U thaqalayn -d thaqalayn -AtF' ' -c "
  SELECT count(*), count(*) FILTER (WHERE status IN ('rate_limited', 'error')),
         coalesce((array_agg(substring(error from '(?:gemini|embedder|qdrant) [0-9]+')
                             ORDER BY id DESC))[1], 'unknown error')
  FROM (SELECT id, status, error FROM chat_requests
        WHERE created_at > now() - interval '2 hours'
        ORDER BY id DESC LIMIT $CHAT_QUESTIONS) q" 2>/dev/null)
if [ -n "$chat" ]; then
  read -r asked failed why <<< "$chat"
  case $why in
    "gemini 429") why="Gemini's quota is used up (gemini 429)" ;;
    "gemini 402") why="the Gemini credit is used up: add credit in AI Studio (gemini 402)" ;;
    "gemini 503"|"gemini 0") why="Gemini is overloaded or too slow ($why)" ;;
  esac
  if [ "$failed" -lt "$asked" ]; then
    record chatbot 1 ""
  elif [ "$asked" -ge "$CHAT_QUESTIONS" ]; then
    record chatbot 0 "the last $asked questions got no answer: $why" 1 BROKEN
  fi
fi

# our own daily limit for everyone (CHAT_GLOBAL_DAILY_LIMIT, 450 unless set in Coolify; 0 = none).
# Past it questions are refused before they are logged, so the check above cannot see it. The day
# starts at midnight Pacific time, as in app/services/chat_limits.py.
c=$(container_of $API_APP)
if [ -n "$c" ]; then
  max=$(docker exec "$c" printenv CHAT_GLOBAL_DAILY_LIMIT 2>/dev/null)
  max=${max:-450}
  today=$(timeout 20 docker exec huf6d33j3nrd4wr9mx5wn4bv psql -U thaqalayn -d thaqalayn -At -c "
    SELECT count(*) FROM chat_requests WHERE created_at >=
      date_trunc('day', now() AT TIME ZONE 'America/Los_Angeles') AT TIME ZONE 'America/Los_Angeles'" 2>/dev/null)
  if [ -n "$today" ]; then
    if [ "$max" -gt 0 ] && [ "$today" -ge "$max" ]; then
      record chatbot-limit 0 "all $max questions of the day are used; new ones are refused until midnight Pacific time" 1 REACHED
    else
      record chatbot-limit 1 ""
    fi
  fi
fi

# Plus bought in the stores: the API counts failures in a row of its talk with Apple and Google
# (app/services/store/health.py). Alerts at 3: notifications refused or never received, or the
# stores' own servers or our keys not working. An old failure (3 hours; notifications 26) is let go,
# as with few buyers nothing may come to clear it. No table yet, or nothing sold: nothing to judge.
# The same table tells when Apple refuses the key of the iPhone notifications (app/services/
# push_service.py): one message, no reminders, as nobody gets a notification until it is put right.
while read -r name failures why; do
  [ -n "$name" ] || continue
  if [ "$name" = apns-notifications ]; then
    [ "$failures" -ge 3 ] && ok=0 || ok=1
    REMIND_EVERY=999999999 record iphone-notifications "$ok" "$why. Check APNS_KEY and APNS_KEY_ID in Coolify" 1 FAILING
  elif [ "$failures" -ge 3 ]; then
    record "store-$name" 0 "$failures failures in a row, the last: $why" 1 FAILING
  else
    record "store-$name" 1 "" 1
  fi
done <<< "$(timeout 20 docker exec huf6d33j3nrd4wr9mx5wn4bv psql -U thaqalayn -d thaqalayn -AtF' ' -c "
  SELECT name, CASE WHEN last_error_at > now() - CASE WHEN name LIKE '%-notifications'
                    THEN interval '26 hours' ELSE interval '3 hours' END THEN failures ELSE 0 END,
         coalesce(last_error, '-') FROM store_health WHERE name NOT LIKE 'refused-%'" 2>/dev/null)"

# Purchases refused because the store does not know them or they are for another app id: perhaps a
# wrong setting of ours, with a buyer left without Plus. One message for the new ones (the API
# writes each user and reason once), at most every 6 hours.
now=$(($(date +%s) - 60))  # one being written now is for the next run
since=$(cat "$DIR/store-refused.last" 2>/dev/null || echo 0)
if [ $((now - since)) -ge 21600 ]; then
  refused=$(timeout 20 docker exec huf6d33j3nrd4wr9mx5wn4bv psql -U thaqalayn -d thaqalayn -AtF' ' -c "
    SELECT count(*), string_agg(DISTINCT last_error, ', ') FROM store_health
    WHERE name LIKE 'refused-%' AND last_error_at > to_timestamp($since)
      AND last_error_at <= to_timestamp($now) HAVING count(*) > 0" 2>/dev/null)
  if [ -n "$refused" ]; then
    read -r count why <<< "$refused"
    notify "Thaqalayn: purchase refused" "$count new: $why. Check APPLE_BUNDLE_ID and GOOGLE_PLAY_PACKAGE in Coolify; a buyer may be without Plus." high
    echo "$now" > "$DIR/store-refused.last"
  fi
fi

# disk and memory
used=$(df --output=pcent / | tail -1 | tr -dc 0-9)
[ "$used" -lt 90 ] && record disk 1 "" || record disk 0 "the disk is ${used}% full"
avail=$(awk '/MemAvailable/ {print int($2/1024)}' /proc/meminfo)
[ "$avail" -ge 400 ] && record memory 1 "" || record memory 0 "only ${avail} MB of memory left"
