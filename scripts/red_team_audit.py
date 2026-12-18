"""Independent red-team audit script verifying mathematical quadrature, state invariants, failure modes, and UI consistency."""

from __future__ import annotations

import json
import math
import random
import statistics
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.core.probability_engine import (
    compute_delay_distribution,
    compute_transfer_distribution,
    evaluate_connection,
)
from backend.core.rail_catalog import CORRIDOR_PRESETS
from backend.core.store import LocalStore
from backend.handlers.trip_api import lambda_handler as trip_api


def independent_shifted_lognormal_mc(
    layover: float,
    rep_delay: float,
    ping_age: float,
    vis: float,
    platform: str,
    mobility: str,
    leg2_status: str = "ON_TIME",
    leg2_delay: float = 0.0,
    samples: int = 50000,
    seed: int = 42,
) -> float:
    """Independent Monte Carlo simulator (no shared quadrature code)."""
    if leg2_status == "CANCELLED":
        return 0.0
    eff_layover = max(0.0, layover) + (max(0.0, leg2_delay) if leg2_status == "DELAYED" else 0.0)
    dp = compute_delay_distribution(rep_delay, ping_age, vis)
    tp = compute_transfer_distribution(platform, mobility, vis)
    if eff_layover <= dp["d_min"]:
        return 0.0

    rng = random.Random(seed)
    d_min = dp["d_min"]
    mu_d, sig_d = dp["mu_d"], dp["sigma_d"]
    mu_t, sig_t = tp["mu_t"], tp["sigma_t"]
    rho = float(tp.get("congestion_rho", 0.0))
    perp = math.sqrt(max(1e-6, 1.0 - rho * rho))
    catches = 0
    for _ in range(samples):
        z1 = rng.gauss(0.0, 1.0)
        z2 = rng.gauss(0.0, 1.0)
        u2 = rho * z1 + perp * z2
        d = d_min + math.exp(mu_d + sig_d * z1)
        tx = math.exp(mu_t + sig_t * u2)
        if d + tx <= eff_layover:
            catches += 1
    return catches / samples


