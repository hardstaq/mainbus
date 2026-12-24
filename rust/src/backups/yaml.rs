//! The YAML the backups pages show before every write: the objects the UI
//! sends as JSON, written as a person would keep them in a repository. Not
//! a YAML library: JSON values only, block style, keys in the value's
//! order (serde_json's map is sorted, so alphabetical), and a string left
//! plain only when no YAML 1.1 or 1.2 reader can take it for anything but
//! that string.

use serde_json::Value;

/// One "---" document per value.
pub fn to_yaml(docs: &[Value]) -> String {
    let mut out = String::new();
    for d in docs {
        out.push_str("---\n");
        match d {
            Value::Object(m) if !m.is_empty() => write_map(&mut out, m, 0),
            Value::Array(a) if !a.is_empty() => write_list(&mut out, a, 0),
            other => {
                out.push_str(&scalar(other));
                out.push('\n');
            }
        }
    }
    out
}

/// Each key at indent; a nested map at indent + 2, a nested list's items
/// at indent + 2.
fn write_map(out: &mut String, m: &serde_json::Map<String, Value>, indent: usize) {
    for (k, v) in m {
        out.push_str(&" ".repeat(indent));
        out.push_str(&scalar_str(k));
        match v {
            Value::Object(inner) if !inner.is_empty() => {
                out.push_str(":\n");
                write_map(out, inner, indent + 2);
            }
            Value::Array(items) if !items.is_empty() => {
                out.push_str(":\n");
                write_list(out, items, indent + 2);
            }
            other => {
                out.push_str(": ");
                out.push_str(&scalar(other));
                out.push('\n');
            }
        }
    }
}

/// Each item "- " at indent. A map or list item is written as if it stood
/// at indent + 2, then its first line takes the dash: "- name: x" with the
/// other keys under "name".
fn write_list(out: &mut String, items: &[Value], indent: usize) {
    for v in items {
        let mut inner = String::new();
        match v {
            Value::Object(m) if !m.is_empty() => write_map(&mut inner, m, indent + 2),
            Value::Array(a) if !a.is_empty() => write_list(&mut inner, a, indent + 2),
            other => {
                out.push_str(&" ".repeat(indent));
                out.push_str("- ");
                out.push_str(&scalar(other));
                out.push('\n');
                continue;
            }
        }
        out.push_str(&" ".repeat(indent));
        out.push_str("- ");
        out.push_str(&inner[indent + 2..]);
    }
}

fn scalar(v: &Value) -> String {
    match v {
        Value::String(s) => scalar_str(s),
        Value::Object(_) => "{}".to_string(),
        Value::Array(_) => "[]".to_string(),
        // Numbers, booleans and null as JSON writes them, which YAML reads
        // back the same.
        other => other.to_string(),
    }
}

/// A string plain or in double quotes, with JSON's escapes (valid in a YAML
/// double-quoted scalar).
fn scalar_str(s: &str) -> String {
    if plain(s) { s.to_string() } else { serde_json::to_string(s).unwrap_or_default() }
}

/// ^[A-Za-z0-9][A-Za-z0-9._/-]*$ with at least one letter, and nothing a
/// reader would take for a boolean, a null or a number.
fn plain(s: &str) -> bool {
    let b = s.as_bytes();
    let Some(&first) = b.first() else {
        return false;
    };
    first.is_ascii_alphanumeric()
        && b.iter().all(|&c| c.is_ascii_alphanumeric() || matches!(c, b'.' | b'_' | b'/' | b'-'))
        && b.iter().any(u8::is_ascii_alphabetic)
        && !matches!(
            s.to_ascii_lowercase().as_str(),
            "true" | "false" | "yes" | "no" | "on" | "off" | "null" | "y" | "n"
        )
        && !exponent_number(s)
        && !prefixed_integer(s)
}

/// ^[0-9]+(\.[0-9]*)?[eE][-+]?[0-9]+$: 1e3, 2.5E-2.
fn exponent_number(s: &str) -> bool {
    let Some(i) = s.find(['e', 'E']) else {
        return false;
    };
    let (mantissa, exp) = (&s[..i], &s[i + 1..]);
    let (int, frac) = mantissa.split_once('.').unwrap_or((mantissa, ""));
    let exp = exp.strip_prefix(['+', '-']).unwrap_or(exp);
    let digits = |t: &str| t.bytes().all(|c| c.is_ascii_digit());
    !int.is_empty() && digits(int) && digits(frac) && !exp.is_empty() && digits(exp)
}

