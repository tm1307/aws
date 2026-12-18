"""Online Bayesian State-Space Particle Filter for train block-section tracking in winter fog.

Tracks latent particle states (position_km, speed_kmh) across physical rail block sections
subject to visibility-dependent automatic signaling speed caps. Performs O(N) systematic
resampling when Effective Sample Size (ESS) drops and computes Expected Value of Sample
Information (EVSI) to decide whether waiting for the next block ping reduces regret.
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass, asdict
from typing import Any, Dict, List, Optional

from backend.core.network_graph import _empirical_catch_from_samples
from backend.core.probability_engine import (
    COST_FALSE_ALARM,
    COST_MISSED_UNWARNED,
    compute_transfer_distribution,
    smooth_fog_intensity,
)


def fog_speed_cap_kmh(visibility_m: float) -> float:
    """Automatic signaling speed ceiling under winter fog (approx 58 km/h dense -> 130 km/h clear)."""
    fog_i = smooth_fog_intensity(visibility_m)
    return round(58.0 + 72.0 * (1.0 - fog_i), 1)


@dataclass
class FilterDiagnostics:
    particle_count: int
    effective_sample_size: float
    ess_ratio: float
    pos_mean_km: float
    pos_p10_km: float
    pos_p90_km: float
    speed_mean_kmh: float
    fog_speed_cap_kmh: float
    evsi_wait_value: float
    bayes_updates_count: int

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class RailParticleFilter:
    """Sequential Monte Carlo tracker for a single Leg 1 train along a corridor."""

    def __init__(
        self,
        total_km: float,
        scheduled_run_min: float,
        num_particles: int = 600,
        seed: int = 42,
    ):
        self.total_km = float(total_km)
        self.scheduled_run_min = float(scheduled_run_min)
        self.n = num_particles
        self.rng = random.Random(seed)
        self.elapsed_min = 0.0
        self.bayes_updates = 0
        self.ess = float(self.n)

        nominal_speed = (self.total_km / max(1.0, self.scheduled_run_min)) * 60.0
        self.positions: List[float] = [0.0] * self.n
        self.speeds: List[float] = [max(45.0, min(135.0, nominal_speed + self.rng.gauss(0.0, 5.0))) for _ in range(self.n)]
        self.weights: List[float] = [1.0 / self.n] * self.n

    def to_state(self) -> Dict[str, Any]:
        return {
            "total_km": self.total_km,
            "scheduled_run_min": self.scheduled_run_min,
            "n": self.n,
            "elapsed_min": round(self.elapsed_min, 2),
            "bayes_updates": self.bayes_updates,
            "ess": round(self.ess, 2),
            "positions": [round(p, 2) for p in self.positions],
            "speeds": [round(s, 2) for s in self.speeds],
            "weights": [round(w, 7) for w in self.weights],
        }

    @classmethod
    def from_state(cls, data: Dict[str, Any], seed: int = 42) -> "RailParticleFilter":
        obj = cls(
            total_km=float(data["total_km"]),
            scheduled_run_min=float(data["scheduled_run_min"]),
            num_particles=int(data["n"]),
            seed=seed,
        )
        obj.elapsed_min = float(data["elapsed_min"])
        obj.bayes_updates = int(data.get("bayes_updates", 0))
        obj.ess = float(data.get("ess", obj.n))
        obj.positions = [float(p) for p in data["positions"]]
        obj.speeds = [float(s) for s in data["speeds"]]
        w_sum = sum(float(w) for w in data["weights"]) or 1.0
        obj.weights = [float(w) / w_sum for w in data["weights"]]
        return obj

    def step_advance(self, dt_min: float, visibility_m: float) -> None:
        """Propagate particle cloud forward across dt_min under fog speed cap."""
        dt = max(0.0, float(dt_min))
        if dt == 0.0:
            return
        v_cap = fog_speed_cap_kmh(visibility_m)
        fog_i = smooth_fog_intensity(visibility_m)
        speed_noise = 3.5 + 8.5 * fog_i

        for i in range(self.n):
            if self.positions[i] >= self.total_km:
                continue
            target_v = min(130.0, v_cap)
            # Mean-reverting Ornstein-Uhlenbeck velocity step
            new_v = 0.65 * self.speeds[i] + 0.35 * target_v + self.rng.gauss(0.0, speed_noise)
            new_v = max(25.0, min(135.0, new_v))
            self.speeds[i] = new_v
            self.positions[i] = min(self.total_km, self.positions[i] + new_v * (dt / 60.0))

        self.elapsed_min += dt

    def update_observation(self, observed_km: float, sensor_sigma_km: float = 5.0) -> float:
        """Bayesian likelihood update when a block-section ping is observed; resamples if ESS drops."""
        obs = max(0.0, min(self.total_km, float(observed_km)))
        sig2 = max(1.0, float(sensor_sigma_km) ** 2)
        new_weights: List[float] = []
        max_log_w = -1e18

        log_ws: List[float] = []
        for i in range(self.n):
            err = self.positions[i] - obs
            lw = math.log(max(1e-12, self.weights[i])) - 0.5 * (err * err) / sig2
            log_ws.append(lw)
            if lw > max_log_w:
                max_log_w = lw

        for lw in log_ws:
            new_weights.append(math.exp(lw - max_log_w))

        total_w = sum(new_weights)
        if total_w <= 0.0:
            self.weights = [1.0 / self.n] * self.n
        else:
            self.weights = [w / total_w for w in new_weights]

        self.ess = 1.0 / sum(w * w for w in self.weights)
        self.bayes_updates += 1

        if self.ess < 0.55 * self.n:
            self._systematic_resample()
        return round(self.ess, 2)

    def _systematic_resample(self) -> None:
        """O(N) low-variance systematic resampling."""
        cdf: List[float] = []
        acc = 0.0
        for w in self.weights:
            acc += w
            cdf.append(acc)
        cdf[-1] = 1.0

        step = 1.0 / self.n
        u0 = self.rng.uniform(0.0, step)
        new_pos: List[float] = []
        new_spd: List[float] = []
        idx = 0
        for j in range(self.n):
            u = u0 + j * step
            while idx < self.n - 1 and u > cdf[idx]:
                idx += 1
            # Small jitter prevents particle impoverishment
            new_pos.append(max(0.0, min(self.total_km, self.positions[idx] + self.rng.gauss(0.0, 0.8))))
            new_spd.append(max(25.0, min(135.0, self.speeds[idx] + self.rng.gauss(0.0, 1.5))))

        self.positions = new_pos
        self.speeds = new_spd
        self.weights = [1.0 / self.n] * self.n
        self.ess = float(self.n)

    def arrival_delay_samples(self, visibility_m: float) -> List[float]:
        """Compute empirical arrival delay samples (minutes vs scheduled_run_min) across weighted particles."""
        v_cap = fog_speed_cap_kmh(visibility_m)
        samples: List[float] = []
        # Resample proportionally when weights are non-uniform so empirical list is unweighted
        cdf: List[float] = []
        acc = 0.0
        for w in self.weights:
            acc += w
            cdf.append(acc)
        cdf[-1] = 1.0

        for j in range(self.n):
            u = (j + 0.5) / self.n
            idx = 0
            while idx < self.n - 1 and u > cdf[idx]:
                idx += 1
            rem_km = max(0.0, self.total_km - self.positions[idx])
            eff_speed = min(self.speeds[idx], v_cap * 1.08)
            rem_min = (rem_km / max(25.0, eff_speed)) * 60.0 if rem_km > 0.0 else 0.0
            total_arrival = self.elapsed_min + rem_min
            delay = total_arrival - self.scheduled_run_min
            samples.append(round(delay, 2))
        return samples

    def diagnostics(self, visibility_m: float, evsi_wait_value: float = 0.0) -> FilterDiagnostics:
        paired = sorted(zip(self.positions, self.weights), key=lambda x: x[0])
        pos_mean = sum(p * w for p, w in paired)
        spd_mean = sum(s * w for s, w in zip(self.speeds, self.weights))

        def quantile(q: float) -> float:
            acc = 0.0
            for p, w in paired:
                acc += w
                if acc >= q:
                    return p
            return paired[-1][0]

        return FilterDiagnostics(
            particle_count=self.n,
            effective_sample_size=round(self.ess, 1),
            ess_ratio=round(self.ess / self.n, 3),
            pos_mean_km=round(pos_mean, 1),
            pos_p10_km=round(quantile(0.10), 1),
            pos_p90_km=round(quantile(0.90), 1),
            speed_mean_kmh=round(spd_mean, 1),
            fog_speed_cap_kmh=fog_speed_cap_kmh(visibility_m),
            evsi_wait_value=round(evsi_wait_value, 3),
            bayes_updates_count=self.bayes_updates,
        )


def compute_evsi_wait_value(
    arrival_samples: List[float],
    scheduled_layover_min: float,
    platform_change: str,
    mobility_profile: str,
    visibility_m: float,
) -> float:
    """Estimate Expected Value of Sample Information (EVSI) of waiting one 5m tick for next block ping."""
    if not arrival_samples:
        return 0.0
    tx = compute_transfer_distribution(platform_change, mobility_profile, visibility_m)
    p_now = _empirical_catch_from_samples(
        arrival_samples, scheduled_layover_min, tx["transfer_mean_min"], tx["transfer_sigma_min"], visibility_m
    )
    regret_wait_now = min(p_now * COST_FALSE_ALARM, (1.0 - p_now) * COST_MISSED_UNWARNED)

    # Split samples into optimistic half vs pessimistic half to approximate next-tick posterior split
    sorted_s = sorted(arrival_samples)
    mid = len(sorted_s) // 2
    p_opt = _empirical_catch_from_samples(
        sorted_s[:mid], scheduled_layover_min, tx["transfer_mean_min"], tx["transfer_sigma_min"], visibility_m
    )
    p_pess = _empirical_catch_from_samples(
        sorted_s[mid:], scheduled_layover_min, tx["transfer_mean_min"], tx["transfer_sigma_min"], visibility_m
    )
    r_opt = min(p_opt * COST_FALSE_ALARM, (1.0 - p_opt) * COST_MISSED_UNWARNED)
    r_pess = min(p_pess * COST_FALSE_ALARM, (1.0 - p_pess) * COST_MISSED_UNWARNED)
    expected_regret_after_ping = 0.5 * (r_opt + r_pess)
    return max(0.0, round(regret_wait_now - expected_regret_after_ping, 3))
