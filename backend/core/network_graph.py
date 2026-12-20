"""Time-expanded multi-leg rail network graph and Pareto-optimal recovery route solver."""

from __future__ import annotations

import heapq
import math
from dataclasses import dataclass, asdict
from typing import Any, Dict, List, Optional, Tuple

from backend.core.probability_engine import (
    compute_transfer_distribution,
    smooth_fog_intensity,
)


STATIONS: Dict[str, Dict[str, Any]] = {
    "NDLS": {"name": "New Delhi", "lat": 28.6429, "lon": 77.2191, "platforms": 16},
    "GZB": {"name": "Ghaziabad Jn", "lat": 28.6692, "lon": 77.4538, "platforms": 6},
    "ALJN": {"name": "Aligarh Jn", "lat": 27.8974, "lon": 78.0880, "platforms": 7},
    "TDL": {"name": "Tundla Jn", "lat": 27.2167, "lon": 78.2333, "platforms": 7},
    "ETW": {"name": "Etawah Jn", "lat": 26.7855, "lon": 79.0214, "platforms": 5},
    "CNB": {"name": "Kanpur Central", "lat": 26.4499, "lon": 80.3319, "platforms": 10},
    "ON": {"name": "Unnao Jn", "lat": 26.5393, "lon": 80.4878, "platforms": 4},
    "LJN": {"name": "Lucknow Jn", "lat": 26.8318, "lon": 80.9209, "platforms": 6},
    "UMB": {"name": "Ambala Cantt", "lat": 30.3374, "lon": 76.8286, "platforms": 7},
    "CDG": {"name": "Chandigarh Jn", "lat": 30.7016, "lon": 76.8216, "platforms": 6},
    "KLK": {"name": "Kalka", "lat": 30.8380, "lon": 76.9390, "platforms": 4},
    "HWH": {"name": "Howrah Jn", "lat": 22.5839, "lon": 88.3426, "platforms": 23},
    "BWN": {"name": "Barddhaman Jn", "lat": 23.2546, "lon": 87.8686, "platforms": 8},
    "ASN": {"name": "Asansol Jn", "lat": 23.6889, "lon": 86.9791, "platforms": 7},
    "DHN": {"name": "Dhanbad Jn", "lat": 23.7957, "lon": 86.4304, "platforms": 8},
    "KOTA": {"name": "Kota Jn", "lat": 25.2229, "lon": 75.8812, "platforms": 6},
    "MTJ": {"name": "Mathura Jn", "lat": 27.4765, "lon": 77.6744, "platforms": 9},
    "AGC": {"name": "Agra Cantt", "lat": 27.1579, "lon": 77.9896, "platforms": 6},
    "ZRH": {"name": "Zurich HB", "lat": 47.3779, "lon": 8.5402, "platforms": 26},
    "MUC": {"name": "Munich Hbf", "lat": 48.1402, "lon": 11.5583, "platforms": 32},
    "BER": {"name": "Berlin Hbf", "lat": 52.5251, "lon": 13.3694, "platforms": 14},
}


