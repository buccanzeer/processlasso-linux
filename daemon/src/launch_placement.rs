//! Resolve PLL-STATUS-001 launch placement from a committed settings snapshot.
//!
//! The resolver selects profile values and validates CPU affinity and Linux nice policies while
//! preserving valid fields when a sibling field is invalid.
//!
//! # Boundaries
//!
//! This module reads the supplied snapshot and request and returns placement data or a protocol
//! error. It performs no persistence or operating-system changes; the launch client applies the
//! returned policy to its process.
use crate::settings::{self, Saved};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::sync::Arc;

/// Select a stored game profile against the committed settings revision (PLL-STATUS-001).
///
/// `profile_id` identifies exactly one stored profile when present. Serde rejects unknown request
/// fields so malformed requests receive the protocol's invalid-request response.
#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct LaunchPlacementRequest {
    pub(crate) settings_revision: u64,
    pub(crate) profile_id: Option<String>,
}

/// Validated affinity and nice policies with independent field warnings.
///
/// An absent policy serializes as `null`. Invalid affinity and nice values add their respective
/// warning while leaving a valid sibling policy available to the launch client.
#[derive(Debug, Serialize, PartialEq)]
pub(crate) struct LaunchPlacement {
    pub(crate) affinity: Option<Vec<u16>>,
    pub(crate) nice: Option<Nice>,
    pub(crate) warnings: Vec<&'static str>,
}

/// Linux nice policy returned to the launch client for one-time process application.
///
/// `Absolute` supplies a target in Linux's -20 through 19 range. `Offset` supplies an i32 delta
/// and inclusive nice bounds; the client applies the delta to its inherited value and clamps the
/// result to those bounds.
#[derive(Debug, Serialize, PartialEq)]
#[serde(tag = "type", rename_all = "snake_case")]
pub(crate) enum Nice {
    Absolute {
        value: i32,
    },
    Offset {
        offset: i32,
        floor: i32,
        ceiling: i32,
    },
}

/// Resolve placement from the supplied committed snapshot for a registration request.
///
/// The revision must match exactly. A requested profile ID must match exactly one stored profile;
/// otherwise the function returns `launch_settings_changed` or `invalid_launch_profile`. Each
/// field is validated independently, with invalid fields omitted and reported in `warnings`.
pub(crate) fn prepare(
    saved: &Saved,
    request: &LaunchPlacementRequest,
) -> Result<LaunchPlacement, Arc<Vec<u8>>> {
    if request.settings_revision != saved.revision {
        return Err(settings::error(
            "launch_settings_changed",
            "launch settings revision changed",
        ));
    }
    let defaults = saved.settings.get("game_mode");
    let profile = match request.profile_id.as_deref() {
        None => None,
        Some(id) => {
            let mut matches = defaults
                .and_then(|v| v.get("games"))
                .and_then(Value::as_array)
                .into_iter()
                .flatten()
                .filter(|v| v.get("id").and_then(Value::as_str) == Some(id));
            let first = matches.next();
            if first.is_none() || matches.next().is_some() {
                return Err(settings::error(
                    "invalid_launch_profile",
                    "launch profile must identify exactly one stored profile",
                ));
            }
            first
        }
    };
    let mut warnings = Vec::new();
    let affinity = match affinity(select(defaults, profile, "affinity")) {
        Ok(value) => value,
        Err(()) => {
            warnings.push("invalid_affinity");
            None
        }
    };
    let nice = match nice(select(defaults, profile, "nice")) {
        Ok(value) => value,
        Err(()) => {
            warnings.push("invalid_nice");
            None
        }
    };
    Ok(LaunchPlacement {
        affinity,
        nice,
        warnings,
    })
}

/// Select a profile field, falling back independently to its matching default.
///
/// Missing fields and the string `inherit` use the default. Other present values, including null
/// or `disabled`, are returned for the field validator to interpret.
fn select<'a>(
    defaults: Option<&'a Value>,
    profile: Option<&'a Value>,
    key: &str,
) -> Option<&'a Value> {
    let value = profile.and_then(|v| v.get(key));
    if value.is_none() || value.and_then(Value::as_str) == Some("inherit") {
        defaults.and_then(|v| v.get(key))
    } else {
        value
    }
}

/// Determine whether a policy value represents no launch setting.
///
/// Missing values, null, whitespace-only strings, `disabled`, and `inherit` are absent policies.
fn disabled(value: Option<&Value>) -> bool {
    match value {
        None | Some(Value::Null) => true,
        Some(Value::String(s)) => s.trim().is_empty() || s == "disabled" || s == "inherit",
        _ => false,
    }
}

