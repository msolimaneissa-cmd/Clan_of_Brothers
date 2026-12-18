# Clan of Brothers — Rust deployment image (replaces the Python runtime).
# Multi-stage: cargo build → slim runtime. The bot binds no port by default;
# the hosting start command is this image (or the release binary directly).
FROM rust:1.100.1-slim AS build
WORKDIR /src
COPY rust-bot/ ./rust-bot/
WORKDIR /src/rust-bot
RUN cargo build --release

FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates && rm -rf /var/lib/apt/lists/*
COPY --from=build /src/rust-bot/target/release/clan-brothers-bot /usr/local/bin/clan-brothers-bot
WORKDIR /app
ENTRYPOINT ["/usr/local/bin/clan-brothers-bot"]
