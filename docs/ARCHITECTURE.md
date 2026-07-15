# BiliLens architecture

## Runtime shape

- One FastAPI process owns HTTP endpoints, scheduled jobs and SQLite writes.
- The built React bundle is served by FastAPI from the same origin.
- SQLite runs in WAL mode. Immutable facts and append-only preference events are authoritative; projections are rebuildable.
- External systems are behind explicit providers: Bili read, DeepSeek analysis and Kimi copy generation.

## Request flow

1. `POST /api/feed-runs` captures local time context, consumes at most one next-run instruction and obtains a candidate snapshot.
2. The ranker records its version and random seed, creates immutable run candidates and impressions, then returns twelve cards.
3. The browser batches visibility, click and explicit-feedback events by impression ID.
4. A pending clicked video can receive delayed watch observations. Attribution always targets one concrete click or remains unassigned.
5. Interaction facts update rebuildable feature posteriors and preference confidence projections.
6. Eligible anomalies become queued questions and are shown on a later feed visit.

## Source-of-truth boundaries

- `feed_runs`, `run_candidates`, `impressions`: immutable recommendation facts.
- `interaction_events`, `watch_observations`: append-only behavior facts.
- `preference_events`: the only preference source of truth.
- `preferences_current`, posterior tables, question state and metrics: projections/caches.
- Provider credentials never enter any of these stores.

## Failure behavior

- Missing cloud credentials: deterministic parser/question templates and statistical ranking remain available.
- Bili schema mismatch or authentication failure: provider is suspended; cached/manual candidates remain available.
- `-352` or `-412`: immediate 24-hour pause; three occurrences within seven days disable the adapter.
- Backup failure never blocks serving, but is surfaced prominently in health state.
