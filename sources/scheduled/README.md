# Scheduled server

Scheduled schedules synchronized IMAP drafts and delivers them through SMTP.
It starts suspended with live delivery disabled. On umbrelOS, open the app
through Umbrel with login enabled and use the HTTPS address for Apple Mail.

The standalone Compose is for local development and binds to loopback.
It stores the database and encryption key in two named volumes. Preserve
both when migrating an existing installation, and stop the original
instance before starting another one with its data. Restoring a stale
database can leave deliveries ambiguous. Reconcile them against the
mailbox before resuming live delivery.

Build and run locally with `docker compose up -d --build`, then open
`http://127.0.0.1:47821`. The tests use simulated mail connections.

## Apple Mail extension (0.2.0)

The dashboard's **Pair Apple Mail** button issues a pairing code once. The
Scheduled extension for Apple Mail stores it in the Mac's keychain and uses
it as a bearer token on `/device/v1/*`, the only path Umbrel's app proxy
lets through without the Umbrel login. Revoke codes from the dashboard.

When you click Send on a message armed in the extension, Apple Mail hands
the complete message (HTML, signature, attachments, Cc and Bcc) to the
extension, which uploads it here. Scheduled appends it to the account's
`Scheduled` folder, reads it back, and only then confirms. Delivery later
refuses to send if the same Message-ID is found in Sent or Drafts, so a
message that Mail sent anyway, or a draft left behind, is never delivered twice.
