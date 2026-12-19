//! In-process web admin panel (axum).
//!
//! Scope: the owner's control surface for everything the bot runs —
//! overview, members, moderation, tickets, economy, social, rooms, shop,
//! content, community, streamers, system — served by the bot binary itself
//! on the hosting plan's single public port. No reverse proxy, no second
//! deployment, no extra hosting.
//!
//! Enablement (both required):
//! - `ADMIN_PANEL_KEY` (>= 24 chars) — without it the panel never starts;
//! - a public port env var (`PORT`, `SERVER_PORT` or `PANEL_PORT`).
//!
//! Hardening: constant-time key check, HMAC-signed session cookies
//! (`HttpOnly`/`SameSite=Lax`/`Secure`, 8 h), per-session CSRF tokens,
//! per-IP login lockout, security headers, `no-store`, no external assets.

pub(super) mod auth;
mod html;
mod pages;

use std::sync::Arc;

use axum::extract::Request;
use axum::http::{header, HeaderValue, StatusCode};
use axum::middleware::Next;
use axum::response::Response;
use axum::routing::{get, post};
use axum::Router;
use secrecy::SecretString;

use crate::state::BotState;

/// Shared handler state (fields are private to the `web` module tree).
pub struct WebState {
    bot: Arc<BotState>,
    auth: auth::Auth,
}

type CState = Arc<WebState>;

/// Reads `ADMIN_PANEL_KEY`; `None` keeps the panel completely offline.
/// Keys shorter than 24 chars are rejected (logged, panel disabled).
pub fn panel_key_from_env() -> Option<SecretString> {
    let raw = std::env::var("ADMIN_PANEL_KEY").ok()?;
    let trimmed = raw.trim().to_string();
    if trimmed.len() < auth::MIN_KEY_LEN {
        tracing::warn!(
            "ADMIN_PANEL_KEY too short (< {} chars) — web panel stays disabled",
            auth::MIN_KEY_LEN
        );
        return None;
    }
    Some(SecretString::new(trimmed.into()))
}

/// Resolves the public bind address from the hosting-provided port env vars.
pub fn bind_addr_from_env() -> Option<std::net::SocketAddr> {
    for var in ["PORT", "SERVER_PORT", "PANEL_PORT"] {
        if let Ok(value) = std::env::var(var) {
            if let Ok(port) = value.trim().parse::<u16>() {
                if port != 0 {
                    return Some(std::net::SocketAddr::from(([0, 0, 0, 0], port)));
                }
            }
        }
    }
    None
}

/// Builds the panel router (also the entry point used by tests).
pub fn build_router(bot: Arc<BotState>, key: SecretString) -> Router {
    let state: CState = Arc::new(WebState {
        bot,
        auth: auth::Auth::new(key),
    });
    Router::new()
        .route("/", get(pages::overview))
        .route("/login", get(pages::login_get).post(pages::login_post))
        .route("/logout", post(pages::logout_post))
        .route("/members", get(pages::members))
        .route("/moderation", get(pages::moderation))
        .route("/tickets", get(pages::tickets))
        .route("/economy", get(pages::economy))
        .route("/social", get(pages::social))
        .route("/rooms", get(pages::rooms))
        .route("/shop", get(pages::shop))
        .route("/content", get(pages::content))
        .route("/community", get(pages::community))
        .route("/streamers", get(pages::streamers))
        .route("/system", get(pages::system))
        .route("/action/warning-clear", post(pages::action_warning_clear))
        .fallback(|| async {
            (
                StatusCode::NOT_FOUND,
                "404 — الصفحة غير موجودة / page not found",
            )
        })
        .layer(axum::middleware::from_fn(request_pipeline))
        .with_state(state)
}

