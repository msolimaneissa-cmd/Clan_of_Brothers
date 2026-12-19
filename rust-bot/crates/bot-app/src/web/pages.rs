//! Panel page handlers: login/logout, one page per bot service domain, and
//! the guarded write action (warning clear).
//!
//! Every page is session-gated; every POST validates the session CSRF token.
//! All reads go through `Db::with_conn` (the single-writer access layer) and
//! are guild-scoped to `PRIMARY_GUILD_ID`. Read limits keep responses small
//! (the hosting envelope is 256 MB).

use std::collections::HashMap;
use std::sync::Arc;

use axum::extract::{ConnectInfo, Request, State};
use axum::http::header::SET_COOKIE;
use axum::http::{HeaderMap, HeaderValue, StatusCode};
use axum::response::{IntoResponse, Redirect, Response};
use rusqlite::params;
use storage_sqlite::store::{self, LeaderboardPeriod};
use storage_sqlite::StorageError;

use super::auth::{self, Auth, Session};
use super::html::{self, Cell, PILL_BAD, PILL_INFO, PILL_MUT, PILL_OK, PILL_WARN};
use super::WebState;

type CState = Arc<WebState>;

/// Heartbeat staleness threshold (mirrors the /health command contract).
const HEARTBEAT_STALE_SECS: f64 = 900.0;

// ─────────────────────────── session plumbing ───────────────────────────

fn session_cookie(headers: &HeaderMap) -> Option<&str> {
    let raw = headers.get(axum::http::header::COOKIE)?.to_str().ok()?;
    let prefix = format!("{}=", auth::COOKIE_NAME);
    raw.split(';')
        .find_map(|p| p.trim().strip_prefix(prefix.as_str()))
}

fn guard(auth: &Auth, headers: &HeaderMap) -> Result<Session, Response> {
    match session_cookie(headers).and_then(|v| auth.verify(v)) {
        Some(sess) => Ok(sess),
        None => Err(Redirect::to("/login").into_response()),
    }
}

fn ip_of(req: &Request) -> String {
    req.extensions()
        .get::<ConnectInfo<std::net::SocketAddr>>()
        .map(|ci| ci.0.ip().to_string())
        .unwrap_or_else(|| "unknown".to_string())
}

fn forbidden() -> Response {
    (StatusCode::FORBIDDEN, "403 — طلب غير موثّق / forbidden").into_response()
}

/// Percent-decoding for form values (browser submission is urlencoded).
fn url_decode(s: &str) -> String {
    let b = s.as_bytes();
    let mut out = Vec::with_capacity(b.len());
    let mut i = 0;
    while i < b.len() {
        match b[i] {
            b'%' if i + 2 < b.len() => {
                let hi = (b[i + 1] as char).to_digit(16);
                let lo = (b[i + 2] as char).to_digit(16);
                if let (Some(hi), Some(lo)) = (hi, lo) {
                    out.push(((hi * 16) + lo) as u8);
                    i += 3;
                } else {
                    out.push(b[i]);
                    i += 1;
                }
            }
            b'+' => {
                out.push(b' ');
                i += 1;
            }
            c => {
                out.push(c);
                i += 1;
            }
        }
    }
    String::from_utf8_lossy(&out).into_owned()
}

/// Parses an `application/x-www-form-urlencoded` body into a field map.
fn form_fields(body: &[u8]) -> HashMap<String, String> {
    let s = String::from_utf8_lossy(body);
    s.split('&')
        .filter(|pair| !pair.is_empty())
        .map(|pair| {
            let mut it = pair.splitn(2, '=');
            let k = url_decode(it.next().unwrap_or(""));
            let v = url_decode(it.next().unwrap_or(""));
            (k, v)
        })
        .collect()
}

// ─────────────────────────── data access ───────────────────────────

/// Runs a read through the serialized DB layer; failures log and degrade to
/// empty results instead of breaking the page.
fn fetch<T>(
    bot: &WebState,
    what: &str,
    f: impl FnOnce(&rusqlite::Connection) -> Result<T, StorageError>,
) -> Option<T> {
    match bot.bot.db.with_conn(f) {
        Ok(v) => Some(v),
        Err(e) => {
            tracing::warn!("panel query failed ({what}): {e}");
            None
        }
    }
}

/// Runs a SELECT and maps rows to display cells.
fn rows(
    bot: &WebState,
    what: &str,
    sql: &str,
    p: impl rusqlite::Params,
    map: impl Fn(&rusqlite::Row) -> rusqlite::Result<Vec<Cell>>,
) -> Vec<Vec<Cell>> {
    fetch(bot, what, |c| {
        let mut stmt = c.prepare(sql)?;
        let mapped = stmt.query_map(p, map)?;
        Ok(mapped.collect::<Result<Vec<_>, _>>()?)
    })
    .unwrap_or_default()
}

/// Runs a scalar SELECT; failures render as 0.
fn scalar(bot: &WebState, what: &str, sql: &str, p: impl rusqlite::Params) -> i64 {
    fetch(bot, what, |c| {
        c.query_row(sql, p, |r| r.get::<_, i64>(0))
            .map_err(|e| e.into())
    })
    .unwrap_or(0)
}

fn guild_id(bot: &WebState) -> u64 {
    bot.bot.config.primary_guild().get()
}

fn state_pill(state: &str) -> Cell {
    match state {
        "open" | "sent" | "approved" | "resolved" => Cell::pill(state, PILL_OK),
        "closing" | "pending" | "approving" | "reserved" | "unknown" | "disputed" => {
            Cell::pill(state, PILL_WARN)
        }
        "closed" | "rejected" | "cancelled" | "expired" | "failed" => Cell::pill(state, PILL_MUT),
        other => Cell::pill(other, PILL_INFO),
    }
}

fn on_off(v: i64) -> Cell {
    if v != 0 {
        Cell::pill("مفعّل", PILL_OK)
    } else {
        Cell::pill("مقفول", PILL_MUT)
    }
}

// ─────────────────────────── auth pages ───────────────────────────

pub(super) async fn login_get(State(st): State<CState>, req: Request) -> Response {
    if guard(&st.auth, req.headers()).is_ok() {
        return Redirect::to("/").into_response();
    }
    super::html::login_page(None).into_response()
}

pub(super) async fn login_post(State(st): State<CState>, req: Request) -> Response {
    let ip = ip_of(&req);
    if let Err(secs) = st.auth.login_allowed(&ip) {
        let mins = (secs / 60).max(1);
        return (
            StatusCode::TOO_MANY_REQUESTS,
            super::html::login_page(Some(&format!(
                "محاولات كتير غلط — اللوحة مقفولة مؤقتًا، حاول بعد {mins} دقيقة"
            ))),
        )
            .into_response();
    }
    let body = match axum::body::to_bytes(req.into_body(), 16 * 1024).await {
        Ok(b) => b,
        Err(_) => return (StatusCode::BAD_REQUEST, "طلب تالف").into_response(),
    };
    let key = form_fields(&body).get("key").cloned().unwrap_or_default();
    if key.is_empty() || !st.auth.check_key(&key) {
        st.auth.login_failed(&ip);
        tracing::warn!("panel: failed login attempt from {ip}");
        return (
            StatusCode::UNAUTHORIZED,
            super::html::login_page(Some("المفتاح غلط — حاول تاني")),
        )
            .into_response();
    }
    st.auth.login_succeeded(&ip);
    let (cookie, _sess) = st.auth.new_session();
    let mut res = Redirect::to("/").into_response();
    if let Ok(hv) = HeaderValue::from_str(&cookie) {
        res.headers_mut().insert(SET_COOKIE, hv);
    }
    tracing::info!("panel: login ok from {ip}");
    res
}

