# MindIE Motor One-Click Observability Stack

This directory provides one-click discovery and startup of Prometheus, Grafana, Tempo, OTel Collector, and other components.

## Document Navigation

| Document | Description |
|------|------|
| [SERVICE_GUIDE.md](SERVICE_GUIDE_en.md) | Prerequisites, image preparation, `launch.sh` start and stop, FAQ |
| [GRAFANA_GUIDE.md](GRAFANA_GUIDE_en.md) | Grafana pages, data sources, dashboard design, and steps to add metrics |

## Quick Start

```bash
cd examples/features/observability/stack
MOTOR_NAMESPACE=<namespace> ./launch.sh --minimal
```

Grafana default: <http://localhost:3000> (`motor` / `motor`).

## Proxy / Intranet Image Pulling

When the intranet needs a proxy to reach the internet, distinguish **Docker image pulling** (the current shell's `HTTP_PROXY`) from **native binary downloading** (`PROXY_SH` in `.env`); disabling the proxy during the discovery phase is recommended. For the complete description, see [SERVICE_GUIDE.md §2.4](SERVICE_GUIDE_en.md#24-proxy-configuration).
