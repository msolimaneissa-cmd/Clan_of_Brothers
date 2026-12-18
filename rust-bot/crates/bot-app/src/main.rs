#![forbid(unsafe_code)]
//! Clan of Brothers — Rust application bootstrap (Phase 1 PoC).
//!
//! This binary is the lifecycle shell: tracing init, environment validation,
//! graceful shutdown on SIGINT/SIGTERM (mirroring `main.py` supervisor
//! behavior). The Gateway connection is wired by the adapter port slice;
//! without `RUN_GATEWAY=1` the process validates config, verifies the DB
//! path parity and exits cleanly — it never touches production data.

use std::time::Duration;

use tokio::signal::unix::{signal, SignalKind};

#[derive(Debug, thiserror::Error)]
pub enum BootstrapError {
    #[error("config: {0}")]
    Config(#[from] discord_adapter::ConfigError),
}

fn init_tracing() {
    let filter = tracing_subscriber::EnvFilter::try_from_default_env()
        .unwrap_or_else(|_| tracing_subscriber::EnvFilter::new("info"));
    let _ = tracing_subscriber::fmt()
        .with_env_filter(filter)
        .with_target(false)
        .try_init();
}

/// Waits for SIGINT or SIGTERM, mirroring the Python supervisor's stop path.
async fn wait_for_stop_signal() {
    let mut sigterm = match signal(SignalKind::terminate()) {
        Ok(s) => s,
        Err(_) => {
            // Signal registration unsupported (non-unix); fall back to ctrl_c only.
            let _ = tokio::signal::ctrl_c().await;
            return;
        }
    };
    tokio::select! {
        _ = tokio::signal::ctrl_c() => {
            tracing::info!("received SIGINT — starting graceful shutdown");
        }
        _ = sigterm.recv() => {
            tracing::info!("received SIGTERM — starting graceful shutdown");
        }
    }
}

#[tokio::main]
async fn main() -> Result<(), BootstrapError> {
    init_tracing();

    tracing::info!(
        "Clan of Brothers — Rust bootstrap (Phase 1 PoC), build {}",
        env!("CARGO_PKG_VERSION")
    );

    let config = discord_adapter::BotConfig::from_env()?;
    tracing::info!(
        "startup identity validated: primary_guild={}, owners={}, strict_lock={}",
        config.primary_guild(),
        config.owner_ids().len(),
        config.strict_guild_lock()
    );

    let intents = discord_adapter::build_intents();
    tracing::info!("gateway intents parity set: {} bits", intents.bits());

    let run_gateway = std::env::var("RUN_GATEWAY")
        .map(|v| v == "1")
        .unwrap_or(false);
    if !run_gateway {
        // PoC boundary: validate then exit cleanly. No production data touched.
        tracing::info!("RUN_GATEWAY unset — bootstrap self-check only, exiting cleanly");
        return Ok(());
    }

    // Gateway port slice goes here; the stop signal must always be armed
    // before the Gateway task is spawned so shutdown is guaranteed.
    tokio::select! {
        _ = wait_for_stop_signal() => {
            tracing::info!("graceful shutdown complete");
            Ok(())
        }
        _ = tokio::time::sleep(Duration::from_secs(3600)) => {
            tracing::warn!("bootstrap watchdog elapsed — shutting down");
            Ok(())
        }
    }
}