pub(super) async fn logout_post(State(st): State<CState>, req: Request) -> Response {
    let Some(sess) = session_cookie(req.headers()).and_then(|v| st.auth.verify(v)) else {
        return Redirect::to("/login").into_response();
    };
    let body = match axum::body::to_bytes(req.into_body(), 16 * 1024).await {
        Ok(b) => b,
        Err(_) => return Redirect::to("/login").into_response(),
    };
    let ok = form_fields(&body)
        .get("csrf")
        .is_some_and(|csrf| st.auth.verify_csrf(&sess.nonce, csrf));
    if !ok {
        return forbidden();
    }
    let mut res = Redirect::to("/login").into_response();
    let clear = format!(
        "{}=; Path=/; HttpOnly; SameSite=Lax; Secure; Max-Age=0",
        auth::COOKIE_NAME
    );
    if let Ok(hv) = HeaderValue::from_str(&clear) {
        res.headers_mut().insert(SET_COOKIE, hv);
    }
    tracing::info!("panel: logout");
    res
}

// ─────────────────────────── overview ───────────────────────────

pub(super) async fn overview(State(st): State<CState>, req: Request) -> Response {
    let Ok(sess) = guard(&st.auth, req.headers()) else {
        return Redirect::to("/login").into_response();
    };
    let csrf = st.auth.csrf_for(&sess.nonce);
    let g = guild_id(&st);

    #[derive(Default)]
    struct Counts {
        xp: i64,
        warnings: i64,
        suggestions: i64,
        tickets_open: i64,
        game_rooms: i64,
        temp_voices: i64,
        streamers: i64,
        services: i64,
        deals: i64,
        members: i64,
        gifts: i64,
        anti_nuke: i64,
        verified: i64,
        migrations: i64,
    }
    let counts = fetch(&st, "overview counts", |c| {
        Ok(Counts {
            xp: c.query_row(
                "SELECT COUNT(*) FROM xp WHERE guild_id=?1",
                params![g as i64],
                |r| r.get(0),
            )?,
            warnings: c.query_row(
                "SELECT COUNT(*) FROM warnings WHERE guild_id=?1",
                params![g as i64],
                |r| r.get(0),
            )?,
            suggestions: c.query_row(
                "SELECT COUNT(*) FROM suggestions WHERE guild_id=?1",
                params![g as i64],
                |r| r.get(0),
            )?,
            tickets_open: c.query_row(
                "SELECT COUNT(*) FROM ticket_lifecycle WHERE guild_id=?1 AND state<>'closed'",
                params![g as i64],
                |r| r.get(0),
            )?,
            game_rooms: c.query_row(
                "SELECT COUNT(*) FROM game_rooms WHERE guild_id=?1",
                params![g as i64],
                |r| r.get(0),
            )?,
            temp_voices: c.query_row(
                "SELECT COUNT(*) FROM temp_voices WHERE guild_id=?1",
                params![g as i64],
                |r| r.get(0),
            )?,
            streamers: c.query_row(
                "SELECT COUNT(*) FROM streamers WHERE guild_id=?1",
                params![g as i64],
                |r| r.get(0),
            )?,
            services: c.query_row(
                "SELECT COUNT(*) FROM services WHERE guild_id=?1",
                params![g as i64],
                |r| r.get(0),
            )?,
            deals: c.query_row(
                "SELECT COUNT(*) FROM shop_deals WHERE guild_id=?1",
                params![g as i64],
                |r| r.get(0),
            )?,
            members: c.query_row(
                "SELECT COUNT(*) FROM member_history WHERE guild_id=?1",
                params![g as i64],
                |r| r.get(0),
            )?,
            gifts: c.query_row(
                "SELECT COUNT(*) FROM gift_transfers WHERE guild_id=?1",
                params![g as i64],
                |r| r.get(0),
            )?,
            anti_nuke: c.query_row(
                "SELECT COUNT(*) FROM anti_nuke_events WHERE guild_id=?1",
                params![g as i64],
                |r| r.get(0),
            )?,
            verified: c.query_row(
                "SELECT COUNT(*) FROM verification_events WHERE guild_id=?1",
                params![g as i64],
                |r| r.get(0),
            )?,
            migrations: c.query_row("SELECT COUNT(*) FROM schema_migrations", params![], |r| {
                r.get(0)
            })?,
        })
    })
    .unwrap_or_default();

    let (stale, live) = {
        let map = st.bot.task_heartbeats.lock();
        let now = crate::state::now_secs();
        let stale = map
            .values()
            .filter(|t| now - *t > HEARTBEAT_STALE_SECS)
            .count();
        (stale, map.len())
    };
    let uptime = st.bot.started_at.elapsed().as_secs_f64();
    let db_bytes = std::fs::metadata(st.bot.db.path())
        .map(|m| m.len())
        .unwrap_or(0);
    let db_size = if db_bytes >= 1 << 20 {
        format!("{:.1} MB", db_bytes as f64 / (1 << 20) as f64)
    } else {
        format!("{:.0} KB", db_bytes as f64 / 1024.0)
    };

    let mut body = String::new();
    body.push_str(&html::cards(&[
        ("مدة التشغيل / uptime", html::fmt_duration(uptime)),
        ("حجم القاعدة / db size", db_size),
        ("أعضاء مسجّلون / tracked", counts.members.to_string()),
        ("نقاط الخبرة / xp rows", counts.xp.to_string()),
        (
            "تذاكر مفتوحة / open tickets",
            counts.tickets_open.to_string(),
        ),
        ("تحذيرات / warnings", counts.warnings.to_string()),
        ("مبدعين / streamers", counts.streamers.to_string()),
        ("خدمات المتجر / services", counts.services.to_string()),
        ("غرف جيم / game rooms", counts.game_rooms.to_string()),
        ("غرف مؤقتة / temp voices", counts.temp_voices.to_string()),
        ("مُتحقّقون / verified", counts.verified.to_string()),
        ("ترحيلات مطبّقة / migrations", counts.migrations.to_string()),
    ]));
    let tasks_cell = if live == 0 {
        Cell::pill("لسه بتحضّر", PILL_MUT)
    } else if stale > 0 {
        Cell::pill(format!("{stale} متأخرة من {live}"), PILL_BAD)
    } else {
        Cell::pill(format!("{live}/{live} شغالة",), PILL_OK)
    };
    body.push_str(&html::section(
        "صحة المهام الخلفية",
        "Background task health",
        html::table(
            &["الحالة", "التفاصيل"],
            &[vec![
                tasks_cell,
                Cell::t("التفاصيل الكاملة في صفحة النظام — details on the System page"),
            ]],
        ),
    ));
    body.push_str(&html::section(
        "ملخص الخدمات",
        "Service summary",
        html::table(
            &["القسم", "العدد", "الصفحة"],
            &[
                vec![
                    Cell::t("الإشراف"),
                    Cell::l(counts.warnings),
                    Cell::t("تحذيرات مسجّلة — صفحة الإشراف"),
                ],
                vec![
                    Cell::t("الاقتصاد"),
                    Cell::l(counts.gifts),
                    Cell::t("تحويلات هدايا — صفحة الاقتصاد"),
                ],
                vec![
                    Cell::t("المتجر"),
                    Cell::l(format!("{} خدمة / {} صفقة", counts.services, counts.deals)),
                    Cell::t("صفحة المتجر"),
                ],
                vec![
                    Cell::t("المجتمع"),
                    Cell::l(counts.suggestions),
                    Cell::t("اقتراحات — صفحة المجتمع"),
                ],
                vec![
                    Cell::t("الحماية"),
                    Cell::l(counts.anti_nuke),
                    Cell::t("أحداث مكافحة النوكي — صفحة الإشراف"),
                ],
            ],
        ),
    ));
    super::html::layout("النظرة العامة", "Overview", "/", &csrf, body).into_response()
}

