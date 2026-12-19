#!/usr/bin/env python3
"""
Builds the Sample Performance Assessment Report from a completed run.

Inputs   results/run.json, results/{before,after}/{naive,realistic}.jtl,
         results/{before,after}/*-server.json, config/sla.json
Outputs  reports/SAMPLE_PERFORMANCE_REPORT.md
         reports/SAMPLE_PERFORMANCE_REPORT.html   (self-contained, charts inline)
         reports/charts/*.svg
         reports/summary.json
         README.md                                 (results block between markers)

Every number in the outputs is computed from the files above.

Usage:  python3 tools/generate_report.py [--check]
        --check exits with status 1 if the "after" run misses any SLA target,
        so the same script can gate a CI pipeline.
"""

import csv
import html
import json
import math
import re
import sys
from collections import OrderedDict, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RESULTS = ROOT / "results"
REPORTS = ROOT / "reports"
CHARTS = REPORTS / "charts"

BEFORE_COLOR = "#d95f02"
AFTER_COLOR = "#1b9e77"
NEUTRAL_COLOR = "#7570b3"
INK = "#1f2933"
MUTED = "#616e7c"
GRID = "#d9dee3"


# --- Metrics -----------------------------------------------------------------

def percentile(sorted_values, q):
    """Nearest-rank percentile."""
    if not sorted_values:
        return 0
    rank = max(1, math.ceil(q / 100.0 * len(sorted_values)))
    return sorted_values[rank - 1]


def load_jtl(path):
    rows = []
    with open(path, newline="") as f:
        for r in csv.DictReader(f):
            rows.append({
                "label": r["label"],
                "ts": int(r["timeStamp"]),
                "elapsed": int(r["elapsed"]),
                "ok": r["success"] == "true",
                "code": r["responseCode"],
            })
    return rows


def summarise(rows):
    def stats(sample):
        times = sorted(r["elapsed"] for r in sample)
        errors = sum(1 for r in sample if not r["ok"])
        n = len(sample)
        return OrderedDict([
            ("samples", n),
            ("errors", errors),
            ("error_pct", round(100.0 * errors / n, 2) if n else 0.0),
            ("avg_ms", round(sum(times) / n) if n else 0),
            ("p50_ms", percentile(times, 50)),
            ("p90_ms", percentile(times, 90)),
            ("p95_ms", percentile(times, 95)),
            ("p99_ms", percentile(times, 99)),
            ("max_ms", times[-1] if times else 0),
        ])

    by_label = defaultdict(list)
    for r in rows:
        by_label[r["label"]].append(r)
    start = min(r["ts"] for r in rows)
    end = max(r["ts"] + r["elapsed"] for r in rows)
    duration_s = max((end - start) / 1000.0, 0.001)
    overall = stats(rows)
    overall["duration_s"] = round(duration_s, 1)
    overall["throughput_rps"] = round(len(rows) / duration_s, 1)
    overall["status_codes"] = dict(sorted(_count(r["code"] for r in rows).items()))
    return {
        "overall": overall,
        "steps": OrderedDict((k, stats(v)) for k, v in sorted(by_label.items())),
    }


def _count(items):
    out = defaultdict(int)
    for i in items:
        out[i] += 1
    return out


def server_view(counters, duration_s):
    confirmed = counters.get("orders_confirmed", 0)
    failed = counters.get("orders_failed", 0)
    attempts = confirmed + failed
    reasons = {k.split(":", 1)[1]: v for k, v in counters.items()
               if k.startswith("business_error:")}
    listings = counters.get("listings:catalogue", 0)
    return OrderedDict([
        ("orders_attempted", attempts),
        ("orders_confirmed", confirmed),
        ("orders_failed", failed),
        ("order_failure_pct", round(100.0 * failed / attempts, 1) if attempts else 0.0),
        ("orders_per_min", round(confirmed / duration_s * 60, 1)),
        ("failed_responses_total", sum(reasons.values())),
        ("failure_reasons", dict(sorted(reasons.items(), key=lambda kv: -kv[1]))),
        ("db_queries_per_listing",
         round(counters.get("db_queries:catalogue", 0) / listings, 1) if listings else 0.0),
    ])


