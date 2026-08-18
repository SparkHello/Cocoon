# Cocoon architecture

## Runtime shape

- One FastAPI process owns HTTP endpoints, scheduled jobs and SQLite writes.
- The built React bundle is served by FastAPI from the same origin.
- SQLite runs in WAL mode. Immutable facts and append-only preference events are authoritative; projections are rebuildable.
- External systems are behind explicit providers: Bili read, DeepSeek analysis and Kimi copy generation.

## Request flow

1. `POST /api/feed-runs` captures local time context, obtains a candidate snapshot and holds a process-local one-shot lease so concurrent requests cannot both use the same next-run instruction. The run rows and matching `EXPIRED` preference events commit in one SQLite transaction.
2. An always-on deterministic policy layer applies confirmed long-term and next-run rules to homepage candidates. It may backfill from a bounded larger pool, but never relaxes a hard rule.
3. The selected experiment phase then preserves the policy-adjusted baseline, interleaves it with the learned ranker, or serves the learned ranker. The run records its version, random seed, immutable candidate features, the relevant posterior subset/hash and fact watermarks before returning up to twelve cards.
4. The browser batches visibility, click, explicit feedback and provenance-bearing interaction state transitions by impression ID.
   It hydrates the reduced current interaction state in one bounded read and overlays unsent local transitions, so refreshes do not manufacture a second positive event before a revoke is possible.
5. A pending clicked video can receive delayed watch observations. Attribution always targets one concrete click or remains unassigned.
6. Trusted current interaction states update rebuildable feature posteriors and preference confidence projections. Repeated states, revocations and three-link components are reduced before evidence is applied. Posterior evidence decays exponentially with a configurable half-life (the (1,1) prior never decays), and implicit evidence is position-debiased: weak negatives are discounted by the display position's examination propensity, watch outcomes earn a bounded inverse-propensity uplift, explicit and verified interactions are left uncorrected.
7. Eligible anomalies become queued questions and are shown on a later feed visit.

## Source-of-truth boundaries

- `feed_runs`, `run_candidates`, `impressions`: immutable recommendation facts.
- `interaction_events`, `watch_observations`: append-only behavior facts. Interaction provenance, canonical target, verification tier, relationship key and state delta are stored alongside the original metadata.
- `preference_events`: the only preference source of truth.
- `preferences_current`, posterior tables, question state and metrics: projections/caches.
- Provider credentials never enter any of these stores.

## Failure behavior

- Missing cloud credentials: deterministic parser/question templates and statistical ranking remain available.
- Missing semantic enrichment: soft rules may fall back conservatively to literal title/category/tag matching. Semantic hard exclusions never treat an unknown classification as a non-match; unavailable candidates are withheld and `filter_status.semantic_state` exposes unavailable or partial coverage.
- A hard rule that removes the full pool yields an empty/short feed and a visible status; serving does not silently bypass the user's rule.
- Feed creation timeboxes the experimental provider (7 seconds) and semantic classification (5 seconds), leaving enough browser-request budget to commit the run and one-shot preference consumption together. A slow provider falls back locally; a slow hard-semantic classifier fails closed.
- Bili schema mismatch or authentication failure: provider is suspended; cached/manual candidates remain available.
- `-352` or `-412`: immediate 24-hour pause; three occurrences within seven days disable the adapter.
- Verified interaction state changes update feature posteriors incrementally (the decayed aggregate is linear, so revocations apply the exact negative of the original evidence); the full replay rebuild only runs at startup and after uploader-identity enrichment.
- The nightly backup copies the database over a dedicated second connection (WAL readers never block writers), so serving continues during the copy; backup failure never blocks serving, but is surfaced prominently in health state.
- A daily retention job deletes expired `candidate_cache` rows, completed history checks, diagnostics older than 90 days, and strips the bulky snapshots from `feed_runs` metadata older than 90 days (the compact audit skeleton remains). Immutable fact ledgers are never pruned.