// ─────────────────────────── members ───────────────────────────

pub(super) async fn members(State(st): State<CState>, req: Request) -> Response {
    let Ok(sess) = guard(&st.auth, req.headers()) else {
        return Redirect::to("/login").into_response();
    };
    let csrf = st.auth.csrf_for(&sess.nonce);
    let g = guild_id(&st);

    let board =
        store::leaderboard(&st.bot.db, g, LeaderboardPeriod::All, "", 25).unwrap_or_default();
    let board_rows: Vec<Vec<Cell>> = board
        .iter()
        .enumerate()
        .map(|(i, r)| vec![Cell::l(i + 1), Cell::l(r.user_id), Cell::l(r.xp)])
        .collect();

    let month_rows = rows(
        &st,
        "xp_month top",
        "SELECT user_id, xp FROM xp_month WHERE guild_id=?1 AND month=(SELECT MAX(month) FROM xp_month WHERE guild_id=?1) ORDER BY xp DESC LIMIT 10",
        params![g as i64],
        |r| Ok(vec![Cell::l(r.get::<_, i64>(0)?), Cell::l(r.get::<_, i64>(1)?)]),
    );
    let history = rows(
        &st,
        "member history",
        "SELECT user_id, first_joined_at, join_count, last_left_at FROM member_history WHERE guild_id=?1 ORDER BY first_joined_at DESC LIMIT 20",
        params![g as i64],
        |r| {
            Ok(vec![
                Cell::l(r.get::<_, i64>(0)?),
                Cell::l(html::fmt_time(r.get::<_, f64>(1)?)),
                Cell::l(r.get::<_, i64>(2)?),
                Cell::l(html::fmt_time(r.get::<_, f64>(3)?)),
            ])
        },
    );
    let invites = rows(
        &st,
        "invite stats",
        "SELECT user_id, uses FROM invite_stats WHERE guild_id=?1 ORDER BY uses DESC LIMIT 15",
        params![g as i64],
        |r| {
            Ok(vec![
                Cell::l(r.get::<_, i64>(0)?),
                Cell::l(r.get::<_, i64>(1)?),
            ])
        },
    );
    let streaks = rows(
        &st,
        "daily streak",
        "SELECT user_id, last_claim, streak, total FROM daily_streak WHERE guild_id=?1 ORDER BY streak DESC LIMIT 15",
        params![g as i64],
        |r| {
            Ok(vec![
                Cell::l(r.get::<_, i64>(0)?),
                Cell::t(r.get::<_, String>(1)?),
                Cell::l(r.get::<_, i64>(2)?),
                Cell::l(r.get::<_, i64>(3)?),
            ])
        },
    );

    let mut body = String::new();
    body.push_str(&html::section(
        "أعلى الخبرة (الكل)",
        "Leaderboard — all time",
        html::table(&["#", "العضو", "النقاط"], &board_rows),
    ));
    body.push_str(&html::section(
        "أعلى الخبرة (الشهر الحالي)",
        "Leaderboard — current month",
        html::table(&["العضو", "النقاط"], &month_rows),
    ));
    body.push_str(&html::section(
        "أحدث الانضمامات",
        "Recent member history",
        html::table(
            &["العضو", "أول انضمام", "مرات الانضمام", "آخر مغادرة"],
            &history,
        ),
    ));
    body.push_str(&html::section(
        "أعلى الدعوات",
        "Top invites",
        html::table(&["العضو", "الدعوات"], &invites),
    ));
    body.push_str(&html::section(
        "سلاسل الحضور اليومي",
        "Daily streaks",
        html::table(&["العضو", "آخر مطالبة", "السلسلة", "الإجمالي"], &streaks),
    ));
    super::html::layout("الأعضاء", "Members", "/members", &csrf, body).into_response()
}

// ─────────────────────────── moderation ───────────────────────────

pub(super) async fn moderation(State(st): State<CState>, req: Request) -> Response {
    let Ok(sess) = guard(&st.auth, req.headers()) else {
        return Redirect::to("/login").into_response();
    };
    let csrf = st.auth.csrf_for(&sess.nonce);
    let g = guild_id(&st);
    let done = req
        .uri()
        .query()
        .map(|q| q.split('&').any(|kv| kv == "done=1"))
        .unwrap_or(false);

    let warnings = rows(
        &st,
        "warnings",
        "SELECT id, user_id, reason, by_id, created_at FROM warnings WHERE guild_id=?1 ORDER BY created_at DESC LIMIT 50",
        params![g as i64],
        |r| {
            let id: i64 = r.get(0)?;
            Ok(vec![
                Cell::l(id),
                Cell::l(r.get::<_, i64>(1)?),
                Cell::t(html::trunc(&r.get::<_, String>(2)?, 120)),
                Cell::l(r.get::<_, i64>(3)?),
                Cell::l(html::fmt_time(r.get::<_, f64>(4)?)),
                Cell::raw(html::action_form(
                    "/action/warning-clear",
                    &csrf,
                    &[("warning_id", id.to_string())],
                    "مسح",
                )),
            ])
        },
    );
    let strikes = rows(
        &st,
        "profanity strikes",
        "SELECT user_id, strikes, last_offense FROM profanity_strikes WHERE guild_id=?1 ORDER BY strikes DESC LIMIT 20",
        params![g as i64],
        |r| {
            Ok(vec![
                Cell::l(r.get::<_, i64>(0)?),
                Cell::l(r.get::<_, i64>(1)?),
                Cell::l(html::fmt_time(r.get::<_, f64>(2)?)),
            ])
        },
    );
    let anti_nuke = rows(
        &st,
        "anti-nuke events",
        "SELECT id, bucket, created_at FROM anti_nuke_events WHERE guild_id=?1 ORDER BY created_at DESC LIMIT 20",
        params![g as i64],
        |r| {
            Ok(vec![
                Cell::l(r.get::<_, i64>(0)?),
                Cell::t(r.get::<_, String>(1)?),
                Cell::l(html::fmt_time(r.get::<_, f64>(2)?)),
            ])
        },
    );
    let verifications = rows(
        &st,
        "verification events",
        "SELECT user_id, verified_at FROM verification_events WHERE guild_id=?1 ORDER BY verified_at DESC LIMIT 10",
        params![g as i64],
        |r| {
            Ok(vec![
                Cell::l(r.get::<_, i64>(0)?),
                Cell::l(html::fmt_time(r.get::<_, f64>(1)?)),
            ])
        },
    );

    let mut body = String::new();
    if done {
        body.push_str(&html::flash_ok("تم مسح التحذير — warning cleared"));
    }
    body.push_str(&html::section(
        "التحذيرات (الأحدث 50)",
        "Warnings — latest 50",
        html::table(
            &["#", "العضو", "السبب", "بواسطة", "التاريخ", "إجراء"],
            &warnings,
        ),
    ));
    body.push_str(&html::section(
        "مخالفات الشتيمة",
        "Profanity strikes",
        html::table(&["العضو", "المخالفات", "آخر مخالفة"], &strikes),
    ));
    body.push_str(&html::section(
        "أحداث مكافحة النوكي",
        "Anti-nuke events",
        html::table(&["#", "النوع", "التاريخ"], &anti_nuke),
    ));
    body.push_str(&html::section(
        "أحدث عمليات التحقق",
        "Latest verifications",
        html::table(&["العضو", "تاريخ التحقق"], &verifications),
    ));
    super::html::layout("الإشراف", "Moderation", "/moderation", &csrf, body).into_response()
}