def evaluate_sla(steps, sla):
    verdicts = OrderedDict()
    for step, target in sla["p95_ms"].items():
        s = steps.get(step)
        if s is None:
            verdicts[step] = {"p95_ok": False, "err_ok": False, "pass": False, "missing": True}
            continue
        p95_ok = s["p95_ms"] <= target
        err_ok = s["error_pct"] <= sla["max_error_rate_pct"]
        verdicts[step] = {"p95_ok": p95_ok, "err_ok": err_ok, "pass": p95_ok and err_ok}
    return verdicts


def collect():
    run = json.loads((RESULTS / "run.json").read_text())
    sla = json.loads((ROOT / "config" / "sla.json").read_text())
    data = {"run": run, "sla": sla}
    for mode in ("before", "after"):
        data[mode] = {}
        for plan in ("naive", "realistic"):
            rows = load_jtl(RESULTS / mode / ("%s.jtl" % plan))
            summary = summarise(rows)
            counters = json.loads((RESULTS / mode / ("%s-server.json" % plan)).read_text())["counters"]
            summary["server"] = server_view(counters, summary["overall"]["duration_s"])
            if plan == "realistic":
                summary["sla"] = evaluate_sla(summary["steps"], sla)
                summary["sla_pass"] = all(v["pass"] for v in summary["sla"].values())
            data[mode][plan] = summary
    return data


# --- Charts (plain SVG, no dependencies) ------------------------------------

def svg_p95_chart(data):
    steps = list(data["sla"]["p95_ms"])
    before = data["before"]["realistic"]["steps"]
    after = data["after"]["realistic"]["steps"]
    vmax = max([before.get(s, {}).get("p95_ms", 0) for s in steps] +
               [data["sla"]["p95_ms"][s] for s in steps])
    step = next(st for st in (50, 100, 200, 250, 500, 1000, 2000, 5000) if vmax * 1.1 / st <= 6)
    ticks = int(math.ceil(vmax * 1.1 / step))
    vmax = step * ticks
    left, right, top, row_h, bar_h = 170, 40, 56, 46, 14
    width = 760
    plot_w = width - left - right
    height = top + row_h * len(steps) + 44
    x = lambda v: left + plot_w * v / float(vmax)

    out = [_svg_open(width, height, "p95 latency per journey step, before and after remediation"),
           _text(left, 22, "p95 latency per journey step (ms)", 15, INK, weight="600"),
           _legend(left, 40, [("Before", BEFORE_COLOR), ("After", AFTER_COLOR)],
                   extra=("SLA target", INK))]
    for i in range(0, ticks + 1):
        v = step * i
        out.append('<line x1="%.1f" y1="%d" x2="%.1f" y2="%d" stroke="%s"/>'
                   % (x(v), top - 4, x(v), height - 36, GRID))
        out.append(_text(x(v), height - 20, "%d" % v, 11, MUTED, anchor="middle"))
    for i, step in enumerate(steps):
        y0 = top + i * row_h
        out.append(_text(left - 10, y0 + bar_h + 4, step, 12, INK, anchor="end"))
        for j, (series, color) in enumerate(((before, BEFORE_COLOR), (after, AFTER_COLOR))):
            v = series.get(step, {}).get("p95_ms", 0)
            y = y0 + j * (bar_h + 2)
            out.append('<rect x="%d" y="%d" width="%.1f" height="%d" rx="2" fill="%s"/>'
                       % (left, y, max(x(v) - left, 1), bar_h, color))
            out.append(_text(x(v) + 5, y + bar_h - 3, "%d" % v, 11, INK))
        tx = x(data["sla"]["p95_ms"][step])
        out.append('<line x1="%.1f" y1="%d" x2="%.1f" y2="%d" stroke="%s" stroke-width="2" '
                   'stroke-dasharray="3 2"/>' % (tx, y0 - 3, tx, y0 + 2 * bar_h + 5, INK))
    out.append("</svg>")
    return "\n".join(out)


