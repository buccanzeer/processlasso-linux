//! PLL-STATUS-001 temporary nice demand from valid monotonic process CPU intervals.
//!
//! The module validates legacy ProBalance settings, tracks restart-local load and cooldown timers
//! per enrolled process lifetime, and produces a temporary nice adjustment for the policy owner.
//!
//! # Boundaries
//!
//! Timers consume caller-supplied CPU observations and eligibility, and return demand without
//! reading process state, persisting nice ownership, or writing kernel priorities.
use crate::process_sampler::ProcessIdentity;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::HashMap;

/// PLL-STATUS-001 observed leader nice state, corroborated by its owned recovery journal.
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum ProBalanceStatus {
    Throttled,
    Restoring,
}

/// Temporary least-priority adjustment composed over the saved target or original baseline.
#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct TemporaryNiceAdjustment {
    pub adjustment: i32,
    pub floor: i32,
}
impl TemporaryNiceAdjustment {
    /// Validate Linux nice parameters for journal recovery (PLL-STATUS-001).
    pub fn valid(self) -> bool {
        (0..=39).contains(&self.adjustment) && (-20..=19).contains(&self.floor)
    }
    /// Preserve targets already at lower priority than the configured cap.
    pub fn target(self, base: i32) -> i32 {
        base.max(base.saturating_add(self.adjustment).min(self.floor))
            .min(19)
    }
}

/// Validated ProBalance settings, with legacy defaults and case-insensitive substring exemptions.
#[derive(Clone, Debug)]
pub struct ProBalanceSettings {
    pub enabled: bool,
    high: f64,
    high_seconds: f64,
    low: f64,
    low_seconds: f64,
    adjustment: TemporaryNiceAdjustment,
    exemptions: Vec<String>,
}
impl ProBalanceSettings {
    /// Parse the shared settings object; invalid fields independently retain legacy defaults.
    pub fn from_settings(settings: &serde_json::Map<String, Value>) -> Self {
        let cfg = settings.get("probalance").unwrap_or(&Value::Null);
        let number = |key: &str, default: f64, min: f64, max: f64| {
            cfg[key]
                .as_f64()
                .filter(|n| n.is_finite() && *n >= min && *n <= max)
                .unwrap_or(default)
        };
        Self {
            enabled: cfg["enabled"].as_bool().unwrap_or(true),
            high: number("cpu_threshold_percent", 85.0, 0.0, 100.0),
            high_seconds: number("consecutive_seconds", 3.0, 1.0, 60.0),
            low: number("restore_threshold_percent", 40.0, 0.0, 100.0),
            low_seconds: number("restore_hysteresis_seconds", 5.0, 1.0, 120.0),
            adjustment: TemporaryNiceAdjustment {
                adjustment: cfg["nice_adjustment"]
                    .as_i64()
                    .filter(|n| (0..=39).contains(n))
                    .unwrap_or(10) as i32,
                floor: cfg["nice_floor"]
                    .as_i64()
                    .filter(|n| (-20..=19).contains(n))
                    .unwrap_or(15) as i32,
            },
            exemptions: cfg["exempt_patterns"]
                .as_array()
                .map(|values| {
                    values
                        .iter()
                        .filter_map(Value::as_str)
                        .map(str::to_lowercase)
                        .collect()
                })
                .unwrap_or_else(|| {
                    [
                        "kwin",
                        "plasmashell",
                        "systemd",
                        "kthreadd",
                        "Xorg",
                        "xwayland",
                    ]
                    .into_iter()
                    .map(str::to_lowercase)
                    .collect()
                }),
        }
    }
    /// Match the observed process name with legacy lowercase substring semantics.
    pub fn exempt(&self, name: &str) -> bool {
        let name = name.to_lowercase();
        self.exemptions.iter().any(|pattern| name.contains(pattern))
    }
}