# Scheduled connecting & recovery services across the network.
# Times are relative minutes from Leg 1 scheduled arrival at the primary junction (t=0).
SCHEDULED_SERVICES: List[Dict[str, Any]] = [
    # --- Kanpur (CNB) -> Lucknow (LJN) ---
    {
        "service_number": "12180",
        "service_name": "Agra-Lucknow Intercity",
        "from_station": "CNB",
        "to_station": "LJN",
        "dep_min": 42.0,
        "arr_min": 132.0,
        "platform": "PF 5",
        "platform_change": "multi_track_overbridge",
        "seats_available": 24,
        "status": "RUNNING",
        "mode": "RAIL",
    },
    {
        "service_number": "12420",
        "service_name": "Gomti Express",
        "from_station": "CNB",
        "to_station": "LJN",
        "dep_min": 77.0,
        "arr_min": 162.0,
        "platform": "PF 4",
        "platform_change": "adjacent_footbridge",
        "seats_available": 18,
        "status": "RUNNING",
        "mode": "RAIL",
    },
    {
        "service_number": "64204",
        "service_name": "CNB-ON MEMU Connector",
        "from_station": "CNB",
        "to_station": "ON",
        "dep_min": 62.0,
        "arr_min": 92.0,
        "platform": "PF 2",
        "platform_change": "same_platform",
        "seats_available": 60,
        "status": "RUNNING",
        "mode": "RAIL",
    },
    {
        "service_number": "15008-ON",
        "service_name": "Krishak Express (via Unnao)",
        "from_station": "ON",
        "to_station": "LJN",
        "dep_min": 108.0,
        "arr_min": 168.0,
        "platform": "PF 1",
        "platform_change": "same_platform",
        "seats_available": 35,
        "status": "RUNNING",
        "mode": "RAIL",
    },
    {
        "service_number": "15008",
        "service_name": "Krishak Express (Direct)",
        "from_station": "CNB",
        "to_station": "LJN",
        "dep_min": 117.0,
        "arr_min": 212.0,
        "platform": "PF 2",
        "platform_change": "same_platform",
        "seats_available": 42,
        "status": "RUNNING",
        "mode": "RAIL",
    },
    {
        "service_number": "UPSRTC-AC-09",
        "service_name": "Expressway AC Coach",
        "from_station": "CNB",
        "to_station": "LJN",
        "dep_min": 137.0,
        "arr_min": 245.0,
        "platform": "Gate 2 Bus Bay",
        "platform_change": "cross_concourse",
        "seats_available": 20,
        "status": "RUNNING",
        "mode": "COACH",
    },
    # --- Chandigarh (CDG) -> Kalka (KLK) ---
    {
        "service_number": "52453",
        "service_name": "Himalayan Queen Link",
        "from_station": "CDG",
        "to_station": "KLK",
        "dep_min": 28.0,
        "arr_min": 78.0,
        "platform": "PF 2",
        "platform_change": "adjacent_footbridge",
        "seats_available": 16,
        "status": "RUNNING",
        "mode": "RAIL",
    },
    {
        "service_number": "14795",
        "service_name": "Ekta Express",
        "from_station": "CDG",
        "to_station": "KLK",
        "dep_min": 68.0,
        "arr_min": 114.0,
        "platform": "PF 3",
        "platform_change": "adjacent_footbridge",
        "seats_available": 22,
        "status": "RUNNING",
        "mode": "RAIL",
    },
    {
        "service_number": "HRTC-HIM-4",
        "service_name": "Hill Link Shuttle",
        "from_station": "CDG",
        "to_station": "KLK",
        "dep_min": 93.0,
        "arr_min": 145.0,
        "platform": "Bay 1",
        "platform_change": "cross_concourse",
        "seats_available": 28,
        "status": "RUNNING",
        "mode": "COACH",
    },
    # --- Asansol (ASN) -> Dhanbad (DHN) ---
    {
        "service_number": "13351",
        "service_name": "Dhanbad Alleppey Link",
        "from_station": "ASN",
        "to_station": "DHN",
        "dep_min": 48.0,
        "arr_min": 112.0,
        "platform": "PF 4",
        "platform_change": "cross_concourse",
        "seats_available": 12,
        "status": "RUNNING",
        "mode": "RAIL",
    },
    {
        "service_number": "12311",
        "service_name": "Netaji Express (PF 1 Accessible)",
        "from_station": "ASN",
        "to_station": "DHN",
        "dep_min": 98.0,
        "arr_min": 156.0,
        "platform": "PF 1",
        "platform_change": "same_platform",
        "seats_available": 30,
        "status": "RUNNING",
        "mode": "RAIL",
    },
    {
        "service_number": "13009",
        "service_name": "Doon Express",
        "from_station": "ASN",
        "to_station": "DHN",
        "dep_min": 138.0,
        "arr_min": 202.0,
        "platform": "PF 5",
        "platform_change": "multi_track_overbridge",
        "seats_available": 19,
        "status": "RUNNING",
        "mode": "RAIL",
    },
]


def _empirical_catch_from_samples(
    arrival_samples: List[float],
    departure_min: float,
    transfer_mean_min: float,
    transfer_sigma_min: float,
    visibility_m: float,
) -> float:
    """Compute catch probability directly from arrival sample ensemble + LogNormal transfer CDF."""
    if not arrival_samples:
        return 0.0
    fog_i = smooth_fog_intensity(visibility_m)
    m = max(0.5, transfer_mean_min)
    s = max(0.2, transfer_sigma_min)
    cv2 = (s / m) ** 2
    sig2 = math.log(1.0 + cv2)
    mu_t = math.log(m) - 0.5 * sig2
    sig_t = math.sqrt(sig2)
    inv_sqrt2 = 1.0 / math.sqrt(2.0)

    total = 0.0
    # Slight fog crowding penalty shifts effective required transfer when arrival is late
    for arr in arrival_samples:
        rem = departure_min - arr
        if rem <= 0.0:
            continue
        adj_rem = rem / (1.0 + 0.05 * fog_i)
        if adj_rem <= 0.0:
            continue
        z = (math.log(adj_rem) - mu_t) / sig_t
        total += 0.5 * (1.0 + math.erf(z * inv_sqrt2))
    return max(0.0, min(1.0, total / len(arrival_samples)))


