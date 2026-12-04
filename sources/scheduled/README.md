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