// ─────────────────────────── tickets ───────────────────────────

pub(super) async fn tickets(State(st): State<CState>, req: Request) -> Response {
    let Ok(sess) = guard(&st.auth, req.headers()) else {
        return Redirect::to("/login").into_response();
    };
    let csrf = st.auth.csrf_for(&sess.nonce);
    let g = guild_id(&st);
    let open = scalar(
        &st,
        "open tickets",
        "SELECT COUNT(*) FROM ticket_lifecycle WHERE guild_id=?1 AND state<>'closed'",
        params![g as i64],
    );
    let closed = scalar(
        &st,
        "closed tickets",
        "SELECT COUNT(*) FROM ticket_lifecycle WHERE guild_id=?1 AND state='closed'",
        params![g as i64],
    );
    let lifecycle = rows(
        &st,
        "ticket lifecycle",
        "SELECT opener_id, kind, channel_id, state, opened_at FROM ticket_lifecycle WHERE guild_id=?1 ORDER BY opened_at DESC LIMIT 50",
        params![g as i64],
        |r| {
            Ok(vec![
                Cell::l(r.get::<_, i64>(0)?),
                Cell::t(r.get::<_, String>(1)?),
                Cell::l(r.get::<_, i64>(2)?),
                state_pill(&r.get::<_, String>(3)?),
                Cell::l(html::fmt_time(r.get::<_, f64>(4)?)),
            ])
        },
    );
    let ratings = rows(
        &st,
        "ticket ratings",
        "SELECT user_id, service_id, seller_id, state, created_at FROM ticket_rating_requests WHERE guild_id=?1 ORDER BY created_at DESC LIMIT 20",
        params![g as i64],
        |r| {
            Ok(vec![
                Cell::l(r.get::<_, i64>(0)?),
                Cell::l(r.get::<_, i64>(1)?),
                Cell::l(r.get::<_, i64>(2)?),
                state_pill(&r.get::<_, String>(3)?),
                Cell::l(html::fmt_time(r.get::<_, f64>(4)?)),
            ])
        },
    );
    let mut body = String::new();
    body.push_str(&html::cards(&[
        ("تذاكر مفتوحة / open", open.to_string()),
        ("تذاكر مقفولة / closed", closed.to_string()),
    ]));
    body.push_str(&html::section(
        "دورة حياة التذاكر",
        "Ticket lifecycle",
        html::table(
            &["مفتوح بواسطة", "النوع", "الروم", "الحالة", "تاريخ الفتح"],
            &lifecycle,
        ),
    ));
    body.push_str(&html::section(
        "طلبات تقييم التذاكر",
        "Ticket rating requests",
        html::table(
            &["العميل", "الخدمة", "البائع", "الحالة", "التاريخ"],
            &ratings,
        ),
    ));
    super::html::layout("التذاكر", "Tickets", "/tickets", &csrf, body).into_response()
}

// ─────────────────────────── economy ───────────────────────────

pub(super) async fn economy(State(st): State<CState>, req: Request) -> Response {
    let Ok(sess) = guard(&st.auth, req.headers()) else {
        return Redirect::to("/login").into_response();
    };
    let csrf = st.auth.csrf_for(&sess.nonce);
    let g = guild_id(&st);
    let gifts = rows(
        &st,
        "gift transfers",
        "SELECT sender_id, recipient_id, amount, net, day_key FROM gift_transfers WHERE guild_id=?1 ORDER BY rowid DESC LIMIT 30",
        params![g as i64],
        |r| {
            Ok(vec![
                Cell::l(r.get::<_, i64>(0)?),
                Cell::l(r.get::<_, i64>(1)?),
                Cell::l(r.get::<_, i64>(2)?),
                Cell::l(r.get::<_, i64>(3)?),
                Cell::t(r.get::<_, String>(4)?),
            ])
        },
    );
    let cosmetics = rows(
        &st,
        "cosmetics",
        "SELECT user_id, gg_points, frame_style, custom_title, streak_shield FROM user_cosmetics WHERE guild_id=?1 ORDER BY gg_points DESC LIMIT 15",
        params![g as i64],
        |r| {
            Ok(vec![
                Cell::l(r.get::<_, i64>(0)?),
                Cell::l(r.get::<_, i64>(1)?),
                Cell::t(r.get::<_, String>(2)?),
                Cell::t(html::trunc(&r.get::<_, String>(3)?, 40)),
                on_off(r.get::<_, i64>(4)?),
            ])
        },
    );
    let streaks = rows(
        &st,
        "streaks",
        "SELECT user_id, streak, total, last_claim FROM daily_streak WHERE guild_id=?1 ORDER BY total DESC LIMIT 15",
        params![g as i64],
        |r| {
            Ok(vec![
                Cell::l(r.get::<_, i64>(0)?),
                Cell::l(r.get::<_, i64>(1)?),
                Cell::l(r.get::<_, i64>(2)?),
                Cell::t(r.get::<_, String>(3)?),
            ])
        },
    );
    let mut body = String::new();
    body.push_str(&html::section(
        "أحدث تحويلات الهدايا",
        "Recent gift transfers",
        html::table(&["المرسل", "المستلم", "المبلغ", "الصافي", "اليوم"], &gifts),
    ));
    body.push_str(&html::section(
        "نقاط GG والإكسسوارات",
        "GG points & cosmetics",
        html::table(
            &["العضو", "نقاط GG", "الإطار", "اللقب", "درع السلسلة"],
            &cosmetics,
        ),
    ));
    body.push_str(&html::section(
        "إجماليات الحضور",
        "Attendance totals",
        html::table(&["العضو", "السلسلة", "الإجمالي", "آخر يوم"], &streaks),
    ));
    super::html::layout("الاقتصاد", "Economy", "/economy", &csrf, body).into_response()
}

// ─────────────────────────── social ───────────────────────────

pub(super) async fn social(State(st): State<CState>, req: Request) -> Response {
    let Ok(sess) = guard(&st.auth, req.headers()) else {
        return Redirect::to("/login").into_response();
    };
    let csrf = st.auth.csrf_for(&sess.nonce);
    let g = guild_id(&st);
    let now = crate::state::now_secs();
    let salutes = rows(
        &st,
        "salutes",
        "SELECT from_id, to_id, reason, created_at FROM salutes WHERE guild_id=?1 ORDER BY created_at DESC LIMIT 30",
        params![g as i64],
        |r| {
            Ok(vec![
                Cell::l(r.get::<_, i64>(0)?),
                Cell::l(r.get::<_, i64>(1)?),
                Cell::t(html::trunc(&r.get::<_, String>(2)?, 100)),
                Cell::l(html::fmt_time(r.get::<_, f64>(3)?)),
            ])
        },
    );
    let reports = rows(
        &st,
        "after-action reports",
        "SELECT message_id, participant_ids, created_at FROM after_action_reports WHERE guild_id=?1 ORDER BY created_at DESC LIMIT 15",
        params![g as i64],
        |r| {
            Ok(vec![
                Cell::l(r.get::<_, i64>(0)?),
                Cell::t(html::trunc(&r.get::<_, String>(1)?, 120)),
                Cell::l(html::fmt_time(r.get::<_, f64>(2)?)),
            ])
        },
    );
    let sessions = rows(
        &st,
        "scheduled sessions",
        "SELECT host_id, game, start_ts, reminded, opened FROM scheduled_sessions WHERE guild_id=?1 AND start_ts>?2 ORDER BY start_ts ASC LIMIT 15",
        params![g as i64, now],
        |r| {
            Ok(vec![
                Cell::l(r.get::<_, i64>(0)?),
                Cell::t(r.get::<_, String>(1)?),
                Cell::l(html::fmt_time(r.get::<_, f64>(2)?)),
                on_off(r.get::<_, i64>(3)?),
                on_off(r.get::<_, i64>(4)?),
            ])
        },
    );
    let mut body = String::new();
    body.push_str(&html::section(
        "أحدث التحيات",
        "Recent salutes",
        html::table(&["من", "إلى", "السبب", "التاريخ"], &salutes),
    ));
    body.push_str(&html::section(
        "تقارير ما بعد الجيم",
        "After-action reports",
        html::table(&["الرسالة", "المشاركون", "التاريخ"], &reports),
    ));
    body.push_str(&html::section(
        "المواعيد القادمة",
        "Upcoming sessions",
        html::table(
            &["المضيف", "اللعبة", "الموعد", "تم التذكير", "انفتحت"],
            &sessions,
        ),
    ));
    super::html::layout("الاجتماعي", "Social", "/social", &csrf, body).into_response()
}

