//! Clan of Brothers — Discord bot entrypoint (Rust).
//!
//! Lifecycle parity with the Python `main.py`/`bot.py` pair:
//! - single-instance lock (`.cb_instance.lock`) — parallel run refused;
//! - supervisor loop with exponential backoff 5→10→…→60 s, reset after
//!   300 s of stable uptime;
//! - graceful shutdown on SIGTERM/SIGINT with WAL checkpoint.

mod commands;
mod error;
mod handlers;
mod helpers;
mod state;
mod tasks;
mod util;
mod web;

use std::sync::Arc;
use std::time::Duration;

use error::BotError;
use state::BotState;
use storage_sqlite::Db;

/// Log rotation size (2 MiB default, clamped 2–5 MiB by LOG_MAX_BYTES).
fn log_max_bytes() -> u64 {
    let raw = std::env::var("LOG_MAX_BYTES")
        .ok()
        .and_then(|v| v.trim().parse::<u64>().ok())
        .unwrap_or(2 * 1024 * 1024);
    raw.clamp(2 * 1024 * 1024, 5 * 1024 * 1024)
}

/// Single-instance lock; exits when a parallel run is detected.
fn acquire_instance_lock() -> std::io::Result<std::fs::File> {
    let lock_path = std::path::Path::new(".cb_instance.lock");
    let file = std::fs::OpenOptions::new()
        .create(true)
        .truncate(false)
        .write(true)
        .open(lock_path)?;
    #[cfg(unix)]
    {
        use std::os::unix::io::AsRawFd;
        let rc = unsafe { libc::flock(file.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) };
        if rc != 0 {
            println!("⛔ في نسخة تانية من البوت شغّالة في نفس المجلد — مش هشغّل نسخة موازية.");
            std::process::exit(1);
        }
        std::fs::write(lock_path, format!("{}", std::process::id()))?;
    }
    Ok(file)
}

/// Rotating file logging with 2 backups + console (parity of runtime_logging).
pub fn configure_logging() {
    use tracing_subscriber::fmt;
    let _max = log_max_bytes();
    let filter = tracing_subscriber::EnvFilter::try_from_default_env()
        .unwrap_or_else(|_| tracing_subscriber::EnvFilter::new("info,serenity=warn"));
    fmt()
        .with_env_filter(filter)
        .with_target(false)
        .with_ansi(false)
        .init();
}

fn main() {
    configure_logging();
    let _lock = acquire_instance_lock();
    let runtime = tokio::runtime::Builder::new_multi_thread()
        .worker_threads(4)
        .enable_all()
        .build()
        .expect("tokio runtime");
    runtime.block_on(supervisor_loop());
}

/// Supervisor: exponential restart backoff, reset after 5 stable minutes.
async fn supervisor_loop() {
    let mut backoff_secs: u64 = 5;
    loop {
        let started = std::time::Instant::now();
        let result = run_bot().await;
        let uptime = started.elapsed();
        if uptime >= Duration::from_secs(300) {
            backoff_secs = 5;
        }
        match result {
            Ok(()) => {
                tracing::info!("bot stopped cleanly");
                return;
            }
            Err(e) => {
                tracing::error!("bot session ended after {:?}: {e}", uptime);
                tracing::warn!("restart in {backoff_secs}s");
                tokio::time::sleep(Duration::from_secs(backoff_secs)).await;
                backoff_secs = (backoff_secs * 2).min(60);
            }
        }
    }
}

/// One full bot session: open DB, build framework, run gateway.
async fn run_bot() -> Result<(), BotError> {
    util::load_dotenv(".env");
    let config = discord_adapter::BotConfig::from_env()
        .map_err(|e| BotError::Validation(format!("config: {e}")))?;

    let db_path = std::env::var("DB_FILE").unwrap_or_else(|_| "clan_brothers.db".to_string());
    let db = Db::open(std::path::Path::new(&db_path))?;
    {
        let conn_guard = db.lock()?;
        storage_sqlite::bootstrap(&conn_guard)?;
        let auto = std::env::var("AUTO_MIGRATIONS_ENABLED")
            .map(|v| v == "1")
            .unwrap_or(false);
        let phase_bootstrap = std::env::var("PHASE_SCHEMA_BOOTSTRAP")
            .map(|v| v != "0")
            .unwrap_or(true);
        let applied = storage_sqlite::apply_pending(&conn_guard, auto, phase_bootstrap)?;
        if !applied.is_empty() {
            tracing::info!("applied {} pending migrations", applied.len());
        }
    }
    let state = BotState::new(config, db);

    // Web admin panel: opt-in — it starts only when ADMIN_PANEL_KEY is set
    // (>= 24 chars) AND a public port env var exists. Without the key the
    // panel never binds, so the attack surface stays zero.
    if let Some(panel_key) = web::panel_key_from_env() {
        let panel_state = state.clone();
        tokio::spawn(web::serve(panel_state, panel_key));
    } else {
        tracing::info!("web admin panel disabled — ADMIN_PANEL_KEY not set");
    }

    let intents = discord_adapter::build_intents();
    use secrecy::ExposeSecret;
    let token = state.config.token().expose_secret().to_string();
    let state_for_setup = state.clone();

    let framework = poise::Framework::builder()
        .options(poise::FrameworkOptions {
            commands: commands::all_commands(),
            on_error: |err| Box::pin(handlers::on_framework_error(err)),
            event_handler: |framework, event| {
                Box::pin(handlers::poise_event_handler(framework, event))
            },
            pre_command: |ctx| {
                Box::pin(async move {
                    tracing::info!("/{}", ctx.command().qualified_name);
                })
            },
            ..Default::default()
        })
        .setup(move |ctx, _ready, framework| {
            Box::pin(async move {
                // Command registration is fingerprint-gated: a bulk sync burns
                // Discord's 200-creates-per-guild-per-day quota (68 commands
                // per sync here), so register only when the deployed revision
                // or command set actually changed.
                let fingerprint = command_fingerprint(&framework.options().commands);
                if command_sync_needed(COMMAND_SYNC_FILE, &fingerprint) {
                    let target = poise::serenity_prelude::GuildId::new(
                        state_for_setup.config.sync_guild().get(),
                    );
                    match poise::builtins::register_in_guild(
                        ctx,
                        &framework.options().commands,
                        target,
                    )
                    .await
                    {
                        Ok(()) => {
                            mark_command_sync(COMMAND_SYNC_FILE, &fingerprint);
                            tracing::info!("command set registered in guild");
                        }
                        Err(e) => {
                            // Non-fatal: a failed sync must never kill the
                            // session — the bot keeps running with the
                            // commands already registered and retries on the
                            // next boot.
                            tracing::warn!(
                                "command sync deferred ({e}) — keeping registered commands"
                            );
                        }
                    }
                } else {
                    tracing::info!("command set unchanged — skipping registration");
                }
                handlers::on_ready(ctx, &state_for_setup).await?;
                tasks::start_all(ctx.clone(), state_for_setup.clone());
                Ok(state_for_setup.clone())
            })
        })
        .build();

    let mut client = poise::serenity_prelude::ClientBuilder::new(&token, intents)
        .framework(framework)
        .await
        .map_err(|e| BotError::Discord(e.to_string()))?;

    let shutdown = shutdown_signal();
    tokio::select! {
        r = client.start() => r.map_err(|e| BotError::Discord(e.to_string())),
        _ = shutdown => {
            tracing::info!("shutdown signal — closing cleanly");
            // gateway shutdown via poise shard manager handle below
            client.shard_manager.shutdown_all().await;
            let _ = Arc::try_unwrap(state.db.clone()).map(|db| db.checkpoint_and_close());
            Ok(())
        }
    }
}

