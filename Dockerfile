ARG RUST_IMAGE=rust:1.100.1-trixie
FROM ${RUST_IMAGE} AS builder
WORKDIR /build
COPY Cargo.toml Cargo.lock ./
COPY src ./src
RUN cargo build --locked --release

FROM debian:trixie-slim
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl ffmpeg \
    && rm -rf /var/lib/apt/lists/*
COPY --from=builder /build/target/release/wyoming-stt-bridge /usr/local/bin/wyoming-stt-bridge
USER 19001:19001
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD ["curl", "--fail", "--silent", "--show-error", "--max-time", "2", "--noproxy", "*", "http://127.0.0.1:8080/health"]
ENTRYPOINT ["/usr/local/bin/wyoming-stt-bridge"]