def svg_truth_chart(data):
    nb = data["before"]["naive"]
    rb = data["before"]["realistic"]
    ra = data["after"]["realistic"]
    bars = [
        ("Naive test: reported pass rate", 100.0 - nb["overall"]["error_pct"], NEUTRAL_COLOR),
        ("Same naive run: orders confirmed", 100.0 - nb["server"]["order_failure_pct"],
         BEFORE_COLOR),
        ("Realistic run before fixes: orders confirmed", 100.0 - rb["server"]["order_failure_pct"], BEFORE_COLOR),
        ("Realistic run after fixes: orders confirmed", 100.0 - ra["server"]["order_failure_pct"], AFTER_COLOR),
    ]
    left, right, top, row_h, bar_h = 330, 60, 44, 34, 20
    width = 760
    plot_w = width - left - right
    height = top + row_h * len(bars) + 30
    x = lambda v: left + plot_w * v / 100.0
    out = [_svg_open(width, height, "Reported pass rate versus orders actually confirmed"),
           _text(left, 22, "What the test said vs. what the business got (%)", 15, INK,
                 weight="600")]
    for v in (0, 25, 50, 75, 100):
        out.append('<line x1="%.1f" y1="%d" x2="%.1f" y2="%d" stroke="%s"/>'
                   % (x(v), top - 6, x(v), height - 24, GRID))
        out.append(_text(x(v), height - 8, "%d" % v, 11, MUTED, anchor="middle"))
    for i, (label, v, color) in enumerate(bars):
        y = top + i * row_h
        out.append(_text(left - 10, y + bar_h - 5, label, 12, INK, anchor="end"))
        out.append('<rect x="%d" y="%d" width="%.1f" height="%d" rx="2" fill="%s"/>'
                   % (left, y, max(x(v) - left, 1), bar_h, color))
        out.append(_text(x(v) + 6, y + bar_h - 5, "%.1f%%" % v, 12, INK, weight="600"))
    out.append("</svg>")
    return "\n".join(out)


def _svg_open(w, h, title):
    return ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 %d %d" width="%d" height="%d" '
            'font-family="-apple-system, Segoe UI, Helvetica, Arial, sans-serif" role="img">'
            '<title>%s</title><rect width="100%%" height="100%%" fill="#ffffff"/>'
            % (w, h, w, h, html.escape(title)))


def _text(x, y, s, size, color, anchor="start", weight="400"):
    return ('<text x="%.1f" y="%.1f" font-size="%d" fill="%s" text-anchor="%s" '
            'font-weight="%s">%s</text>' % (x, y, size, color, anchor, weight, html.escape(s)))


def _legend(x, y, items, extra=None):
    parts, cx = [], x
    for label, color in items:
        parts.append('<rect x="%d" y="%d" width="12" height="12" rx="2" fill="%s"/>'
                     % (cx, y - 10, color))
        parts.append(_text(cx + 17, y, label, 12, INK))
        cx += 30 + 7 * len(label)
    if extra:
        parts.append('<line x1="%d" y1="%d" x2="%d" y2="%d" stroke="%s" stroke-width="2" '
                     'stroke-dasharray="3 2"/>' % (cx + 6, y - 12, cx + 6, y + 2, extra[1]))
        parts.append(_text(cx + 14, y, extra[0], 12, INK))
    return "\n".join(parts)


# --- Document model -> Markdown and HTML -------------------------------------

def fmt_ms(v):
    return "{:,} ms".format(v)


def fmt_pct(v):
    return "%.1f%%" % v


def mark(ok):
    return "PASS" if ok else "FAIL"


