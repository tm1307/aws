# FogLine (Fog Mode) — Probabilistic Winter Rail Connection Guard on AWS

> **In winter fog, train GPS pings freeze for 20–60 minutes while platform transfers vary by walking speed and luggage. FogLine decides when to alert before a missed connection becomes unavoidable.**

![FogLine Traveler View](docs/fogline-ui.png)

### Try It Live (Zero Setup)
- **Live HTTPS App (`ap-southeast-2`):** https://j8p6j3nqod.execute-api.ap-southeast-2.amazonaws.com/dev/ *(click **Demo Trip** or **+ New Trip**)*

<img src="docs/live-demo-qr.svg" alt="Scan to open live FogLine demo" width="150" />

---

## 01 · Why Standard Trackers Fail & Backtest Results

Standard apps compare `reported_delay >= buffer` (or a static offset), which stays silent during stale GPS blackouts until it is already too late.

- **1-Line Alert Rule:** With regret ratio $R = \text{cost(miss)} / \text{cost(false alarm)}$ (default $3.5:1$), alerting becomes optimal once $P(\text{miss}) > \frac{1}{1+R} \approx 22\%$ — controlled by the UI **"Fewer <-> Earlier"** slider and gated by particle-filter tracking, EVSI wait value, and 15-min cooldowns.
- **Explicit Data-Staleness Rule:** As `ping_age_min` climbs, arrival uncertainty widens proportionally to $\sqrt{\text{ping\_age\_min}}$ under fog diffusion, surfaces `Updated Xm ago (Stale)`, and computes `Decide within Xm`.
- **60-Trip Synthetic Fog-Day Backtest (`scripts/fog_day_backtest.py`, `seed=2026` — 20 missed / 40 caught):**

| Metric | Naive (`delay >= buffer`) | Tuned Heuristic (`delay >= buffer - 15m`) | FogLine (`P(miss) > 1/(1+R)`) |
| --- | --- | --- | --- |
| Missed connections warned in time (`>= 10m` lead) | `3 / 20 (15%)` | `12 / 20 (60%)` | **`19 / 20 (95%)`** |
| False alarms (alerted when actually caught) | `0 / 40` | `5 / 40` | **`3 / 40`** |
| Average warning lead time | `18.8 min` | `32.3 min` | **`51.1 min (+18.8m vs tuned)`** |

- **1-Tap Outcome Calibration (`POST /api/trips/{trip_id}/feedback`):** Travelers tap **Yes, caught it** / **No, missed it** after arrival; outcomes persist to DynamoDB and plot Predicted vs. Observed catch rates.

---

## 02 · AWS Cloud Services & AWS Open-Source Stack

### AWS Services Used (`ap-southeast-2`)
- **Amazon API Gateway (HTTP API):** Rate-throttled HTTPS endpoint (`ThrottlingBurstLimit: 50`, `ThrottlingRateLimit: 25`) serving REST endpoints + PWA frontend.
- **AWS Lambda (Python 3.12):** 4 single-purpose handlers (`TripApiFunction`, `DispatcherFunction`, `TelemetryTickFunction`, `AlertNotifierFunction`).
- **Amazon EventBridge (`rate(5 minutes)`):** Periodic schedule triggering the GSI dispatcher without table scans.
- **Amazon SQS + Dead-Letter Queue (`TripDispatchQueue`, `TickDeadLetterQueue`):** Buffers train-batched evaluations with redrive safety.
- **Amazon DynamoDB:** `TripsTable` (with `StatusNextCheckIndex` GSI + optimistic concurrency `version`), `TelemetryHistoryTable` (history + calibration feedback, 7-day TTL), and `AlertsTable` (DynamoDB Stream `NEW_IMAGE` + 7-day TTL).
- **Amazon SNS:** Confirmed email dispatch triggered by DynamoDB Streams (`AlertsTable` -> `AlertNotifierFunction`), paired with optional Telegram Bot push.

### AWS Open-Source Tools Used
- **AWS Cedar (`backend/policies/alert_guardrails.cedar`):** Policy engine deciding whether an alert is permitted to fire (`forbid-alert-during-cooldown`, `forbid-watch-false-panic`, `permit-urgent-switch-low-catch`).
- **Strands Agents (`backend/core/strands_briefing.py`):** `@tool` pipeline synthesizing English + Hindi (`hi-IN`) voice and WhatsApp advisories (deterministic core; Bedrock stays optional).

### Scalability & Cost Estimate
- **Per-Train Fan-Out (`train_date_key`):** Travelers sharing the same foggy train share one dispatcher batch (`StatusNextCheckIndex` GSI query -> SQS -> Worker), avoiding full table scans and duplicate particle filtering.
- **Estimated Run Cost:** **~₹18 (~\$0.22) per 1,000 active trips/month** on AWS on-demand pricing (within AWS Free Tier).
- **Global Generalization:** Works for fog in North India, snow in Europe, or any 2-leg rail connection; CloudFormation `template.yaml` is parameterized for deployment in `ap-south-1` (Mumbai) or any AWS Region.

```
[Traveler PWA] ──HTTPS──► [API Gateway] ──► [TripApiFunction] ──► [DynamoDB Trips + GSI + History]
[EventBridge 5m] ──► [DispatcherFunction] ──(train_date_key)──► [SQS (+DLQ)] ──► [TelemetryTickFunction]
[AlertsTable Stream] ──► [AlertNotifierFunction (Cedar gate)] ──► [Amazon SNS + Telegram]
```

---

## 03 · Honest Assumptions & Limitations
- **Synthetic Backtest Cohort:** The 60-trip replay (`seed=2026`) is a **synthetic winter fog-day cohort**, not empirical IRCTC/NTES historical data. `GET /api/verify` mathematically verifies our 160-point Simpson quadrature against 25,000 Monte Carlo draws of those calibrated assumptions (`max_abs_err = 0.0029`).
- **Pluggable Train-Feed Adapter:** Real public live visibility comes from **Open-Meteo**; live Indian Railways position APIs are not scraped (`rail_catalog.py` simulates corridor blocks here and swaps cleanly for **GTFS-realtime** or crowdsourced telemetry in production).
- **Public Alert Spam Guard:** Public requests to the live demo evaluate math, Cedar policies, and log alerts in-app without triggering external SNS/Telegram pushes unless authorized via `X-Demo-Key`.

---

## 04 · Quick Start & Testing

```bash
python3 backend/local_server.py       # Local $0 dev mode
npm run test:backend                  # 19 unit & integration tests
python3 scripts/fog_day_backtest.py   # Naive vs. Tuned vs. FogLine benchmark
python3 scripts/red_team_audit.py     # 32-case math verification + benchmark
npm run test:e2e                      # Live HTTP E2E verification
```

---

## 05 · AI Tools & Credits
- **AI Coding Tools Used:** Google Antigravity, Kiro CLI, AWS Agent Toolkit.
- **License:** [MIT License](LICENSE)
