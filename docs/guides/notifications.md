---
title: Notifications
description: Send alerts and domain events to Telegram, Discord, Slack, or a webhook, as an administrator or as a domain user.
---

# Notifications

CDNFoundry sends messages to Telegram, Discord, Slack, and (for administrators) a
generic webhook. One `notifier` container delivers every message, so it is the only
container that needs outbound access to these providers.

**The problem it solves:** a certificate for `www.example.com` cannot be renewed
at night. Without a channel you find out when visitors complain. With a Telegram
channel you get a message.

**When it fails:** a channel that fails 10 times in a row is paused and shows the
last error. Alerts still show in Prometheus, and your websites are not affected.

**Who needs it:** every production administrator. Domain users need it only if
they want to be told about their own domains.

**You need:** an administrator account to add platform channels, or a domain-user
account while an administrator has turned domain-user channels on.

This page is about messages outside the panel. The bell inside the domain panel needs no setup:
see [The bell](../handbook/domain-user/account.md#the-bell).

## Who receives what

| Channel owner | Receives |
| --- | --- |
| Administrator (platform channel) | Every Alertmanager alert and every domain event for all domains |
| Domain user | The events you pick, for the domains assigned to you only |

A domain user never receives an event for a domain that is not assigned to them. Platform
alerts such as a stale edge heartbeat never reach a domain user.

## Events

| Event | Sent when |
| --- | --- |
| Certificate issued | A managed certificate was issued |
| Certificate issuance failed | An order failed after its retries |
| Certificate expiring | A certificate is inside the expiry alert window |
| Domain verified | The nameservers were verified and the domain became active |
| DNS deployment failed | A zone reconciliation used its whole retry budget |
| Incident profile started, Incident profile ended | A domain's [incident profile](incident-response.md#under-attack-mode-on-a-domain) turned on or off |
| Security state changed | The automatic security state of a domain changed |
| Origin errors above threshold | Origin errors reached the platform threshold over five minutes |
| Server errors jumped | The share of 5xx responses over five minutes reached the threshold and at least doubled against the hour before. One notification, and none again while it lasts |
| Response time jumped | The P95 response time over five minutes is above the minimum and well above the hour before. One notification, and none again while it lasts |
| Mitigated requests above threshold | The domain's [security alert](security.md#security-alerts) threshold was reached |
| Log push failing | A [log push](log-push.md) destination failed several deliveries in a row |
| New script or connection seen on a page | [Client-side security](security.md#client-side-security) saw a script or connection after its baseline window |
| Platform alert (administrators only) | Alertmanager sent an alert |
| Internet incident (administrators only) | [Internet Intelligence](internet-intelligence.md#incidents) opened an incident for a watched target, or it recovered |

## Add a channel as an administrator

1. Open **Settings → Notifications**.
2. Choose a type, name the channel, and fill its fields. Tokens and webhook URLs are
   stored encrypted and are never shown again.
3. Keep every event, or narrow the list.
4. Choose **Add channel**, then **Send test**. The test is an operation; the result
   appears on the channel.

A generic webhook receives signed JSON. Its signing secret is shown once, when you add
the channel. Your receiver checks the `X-CDNFoundry-Signature` header, which holds
`sha256=` and the HMAC-SHA256 of the body.

The same actions are in the API under `/api/admin/notification-channels`.

## Add a channel as a domain user

An administrator turns this on in **Settings → Platform settings**, group **Notifications** ("Domain users can
add notification channels"). It starts on in a new installation. When it is on, **Account → Notifications**
appears in your menu. Pick at least one event. When the switch is turned off, your channels
stop sending within one minute and are kept.

The same actions are in the API under `/api/notification-channels`.

## Limits and safety

- **Counts.** Each user may keep 5 channels, and the platform 20 (both are settings).
- **Rate.** A channel sends at most 6 messages a minute. Further events inside the minute
  are merged into one digest message that goes out when the minute ends.
- **Pause.** A channel whose deliveries fail 10 times in a row is paused, and its owner sees
  the last error. Fix the destination, then choose **Resume**.
- **Addresses.** Discord and Slack addresses must use HTTPS on the provider's own host. A
  webhook goes through the same destination checks as an origin: no loopback, private,
  link-local, metadata, or platform address. A public webhook address must use HTTPS.
  Plain HTTP works only for a private address in the origin safety allow-list. The address
  is checked again and pinned when the notifier connects.
- **What the signature does.** The HMAC signature shows that a message came from this
  platform. It does not hide the content; HTTPS does that.
- **Nothing on the request path.** Delivery runs on its own `notifications` queue lane, so a
  slow or failing provider never delays another lane, and no alert is stored: only channel
  settings are saved.

## How alerts get there

Alertmanager groups alerts and posts each group to a private receiver in the control plane,
authenticated with the monitoring token. The receiver answers `404` without it. It reads no
database rows and writes none: it queues one message for the platform channels. The always
firing `Watchdog` alert is recorded as a heartbeat and never sent. See
[monitoring](../operations/monitoring.md#alert-delivery).
