//! Web panel authentication — passcode sessions, CSRF tokens, login rate
//! limiting.
//!
//! Security model (v1, owner-only panel):
//! - the panel exists only when `ADMIN_PANEL_KEY` is set (>= 24 chars);
//! - the login key is compared in constant time;
//! - sessions are HMAC-SHA256 signed cookies with an 8 h absolute expiry,
//!   `HttpOnly` + `SameSite=Lax` + `Secure`;
//! - the session secret is derived from the panel key, so rotating the key
//!   instantly invalidates every live session;
//! - every form POST carries a per-session CSRF token;
//! - login failures are rate limited per IP (5 in 10 min -> 15 min lockout).

use std::collections::{HashMap, VecDeque};

use hmac::{Hmac, Mac};
use parking_lot::Mutex;
use rand::RngCore;
use secrecy::{ExposeSecret, SecretString};
use sha2::{Digest, Sha256};
use subtle::ConstantTimeEq;

/// Session cookie name.
pub(super) const COOKIE_NAME: &str = "cb_session";
/// Absolute session lifetime (8 hours).
pub(super) const SESSION_TTL_SECS: u64 = 28_800;
/// Minimum accepted panel key length.
pub(super) const MIN_KEY_LEN: usize = 24;

/// Login failures allowed inside the window before lockout.
const LOGIN_MAX_FAILS: usize = 5;
/// Rolling failure window (seconds).
const LOGIN_WINDOW_SECS: f64 = 600.0;
/// Lockout after too many failures (seconds).
const LOGIN_LOCKOUT_SECS: f64 = 900.0;
/// Hard cap of tracked IPs (bounded memory, mirrors state.rs caps).
const MAX_TRACKED_IPS: usize = 1024;

type HmacSha256 = Hmac<Sha256>;

pub(super) fn hex(bytes: &[u8]) -> String {
    let mut out = String::with_capacity(bytes.len() * 2);
    for b in bytes {
        out.push_str(&format!("{b:02x}"));
    }
    out
}

/// Constant-time byte-string equality.
pub(super) fn ct_eq(a: &str, b: &str) -> bool {
    bool::from(a.as_bytes().ct_eq(b.as_bytes()))
}

fn mac(secret: &[u8], msg: &str) -> Vec<u8> {
    // HMAC accepts any key length; the slice failure is unreachable.
    let mut m = HmacSha256::new_from_slice(secret).expect("HMAC key material is valid");
    m.update(msg.as_bytes());
    m.finalize().into_bytes().to_vec()
}

fn session_msg(expires: u64, nonce: &str) -> String {
    format!("cb-web-v1|{expires:x}|{nonce}")
}

/// One verified panel session (the expiry lives inside the signed cookie).
#[derive(Debug, Clone)]
pub(super) struct Session {
    pub nonce: String,
}

/// Panel auth material: admin key + derived session secret + login limiter.
pub(super) struct Auth {
    key: SecretString,
    secret: [u8; 32],
    limiter: Mutex<RateLimiter>,
}

impl Auth {
    /// Builds the auth from a validated panel key.
    pub fn new(key: SecretString) -> Self {
        let mut h = Sha256::new();
        h.update(key.expose_secret().as_bytes());
        h.update(b"|cb-web-session-v1");
        let secret: [u8; 32] = h.finalize().into();
        Self {
            key,
            secret,
            limiter: Mutex::new(RateLimiter::default()),
        }
    }

    /// Constant-time check of a login attempt against the panel key.
    pub fn check_key(&self, provided: &str) -> bool {
        ct_eq(provided, self.key.expose_secret())
    }

    /// Creates a fresh session; returns the `Set-Cookie` value and session.
    pub fn new_session(&self) -> (String, Session) {
        let mut nonce_bytes = [0u8; 16];
        rand::rng().fill_bytes(&mut nonce_bytes);
        let nonce = hex(&nonce_bytes);
        let expires = crate::state::now_secs() as u64 + SESSION_TTL_SECS;
        let sig = hex(&mac(&self.secret, &session_msg(expires, &nonce)));
        let value = format!("{expires:x}.{nonce}.{sig}");
        let cookie = format!(
            "{COOKIE_NAME}={value}; Path=/; HttpOnly; SameSite=Lax; Secure; Max-Age={SESSION_TTL_SECS}"
        );
        (cookie, Session { nonce })
    }