/// Parse a comma-separated CPU list into sorted, unique Linux CPU IDs.
///
/// Each ID must be an unsigned decimal value representable by `u16`. Inclusive ranges expand into
/// the same sorted, de-duplicated result, and malformed or descending ranges return an error.
/// A difference vector records range boundaries, then scans from CPU 0 through the highest
/// requested endpoint. Its size therefore depends on that endpoint, bounded by `u16`.
fn affinity(value: Option<&Value>) -> Result<Option<Vec<u16>>, ()> {
    if disabled(value) {
        return Ok(None);
    }
    let raw = value.and_then(Value::as_str).ok_or(())?;
    let mut changes = Vec::<i64>::new();
    for part in raw.split(',') {
        let mut ends = part.trim().split('-');
        let start = cpu_id(ends.next().ok_or(())?)?;
        let end = match ends.next() {
            Some(end) => cpu_id(end)?,
            None => start,
        };
        if ends.next().is_some() || start > end {
            return Err(());
        }
        let boundary = usize::from(end) + 1;
        if boundary >= changes.len() {
            changes.resize(boundary + 1, 0);
        }
        changes[usize::from(start)] += 1;
        changes[boundary] -= 1;
    }
    // The last boundary is where the highest requested range ends, past its last CPU.
    changes.pop();
    let mut coverage = 0_i64;
    let cpus = changes
        .into_iter()
        .enumerate()
        .filter_map(|(cpu, delta)| {
            coverage += delta;
            (coverage > 0).then_some(cpu as u16)
        })
        .collect();
    Ok(Some(cpus))
}

/// Parse one unsigned decimal CPU ID after trimming surrounding whitespace.
///
/// Signs, empty endpoints, non-decimal digits, and integer overflow are rejected.
fn cpu_id(raw: &str) -> Result<u16, ()> {
    let raw = raw.trim();
    if raw.is_empty() || !raw.bytes().all(|b| b.is_ascii_digit()) {
        return Err(());
    }
    raw.parse().map_err(|_| ())
}

/// Parse a legacy absolute nice integer or a tagged absolute/offset policy.
///
/// Absolute levels and optional offset bounds use the Linux -20 through 19 range. Offsets retain
/// the full i32 range, default their bounds to -15 and 19, and require the floor not to exceed the
/// ceiling.
fn nice(value: Option<&Value>) -> Result<Option<Nice>, ()> {
    if disabled(value) {
        return Ok(None);
    }
    let value = value.ok_or(())?;
    let policy = if value.is_number() {
        Nice::Absolute {
            value: nice_level(value)?,
        }
    } else {
        let object = value.as_object().ok_or(())?;
        match object
            .get("type")
            .map(Value::as_str)
            .unwrap_or(Some("absolute"))
        {
            Some("absolute") => Nice::Absolute {
                value: nice_level(object.get("value").ok_or(())?)?,
            },
            Some("offset") => {
                let offset = object
                    .get("offset")
                    .and_then(Value::as_i64)
                    .and_then(|v| i32::try_from(v).ok())
                    .ok_or(())?;
                let floor = object
                    .get("floor")
                    .map(nice_level)
                    .transpose()?
                    .unwrap_or(-15);
                let ceiling = object
                    .get("ceiling")
                    .map(nice_level)
                    .transpose()?
                    .unwrap_or(19);
                if floor > ceiling {
                    return Err(());
                }
                Nice::Offset {
                    offset,
                    floor,
                    ceiling,
                }
            }
            _ => return Err(()),
        }
    };
    Ok(Some(policy))
}

