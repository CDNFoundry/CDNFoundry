---
title: Connect OpenTelemetry tools
description: Receiver settings for sending CDNFoundry logs and traces to an OpenTelemetry Collector and other OTLP tools.
---

# Connect OpenTelemetry tools

This page shows what to enter in an [OpenTelemetry destination](log-push.md#opentelemetry-logs) for common receivers.

**Example:** your traces live in one tool and your logs in another. You run one OpenTelemetry Collector, add it as the
destination for both, and let it forward each to its place. CDNFoundry talks only to the Collector.

**When it fails:** delivery follows the [retry rules](log-push.md#what-happens-when-the-receiver-does-not-accept-a-request).
Your website is not affected.

**Who needs it:** those who already run a tool that reads OTLP. Without one, use the panel's [request logs](logs.md).

Every receiver must:

- accept **OTLP over HTTP with JSON encoding**. gRPC and protobuf encoding are not sent.
- answer on **HTTPS** with a certificate from a public certificate authority.
- have a public address. Loopback, private, link-local, and platform addresses are refused.

## OpenTelemetry Collector

This is the receiver the project tests against. It listens on port 4318 and checks nothing else, so put your own
authentication in front of it (for example a reverse proxy that requires a header).

```yaml
receivers:
  otlp:
    protocols:
      http:
        endpoint: 0.0.0.0:4318
        tls:
          cert_file: /etc/otelcol/cert.pem
          key_file: /etc/otelcol/key.pem
exporters:
  debug:
service:
  pipelines:
    logs:
      receivers: [otlp]
      exporters: [debug]
    traces:
      receivers: [otlp]
      exporters: [debug]
```

In the panel: **OTLP endpoint** `https://otel.example.com:4318`, no headers.

## Other tools

Many tools and hosted services accept OTLP. Take the address and the header from their documentation. The project has not
tested them.

| Field | What to look for in the tool's documentation |
| --- | --- |
| **OTLP endpoint** | The "OTLP/HTTP endpoint". Give the base address, without `/v1/logs` or `/v1/traces`. Some tools add a prefix, such as `/otlp`; keep it |
| **Headers** | The API key or `Authorization` header it asks for |
| **Send** | Some tools take only traces or only logs. Add one destination for each |

If **Send test** fails, the Operation shows the status and message the receiver answered. See
[Troubleshooting](../troubleshooting/by-symptom.md#opentelemetry-destination).