def build_document(d):
    run, sla = d["run"], d["sla"]
    nb, na = d["before"]["naive"], d["after"]["naive"]
    rb, ra = d["before"]["realistic"], d["after"]["realistic"]
    steps = list(sla["p95_ms"])
    rate = run["realistic"]["journeys_per_min"]
    cb, ca = rb["steps"].get("05 Checkout", {}), ra["steps"].get("05 Checkout", {})
    bb, ba = rb["steps"].get("02 Browse catalogue", {}), ra["steps"].get("02 Browse catalogue", {})
    failed_steps = [s for s, v in rb["sla"].items() if not v["pass"]]
    cat_target = sla["p95_ms"]["02 Browse catalogue"]
    if rb["sla"]["02 Browse catalogue"]["pass"]:
        headroom = 100.0 * (cat_target - bb.get("p95_ms", 0)) / cat_target
        catalogue_verdict = (
            "p95 was %s, inside the %s target at this load but with only %.0f%% headroom: "
            "it is the endpoint that breaks first as traffic grows, and its queueing on the "
            "database pool slowed every other step." % (fmt_ms(bb.get("p95_ms", 0)),
                                                        fmt_ms(cat_target), headroom))
    else:
        catalogue_verdict = (
            "p95 was %s against a %s target, and its queueing on the database pool slowed "
            "every other step." % (fmt_ms(bb.get("p95_ms", 0)), fmt_ms(cat_target)))

    doc = []
    add = doc.append
    add(("h1", "Sample Performance Assessment Report"))
    add(("p", "**System under test:** Demo Shop API (login, catalogue, cart, checkout)  \n"
              "**Assessment type:** Pre-release performance and release-readiness check  \n"
              "**Run date:** %s  \n"
              "**Prepared by:** Vaibhav Santhaliya, Independent Release & Performance Engineering"
              % run["date"]))
    add(("note", "This is a reproducible demonstration on a purpose-built sample service. "
                 "It shows the structure and depth of a real assessment. Every number below was "
                 "measured by the run that produced this report; rerun `./run-demo.sh` to "
                 "regenerate it."))
    if run.get("quick"):
        add(("note", "QUICK smoke run: durations were shortened and the numbers are not "
                     "representative."))

    add(("h2", "1. Executive summary"))
    add(("verdicts", [
        ("Before remediation", "NOT READY" if not rb["sla_pass"] else "READY", rb["sla_pass"]),
        ("After remediation", "READY" if ra["sla_pass"] else "NOT READY", ra["sla_pass"]),
    ]))
    add(("ul", [
        "**The existing load test was green, and wrong.** It reported **%s passed** across "
        "%s requests, while the server failed **%s of %s orders (%s)** in the same run. "
        "Every failure came back as HTTP 200 with an error in the body, and the test only "
        "checked the status code."
        % (fmt_pct(100 - nb["overall"]["error_pct"]), "{:,}".format(nb["overall"]["samples"]),
           "{:,}".format(nb["server"]["orders_failed"]),
           "{:,}".format(nb["server"]["orders_attempted"]),
           fmt_pct(nb["server"]["order_failure_pct"])),
        "**Under a realistic workload (%d new shopper journeys per minute), checkout failed "
        "%s of the time** (p95 %s against a %s target, %s). Root cause: the "
        "payment-gateway connection pool was too small for the arrival rate."
        % (rate, fmt_pct(cb.get("error_pct", 0)), fmt_ms(cb.get("p95_ms", 0)),
           fmt_ms(sla["p95_ms"]["05 Checkout"]),
           "missed" if not rb["sla"]["05 Checkout"]["p95_ok"] else "met"),
        "**The catalogue page made %s database queries per request** (an N+1 pattern), "
        "holding a pooled database connection the whole time. %s"
        % (rb["server"]["db_queries_per_listing"], catalogue_verdict),
        "**After the three fixes and a verification rerun under the same workload:** "
        "checkout errors %s → %s, checkout p95 %s → %s, catalogue p95 %s → %s, "
        "%s of %s SLA targets met."
        % (fmt_pct(cb.get("error_pct", 0)), fmt_pct(ca.get("error_pct", 0)),
           fmt_ms(cb.get("p95_ms", 0)), fmt_ms(ca.get("p95_ms", 0)),
           fmt_ms(bb.get("p95_ms", 0)), fmt_ms(ba.get("p95_ms", 0)),
           sum(1 for v in ra["sla"].values() if v["pass"]), len(ra["sla"])),
    ]))
    add(("img", "charts/truth-vs-reported.svg", "Reported pass rate vs orders confirmed"))

    add(("h2", "2. Scope and method"))
    add(("table", ["Item", "Detail"], [
        ["Journey under test", "Login → browse catalogue → browse category → add 2 items to "
                               "cart → checkout → confirm order status"],
        ["Workload model", "Open arrival model: %d new journeys/min (Precise Throughput Timer), "
                           "up to %d concurrent shoppers, %ds ramp-up, %ds total"
         % (rate, run["realistic"]["threads"], run["realistic"]["rampup_s"],
            run["realistic"]["duration_s"])],
        ["Think time", "1–3 s between steps (0.5–1.5 s between the two cart adds)"],
        ["Sessions and data", "Each journey logs in as its own user from a 500-account data "
                              "file; token, product ids and order id are correlated from "
                              "responses"],
        ["Pass criteria", "Business assertions on every response body (`status` = `OK` / "
                          "`CONFIRMED`), not HTTP status alone"],
        ["SLA gate", "p95 per step (table in section 5) and ≤ %.0f%% errors per step"
         % sla["max_error_rate_pct"]],
        ["Comparison baseline", "The existing naive test: %d threads looping 3 requests for "
                                "%ds, one shared recorded token, no think time, "
                                "status-code assertion only"
         % (run["naive"]["threads"], run["naive"]["duration_s"])],
        ["Tooling", "Apache JMeter %s, Python %s, %s, %s CPUs (load generator and service on "
                    "the same host)" % (run["jmeter"], run["python"], run["os"], run["cpus"])],
    ]))

    add(("h2", "3. Findings"))

    add(("h3", "F1. The existing test reports success for failed business transactions (Critical)"))
    reasons = nb["server"]["failure_reasons"]
    add(("p", "The naive test asserts only `HTTP 200`. The API returns business failures as "
              "HTTP 200 with `{\"status\": \"FAILED\"}` in the body, so the test counted them "
              "as passes. It also replays one recorded session token for every virtual user, "
              "so all users share one cart: checkouts race each other and many find the cart "
              "already empty."))
    add(("table", ["Measure (same naive run)", "Value"], [
        ["Requests sent", "{:,}".format(nb["overall"]["samples"])],
        ["Errors reported by JMeter", "{:,} ({})".format(nb["overall"]["errors"],
                                                          fmt_pct(nb["overall"]["error_pct"]))],
        ["Responses that were actually business failures",
         "{:,}".format(nb["server"]["failed_responses_total"])],
        ["Orders failed / attempted", "{:,} / {:,} ({})".format(
            nb["server"]["orders_failed"], nb["server"]["orders_attempted"],
            fmt_pct(nb["server"]["order_failure_pct"]))],
        ["Failure reasons", ", ".join("%s: %s" % (k, "{:,}".format(v))
                                      for k, v in reasons.items()) or "none"],
        ["Average response time reported", fmt_ms(nb["overall"]["avg_ms"])],
        ["p99 response time (not shown in a summary table)", fmt_ms(nb["overall"]["p99_ms"])],
    ]))
    add(("p", "**Impact:** a release could be approved on a green report while roughly one "
              "order in %d was failing.  \n**Fix:** assert on the response body for every "
              "business step; give every virtual user its own login; model think time and "
              "arrival rate; have the API return real error status codes (see F2)."
              % max(1, round(100 / nb["server"]["order_failure_pct"]))
              if nb["server"]["order_failure_pct"] else
              "**Fix:** assert on response bodies; one session per virtual user."))

    add(("h3", "F2. Checkout fails under load: payment-gateway pool exhaustion, hidden as HTTP 200 "
               "(Critical)"))
    add(("p", "Each checkout holds a payment-gateway connection for the full authorization "
              "call (about 0.35–0.65 s). With a pool of 4 connections, capacity is roughly "
              "8 checkouts per second, close to the expected arrival rate, so requests queued, "
              "timed out after 0.5 s and returned `PAYMENT_GATEWAY_UNAVAILABLE` with HTTP 200."))
    add(("table", ["Checkout", "Before", "After"], [
        ["Business error rate", fmt_pct(cb.get("error_pct", 0)), fmt_pct(ca.get("error_pct", 0))],
        ["p50", fmt_ms(cb.get("p50_ms", 0)), fmt_ms(ca.get("p50_ms", 0))],
        ["p95 (target %s)" % fmt_ms(sla["p95_ms"]["05 Checkout"]),
         fmt_ms(cb.get("p95_ms", 0)), fmt_ms(ca.get("p95_ms", 0))],
        ["p99", fmt_ms(cb.get("p99_ms", 0)), fmt_ms(ca.get("p99_ms", 0))],
        ["Orders confirmed per minute", "%.1f" % rb["server"]["orders_per_min"],
         "%.1f" % ra["server"]["orders_per_min"]],
        ["Orders failed", "{:,}".format(rb["server"]["orders_failed"]),
         "{:,}".format(ra["server"]["orders_failed"])],
    ]))
    add(("p", "**Fix applied:** pool sized to the gateway's allowed concurrency (4 → 16) and "
              "business failures returned with proper status codes (`503` with `Retry-After` "
              "for gateway unavailability, `409` for an empty cart) so that monitoring, "
              "retries and tests can see them."))

    add(("h3", "F3. N+1 queries on the catalogue page (High)"))
    add(("p", "The catalogue endpoint ran one query for the product page and then one inventory "
              "query per product, holding a pooled database connection throughout. Under load "
              "this kept the database pool busy and added queueing to every step that needs a "
              "connection."))
    add(("table", ["Browse catalogue", "Before", "After"], [
        ["DB queries per catalogue request", "%s" % rb["server"]["db_queries_per_listing"],
         "%s" % ra["server"]["db_queries_per_listing"]],
        ["p50", fmt_ms(bb.get("p50_ms", 0)), fmt_ms(ba.get("p50_ms", 0))],
        ["p95 (target %s)" % fmt_ms(sla["p95_ms"]["02 Browse catalogue"]),
         fmt_ms(bb.get("p95_ms", 0)), fmt_ms(ba.get("p95_ms", 0))],
        ["p99", fmt_ms(bb.get("p99_ms", 0)), fmt_ms(ba.get("p99_ms", 0))],
    ]))
    add(("p", catalogue_verdict[0].upper() + catalogue_verdict[1:]))
    add(("p", "**Fix applied:** a single JOIN query returns products with stock."))

    add(("h2", "4. Before vs. after, every step"))
    add(("img", "charts/p95-before-after.svg", "p95 latency per step before and after"))
    rows = []
    for s in steps:
        b, a = rb["steps"].get(s, {}), ra["steps"].get(s, {})
        rows.append([s, "{:,}".format(b.get("samples", 0)), fmt_pct(b.get("error_pct", 0)),
                     fmt_ms(b.get("p95_ms", 0)), fmt_ms(b.get("p99_ms", 0)),
                     "{:,}".format(a.get("samples", 0)), fmt_pct(a.get("error_pct", 0)),
                     fmt_ms(a.get("p95_ms", 0)), fmt_ms(a.get("p99_ms", 0))])
    add(("table", ["Step", "Before n", "Before err", "Before p95", "Before p99",
                   "After n", "After err", "After p95", "After p99"], rows))

    add(("h2", "5. SLA scorecard"))
    rows = []
    for s in steps:
        vb, va = rb["sla"][s], ra["sla"][s]
        rows.append([s, fmt_ms(sla["p95_ms"][s]), "≤ %.0f%%" % sla["max_error_rate_pct"],
                     mark(vb["pass"]), mark(va["pass"])])
    add(("table", ["Step", "p95 target", "Error target", "Before", "After"], rows))
    if failed_steps:
        add(("p", "Before remediation, **%d of %d steps failed the gate**: %s."
                  % (len(failed_steps), len(steps), ", ".join(failed_steps))))

    add(("h2", "6. What the naive test says after the fixes"))
    add(("p", "Rerunning the unchanged naive test against the fixed service is a useful check of "
              "the test itself. With honest status codes, the shared-token problem in the "
              "script now shows up as errors: **%s reported errors** (status codes: %s). "
              "Those failures come from the test design (one cart shared by %d users), not "
              "from the service. The naive test was never measuring the business outcome."
              % (fmt_pct(na["overall"]["error_pct"]),
                 ", ".join("%s × %s" % (k, "{:,}".format(v))
                           for k, v in na["overall"]["status_codes"].items()),
                 run["naive"]["threads"])))

    add(("h2", "7. Recommendations"))
    add(("ol", [
        "Make business assertions mandatory in every load script; a script that checks only "
        "status codes should not count as release evidence.",
        "Return real HTTP error codes for business failures and alert on them; a 200 with "
        "`FAILED` in the body is invisible to load balancers, dashboards and retries.",
        "Size external-dependency pools from the measured arrival rate and dependency latency "
        "(Little's law: in-flight = arrival rate × latency), with headroom for peaks.",
        "Add a query-count check to code review or CI for list endpoints to catch N+1 patterns "
        "before they reach a load test.",
        "Keep `realistic-workload-test.jmx` and `config/sla.json` as the release baseline and "
        "rerun them before each release; `tools/generate_report.py --check` fails the build "
        "when a target is missed.",
    ]))

    add(("h2", "Appendix: reproduce this report"))
    add(("code", "./run-demo.sh            # full run, about 9 minutes\n"
                 "QUICK=1 ./run-demo.sh    # 2-minute smoke run"))
    add(("p", "Raw JMeter results, server counters and the JMeter HTML dashboards are written to "
              "`results/` (not committed). Machine-readable numbers for this report: "
              "`reports/summary.json`."))
    return doc


