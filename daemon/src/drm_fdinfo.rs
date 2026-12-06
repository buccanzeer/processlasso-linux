//! Bounded, stateless DRM fdinfo decoding for PLL-STATUS-001.
//!
//! Follows the kernel DRM usage-stats ABI with resident accounting, AMD alias fallback,
//! and paired cycles before engine time.
//!
//! # Boundaries
//!
//! Accepts bounded fdinfo bytes and returns typed counters. Process access and interval history
//! belong to the transport and runtime.

use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, BTreeSet};
use std::io;

/// Maximum complete ASCII fdinfo record accepted for PLL-STATUS-001.
pub const MAX_FDINFO_BYTES: usize = 65_536;
/// Bounds on distinct DRM fields and metric identifiers in one record.
const MAX_FIELDS: usize = 512;
const MAX_NAMES: usize = 128;
const MAX_NAME_BYTES: usize = 128;

/// One normalized engine counter; `total_cycles` selects the GPU clock domain.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct DrmEngine {
    pub name: String,
    pub busy: u64,
    pub total_cycles: Option<u64>,
    pub capacity: u64,
}

/// Sanitized PCI/client identity and optional counters (PLL-STATUS-001).
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct DrmClient {
    pub device: String,
    pub client_id: u64,
    pub memory: Option<u64>,
    pub engines: Vec<DrmEngine>,
    /// Unpaired cycles without an ns fallback suppress utilization aggregation.
    pub utilization_incomplete: bool,
}

impl DrmClient {
    /// Validate received normalized data; counters are bounded unsigned integers.
    pub fn valid(&self) -> bool {
        canonical_device(&self.device)
            && self.engines.len() <= MAX_NAMES
            && self
                .engines
                .iter()
                .all(|engine| valid_name(&engine.name) && engine.capacity > 0)
            && self
                .engines
                .iter()
                .map(|engine| &engine.name)
                .collect::<BTreeSet<_>>()
                .len()
                == self.engines.len()
    }
}

/// Return `InvalidData` for malformed supported records or exceeded bounds.
fn invalid() -> io::Error {
    io::Error::new(
        io::ErrorKind::InvalidData,
        "invalid or oversized DRM fdinfo",
    )
}

/// Check the lowercase PCI address shape used to deduplicate clients.
fn canonical_device(value: &str) -> bool {
    value.len() == 12
        && value.bytes().enumerate().all(|(index, byte)| match index {
            4 | 7 => byte == b':',
            10 => byte == b'.',
            11 => (b'0'..=b'7').contains(&byte),
            _ => byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte),
        })
}

/// Accept bounded printable ABI metric identifiers without the key delimiter.
fn valid_name(name: &str) -> bool {
    !name.is_empty()
        && name.len() <= MAX_NAME_BYTES
        && name
            .bytes()
            .all(|byte| byte.is_ascii_graphic() && byte != b':')
}

/// Decode an unsigned decimal and an allowed unit with checked scaling.
fn number(value: &str, units: &[(&str, u64)]) -> io::Result<u64> {
    let mut words = value.split_ascii_whitespace();
    let digits = words.next().ok_or_else(invalid)?;
    if !digits.bytes().all(|byte| byte.is_ascii_digit()) {
        return Err(invalid());
    }
    let unit = words.next().unwrap_or("");
    if words.next().is_some() {
        return Err(invalid());
    }
    let scale = units
        .iter()
        .find(|(allowed, _)| *allowed == unit)
        .ok_or_else(invalid)?
        .1;
    digits
        .parse::<u64>()
        .map_err(|_| invalid())?
        .checked_mul(scale)
        .ok_or_else(invalid)
}

