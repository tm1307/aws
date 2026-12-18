"""Honest synthetic winter fog-day backtest: Naive delay > buffer rule vs. FogLine."""

from __future__ import annotations

import random
from typing import Any, Dict, List

from backend.core.probability_engine import evaluate_connection, smooth_fog_intensity


def run_fog_day_backtest(num_trips: int = 60, seed: int = 2026) -> Dict[str, Any]:
    """
    Replay a transparent synthetic winter fog-day cohort (60 two-leg trips, 5-min ticks
    from t=-90 min to t=0 Leg 2 cutoff) through both:
      1. Naive rule: alerts only when reported_delay_min >= scheduled_layover_min.
      2. FogLine: evaluates Shifted-LogNormal survival + fog staleness + platform transfer.

    Returns exact counts of missed connections warned >=10 min before cutoff,
    false alarms on trips that caught Leg 2, and average warning lead time.
    """
    rng = random.Random(seed)

    naive_warned_in_time = 0
    tuned_warned_in_time = 0
    fogline_warned_in_time = 0
    missed_total = 0

    naive_false_alarms = 0
    tuned_false_alarms = 0
    fogline_false_alarms = 0
    caught_total = 0

    naive_leads: List[float] = []
    tuned_leads: List[float] = []
    fogline_leads: List[float] = []

    platform_choices = ["same_platform", "adjacent_footbridge", "multi_track_overbridge", "cross_concourse"]
    mobility_choices = ["solo_light", "family_luggage", "senior_accessible"]

    for _ in range(num_trips):
        layover = rng.uniform(30.0, 78.0)
        visibility_m = rng.choice([70.0, 100.0, 150.0, 240.0, 420.0, 900.0])
        platform_change = rng.choice(platform_choices)
        mobility = rng.choice(mobility_choices)

        # True ground-truth transfer duration & final arrival delay (synthetic physical draw)
        fog = smooth_fog_intensity(visibility_m)
        base_walk = {"same_platform": 3.0, "adjacent_footbridge": 9.0, "multi_track_overbridge": 13.0, "cross_concourse": 16.0}[platform_change]
        mob_mult = {"solo_light": 1.0, "family_luggage": 1.45, "senior_accessible": 1.9}[mobility]
        true_walk = base_walk * mob_mult * (1.0 + 0.12 * fog) * rng.lognormvariate(0.0, 0.16)

        initial_delay = rng.uniform(2.0, 20.0)
        fog_drift_total = (5.0 + 24.0 * fog) * rng.lognormvariate(0.0, 0.35)
        true_final_delay = initial_delay + fog_drift_total
        actually_missed = (true_final_delay + true_walk) > layover

        if actually_missed:
            missed_total += 1
        else:
            caught_total += 1

        # Simulate telemetry ticks every 5 min from t=-90m to cutoff (t=0m)
        reported_delay = initial_delay
        last_ping_t = -90.0
        naive_alert_lead: float | None = None
        tuned_alert_lead: float | None = None
        fogline_alert_lead: float | None = None

        # Patchier GPS in denser fog (probability of getting a telemetry update on a tick)
        ping_prob = max(0.18, 0.80 - 0.55 * fog)

        for t_min in range(-85, 1, 5):
            frac = (t_min + 90.0) / 90.0
            if rng.random() < ping_prob:
                reported_delay = initial_delay + fog_drift_total * (frac ** 1.1) + rng.gauss(0.0, 1.5)
                reported_delay = max(0.0, reported_delay)
                last_ping_t = float(t_min)
            ping_age = float(t_min) - last_ping_t
            lead_before_cutoff = abs(float(t_min))

            if naive_alert_lead is None and reported_delay >= layover:
                naive_alert_lead = lead_before_cutoff

            if tuned_alert_lead is None and reported_delay >= max(0.0, layover - 15.0):
                tuned_alert_lead = lead_before_cutoff

            if fogline_alert_lead is None:
                res = evaluate_connection(
                    scheduled_layover_min=layover,
                    reported_delay_min=reported_delay,
                    ping_age_min=ping_age,
                    visibility_m=visibility_m,
                    platform_change=platform_change,
                    mobility_profile=mobility,
                )
                if res.should_send_alert:
                    fogline_alert_lead = lead_before_cutoff

        if actually_missed:
            if naive_alert_lead is not None and naive_alert_lead >= 10.0:
                naive_warned_in_time += 1
            if naive_alert_lead is not None:
                naive_leads.append(naive_alert_lead)

            if tuned_alert_lead is not None and tuned_alert_lead >= 10.0:
                tuned_warned_in_time += 1
            if tuned_alert_lead is not None:
                tuned_leads.append(tuned_alert_lead)

            if fogline_alert_lead is not None and fogline_alert_lead >= 10.0:
                fogline_warned_in_time += 1
            if fogline_alert_lead is not None:
                fogline_leads.append(fogline_alert_lead)
        else:
            if naive_alert_lead is not None:
                naive_false_alarms += 1
            if tuned_alert_lead is not None:
                tuned_false_alarms += 1
            if fogline_alert_lead is not None:
                fogline_false_alarms += 1

    naive_avg_lead = round(sum(naive_leads) / len(naive_leads), 1) if naive_leads else 0.0
    tuned_avg_lead = round(sum(tuned_leads) / len(tuned_leads), 1) if tuned_leads else 0.0
    fogline_avg_lead = round(sum(fogline_leads) / len(fogline_leads), 1) if fogline_leads else 0.0

    return {
        "dataset_label": f"Synthetic fog-day cohort (seed={seed}, {num_trips} trips, not real railway data)",
        "total_trips": num_trips,
        "missed_connections": missed_total,
        "caught_connections": caught_total,
        "naive": {
            "rule": "Alert when reported_delay >= buffer",
            "warned_in_time": naive_warned_in_time,
            "warned_in_time_pct": round(100.0 * naive_warned_in_time / max(1, missed_total)),
            "false_alarms": naive_false_alarms,
            "avg_lead_min": naive_avg_lead,
        },
        "tuned_heuristic": {
            "rule": "Alert when reported_delay >= buffer - 15m",
            "warned_in_time": tuned_warned_in_time,
            "warned_in_time_pct": round(100.0 * tuned_warned_in_time / max(1, missed_total)),
            "false_alarms": tuned_false_alarms,
            "avg_lead_min": tuned_avg_lead,
        },
        "fogline": {
            "rule": "Alert when P(miss) > 1/(1+R) accounting for staleness & transfer",
            "warned_in_time": fogline_warned_in_time,
            "warned_in_time_pct": round(100.0 * fogline_warned_in_time / max(1, missed_total)),
            "false_alarms": fogline_false_alarms,
            "avg_lead_min": fogline_avg_lead,
        },
        "lead_time_gain_min": round(fogline_avg_lead - naive_avg_lead, 1),
        "lead_time_gain_vs_tuned_min": round(fogline_avg_lead - tuned_avg_lead, 1),
    }


