//! URL encoding as Go's net/url does it, so URLs and forms are byte for
//! byte what the Go components sent (authentik and Forgejo saw these): query
//! values (`QueryEscape`, `Values.Encode`, sorted by key), path segments
//! (`PathEscape`) and parsing a query or a form body (`ParseQuery`).

#[derive(PartialEq, Clone, Copy)]
enum Mode {
    PathSegment,
    QueryComponent,
}

fn should_escape(c: u8, mode: Mode) -> bool {
    if c.is_ascii_alphanumeric() || matches!(c, b'-' | b'_' | b'.' | b'~') {
        return false;
    }
    match c {
        b'$' | b'&' | b'+' | b',' | b'/' | b':' | b';' | b'=' | b'?' | b'@' => match mode {
            // A path segment may hold these, but not / ; , and ?.
            Mode::PathSegment => matches!(c, b'/' | b';' | b',' | b'?'),
            Mode::QueryComponent => true,
        },
        _ => true,
    }
}

fn escape(s: &str, mode: Mode) -> String {
    const HEX: &[u8; 16] = b"0123456789ABCDEF";
    let mut out = String::with_capacity(s.len());
    for &c in s.as_bytes() {
        if c == b' ' && mode == Mode::QueryComponent {
            out.push('+');
        } else if should_escape(c, mode) {
            out.push('%');
            out.push(HEX[(c >> 4) as usize] as char);
            out.push(HEX[(c & 15) as usize] as char);
        } else {
            out.push(c as char);
        }
    }
    out
}

/// Go's url.QueryEscape: safe inside a query value; a space becomes +.
pub fn query_escape(s: &str) -> String {
    escape(s, Mode::QueryComponent)
}

/// Go's url.PathEscape: safe as one path segment (a / becomes %2F).
pub fn path_escape(s: &str) -> String {
    escape(s, Mode::PathSegment)
}

/// An already escaped path made safe for a Location header, as Go's
/// URL.EscapedPath keeps it: escapes and the characters Go leaves in a path
/// stay, anything else (a backslash, which browsers read as a slash, a
/// quote, a control or non-ASCII byte) is percent-encoded.
pub fn escaped_path(s: &str) -> String {
    const HEX: &[u8; 16] = b"0123456789ABCDEF";
    let mut out = String::with_capacity(s.len());
    for &c in s.as_bytes() {
        let keep = c.is_ascii_alphanumeric()
            || matches!(
                c,
                b'-' | b'_'
                    | b'.'
                    | b'~'
                    | b'!'
                    | b'$'
                    | b'&'
                    | b'\''
                    | b'('
                    | b')'
                    | b'*'
                    | b'+'
                    | b','
                    | b';'
                    | b'='
                    | b':'
                    | b'@'
                    | b'['
                    | b']'
                    | b'/'
                    | b'%'
            );
        if keep {
            out.push(c as char);
        } else {
            out.push('%');
            out.push(HEX[(c >> 4) as usize] as char);
            out.push(HEX[(c & 15) as usize] as char);
        }
    }
    out
}

/// Go's url.Values.Encode: key=value pairs sorted by key (stable for a key
/// given twice), joined by &.
pub fn encode(pairs: &[(&str, &str)]) -> String {
    let mut sorted: Vec<&(&str, &str)> = pairs.iter().collect();
    sorted.sort_by(|a, b| a.0.cmp(b.0));
    sorted.iter().map(|(k, v)| format!("{}={}", query_escape(k), query_escape(v))).collect::<Vec<_>>().join("&")
}

fn unhex(c: u8) -> Option<u8> {
    match c {
        b'0'..=b'9' => Some(c - b'0'),
        b'a'..=b'f' => Some(c - b'a' + 10),
        b'A'..=b'F' => Some(c - b'A' + 10),
        _ => None,
    }
}

/// Undoes %XX escapes (and + as a space in a query). None for a broken
/// escape or a result that is not UTF-8.
pub fn unescape(s: &str, plus_is_space: bool) -> Option<String> {
    let b = s.as_bytes();
    let mut out = Vec::with_capacity(b.len());
    let mut i = 0;
    while i < b.len() {
        match b[i] {
            b'%' => {
                let hi = unhex(*b.get(i + 1)?)?;
                let lo = unhex(*b.get(i + 2)?)?;
                out.push(hi << 4 | lo);
                i += 3;
            }
            b'+' if plus_is_space => {
                out.push(b' ');
                i += 1;
            }
            c => {
                out.push(c);
                i += 1;
            }
        }
    }
    String::from_utf8(out).ok()
}

/// Go's url.ParseQuery, keeping what it keeps: pairs split on &, a pair
/// with a ; or a broken escape is left out.
pub fn parse_query(s: &str) -> Vec<(String, String)> {
    let mut out = Vec::new();
    for pair in s.split('&') {
        if pair.is_empty() || pair.contains(';') {
            continue;
        }
        let (k, v) = pair.split_once('=').unwrap_or((pair, ""));
        if let (Some(k), Some(v)) = (unescape(k, true), unescape(v, true)) {
            out.push((k, v));
        }
    }
    out
}

/// The first value of key, or "" (Go's Values.Get).
pub fn get<'a>(pairs: &'a [(String, String)], key: &str) -> &'a str {
    pairs.iter().find(|(k, _)| k == key).map(|(_, v)| v.as_str()).unwrap_or("")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn escapes_like_go() {
        assert_eq!(query_escape("a b+c/d?e=f&g"), "a+b%2Bc%2Fd%3Fe%3Df%26g");
        assert_eq!(
            query_escape("https://ui.example.test/auth/callback"),
            "https%3A%2F%2Fui.example.test%2Fauth%2Fcallback"
        );
        assert_eq!(path_escape("ada+/1="), "ada+%2F1=");
        assert_eq!(path_escape("a b;c,d@e$f:g"), "a%20b%3Bc%2Cd@e$f:g");
        assert_eq!(query_escape("é"), "%C3%A9");
        assert_eq!(escaped_path("/a%2Fb/c d\\e\"f/é"), "/a%2Fb/c%20d%5Ce%22f/%C3%A9");
    }

    #[test]
    fn encode_sorts_keys() {
        assert_eq!(
            encode(&[("scope", "openid email"), ("client_id", "x"), ("a", "2"), ("a", "1")]),
            "a=2&a=1&client_id=x&scope=openid+email"
        );
    }

    #[test]
    fn parses_like_go() {
        let q = parse_query("next=%2Fnamespaces&x=a+b&bad=%zz&semi=a;b&empty&");
        assert_eq!(get(&q, "next"), "/namespaces");
        assert_eq!(get(&q, "x"), "a b");
        assert_eq!(get(&q, "bad"), "");
        assert_eq!(get(&q, "semi"), "");
        assert_eq!(get(&q, "missing"), "");
        assert!(q.iter().any(|(k, v)| k == "empty" && v.is_empty()));
        assert_eq!(unescape("a+b%2F", false).as_deref(), Some("a+b/"));
    }
}