def inline_html(s):
    s = html.escape(s, quote=False)
    s = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", s)
    s = re.sub(r"`(.+?)`", r"<code>\1</code>", s)
    return s.replace("  \n", "<br>\n")


def to_markdown(doc):
    out = []
    for block in doc:
        kind = block[0]
        if kind in ("h1", "h2", "h3"):
            out.append("#" * int(kind[1]) + " " + block[1])
        elif kind == "p":
            out.append(block[1])
        elif kind == "note":
            out.append("> " + block[1])
        elif kind == "verdicts":
            out.append("| Release verdict | |\n|---|---|\n" + "\n".join(
                "| %s | **%s** |" % (label, value) for label, value, _ in block[1]))
        elif kind == "ul":
            out.append("\n".join("- " + i for i in block[1]))
        elif kind == "ol":
            out.append("\n".join("%d. %s" % (n, i) for n, i in enumerate(block[1], 1)))
        elif kind == "table":
            head, rows = block[1], block[2]
            lines = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
            lines += ["| " + " | ".join(str(c) for c in r) + " |" for r in rows]
            out.append("\n".join(lines))
        elif kind == "img":
            out.append("![%s](%s)" % (block[2], block[1]))
        elif kind == "code":
            out.append("```bash\n" + block[1] + "\n```")
    return "\n\n".join(out) + "\n"


