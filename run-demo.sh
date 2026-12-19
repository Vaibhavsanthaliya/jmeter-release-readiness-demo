#!/usr/bin/env bash
#
# Runs the whole assessment end to end:
#
#   1. start the Demo Shop API with its defects ("before")
#   2. run the naive test, then the realistic test (fresh server for each)
#   3. restart the API with the fixes applied ("after") and run both again
#   4. build reports/SAMPLE_PERFORMANCE_REPORT.md (+ .html, charts, summary.json)
#
# Requirements: Python 3.8+, Apache JMeter 5.6+ on PATH (or JMETER=/path/to/jmeter).
#
# Optional overrides (environment variables):
#   PORT=<free port>  NAIVE_THREADS=25  NAIVE_DURATION=60
#   THREADS=200  RAMPUP=30  DURATION=180  JOURNEYS_PER_MIN=540
#   QUICK=1    short smoke run (about 2 minutes, numbers not representative)

set -euo pipefail
cd "$(dirname "$0")"

JMETER="${JMETER:-jmeter}"
PYTHON="${PYTHON:-python3}"
PORT="${PORT:-$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')}"
NAIVE_THREADS="${NAIVE_THREADS:-25}"
NAIVE_DURATION="${NAIVE_DURATION:-60}"
THREADS="${THREADS:-200}"
RAMPUP="${RAMPUP:-30}"
DURATION="${DURATION:-180}"
JOURNEYS_PER_MIN="${JOURNEYS_PER_MIN:-540}"
if [[ "${QUICK:-0}" == "1" ]]; then
  NAIVE_DURATION=15; DURATION=40; RAMPUP=10
fi

command -v "$JMETER" >/dev/null || { echo "JMeter not found. Install it or set JMETER=/path/to/jmeter." >&2; exit 1; }
command -v "$PYTHON" >/dev/null || { echo "Python 3 not found." >&2; exit 1; }

RESULTS="results"
rm -rf "$RESULTS"
mkdir -p "$RESULTS"
SERVER_PID=""

api() {  # api METHOD PATH [JSON_BODY] -> response body on stdout
  "$PYTHON" - "$PORT" "$@" <<'PY'
import json, sys, urllib.request
port, method, path = sys.argv[1], sys.argv[2], sys.argv[3]
data = sys.argv[4].encode() if len(sys.argv) > 4 else None
req = urllib.request.Request("http://127.0.0.1:%s%s" % (port, path), data=data, method=method,
                             headers={"Content-Type": "application/json"})
print(urllib.request.urlopen(req, timeout=5).read().decode())
PY
}

start_server() {
  "$PYTHON" app/shop_api.py --mode "$1" --port "$PORT" > "$RESULTS/server-$1.log" 2>&1 &
  SERVER_PID=$!
  for _ in $(seq 1 50); do
    api GET /health >/dev/null 2>&1 && return 0
    sleep 0.2
  done
  echo "API did not start; see $RESULTS/server-$1.log" >&2
  exit 1
}

stop_server() {
  if [[ -n "$SERVER_PID" ]]; then
    kill "$SERVER_PID" 2>/dev/null || true
    wait "$SERVER_PID" 2>/dev/null || true
    SERVER_PID=""
  fi
}
trap stop_server EXIT

run_naive() {
  local mode=$1 out="$RESULTS/$1"
  start_server "$mode"
  # The naive script replays one recorded session token for every virtual user.
  local token
  token=$(api POST /api/login '{"username": "user001", "password": "demo-pass"}' \
          | "$PYTHON" -c 'import json,sys; print(json.load(sys.stdin)["token"])')
  api POST /admin/stats >/dev/null
  echo "==> [$mode] naive load test (${NAIVE_THREADS} threads, ${NAIVE_DURATION}s)"
  "$JMETER" -n -t jmeter/naive-load-test.jmx \
    -Jport="$PORT" -Jtoken="$token" -Jthreads="$NAIVE_THREADS" -Jduration="$NAIVE_DURATION" \
    -l "$out/naive.jtl" -j "$out/naive-jmeter.log" | grep -E "^summary =" || true
  api GET /admin/stats > "$out/naive-server.json"
  stop_server
}

run_realistic() {
  local mode=$1 out="$RESULTS/$1"
  start_server "$mode"
  api POST /admin/stats >/dev/null
  echo "==> [$mode] realistic workload (${JOURNEYS_PER_MIN} journeys/min, ${DURATION}s)"
  "$JMETER" -n -t jmeter/realistic-workload-test.jmx \
    -Jport="$PORT" -Jthreads="$THREADS" -Jrampup="$RAMPUP" -Jduration="$DURATION" \
    -Jjourneys_per_min="$JOURNEYS_PER_MIN" \
    -l "$out/realistic.jtl" -j "$out/realistic-jmeter.log" \
    -e -o "$out/realistic-dashboard" | grep -E "^summary =" || true
  api GET /admin/stats > "$out/realistic-server.json"
  stop_server
}

for mode in before after; do
  mkdir -p "$RESULTS/$mode"
  run_naive "$mode"
  run_realistic "$mode"
done

"$PYTHON" - "$RESULTS/run.json" "$JMETER" <<PY
import json, os, platform, subprocess, sys, time
ver = subprocess.run([sys.argv[2], "--version"], capture_output=True, text=True).stdout
jmeter_version = next((w for line in ver.splitlines() for w in line.split() if w[:1].isdigit() and w.count(".") == 2), "unknown")
json.dump({
    "date": time.strftime("%Y-%m-%d"),
    "jmeter": jmeter_version,
    "python": platform.python_version(),
    "os": "%s %s" % (platform.system(), platform.machine()),
    "cpus": os.cpu_count(),
    "quick": "${QUICK:-0}" == "1",
    "naive": {"threads": int("$NAIVE_THREADS"), "duration_s": int("$NAIVE_DURATION")},
    "realistic": {"threads": int("$THREADS"), "rampup_s": int("$RAMPUP"),
                  "duration_s": int("$DURATION"), "journeys_per_min": int("$JOURNEYS_PER_MIN")},
}, open(sys.argv[1], "w"), indent=2)
PY

"$PYTHON" tools/generate_report.py