/// 0x1F, 0o17, 0b101: integers to YAML 1.2 (hexadecimal, octal) and to
/// YAML 1.1 (hexadecimal, binary), which Kubernetes' reader follows. A DNS
/// label may look like one ("0x1f"), so it is quoted.
fn prefixed_integer(s: &str) -> bool {
    let b = s.as_bytes();
    if b.len() < 3 || b[0] != b'0' {
        return false;
    }
    // YAML 1.1 allows _ between the digits.
    let mut rest = b[2..].iter().filter(|&&c| c != b'_');
    match b[1] {
        b'x' | b'X' => rest.all(u8::is_ascii_hexdigit),
        b'o' => rest.all(|c| (b'0'..=b'7').contains(c)),
        b'b' => rest.all(|c| matches!(c, b'0' | b'1')),
        _ => false,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    /// ADR-0045's E6 for c-shop, as the contract writes it.
    #[test]
    fn e6_exactly() {
        let e6 = json!({
            "apiVersion": "snapshot.storage.k8s.io/v1",
            "kind": "VolumeSnapshot",
            "metadata": {"name": "data-before-upgrade", "namespace": "c-shop"},
            "spec": {"volumeSnapshotClassName": "longhorn-offsite", "source": {"persistentVolumeClaimName": "data"}}
        });
        assert_eq!(
            to_yaml(&[e6]),
            "---
apiVersion: snapshot.storage.k8s.io/v1
kind: VolumeSnapshot
metadata:
  name: data-before-upgrade
  namespace: c-shop
spec:
  source:
    persistentVolumeClaimName: data
  volumeSnapshotClassName: longhorn-offsite
"
        );
    }

    #[test]
    fn lists_maps_and_documents() {
        let v = json!({
            "spec": {
                "accessModes": ["ReadWriteOnce"],
                "plugins": [{"name": "barman-cloud.cloudnative-pg.io", "isWALArchiver": true,
                             "parameters": {"barmanObjectName": "db-backup"}}],
                "nested": [["a", "b"], []],
                "instances": 2,
                "empty": {},
                "none": [],
                "nothing": null,
                "ratio": 0.5
            }
        });
        assert_eq!(
            to_yaml(&[v, json!({"kind": "Second"})]),
            "---
spec:
  accessModes:
    - ReadWriteOnce
  empty: {}
  instances: 2
  nested:
    - - a
      - b
    - []
  none: []
  nothing: null
  plugins:
    - isWALArchiver: true
      name: barman-cloud.cloudnative-pg.io
      parameters:
        barmanObjectName: db-backup
  ratio: 0.5
---
kind: Second
"
        );
        assert_eq!(to_yaml(&[json!({}), json!([])]), "---\n{}\n---\n[]\n");
        assert_eq!(to_yaml(&[]), "");
    }

    #[test]
    fn quoting() {
        for (s, want) in [
            ("longhorn-offsite", "longhorn-offsite"),
            ("4Gi", "4Gi"),
            ("100m", "100m"),
            ("s3", "s3"),
            ("v1", "v1"),
            ("snapshot.storage.k8s.io/v1", "snapshot.storage.k8s.io/v1"),
            ("ReadWriteOnce", "ReadWriteOnce"),
            // Number-like: no letter, or an exponent, or a prefixed integer.
            ("10", r#""10""#),
            ("1.5", r#""1.5""#),
            ("2026-12-09", r#""2026-12-09""#),
            ("1e3", r#""1e3""#),
            ("2.5E-2", r#""2.5E-2""#),
            ("1e", "1e"),
            ("0x1f", r#""0x1f""#),
            ("0o17", r#""0o17""#),
            ("0b101", r#""0b101""#),
            ("0xyz", "0xyz"),
            // Bool-like and null-like, any case.
            ("true", r#""true""#),
            ("False", r#""False""#),
            ("YES", r#""YES""#),
            ("no", r#""no""#),
            ("On", r#""On""#),
            ("off", r#""off""#),
            ("null", r#""null""#),
            ("y", r#""y""#),
            ("N", r#""N""#),
            ("nope", "nope"),
            // Colons, spaces and the rest.
            ("0 30 0 * * *", r#""0 30 0 * * *""#),
            ("2026-12-09T10:15:00Z", r#""2026-12-09T10:15:00Z""#),
            (
                "http://customer-backup-gateway.mainbus-backup.svc:8080",
                r#""http://customer-backup-gateway.mainbus-backup.svc:8080""#,
            ),
            ("s3://c-shop/", r#""s3://c-shop/""#),
            ("a b", r#""a b""#),
            ("ACCESS_KEY_ID", "ACCESS_KEY_ID"),
            ("-x", r#""-x""#),
            (".x", r#"".x""#),
            ("", r#""""#),
            ("say \"hi\"\n", r#""say \"hi\"\n""#),
            ("caf\u{e9}", "\"caf\u{e9}\""),
        ] {
            assert_eq!(scalar_str(s), want, "{s:?}");
        }
        assert_eq!(scalar(&json!(false)), "false");
        assert_eq!(scalar(&json!(30)), "30");
    }
}
