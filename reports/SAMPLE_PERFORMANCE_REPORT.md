# Sample Performance Assessment Report

**System under test:** Demo Shop API (login, catalogue, cart, checkout)  
**Assessment type:** Pre-release performance and release-readiness check  
**Run date:** 2026-12-19  
**Prepared by:** Vaibhav Santhaliya, Independent Release & Performance Engineering

> This is a reproducible demonstration on a purpose-built sample service. It shows the structure and depth of a real assessment. Every number below was measured by the run that produced this report; rerun `./run-demo.sh` to regenerate it.

## 1. Executive summary

| Release verdict | |
|---|---|
| Before remediation | **NOT READY** |
| After remediation | **READY** |

- **The existing load test was green, and wrong.** It reported **100.0% passed** across 3,462 requests, while the server failed **683 of 1,152 orders (59.3%)** in the same run. Every failure came back as HTTP 200 with an error in the body, and the test only checked the status code.
- **Under a realistic workload (540 new shopper journeys per minute), checkout failed 18.4% of the time** (p95 1,082 ms against a 1,000 ms target, missed). Root cause: the payment-gateway connection pool was too small for the arrival rate.
- **The catalogue page made 31.0 database queries per request** (an N+1 pattern), holding a pooled database connection the whole time. p95 was 281 ms against a 250 ms target, and its queueing on the database pool slowed every other step.
- **After the three fixes and a verification rerun under the same workload:** checkout errors 18.4% → 0.0%, checkout p95 1,082 ms → 662 ms, catalogue p95 281 ms → 10 ms, 6 of 6 SLA targets met.

![Reported pass rate vs orders confirmed](charts/truth-vs-reported.svg)

## 2. Scope and method

| Item | Detail |
|---|---|
| Journey under test | Login → browse catalogue → browse category → add 2 items to cart → checkout → confirm order status |
| Workload model | Open arrival model: 540 new journeys/min (Precise Throughput Timer), up to 200 concurrent shoppers, 30s ramp-up, 180s total |
| Think time | 1–3 s between steps (0.5–1.5 s between the two cart adds) |
| Sessions and data | Each journey logs in as its own user from a 500-account data file; token, product ids and order id are correlated from responses |
| Pass criteria | Business assertions on every response body (`status` = `OK` / `CONFIRMED`), not HTTP status alone |
| SLA gate | p95 per step (table in section 5) and ≤ 1% errors per step |
| Comparison baseline | The existing naive test: 25 threads looping 3 requests for 60s, one shared recorded token, no think time, status-code assertion only |
| Tooling | Apache JMeter 5.6.3, Python 3.9.6, Darwin arm64, 10 CPUs (load generator and service on the same host) |

## 3. Findings

### F1. The existing test reports success for failed business transactions (Critical)

The naive test asserts only `HTTP 200`. The API returns business failures as HTTP 200 with `{"status": "FAILED"}` in the body, so the test counted them as passes. It also replays one recorded session token for every virtual user, so all users share one cart: checkouts race each other and many find the cart already empty.

| Measure (same naive run) | Value |
|---|---|
| Requests sent | 3,462 |
| Errors reported by JMeter | 0 (0.0%) |
| Responses that were actually business failures | 683 |
| Orders failed / attempted | 683 / 1,152 (59.3%) |
| Failure reasons | PAYMENT_GATEWAY_UNAVAILABLE: 634, CART_EMPTY: 49 |
| Average response time reported | 432 ms |
| p99 response time (not shown in a summary table) | 1,524 ms |

**Impact:** a release could be approved on a green report while roughly one order in 2 was failing.  
**Fix:** assert on the response body for every business step; give every virtual user its own login; model think time and arrival rate; have the API return real error status codes (see F2).

### F2. Checkout fails under load: payment-gateway pool exhaustion, hidden as HTTP 200 (Critical)

Each checkout holds a payment-gateway connection for the full authorization call (about 0.35–0.65 s). With a pool of 4 connections, capacity is roughly 8 checkouts per second, close to the expected arrival rate, so requests queued, timed out after 0.5 s and returned `PAYMENT_GATEWAY_UNAVAILABLE` with HTTP 200.

