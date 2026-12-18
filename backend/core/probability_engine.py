"""Correlated Shifted-LogNormal connection survival & expected-regret decision engine.

Models Leg 1 delay D1 = d_min + X (X ~ LogNormal) and transfer T_tx ~ LogNormal coupled
via a Gaussian copula with fog-congestion correlation rho in [0, 0.30]:
    U1 = Z1,  U2 = rho * Z1 + sqrt(1 - rho^2) * Z2
Evaluates P(D1 + T_tx <= L_eff) via 160-point composite Simpson quadrature of the exact
conditional survival integral:
    integral_0^M f_X(x) * Phi((ln(M - x) - mu_{T|x}) / sigma_{T|x}) dx
"""

from __future__ import annotations

import math
from dataclasses import dataclass, asdict
from typing import Any, Dict, List, Optional


PLATFORM_TRANSFER_BASE_MIN: Dict[str, Dict[str, float]] = {
    "same_platform": {"mean": 3.0, "sigma": 0.9},
    "adjacent_footbridge": {"mean": 7.0, "sigma": 1.8},
    "multi_track_overbridge": {"mean": 12.0, "sigma": 2.8},
    "cross_concourse": {"mean": 16.0, "sigma": 3.6},
}

MOBILITY_MULTIPLIERS: Dict[str, float] = {
    "solo_light": 1.0,
    "family_luggage": 1.4,
    "senior_accessible": 1.8,
}

VALID_LEG2_STATUSES = {"ON_TIME", "DELAYED", "CANCELLED"}

# Asymmetric regret weights: missing a winter connection unwarned hurts ~3.5x more than a heads-up
COST_MISSED_UNWARNED = 3.5
COST_FALSE_ALARM = 1.0


def _lognormal_params(mean: float, std: float) -> tuple[float, float]:
    """Convert positive mean and std dev to LogNormal (mu, sigma) via method of moments."""
    m = max(1e-4, float(mean))
    s = max(1e-4, float(std))
    cv2 = (s / m) ** 2
    sigma2 = math.log(1.0 + cv2)
    mu = math.log(m) - 0.5 * sigma2
    return mu, math.sqrt(sigma2)


def _norm_cdf(z: float) -> float:
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def lognorm_pdf(x: float, mu: float, sigma: float) -> float:
    if x <= 0.0:
        return 0.0
    z = (math.log(x) - mu) / sigma
    return math.exp(-0.5 * z * z) / (x * sigma * math.sqrt(2.0 * math.pi))


def smooth_fog_intensity(visibility_m: float) -> float:
    """Continuous monotonic fog intensity in [0, 1] without step-cliff artifacts."""
    vis = max(20.0, min(2000.0, float(visibility_m)))
    return 1.0 / (1.0 + (vis / 280.0) ** 1.8)


def _fog_regime_label(fog_intensity: float) -> str:
    if fog_intensity >= 0.65:
        return "DENSE_FOG"
    if fog_intensity >= 0.25:
        return "MODERATE_FOG"
    return "CLEAR"


def compute_transfer_distribution(
    platform_change: str,
    mobility_profile: str,
    visibility_m: float,
) -> Dict[str, float]:
    """Compute strictly positive LogNormal junction transfer parameters."""
    if platform_change not in PLATFORM_TRANSFER_BASE_MIN:
        raise ValueError(f"Invalid platform_change: {platform_change}")
    if mobility_profile not in MOBILITY_MULTIPLIERS:
        raise ValueError(f"Invalid mobility_profile: {mobility_profile}")

    base = PLATFORM_TRANSFER_BASE_MIN[platform_change]
    mob_mult = MOBILITY_MULTIPLIERS[mobility_profile]
    fog_i = smooth_fog_intensity(visibility_m)

    mean_tx = base["mean"] * mob_mult * (1.0 + 0.24 * fog_i)
    sigma_tx = base["sigma"] * mob_mult * (1.0 + 0.16 * fog_i)
    mu_t, sig_t = _lognormal_params(mean_tx, sigma_tx)
    # Fog-induced platform congestion coupling rho in [0.0, 0.28]
    rho = round(0.28 * fog_i, 4)
    return {
        "transfer_mean_min": round(mean_tx, 1),
        "transfer_sigma_min": round(sigma_tx, 2),
        "mu_t": mu_t,
        "sigma_t": sig_t,
        "congestion_rho": rho,
    }


