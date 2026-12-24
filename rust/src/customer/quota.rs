use super::Quota;
use std::collections::HashSet;

/// Reads a new namespace's quota and container defaults from one value,
/// "cpu=2 memory=8Gi storage=50Gi container-cpu=500m
/// container-memory=512Mi": every key once, nothing else. One value with
/// keys, not one variable each: Flux substitutes after kustomize has
/// dropped the quotes, so a variable holding just "${customer_quota_cpu}"
/// reached the API as the number 2 and an env var must be a string.
pub fn parse_quota(s: &str) -> Result<Quota, String> {
    const KEYS: [&str; 5] = ["cpu", "memory", "storage", "container-cpu", "container-memory"];
    let mut q = Quota::default();
    let mut seen = HashSet::new();
    for f in s.split_whitespace() {
        let (k, v) = match f.split_once('=') {
            Some((k, v)) if !v.is_empty() => (k, v),
            _ => return Err(format!("quota: {f:?} has no value")),
        };
        let dst = match k {
            "cpu" => &mut q.cpu,
            "memory" => &mut q.memory,
            "storage" => &mut q.storage,
            "container-cpu" => &mut q.container_cpu,
            "container-memory" => &mut q.container_memory,
            _ => return Err(format!("quota: unknown key {k:?}")),
        };
        if !seen.insert(k.to_string()) {
            return Err(format!("quota: {k:?} given twice"));
        }
        *dst = v.to_string();
    }
    for k in KEYS {
        if !seen.contains(k) {
            return Err(format!("quota: {k:?} missing"));
        }
    }
    Ok(q)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses() {
        let q = parse_quota("cpu=2 memory=8Gi storage=50Gi container-cpu=500m container-memory=512Mi").unwrap();
        assert_eq!(
            q,
            Quota {
                cpu: "2".into(),
                memory: "8Gi".into(),
                storage: "50Gi".into(),
                container_cpu: "500m".into(),
                container_memory: "512Mi".into(),
            }
        );
    }

    #[test]
    fn refuses() {
        for s in [
            "",
            "cpu=2 memory=8Gi storage=50Gi container-cpu=500m", // one missing
            "cpu=2 memory=8Gi storage=50Gi container-cpu=500m container-memory=512Mi gpu=1", // unknown key
            "cpu=2 cpu=3 memory=8Gi storage=50Gi container-cpu=500m container-memory=512Mi", // twice
            "cpu memory=8Gi storage=50Gi container-cpu=500m container-memory=512Mi", // no value
        ] {
            assert!(parse_quota(s).is_err(), "{s:?} accepted");
        }
    }
}
