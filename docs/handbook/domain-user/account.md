---
title: Your account
description: API tokens, notification channels, the assistant, and your profile in the domain panel.
pageClass: cdnf-wide
---

# Your account

The **Account** group of the menu holds what belongs to you rather than to one
domain. Administrators have the same pages in the admin panel, with a wider
scope: see the [Admin handbook](../admin/security-and-access.md#api-tokens).

For example, your deployment script needs to purge the cache after a release: you create a token here that can do only that.

## API tokens

**Where:** menu **Account → API tokens**, at `/app/tokens`.
**Who:** every domain user.

<Screenshot name="app-api-tokens" alt="The API tokens page with the form to create a token (name, access, lifetime, domain limit) and the list of existing tokens." caption="API tokens. The token value is shown once, right after you create it." />

1. Enter a **Name** that says what the token is for, such as *Deployment
   automation*.
2. Choose its **Access**: **Full access**, **Read only**, **DNS records only**,
   or **Cache purge only**.
3. Set **Expires after**, in days: 90 unless you change it, 365 at most.
4. Optionally pick domains under **Limit to domains**. Empty means every domain
   you can access, now and later.
5. Choose **Create token**, then **Copy token**, and store it in your secret
   store. It is never shown again.

A token can do only what you can do, and only on your domains. **Revoke** ends
it at once. The list shows when each token ends. Disabling your account revokes
every token. Use a token as `Authorization: Bearer <token>`; see the
[API conventions](../../reference/api/index.md) and
[API tokens](../../guides/users-and-access.md#api-tokens).

**API reference**, at the top of the page, opens the
[API reference](../../reference/api/explorer.md) in a new tab. It lists every
operation with its parameters, request fields, and response fields.

**Allowed networks** is optional: enter addresses or networks to limit where the
token works. While the administrator has [frozen
changes](../../guides/account-protection.md#freeze-every-change), a banner says
**Changes are frozen**, changes are refused, and you cannot create a token.

## The bell

**Where:** the bell at the top right of every page. A number on it counts the
notices you have not read.
**Who:** every domain user. It needs no setup, and you see only notices about
domains assigned to you at the time.

<Screenshot name="app-notices" alt="The notices sheet open on the right with three notices: nameservers changed, domain registration expires soon, and nameservers verified, and the actions Mark all as read and Clear." caption="Notices under the bell, newest first. Unread notices are marked." />

For example, someone changes the nameservers of `example.com` at the registrar:
the bell shows **Nameservers changed**, so you find out in the panel.

| Notice | You get it when |
| --- | --- |
| **Nameservers verified** | The nameservers match and the domain is active |
| **Nameservers changed** | The registrar shows other nameservers, so the domain is unverified. Set the assigned ones again |
| **Domain registration expires soon** | The registration ends within 30 days, and again at 14, 7, 1, and 0 days. Renew it at your registrar. An administrator can [change the 30](../../reference/platform-settings.md#domain-monitoring) |

1. Choose the bell. The notices open on the right.
2. Choose **Mark all as read** to remove the number and keep the notices, or
   **Clear** to delete them all. The **X** on a notice deletes only that one.
3. Choose **Open domain** on a notice to go to the domain it is about. This also
   marks the notice as read. A notice has no **Open domain** when the domain was
   deleted or is no longer assigned to you.

**How you know it worked:** the number on the bell is gone. An open page looks
for new notices every 30 seconds by itself.

To get messages outside the panel, and for more events such as certificates, add
a channel under [Notifications](#notifications).

## Notifications

**Where:** menu **Account → Notifications**, at `/app/notifications`.
**Who:** domain users, only when the platform lets them add channels. Otherwise
the menu entry is not shown.

<Screenshot name="app-notifications" alt="The Notifications page with the form to add a Telegram, Discord, or Slack channel and the list of channels." caption="Notifications. Channels receive events for your domains only." />

1. Choose the channel type: **Telegram**, **Discord**, or **Slack**.
2. Give it a **Name**, and the bot token and chat ID (Telegram) or the webhook
   address (Discord, Slack).
3. Pick the events to send.
4. Choose **Add channel**, then **Send test**, and check that the message
   arrives.

A channel whose deliveries fail 10 times in a row is paused and shows the last
error; fix the destination, then choose **Resume**. **Remove**
deletes it. You never receive events for domains that are not yours, and never
platform alerts. The events: [Notifications](../../guides/notifications.md#events).

## Assistant

**Where:** menu **Account → Assistant**, at `/app/assistant`, or **Ask
assistant** on a domain page.
**Who:** domain users, only when an administrator turns the assistant on for
domain users.

<Screenshot name="app-assistant" alt="The Assistant page with an empty conversation, three suggested questions, the Question box with Send question, and Session context with the Domain and Topic choices." caption="A new conversation. Session context on the right sets the domain and the topic." />

1. Under **Session context**, choose a **Domain** and a **Topic**
   (**Documentation**, **Domain health**, or **Domain traffic**). Opened from a
   domain page, the domain and **Domain health** are already chosen.
2. Type a question of up to 240 characters in **Question**, or pick a
   suggested one, and choose **Send question** (or press Enter).
3. Choose **New conversation** to start again. **History** appears once you
   have an earlier conversation and reopens it.

The assistant reads only what your account may
already see, and it cannot change anything: it explains and links to the page
where you act. What leaves the platform, and the limits:
[Assistant](../../guides/assistant.md).

## Profile

**Where:** the round button with your initials at the top right (the user
menu), then **Profile**, at `/app/profile`.

<Screenshot name="app-user-menu" alt="The user menu open at the top right with Profile, the light, dark, and system theme buttons, and Sign out." caption="The user menu: Profile, the theme, and Sign out." />

<Screenshot name="app-profile" alt="The profile page with name, email address, and password fields." caption="Your profile." />

Change your name, email address, or password. A new email address or password
asks for your current password; a new password must have at least 12
characters with upper-case and lower-case letters and a number, and it revokes
your other API tokens. The three buttons in the same menu pick
the light theme, the dark theme, or the system setting. See
[Profiles and passwords](../../guides/users-and-access.md#profiles-and-passwords).