// ─────────────────────────── rooms ───────────────────────────

pub(super) async fn rooms(State(st): State<CState>, req: Request) -> Response {
    let Ok(sess) = guard(&st.auth, req.headers()) else {
        return Redirect::to("/login").into_response();
    };
    let csrf = st.auth.csrf_for(&sess.nonce);
    let g = guild_id(&st);
    let game_rooms = rows(
        &st,
        "game rooms",
        "SELECT owner_id, game, mode, limit_n, locked, status_text, peak FROM game_rooms WHERE guild_id=?1 ORDER BY rowid DESC LIMIT 30",
        params![g as i64],
        |r| {
            Ok(vec![
                Cell::l(r.get::<_, i64>(0)?),
                Cell::t(r.get::<_, String>(1)?),
                Cell::t(r.get::<_, String>(2)?),
                Cell::l(r.get::<_, i64>(3)?),
                on_off(r.get::<_, i64>(4)?),
                Cell::t(html::trunc(&r.get::<_, String>(5)?, 60)),
                Cell::l(r.get::<_, i64>(6)?),
            ])
        },
    );
    let temp = rows(
        &st,
        "temp voices",
        "SELECT channel_id, owner_id, created_at FROM temp_voices WHERE guild_id=?1 ORDER BY created_at DESC LIMIT 20",
        params![g as i64],
        |r| {
            Ok(vec![
                Cell::l(r.get::<_, i64>(0)?),
                Cell::l(r.get::<_, i64>(1)?),
                Cell::l(html::fmt_time(r.get::<_, f64>(2)?)),
            ])
        },
    );
    let smart = rows(
        &st,
        "smart rooms",
        "SELECT owner_id, kind, game, limit_n, locked, peak, created_at FROM smart_rooms WHERE guild_id=?1 ORDER BY created_at DESC LIMIT 15",
        params![g as i64],
        |r| {
            Ok(vec![
                Cell::l(r.get::<_, i64>(0)?),
                Cell::t(r.get::<_, String>(1)?),
                Cell::t(r.get::<_, String>(2)?),
                Cell::l(r.get::<_, i64>(3)?),
                on_off(r.get::<_, i64>(4)?),
                Cell::l(r.get::<_, i64>(5)?),
                Cell::l(html::fmt_time(r.get::<_, f64>(6)?)),
            ])
        },
    );
    let lfg = rows(
        &st,
        "lfg interests",
        "SELECT user_id, game_id, enabled, updated_at FROM lfg_interests WHERE guild_id=?1 ORDER BY updated_at DESC LIMIT 15",
        params![g as i64],
        |r| {
            Ok(vec![
                Cell::l(r.get::<_, i64>(0)?),
                Cell::t(r.get::<_, String>(1)?),
                on_off(r.get::<_, i64>(2)?),
                Cell::l(html::fmt_time(r.get::<_, f64>(3)?)),
            ])
        },
    );
    let mut body = String::new();
    body.push_str(&html::section(
        "غرف الجيم",
        "Game rooms",
        html::table(
            &[
                "المالك",
                "اللعبة",
                "النمط",
                "الحد",
                "مقفولة",
                "الحالة",
                "أعلى ذروة",
            ],
            &game_rooms,
        ),
    ));
    body.push_str(&html::section(
        "الغرف المؤقتة",
        "Temp voices",
        html::table(&["الروم", "المالك", "أُنشئت"], &temp),
    ));
    body.push_str(&html::section(
        "الغرف الذكية",
        "Smart rooms",
        html::table(
            &[
                "المالك",
                "النوع",
                "اللعبة",
                "الحد",
                "مقفولة",
                "ذروة",
                "أُنشئت",
            ],
            &smart,
        ),
    ));
    body.push_str(&html::section(
        "اهتمامات اللعب الجماعي",
        "LFG interests",
        html::table(&["العضو", "اللعبة", "مفعّل", "آخر تحديث"], &lfg),
    ));
    super::html::layout("الغرف", "Rooms", "/rooms", &csrf, body).into_response()
}

// ─────────────────────────── shop ───────────────────────────

pub(super) async fn shop(State(st): State<CState>, req: Request) -> Response {
    let Ok(sess) = guard(&st.auth, req.headers()) else {
        return Redirect::to("/login").into_response();
    };
    let csrf = st.auth.csrf_for(&sess.nonce);
    let g = guild_id(&st);
    let services = rows(
        &st,
        "services",
        "SELECT id, seller_id, title, price, created_at FROM services WHERE guild_id=?1 ORDER BY created_at DESC LIMIT 30",
        params![g as i64],
        |r| {
            Ok(vec![
                Cell::l(r.get::<_, i64>(0)?),
                Cell::l(r.get::<_, i64>(1)?),
                Cell::t(html::trunc(&r.get::<_, String>(2)?, 80)),
                Cell::l(r.get::<_, i64>(3)?),
                Cell::l(html::fmt_time(r.get::<_, f64>(4)?)),
            ])
        },
    );
    let deals = rows(
        &st,
        "shop deals",
        "SELECT id, service_id, buyer_id, seller_id, price, status, created_at FROM shop_deals WHERE guild_id=?1 ORDER BY created_at DESC LIMIT 30",
        params![g as i64],
        |r| {
            Ok(vec![
                Cell::l(r.get::<_, i64>(0)?),
                Cell::l(r.get::<_, i64>(1)?),
                Cell::l(r.get::<_, i64>(2)?),
                Cell::l(r.get::<_, i64>(3)?),
                Cell::l(r.get::<_, i64>(4)?),
                state_pill(&r.get::<_, String>(5)?),
                Cell::l(html::fmt_time(r.get::<_, f64>(6)?)),
            ])
        },
    );
    let vouches = rows(
        &st,
        "vouches",
        "SELECT service_id, seller_id, buyer_id, stars, created_at FROM vouches WHERE guild_id=?1 ORDER BY created_at DESC LIMIT 20",
        params![g as i64],
        |r| {
            let stars: i64 = r.get(3)?;
            Ok(vec![
                Cell::l(r.get::<_, i64>(0)?),
                Cell::l(r.get::<_, i64>(1)?),
                Cell::l(r.get::<_, i64>(2)?),
                Cell::t("★".repeat(stars.clamp(0, 5) as usize)),
                Cell::l(html::fmt_time(r.get::<_, f64>(4)?)),
            ])
        },
    );
    let mut body = String::new();
    body.push_str(&html::section(
        "خدمات السوق",
        "Market services",
        html::table(&["#", "البائع", "الخدمة", "السعر", "التاريخ"], &services),
    ));
    body.push_str(&html::section(
        "الصفقات",
        "Deals",
        html::table(
            &[
                "#",
                "الخدمة",
                "المشتري",
                "البائع",
                "السعر",
                "الحالة",
                "التاريخ",
            ],
            &deals,
        ),
    ));
    body.push_str(&html::section(
        "التقييمات",
        "Vouches",
        html::table(
            &["الخدمة", "البائع", "المشتري", "النجوم", "التاريخ"],
            &vouches,
        ),
    ));
    super::html::layout("المتجر", "Shop", "/shop", &csrf, body).into_response()
}

