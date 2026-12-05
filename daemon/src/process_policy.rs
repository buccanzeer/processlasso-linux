//! Compile saved process-policy settings into typed, exact-name effective policies (PLL-STATUS-001).
//!
//! Saved names are trimmed during compilation, and matching casefolds the complete name.
//! Duplicate rows merge affinity, nice, and I/O priority independently, so each field keeps the
//! last valid non-null value. A valid `cpu.default_affinity` is retained separately and applied
//! only when resolution allows it.
//!
//! # Boundaries
//! This module reads only the supplied settings values and performs no process reads, system
//! calls, or policy writes. It validates and resolves policy data for callers to consume.
use std::{collections::HashMap, sync::Arc};

use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};

use crate::{casefold::casefold, cpu_list::parse_cpu_ranges};

/// Independently resolved policy fields serialized by the process-status wire contract.
#[derive(Clone, Debug, Default, Serialize, PartialEq)]
pub struct EffectivePolicy {
    pub affinity: Option<AffinityPolicy>,
    pub nice: Option<NicePolicy>,
    pub ionice: Option<IoPriority>,
}

/// Identifies whether affinity came from an explicit process row or the gated CPU default.
#[derive(Clone, Debug, Serialize, PartialEq)]
#[serde(rename_all = "lowercase")]
pub enum AffinityKind {
    Always,
    Default,
}

/// A validated, sorted, compact CPU list and its saved-policy source.
#[derive(Clone, Debug, Serialize, PartialEq)]
pub struct AffinityPolicy {
    pub kind: AffinityKind,
    #[serde(serialize_with = "serialize_cpulist")]
    pub cpulist: Arc<str>,
    /// Normalized inclusive CPU ranges retained for the future actuator.
    #[serde(skip)]
    pub ranges: Arc<[(u16, u16)]>,
}

/// Typed nice parameters preserve the absolute and original-baseline offset forms used by
/// `rules.py`.
#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(tag = "type", rename_all = "lowercase", deny_unknown_fields)]
pub enum NicePolicy {
    Absolute {
        value: i32,
    },
    Offset {
        offset: i32,
        floor: i32,
        ceiling: i32,
    },
}

/// Linux I/O scheduling class (0..=3) and an optional level (0..=7).
#[derive(Clone, Debug, Serialize, PartialEq)]
pub struct IoPriority {
    pub class: u8,
    pub level: Option<u8>,
}

impl IoPriority {
    /// Normalize the saved ionice defaults for writes that can be restored as an ordinary user.
    pub fn automatic_value(&self) -> Option<(u8, u8)> {
        match self.class {
            0 | 3 => Some((self.class, 0)),
            2 => Some((2, self.level.unwrap_or(4))),
            _ => None,
        }
    }
}

/// Casefolded exact-name policies with default affinity stored for separate session gating.
#[derive(Debug, Default)]
pub struct PolicySet {
    by_name: HashMap<String, EffectivePolicy>,
    default_affinity: Option<AffinityPolicy>,
}

impl PolicySet {
    /// Compile committed settings into typed policies.
    ///
    /// Rows with a usable process name are merged in input order. For each policy field,
    /// the last valid non-null value wins; malformed or null values leave earlier values
    /// unchanged. Missing legacy `policy_id` values are accepted, while present IDs must be
    /// nonempty strings. The CPU default affinity is parsed separately from per-process rows.
    pub fn from_settings(settings: &Map<String, Value>) -> Self {
        let mut result = Self {
            default_affinity: settings
                .get("cpu")
                .and_then(Value::as_object)
                .and_then(|cpu| cpu.get("default_affinity"))
                .and_then(|value| affinity(value, AffinityKind::Default)),
            ..Self::default()
        };
        if let Some(rows) = settings.get("process_policies").and_then(Value::as_array) {
            for row in rows {
                let Some(row) = row.as_object() else { continue };
                let Some(name) = row
                    .get("process_name")
                    .and_then(Value::as_str)
                    .map(str::trim)
                    .filter(|name| !name.is_empty())
                else {
                    continue;
                };
                // Older saved rows may omit IDs; a present ID must be a nonempty string.
                if row
                    .get("policy_id")
                    .is_some_and(|id| !id.as_str().is_some_and(|id| !id.trim().is_empty()))
                {
                    continue;
                }
                let policy = result.by_name.entry(casefold(name)).or_default();
                if let Some(value) = row
                    .get("affinity")
                    .and_then(|v| affinity(v, AffinityKind::Always))
                {
                    policy.affinity = Some(value);
                }
                if let Some(value) = nice(row) {
                    policy.nice = Some(value);
                }
                if let Some(value) = ionice(row) {
                    policy.ionice = Some(value);
                }
            }
        }
        result
    }