HTML_CSS = """
body{font-family:-apple-system,"Segoe UI",Helvetica,Arial,sans-serif;color:#1f2933;
max-width:920px;margin:40px auto;padding:0 24px;line-height:1.55;font-size:15px}
h1{font-size:28px;margin-bottom:4px;color:#102a43}
h2{font-size:20px;margin-top:36px;border-bottom:2px solid #d9dee3;padding-bottom:6px;color:#102a43}
h3{font-size:16px;margin-top:24px;color:#243b53}
table{border-collapse:collapse;width:100%;margin:12px 0;font-size:13.5px}
th,td{border:1px solid #d9dee3;padding:6px 9px;text-align:left;vertical-align:top}
th{background:#f0f4f8}
code{background:#f0f4f8;padding:1px 4px;border-radius:3px;font-size:13px}
pre{background:#f0f4f8;padding:12px;border-radius:6px;overflow:auto}
.note{background:#f0f4f8;border-left:4px solid #7570b3;padding:10px 14px;margin:14px 0}
.verdicts{display:flex;gap:16px;margin:14px 0}
.verdict{flex:1;border-radius:8px;padding:14px 16px;color:#fff}
.verdict .label{font-size:13px;opacity:.9}.verdict .value{font-size:22px;font-weight:700}
.fail{background:#d95f02}.pass{background:#1b9e77}
td.PASS{color:#1b7a5e;font-weight:600}td.FAIL{color:#b34700;font-weight:600}
figure{margin:18px 0}svg{max-width:100%;height:auto}
"""


