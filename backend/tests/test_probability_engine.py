"""Unit tests for Shifted-LogNormal quadrature connection survival & rescue ranking engine."""

import unittest

from backend.core.probability_engine import (
    compute_transfer_distribution,
    evaluate_connection,
    smooth_fog_intensity,
)
from backend.core.rail_catalog import CORRIDOR_PRESETS, FOG_ESCALATION_STEPS


class ProbabilityEngineTests(unittest.TestCase):
    def test_zero_layover_or_impossible_transfer_yields_zero_probability(self) -> None:
        zero_lay = evaluate_connection(0, 0, 0, 1000, "same_platform", "solo_light")
        self.assertEqual(zero_lay.catch_probability, 0.0)
        self.assertEqual(zero_lay.catch_pct, 0)

        impossible = evaluate_connection(10, 8, 25, 80, "cross_concourse", "senior_accessible")
        self.assertEqual(impossible.catch_probability, 0.0)

    def test_smooth_fog_has_no_step_cliff_at_200m(self) -> None:
        p199 = evaluate_connection(35, 15, 25, 199, "adjacent_footbridge", "solo_light").catch_probability
        p200 = evaluate_connection(35, 15, 25, 200, "adjacent_footbridge", "solo_light").catch_probability
        self.assertLess(abs(p200 - p199), 0.005)
        self.assertGreater(smooth_fog_intensity(80), smooth_fog_intensity(400))

    def test_plotted_pdf_integrates_near_one_over_nonnegative_support(self) -> None:
        res = evaluate_connection(42, 20, 38, 80, "multi_track_overbridge", "family_luggage")
        pts = res.curve_points
        area = sum(
            0.5 * (pts[i]["density"] + pts[i - 1]["density"]) * (pts[i]["delay_min"] - pts[i - 1]["delay_min"])
            for i in range(1, len(pts))
        )
        self.assertGreater(area, 0.94)
        self.assertLess(area, 1.06)

    def test_cancelled_leg2_and_unavailable_rescue_handling(self) -> None:
        cancelled = evaluate_connection(
            45, 5, 2, 1200, "same_platform", "solo_light",
            candidates=[
                {"service_number": "X1", "service_name": "Full Train", "departure_offset_after_leg2_min": 20, "seats_available": 0},
                {"service_number": "X2", "service_name": "Cancelled Bus", "departure_offset_after_leg2_min": 30, "status": "CANCELLED"},
                {"service_number": "X3", "service_name": "Available Express", "departure_offset_after_leg2_min": 45, "seats_available": 15},
            ],
            leg2_status="CANCELLED",
        )
        self.assertEqual(cancelled.catch_pct, 0)
        self.assertEqual(cancelled.decision_state, "ALERT_CANCELLED")
        self.assertEqual(cancelled.rescue_options[0]["service_number"], "X3")

        none_left = evaluate_connection(
            45, 5, 2, 1200, "same_platform", "solo_light",
            candidates=[{"service_number": "X1", "service_name": "Full", "departure_offset_after_leg2_min": 20, "seats_available": 0}],
            leg2_status="CANCELLED",
        )
        self.assertTrue(none_left.no_viable_backup)

    def test_anti_spam_suppression_and_cooldown_guard(self) -> None:
        watch = evaluate_connection(28, 18, 18, 280, "adjacent_footbridge", "solo_light")
        self.assertEqual(watch.decision_state, "WATCH_PATCHY")
        self.assertFalse(watch.should_send_alert)

        cooled = evaluate_connection(
            42, 30, 38, 80, "multi_track_overbridge", "family_luggage",
            candidates=CORRIDOR_PRESETS["delhi_kanpur_fog"]["rescue_services"],
            last_alert_state=None,
            alert_cooldown_active=True,
        )
        self.assertFalse(cooled.should_send_alert)

    def test_five_step_fog_escalation_transitions(self) -> None:
        preset = CORRIDOR_PRESETS["delhi_kanpur_fog"]
        states = []
        for step in FOG_ESCALATION_STEPS:
            res = evaluate_connection(
                scheduled_layover_min=preset["scheduled_layover_min"],
                reported_delay_min=step["reported_delay_min"],
                ping_age_min=step["ping_age_min"],
                visibility_m=step["visibility_m"],
                platform_change=preset["platform_change"],
                mobility_profile=preset["mobility_profile"],
                candidates=preset["rescue_services"],
            )
            states.append(res.decision_state)
        self.assertEqual(states[0], "SAFE")
        self.assertIn("WATCH_PATCHY", states)
        self.assertIn(states[-1], ("ALERT_HEADS_UP", "ALERT_SWITCH_NOW"))

    def test_mobility_scales_transfer_time(self) -> None:
        fast = compute_transfer_distribution("same_platform", "solo_light", 1000)
        acc = compute_transfer_distribution("cross_concourse", "senior_accessible", 100)
        self.assertLess(fast["transfer_mean_min"], 4.0)
        self.assertGreater(acc["transfer_mean_min"], 30.0)


if __name__ == "__main__":
    unittest.main()
