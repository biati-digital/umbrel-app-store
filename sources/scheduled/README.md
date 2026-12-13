# Scheduled server

Scheduled delivers synchronized IMAP drafts through SMTP and returns Thunderbird
Remind Me messages to their original folder. It starts suspended with live SMTP
delivery disabled. On umbrelOS, open it through Umbrel with login enabled.

The standalone Compose setup is for local development and binds to loopback.
It stores the SQLite database and encryption key in separate named volumes.
Preserve both when upgrading, and stop the original instance before starting
another one with its data. A restored database needs manual reconciliation
against the mailbox before live delivery resumes.

Build and run locally with `docker compose up -d --build`, then open
`http://127.0.0.1:47821`. Run the tests with
`python -m unittest discover -s tests -v` after installing `requirements.txt`.

## Thunderbird Send Later

Scheduled scans each active account's configured Drafts mailbox for
`X-Macos-Native-Send-At` (Unix milliseconds). It tracks drafts in SQLite,
sends them when due if live SMTP is enabled, files them in Sent, and removes
the original draft. The scheduling header and client bookkeeping are removed
from the outgoing message. Rescheduled or removed drafts are reconciled before
sending. Disable **Send Later check** in macos-native when Scheduled handles
that mailbox, and run only one Scheduled worker per account.

## Remind Me

Set **Remind Me mailbox** in Scheduled account settings to the actual IMAP
folder name, including any translation used by your provider. New reminders
carry `X-Macos-Native-Remind-At` (Unix milliseconds) and
`X-Macos-Native-Remind-Back` (percent-encoded return folder). At the due time,
Scheduled verifies that the return folder exists, appends a copy without the
reminder headers, confirms it is unread, and only then removes the held copy.
Conflicts and interrupted moves appear in **Remind Me returns** as `attention`
and require manual review. Disable **Remind Me check** in macos-native when
Scheduled handles these reminders. Existing reminders without these headers
still need Thunderbird's check or must be rescheduled.

Reminder returns use IMAP and therefore happen even with live SMTP disabled.
Global or account suspension stops both scans. Mailbox moves are not atomic;
test with a disposable account before relying on the workflow.

The dashboard and SQLite database retain the latest 50 completed deliveries
and 50 completed reminder returns. Active deliveries and entries needing manual
review stay until resolved, so pruning cannot trigger another SMTP attempt or
hide an interrupted mailbox move. Accounts, encrypted credentials and settings
remain in SQLite; `/secrets/master.key` holds the separate encryption key.
