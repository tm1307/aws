"""Strands Agents @tool briefing synthesizer producing English, Hindi (hi-IN), and WhatsApp family alerts."""

from __future__ import annotations

import os
from typing import Any, Callable, Dict, List

from backend.core.cedar_guardrails import CedarGuardrailEngine

try:
    from strands import Agent as StrandsSdkAgent, tool as strands_tool  # type: ignore

    STRANDS_SDK_AVAILABLE = True
except Exception:
    STRANDS_SDK_AVAILABLE = False

    def strands_tool(fn: Callable[..., Any]) -> Callable[..., Any]:
        fn._is_strands_tool = True
        return fn


def synthesize_trip_briefing(
    trip: Dict[str, Any],
    assessment: Dict[str, Any],
    cedar_engine: CedarGuardrailEngine | None = None,
) -> Dict[str, Any]:
    """Run deterministic Strands-tool pipeline; Amazon Bedrock is strictly optional advisory."""
    cedar = cedar_engine or CedarGuardrailEngine()
    trace: List[Dict[str, Any]] = []

    @strands_tool
    def inspect_survival_odds(target_trip_id: str) -> Dict[str, Any]:
        """Inspect quadrature survival probability, transfer mean, and regret threshold."""
        return {
            "trip_id": target_trip_id,
            "catch_pct": assessment["catch_pct"],
            "miss_pct": 100 - assessment["catch_pct"],
            "expected_delay_min": assessment["expected_delay_min"],
            "transfer_mean_min": assessment["transfer_mean_min"],
            "latest_decision_min": assessment.get("latest_decision_min", 0),
        }

    @strands_tool
    def evaluate_cedar_alert_policy(decision_state: str) -> Dict[str, Any]:
        """Check AWS Cedar alert_guardrails.cedar before dispatching SNS."""
        resource = {
            "leg2_status": trip.get("leg2_status", "ON_TIME"),
            "catch_pct": assessment["catch_pct"],
            "ping_age_min": trip["ping_age_min"],
            "fog_regime": assessment["fog_regime"],
            "last_alert_state": trip.get("last_alert_state") or "NONE",
            "alert_cooldown_active": bool(trip.get("_cooldown_active", False)),
        }
        return cedar.evaluate_alert(resource).to_dict()

    @strands_tool
    def select_best_backup(options: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Select highest-ranked viable backup train/bus."""
        viable = [o for o in options if o.get("viable", True)]
        if not viable:
            return {"has_viable_backup": False}
        best = viable[0]
        return {
            "has_viable_backup": True,
            "service_number": best["service_number"],
            "service_name": best["service_name"],
            "departs_in_offset_min": best["departs_in_offset_min"],
            "catch_pct": best["catch_pct"],
            "platform": best["platform"],
        }

    odds_out = inspect_survival_odds(trip["trip_id"])
    trace.append({"step": 1, "tool": "inspect_survival_odds", "output": odds_out})

    cedar_out = evaluate_cedar_alert_policy(assessment["decision_state"])
    trace.append({"step": 2, "tool": "evaluate_cedar_alert_policy", "output": cedar_out})

    backup_out = select_best_backup(assessment.get("rescue_options", []))
    trace.append({"step": 3, "tool": "select_best_backup", "output": backup_out})

    miss_pct = 100 - assessment["catch_pct"]
    if backup_out.get("has_viable_backup"):
        backup_en = (
            f"Take {backup_out['service_number']} {backup_out['service_name']} "
            f"(+{backup_out['departs_in_offset_min']} min, {backup_out['platform']}, {backup_out['catch_pct']}% catch)."
        )
        backup_hi = (
            f"Bikalp train {backup_out['service_number']} ({backup_out['platform']}) par "
            f"{backup_out['catch_pct']} pratishat sambhavna ke saath uplabdh hai."
        )
    else:
        backup_en = "No viable backup train available; contact the station enquiry desk."
        backup_hi = "Koi aasaan vikalp train abhi uplabdh nahi hai, kripya station enquiry se sampark karein."

    voice_brief = (
        f"FogLine alert for {trip['leg1_train']} at {trip['junction']}: "
        f"{miss_pct}% chance you miss {trip['leg2_train']}. {backup_en}"
    )

    voice_brief_hi = (
        f"FogLine suchna: {trip['leg1_train']} lagbhag {int(round(assessment['expected_delay_min']))} minute late hai. "
        f"{trip['junction']} par {trip['leg2_train']} chhootne ki {miss_pct} pratishat aashanka hai. {backup_hi}"
    )

    whatsapp_text = (
        f"*FogLine Winter Trip Update*\n"
        f"Route: {trip['leg1_train']} -> {trip['leg2_train']} (via {trip['junction']})\n"
        f"Status: {assessment['decision_state'].replace('_', ' ')} ({miss_pct}% miss risk, last update {int(trip['ping_age_min'])}m ago)\n"
        f"Plan: {backup_en}\n"
        f"Decide within: ~{assessment.get('latest_decision_min', 0)} min"
    )

    mode = "deterministic-rules"
    if os.environ.get("USE_BEDROCK_STRANDS", "false").lower() == "true" and STRANDS_SDK_AVAILABLE:
        try:
            agent = StrandsSdkAgent(
                model=os.environ.get("BEDROCK_MODEL_ID", "us.amazon.nova-lite-v1:0"),
                tools=[inspect_survival_odds, evaluate_cedar_alert_policy, select_best_backup],
            )
            voice_brief = str(
                agent(f"Rewrite this traveler alert into 2 crisp sentences without changing any numbers: {voice_brief}")
            )
            mode = "bedrock-optional-advisory"
        except Exception:
            pass

    return {
        "engine_mode": mode,
        "cedar_decision": cedar_out,
        "voice_brief": voice_brief,
        "voice_brief_hi": voice_brief_hi,
        "whatsapp_text": whatsapp_text,
        "agent_trace": trace,
    }