def run_math_and_consistency_audit() -> None:
    print("=== 1. MATHEMATICAL RED-TEAM (32 CASES: QUADRATURE vs 50,000-SAMPLE INDEPENDENT MC) ===")
    cases = [
        ("01_clear_fresh_nominal", 45, 4, 2, 1400, "same_platform", "solo_light"),
        ("02_dense_fog_impossible_transfer", 10, 8, 25, 80, "cross_concourse", "senior_accessible"),
        ("03_stale_fog_small_reported_delay", 30, 4, 45, 60, "adjacent_footbridge", "solo_light"),
        ("04_delhi_kanpur_preset", 42, 20, 38, 80, "multi_track_overbridge", "family_luggage"),
        ("05_ambala_kalka_preset", 28, 14, 16, 320, "adjacent_footbridge", "solo_light"),
        ("06_howrah_accessible_preset", 48, 18, 30, 150, "cross_concourse", "senior_accessible"),
        ("07_zero_layover_boundary", 0, 0, 0, 1000, "same_platform", "solo_light"),
        ("08_zero_delay_zero_ping", 20, 0, 0, 1000, "adjacent_footbridge", "solo_light"),
        ("09_extreme_stale_90m_dense", 60, 15, 90, 40, "multi_track_overbridge", "family_luggage"),
        ("10_exact_cutoff_equality", 25, 18, 0, 1000, "adjacent_footbridge", "solo_light"),
        ("11_huge_delay_impossible", 30, 55, 20, 100, "same_platform", "solo_light"),
        ("12_huge_layover_safe", 120, 20, 40, 80, "cross_concourse", "senior_accessible"),
        ("13_vis_boundary_199", 35, 15, 25, 199, "adjacent_footbridge", "solo_light"),
        ("14_vis_boundary_200", 35, 15, 25, 200, "adjacent_footbridge", "solo_light"),
        ("15_vis_boundary_799", 35, 15, 25, 799, "adjacent_footbridge", "solo_light"),
        ("16_vis_boundary_800", 35, 15, 25, 800, "adjacent_footbridge", "solo_light"),
        ("17_high_delay_fresh_ping", 45, 34, 1, 500, "same_platform", "solo_light"),
        ("18_moderate_fog_family", 40, 16, 22, 350, "multi_track_overbridge", "family_luggage"),
        ("19_dense_fog_senior_short_layover", 22, 5, 30, 60, "cross_concourse", "senior_accessible"),
        ("20_long_layover_extreme_delay", 90, 62, 35, 90, "adjacent_footbridge", "family_luggage"),
        ("21_zero_visibility_clamped", 38, 12, 20, 20, "adjacent_footbridge", "solo_light"),
        ("22_tiny_layover_fresh_on_time", 5, 0, 1, 1200, "same_platform", "solo_light"),
        ("23_tight_layover_senior_clear", 18, 2, 5, 1100, "adjacent_footbridge", "senior_accessible"),
        ("24_moderate_stale_60m", 55, 10, 60, 400, "multi_track_overbridge", "solo_light"),
        ("25_dense_fog_zero_reported_delay", 30, 0, 40, 70, "adjacent_footbridge", "family_luggage"),
        ("26_clear_heavy_delay_exact", 50, 42, 0, 1200, "same_platform", "solo_light"),
        ("27_cross_concourse_clear", 35, 10, 10, 1000, "cross_concourse", "family_luggage"),
        ("28_overbridge_dense_fresh", 32, 12, 2, 90, "multi_track_overbridge", "solo_light"),
        ("29_footbridge_dense_35m", 36, 12, 35, 120, "adjacent_footbridge", "solo_light"),
        ("30_same_platform_dense_50m", 40, 18, 50, 80, "same_platform", "solo_light"),
        ("31_right_tail_recovery_test", 24, 20, 25, 150, "same_platform", "solo_light"),
        ("32_extreme_layover_180m", 180, 75, 60, 50, "cross_concourse", "senior_accessible"),
    ]

    abs_errors = []
    pdf_areas = []
    for name, lay, rep, age, vis, plat, mob in cases:
        prod = evaluate_connection(lay, rep, age, vis, plat, mob)
        ref = independent_shifted_lognormal_mc(lay, rep, age, vis, plat, mob)
        abs_err = abs(prod.catch_probability - ref)
        abs_errors.append(abs_err)
        pts = prod.curve_points
        area = sum(
            0.5 * (pts[i]["density"] + pts[i - 1]["density"]) * (pts[i]["delay_min"] - pts[i - 1]["delay_min"])
            for i in range(1, len(pts))
        )
        pdf_areas.append(area)
        if abs_err > 0.015:
            print(f"  [ERROR] {name}: prod={prod.catch_probability:.4f} vs ref={ref:.4f} (abs_err={abs_err:.4f})")
    print(
        f"  Cases={len(cases)}, max_abs_err={max(abs_errors):.4f}, mean_abs_err={statistics.mean(abs_errors):.4f}, "
        f"min_pdf_area={min(pdf_areas):.3f}, max_pdf_area={max(pdf_areas):.3f}"
    )

    print("\n=== 2. API / FRONTEND-PAYLOAD CONSISTENCY (22 CONFIGURATIONS) ===")
    with tempfile.TemporaryDirectory() as tmp:
        store = LocalStore(data_dir=Path(tmp))
        configs = cases[:20] + [
            ("21_leg2_delayed", 30, 25, 20, 120, "adjacent_footbridge", "solo_light"),
            ("22_leg2_cancelled", 45, 5, 2, 1200, "same_platform", "solo_light"),
        ]
        mismatches = 0
        for idx, (name, lay, rep, age, vis, plat, mob) in enumerate(configs):
            l2_status = "DELAYED" if name == "21_leg2_delayed" else ("CANCELLED" if name == "22_leg2_cancelled" else "ON_TIME")
            l2_delay = 20 if name == "21_leg2_delayed" else 0
            resp = json.loads(
                trip_api(
                    {
                        "rawPath": "/api/trips/evaluate",
                        "requestContext": {"http": {"method": "POST"}},
                        "body": json.dumps({
                            "trip_id": "trip-del-cnb-01",
                            "scheduled_layover_min": lay,
                            "reported_delay_min": rep,
                            "ping_age_min": age,
                            "visibility_m": vis,
                            "platform_change": plat,
                            "mobility_profile": mob,
                            "leg2_status": l2_status,
                            "leg2_delay_min": l2_delay,
                            "reset_alert_state": True,
                        }),
                    },
                    store=store,
                )["body"]
            )
            api_p = resp["trip"]["assessment"]["catch_probability"]
            ref_p = independent_shifted_lognormal_mc(lay, rep, age, vis, plat, mob, l2_status, l2_delay)
            if abs(api_p - ref_p) > 0.015:
                mismatches += 1
                print(f"  [MISMATCH] {name}: api={api_p} vs ref={ref_p}")
        print(f"  Verified {len(configs)} API configs against independent MC: mismatches={mismatches}")

        print("\n=== 3. PERFORMANCE BENCHMARK ===")
        t0 = time.perf_counter()
        for i in range(1000):
            evaluate_connection(
                42, 18 + (i % 25), 25, 120, "multi_track_overbridge", "family_luggage",
                CORRIDOR_PRESETS["delhi_kanpur_fog"]["rescue_services"],
            )
        elapsed_ms = (time.perf_counter() - t0) * 1000
        print(f"  1,000 full evaluations (4x 160-pt Simpson quadratures each): {elapsed_ms:.2f} ms ({elapsed_ms/1000:.4f} ms/eval)")


if __name__ == "__main__":
    run_math_and_consistency_audit()
