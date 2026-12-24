//! Dates in UTC, from Unix time: the few formats MainBus writes (log
//! lines, the HTTP Date header, the leavers' dates) and the RFC 3339 times
//! the Kubernetes API writes (the backups pages). Written here instead of a
//! date crate: the arithmetic is Howard Hinnant's days_from_civil and
//! civil_from_days, exact for the proleptic Gregorian calendar.

use std::time::{SystemTime, UNIX_EPOCH};

/// Seconds since the Unix epoch, now.
pub fn now_unix() -> i64 {
    unix(SystemTime::now()).0
}

/// Seconds and nanoseconds since the Unix epoch.
pub fn unix(t: SystemTime) -> (i64, u32) {
    match t.duration_since(UNIX_EPOCH) {
        Ok(d) => (d.as_secs() as i64, d.subsec_nanos()),
        // Before 1970: only a broken clock gets here.
        Err(_) => (0, 0),
    }
}

/// Year, month (1 to 12) and day (1 to 31) of a day counted from 1970-01-01.
pub fn civil_from_days(z: i64) -> (i64, u32, u32) {
    let z = z + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097);
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let y = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = (doy - (153 * mp + 2) / 5 + 1) as u32;
    let m = if mp < 10 { mp + 3 } else { mp - 9 } as u32;
    (if m <= 2 { y + 1 } else { y }, m, d)
}

/// The day counted from 1970-01-01 of a date.
pub fn days_from_civil(y: i64, m: u32, d: u32) -> i64 {
    let y = if m <= 2 { y - 1 } else { y };
    let era = y.div_euclid(400);
    let yoe = y.rem_euclid(400);
    let mp = if m > 2 { m - 3 } else { m + 9 } as i64;
    let doy = (153 * mp + 2) / 5 + d as i64 - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146_097 + doe - 719_468
}

/// 2006-01-02 of a Unix time, days later.
pub fn date(unix: i64, add_days: i64) -> String {
    let (y, m, d) = civil_from_days(unix.div_euclid(86_400) + add_days);
    format!("{y:04}-{m:02}-{d:02}")
}

/// RFC 3339 with nanoseconds, trailing zeros cut, as Go's log/slog JSON
/// handler writes the time (time.RFC3339Nano) in a pod, whose zone is UTC:
/// 2006-01-02T15:04:05.999999999Z.
pub fn rfc3339_nano(t: SystemTime) -> String {
    let (secs, nanos) = unix(t);
    let (y, m, d) = civil_from_days(secs.div_euclid(86_400));
    let s = secs.rem_euclid(86_400);
    let frac = if nanos == 0 { String::new() } else { format!(".{nanos:09}").trim_end_matches('0').to_string() };
    format!("{y:04}-{m:02}-{d:02}T{:02}:{:02}:{:02}{frac}Z", s / 3600, s / 60 % 60, s % 60)
}

/// The HTTP Date header (RFC 9110, IMF-fixdate): Mon, 02 Jan 2006 15:04:05 GMT.
pub fn http_date(t: SystemTime) -> String {
    const DAYS: [&str; 7] = ["Thu", "Fri", "Sat", "Sun", "Mon", "Tue", "Wed"];
    const MONTHS: [&str; 12] = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
    let (secs, _) = unix(t);
    let days = secs.div_euclid(86_400);
    let (y, m, d) = civil_from_days(days);
    let s = secs.rem_euclid(86_400);
    format!(
        "{}, {d:02} {} {y:04} {:02}:{:02}:{:02} GMT",
        DAYS[days.rem_euclid(7) as usize],
        MONTHS[m as usize - 1],
        s / 3600,
        s / 60 % 60,
        s % 60
    )
}

/// RFC 3339 in seconds, UTC: 2026-12-09T10:15:00Z, as the Kubernetes API
/// writes its times and as CloudNativePG reads a recovery target.
pub fn rfc3339(unix: i64) -> String {
    let (y, m, d) = civil_from_days(unix.div_euclid(86_400));
    let s = unix.rem_euclid(86_400);
    format!("{y:04}-{m:02}-{d:02}T{:02}:{:02}:{:02}Z", s / 3600, s / 60 % 60, s % 60)
}

/// The Unix time of an RFC 3339 date-time: 2026-12-09T10:15:00Z, with an
/// optional fraction (cut, not rounded) and Z or an offset (+01:00). None
/// for anything else, an impossible date included.
pub fn parse_rfc3339(s: &str) -> Option<i64> {
    let b = s.as_bytes();
    if b.len() < 20 || !s.is_ascii() {
        return None;
    }
    let num =
        |part: &str| -> Option<i64> { if part.bytes().all(|c| c.is_ascii_digit()) { part.parse().ok() } else { None } };
    if b[4] != b'-' || b[7] != b'-' || !matches!(b[10], b'T' | b't') || b[13] != b':' || b[16] != b':' {
        return None;
    }
    let (y, mo, d) = (num(&s[0..4])?, num(&s[5..7])?, num(&s[8..10])?);
    let (h, mi, sec) = (num(&s[11..13])?, num(&s[14..16])?, num(&s[17..19])?);
    if !(1..=12).contains(&mo) || d < 1 || d > days_in_month(y, mo as u32) || h > 23 || mi > 59 || sec > 60 {
        return None;
    }
    let mut rest = &s[19..];
    if let Some(frac) = rest.strip_prefix('.') {
        let n = frac.bytes().take_while(u8::is_ascii_digit).count();
        if n == 0 {
            return None;
        }
        rest = &frac[n..];
    }
    let offset = match rest {
        "Z" | "z" => 0,
        _ => {
            let r = rest.as_bytes();
            if r.len() != 6 || !matches!(r[0], b'+' | b'-') || r[3] != b':' {
                return None;
            }
            let (oh, om) = (num(&rest[1..3])?, num(&rest[4..6])?);
            if oh > 23 || om > 59 {
                return None;
            }
            if r[0] == b'-' { -(oh * 3600 + om * 60) } else { oh * 3600 + om * 60 }
        }
    };
    let days = days_from_civil(y, mo as u32, d as u32);
    Some(days * 86_400 + h * 3600 + mi * 60 + sec - offset)
}