/// One pipeline for every request: access log + security headers.
async fn request_pipeline(req: Request, next: Next) -> Response {
    let method = req.method().clone();
    let path = req.uri().path().to_string();
    let mut res = next.run(req).await;
    let h = res.headers_mut();
    h.insert(header::X_FRAME_OPTIONS, HeaderValue::from_static("DENY"));
    h.insert(
        header::X_CONTENT_TYPE_OPTIONS,
        HeaderValue::from_static("nosniff"),
    );
    h.insert(
        header::REFERRER_POLICY,
        HeaderValue::from_static("no-referrer"),
    );
    h.insert(
        header::CONTENT_SECURITY_POLICY,
        HeaderValue::from_static(
            "default-src 'none'; style-src 'unsafe-inline'; img-src 'self' data:; \
             form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
        ),
    );
    h.insert(header::CACHE_CONTROL, HeaderValue::from_static("no-store"));
    h.insert(
        header::STRICT_TRANSPORT_SECURITY,
        HeaderValue::from_static("max-age=31536000"),
    );
    tracing::info!("web {} {} -> {}", method, path, res.status());
    res
}

/// Binds the public port and serves the panel until process shutdown.
/// Called from `run_bot` in a spawned task after the key check passes.
pub async fn serve(bot: Arc<BotState>, key: SecretString) {
    let Some(addr) = bind_addr_from_env() else {
        tracing::info!(
            "web panel has no public port (PORT/SERVER_PORT/PANEL_PORT) — staying offline"
        );
        return;
    };
    let router = build_router(bot, key);
    match tokio::net::TcpListener::bind(addr).await {
        Ok(listener) => {
            tracing::info!("web admin panel listening on http://{addr}");
            if let Err(e) = axum::serve(
                listener,
                router.into_make_service_with_connect_info::<std::net::SocketAddr>(),
            )
            .await
            {
                tracing::error!("web panel stopped: {e}");
            }
        }
        // Expected across supervisor restarts: the panel task from the
        // previous session survives the crash and keeps serving, so a new
        // session must not scream about the port it already owns.
        Err(e) if e.kind() == std::io::ErrorKind::AddrInUse => {
            tracing::warn!(
                "web panel port {addr} already serving from a previous session — leaving it"
            );
        }
        Err(e) => tracing::error!("web panel could not bind {addr}: {e}"),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Serializes every test that mutates process environment variables.
    /// `set_var`/`remove_var` race concurrent `getenv` reads on POSIX (the
    /// reason Rust made them unsafe in edition 2024), and libtest runs tests
    /// in parallel threads — so env-touching tests must hold this lock for
    /// their whole body or CI hits intermittent torn reads.
    static ENV_LOCK: std::sync::Mutex<()> = std::sync::Mutex::new(());

    fn env_guard() -> std::sync::MutexGuard<'static, ()> {
        ENV_LOCK
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
    }

    #[test]
    fn bind_addr_prefers_port_then_server_port_then_panel_port() {
        let _env = env_guard();
        // The helper reads env vars; run the scenarios sequentially.
        std::env::remove_var("PORT");
        std::env::remove_var("SERVER_PORT");
        std::env::remove_var("PANEL_PORT");
        assert!(bind_addr_from_env().is_none(), "no port vars -> no bind");
        std::env::set_var("PORT", "8123");
        assert_eq!(
            bind_addr_from_env().map(|a| a.to_string()),
            Some("0.0.0.0:8123".into())
        );
        std::env::set_var("SERVER_PORT", "9000");
        assert_eq!(
            bind_addr_from_env().map(|a| a.to_string()),
            Some("0.0.0.0:8123".into()),
            "PORT wins over SERVER_PORT"
        );
        std::env::remove_var("PORT");
        assert_eq!(
            bind_addr_from_env().map(|a| a.to_string()),
            Some("0.0.0.0:9000".into()),
            "SERVER_PORT used when PORT absent"
        );
        std::env::set_var("PANEL_PORT", "8080");
        std::env::remove_var("SERVER_PORT");
        assert_eq!(
            bind_addr_from_env().map(|a| a.to_string()),
            Some("0.0.0.0:8080".into())
        );
        std::env::set_var("PANEL_PORT", "not-a-port");
        assert!(bind_addr_from_env().is_none(), "invalid port ignored");
        std::env::remove_var("PANEL_PORT");
    }

    #[test]
    fn panel_key_requires_24_chars() {
        let _env = env_guard();
        use secrecy::ExposeSecret;
        std::env::remove_var("ADMIN_PANEL_KEY");
        assert!(panel_key_from_env().is_none(), "unset key -> no panel");
        std::env::set_var("ADMIN_PANEL_KEY", "short");
        assert!(panel_key_from_env().is_none(), "short key -> no panel");
        std::env::set_var("ADMIN_PANEL_KEY", "  a-long-enough-panel-key-0123456789  ");
        let key = panel_key_from_env().expect("valid key accepted");
        assert_eq!(key.expose_secret(), "a-long-enough-panel-key-0123456789");
        std::env::remove_var("ADMIN_PANEL_KEY");
    }

    /// End-to-end panel flow: auth gate -> login -> all pages -> CSRF-guarded
    /// write action. Runs against a temp database with the real router.
    #[tokio::test]
    async fn panel_flow_end_to_end() {
        use axum::body::Body;
        use axum::http::{header, Method, StatusCode};
        use secrecy::SecretString;
        use tower::ServiceExt;

        // Env setup under the global env lock, released BEFORE any await:
        // only the config read needs the environment; the router flow below
        // never touches env vars again.
        let config = {
            let _env = env_guard();
            std::env::set_var("DISCORD_TOKEN", "panel-test-token-not-real");
            std::env::set_var("OWNER_IDS", "111111111111111111");
            std::env::set_var("PRIMARY_GUILD_ID", "222222222222222222");
            discord_adapter::BotConfig::from_env().expect("config")
        };

        let dir = tempfile::TempDir::new().expect("temp dir");
        let db = storage_sqlite::Db::open(&dir.path().join("panel.db")).expect("temp db opens");
        {
            let conn = db.lock().expect("db lock");
            storage_sqlite::bootstrap(&conn).expect("bootstrap");
        }
        let bot = crate::state::BotState::new(config, db);
        let key = "panel-e2e-key-0123456789abcdefgh";
        let router = build_router(bot.clone(), SecretString::new(key.into()));

        async fn body_text(res: axum::response::Response) -> String {
            let bytes = http_body_util::BodyExt::collect(res.into_body())
                .await
                .expect("body")
                .to_bytes();
            String::from_utf8_lossy(&bytes).into_owned()
        }

        // 1. Unauthenticated overview redirects to /login.
        let res = router
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/")
                    .body(Body::empty())
                    .expect("req"),
            )
            .await
            .expect("serve");
        assert_eq!(res.status(), StatusCode::SEE_OTHER);
        assert_eq!(
            res.headers()
                .get(header::LOCATION)
                .map(|v| v.to_str().expect("ascii")),
            Some("/login")
        );

        // 2. Login page renders the bilingual shell.
        let res = router
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/login")
                    .body(Body::empty())
                    .expect("req"),
            )
            .await
            .expect("serve");
        assert_eq!(res.status(), StatusCode::OK);
        let page = body_text(res).await;
        assert!(page.contains("لوحة تحكم المسؤول"), "arabic shell present");
        assert!(page.contains("Owner control panel"), "english line present");

        // 3. Wrong key is rejected and does not set a session cookie.
        let res = router
            .clone()
            .oneshot(
                Request::builder()
                    .method(Method::POST)
                    .uri("/login")
                    .header(header::CONTENT_TYPE, "application/x-www-form-urlencoded")
                    .body(Body::from("key=wrong-key-entirely"))
                    .expect("req"),
            )
            .await
            .expect("serve");
        assert_eq!(res.status(), StatusCode::UNAUTHORIZED);
        assert!(res.headers().get(header::SET_COOKIE).is_none());

        // 4. Correct key issues the session cookie.
        let res = router
            .clone()
            .oneshot(
                Request::builder()
                    .method(Method::POST)
                    .uri("/login")
                    .header(header::CONTENT_TYPE, "application/x-www-form-urlencoded")
                    .body(Body::from(format!("key={key}")))
                    .expect("req"),
            )
            .await
            .expect("serve");
        assert_eq!(res.status(), StatusCode::SEE_OTHER);
        let set_cookie = res
            .headers()
            .get(header::SET_COOKIE)
            .expect("session cookie issued")
            .to_str()
            .expect("ascii")
            .to_string();
        assert!(set_cookie.starts_with("cb_session="));
        assert!(set_cookie.contains("HttpOnly") && set_cookie.contains("Secure"));
        let cookie_pair = set_cookie.split(';').next().expect("kv pair").to_string();

        // 5. Authenticated overview renders with brand + security headers.
        let res = router
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/")
                    .header(header::COOKIE, cookie_pair.as_str())
                    .body(Body::empty())
                    .expect("req"),
            )
            .await
            .expect("serve");
        assert_eq!(res.status(), StatusCode::OK);
        assert_eq!(
            res.headers()
                .get(header::X_FRAME_OPTIONS)
                .map(|v| v.to_str().expect("ascii")),
            Some("DENY")
        );
        let page = body_text(res).await;
        assert!(page.contains("Clan of Brothers"), "brand present");
        assert!(page.contains("نقاط الخبرة"), "overview cards present");

        // 6. Every section page renders for the session.
        for path in [
            "/members",
            "/moderation",
            "/tickets",
            "/economy",
            "/social",
            "/rooms",
            "/shop",
            "/content",
            "/community",
            "/streamers",
            "/system",
        ] {
            let res = router
                .clone()
                .oneshot(
                    Request::builder()
                        .uri(path)
                        .header(header::COOKIE, cookie_pair.as_str())
                        .body(Body::empty())
                        .expect("req"),
                )
                .await
                .expect("serve");
            assert_eq!(res.status(), StatusCode::OK, "GET {path} must render");
        }

        // 7. The write action rejects a missing CSRF token.
        let res = router
            .clone()
            .oneshot(
                Request::builder()
                    .method(Method::POST)
                    .uri("/action/warning-clear")
                    .header(header::CONTENT_TYPE, "application/x-www-form-urlencoded")
                    .header(header::COOKIE, cookie_pair.as_str())
                    .body(Body::from("warning_id=1"))
                    .expect("req"),
            )
            .await
            .expect("serve");
        assert_eq!(res.status(), StatusCode::FORBIDDEN);

        // 8. Seeded warning is cleared through the CSRF-guarded action.
        bot.db
            .with_conn(|c| {
                c.execute(
                    "INSERT INTO warnings (guild_id, user_id, reason, by_id, created_at) VALUES (222222222222222222, 333, 'test reason', 111, 1700000000)",
                    [],
                )
                .map_err(|e| e.into())
            })
            .expect("seed warning");
        let res = router
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/moderation")
                    .header(header::COOKIE, cookie_pair.as_str())
                    .body(Body::empty())
                    .expect("req"),
            )
            .await
            .expect("serve");
        let page = body_text(res).await;
        let marker = "name=\"csrf\" value=\"";
        let start = page.find(marker).expect("csrf input present") + marker.len();
        let csrf = page[start..start + 64].to_string();

        let res = router
            .clone()
            .oneshot(
                Request::builder()
                    .method(Method::POST)
                    .uri("/action/warning-clear")
                    .header(header::CONTENT_TYPE, "application/x-www-form-urlencoded")
                    .header(header::COOKIE, cookie_pair.as_str())
                    .body(Body::from(format!("warning_id=1&csrf={csrf}")))
                    .expect("req"),
            )
            .await
            .expect("serve");
        assert_eq!(res.status(), StatusCode::SEE_OTHER, "clear succeeds");
        let remaining = bot
            .db
            .with_conn(|c| {
                c.query_row("SELECT COUNT(*) FROM warnings", [], |r| r.get::<_, i64>(0))
                    .map_err(|e| e.into())
            })
            .expect("count");
        assert_eq!(remaining, 0, "warning removed from the database");

        // 9. Unknown page falls back to 404.
        let res = router
            .oneshot(
                Request::builder()
                    .uri("/nope")
                    .header(header::COOKIE, cookie_pair.as_str())
                    .body(Body::empty())
                    .expect("req"),
            )
            .await
            .expect("serve");
        assert_eq!(res.status(), StatusCode::NOT_FOUND);
        let _ = key; // key used above via format!
    }
}