    /// Verifies a cookie value; returns the session when intact and unexpired.
    pub fn verify(&self, cookie_value: &str) -> Option<Session> {
        let mut parts = cookie_value.split('.');
        let expires_hex = parts.next()?;
        let nonce = parts.next()?;
        let sig = parts.next()?;
        if parts.next().is_some() || nonce.len() != 32 || sig.len() != 64 {
            return None;
        }
        let expires = u64::from_str_radix(expires_hex, 16).ok()?;
        if crate::state::now_secs() as u64 >= expires {
            return None;
        }
        let expected = mac(&self.secret, &session_msg(expires, nonce));
        let ok = bool::from(sig.as_bytes().ct_eq(hex(&expected).as_bytes()));
        if ok {
            Some(Session {
                nonce: nonce.to_string(),
            })
        } else {
            None
        }
    }

    /// Per-session CSRF token (bound to the session nonce).
    pub fn csrf_for(&self, nonce: &str) -> String {
        hex(&mac(&self.secret, &format!("csrf|{nonce}")))
    }

    /// Validates a submitted CSRF token against the session nonce.
    pub fn verify_csrf(&self, nonce: &str, token: &str) -> bool {
        !nonce.is_empty() && ct_eq(token, &self.csrf_for(nonce))
    }

    /// Returns `Err(remaining lockout seconds)` when this IP is locked out.
    pub fn login_allowed(&self, ip: &str) -> Result<(), u64> {
        self.limiter.lock().check(ip)
    }

    /// Records a failed login for this IP.
    pub fn login_failed(&self, ip: &str) {
        self.limiter.lock().record_fail(ip);
    }

    /// Clears failures for this IP after a successful login.
    pub fn login_succeeded(&self, ip: &str) {
        self.limiter.lock().reset(ip);
    }
}

/// Per-IP login failure tracker: 5 failures inside 10 min -> 15 min lockout.
#[derive(Default)]
struct RateLimiter {
    entries: HashMap<String, Entry>,
}

#[derive(Default)]
struct Entry {
    fails: VecDeque<f64>,
    locked_until: f64,
}

impl RateLimiter {
    fn check(&mut self, ip: &str) -> Result<(), u64> {
        let now = crate::state::now_secs();
        if let Some(e) = self.entries.get(ip) {
            if now < e.locked_until {
                return Err((e.locked_until - now).ceil() as u64);
            }
        }
        Ok(())
    }

    fn record_fail(&mut self, ip: &str) {
        if self.entries.len() >= MAX_TRACKED_IPS && !self.entries.contains_key(ip) {
            self.entries.clear();
        }
        let now = crate::state::now_secs();
        let entry = self.entries.entry(ip.to_string()).or_default();
        if now < entry.locked_until {
            return; // already locked: ignore extra failures
        }
        entry.fails.push_back(now);
        while entry
            .fails
            .front()
            .is_some_and(|t| now - *t > LOGIN_WINDOW_SECS)
        {
            entry.fails.pop_front();
        }
        if entry.fails.len() >= LOGIN_MAX_FAILS {
            entry.locked_until = now + LOGIN_LOCKOUT_SECS;
            entry.fails.clear();
        }
    }