/// Decode one complete fdinfo record; unsupported drivers/PCI identities return `None`.
/// PLL-STATUS-001 keeps only normalized counters, with no I/O or interval history.
pub fn parse_fdinfo(bytes: &[u8]) -> io::Result<Option<DrmClient>> {
    if bytes.len() > MAX_FDINFO_BYTES || !bytes.is_ascii() {
        return Err(invalid());
    }
    let text = std::str::from_utf8(bytes).map_err(|_| invalid())?;
    let mut fields = BTreeMap::new();
    for line in text.lines() {
        if let Some((key, value)) = line.split_once(':') {
            if key.starts_with("drm-")
                && (fields.insert(key, value.trim()).is_some() || fields.len() > MAX_FIELDS)
            {
                return Err(invalid());
            }
        }
    }
    let driver = match fields.get("drm-driver").copied() {
        Some(driver @ ("amdgpu" | "i915" | "xe")) => driver,
        _ => return Ok(None),
    };
    let device = fields
        .get("drm-pdev")
        .copied()
        .unwrap_or("")
        .to_ascii_lowercase();
    if !canonical_device(&device) {
        return Ok(None);
    }
    let plain = &[("", 1)];
    let client_id = number(fields.get("drm-client-id").copied().unwrap_or(""), plain)?;
    let memory_units = &[("", 1), ("bytes", 1), ("KiB", 1024), ("MiB", 1_048_576)];
    let mut resident = BTreeMap::new();
    let mut legacy = BTreeMap::new();
    let mut ns = BTreeMap::new();
    let mut cycles = BTreeMap::new();
    let mut totals = BTreeMap::new();
    let mut capacities = BTreeMap::new();
    let mut names = BTreeSet::new();
    for (key, value) in fields {
        // Match capacity before engine: the former shares the latter's prefix.
        let (name, destination, units) = if let Some(name) = key.strip_prefix("drm-resident-") {
            (name, &mut resident, memory_units.as_slice())
        } else if let Some(name) = key.strip_prefix("drm-memory-") {
            (name, &mut legacy, memory_units.as_slice())
        } else if let Some(name) = key.strip_prefix("drm-engine-capacity-") {
            (name, &mut capacities, plain.as_slice())
        } else if let Some(name) = key.strip_prefix("drm-engine-") {
            (name, &mut ns, &[("ns", 1)][..])
        } else if let Some(name) = key.strip_prefix("drm-total-cycles-") {
            (name, &mut totals, plain.as_slice())
        } else if let Some(name) = key.strip_prefix("drm-cycles-") {
            (name, &mut cycles, plain.as_slice())
        } else {
            continue;
        };
        if !valid_name(name) {
            return Err(invalid());
        }
        names.insert(name);
        if names.len() > MAX_NAMES {
            return Err(invalid());
        }
        let counter = number(value, units)?;
        if key.starts_with("drm-engine-capacity-") && counter == 0 {
            return Err(invalid());
        }
        destination.insert(name.to_owned(), counter);
    }
    // Resident wins per AMD region; summing overlapping total/shared/active is avoided.
    if driver == "amdgpu" {
        for (name, value) in legacy {
            resident.entry(name).or_insert(value);
        }
    }
    let memory = if resident.is_empty() {
        None
    } else {
        Some(resident.values().try_fold(0u64, |sum, value| {
            sum.checked_add(*value).ok_or_else(invalid)
        })?)
    };
    let mut normalized: BTreeMap<String, (u64, Option<u64>)> = ns
        .into_iter()
        .map(|(name, busy)| (name, (busy, None)))
        .collect();
    let mut utilization_incomplete = false;
    for (name, busy) in cycles {
        if let Some(total) = totals.get(&name) {
            normalized.insert(name, (busy, Some(*total)));
        } else if !normalized.contains_key(&name) {
            utilization_incomplete = true;
        }
    }
    let engines = normalized
        .into_iter()
        .map(|(name, (busy, total_cycles))| {
            let capacity = capacities.get(&name).copied().unwrap_or(1);
            DrmEngine {
                name,
                busy,
                total_cycles,
                capacity,
            }
        })
        .collect();
    Ok(Some(DrmClient {
        device,
        client_id,
        memory,
        engines,
        utilization_incomplete,
    }))
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Build one accepted PCI fixture with caller-supplied driver and metrics.
    fn record(driver: &str, extra: &str) -> Vec<u8> {
        format!("drm-driver: {driver}\ndrm-pdev: 0000:AB:00.0\ndrm-client-id: 7\n{extra}")
            .into_bytes()
    }

    /// Verify per-region AMD alias precedence, units, zero, and resident-only policy.
    #[test]
    fn resident_aliases_and_ignored_overlapping_metrics() {
        let input = record("amdgpu", "drm-resident-vram: 2 MiB\ndrm-memory-vram: 9 MiB\ndrm-memory-gtt: 3 KiB\ndrm-resident-cpu: 7\ndrm-total-vram: bad\ndrm-active-vram: 2 MiB\ndrm-shared-vram: 1 MiB\n");
        let client = parse_fdinfo(&input).unwrap().unwrap();
        assert_eq!(client.device, "0000:ab:00.0");
        assert_eq!(client.client_id, 7);
        assert_eq!(client.memory, Some(2 * 1_048_576 + 3 * 1024 + 7));
        assert!(client.valid());
        for driver in ["i915", "xe"] {
            assert_eq!(
                parse_fdinfo(&record(driver, "drm-memory-system: 4\n"))
                    .unwrap()
                    .unwrap()
                    .memory,
                None
            );
            assert_eq!(
                parse_fdinfo(&record(driver, "drm-resident-system: 0\n"))
                    .unwrap()
                    .unwrap()
                    .memory,
                Some(0)
            );
        }
    }

    /// Verify GPU-clock precedence, ns fallback, and missing-counter completeness.
    #[test]
    fn cycles_take_precedence_and_missing_pairs_use_ns_or_mark_incomplete() {
        let client = parse_fdinfo(&record("xe", "drm-engine-ccs: 80 ns\ndrm-cycles-ccs: 10\ndrm-total-cycles-ccs: 100\ndrm-engine-capacity-ccs: 4\ndrm-cycles-copy: 5\ndrm-engine-copy: 20 ns\ndrm-cycles-other: 9\n")).unwrap().unwrap();
        assert_eq!(
            client.engines,
            vec![
                DrmEngine {
                    name: "ccs".into(),
                    busy: 10,
                    total_cycles: Some(100),
                    capacity: 4
                },
                DrmEngine {
                    name: "copy".into(),
                    busy: 20,
                    total_cycles: None,
                    capacity: 1
                },
            ]
        );
        assert!(client.utilization_incomplete);
        let fallback = parse_fdinfo(&record(
            "xe",
            "drm-cycles-copy: 5\ndrm-engine-copy: 20 ns\n",
        ))
        .unwrap()
        .unwrap();
        assert!(!fallback.utilization_incomplete);
        let empty = parse_fdinfo(&record(
            "amdgpu",
            "drm-total-cycles-alone: 100\ndrm-engine-capacity-alone: 2\n",
        ))
        .unwrap()
        .unwrap();
        assert!(empty.engines.is_empty());
        assert!(!empty.utilization_incomplete);
    }

    /// Verify unsupported drivers and non-PCI identities remain unavailable.
    #[test]
    fn unsupported_identity_returns_none() {
        assert_eq!(
            parse_fdinfo(&record("nvidia", "drm-engine-copy: broken\n")).unwrap(),
            None
        );
        for device in ["", "0000:01:00.8", "0000:01:00", "00000:01:00.0"] {
            let text = format!("drm-driver: xe\ndrm-pdev: {device}\ndrm-client-id: 1\n");
            assert_eq!(parse_fdinfo(text.as_bytes()).unwrap(), None);
        }
        assert_eq!(parse_fdinfo(b"pos: 0\n").unwrap(), None);
    }

    /// Verify invalid counters, identifiers, capacities, and repeated keys fail closed.
    #[test]
    fn malformed_known_counters_and_duplicates_are_errors() {
        for extra in [
            "drm-resident-vram: -1",
            "drm-engine-render: 4 ms",
            "drm-resident-vram: 3 GB",
            "drm-engine-capacity-render: 0",
            "drm-client-id: 2",
            "drm-engine-: 1 ns",
            "drm-engine-bad name: 1 ns",
            "drm-cycles-x: +1",
            "drm-cycles-x: 1 2",
            "drm-memory-vram: invalid",
        ] {
            assert_eq!(
                parse_fdinfo(&record("i915", extra)).unwrap_err().kind(),
                io::ErrorKind::InvalidData,
                "{extra}"
            );
        }
        assert!(parse_fdinfo(b"drm-driver: xe\ndrm-pdev: 0000:01:00.0\n").is_err());
        assert!(parse_fdinfo(b"drm-unknown: 1\ndrm-unknown: 2\n").is_err());
        assert!(parse_fdinfo(&record("xe", "drm-client-id: 18446744073709551616")).is_err());
    }

    /// Verify arithmetic, ASCII, record, field, and identifier bounds.
    #[test]
    fn overflow_and_record_limits_reject_entire_record() {
        for extra in [
            "drm-resident-vram: 18446744073709551615 KiB",
            "drm-resident-a: 18446744073709551615\ndrm-resident-b: 1",
            "drm-engine-x: 18446744073709551616 ns",
        ] {
            assert!(parse_fdinfo(&record("amdgpu", extra)).is_err());
        }
        assert!(parse_fdinfo(&vec![b' '; MAX_FDINFO_BYTES + 1]).is_err());
        assert_eq!(parse_fdinfo(&vec![b' '; MAX_FDINFO_BYTES]).unwrap(), None);
        assert!(parse_fdinfo(b"\xff").is_err());
        let too_many = (0..=MAX_NAMES)
            .map(|i| format!("drm-engine-e{i}: 1 ns\n"))
            .collect::<String>();
        assert!(parse_fdinfo(&record("xe", &too_many)).is_err());
        let too_many_fields = (0..=MAX_FIELDS)
            .map(|i| format!("drm-unknown-{i}: 0\n"))
            .collect::<String>();
        assert!(parse_fdinfo(too_many_fields.as_bytes()).is_err());
        let long_name = format!("drm-engine-{}: 1 ns", "e".repeat(MAX_NAME_BYTES + 1));
        assert!(parse_fdinfo(&record("xe", &long_name)).is_err());
    }

    /// Verify the wire round trip and structural validation of received client data.
    #[test]
    fn received_client_validation_and_serde_roundtrip() {
        let client = parse_fdinfo(&record("i915", "drm-engine-render: 4 ns\n"))
            .unwrap()
            .unwrap();
        let encoded = serde_json::to_vec(&client).unwrap();
        let decoded: DrmClient = serde_json::from_slice(&encoded).unwrap();
        assert_eq!(client, decoded);
        assert!(decoded.valid());
        let mut bad = client.clone();
        bad.device = "0000:AB:00.0".into();
        assert!(!bad.valid());
        bad = client.clone();
        bad.engines[0].capacity = 0;
        assert!(!bad.valid());
        bad = client.clone();
        bad.engines.push(bad.engines[0].clone());
        assert!(!bad.valid());
        for name in ["", "bad name", "bad:name", "bad\0name", "船"] {
            bad = client.clone();
            bad.engines[0].name = name.into();
            assert!(!bad.valid());
        }
        bad = client.clone();
        bad.engines[0].name = "a".repeat(MAX_NAME_BYTES + 1);
        assert!(!bad.valid());
        bad = client;
        bad.engines = (0..=MAX_NAMES)
            .map(|i| DrmEngine {
                name: format!("e{i}"),
                busy: 0,
                total_cycles: None,
                capacity: 1,
            })
            .collect();
        assert!(!bad.valid());
    }
}
