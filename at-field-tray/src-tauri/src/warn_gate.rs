//! When a near-limit warning on /health deserves a "Getting hot" pop-up (0.4.19).
//!
//! Kept free of Tauri so the decision is unit-testable: the poll loop asks
//! `should_fire` every 2 s with whatever `last_warning` /health returned.
//!   * the first observation is a BASELINE -- a warning from before the tray
//!     started is history, not news (same rule as the kill pop-up);
//!   * a newer `at` fires once; the same `at` seen again does not;
//!   * at most one pop-up per rule per `min_gap_s`, whatever the service's
//!     own cooldown says -- a mis-set cooldown must not turn into toast spam;
//!   * none while the user has snoozed them from the tray menu (0.4.31); a
//!     warning that arrives during a snooze is consumed, not replayed after it.

use std::collections::HashMap;
use std::sync::atomic::{AtomicU64, Ordering};

pub const WARN_MIN_GAP_S: f64 = 600.0;

/// Epoch seconds (f64 bits) the tray menu snoozed warning pop-ups until; 0 = not snoozed.
/// The menu handler writes it, the poller copies it into its gate every poll.
static MENU_SNOOZE: AtomicU64 = AtomicU64::new(0);

pub fn set_menu_snooze(until: f64) {
    MENU_SNOOZE.store(until.to_bits(), Ordering::Relaxed);
}

pub fn menu_snooze() -> f64 {
    f64::from_bits(MENU_SNOOZE.load(Ordering::Relaxed))
}

pub struct WarnGate {
    seen_at: Option<f64>,
    last_fired: HashMap<String, f64>,
    min_gap_s: f64,
    pub snoozed_until: f64,
}

impl WarnGate {
    pub fn new(min_gap_s: f64) -> Self {
        WarnGate { seen_at: None, last_fired: HashMap::new(), min_gap_s, snoozed_until: 0.0 }
    }

    /// `warning` is (at, rule) from /health `last_warning`, None when absent.
    pub fn should_fire(&mut self, warning: Option<(f64, &str)>, now: f64) -> bool {
        let Some(seen) = self.seen_at else {
            self.seen_at = Some(warning.map(|w| w.0).unwrap_or(0.0));
            return false;
        };
        let Some((at, rule)) = warning else { return false };
        if at <= seen {
            return false;
        }
        self.seen_at = Some(at);
        if now < self.snoozed_until {
            return false;
        }
        if let Some(prev) = self.last_fired.get(rule) {
            if now - prev < self.min_gap_s {
                return false;
            }
        }
        self.last_fired.insert(rule.to_string(), now);
        true
    }
}

/// The audit kill_report a /health `last_warning` came from: same signal, written
/// within a few seconds of it (the service writes the report, then stamps /health).
/// Searched newest first in a GET /events body.
pub fn matching_report<'a>(events: &'a serde_json::Value, at: f64, signal: &str)
    -> Option<&'a serde_json::Value> {
    events.get("events")?.as_array()?.iter().rev().find(|e| {
        e["type"] == "kill_report"
            && e["signal"].as_str() == Some(signal)
            && e["ts"].as_f64().is_some_and(|ts| (ts - at).abs() <= 10.0)
    })
}

/// Every owner that could be told (not the "unattributed" share) was silenced
/// (snooze / mute) at the report's time -- so nobody asked to hear it, and the
/// desktop must not pop it either. No attributable owner -> false (pop as before).
pub fn owners_silenced(report: &serde_json::Value) -> bool {
    let ts = report["ts"].as_f64().unwrap_or(0.0);
    let Some(owners) = report["owners"].as_array() else { return false };
    let mut any = false;
    for o in owners.iter().filter(|o| o["kind"] != "unattributed") {
        let s = &o["suppressed"];
        if !s.is_object() {
            return false;
        }
        if let Some(until) = s["until"].as_f64() {
            if until <= ts {
                return false;
            }
        }
        any = true;
    }
    any
}

