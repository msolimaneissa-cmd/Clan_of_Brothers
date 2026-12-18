//! Fetch policy: the Rust contract for safe external source access.
//!
//! Documented Python behavior (docs §4.9 / `safe_source_fetch.py`):
//! HTTPS-only, hosts allowlisted, redirects blocked, DNS must resolve to a
//! public address, response capped at 512 KiB, timeout 15 s. Host matching
//! is hostname-boundary based, never substring.

use std::net::IpAddr;
use thiserror::Error;
use url::{Host, Url};

/// Response size cap: 512 KiB.
pub const MAX_RESPONSE_BYTES: usize = 512 * 1024;
/// Request timeout: 15 seconds.
pub const FETCH_TIMEOUT_SECS: u64 = 15;

#[derive(Debug, Error)]
pub enum FetchPolicyError {
    #[error("only HTTPS is allowed, got {0}")]
    NotHttps(String),
    #[error("host not in allowlist: {0}")]
    HostNotAllowed(String),
    #[error("non-standard port is not allowed: {0}")]
    PortNotAllowed(u16),
    #[error("URL with embedded credentials is rejected")]
    CredentialsRejected,
    #[error("host must not be a literal IP in the allowlist path: {0}")]
    LiteralIpHost(String),
    #[error("resolved address is private/reserved: {0}")]
    PrivateAddress(IpAddr),
    #[error("response exceeds the {MAX_RESPONSE_BYTES} byte cap")]
    TooLarge,
}

/// Hostname-boundary allowlist: an entry matches the exact host or any
/// subdomain of it (`media.example.com` matches entry `example.com`;
/// `notexample.com` must NOT match it).
#[derive(Debug, Clone)]
pub struct FetchPolicy {
    allowed_hosts: Vec<String>,
}

impl FetchPolicy {
    pub fn new(allowed_hosts: &[&str]) -> Self {
        Self {
            allowed_hosts: allowed_hosts
                .iter()
                .map(|h| h.trim_end_matches('.').to_ascii_lowercase())
                .collect(),
        }
    }

    /// Hostname-boundary match: equality or a full subdomain.
    fn host_allowed(&self, host: &str) -> bool {
        let host = host.trim_end_matches('.').to_ascii_lowercase();
        self.allowed_hosts.iter().any(|entry| {
            host == *entry
                || host
                    .strip_suffix(entry.as_str())
                    .is_some_and(|prefix| prefix.ends_with('.') && prefix.len() > 1)
        })
    }

    /// Static validation performed before any network I/O.
    pub fn validate_url(&self, url: &Url) -> Result<(), FetchPolicyError> {
        if url.scheme() != "https" {
            return Err(FetchPolicyError::NotHttps(url.scheme().to_string()));
        }
        if !url.username().is_empty() || url.password().is_some() {
            return Err(FetchPolicyError::CredentialsRejected);
        }
        // Redirects are blocked at the client layer; policy records the rule.
        match url.host() {
            Some(Host::Domain(domain)) => {
                if !self.host_allowed(domain) {
                    return Err(FetchPolicyError::HostNotAllowed(domain.to_string()));
                }
            }
            Some(Host::Ipv4(ip)) => {
                return Err(FetchPolicyError::LiteralIpHost(ip.to_string()));
            }
            Some(Host::Ipv6(ip)) => {
                return Err(FetchPolicyError::LiteralIpHost(ip.to_string()));
            }
            None => return Err(FetchPolicyError::HostNotAllowed("<empty>".into())),
        }
        if let Some(port) = url.port() {
            if port != 443 {
                return Err(FetchPolicyError::PortNotAllowed(port));
            }
        }
        Ok(())
    }
}