// ─────────────────────────── content ───────────────────────────

pub(super) async fn content(State(st): State<CState>, req: Request) -> Response {
    let Ok(sess) = guard(&st.auth, req.headers()) else {
        return Redirect::to("/login").into_response();
    };
    let csrf = st.auth.csrf_for(&sess.nonce);
    let g = guild_id(&st);
    let settings = rows(
        &st,
        "content settings",
        "SELECT source, channel_id, enabled, updated_at FROM guild_content_settings WHERE guild_id=?1 ORDER BY source",
        params![g as i64],
        |r| {
            Ok(vec![
                Cell::t(r.get::<_, String>(0)?),
                Cell::l(r.get::<_, Option<i64>>(1)?.map_or("—".into(), |v| v.to_string())),
                on_off(r.get::<_, i64>(2)?),
                Cell::l(html::fmt_time(r.get::<_, f64>(3)?)),
            ])
        },
    );
    let outbox = rows(
        &st,
        "content outbox",
        "SELECT source, external_id, channel_id, state, message_id, updated_at FROM content_outbox WHERE guild_id=?1 ORDER BY updated_at DESC LIMIT 30",
        params![g as i64],
        |r| {
            Ok(vec![
                Cell::t(r.get::<_, String>(0)?),
                Cell::t(html::trunc(&r.get::<_, String>(1)?, 60)),
                Cell::l(r.get::<_, i64>(2)?),
                state_pill(&r.get::<_, String>(3)?),
                Cell::l(r.get::<_, Option<i64>>(4)?.map_or("—".into(), |v| v.to_string())),
                Cell::l(html::fmt_time(r.get::<_, f64>(5)?)),
            ])
        },
    );
    let subs = rows(
        &st,
        "content subscriptions",
        "SELECT user_id, game_id, subscribed_at FROM member_content_subscriptions WHERE guild_id=?1 ORDER BY subscribed_at DESC LIMIT 15",
        params![g as i64],
        |r| {
            Ok(vec![
                Cell::l(r.get::<_, i64>(0)?),
                Cell::t(r.get::<_, String>(1)?),
                Cell::l(html::fmt_time(r.get::<_, f64>(2)?)),
            ])
        },
    );
    let free_games = rows(
        &st,
        "free game posts",
        "SELECT offer_id, state, message_id, first_seen_at FROM free_game_posts WHERE guild_id=?1 ORDER BY first_seen_at DESC LIMIT 10",
        params![g as i64],
        |r| {
            Ok(vec![
                Cell::t(html::trunc(&r.get::<_, String>(0)?, 60)),
                state_pill(&r.get::<_, String>(1)?),
                Cell::l(r.get::<_, Option<i64>>(2)?.map_or("—".into(), |v| v.to_string())),
                Cell::l(html::fmt_time(r.get::<_, f64>(3)?)),
            ])
        },
    );
    let mut body = String::new();
    body.push_str(&html::section(
        "إعدادات المحتوى",
        "Content settings",
        html::table(&["المصدر", "الروم", "مفعّل", "آخر تحديث"], &settings),
    ));
    body.push_str(&html::section(
        "صندوق النشر",
        "Publish outbox",
        html::table(
            &[
                "المصدر",
                "المرجع",
                "الروم",
                "الحالة",
                "الرسالة",
                "آخر تحديث",
            ],
            &outbox,
        ),
    ));
    body.push_str(&html::section(
        "اشتراكات الأعضاء",
        "Member subscriptions",
        html::table(&["العضو", "اللعبة", "التاريخ"], &subs),
    ));
    body.push_str(&html::section(
        "الألعاب المجانية",
        "Free game posts",
        html::table(&["العرض", "الحالة", "الرسالة", "أول ظهور"], &free_games),
    ));
    super::html::layout("المحتوى", "Content", "/content", &csrf, body).into_response()
}

// ─────────────────────────── community ───────────────────────────

pub(super) async fn community(State(st): State<CState>, req: Request) -> Response {
    let Ok(sess) = guard(&st.auth, req.headers()) else {
        return Redirect::to("/login").into_response();
    };
    let csrf = st.auth.csrf_for(&sess.nonce);
    let g = guild_id(&st);
    let suggestions = rows(
        &st,
        "suggestions",
        "SELECT message_id, author_id, status, thread_id FROM suggestions WHERE guild_id=?1 ORDER BY rowid DESC LIMIT 30",
        params![g as i64],
        |r| {
            Ok(vec![
                Cell::l(r.get::<_, i64>(0)?),
                Cell::l(r.get::<_, i64>(1)?),
                state_pill(&r.get::<_, String>(2)?),
                Cell::l(r.get::<_, Option<i64>>(3)?.map_or("—".into(), |v| v.to_string())),
            ])
        },
    );
    let greets = rows(
        &st,
        "welcome greets",
        "SELECT greeter_id, day_key, created_at FROM welcome_greets WHERE guild_id=?1 ORDER BY created_at DESC LIMIT 15",
        params![g as i64],
        |r| {
            Ok(vec![
                Cell::l(r.get::<_, i64>(0)?),
                Cell::t(r.get::<_, String>(1)?),
                Cell::l(html::fmt_time(r.get::<_, f64>(2)?)),
            ])
        },
    );
    let quests = rows(
        &st,
        "daily quests",
        "SELECT user_id, day_key, q1_done, q2_done, q3_done, bonus_claimed FROM daily_quests WHERE guild_id=?1 ORDER BY rowid DESC LIMIT 15",
        params![g as i64],
        |r| {
            Ok(vec![
                Cell::l(r.get::<_, i64>(0)?),
                Cell::t(r.get::<_, String>(1)?),
                on_off(r.get::<_, i64>(2)?),
                on_off(r.get::<_, i64>(3)?),
                on_off(r.get::<_, i64>(4)?),
                on_off(r.get::<_, i64>(5)?),
            ])
        },
    );
    let mut body = String::new();
    body.push_str(&html::section(
        "الاقتراحات",
        "Suggestions",
        html::table(&["الرسالة", "صاحبها", "الحالة", "الثريد"], &suggestions),
    ));
    body.push_str(&html::section(
        "ترحيب الأعضاء",
        "Welcome greets",
        html::table(&["المُرحّب", "اليوم", "التاريخ"], &greets),
    ));
    body.push_str(&html::section(
        "مهام اليوم",
        "Daily quests",
        html::table(
            &["العضو", "اليوم", "مهمة 1", "مهمة 2", "مهمة 3", "البونص"],
            &quests,
        ),
    ));
    super::html::layout("المجتمع", "Community", "/community", &csrf, body).into_response()
}

// ─────────────────────────── streamers ───────────────────────────