/// Days in a month of the proleptic Gregorian calendar.
fn days_in_month(y: i64, m: u32) -> i64 {
    match m {
        2 if y % 4 == 0 && (y % 100 != 0 || y % 400 == 0) => 29,
        2 => 28,
        4 | 6 | 9 | 11 => 30,
        _ => 31,
    }
}

/// How long ago, in the largest whole unit: "45 s", "12 min", "7 h", "3 d".
/// A time in the future (a clock ahead of ours) reads "0 s".
pub fn age(secs: i64) -> String {
    let s = secs.max(0);
    if s < 60 {
        format!("{s} s")
    } else if s < 3600 {
        format!("{} min", s / 60)
    } else if s < 86_400 {
        format!("{} h", s / 3600)
    } else {
        format!("{} d", s / 86_400)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::Duration;

    #[test]
    fn civil_round_trip() {
        for z in [-800_000i64, -1, 0, 1, 59, 60, 10_957, 20_000, 2_932_896] {
            let (y, m, d) = civil_from_days(z);
            assert_eq!(days_from_civil(y, m, d), z, "{y}-{m}-{d}");
        }
        assert_eq!(civil_from_days(0), (1970, 1, 1));
        assert_eq!(days_from_civil(2000, 3, 1), 11_017);
    }

    #[test]
    fn dates() {
        // 2026-10-29T03:00:00Z, the leavers tests' day, and 90 days later.
        let t = days_from_civil(2026, 10, 29) * 86_400 + 3 * 3600;
        assert_eq!(date(t, 0), "2026-10-29");
        assert_eq!(date(t, 90), "2027-01-27");
        let st = UNIX_EPOCH + Duration::from_millis(t as u64 * 1000 + 7);
        assert_eq!(rfc3339_nano(st), "2026-10-29T03:00:00.007Z");
        assert_eq!(rfc3339_nano(st + Duration::from_nanos(118)), "2026-10-29T03:00:00.007000118Z");
        assert_eq!(rfc3339_nano(UNIX_EPOCH), "1970-01-01T00:00:00Z");
        assert_eq!(http_date(st), "Thu, 29 Oct 2026 03:00:00 GMT");
        assert_eq!(http_date(UNIX_EPOCH), "Thu, 01 Jan 1970 00:00:00 GMT");
    }

    #[test]
    fn rfc3339_round_trips() {
        let t = days_from_civil(2026, 12, 9) * 86_400 + 10 * 3600 + 15 * 60;
        assert_eq!(rfc3339(t), "2026-12-09T10:15:00Z");
        assert_eq!(parse_rfc3339("2026-12-09T10:15:00Z"), Some(t));
        for u in [0, 1, 59, 86_399, 951_782_400, t, t + 86_400 * 365, -86_400] {
            assert_eq!(parse_rfc3339(&rfc3339(u)), Some(u), "{u}");
        }
        assert_eq!(rfc3339(0), "1970-01-01T00:00:00Z");
        // A fraction is cut; an offset is the zone's distance east of UTC.
        assert_eq!(parse_rfc3339("2026-12-09T10:15:00.987654Z"), Some(t));
        assert_eq!(parse_rfc3339("2026-12-09T11:15:00+01:00"), Some(t));
        assert_eq!(parse_rfc3339("2026-12-09T05:45:00.5-04:30"), Some(t));
        assert_eq!(parse_rfc3339("2026-12-09t10:15:00z"), Some(t));
        assert_eq!(parse_rfc3339("2024-02-29T00:00:00Z"), Some(days_from_civil(2024, 2, 29) * 86_400));
        for bad in [
            "",
            "2026-12-09",
            "2026-12-09T10:15",
            "2026-12-09T10:15:00",
            "2026-12-09 10:15:00Z",
            "2026-12-09T10:15:00.Z",
            "2026-12-09T10:15:00+0100",
            "2026-12-09T10:15:00+01:00:00",
            "2026-13-09T10:15:00Z",
            "2026-00-09T10:15:00Z",
            "2026-02-29T10:15:00Z",
            "2026-12-32T10:15:00Z",
            "2026-12-00T10:15:00Z",
            "2026-12-09T24:00:00Z",
            "2026-12-09T10:60:00Z",
            "2026-12-09T10:15:00+24:00",
            "+026-12-09T10:15:00Z",
            "2026-12-09T10:15:00Zjunk",
            "2026-12-09T10:15:00\u{e9}",
        ] {
            assert_eq!(parse_rfc3339(bad), None, "{bad:?}");
        }
    }

    #[test]
    fn ages() {
        assert_eq!(age(-5), "0 s");
        assert_eq!(age(45), "45 s");
        assert_eq!(age(60), "1 min");
        assert_eq!(age(12 * 60 + 59), "12 min");
        assert_eq!(age(7 * 3600 + 3599), "7 h");
        assert_eq!(age(3 * 86_400 + 5), "3 d");
    }
}
