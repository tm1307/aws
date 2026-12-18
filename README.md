# FogLine (Fog Mode) — Probabilistic Winter Rail Connection Guard on AWS

> **Deciding *when* to alert on a 2-leg winter train connection when live train updates go stale in fog, platform transfers vary by mobility, and independent math verification is built in.**

### Try It Live (AWS `ap-southeast-2` HTTPS)
- **Live App:** https://j8p6j3nqod.execute-api.ap-southeast-2.amazonaws.com/dev/ *(click **Try Demo Trip** or **+ Plan My Trip**)*

<img src="docs/live-demo-qr.svg" alt="Scan to open live FogLine demo" width="160" />

---

## 01 · The Problem & 1-Line Alert Rule

In winter fog, train GPS pings stall for 20–60 minutes while passengers cross multi-track overbridges with luggage or family.

- **One-line Alert Decision Rule:** With user regret ratio $R = \text{cost(missed connection)} / \text{cost(false alarm)}$ (default $3.5:1$), alerting becomes optimal once $P(\text{miss}) > \frac{1}{1+R} \approx 22\%$ — tunable directly from **"Fewer alerts ↔ Warn earlier"** in the UI, refined by particle-filter tracking, EVSI wait gating, cooldowns, and hysteresis.
- **Explicit Data-Staleness Rule:** When `ping_age_min` climbs during a GPS blackout, uncertainty widens proportionally to $\sqrt{\text{ping\_age\_min}}$ under fog diffusion, surfaces a live **staleness badge** (*"Last update X min ago"*), and computes **Decide within X min** so travelers don't wait past their recovery cutoff.
- **Head-to-Head Synthetic Fog-Day Replay (`scripts/fog_day_backtest.py`):** 60 two-leg trips (`seed=2026`, labeled synthetic North-India winter fog cohort — 20 missed, 40 caught):

| Metric | Naive Rule (`delay >= buffer`) | FogLine (`P(miss) > 1/(1+R)`) |
| --- | --- | --- |
| Missed connections warned in time (`>= 10m` lead) | `3 / 20 (15%)` | **`19 / 20 (95%)`** |
| False alarms (alerted on safe trip) | `0 / 40` | `3 / 40` |
| Average warning lead time | `18.8 min` | **`51.1 min (+32.3 min earlier)`** |

- **1-Tap Outcome Calibration (`POST /api/trips/{trip_id}/feedback`):** Travelers tap **"Yes, caught it"** or **"No, missed it"** after arrival; outcomes persist to DynamoDB and plot Predicted vs. Observed catch rates.
- **AWS Open-Source Guardrails & Advisory:** **AWS Cedar** (`backend/policies/alert_guardrails.cedar`) decides whether an alert is permitted to fire; **Strands** `@tool` agents format the plain-language English + Hindi (`hi-IN`) advisory.
- **Honest Data Sources & Generalization:** Combines **live Open-Meteo weather visibility** with a **pluggable train-feed adapter** (*fog in North India, snow in Europe, any two-leg rail trip — simulated here; GTFS-realtime in production*). `GET /api/verify` mathematically verifies Simpson quadrature vs. 25,000-sample Monte Carlo on the same calibrated assumptions.

---

## 02 · Scalable Serverless Architecture on AWS (`ap-southeast-2`)

```
[S3 / CloudFront PWA Frontend] (offline localStorage cache + hi-IN speech + WhatsApp share)
        │  HTTPS (rate-throttled HTTP API)
        ▼
[API Gateway HTTP API] ──► [TripApiFunction (Lambda, Python 3.12, Reserved Concurrency)]
                                    ├──► [DynamoDB: TripsTable + StatusNextCheckIndex GSI]
                                    └──► [DynamoDB: HistoryTable (7d TTL)]

[EventBridge Schedule (5m)]
        │
        ▼
[DispatcherFunction] ──(GSI query, grouped by train_date_key)──► [SQS: TripDispatchQueue (+DLQ)]
                                                                          │
                                                                          ▼
[AlertsTable (DynamoDB Stream INSERT)] ◄──(OCC + Cedar Guardrails)── [TelemetryTickFunction]
        │
        ▼
[AlertNotifierFunction] ──► [Amazon SNS Topic (Email/Mobile) + Optional Telegram Bot]
```

### Why It Scales & Stays Cheap
- **Keyed by Train + Date (`train_date_key`), Not Per User:** Many travelers ride the same foggy Leg 1 train; the Dispatcher queries `StatusNextCheckIndex` (`status = ACTIVE` and `next_check_epoch <= now`) instead of scanning DynamoDB, batches trips by `train_date_key` onto SQS, and fans out across workers.
- **Estimated Run Cost (`ap-southeast-2` / `ap-south-1` Free Tier):** **~₹18 (~\$0.22) per 1,000 active trips/month** on AWS on-demand pricing (12,000/day 5-min checks -> ~0.36M DynamoDB GSI reads + ~50K Lambda invocations + SQS/SNS), comfortably within AWS Free Tier credits.
- **Production Portability:** Fully parameterized CloudFormation/SAM template (`template.yaml`) — deployable in Mumbai (`ap-south-1`) for Indian routes and ready for Amazon Cognito JWT authorizers on `FogHttpApi`.

---

## 03 · Traveler-First UI & Engineering Highlights

- **Traveler View (Default 1-Screen):** Plain-language status headline, **Decide within X min**, horizontal **Journey Timeline SVG** (arrival uncertainty band + walking walk + Leg 2 cutoff), high-contrast sunlight-safe cards, English + **Hindi (`hi-IN`) voice brief**, **WhatsApp copy card**, and **3-step Trip Wizard** (`+ Try Demo Trip`).
- **Demo & How It Works Drawer:** Fault injection (GPS blackout, sudden delay, fog escalation, Leg 2 cancellation, Open-Meteo fetch), historical-style 5-step fog-day replay, Best/Fastest/Safest recovery options, AWS event telemetry, and live independent **Math Audit Proof**.
- **Optional Bedrock Advisory:** Core alert text is 100% deterministic (`strands_briefing.py`); Bedrock stays strictly optional so no alert ever depends on an LLM.

---

## 04 · Quick Start, Audit & Deployment

```bash
# 1. Start local $0 server (zero external dependencies)
python3 backend/local_server.py

# 2. Run unit & handler tests
npm run test:backend

# 3. Run independent 32-case math red-team audit & benchmark
python3 scripts/red_team_audit.py

# 4. Run live HTTP E2E verification
npm run test:e2e

# 5. Build static PWA frontend to dist/
npm run build
```

Deploy via `aws cloudformation package` + `aws cloudformation deploy` (or AWS SAM CLI) into `ap-southeast-2` (`my-project` profile).

---

## 05 · AI Tools & Credits

- **AI Coding Tools Used:** Google Antigravity, Kiro CLI, AWS Agent Toolkit.
- **License:** [MIT License](LICENSE)