    /// Resolve a casefolded exact process name.
    ///
    /// The supplied name is casefolded without trimming. `allow_default_affinity` controls only
    /// whether the saved CPU default fills a missing explicit affinity. Explicit affinity, nice,
    /// and I/O priority remain available either way.
    pub fn resolve(&self, name: &str, allow_default_affinity: bool) -> Option<EffectivePolicy> {
        let mut policy = self
            .by_name
            .get(&casefold(name))
            .cloned()
            .unwrap_or_default();
        if policy.affinity.is_none() && allow_default_affinity {
            policy.affinity = self.default_affinity.clone();
        }
        (policy.affinity.is_some() || policy.nice.is_some() || policy.ionice.is_some())
            .then_some(policy)
    }
}

/// Parse a CPU-list string and return sorted, deduplicated, merged inclusive ranges.
fn affinity(value: &Value, kind: AffinityKind) -> Option<AffinityPolicy> {
    let ranges = parse_cpu_ranges(value.as_str()?)?;
    let cpulist = ranges
        .iter()
        .map(|(first, last)| {
            if first == last {
                first.to_string()
            } else {
                format!("{first}-{last}")
            }
        })
        .collect::<Vec<_>>()
        .join(",");
    Some(AffinityPolicy {
        kind,
        cpulist: cpulist.into(),
        ranges: ranges.into(),
    })
}

/// Serialize compact CPU text while sharing its allocation across process rows.
fn serialize_cpulist<S: serde::Serializer>(value: &str, serializer: S) -> Result<S::Ok, S::Error> {
    serializer.serialize_str(value)
}

/// Read a JSON integer that fits `i32`.
///
/// JSON booleans, floating-point values, and integers outside the `i32` range are invalid.
fn integer(value: &Value) -> Option<i32> {
    i32::try_from(value.as_i64()?).ok()
}

/// Read an integer parameter, using its historical default only when the key is absent.
///
/// An explicit null or any value that is not a valid `i32` makes the parameter invalid.
fn parameter(row: &Map<String, Value>, key: &str, default: i32) -> Option<i32> {
    row.get(key).map_or(Some(default), integer)
}

/// Validate one nice policy, including its value, mode, and bounds.
///
/// The non-null `nice` value is required as the legacy sentinel for both modes. Missing mode
/// means `absolute`; offset mode retains the configured offset and ordered Linux nice bounds.
fn nice(row: &Map<String, Value>) -> Option<NicePolicy> {
    let value = integer(row.get("nice")?)?;
    if !(-20..=19).contains(&value) {
        return None;
    }
    let floor = parameter(row, "nice_floor", -15)?;
    let ceiling = parameter(row, "nice_ceiling", 19)?;
    if !(-20..=19).contains(&floor) || !(floor..=19).contains(&ceiling) {
        return None;
    }
    match row
        .get("nice_mode")
        .map_or(Some("absolute"), Value::as_str)?
    {
        "absolute" => Some(NicePolicy::Absolute { value }),
        "offset" => Some(NicePolicy::Offset {
            offset: parameter(row, "nice_offset", 0)?,
            floor,
            ceiling,
        }),
        _ => None,
    }
}