/// Parse an integer in Linux's -20 through 19 nice range.
///
/// JSON booleans and floating-point values are rejected even when numerically equivalent to an
/// integer.
fn nice_level(value: &Value) -> Result<i32, ()> {
    value
        .as_i64()
        .filter(|v| (-20..=19).contains(v))
        .map(|v| v as i32)
        .ok_or(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    /// Build a sparse committed snapshot to check resolution without filesystem setup.
    fn saved(game_mode: Value) -> Saved {
        serde_json::from_value(json!({"version":1,"revision":7,"settings":{"game_mode":game_mode}}))
            .unwrap()
    }

    /// Build a request fixture bound to the test snapshot's revision.
    fn request(id: Option<&str>) -> LaunchPlacementRequest {
        LaunchPlacementRequest {
            settings_revision: 7,
            profile_id: id.map(str::to_owned),
        }
    }

    /// Check sparse output and rejection of malformed request fields.
    #[test]
    fn sparse_defaults_and_strict_request() {
        assert_eq!(
            serde_json::to_value(prepare(&saved(json!({})), &request(None)).unwrap()).unwrap(),
            json!({"affinity":null,"nice":null,"warnings":[]})
        );
        assert!(serde_json::from_value::<LaunchPlacementRequest>(
            json!({"settings_revision":7,"argv":[]})
        )
        .is_err());
        assert!(serde_json::from_value::<LaunchPlacementRequest>(
            json!({"settings_revision":7,"profile_id":1})
        )
        .is_err());
    }

    /// Check stale revisions and profile IDs that do not identify exactly one stored profile.
    #[test]
    fn revision_and_exact_profile_match() {
        let state = saved(json!({"games":[{"id":"x","name":"Other"},{"id":"x"}]}));
        assert!(prepare(&state, &request(Some("x"))).is_err());
        assert!(prepare(&state, &request(Some("Other"))).is_err());
        let mut req = request(None);
        req.settings_revision = 6;
        let error: Value = serde_json::from_slice(&prepare(&state, &req).unwrap_err()).unwrap();
        assert_eq!(error["code"], "launch_settings_changed");
    }

    /// Check independent default inheritance and explicit policy disabling.
    #[test]
    fn independent_profile_inheritance_and_disabling() {
        let state = saved(json!({"affinity":"3,1-2,2", "nice":-4,
            "games":[{"id":"a","affinity":"inherit","nice":"disabled"},
                     {"id":"b","affinity":null,"nice":{"value":5}}]}));
        let a = prepare(&state, &request(Some("a"))).unwrap();
        assert_eq!(a.affinity, Some(vec![1, 2, 3]));
        assert_eq!(a.nice, None);
        let b = prepare(&state, &request(Some("b"))).unwrap();
        assert_eq!(b.affinity, None);
        assert_eq!(b.nice, Some(Nice::Absolute { value: 5 }));
    }

    /// Check that one invalid field warns independently while its valid sibling is retained.
    #[test]
    fn invalid_fields_warn_independently() {
        let result = prepare(
            &saved(json!({"affinity":"65536", "nice":-20})),
            &request(None),
        )
        .unwrap();
        assert_eq!(result.warnings, vec!["invalid_affinity"]);
        assert_eq!(result.nice, Some(Nice::Absolute { value: -20 }));
        let result = prepare(
            &saved(json!({"affinity":"0", "nice":{"type":"offset","offset":true}})),
            &request(None),
        )
        .unwrap();
        assert_eq!(result.affinity, Some(vec![0]));
        assert_eq!(result.warnings, vec!["invalid_nice"]);
    }

    /// Check CPU list bounds, ordering inputs, malformed ranges, and absent values.
    #[test]
    fn bounded_cpu_lists() {
        for invalid in ["-1", "1-0", "0,,1", "1-2-3", "+1", "1.0", "1-65536"] {
            assert!(affinity(Some(&json!(invalid))).is_err(), "{invalid}");
        }
        assert_eq!(
            affinity(Some(&json!("0-65535"))).unwrap().unwrap().len(),
            65536
        );
        for empty in [Value::Null, json!(""), json!("disabled")] {
            assert_eq!(affinity(Some(&empty)).unwrap(), None);
        }
    }

    /// Check repeated overlapping ranges, endpoint whitespace, and sorted unique output.
    #[test]
    fn repeated_wide_overlaps_and_endpoint_whitespace() {
        let raw = format!("{} 0 , 65535 ", " 1 - 65534 ,".repeat(20_000));
        let cpus = affinity(Some(&json!(raw))).unwrap().unwrap();
        assert_eq!(cpus.len(), 65536);
        assert_eq!(cpus.first(), Some(&0));
        assert_eq!(cpus.last(), Some(&65535));
        assert!(cpus.windows(2).all(|pair| pair[0] < pair[1]));
        assert_eq!(
            affinity(Some(&json!(" 3 - 4 , 1 - 2 , 2 - 3 "))).unwrap(),
            Some(vec![1, 2, 3, 4])
        );
    }

    /// Check nice level bounds, offset defaults and bounds, and serialized policy tags.
    #[test]
    fn nice_ranges_offsets_and_wire_tags() {
        assert_eq!(
            serde_json::to_value(nice(Some(&json!({"type":"offset","offset":i32::MAX}))).unwrap())
                .unwrap(),
            json!({"type":"offset","offset":i32::MAX,"floor":-15,"ceiling":19})
        );
        for invalid in [
            json!(-21),
            json!(20),
            json!(true),
            json!(1.0),
            json!({"type":"offset","offset":0,"floor":10,"ceiling":0}),
            json!({"type":"offset","offset":0,"floor":-21}),
            json!({"type":"unknown","value":0}),
        ] {
            assert!(nice(Some(&invalid)).is_err(), "{invalid}");
        }
    }
}