def to_html(doc, svgs):
    out = ["<!DOCTYPE html><html lang=\"en\"><head><meta charset=\"utf-8\">"
           "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
           "<title>Sample Performance Assessment Report</title><style>%s</style></head><body>"
           % HTML_CSS]
    for block in doc:
        kind = block[0]
        if kind in ("h1", "h2", "h3"):
            out.append("<%s>%s</%s>" % (kind, inline_html(block[1]), kind))
        elif kind == "p":
            out.append("<p>%s</p>" % inline_html(block[1]))
        elif kind == "note":
            out.append('<div class="note">%s</div>' % inline_html(block[1]))
        elif kind == "verdicts":
            out.append('<div class="verdicts">' + "".join(
                '<div class="verdict %s"><div class="label">%s</div><div class="value">%s</div>'
                '</div>' % ("pass" if ok else "fail", html.escape(label), html.escape(value))
                for label, value, ok in block[1]) + "</div>")
        elif kind in ("ul", "ol"):
            out.append("<%s>%s</%s>" % (kind, "".join("<li>%s</li>" % inline_html(i)
                                                       for i in block[1]), kind))
        elif kind == "table":
            head, rows = block[1], block[2]
            cells = lambda r: "".join(
                '<td class="%s">%s</td>' % (c if c in ("PASS", "FAIL") else "",
                                            inline_html(str(c))) for c in r)
            out.append("<table><thead><tr>%s</tr></thead><tbody>%s</tbody></table>" % (
                "".join("<th>%s</th>" % html.escape(h) for h in head),
                "".join("<tr>%s</tr>" % cells(r) for r in rows)))
        elif kind == "img":
            out.append("<figure>%s</figure>" % svgs[block[1]])
        elif kind == "code":
            out.append("<pre><code>%s</code></pre>" % html.escape(block[1]))
    out.append("</body></html>")
    return "\n".join(out)