/// Validate an I/O scheduling class and its optional level.
///
/// The class is required and must be in 0..=3. An absent or null level remains unspecified;
/// a supplied level must be an integer in 0..=7.
fn ionice(row: &Map<String, Value>) -> Option<IoPriority> {
    let class = integer(row.get("ionice_class")?)?;
    if !(0..=3).contains(&class) {
        return None;
    }
    let level = match row.get("ionice_level") {
        None | Some(Value::Null) => None,
        Some(value) => {
            let level = integer(value)?;
            if !(0..=7).contains(&level) {
                return None;
            }
            Some(level as u8)
        }
    };
    Some(IoPriority {
        class: class as u8,
        level,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    /// Compile JSON fixtures through the settings-map interface used by runtime callers.
    fn compile(settings: Value) -> PolicySet {
        PolicySet::from_settings(settings.as_object().unwrap())
    }

    /// Exact casefolded duplicate names merge fields independently, retaining prior values when
    /// later rows provide null or malformed values.
    #[test]
    fn independent_overrides_and_exact_matching() {
        let policies = compile(json!({"process_policies": [
            {"policy_id":"a", "process_name":" Game.EXE ", "affinity":"3,1-2,2", "nice":-4, "ionice_class":2, "ionice_level":4},
            {"policy_id":"b", "process_name":"game.exe", "affinity":null, "nice":7, "ionice_class":false},
            {"process_name":"GAME.EXE", "affinity":"bad", "nice":null, "ionice_class":3}
        ]}));
        let policy = policies.resolve("game.exe", false).unwrap();
        assert_eq!(
            policy.affinity,
            Some(AffinityPolicy {
                kind: AffinityKind::Always,
                cpulist: "1-3".into(),
                ranges: Arc::from([(1, 3)])
            })
        );
        assert_eq!(policy.nice, Some(NicePolicy::Absolute { value: 7 }));
        assert_eq!(
            policy.ionice,
            Some(IoPriority {
                class: 3,
                level: None
            })
        );
        assert!(policies.resolve("other-game.exe", false).is_none());
    }

    /// The default-affinity gate affects fallback affinity while explicit policies and other
    /// fields remain effective.
    #[test]
    fn default_affinity_is_separately_gated() {
        let policies = compile(
            json!({"cpu":{"default_affinity":"0-2"}, "process_policies":[
                {"process_name":"nice", "nice":0}, {"process_name":"always", "affinity":"5"}
            ]}),
        );
        assert!(policies.resolve("unknown", false).is_none());
        assert_eq!(
            policies
                .resolve("unknown", true)
                .unwrap()
                .affinity
                .unwrap()
                .kind,
            AffinityKind::Default
        );
        assert!(policies.resolve("nice", false).unwrap().affinity.is_none());
        assert_eq!(
            policies
                .resolve("always", false)
                .unwrap()
                .affinity
                .unwrap()
                .kind,
            AffinityKind::Always
        );
    }

    /// Offset policies retain their structured wire fields and require the nice sentinel plus
    /// valid ordered Linux nice bounds.
    #[test]
    fn offset_sentinel_bounds_and_wire_shape() {
        let policies = compile(json!({"process_policies":[
            {"process_name":"game", "nice":0, "nice_mode":"offset", "nice_offset":-7},
            {"process_name":"game", "nice":null, "nice_mode":"offset", "nice_offset":4},
            {"process_name":"game", "nice":0, "nice_mode":"offset", "nice_floor":5, "nice_ceiling":4}
        ]}));
        let policy = policies.resolve("game", false).unwrap();
        assert_eq!(
            serde_json::to_value(policy).unwrap(),
            json!({"affinity":null,
            "nice":{"type":"offset", "offset":-7, "floor":-15, "ceiling":19}, "ionice":null})
        );
    }

    /// Invalid present IDs and malformed fields are rejected while legacy rows without IDs remain
    /// valid when their policy fields pass validation.
    #[test]
    fn rejects_invalid_data_and_accepts_legacy_missing_id() {
        let policies = compile(json!({"cpu":{"default_affinity":""}, "process_policies":[
            {"policy_id":4, "process_name":"bad-id", "nice":0},
            {"policy_id":" ", "process_name":"empty-id", "nice":0},
            {"process_name":"bad", "affinity":5, "nice":true, "ionice_class":4},
            {"process_name":"bad", "nice":20, "ionice_class":2, "ionice_level":8},
            {"process_name":"bad", "nice":1.0, "ionice_class":"2"},
            {"process_name":"legacy", "nice":-20, "ionice_class":0, "ionice_level":0}
        ]}));
        for name in ["bad-id", "empty-id", "bad", "unknown"] {
            assert!(policies.resolve(name, true).is_none(), "{name}");
        }
        let legacy = policies.resolve("legacy", false).unwrap();
        assert_eq!(legacy.nice, Some(NicePolicy::Absolute { value: -20 }));
        assert_eq!(
            legacy.ionice,
            Some(IoPriority {
                class: 0,
                level: Some(0)
            })
        );
    }
}