    fn reset(&mut self, ip: &str) {
        self.entries.remove(ip);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn test_auth() -> Auth {
        Auth::new(SecretString::new("panel-test-key-0123456789abcdef".into()))
    }

    #[test]
    fn constant_time_equality_matches_plain_equality() {
        assert!(ct_eq("abc", "abc"));
        assert!(!ct_eq("abc", "abd"));
        assert!(!ct_eq("abc", "abcd"));
        assert!(!ct_eq("", "a"));
        assert!(ct_eq("", ""));
    }

    #[test]
    fn session_round_trip_verifies_and_rejects_tampering() {
        let auth = test_auth();
        let (cookie, sess) = auth.new_session();
        let value = cookie
            .split("; ")
            .next()
            .and_then(|kv| kv.strip_prefix(&format!("{COOKIE_NAME}=")))
            .expect("cookie carries the session value")
            .to_string();
        assert_eq!(value.split('.').nth(1), Some(sess.nonce.as_str()));
        let verified = auth.verify(&value).expect("fresh session verifies");
        assert_eq!(verified.nonce, sess.nonce);

        // tampered signature must not verify: swap the first hex digit to a
        // GUARANTEED-different digit (0<->1), so the mutation can never
        // reproduce the original string regardless of the random session.
        let tampered = {
            let mut chunks: Vec<String> = value.split('.').map(str::to_string).collect();
            let sig = chunks.pop().expect("three parts");
            let head = if sig.starts_with('0') { "1" } else { "0" };
            chunks.push(format!("{head}{}", &sig[1..]));
            chunks.join(".")
        };
        assert!(auth.verify(&tampered).is_none());
        assert_ne!(tampered, value, "tamper must actually change the value");

        // tampered nonce must not verify either (same guaranteed swap).
        let tampered_nonce = {
            let mut chunks: Vec<String> = value.split('.').map(str::to_string).collect();
            let sig = chunks.pop().expect("three parts");
            let nonce = chunks.pop().expect("three parts");
            let head = if nonce.starts_with('0') { "1" } else { "0" };
            chunks.push(format!("{head}{}", &nonce[1..]));
            chunks.push(sig);
            chunks.join(".")
        };
        assert!(auth.verify(&tampered_nonce).is_none());
        assert_ne!(tampered_nonce, value);

        // a second session must produce a different nonce
        let (_, other) = auth.new_session();
        assert_ne!(other.nonce, sess.nonce);
    }

    #[test]
    fn expired_session_is_rejected() {
        let auth = test_auth();
        let expired = crate::state::now_secs() as u64 - 10;
        let nonce = hex(&[0x11u8; 16]);
        let sig = hex(&mac(&auth.secret, &session_msg(expired, &nonce)));
        let value = format!("{expired:x}.{nonce}.{sig}");
        assert!(auth.verify(&value).is_none(), "expired must not verify");
    }

    #[test]
    fn garbage_cookies_are_rejected() {
        let auth = test_auth();
        for junk in ["", "x", "a.b.c.d", "1x.22.33", "ff.zz.yy"] {
            assert!(auth.verify(junk).is_none(), "junk {junk:?} must fail");
        }
    }

    #[test]
    fn csrf_token_binds_to_the_session_nonce() {
        let auth = test_auth();
        let a = auth.csrf_for("nonce-a");
        let b = auth.csrf_for("nonce-b");
        assert_ne!(a, b);
        assert!(auth.verify_csrf("nonce-a", &a));
        assert!(!auth.verify_csrf("nonce-a", &b));
        assert!(!auth.verify_csrf("nonce-a", ""));
        assert!(!auth.verify_csrf("", &a));
    }

    #[test]
    fn wrong_key_is_rejected_right_key_passes() {
        let auth = test_auth();
        assert!(!auth.check_key("wrong-key"));
        assert!(!auth.check_key(""));
        assert!(auth.check_key("panel-test-key-0123456789abcdef"));
    }

    #[test]
    fn rate_limiter_locks_after_five_failures_then_resets() {
        let mut rl = RateLimiter::default();
        for _ in 0..4 {
            rl.record_fail("1.2.3.4");
            assert!(rl.check("1.2.3.4").is_ok(), "4 failures stay allowed");
        }
        rl.record_fail("1.2.3.4");
        assert!(rl.check("1.2.3.4").is_err(), "5th failure triggers lockout");
        rl.reset("1.2.3.4");
        assert!(rl.check("1.2.3.4").is_ok(), "reset clears the lockout");
        assert!(rl.check("9.9.9.9").is_ok(), "other IPs unaffected");
    }

    #[test]
    fn hex_encoding_is_lowercase_and_padded() {
        assert_eq!(hex(&[0x00, 0x0f, 0xff]), "000fff");
        assert_eq!(hex(&[]), "");
    }
}