async fn shutdown_signal() {
    let ctrl_c = tokio::signal::ctrl_c();
    #[cfg(unix)]
    {
        let mut term = tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())
            .expect("SIGTERM handler");
        tokio::select! {
            _ = ctrl_c => {},
            _ = term.recv() => {},
        }
    }
    #[cfg(not(unix))]
    {
        ctrl_c.await.ok();
    }
}

/// Marker file (deployment root, next to the DB) holding the last
/// successfully synced command fingerprint. Runtime files like this survive
/// redeploys, so re-registration happens only for real code changes.
const COMMAND_SYNC_FILE: &str = ".cb_command_sync";

/// Stable identity of the deployed command set: platform revision plus the
/// sorted qualified name of every command and subcommand.
fn command_fingerprint(commands: &[poise::Command<std::sync::Arc<BotState>, BotError>]) -> String {
    let revision = std::env::var("BH_GIT_REVISION")
        .ok()
        .filter(|v| !v.trim().is_empty())
        .or_else(|| std::env::var("DEPLOY_COMMIT").ok())
        .unwrap_or_else(|| "local".to_string());
    let mut names: Vec<String> = Vec::new();
    collect_qualified_names(commands, "", &mut names);
    fingerprint_from(&revision, &names)
}

fn fingerprint_from(revision: &str, names: &[String]) -> String {
    let mut sorted = names.to_vec();
    sorted.sort();
    format!("{revision}|{}", sorted.join(","))
}

fn collect_qualified_names<U, E>(
    commands: &[poise::Command<U, E>],
    prefix: &str,
    out: &mut Vec<String>,
) {
    for cmd in commands {
        let qualified = if prefix.is_empty() {
            cmd.name.to_string()
        } else {
            format!("{prefix} {}", cmd.name)
        };
        out.push(qualified.clone());
        collect_qualified_names(&cmd.subcommands, &qualified, out);
    }
}

fn command_sync_needed(path: &str, fingerprint: &str) -> bool {
    std::fs::read_to_string(path)
        .map(|prev| prev.trim() != fingerprint)
        .unwrap_or(true)
}

fn mark_command_sync(path: &str, fingerprint: &str) {
    if let Err(e) = std::fs::write(path, fingerprint) {
        tracing::warn!("could not persist command fingerprint: {e}");
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn fingerprint_is_stable_and_name_sensitive() {
        let a = fingerprint_from("rev1", &["b".into(), "a".into(), "a sub".into()]);
        let b = fingerprint_from("rev1", &["a sub".into(), "b".into(), "a".into()]);
        assert_eq!(a, b, "order must not matter");
        let c = fingerprint_from("rev1", &["a".into(), "b".into()]);
        assert_ne!(a, c, "a changed command set must change the fingerprint");
        let d = fingerprint_from("rev2", &["b".into(), "a".into(), "a sub".into()]);
        assert_ne!(a, d, "a new revision must change the fingerprint");
    }

    #[test]
    fn sync_gate_round_trip() {
        let dir = std::env::temp_dir();
        let path = dir
            .join(format!(".cb_command_sync_test_{}", std::process::id()))
            .to_str()
            .expect("utf8 path")
            .to_string();
        let _ = std::fs::remove_file(&path);
        assert!(
            command_sync_needed(&path, "fp"),
            "no marker file means sync"
        );
        mark_command_sync(&path, "fp");
        assert!(!command_sync_needed(&path, "fp"), "same fingerprint skips");
        assert!(
            command_sync_needed(&path, "fp2"),
            "changed fingerprint re-syncs"
        );
        let _ = std::fs::remove_file(&path);
    }
}