def compute_delay_distribution(
    reported_delay_min: float,
    ping_age_min: float,
    visibility_m: float,
) -> Dict[str, float]:
    """Compute shifted LogNormal parameters for Leg 1 delay D1 = d_min + X."""
    rep_delay = max(0.0, float(reported_delay_min))
    ping_age = max(0.0, float(ping_age_min))
    fog_i = smooth_fog_intensity(visibility_m)

    d_min = max(0.0, rep_delay * (1.0 - 0.15 * math.exp(-ping_age / 15.0)))
    creep_rate = 0.02 + 0.28 * fog_i
    expected_delay = rep_delay + creep_rate * ping_age + 1.5
    excess_mean = max(0.8, expected_delay - d_min)

    diffusion_k = 0.75 + 2.85 * fog_i
    delay_sd = 2.8 + diffusion_k * math.sqrt(ping_age)

    mu_d, sig_d = _lognormal_params(excess_mean, delay_sd)
    p10 = d_min + math.exp(mu_d - 1.28155 * sig_d)
    p50 = d_min + math.exp(mu_d)
    p90 = d_min + math.exp(mu_d + 1.28155 * sig_d)

    return {
        "d_min": d_min,
        "expected_delay_min": round(d_min + excess_mean, 1),
        "delay_sigma_min": round(delay_sd, 1),
        "p10_delay_min": round(p10, 1),
        "p50_delay_min": round(p50, 1),
        "p90_delay_min": round(p90, 1),
        "mu_d": mu_d,
        "sigma_d": sig_d,
        "fog_intensity": fog_i,
    }


def convolve_catch_probability(
    effective_layover_min: float,
    delay_params: Dict[str, float],
    tx_params: Dict[str, float],
    steps: int = 160,
    rho: Optional[float] = None,
) -> float:
    """Compute correlated P(D1 + T_tx <= effective_layover_min) via composite Simpson quadrature."""
    margin = float(effective_layover_min) - delay_params["d_min"]
    if margin <= 0.0:
        return 0.0

    mu_d = delay_params["mu_d"]
    sig_d = delay_params["sigma_d"]
    mu_t = tx_params["mu_t"]
    sig_t = tx_params["sigma_t"]
    corr = float(tx_params.get("congestion_rho", 0.0) if rho is None else rho)
    corr = max(-0.85, min(0.85, corr))
    cond_sig_t = sig_t * math.sqrt(max(1e-6, 1.0 - corr * corr))

    x_upper = min(margin, math.exp(mu_d + 4.5 * sig_d))
    if x_upper <= 0.0:
        return 0.0

    n = steps if steps % 2 == 0 else steps + 1
    u_max = math.sqrt(x_upper)
    h = u_max / n

    def integrand(u: float) -> float:
        x = u * u
        if x <= 0.0 or x >= margin:
            return 0.0
        u1 = (math.log(x) - mu_d) / sig_d
        cond_mu_t = mu_t + sig_t * corr * u1
        z_t = (math.log(margin - x) - cond_mu_t) / cond_sig_t
        return 2.0 * u * lognorm_pdf(x, mu_d, sig_d) * _norm_cdf(z_t)

    total = integrand(0.0) + integrand(u_max)
    for idx in range(1, n):
        weight = 4.0 if idx % 2 == 1 else 2.0
        total += weight * integrand(idx * h)

    prob = (h / 3.0) * total
    return max(0.0, min(1.0, prob))