| Checkout | Before | After |
|---|---|---|
| Business error rate | 18.4% | 0.0% |
| p50 | 744 ms | 528 ms |
| p95 (target 1,000 ms) | 1,082 ms | 662 ms |
| p99 | 1,156 ms | 672 ms |
| Orders confirmed per minute | 417.7 | 510.9 |
| Orders failed | 283 | 0 |

**Fix applied:** pool sized to the gateway's allowed concurrency (4 → 16) and business failures returned with proper status codes (`503` with `Retry-After` for gateway unavailability, `409` for an empty cart) so that monitoring, retries and tests can see them.

### F3. N+1 queries on the catalogue page (High)

The catalogue endpoint ran one query for the product page and then one inventory query per product, holding a pooled database connection throughout. Under load this kept the database pool busy and added queueing to every step that needs a connection.

| Browse catalogue | Before | After |
|---|---|---|
| DB queries per catalogue request | 31.0 | 1.0 |
| p50 | 190 ms | 8 ms |
| p95 (target 250 ms) | 281 ms | 10 ms |
| p99 | 343 ms | 13 ms |

P95 was 281 ms against a 250 ms target, and its queueing on the database pool slowed every other step.

**Fix applied:** a single JOIN query returns products with stock.

## 4. Before vs. after, every step

![p95 latency per step before and after](charts/p95-before-after.svg)

| Step | Before n | Before err | Before p95 | Before p99 | After n | After err | After p95 | After p99 |
|---|---|---|---|---|---|---|---|---|
| 01 Login | 1,622 | 0.0% | 100 ms | 194 ms | 1,622 | 0.0% | 11 ms | 13 ms |
| 02 Browse catalogue | 1,601 | 0.0% | 281 ms | 343 ms | 1,605 | 0.0% | 10 ms | 13 ms |
| 03 Browse category | 1,585 | 0.0% | 144 ms | 239 ms | 1,583 | 0.0% | 9 ms | 12 ms |
| 04 Add to cart | 3,124 | 0.0% | 100 ms | 188 ms | 3,117 | 0.0% | 10 ms | 12 ms |
| 05 Checkout | 1,539 | 18.4% | 1,082 ms | 1,156 ms | 1,536 | 0.0% | 662 ms | 672 ms |
| 06 Order status | 1,237 | 0.0% | 105 ms | 188 ms | 1,517 | 0.0% | 10 ms | 12 ms |

## 5. SLA scorecard

| Step | p95 target | Error target | Before | After |
|---|---|---|---|---|
| 01 Login | 300 ms | ≤ 1% | PASS | PASS |
| 02 Browse catalogue | 250 ms | ≤ 1% | FAIL | PASS |
| 03 Browse category | 250 ms | ≤ 1% | PASS | PASS |
| 04 Add to cart | 200 ms | ≤ 1% | PASS | PASS |
| 05 Checkout | 1,000 ms | ≤ 1% | FAIL | PASS |
| 06 Order status | 200 ms | ≤ 1% | PASS | PASS |

Before remediation, **2 of 6 steps failed the gate**: 02 Browse catalogue, 05 Checkout.

## 6. What the naive test says after the fixes

Rerunning the unchanged naive test against the fixed service is a useful check of the test itself. With honest status codes, the shared-token problem in the script now shows up as errors: **2.9% reported errors** (status codes: 200 × 6,078, 409 × 180). Those failures come from the test design (one cart shared by 25 users), not from the service. The naive test was never measuring the business outcome.

## 7. Recommendations

1. Make business assertions mandatory in every load script; a script that checks only status codes should not count as release evidence.
2. Return real HTTP error codes for business failures and alert on them; a 200 with `FAILED` in the body is invisible to load balancers, dashboards and retries.
3. Size external-dependency pools from the measured arrival rate and dependency latency (Little's law: in-flight = arrival rate × latency), with headroom for peaks.
4. Add a query-count check to code review or CI for list endpoints to catch N+1 patterns before they reach a load test.
5. Keep `realistic-workload-test.jmx` and `config/sla.json` as the release baseline and rerun them before each release; `tools/generate_report.py --check` fails the build when a target is missed.

## Appendix: reproduce this report

```bash
./run-demo.sh            # full run, about 9 minutes
QUICK=1 ./run-demo.sh    # 2-minute smoke run
```

Raw JMeter results, server counters and the JMeter HTML dashboards are written to `results/` (not committed). Machine-readable numbers for this report: `reports/summary.json`.
