//! Small shared utilities: .env loader, log rotation, snowflake helpers.

/// Minimal dotenv loader (parity: python-dotenv, override=False).
pub fn load_dotenv(path: &str) {
    let Ok(content) = std::fs::read_to_string(path) else {
        return;
    };
    for line in content.lines() {
        let line = line.trim();
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        let Some((key, value)) = line.split_once('=') else {
            continue;
        };
        let key = key.trim();
        let value = value.trim().trim_matches('"').trim_matches('\'');
        if key.is_empty() || std::env::var_os(key).is_some() {
            continue; // override=False
        }
        std::env::set_var(key, value);
    }
}

/// Unix seconds.
pub fn now_secs() -> f64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

/// Bot uptime in seconds.
// RUST-PARITY-NOTE: health-report helper (runtime_health parity); the health
// command currently formats uptime inline.
#[allow(dead_code)]
pub fn uptime_secs(started: std::time::Instant) -> u64 {
    started.elapsed().as_secs()
}

/// RSS in kB read from /proc/self/status (parity of runtime_health).
pub fn rss_kb() -> Option<u64> {
    let status = std::fs::read_to_string("/proc/self/status").ok()?;
    for line in status.lines() {
        if let Some(rest) = line.strip_prefix("VmRSS:") {
            let kb = rest
                .trim()
                .trim_end_matches("kB")
                .trim()
                .parse::<u64>()
                .ok()?;
            return Some(kb);
        }
    }
    None
}

/// cgroup memory limit/usage in bytes (best effort).
pub fn cgroup_memory() -> Option<(u64, u64)> {
    let usage = std::fs::read_to_string("/sys/fs/cgroup/memory.current")
        .ok()?
        .trim()
        .parse::<u64>()
        .ok();
    let limit = std::fs::read_to_string("/sys/fs/cgroup/memory.max")
        .ok()?
        .trim()
        .parse::<u64>()
        .ok();
    Some((usage?, limit.unwrap_or(u64::MAX)))
}

/// Formats a member count like `1,234`.
pub fn thousands(n: u64) -> String {
    let s = n.to_string();
    let mut out = String::new();
    for (i, c) in s.chars().rev().enumerate() {
        if i > 0 && i % 3 == 0 {
            out.push(',');
        }
        out.push(c);
    }
    out.chars().rev().collect()
}
