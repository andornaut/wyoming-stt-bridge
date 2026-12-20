ARG RUST_IMAGE=rust:1.100.1-trixie
FROM node:24.24.0-trixie AS node
FROM koalaman/shellcheck:v0.12.0 AS shellcheck
FROM ${RUST_IMAGE}
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
COPY --from=shellcheck /bin/shellcheck /usr/local/bin/shellcheck
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg python3 \
    && rm -rf /var/lib/apt/lists/* \
    && rustup component add rustfmt clippy
RUN set -eu; \
    case "$(uname -m)" in x86_64|aarch64) ;; *) exit 2 ;; esac; \
    curl -fsSL "https://github.com/EmbarkStudios/cargo-deny/releases/download/0.20.2/cargo-deny-0.20.2-$(uname -m)-unknown-linux-musl.tar.gz" \
    | tar -xz --strip-components=1 -C /usr/local/bin --wildcards '*/cargo-deny'
