//! Kubernetes quantities (resource.Quantity): "10Gi", "500m", "1.5G",
//! "2e3". Read exactly, as integers, so a quota's "50Gi" minus its used
//! "14Gi" is never off by a rounding. Only what the backups pages compare:
//! storage and memory in bytes, CPU in millicores.

/// The bytes of a quantity, rounded up as Kubernetes' Value() rounds:
/// "10Gi" is 10737418240, "1.5Ki" is 1536, "500m" is 1. None for anything
/// that is not a quantity, or too large.
pub fn bytes(q: &str) -> Option<u128> {
    scaled(q, 1)
}

/// The millis of a quantity, rounded up as MilliValue() rounds: "100m" is
/// 100, "2" is 2000, "0.5" is 500.
pub fn millis(q: &str) -> Option<u128> {
    scaled(q, 1000)
}

/// ceil(value of q times scale). The value is a mantissa of digits over a
/// power of ten, times the suffix's multiplier, which is itself a fraction
/// for "m" and for negative exponents.
fn scaled(q: &str, scale: u128) -> Option<u128> {
    let digits_end = q.find(|c: char| !(c.is_ascii_digit() || c == '.')).unwrap_or(q.len());
    let (number, suffix) = q.split_at(digits_end);
    let (int, frac) = number.split_once('.').unwrap_or((number, ""));
    // At least one digit, at most one dot, and few enough digits for u128.
    if int.len() + frac.len() == 0 || frac.contains('.') || int.len() + frac.len() > 30 {
        return None;
    }
    let mut mantissa: u128 = 0;
    for c in int.bytes().chain(frac.bytes()) {
        mantissa = mantissa * 10 + u128::from(c - b'0');
    }
    let mut num = mantissa;
    let mut den = 10u128.pow(frac.len() as u32);
    let (mul, div) = multiplier(suffix)?;
    num = num.checked_mul(mul)?.checked_mul(scale)?;
    den = den.checked_mul(div)?;
    Some(num.div_ceil(den))
}

/// The suffix as a fraction mul/div.
fn multiplier(suffix: &str) -> Option<(u128, u128)> {
    let binary = |n: u32| Some((1u128 << (10 * n), 1));
    let decimal = |n: u32| Some((10u128.pow(3 * n), 1));
    match suffix {
        "" => Some((1, 1)),
        "m" => Some((1, 1000)),
        "k" => decimal(1),
        "M" => decimal(2),
        "G" => decimal(3),
        "T" => decimal(4),
        "P" => decimal(5),
        "E" => decimal(6),
        "Ki" => binary(1),
        "Mi" => binary(2),
        "Gi" => binary(3),
        "Ti" => binary(4),
        "Pi" => binary(5),
        "Ei" => binary(6),
        _ => {
            // A decimal exponent: e3, E-2, e+6.
            let exp = suffix.strip_prefix('e').or_else(|| suffix.strip_prefix('E'))?;
            let unsigned = exp.strip_prefix(['+', '-']).unwrap_or(exp);
            if unsigned.is_empty() || !unsigned.bytes().all(|c| c.is_ascii_digit()) || unsigned.len() > 2 {
                return None;
            }
            let n: u32 = unsigned.parse().ok()?;
            if n > 30 {
                return None;
            }
            if exp.starts_with('-') { Some((1, 10u128.pow(n))) } else { Some((10u128.pow(n), 1)) }
        }
    }
}

/// Bytes for a person, in the binary unit that keeps the number under
/// 1024, one decimal unless it is whole: "512 B", "1.2 GiB", "10 GiB".
pub fn fmt_bytes(b: u128) -> String {
    const UNITS: [&str; 6] = ["KiB", "MiB", "GiB", "TiB", "PiB", "EiB"];
    if b < 1024 {
        return format!("{b} B");
    }
    let mut value = b as f64 / 1024.0;
    let mut unit = 0;
    while value >= 1024.0 && unit < UNITS.len() - 1 {
        value /= 1024.0;
        unit += 1;
    }
    let text = format!("{value:.1}");
    let text = text.strip_suffix(".0").unwrap_or(&text);
    format!("{text} {}", UNITS[unit])
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn quantities_in_bytes() {
        for (q, want) in [
            ("0", 0),
            ("1", 1),
            ("10Gi", 10 << 30),
            ("4Gi", 4 << 30),
            ("512Mi", 512 << 20),
            ("1.5Ki", 1536),
            ("1.5G", 1_500_000_000),
            ("2k", 2000),
            ("1E", 1_000_000_000_000_000_000),
            ("1Ei", 1 << 60),
            ("2e3", 2000),
            ("2E3", 2000),
            ("2e+3", 2000),
            ("15e-1", 2),
            ("500m", 1),
            ("1500m", 2),
            (".5Ki", 512),
            ("5.", 5),
            ("1288490188", 1_288_490_188),
        ] {
            assert_eq!(bytes(q), Some(want), "{q}");
        }
        for bad in ["", "Gi", "-1", "1.2.3", "1 Gi", "1gi", "1GB", "1e", "1e100", "1x", "0x10", "1e-", "+1"] {
            assert_eq!(bytes(bad), None, "{bad:?}");
        }
        assert_eq!(bytes(&"9".repeat(31)), None);
    }

    #[test]
    fn quantities_in_millis() {
        for (q, want) in [("100m", 100), ("110m", 110), ("2", 2000), ("0.5", 500), ("1.0001", 1001)] {
            assert_eq!(millis(q), Some(want), "{q}");
        }
        // Micro and nano are suffixes no quota here uses: unknown, so the
        // local check is skipped and the dry run decides.
        assert_eq!(millis("1u"), None);
    }

    #[test]
    fn bytes_for_people() {
        assert_eq!(fmt_bytes(0), "0 B");
        assert_eq!(fmt_bytes(1023), "1023 B");
        assert_eq!(fmt_bytes(1024), "1 KiB");
        assert_eq!(fmt_bytes(1_288_490_188), "1.2 GiB");
        assert_eq!(fmt_bytes(10 << 30), "10 GiB");
        assert_eq!(fmt_bytes(1536 << 20), "1.5 GiB");
        assert_eq!(fmt_bytes(3 << 40), "3 TiB");
    }
}