DEFAULT_CALIBRATION_BASELINE: List[Dict[str, Any]] = [
    {"predicted_pct": 22, "caught": False, "source": "synthetic_baseline"},
    {"predicted_pct": 25, "caught": False, "source": "synthetic_baseline"},
    {"predicted_pct": 28, "caught": True, "source": "synthetic_baseline"},
    {"predicted_pct": 48, "caught": True, "source": "synthetic_baseline"},
    {"predicted_pct": 52, "caught": False, "source": "synthetic_baseline"},
    {"predicted_pct": 55, "caught": True, "source": "synthetic_baseline"},
    {"predicted_pct": 68, "caught": True, "source": "synthetic_baseline"},
    {"predicted_pct": 72, "caught": True, "source": "synthetic_baseline"},
    {"predicted_pct": 74, "caught": False, "source": "synthetic_baseline"},
    {"predicted_pct": 71, "caught": True, "source": "synthetic_baseline"},
    {"predicted_pct": 88, "caught": True, "source": "synthetic_baseline"},
    {"predicted_pct": 92, "caught": True, "source": "synthetic_baseline"},
]


def summarize_calibration(records: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Bin feedback outcomes into 4 readable probability bands for the calibration plot."""
    all_rows = list(DEFAULT_CALIBRATION_BASELINE) + list(records)
    bins = [
        {"label": "0-39%", "lo": 0, "hi": 39, "items": []},
        {"label": "40-59%", "lo": 40, "hi": 59, "items": []},
        {"label": "60-79%", "lo": 60, "hi": 79, "items": []},
        {"label": "80-100%", "lo": 80, "hi": 100, "items": []},
    ]
    for row in all_rows:
        p = int(round(float(row.get("predicted_pct", 50))))
        for b in bins:
            if b["lo"] <= p <= b["hi"]:
                b["items"].append(row)
                break

    summary_bins = []
    for b in bins:
        n = len(b["items"])
        pred_avg = round(sum(float(x["predicted_pct"]) for x in b["items"]) / n) if n else (b["lo"] + b["hi"]) // 2
        obs_pct = round(100.0 * sum(1 for x in b["items"] if x.get("caught")) / n) if n else 0
        summary_bins.append(
            {
                "label": b["label"],
                "count": n,
                "predicted_avg_pct": pred_avg,
                "observed_caught_pct": obs_pct,
            }
        )

    return {
        "total_outcomes": len(all_rows),
        "live_user_taps": len(records),
        "baseline_samples": len(DEFAULT_CALIBRATION_BASELINE),
        "bins": summary_bins,
    }
