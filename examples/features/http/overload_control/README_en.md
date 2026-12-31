# Feature Introduction

A powerful overload control library that supports rate limiting and overload protection for multiple web frameworks.

## Features

- 🚀 **High-performance rate limiting**: supports QPS rate limiting, concurrency limiting, quota limiting, and other rate limiting strategies
- 🎯 **Precise matching**: tag-based request matching and grouped rate limiting

### Quick Start

1. Install

```bash
pip install git+https://gitcode.com/openFuyao/olc-python.git@v0.1.0
```

This installs the OLC core library.
The installation is successful when the following appears

```bash
Successfully built olc
Installing collected packages: olc
Successfully installed olc-0.1.0
```

#### Example

A default configuration file is already available at examples/features/http/overload_control/config:
The default configuration file has the following effects:
Rule completions_flow_group: for the /v1/completions and /v1/chat/completions interfaces, 1000 requests pass every 60 seconds
Rule completions_concurrent_group: for the /v1/completions and /v1/chat/completions interfaces, concurrency control with 100 concurrent requests

For the rule configuration details, see the [official OLC documentation](https://gitcode.com/openFuyao/olc-python)

**config/overload-config.properties**:

```properties
# Project name, corresponding to the domain in the rules
olc.sdk.domain=coordinator
# Dynamic switch
olc.sdk.switch=on

# Read the rate limiting rules locally
olc.sdk.config.stub=jsonfile
# Rule file name
olc.stub.jsonfile.name=olc.json
```

**config/olc.json**:

```json

{
  "domain": "coordinator",
  "rules": [
    {
      "group": {
        "priority": 50,
        "enabled": true,
        "name": "completions_flow_group",
        "tags": [
          {
            "tag": "URL",
            "match": "equal",
            "values": [
              "/v1/completions",
              "/v1/chat/completions"
            ]
          }
        ]
      },
      "flow": {
        "name": "completions_flow",
        "enabled": true,
        "flowControlMode": "quota",
        "timeUnit": "second",
        "timeInterval": 60,
        "rateLimit": 1000,
        "burstLimit": 1000
      }
    },
    {
      "group": {
        "priority": 50,
        "enabled": true,
        "name": "completions_concurrent_group",
        "tags": [
          {
            "tag": "URL",
            "match": "equal",
            "values": [
              "/v1/completions",
              "/v1/chat/completions"
            ]
          }
        ]
      },
      "flow": {
        "name": "completions_concurrent",
        "enabled": true,
        "flowControlMode": "concurrent",
        "rateLimit": 100
      }
    }
  ]
}
```

#### Enabling OLC in the Coordinator

Modify the related configuration items in user_config.json

```json

{
  "version": "v2.0",
  "motor_coordinator_config": {
    "rate_limit_config": {
      "provider": "olc",
      "olc_config_path": "examples/features/http/overload_control/config"
    }
  }

}
```

### Extension Notes

When more tag dimensions are needed, add further tag extraction methods for requests in the _extract_tags_from_request method
