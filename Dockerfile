ARG RUST_IMAGE=rust:1.100.1-trixie
FROM ${RUST_IMAGE} AS builder
WORKDIR /build
COPY Cargo.toml Cargo.lock ./
COPY src ./src
RUN cargo build --locked --release

FROM debian:trixie-slim
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates ffmpeg \
    && rm -rf /var/lib/apt/lists/*
COPY --from=builder /build/target/release/wyoming-stt-bridge /usr/local/bin/wyoming-stt-bridge
USER 19001:19001
EXPOSE 8080
ENTRYPOINT ["/usr/local/bin/wyoming-stt-bridge"]
