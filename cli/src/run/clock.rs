//! UTC time as bin/mainbus writes and reads it with date(1), from the
//! system clock and the civil calendar, no crate.

use std::time::{SystemTime, UNIX_EPOCH};

/// Seconds and microseconds since the epoch.
pub fn now() -> (i64, u32) {
    let d = SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default();
    (d.as_secs() as i64, d.subsec_micros())
}

/// Year, month, day of a day count since 1970-01-01 (H. Hinnant's
/// civil_from_days).
fn civil(days: i64) -> (i64, u32, u32) {
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097);
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = (doy - (153 * mp + 2) / 5 + 1) as u32;
    let m = if mp < 10 { mp + 3 } else { mp - 9 } as u32;
    (yoe + era * 400 + i64::from(m <= 2), m, d)
}

/// Days since 1970-01-01 of a civil date (days_from_civil).
fn days(y: i64, m: u32, d: u32) -> i64 {
    let y = if m <= 2 { y - 1 } else { y };
    let era = y.div_euclid(400);
    let yoe = y.rem_euclid(400);
    let m = i64::from(m);
    let doy = (153 * (if m > 2 { m - 3 } else { m + 9 }) + 2) / 5 + i64::from(d) - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146_097 + doe - 719_468
}

fn parts(secs: i64) -> (i64, u32, u32, i64, i64, i64) {
    let (y, m, d) = civil(secs.div_euclid(86_400));
    let s = secs.rem_euclid(86_400);
    (y, m, d, s / 3600, s / 60 % 60, s % 60)
}

/// `date -u +%FT%TZ`.
pub fn seconds(secs: i64) -> String {
    let (y, m, d, hh, mm, ss) = parts(secs);
    format!("{y:04}-{m:02}-{d:02}T{hh:02}:{mm:02}:{ss:02}Z")
}

/// `date -u +%Y-%m-%dT%H:%M:%S.%6NZ`, the Lease's MicroTime.
pub fn micro(secs: i64, micros: u32) -> String {
    let (y, m, d, hh, mm, ss) = parts(secs);
    format!("{y:04}-{m:02}-{d:02}T{hh:02}:{mm:02}:{ss:02}.{micros:06}Z")
}

/// `date -u +%Y%m%dT%H%M%SZ`, in a log file's name.
pub fn compact(secs: i64) -> String {
    let (y, m, d, hh, mm, ss) = parts(secs);
    format!("{y:04}{m:02}{d:02}T{hh:02}{mm:02}{ss:02}Z")
}

fn number(s: &str) -> Option<i64> {
    if s.is_empty() || !s.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    s.parse().ok()
}

fn fixed_number(s: &str, len: usize) -> Option<i64> {
    if s.len() != len {
        return None;
    }
    number(s)
}

/// The seconds since the epoch of an RFC 3339 time as the API server
/// writes a Lease's (2026-11-25T10:00:00.123456Z, or with an offset); None
/// for anything else, which the Lease's age then takes as the epoch.
pub fn parse(s: &str) -> Option<i64> {
    let (date, rest) = s.split_once(['T', 't', ' '])?;
    let mut d = date.split('-');
    let (y, m, day) = (fixed_number(d.next()?, 4)?, fixed_number(d.next()?, 2)?, fixed_number(d.next()?, 2)?);
    if d.next().is_some() || !(1..=12).contains(&m) || !(1..=31).contains(&day) {
        return None;
    }
    let (clock, offset) = if let Some(c) = rest.strip_suffix(['Z', 'z']) {
        (c, 0)
    } else {
        let at = rest.rfind(['+', '-'])?;
        let (c, o) = rest.split_at(at);
        let sign = if o.starts_with('-') { -1 } else { 1 };
        let (oh, om) = o[1..].split_once(':')?;
        let (oh, om) = (fixed_number(oh, 2)?, fixed_number(om, 2)?);
        if oh > 23 || om > 59 {
            return None;
        }
        (c, sign * (oh * 3600 + om * 60))
    };
    let clock = match clock.split_once('.') {
        Some((c, frac)) if !frac.is_empty() && frac.bytes().all(|b| b.is_ascii_digit()) => c,
        Some(_) => return None,
        None => clock,
    };
    let mut t = clock.split(':');
    let (hh, mm, ss) = (fixed_number(t.next()?, 2)?, fixed_number(t.next()?, 2)?, fixed_number(t.next()?, 2)?);
    if t.next().is_some() || hh > 23 || mm > 59 || ss > 60 {
        return None;
    }
    days(y, m as u32, day as u32).checked_mul(86_400)?.checked_add(hh * 3600 + mm * 60 + ss)?.checked_sub(offset)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn formats() {
        // 2026-11-25T09:08:07Z, as date -u -d @1795597687 prints it.
        let t = 1_795_597_687;
        assert_eq!(seconds(t), "2026-11-25T09:08:07Z");
        assert_eq!(micro(t, 42), "2026-11-25T09:08:07.000042Z");
        assert_eq!(compact(t), "20261125T090807Z");
        assert_eq!(seconds(0), "1970-01-01T00:00:00Z");
        assert_eq!(seconds(951_782_400), "2000-02-29T00:00:00Z");
    }

    #[test]
    fn parses() {
        assert_eq!(parse("2026-11-25T09:08:07.000042Z"), Some(1_795_597_687));
        assert_eq!(parse("2026-11-25T09:08:07Z"), Some(1_795_597_687));
        assert_eq!(parse("2026-11-25T10:08:07+01:00"), Some(1_795_597_687));
        assert_eq!(parse("2000-02-29T00:00:00.000000Z"), Some(951_782_400));
        assert_eq!(parse("2026-11-25T09:08:07.1234567890123456789012345Z"), Some(1_795_597_687));
        for bad in [
            "",
            "yesterday",
            "2026-13-01T00:00:00Z",
            "2026-11-25",
            "2026-11-25T09:08Z",
            "2026-11-25T09:08:07+999999999999999999:00",
            "2026-11-25T09:08:07+24:00",
            "2026-11-25T09:08:07-00:60",
            "2026-11-25T09:08:07+99:99",
            "999999-1-1T00:00:00Z",
            "2026-11-25T9:08:07Z",
            "2026-11-25T09:08:07+1:00",
            "2026-11-25T09:08:07.Z",
            "2026-11-25T09:08:07.12xZ",
        ] {
            assert_eq!(parse(bad), None, "{bad}");
        }
        let (s, us) = now();
        assert_eq!(parse(&micro(s, us)), Some(s));
    }
}