/// Rejects any IP in private/reserved/loopback space (DNS-rebinding guard
/// applied after resolution, mirroring the Python public-address check).
pub fn is_private_ip(ip: IpAddr) -> bool {
    match ip {
        IpAddr::V4(v4) => {
            let o = v4.octets();
            let [a, b, _, _] = o;
            matches!(a, 0 | 10 | 127)
                || (a == 100 && (64..=127).contains(&b)) // CGNAT
                || (a == 169 && b == 254) // link-local
                || (a == 172 && (16..=31).contains(&b)) // private
                || (a == 192 && b == 168) // private
                || (a == 192 && b == 0 && o[2] == 2) // TEST-NET-1
                || (a == 198 && (b == 18 || b == 19)) // benchmark
                || (a == 224) // multicast
                || (a >= 240) // reserved/broadcast
        }
        IpAddr::V6(v6) => {
            let seg = v6.segments();
            let unspecified = v6.is_unspecified();
            let loopback = v6.is_loopback();
            let is_ula = (seg[0] & 0xfe00) == 0xfc00; // fc00::/7
            let is_link_local = (seg[0] & 0xffc0) == 0xfe80; // fe80::/10
            let is_v4_mapped = seg[0] == 0
                && seg[1] == 0
                && seg[2] == 0
                && seg[3] == 0
                && seg[4] == 0
                && seg[5] == 0xffff;
            let is_documentation =
                (seg[0] & 0xff00) == 0x2000 && seg[0] == 0x2001 && seg[1] == 0x0db8;
            unspecified || loopback || is_ula || is_link_local || is_v4_mapped || is_documentation
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn policy() -> FetchPolicy {
        FetchPolicy::new(&["api.gamerpower.com", "store.epicgames.com", "example.com"])
    }

    #[test]
    fn https_allowlisted_url_passes() {
        let p = policy();
        let url = Url::parse("https://api.gamerpower.com/api/giveaways").expect("url");
        p.validate_url(&url).expect("allowed");
    }

    #[test]
    fn subdomain_boundary_matches() {
        let p = policy();
        let url = Url::parse("https://media.example.com/image.png").expect("url");
        p.validate_url(&url).expect("subdomain of example.com");
    }

    #[test]
    fn substring_must_not_match() {
        let p = policy();
        let url = Url::parse("https://notexample.com/payload").expect("url");
        assert!(matches!(
            p.validate_url(&url),
            Err(FetchPolicyError::HostNotAllowed(_))
        ));
    }

    #[test]
    fn http_is_rejected() {
        let p = policy();
        let url = Url::parse("http://api.gamerpower.com/api").expect("url");
        assert!(matches!(
            p.validate_url(&url),
            Err(FetchPolicyError::NotHttps(_))
        ));
    }

    #[test]
    fn embedded_credentials_are_rejected() {
        let p = policy();
        let url = Url::parse("https://user:pass@api.gamerpower.com/x").expect("url");
        assert!(matches!(
            p.validate_url(&url),
            Err(FetchPolicyError::CredentialsRejected)
        ));
    }

    #[test]
    fn literal_ip_host_is_rejected() {
        let p = policy();
        let url = Url::parse("https://127.0.0.1/admin").expect("url");
        assert!(matches!(
            p.validate_url(&url),
            Err(FetchPolicyError::LiteralIpHost(_))
        ));
    }

    #[test]
    fn non_443_port_is_rejected() {
        let p = policy();
        let url = Url::parse("https://api.gamerpower.com:8443/x").expect("url");
        assert!(matches!(
            p.validate_url(&url),
            Err(FetchPolicyError::PortNotAllowed(8443))
        ));
    }

    #[test]
    fn private_ipv4_ranges_rejected() {
        let cases = [
            "10.0.5.9",
            "127.0.0.1",
            "169.254.10.10",
            "172.16.9.3",
            "172.31.255.255",
            "192.168.1.1",
            "0.0.0.0",
            "100.64.0.1",
            "224.0.0.1",
            "255.255.255.255",
        ];
        for c in cases {
            let ip: IpAddr = c.parse().expect("valid v4");
            assert!(is_private_ip(ip), "{c} must be private");
        }
        let public: IpAddr = "8.8.8.8".parse().expect("valid");
        let public2: IpAddr = "172.32.0.1".parse().expect("valid");
        assert!(!is_private_ip(public));
        assert!(!is_private_ip(public2));
    }

    #[test]
    fn private_ipv6_ranges_rejected() {
        let cases = [
            "::1",
            "::",
            "fc00::9",
            "fdff::a",
            "fe80::1",
            "2001:db8::5",
            "::ffff:10.0.0.5",
        ];
        for c in cases {
            let ip: IpAddr = c.parse().expect("valid v6");
            assert!(is_private_ip(ip), "{c} must be private");
        }
        let public: IpAddr = "2606:4700::1111".parse().expect("valid");
        assert!(!is_private_ip(public));
    }

    #[test]
    fn size_cap_constant_matches_documented_512kib() {
        assert_eq!(MAX_RESPONSE_BYTES, 512 * 1024);
        assert_eq!(FETCH_TIMEOUT_SECS, 15);
    }
}