/// "system.cpu_package_temp_c" -> "cpu package temp". Toasts are narrow.
pub fn short_signal(signal: &str) -> String {
    let last = signal.rsplit('.').next().unwrap_or(signal);
    let trimmed = last
        .strip_suffix("_c")
        .or_else(|| last.strip_suffix("_percent"))
        .unwrap_or(last);
    trimmed.replace('_', " ")
}

/// Title + body of a warning pop-up. A byte signal (the per-process memory line)
/// reads in GB and says plainly that nothing was killed; the rest is unchanged.
pub fn warning_text(signal: &str, value: Option<f64>, threshold: f64, rule: &str,
                    kill_rule: Option<&str>, kill_threshold: Option<f64>,
                    pid: Option<i64>) -> (String, String) {
    if signal.ends_with("_bytes") {
        let gib = 1024f64.powi(3);
        let who = pid.map(|p| format!("pid {p}")).unwrap_or_else(|| "a process".into());
        let title = match value {
            Some(v) => format!("Memory warning: {who} at {:.1} GB", v / gib),
            None => format!("Memory warning: {who}"),
        };
        let line = threshold / gib;
        let line = if line.fract() == 0.0 { format!("{line:.0}") } else { format!("{line:.1}") };
        return (title, format!("Over the {line} GB per-process line ({rule}). Nothing was killed."));
    }
    let title = match value {
        Some(v) => format!("Getting hot: {} at {:.0}", short_signal(signal), v),
        None => format!("Getting hot: {}", short_signal(signal)),
    };
    let body = match (kill_rule, kill_threshold) {
        (Some(k), Some(t)) => format!("Warning line {threshold:.0} crossed; AT-Field kills at {t:.0} ({k})."),
        _ => format!("Warning line {threshold:.0} crossed ({rule})."),
    };
    (title, body)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_first_observation_is_a_baseline_not_a_pop_up() {
        let mut g = WarnGate::new(WARN_MIN_GAP_S);
        assert!(!g.should_fire(Some((100.0, "cpu-pkg-warm")), 1000.0));
        assert!(!g.should_fire(Some((100.0, "cpu-pkg-warm")), 1002.0));
    }

    #[test]
    fn a_new_warning_fires_once() {
        let mut g = WarnGate::new(WARN_MIN_GAP_S);
        assert!(!g.should_fire(None, 1000.0));
        assert!(g.should_fire(Some((1001.0, "cpu-pkg-warm")), 1002.0));
        assert!(!g.should_fire(Some((1001.0, "cpu-pkg-warm")), 1004.0));
    }

    #[test]
    fn one_pop_up_per_rule_per_gap_but_rules_are_independent() {
        let mut g = WarnGate::new(WARN_MIN_GAP_S);
        g.should_fire(None, 0.0);
        assert!(g.should_fire(Some((10.0, "cpu-pkg-warm")), 10.0));
        assert!(!g.should_fire(Some((20.0, "cpu-pkg-warm")), 20.0), "same rule inside the gap");
        assert!(g.should_fire(Some((30.0, "ram-high")), 30.0), "another rule is not held back");
        assert!(g.should_fire(Some((700.0, "cpu-pkg-warm")), 700.0), "the gap has passed");
    }

    #[test]
    fn an_older_warning_never_fires() {
        let mut g = WarnGate::new(WARN_MIN_GAP_S);
        g.should_fire(Some((500.0, "a")), 500.0);
        assert!(!g.should_fire(Some((400.0, "a")), 900.0));
    }

    #[test]
    fn a_snooze_swallows_warnings_and_does_not_replay_them_after() {
        let mut g = WarnGate::new(WARN_MIN_GAP_S);
        g.should_fire(None, 0.0);
        g.snoozed_until = 1800.0;
        assert!(!g.should_fire(Some((10.0, "cpu-pkg-warm")), 10.0), "snoozed");
        assert!(!g.should_fire(Some((10.0, "cpu-pkg-warm")), 1900.0), "consumed, not replayed");
        assert!(g.should_fire(Some((1900.0, "cpu-pkg-warm")), 1900.0), "a new one after it fires");
    }

    // ── 0.4.11: snoozed warnings stay quiet; memory warnings read in GB ──

    fn events(owners: serde_json::Value, ts: f64) -> serde_json::Value {
        serde_json::json!({"events": [
            {"type": "action", "signal": "process.rss_bytes", "ts": ts - 1.0},
            {"type": "kill_report", "rule": "process-rss-cap", "signal": "process.rss_bytes",
             "offender_pid": 40128, "killed": [], "owners": owners, "ts": ts}
        ]})
    }
    const SNOOZED: &str = r#"[{"kind":"claude_session","id":"febb72cc","notified":false,
        "suppressed":{"by":"snooze","until":1796366650.3,"rule":"process-rss-cap"}}]"#;

    #[test]
    fn a_warning_whose_every_owner_is_snoozed_is_silenced() {
        let ev = events(serde_json::from_str(SNOOZED).unwrap(), 1796248241.2253);
        // /health last_warning.at is stamped just after the audit line
        let m = matching_report(&ev, 1796248241.2259, "process.rss_bytes").unwrap();
        assert!(owners_silenced(m));
        assert_eq!(m["offender_pid"], 40128);
    }

    #[test]
    fn told_expired_or_unknown_owners_keep_the_pop_up() {
        let told = events(serde_json::json!([{"kind":"claude_session","id":"x","notified":true}]), 100.0);
        assert!(!owners_silenced(matching_report(&told, 100.1, "process.rss_bytes").unwrap()));
        let expired = events(serde_json::from_str(SNOOZED).unwrap(), 1796366700.0);
        assert!(!owners_silenced(matching_report(&expired, 1796366700.1, "process.rss_bytes").unwrap()));
        let nobody = events(serde_json::json!([]), 100.0);
        assert!(!owners_silenced(matching_report(&nobody, 100.1, "process.rss_bytes").unwrap()));
        // a report for another signal, or too far from the warning, is not this warning
        let ev = events(serde_json::from_str(SNOOZED).unwrap(), 100.0);
        assert!(matching_report(&ev, 100.1, "gpu.0.core_temp_c").is_none());
        assert!(matching_report(&ev, 200.0, "process.rss_bytes").is_none());
    }

    #[test]
    fn the_unattributed_share_does_not_keep_it_loud() {
        let mut owners: serde_json::Value = serde_json::from_str(SNOOZED).unwrap();
        owners.as_array_mut().unwrap().push(serde_json::json!({"kind":"unattributed","id":"-","notified":false}));
        let ev = events(owners, 100.0);
        assert!(owners_silenced(matching_report(&ev, 100.1, "process.rss_bytes").unwrap()));
    }

    #[test]
    fn a_memory_warning_reads_in_gb_and_says_nothing_was_killed() {
        let (title, body) = warning_text("process.rss_bytes", Some(34538381312.0), 34359738368.0,
                                         "process-rss-cap", None, None, Some(40128));
        assert_eq!(title, "Memory warning: pid 40128 at 32.2 GB");
        assert_eq!(body, "Over the 32 GB per-process line (process-rss-cap). Nothing was killed.");
    }

    #[test]
    fn a_heat_warning_text_is_unchanged() {
        let (title, body) = warning_text("system.cpu_package_temp_c", Some(91.4), 90.0, "cpu-pkg-warm",
                                         Some("cpu-pkg-hot"), Some(95.0), None);
        assert_eq!(title, "Getting hot: cpu package temp at 91");
        assert_eq!(body, "Warning line 90 crossed; AT-Field kills at 95 (cpu-pkg-hot).");
    }
}
