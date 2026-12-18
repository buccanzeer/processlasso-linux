//! Parse CPU lists for launch placement and saved process policies.

/// A u16 CPU space can have at most this many disjoint, nonadjacent ranges.
pub(crate) const MAX_CPU_RANGES: usize = 32_768;

/// Require normalized nonempty CPU ranges for recovery records and helper requests.
pub(crate) fn canonical_cpu_ranges(ranges: &[(u16, u16)]) -> bool {
    !ranges.is_empty()
        && ranges.len() <= MAX_CPU_RANGES
        && ranges.iter().all(|(first, last)| first <= last)
        && ranges
            .windows(2)
            .all(|pair| u32::from(pair[0].1) + 1 < u32::from(pair[1].0))
}

/// Parse decimal CPU IDs and inclusive ranges, returning sorted disjoint ranges.
///
/// Endpoints fit u16. Normalizing intervals before expansion keeps a compact broad
/// mask cheap to compile and avoids repeated work for overlaps.
pub fn parse_cpu_ranges(raw: &str) -> Option<Vec<(u16, u16)>> {
    let mut ranges = Vec::new();
    for part in raw.split(',') {
        let mut ends = part.trim().split('-');
        let first = cpu_id(ends.next()?)?;
        let last = match ends.next() {
            Some(end) => cpu_id(end)?,
            None => first,
        };
        if ends.next().is_some() || first > last {
            return None;
        }
        ranges.push((first, last));
    }
    normalize_cpu_ranges(&mut ranges);
    Some(ranges)
}

/// Sort and merge inclusive ranges in place into a canonical disjoint, nonadjacent list.
///
/// Ranges may overlap or repeat, which lets callers union several masks by appending all of their
/// ranges and normalizing once. Empty input leaves an empty list.
pub(crate) fn normalize_cpu_ranges(ranges: &mut Vec<(u16, u16)>) {
    ranges.sort_unstable();
    let source = std::mem::take(ranges);
    let mut merged: Vec<(u16, u16)> = Vec::with_capacity(source.len());
    for (first, last) in source {
        if let Some((_, previous_end)) = merged.last_mut() {
            if u32::from(first) <= u32::from(*previous_end) + 1 {
                *previous_end = (*previous_end).max(last);
                continue;
            }
        }
        merged.push((first, last));
    }
    *ranges = merged;
}

/// Expand the normalized ranges only for callers that need individual CPU IDs.
pub fn parse_cpu_list(raw: &str) -> Option<Vec<u16>> {
    Some(
        parse_cpu_ranges(raw)?
            .into_iter()
            .flat_map(|(first, last)| first..=last)
            .collect(),
    )
}

/// Parse one unsigned decimal CPU ID with optional surrounding whitespace.
fn cpu_id(raw: &str) -> Option<u16> {
    let raw = raw.trim();
    if raw.is_empty() || !raw.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    raw.parse().ok()
}

/// Format inclusive CPU ranges as compact PLL-STATUS-001 cpulist text.
///
/// The caller supplies normalized ranges, which are emitted in order as comma-separated IDs or
/// inclusive `first-last` ranges.
pub(crate) fn format_cpu_ranges(ranges: &[(u16, u16)]) -> String {
    ranges
        .iter()
        .map(|(first, last)| {
            if first == last {
                first.to_string()
            } else {
                format!("{first}-{last}")
            }
        })
        .collect::<Vec<_>>()
        .join(",")
}