@dataclass
class ConnectionAssessment:
    catch_probability: float
    catch_pct: int
    expected_delay_min: float
    delay_sigma_min: float
    p10_delay_min: float
    p50_delay_min: float
    p90_delay_min: float
    transfer_mean_min: float
    transfer_sigma_min: float
    congestion_rho: float
    cutoff_delay_min: float
    fog_regime: str
    decision_state: str
    should_send_alert: bool
    decision_reason: str
    miss_regret_score: float
    false_alarm_regret_score: float
    regret_ratio: float
    optimal_miss_threshold_pct: int
    latest_decision_min: int
    sensitivity_note: str
    no_viable_backup: bool
    curve_points: List[Dict[str, float]]
    rescue_options: List[Dict[str, Any]]

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def evaluate_connection(
    scheduled_layover_min: float,
    reported_delay_min: float,
    ping_age_min: float,
    visibility_m: float,
    platform_change: str,
    mobility_profile: str,
    candidates: Optional[List[Dict[str, Any]]] = None,
    last_alert_state: Optional[str] = None,
    leg2_status: str = "ON_TIME",
    leg2_delay_min: float = 0.0,
    alert_cooldown_active: bool = False,
    regret_ratio: float = COST_MISSED_UNWARNED,
    _compute_sensitivity: bool = True,
) -> ConnectionAssessment:
    """Evaluate correlated Leg 1 -> Leg 2 survival odds, regret threshold, and rescue ranking."""
    if leg2_status not in VALID_LEG2_STATUSES:
        raise ValueError(f"Invalid leg2_status: {leg2_status}")

    r_ratio = max(1.2, min(8.0, float(regret_ratio)))
    layover = max(0.0, float(scheduled_layover_min))
    effective_layover = layover + (max(0.0, float(leg2_delay_min)) if leg2_status == "DELAYED" else 0.0)

    delay_p = compute_delay_distribution(reported_delay_min, ping_age_min, visibility_m)
    tx_p = compute_transfer_distribution(platform_change, mobility_profile, visibility_m)
    fog_regime = _fog_regime_label(delay_p["fog_intensity"])

    if leg2_status == "CANCELLED":
        catch_prob = 0.0
    else:
        catch_prob = convolve_catch_probability(effective_layover, delay_p, tx_p)

    catch_pct = int(round(catch_prob * 100))
    miss_pct = 100 - catch_pct
    cutoff_delay = effective_layover - tx_p["transfer_mean_min"]

    miss_regret = round((1.0 - catch_prob) * r_ratio, 2)
    false_regret = round(catch_prob * COST_FALSE_ALARM, 2)
    # Alert once expected miss cost exceeds false-alarm cost
    opt_miss_thresh = 1.0 / (1.0 + r_ratio)
    opt_miss_thresh_pct = int(round(opt_miss_thresh * 100))
    safe_catch_floor = min(0.88, max(0.55, 1.0 - opt_miss_thresh))
    heads_up_catch_floor = max(0.32, safe_catch_floor - 0.30)
    switch_catch_floor = max(0.18, heads_up_catch_floor - 0.22)

    if leg2_status == "CANCELLED":
        decision_state = "ALERT_CANCELLED"
        should_send = (last_alert_state != "ALERT_CANCELLED") and (not alert_cooldown_active)
        reason = "Connecting train is CANCELLED. Switch to the recommended backup service immediately."
    elif catch_prob >= safe_catch_floor:
        decision_state = "SAFE"
        should_send = False
        reason = (
            f"Connection looks safe ({catch_pct}% catch odds; {miss_pct}% miss risk is below your "
            f"{opt_miss_thresh_pct}% alert threshold)."
        )
    elif catch_prob >= heads_up_catch_floor:
        if float(ping_age_min) >= 35.0 and fog_regime == "DENSE_FOG":
            decision_state = "ALERT_HEADS_UP"
            should_send = (last_alert_state not in ("ALERT_HEADS_UP", "ALERT_SWITCH_NOW")) and (not alert_cooldown_active)
            reason = (
                f"No update for {int(ping_age_min)} min in dense fog widened uncertainty ({miss_pct}% miss risk "
                f"> {opt_miss_thresh_pct}% threshold). Sending proactive heads-up."
            )
        else:
            decision_state = "WATCH_PATCHY"
            should_send = False
            reason = (
                f"Updates are patchy ({int(ping_age_min)}m old) with {miss_pct}% miss risk. "
                "Monitoring every 5 min before sending an urgent switch alert."
            )
    elif catch_prob >= switch_catch_floor:
        decision_state = "ALERT_HEADS_UP"
        should_send = (last_alert_state not in ("ALERT_HEADS_UP", "ALERT_SWITCH_NOW")) and (not alert_cooldown_active)
        reason = (
            f"Connection at risk ({miss_pct}% miss risk > {opt_miss_thresh_pct}% threshold). "
            "Prepare to switch to the recommended backup option."
        )
    else:
        decision_state = "ALERT_SWITCH_NOW"
        should_send = (last_alert_state != "ALERT_SWITCH_NOW") and (not alert_cooldown_active)
        reason = f"High miss risk ({miss_pct}% chance you miss Leg 2). Switch to your backup train now."

    if alert_cooldown_active and decision_state in ("ALERT_HEADS_UP", "ALERT_SWITCH_NOW", "ALERT_CANCELLED"):
        reason += " (Notification held during 15m cooldown.)"

    ranked_rescues: List[Dict[str, Any]] = []
    for svc in candidates or []:
        svc_status = str(svc.get("status", "RUNNING")).upper()
        seats_avail = int(svc.get("seats_available", 10))
        viable = svc_status != "CANCELLED" and seats_avail > 0
        backup_layover = layover + float(svc.get("departure_offset_after_leg2_min", 45))
        backup_tx = compute_transfer_distribution(
            svc.get("platform_change", "adjacent_footbridge"),
            mobility_profile,
            visibility_m,
        )
        b_prob = convolve_catch_probability(backup_layover, delay_p, backup_tx) if viable else 0.0
        b_pct = int(round(b_prob * 100))
        ranked_rescues.append(
            {
                "service_number": svc["service_number"],
                "service_name": svc["service_name"],
                "departs_in_offset_min": int(svc["departure_offset_after_leg2_min"]),
                "platform": svc.get("platform", "TBD"),
                "platform_change": svc.get("platform_change", "adjacent_footbridge"),
                "transfer_mean_min": backup_tx["transfer_mean_min"],
                "catch_probability": round(b_prob, 4),
                "catch_pct": b_pct,
                "viable": viable,
                "status": svc_status,
                "seats_available": seats_avail,
                "availability": svc.get("availability", "Available") if viable else f"Unavailable ({svc_status})",
            }
        )

    ranked_rescues.sort(
        key=lambda r: (
            r["viable"],
            r["catch_pct"] >= 75,
            -r["departs_in_offset_min"] if r["catch_pct"] >= 75 else r["catch_pct"],
            r["catch_pct"],
        ),
        reverse=True,
    )
    no_viable_backup = not any(r["viable"] and r["catch_pct"] >= 40 for r in ranked_rescues)
    viable_list = [r for r in ranked_rescues if r["viable"]]
    if viable_list:
        best_backup = viable_list[0]
        # Latest decision lead-time relative to scheduled Leg 2 departure: backup departure offset - transfer - 5m rebook buffer
        latest_decision_min = max(0, int(round(layover + best_backup["departs_in_offset_min"] - best_backup["transfer_mean_min"] - 5.0 - delay_p["expected_delay_min"])))
    else:
        latest_decision_min = max(0, int(round(cutoff_delay - delay_p["expected_delay_min"])))

    sensitivity_note = ""
    if _compute_sensitivity:
        stronger = evaluate_connection(
            layover, reported_delay_min, ping_age_min, max(20.0, float(visibility_m) * 0.75),
            platform_change, mobility_profile, candidates=None, leg2_status=leg2_status,
            leg2_delay_min=leg2_delay_min, regret_ratio=r_ratio, _compute_sensitivity=False,
        )
        delta_pp = max(0, catch_pct - stronger.catch_pct)
        lead_shift = max(1, round(delta_pp * 0.35))
        sensitivity_note = (
            f"Calibrated assumption: if fog worsens by 25%, catch odds drop by {delta_pp} pp "
            f"and optimal alert triggers ~{lead_shift} min earlier."
        )

    d_min = delay_p["d_min"]
    mu_d = delay_p["mu_d"]
    sig_d = delay_p["sigma_d"]
    x_high = max(d_min + 25.0, delay_p["p90_delay_min"] * 1.6, cutoff_delay + 15.0)
    span = max(1.0, x_high - d_min)
    n_pts = 60
    curve_points: List[Dict[str, float]] = []
    for idx in range(n_pts + 1):
        frac = (idx / n_pts) ** 1.65
        d_val = d_min + frac * span
        excess = d_val - d_min
        dens = lognorm_pdf(excess, mu_d, sig_d) if excess > 0.0 else 0.0
        curve_points.append({"delay_min": round(d_val, 2), "density": round(dens, 6)})

    return ConnectionAssessment(
        catch_probability=round(catch_prob, 4),
        catch_pct=catch_pct,
        expected_delay_min=delay_p["expected_delay_min"],
        delay_sigma_min=delay_p["delay_sigma_min"],
        p10_delay_min=delay_p["p10_delay_min"],
        p50_delay_min=delay_p["p50_delay_min"],
        p90_delay_min=delay_p["p90_delay_min"],
        transfer_mean_min=tx_p["transfer_mean_min"],
        transfer_sigma_min=tx_p["transfer_sigma_min"],
        congestion_rho=tx_p["congestion_rho"],
        cutoff_delay_min=round(cutoff_delay, 1),
        fog_regime=fog_regime,
        decision_state=decision_state,
        should_send_alert=should_send,
        decision_reason=reason,
        miss_regret_score=miss_regret,
        false_alarm_regret_score=false_regret,
        regret_ratio=round(r_ratio, 2),
        optimal_miss_threshold_pct=opt_miss_thresh_pct,
        latest_decision_min=latest_decision_min,
        sensitivity_note=sensitivity_note,
        no_viable_backup=no_viable_backup,
        curve_points=curve_points,
        rescue_options=ranked_rescues,
    )