pub(super) async fn streamers(State(st): State<CState>, req: Request) -> Response {
    let Ok(sess) = guard(&st.auth, req.headers()) else {
        return Redirect::to("/login").into_response();
    };
    let csrf = st.auth.csrf_for(&sess.nonce);
    let g = guild_id(&st);
    let list = rows(
        &st,
        "streamers",
        "SELECT user_id, is_live, live_platform, platforms, auto_live FROM streamers WHERE guild_id=?1 ORDER BY rowid DESC LIMIT 30",
        params![g as i64],
        |r| {
            Ok(vec![
                Cell::l(r.get::<_, i64>(0)?),
                on_off(r.get::<_, i64>(1)?),
                Cell::t(r.get::<_, Option<String>>(2)?.unwrap_or_default()),
                Cell::t(html::trunc(&r.get::<_, String>(3)?, 60)),
                on_off(r.get::<_, i64>(4)?),
            ])
        },
    );
    let channels = rows(
        &st,
        "streamer channels",
        "SELECT user_id, platform, kind, channel_id, active FROM streamer_channels WHERE guild_id=?1 ORDER BY rowid DESC LIMIT 30",
        params![g as i64],
        |r| {
            Ok(vec![
                Cell::l(r.get::<_, i64>(0)?),
                Cell::t(r.get::<_, String>(1)?),
                Cell::t(r.get::<_, String>(2)?),
                Cell::l(r.get::<_, i64>(3)?),
                on_off(r.get::<_, i64>(4)?),
            ])
        },
    );
    let platform_state = rows(
        &st,
        "streamer platform state",
        "SELECT user_id, platform, is_live, live_until FROM streamer_platform_state WHERE guild_id=?1 ORDER BY rowid DESC LIMIT 20",
        params![g as i64],
        |r| {
            Ok(vec![
                Cell::l(r.get::<_, i64>(0)?),
                Cell::t(r.get::<_, String>(1)?),
                on_off(r.get::<_, i64>(2)?),
                Cell::l(html::fmt_time(r.get::<_, f64>(3)?)),
            ])
        },
    );
    let applications = rows(
        &st,
        "streamer applications",
        "SELECT user_id, channel_url, platforms_json, status, created_at, reviewed_by FROM streamer_applications WHERE guild_id=?1 ORDER BY created_at DESC LIMIT 20",
        params![g as i64],
        |r| {
            Ok(vec![
                Cell::l(r.get::<_, i64>(0)?),
                Cell::t(html::trunc(&r.get::<_, String>(1)?, 60)),
                Cell::t(html::trunc(&r.get::<_, String>(2)?, 60)),
                state_pill(&r.get::<_, String>(3)?),
                Cell::l(html::fmt_time(r.get::<_, f64>(4)?)),
                Cell::l(r.get::<_, Option<i64>>(5)?.map_or("—".into(), |v| v.to_string())),
            ])
        },
    );
    let mut body = String::new();
    body.push_str(&html::section(
        "المبدعين",
        "Streamers",
        html::table(
            &["العضو", "لايف الآن", "المنصة", "المنصات", "اللايف التلقائي"],
            &list,
        ),
    ));
    body.push_str(&html::section(
        "رومات المبدعين",
        "Streamer channels",
        html::table(&["العضو", "المنصة", "النوع", "الروم", "مفعّل"], &channels),
    ));
    body.push_str(&html::section(
        "حالة المنصات",
        "Platform state",
        html::table(&["العضو", "المنصة", "لايف", "حتى"], &platform_state),
    ));
    body.push_str(&html::section(
        "طلبات الانضمام",
        "Applications",
        html::table(
            &["العضو", "الرابط", "المنصات", "الحالة", "التاريخ", "راجعها"],
            &applications,
        ),
    ));
    super::html::layout("المبدعين", "Streamers", "/streamers", &csrf, body).into_response()
}

// ─────────────────────────── system ───────────────────────────

fn task_label(name: &str) -> String {
    match name {
        "presence" => "الحالة والإحصاء — Presence".into(),
        "voice_xp" => "نقاط الفويس — Voice XP".into(),
        "stream_watch" => "مراقبة البثوث — Stream watch".into(),
        "mvp_spotlight" => "إبراز MVP — MVP spotlight".into(),
        "sessions" => "مواعيد الجيم — Sessions".into(),
        "content_publish" => "نشر المحتوى — Content publish".into(),
        "room_cleanup" => "تنظيف الغرف — Room cleanup".into(),
        other => format!("مهمة — {other}"),
    }
}

