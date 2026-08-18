# Operations

## Local-only default

The backend must bind to `127.0.0.1` by default. Remote phone access is expected to be provided by Tailscale Serve inside the user's tailnet. Do not enable Tailscale Funnel, router port-forwarding, or a public reverse proxy for this application.

The React bundle and API share one origin. CORS is disabled unless an explicit development origin is configured. Browser write requests use same-origin cookies/headers and reject unexpected origins.

## Secrets

Development can read `.env`; committed examples contain no values. A Windows deployment should provision the following through Credential Manager where possible:

- Bili session cookies for the experimental read provider.
- `DEEPSEEK_API_KEY`.
- `KIMI_API_KEY`.

Secrets must be redacted from exception strings, provider telemetry, request fixtures and exports. The settings endpoint reports only `configured: true|false`.

## Experimental Bili provider

The provider is disabled until all of these are true:

1. The user explicitly enables it.
2. Required credentials are available server-side.
3. A one-shot contract probe validates response status and required fields.

The provider uses a single in-flight request and a conservative server-side interval. It does not attempt to solve challenges or alter a TLS fingerprint. Risk responses and schema changes open the circuit breaker. Manual candidate import and cached unseen candidates remain available while the circuit is open.

## Backup

At 03:30 Asia/Shanghai the service copies the database with `VACUUM INTO` over a dedicated second connection — in WAL mode the copy never takes the serving lock, so requests keep running during the backup. The result is written as a hidden `.tmp.sqlite3` file, verified with `PRAGMA integrity_check`, then atomically renamed. The default target is `D:\CocoonBackups` on Windows, which is expected to be on a separate physical disk; on other platforms the default is `data/backups` (same disk as the database), so set `COCOON_BACKUP_DIR` to a different volume there.

Retention:

- 30 daily backups.
- 12 monthly backups.
- 10 manual backups.
- A monthly read-only restore check.
- Pruned backup registry rows and failed-backup diagnostics older than 30 days are removed with the files.

The service never silently deletes the last known-good backup. Low space, failed integrity checks and missed backup schedules appear in `/api/system/health`.

A daily retention job (20 minutes after the backup) bounds database growth: expired `candidate_cache` rows (manual imports never expire), completed `pending_history_checks` after 7 days, `candidate_filter_events` and `provider_failures` after 90 days, and the bulky posterior/candidate snapshots inside `feed_runs.metadata_json` after 90 days. Immutable fact tables are never pruned.

## Rollback semantics

Preference rollback does not truncate events or restore the whole SQLite file. It performs a replay to the requested timestamp, shows a diff, and appends compensating `REVERTED` events in one rollback group. Behavior facts and later evidence remain auditable.

Use a database backup only for physical loss or corruption, not for ordinary preference mistakes.
