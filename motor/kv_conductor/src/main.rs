// Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
// MindIE is licensed under Mulan PSL v2.
// You can use this software according to the terms and conditions of the Mulan PSL v2.
// You may obtain a copy of Mulan PSL v2 at:
//         http://license.coscl.org.cn/MulanPSL2
// THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
// EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
// MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
// See the Mulan PSL v2 for more details.

//! KV Conductor — Standalone KV cache indexer service for MindIE-Motor.
//!
//! Starts an HTTP server that maintains radix-tree-based KV cache indexes
//! per (model, tenant) pair, answering overlap queries to guide cache-aware
//! request routing decisions.

use std::io::IsTerminal;
use std::net::{IpAddr, SocketAddr};
use std::path::PathBuf;
use std::sync::Arc;

use clap::Parser;
use tracing_subscriber::fmt::time::OffsetTime;
use tracing_subscriber::EnvFilter;

use kv_conductor::identity::{IdentityConfig, IdentityMode};
use kv_conductor::indexer::CacheMaintenanceConfig;
use kv_conductor::registry::WorkerRegistry;
use kv_conductor::server::{create_router_with_auth, AppState};

/// KV Conductor — Radix-tree-based KV cache indexer for MindIE-Motor.
#[derive(Parser, Debug)]
#[command(name = "kv-conductor")]
#[command(version = env!("CARGO_PKG_VERSION"))]
struct Cli {
    /// Host address to bind to (IPv4 or IPv6 literal; IPv6 brackets optional)
    #[arg(long, default_value = "::", value_parser = parse_bind_host)]
    host: IpAddr,

    /// Port to listen on
    #[arg(long, short, default_value = "13333")]
    port: u16,

    /// Cache identity protocol; legacy retains token-only root hashes.
    #[arg(long, value_enum, default_value = "legacy")]
    identity_mode: IdentityMode,

    /// Maintenance sweep interval in seconds.
    #[arg(long, default_value = "30")]
    maintenance_interval_secs: u64,

    /// Maximum age of a pending pool entry in seconds.
    #[arg(long, default_value = "60")]
    pending_ttl_secs: u64,

    /// Maximum age of a retained content entry in seconds.
    #[arg(long, default_value = "300")]
    content_ttl_secs: u64,

    /// Maximum age of an unmatched offload entry in seconds.
    #[arg(long, default_value = "600")]
    offload_ttl_secs: u64,

    /// File holding the control-plane API key. When set, every endpoint except
    /// `/health` and `/metrics` requires `Authorization: Bearer <key>`.
    #[arg(long)]
    api_key_file: Option<PathBuf>,

    /// Allow binding a non-loopback address without a control-plane API key.
    /// Only for trusted single-host or lab deployments.
    #[arg(long)]
    allow_insecure_bind: bool,
}

/// Whether tracing may emit ANSI color escape sequences.
///
/// Container stdout is collected by `show_log.sh` / `log_monitor.py`, so escape
/// bytes (e.g. `\x1b[32m`) end up verbatim in the collected file and make it
/// look non-text/unreadable. Colors are therefore limited to an interactive
/// terminal, and can still be disabled with `NO_COLOR`. Everywhere else the
/// output must stay plain UTF-8 text.
fn log_ansi_enabled(stdout_is_terminal: bool, no_color: bool) -> bool {
    stdout_is_terminal && !no_color
}

fn parse_bind_host(host: &str) -> Result<IpAddr, std::net::AddrParseError> {
    match host
        .strip_prefix('[')
        .and_then(|host| host.strip_suffix(']'))
    {
        Some(ipv6) => ipv6.parse().map(IpAddr::V6),
        None => host.parse(),
    }
}