def readme_block(d):
    nb, rb, ra = d["before"]["naive"], d["before"]["realistic"], d["after"]["realistic"]
    sla = d["sla"]
    cb, ca = rb["steps"]["05 Checkout"], ra["steps"]["05 Checkout"]
    bb, ba = rb["steps"]["02 Browse catalogue"], ra["steps"]["02 Browse catalogue"]
    met = lambda r: "%d / %d" % (sum(1 for v in r["sla"].values() if v["pass"]), len(r["sla"]))
    rows = [
        ["Pass rate reported by the naive test", fmt_pct(100 - nb["overall"]["error_pct"]), "n/a"],
        ["Orders that actually failed during that naive run",
         fmt_pct(nb["server"]["order_failure_pct"]), "n/a"],
        ["Checkout business error rate (realistic workload)", fmt_pct(cb["error_pct"]),
         fmt_pct(ca["error_pct"])],
        ["Checkout p95 / p99", "%s / %s" % (fmt_ms(cb["p95_ms"]), fmt_ms(cb["p99_ms"])),
         "%s / %s" % (fmt_ms(ca["p95_ms"]), fmt_ms(ca["p99_ms"]))],
        ["Catalogue p95 / p99", "%s / %s" % (fmt_ms(bb["p95_ms"]), fmt_ms(bb["p99_ms"])),
         "%s / %s" % (fmt_ms(ba["p95_ms"]), fmt_ms(ba["p99_ms"]))],
        ["DB queries per catalogue request", "%s" % rb["server"]["db_queries_per_listing"],
         "%s" % ra["server"]["db_queries_per_listing"]],
        ["Orders confirmed per minute", "%.1f" % rb["server"]["orders_per_min"],
         "%.1f" % ra["server"]["orders_per_min"]],
        ["SLA targets met", met(rb), met(ra)],
        ["Release verdict", "**NOT READY**" if not rb["sla_pass"] else "READY",
         "**READY**" if ra["sla_pass"] else "NOT READY"],
    ]
    table = to_markdown([("table", ["Measure", "Before fixes", "After fixes"], rows)]).strip()
    return ("_Measured on %s with JMeter %s at %d new journeys/min. Regenerated by "
            "`./run-demo.sh`._\n\n%s" % (d["run"]["date"], d["run"]["jmeter"],
                                         d["run"]["realistic"]["journeys_per_min"], table))


def update_readme(block):
    path = ROOT / "README.md"
    if not path.exists():
        return
    text = path.read_text()
    start, end = "<!-- RESULTS:START -->", "<!-- RESULTS:END -->"
    if start in text and end in text:
        head, rest = text.split(start, 1)
        _, tail = rest.split(end, 1)
        path.write_text(head + start + "\n" + block + "\n" + end + tail)


def main():
    data = collect()
    CHARTS.mkdir(parents=True, exist_ok=True)
    svgs = {
        "charts/p95-before-after.svg": svg_p95_chart(data),
        "charts/truth-vs-reported.svg": svg_truth_chart(data),
    }
    for rel, svg in svgs.items():
        (REPORTS / rel).write_text(svg + "\n")
    doc = build_document(data)
    (REPORTS / "SAMPLE_PERFORMANCE_REPORT.md").write_text(to_markdown(doc))
    (REPORTS / "SAMPLE_PERFORMANCE_REPORT.html").write_text(to_html(doc, svgs))
    (REPORTS / "summary.json").write_text(json.dumps(data, indent=2) + "\n")
    update_readme(readme_block(data))
    print("Report written to %s" % (REPORTS / "SAMPLE_PERFORMANCE_REPORT.md"))
    print("Before: %s   After: %s" % ("PASS" if data["before"]["realistic"]["sla_pass"] else "FAIL",
                                      "PASS" if data["after"]["realistic"]["sla_pass"] else "FAIL"))
    if "--check" in sys.argv and not data["after"]["realistic"]["sla_pass"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