@dataclass
class RecoveryRoute:
    route_id: str
    legs: List[Dict[str, Any]]
    hops: int
    total_transfers: int
    first_departure_min: float
    expected_dest_arrival_min: float
    catch_probability: float
    catch_pct: int
    pareto_optimal: bool
    summary: str

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def solve_pareto_recovery_routes(
    junction_station: str,
    dest_station: str,
    arrival_samples: List[float],
    mobility_profile: str,
    visibility_m: float,
    excluded_service: Optional[str] = None,
    custom_services: Optional[List[Dict[str, Any]]] = None,
    max_hops: int = 2,
) -> List[Dict[str, Any]]:
    """Run Time-Expanded Dijkstra to find Pareto-optimal 1-hop and 2-hop recovery paths."""
    services = list(SCHEDULED_SERVICES) + list(custom_services or [])
    adj: Dict[str, List[Dict[str, Any]]] = {}
    for svc in services:
        if svc.get("status", "RUNNING").upper() == "CANCELLED" or int(svc.get("seats_available", 10)) <= 0:
            continue
        if excluded_service and svc["service_number"] == excluded_service:
            continue
        adj.setdefault(svc["from_station"], []).append(svc)

    # Priority queue: (expected_dest_arr, transfers, neg_catch_prob, station, path_legs, path_prob)
    pq: List[Tuple[float, int, float, str, List[Dict[str, Any]], float]] = [
        (0.0, 0, -1.0, junction_station, [], 1.0)
    ]
    results: List[RecoveryRoute] = []
    seen_sigs: set[Tuple[str, ...]] = set()

    while pq:
        cur_time, hops, _, station, legs, cum_prob = heapq.heappop(pq)
        if station == dest_station and legs:
            sig = tuple(l["service_number"] for l in legs)
            if sig in seen_sigs:
                continue
            seen_sigs.add(sig)
            first_dep = legs[0]["dep_min"]
            pct = int(round(cum_prob * 100))
            summary = " -> ".join(f"{l['service_number']} ({l['from_station']}->{l['to_station']})" for l in legs)
            results.append(
                RecoveryRoute(
                    route_id="+".join(sig),
                    legs=legs,
                    hops=len(legs),
                    total_transfers=len(legs),
                    first_departure_min=first_dep,
                    expected_dest_arrival_min=round(cur_time, 1),
                    catch_probability=round(cum_prob, 4),
                    catch_pct=pct,
                    pareto_optimal=False,
                    summary=summary,
                )
            )
            continue

        if hops >= max_hops:
            continue

        for svc in adj.get(station, []):
            if any(l["to_station"] == svc["from_station"] and l["from_station"] == svc["to_station"] for l in legs):
                continue
            tx = compute_transfer_distribution(
                svc.get("platform_change", "adjacent_footbridge"),
                mobility_profile,
                visibility_m,
            )
            if hops == 0:
                leg_prob = _empirical_catch_from_samples(
                    arrival_samples,
                    float(svc["dep_min"]),
                    tx["transfer_mean_min"],
                    tx["transfer_sigma_min"],
                    visibility_m,
                )
            else:
                # Deterministic intermediate connection margin check
                slack = float(svc["dep_min"]) - (cur_time + tx["transfer_mean_min"])
                if slack < 0:
                    continue
                leg_prob = min(0.99, 0.85 + 0.01 * min(14.0, slack))

            next_prob = cum_prob * leg_prob
            if next_prob < 0.05:
                continue

            new_leg = {
                "service_number": svc["service_number"],
                "service_name": svc["service_name"],
                "from_station": svc["from_station"],
                "to_station": svc["to_station"],
                "dep_min": svc["dep_min"],
                "arr_min": svc["arr_min"],
                "platform": svc["platform"],
                "mode": svc.get("mode", "RAIL"),
                "transfer_mean_min": tx["transfer_mean_min"],
                "leg_catch_pct": int(round(leg_prob * 100)),
            }
            heapq.heappush(
                pq,
                (
                    float(svc["arr_min"]),
                    hops + 1,
                    -next_prob,
                    svc["to_station"],
                    legs + [new_leg],
                    next_prob,
                ),
            )

    # Mark Pareto frontier over (earlier dest arrival, higher catch_probability, fewer hops)
    for i, r in enumerate(results):
        dominated = False
        for j, other in enumerate(results):
            if i == j:
                continue
            if (
                other.expected_dest_arrival_min <= r.expected_dest_arrival_min
                and other.catch_probability >= r.catch_probability
                and other.hops <= r.hops
                and (
                    other.expected_dest_arrival_min < r.expected_dest_arrival_min
                    or other.catch_probability > r.catch_probability
                    or other.hops < r.hops
                )
            ):
                dominated = True
                break
        r.pareto_optimal = not dominated

    results.sort(key=lambda r: (r.pareto_optimal, r.catch_pct >= 75, -r.expected_dest_arrival_min, r.catch_pct), reverse=True)
    return [r.to_dict() for r in results]