#[tokio::main]
async fn main() {
    // Initialize tracing with plain UTF-8 output unless stdout is a real terminal.
    let ansi = log_ansi_enabled(
        std::io::stdout().is_terminal(),
        std::env::var_os("NO_COLOR").is_some(),
    );
    tracing_subscriber::fmt()
        .with_ansi(ansi)
        .with_env_filter(
            EnvFilter::try_from_default_env().unwrap_or_else(|_| EnvFilter::new("info")),
        )
        .with_target(false)
        .with_timer(OffsetTime::new(
            time::UtcOffset::from_hms(8, 0, 0).expect("invalid UTC+8 offset"),
            time::format_description::well_known::Rfc3339,
        ))
        .init();

    let cli = Cli::parse();
    let identity_config = IdentityConfig {
        mode: cli.identity_mode,
    };

    let addr = SocketAddr::new(cli.host, cli.port);

    let api_key = load_api_key(cli.api_key_file.as_deref());
    ensure_secure_bind(host, api_key.is_some(), cli.allow_insecure_bind);

    let registry = Arc::new(WorkerRegistry::with_identity_config(
        CacheMaintenanceConfig {
            pending_ttl: std::time::Duration::from_secs(cli.pending_ttl_secs),
            content_ttl: std::time::Duration::from_secs(cli.content_ttl_secs),
            offload_ttl: std::time::Duration::from_secs(cli.offload_ttl_secs),
        },
        identity_config,
    ));
    let maintenance_registry = Arc::downgrade(&registry);
    let maintenance_interval = std::time::Duration::from_secs(cli.maintenance_interval_secs.max(1));
    tokio::spawn(async move {
        let mut ticker = tokio::time::interval(maintenance_interval);
        ticker.tick().await;
        loop {
            ticker.tick().await;
            let Some(registry) = maintenance_registry.upgrade() else {
                break;
            };
            let pruned = registry.maintenance().await;
            if pruned > 0 {
                tracing::debug!(pruned, "cache maintenance completed");
            }
        }
    });
    let state = AppState { registry };
    let router = create_router_with_auth(state, api_key);

    tracing::info!("KV conductor starting on {}", addr);

    let listener = tokio::net::TcpListener::bind(addr)
        .await
        .expect("failed to bind TCP listener");

    axum::serve(listener, router)
        .with_graceful_shutdown(shutdown_signal())
        .await
        .expect("server error");

    tracing::info!("KV conductor shut down");
}

/// Read the control-plane API key from `path`, if configured.
fn load_api_key(path: Option<&std::path::Path>) -> Option<String> {
    let path = path?;
    let key = std::fs::read_to_string(path)
        .unwrap_or_else(|error| panic!("failed to read API key file {}: {error}", path.display()));
    let key = key.trim().to_string();
    if key.is_empty() {
        panic!("API key file {} is empty", path.display());
    }
    if key.contains('\n') || key.contains('\r') {
        panic!(
            "API key file {} must contain exactly one line",
            path.display()
        );
    }
    Some(key)
}

/// Refuse to expose the control plane on a non-loopback address without a key.
fn ensure_secure_bind(host: IpAddr, auth_enabled: bool, allow_insecure_bind: bool) {
    if auth_enabled || host.is_loopback() {
        return;
    }
    if allow_insecure_bind {
        tracing::warn!(
            %host,
            "control-plane API key authentication is disabled; the KV conductor control API is reachable from the network"
        );
        return;
    }
    eprintln!(
        "error: KV conductor would listen on {host} without a control-plane API key. \
         Pass --api-key-file <path> to enable authentication, bind a loopback address, \
         or pass --allow-insecure-bind if this exposure is intentional."
    );
    std::process::exit(2);
}

async fn shutdown_signal() {
    let ctrl_c = async {
        tokio::signal::ctrl_c()
            .await
            .expect("failed to install Ctrl+C handler");
    };

    #[cfg(unix)]
    let sigterm = async {
        tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())
            .expect("failed to install SIGTERM handler")
            .recv()
            .await;
    };

    #[cfg(unix)]
    tokio::select! {
        () = ctrl_c => {},
        () = sigterm => {},
    }

    #[cfg(not(unix))]
    ctrl_c.await;

    tracing::info!("received shutdown signal, draining connections...");
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn host_cli_accepts_ip_literals_with_optional_ipv6_brackets() {
        let default = Cli::try_parse_from(["kv-conductor"]).unwrap();
        assert_eq!(default.host, "::".parse::<IpAddr>().unwrap());
        for (value, expected) in [("127.0.0.1", "127.0.0.1"), ("::1", "::1"), ("[::1]", "::1")] {
            let cli = Cli::try_parse_from(["kv-conductor", "--host", value]).unwrap();
            assert_eq!(cli.host, expected.parse::<IpAddr>().unwrap());
        }
        for value in ["[::1", "[::1]:13333", "[127.0.0.1]"] {
            assert!(Cli::try_parse_from(["kv-conductor", "--host", value]).is_err());
        }
    }

    #[test]
    fn identity_cli_defaults_to_legacy_and_accepts_v1_without_group() {
        let legacy = Cli::try_parse_from(["kv-conductor"]).unwrap();
        assert_eq!(legacy.identity_mode, IdentityMode::Legacy);
        let v1 = Cli::try_parse_from(["kv-conductor", "--identity-mode", "v1"]).unwrap();
        assert_eq!(v1.identity_mode, IdentityMode::V1);
        assert!(Cli::try_parse_from(["kv-conductor", "--identity-mode", "v2"]).is_err());
    }

    #[test]
    fn log_ansi_only_on_interactive_terminal_without_no_color() {
        // Piped/redirected stdout (kubectl logs, log files) must stay plain text.
        assert!(!log_ansi_enabled(false, false));
        assert!(!log_ansi_enabled(false, true));
        // NO_COLOR always wins, even on a terminal.
        assert!(!log_ansi_enabled(true, true));
        assert!(log_ansi_enabled(true, false));
    }
}
