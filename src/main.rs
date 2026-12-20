mod audio;
mod config;
mod error;
mod http;
mod upstream;

use anyhow::{Context, Result};

#[tokio::main]
async fn main() -> Result<()> {
    let config = config::Config::load()?;
    let listener = tokio::net::TcpListener::bind(config.listen_addr)
        .await
        .context("Failed to bind listening socket")?;
    let app = http::router(config)?;
    axum::serve(listener, app)
        .await
        .context("Failed to serve HTTP")
}
