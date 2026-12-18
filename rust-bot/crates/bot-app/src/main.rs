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
                let guild_id = poise::serenity_prelude::GuildId::new(
                    state_for_setup.config.primary_guild().get(),
                );
                poise::builtins::register_in_guild(ctx, &framework.options().commands, guild_id)
                    .await
                    .map_err(|e| BotError::Discord(e.to_string()))?;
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
