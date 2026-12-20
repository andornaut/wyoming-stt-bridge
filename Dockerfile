ARG RUST_IMAGE=rust:1.100.1-trixie@sha256:d8efef4176c256ac3b3a94cb964ce570e37906df5a818b4e8a0993a886b5932f
FROM ${RUST_IMAGE} AS builder
WORKDIR /build
COPY Cargo.toml Cargo.lock ./
COPY src ./src
RUN cargo build --locked --release

FROM debian:trixie-slim@sha256:353279db7fe205451ab3aaf24621c31ce51c344b72fc8a1e9e8003dc03833747
LABEL org.opencontainers.image.source="https://github.com/andornaut/wyoming-stt-bridge" \
    org.opencontainers.image.licenses="MIT"
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl ffmpeg \
    && rm -rf /var/lib/apt/lists/* \
    && install -d -m 0755 /usr/share/licenses/wyoming-stt-bridge
COPY --from=builder /build/target/release/wyoming-stt-bridge /usr/local/bin/wyoming-stt-bridge
COPY --chmod=644 LICENSE /usr/share/licenses/wyoming-stt-bridge/LICENSE
USER 19001:19001
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD ["curl", "--fail", "--silent", "--show-error", "--max-time", "2", "--noproxy", "*", "http://127.0.0.1:8080/health"]
ENTRYPOINT ["/usr/local/bin/wyoming-stt-bridge"]