pub(super) async fn system(State(st): State<CState>, req: Request) -> Response {
    let Ok(sess) = guard(&st.auth, req.headers()) else {
        return Redirect::to("/login").into_response();
    };
    let csrf = st.auth.csrf_for(&sess.nonce);
    let g = guild_id(&st);
    let now = crate::state::now_secs();

    let mut heartbeat_rows: Vec<Vec<Cell>> = {
        let map = st.bot.task_heartbeats.lock();
        let mut names: Vec<&String> = map.keys().collect();
        names.sort();
        names
            .iter()
            .filter_map(|name| {
                map.get(*name).map(|t| {
                    let stale = now - *t > HEARTBEAT_STALE_SECS;
                    vec![
                        Cell::t(task_label(name)),
                        Cell::l(html::fmt_time(*t)),
                        if stale {
                            Cell::pill("متأخر", PILL_BAD)
                        } else {
                            Cell::pill("شغال", PILL_OK)
                        },
                    ]
                })
            })
            .collect()
    };
    if heartbeat_rows.is_empty() {
        heartbeat_rows.push(vec![
            Cell::t("لسه مفيش نبضات — المهام تبدأ بعد الاتصال"),
            Cell::l("—"),
            Cell::pill("قيد الانتظار", PILL_MUT),
        ]);
    }

    let migrations = rows(
        &st,
        "schema migrations",
        "SELECT migration_name, phase, applied_at FROM schema_migrations ORDER BY phase DESC LIMIT 25",
        params![],
        |r| {
            Ok(vec![
                Cell::t(r.get::<_, String>(0)?),
                Cell::l(r.get::<_, i64>(1)?),
                Cell::l(html::fmt_time(r.get::<_, f64>(2)?)),
            ])
        },
    );
    let updates = rows(
        &st,
        "applied updates",
        "SELECT update_id, summary, applied_at FROM applied_updates WHERE guild_id=?1 ORDER BY applied_at DESC LIMIT 20",
        params![g as i64],
        |r| {
            Ok(vec![
                Cell::t(html::trunc(&r.get::<_, String>(0)?, 60)),
                Cell::t(html::trunc(&r.get::<_, String>(1)?, 120)),
                Cell::l(html::fmt_time(r.get::<_, f64>(2)?)),
            ])
        },
    );
    let panels = rows(
        &st,
        "panel publish attempts",
        "SELECT panel_key, channel_id, status, message_id FROM panel_publish_attempts WHERE guild_id=?1 ORDER BY rowid DESC LIMIT 10",
        params![g as i64],
        |r| {
            Ok(vec![
                Cell::t(r.get::<_, String>(0)?),
                Cell::l(r.get::<_, i64>(1)?),
                state_pill(&r.get::<_, String>(2)?),
                Cell::l(r.get::<_, Option<i64>>(3)?.map_or("—".into(), |v| v.to_string())),
            ])
        },
    );
    let recon = rows(
        &st,
        "reconciliation audit",
        "SELECT id, actor_id, record_type, record_key, action, reason, created_at FROM admin_reconciliation_audit WHERE guild_id=?1 ORDER BY created_at DESC LIMIT 15",
        params![g as i64],
        |r| {
            Ok(vec![
                Cell::l(r.get::<_, i64>(0)?),
                Cell::l(r.get::<_, i64>(1)?),
                Cell::t(r.get::<_, String>(2)?),
                Cell::t(html::trunc(&r.get::<_, String>(3)?, 40)),
                Cell::t(r.get::<_, String>(4)?),
                Cell::t(html::trunc(&r.get::<_, String>(5)?, 60)),
                Cell::l(html::fmt_time(r.get::<_, f64>(6)?)),
            ])
        },
    );

    let flags: &[(&str, &str)] = &[
        ("AUTO_MIGRATIONS_ENABLED", "الترحيل التلقائي للقاعدة"),
        ("PHASE_SCHEMA_BOOTSTRAP", "بناء المخطط الكامل"),
        ("CONTENT_AUTOPUBLISH_ENABLED", "النشر التلقائي للمحتوى"),
        (
            "MEMBER_CONTENT_NOTIFICATIONS_ENABLED",
            "إشعارات المحتوى للأعضاء",
        ),
        ("TICKET_FEEDBACK_ENABLED", "تقييم التذاكر"),
        ("OPERATIONS_DAILY_SUMMARY_ENABLED", "ملخص العمليات اليومي"),
        ("GAME_ROOM_RESERVATIONS_ENABLED", "حجز غرف الجيم"),
        ("LFG_NOTIFICATIONS_ENABLED", "إشعارات اللعب الجماعي"),
        ("GAME_ROOM_CLEANUP_ENABLED", "تنظيف غرف الجيم"),
        ("AUTO_ROOM_CLEANUP_ENABLED", "تنظيف الغرف المؤقتة"),
        ("STREAMER_AUTO_ARCHIVE_ENABLED", "أرشفة البثوث"),
    ];
    let flag_rows: Vec<Vec<Cell>> = flags
        .iter()
        .map(|(name, desc)| {
            let on = std::env::var(name)
                .map(|v| v.trim() == "1")
                .unwrap_or(false);
            vec![
                Cell::t(*desc),
                Cell::l(*name),
                if on {
                    Cell::pill("1 — مفعّل", PILL_OK)
                } else {
                    Cell::pill("0 — مقفول", PILL_MUT)
                },
            ]
        })
        .collect();

    let mut body = String::new();
    body.push_str(&html::cards(&[
        (
            "إصدار اللوحة / version",
            env!("CARGO_PKG_VERSION").to_string(),
        ),
        ("معرّف السيرفر / guild", g.to_string()),
        (
            "المسؤولون / owners",
            st.bot.config.owner_ids().len().to_string(),
        ),
    ]));
    body.push_str(&html::section(
        "نبضات المهام الخلفية",
        "Task heartbeats",
        html::table(&["المهمة", "آخر نبضة", "الحالة"], &heartbeat_rows),
    ));
    body.push_str(&html::section(
        "مفاتيح التشغيل",
        "Feature flags",
        html::table(&["الوصف", "المتغير", "القيمة"], &flag_rows),
    ));
    body.push_str(&html::section(
        "سجل الترحيلات",
        "Migration ledger",
        html::table(&["الترحيل", "المرحلة", "التاريخ"], &migrations),
    ));
    body.push_str(&html::section(
        "التحديثات المطبّقة",
        "Applied updates",
        html::table(&["المعرّف", "الملخص", "التاريخ"], &updates),
    ));
    body.push_str(&html::section(
        "محاولات نشر اللوحات",
        "Panel publish attempts",
        html::table(&["اللوحة", "الروم", "الحالة", "الرسالة"], &panels),
    ));
    body.push_str(&html::section(
        "تدقيق المصالحة",
        "Reconciliation audit",
        html::table(
            &[
                "#",
                "المنفذ",
                "النوع",
                "المفتاح",
                "الإجراء",
                "السبب",
                "التاريخ",
            ],
            &recon,
        ),
    ));
    super::html::layout("النظام", "System", "/system", &csrf, body).into_response()
}

// ─────────────────────────── guarded write action ───────────────────────────

/// Clears one warning by id (guild-scoped, CSRF-protected, audited in logs).
pub(super) async fn action_warning_clear(State(st): State<CState>, req: Request) -> Response {
    let Some(sess) = session_cookie(req.headers()).and_then(|v| st.auth.verify(v)) else {
        return Redirect::to("/login").into_response();
    };
    let ip = ip_of(&req);
    if st.auth.login_allowed(&ip).is_err() {
        return (StatusCode::TOO_MANY_REQUESTS, "محاولات كتير").into_response();
    }
    let body = match axum::body::to_bytes(req.into_body(), 16 * 1024).await {
        Ok(b) => b,
        Err(_) => return (StatusCode::BAD_REQUEST, "طلب تالف").into_response(),
    };
    let fields = form_fields(&body);
    let csrf_ok = fields
        .get("csrf")
        .is_some_and(|t| st.auth.verify_csrf(&sess.nonce, t));
    if !csrf_ok {
        return forbidden();
    }
    let Some(warning_id) = fields
        .get("warning_id")
        .and_then(|v| v.trim().parse::<i64>().ok())
        .filter(|id| *id > 0)
    else {
        return (StatusCode::BAD_REQUEST, "معرّف غير صالح").into_response();
    };
    let g = guild_id(&st);
    let owner: Option<i64> = fetch(&st, "warning lookup", |c| {
        c.query_row(
            "SELECT user_id FROM warnings WHERE id=?1 AND guild_id=?2",
            params![warning_id, g as i64],
            |r| r.get::<_, i64>(0),
        )
        .map_err(|e| e.into())
    });
    let Some(user_id) = owner else {
        return (StatusCode::NOT_FOUND, "التحذير مش موجود").into_response();
    };
    match store::warnings_clear(&st.bot.db, g, user_id as u64, warning_id) {
        Ok(n) => {
            tracing::info!("panel: warning {warning_id} cleared ({n} rows) by panel session");
            Redirect::to("/moderation?done=1").into_response()
        }
        Err(e) => {
            tracing::warn!("panel: warning clear failed: {e}");
            (StatusCode::INTERNAL_SERVER_ERROR, "تعذر المسح").into_response()
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn url_decode_handles_percent_and_plus() {
        assert_eq!(url_decode("a%20b"), "a b");
        assert_eq!(url_decode("a+b"), "a b");
        assert_eq!(url_decode("%41%42"), "AB");
        assert_eq!(url_decode("bad%zz"), "bad%zz");
        assert_eq!(url_decode("cut%2"), "cut%2");
        assert_eq!(url_decode("plain"), "plain");
    }

    #[test]
    fn form_fields_parses_pairs_and_last_wins() {
        let f = form_fields(b"key=abc&csrf=zz&key=def");
        assert_eq!(f.get("key").map(String::as_str), Some("def"));
        assert_eq!(f.get("csrf").map(String::as_str), Some("zz"));
        assert!(!f.contains_key("missing"));
    }

    #[test]
    fn form_fields_decodes_encoded_key() {
        let f = form_fields(b"key=one%26two%3Dthree");
        assert_eq!(f.get("key").map(String::as_str), Some("one&two=three"));
    }

    #[test]
    fn state_pill_colors_map_by_severity() {
        let open = state_pill("open").render();
        assert!(open.contains("p-ok"));
        let closing = state_pill("closing").render();
        assert!(closing.contains("p-warn"));
        let closed = state_pill("closed").render();
        assert!(closed.contains("p-mut"));
        let odd = state_pill("mystery").render();
        assert!(odd.contains("p-info"));
    }

    #[test]
    fn on_off_maps_zero_and_nonzero() {
        assert!(on_off(1).render().contains("مفعّل"));
        assert!(on_off(0).render().contains("مقفول"));
    }

    #[test]
    fn task_label_covers_known_tasks_and_falls_back() {
        assert!(task_label("presence").contains("Presence"));
        assert!(task_label("voice_xp").contains("Voice XP"));
        assert!(task_label("mystery_task").contains("mystery_task"));
    }
}