#[derive(Default)]
struct Timer {
    high: f64,
    low: f64,
    held: bool,
    generation: u64,
}
/// Restart-local timers keyed by exact owner and process lifetime; journal recovery owns writes.
#[derive(Default)]
pub struct ProBalanceTimers {
    generation: u64,
    timers: HashMap<(u32, ProcessIdentity), Timer>,
}
impl ProBalanceTimers {
    /// Begin one successful full scan; missing rows break qualification on their next appearance.
    pub fn begin_scan(&mut self) {
        self.generation = self.generation.wrapping_add(1);
    }
    /// Retain missing held scopes only while their exact lifetime may still be live.
    pub fn finish_scan(&mut self, mut possibly_live: impl FnMut(u32, ProcessIdentity) -> bool) {
        self.timers.retain(|&(uid, identity), row| {
            row.generation == self.generation || (row.held && possibly_live(uid, identity))
        });
    }
    /// Advance valid CPU seconds only; ineligibility immediately withdraws temporary demand.
    pub fn tick(
        &mut self,
        uid: u32,
        identity: ProcessIdentity,
        cpu: f64,
        seconds: Option<f64>,
        eligible: bool,
        cfg: &ProBalanceSettings,
    ) -> Option<TemporaryNiceAdjustment> {
        let key = (uid, identity);
        if !eligible || !cfg.enabled {
            self.timers.remove(&key);
            return None;
        }
        let row = self.timers.entry(key).or_default();
        let contiguous = row.generation.wrapping_add(1) == self.generation;
        row.generation = self.generation;
        match seconds
            .filter(|s| contiguous && s.is_finite() && *s > 0.0 && cpu.is_finite() && cpu >= 0.0)
        {
            Some(seconds) if !row.held => {
                if cpu > cfg.high {
                    row.high += seconds;
                } else {
                    row.high = (row.high - seconds).max(0.0);
                }
                if row.high >= cfg.high_seconds {
                    row.held = true;
                    row.high = 0.0;
                    row.low = 0.0;
                }
            }
            Some(seconds) => {
                if cpu < cfg.low {
                    row.low += seconds;
                } else {
                    row.low = 0.0;
                }
                if row.low >= cfg.low_seconds {
                    row.held = false;
                    row.low = 0.0;
                    row.high = 0.0;
                }
            }
            None => {
                row.high = 0.0;
                row.low = 0.0;
            }
        }
        row.held.then_some(cfg.adjustment)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn timers_require_contiguous_valid_cpu_and_reset_on_boundaries() {
        let cfg = ProBalanceSettings::from_settings(serde_json::json!({}).as_object().unwrap());
        let mut timers = ProBalanceTimers::default();
        let id = ProcessIdentity {
            pid: 9,
            start_time_ticks: 1,
        };
        let mut tick = |cpu, seconds, eligible| {
            timers.begin_scan();
            let value = timers.tick(1000, id, cpu, seconds, eligible, &cfg);
            timers.finish_scan(|_, _| true);
            value
        };
        assert_eq!(tick(100.0, None, true), None);
        assert_eq!(tick(100.0, Some(2.0), true), None);
        assert!(tick(100.0, Some(1.0), true).is_some());
        assert!(tick(0.0, None, true).is_some());
        assert!(tick(0.0, Some(4.0), true).is_some());
        assert_eq!(tick(0.0, Some(1.0), true), None);
        assert!(tick(100.0, Some(3.0), true).is_some());
        assert_eq!(tick(100.0, Some(3.0), false), None);
        assert_eq!(tick(100.0, Some(3.0), true), None);
        assert!(cfg.exempt("MY-Xorg-helper"));
        assert_eq!(
            TemporaryNiceAdjustment {
                adjustment: 10,
                floor: 15
            }
            .target(19),
            19
        );
    }
    /// Missing intervals retain held demand; owner and lifetime changes start independent timers.
    #[test]
    fn missing_samples_and_exact_owner_lifetimes_never_share_elapsed() {
        let cfg = ProBalanceSettings::from_settings(serde_json::json!({}).as_object().unwrap());
        let mut timers = ProBalanceTimers::default();
        let id = ProcessIdentity {
            pid: 9,
            start_time_ticks: 1,
        };
        timers.begin_scan();
        assert_eq!(timers.tick(1000, id, 100.0, None, true, &cfg), None);
        timers.begin_scan();
        assert!(timers
            .tick(1000, id, 100.0, Some(3.0), true, &cfg)
            .is_some());
        timers.begin_scan();
        timers.finish_scan(|_, _| true);
        timers.begin_scan();
        assert!(timers
            .tick(1000, id, 0.0, Some(100.0), true, &cfg)
            .is_some());
        assert_eq!(timers.tick(1001, id, 100.0, Some(100.0), true, &cfg), None);
        let reused = ProcessIdentity {
            start_time_ticks: 2,
            ..id
        };
        assert_eq!(
            timers.tick(1000, reused, 100.0, Some(100.0), true, &cfg),
            None
        );
        timers.begin_scan();
        assert!(timers.tick(1000, id, 0.0, Some(4.0), true, &cfg).is_some());
        timers.begin_scan();
        assert_eq!(timers.tick(1000, id, 0.0, Some(1.0), true, &cfg), None);
        timers.finish_scan(|_, _| false);
        assert_eq!(timers.timers.len(), 1);
    }

    /// Disabled and substring-exempt configuration withdraws demand without cooldown.
    #[test]
    fn configuration_defaults_validation_and_caps_match_legacy() {
        let cfg = ProBalanceSettings::from_settings(
            serde_json::json!({"probalance": {
                "cpu_threshold_percent": "bad", "nice_adjustment": -1,
                "nice_floor": 99, "exempt_patterns": ["AbC", ""]
            }})
            .as_object()
            .unwrap(),
        );
        assert_eq!(
            (cfg.high, cfg.high_seconds, cfg.low, cfg.low_seconds),
            (85.0, 3.0, 40.0, 5.0)
        );
        assert_eq!(
            cfg.adjustment,
            TemporaryNiceAdjustment {
                adjustment: 10,
                floor: 15
            }
        );
        assert!(cfg.exempt("anything"));
        assert_eq!(cfg.adjustment.target(-20), -10);
        assert_eq!(cfg.adjustment.target(14), 15);
        assert_eq!(cfg.adjustment.target(18), 18);
    }
}
