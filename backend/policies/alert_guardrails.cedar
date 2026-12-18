// FogLine Alert Authorization Guardrails (AWS Cedar Syntax)
// Governs when AlertDispatcher may send an SNS alert vs. hold to prevent false panic.

@id("permit-cancelled-leg2-alert")
permit(
  principal,
  action == Action::"SendConnectionAlert",
  resource
) when {
  principal.role == "AlertDispatcher" &&
  resource.leg2_status == "CANCELLED"
};

@id("permit-urgent-switch-low-catch")
permit(
  principal,
  action == Action::"SendConnectionAlert",
  resource
) when {
  principal.role == "AlertDispatcher" &&
  resource.catch_pct < 25 &&
  resource.last_alert_state != "ALERT_SWITCH_NOW"
};

@id("permit-heads-up-at-risk-or-dense-stale")
permit(
  principal,
  action == Action::"SendConnectionAlert",
  resource
) when {
  principal.role == "AlertDispatcher" &&
  (
    (resource.catch_pct >= 25 && resource.catch_pct < 45) ||
    (resource.catch_pct >= 45 && resource.catch_pct < 70 && resource.ping_age_min >= 35 && resource.fog_regime == "DENSE_FOG")
  ) &&
  resource.last_alert_state != "ALERT_HEADS_UP" &&
  resource.last_alert_state != "ALERT_SWITCH_NOW"
};

@id("forbid-alert-during-cooldown")
forbid(
  principal,
  action == Action::"SendConnectionAlert",
  resource
) when {
  principal.role == "AlertDispatcher" &&
  resource.alert_cooldown_active == true
};

@id("forbid-watch-false-panic")
forbid(
  principal,
  action == Action::"SendConnectionAlert",
  resource
) when {
  principal.role == "AlertDispatcher" &&
  resource.catch_pct >= 45 &&
  (resource.ping_age_min < 35 || resource.fog_regime != "DENSE_FOG")
};
