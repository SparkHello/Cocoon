# HTTP contract

All routes are same-origin JSON routes under `/api`. IDs are opaque strings. Timestamps are ISO-8601 UTC unless explicitly described as epoch seconds from an upstream fixture.

## Feed

`POST /api/feed-runs`

```json
{
  "limit": 12,
  "mode": "auto",
  "manual_bvids": []
}
```

The response contains `run_id`, the actually selected `mode`, `algorithm_version`, `seed`, `filter_status` and `candidates`. `filter_status` reports the always-on explicit-rule layer (`removed`, `remaining`, `matched`, `reordered`, backfill/shortfall counts and safe human-readable reasons). When semantic rules exist it also reports `semantic_state` (`available`, `partial` or `unavailable`) and batch-level classifier coverage. Unevaluated semantic hard exclusions fail closed; a bounded literal fallback remains available only to soft ordering rules. Each candidate contains a unique `impression_id`, `position`, `ranker`, a score explanation and a `video` object. Only this impression ID may be used for browser events. The normal UI always uses `auto`; explicit phase values exist for fixtures and controlled tests.

Explicit, non-shadow preferences are applied before every phase, including `shadow`. The phase controls whether learned ranking is served; it does not disable a user's stated filtering policy. Hard filters are never silently relaxed. The provider may over-fetch a bounded candidate pool so filtered top positions can be backfilled.

`GET /api/feed-runs/{run_id}/candidates` returns the same run's persisted, immutable feature snapshot. It never starts a new recommendation run or changes impression IDs. An existing run with no eligible candidates returns `200` with an empty list; only an unknown run ID returns `404`.

`POST /api/candidates/manual` accepts `{"items":[{"bvid":"BV..."}]}` (or items with `url`) and makes normalized candidates available to subsequent feed runs. The convenience shape `{"input":"BV...\nhttps://..."}` is also accepted.

## Browser events

`POST /api/events/batch`

```json
{
  "events": [
    {
      "event_id": "client-generated-id",
      "impression_id": "opaque-id",
      "event_type": "IMPRESSION",
      "client_ts": "2026-07-15T04:00:00Z",
      "metadata": { "visible_ms": 1350, "visible_ratio": 0.82, "page_active_ms": 1350 }
    }
  ]
}
```

Canonical browser types are `IMPRESSION`, `SERIOUS_IMPRESSION`, `CLICK`, `WATCH`, `LIKE`, `COIN`, `FAVORITE`, `COMMENT`, `FOLLOW`, `TRIPLE`, `VOTE`, `DISLIKE` and `LESS`. The older names `EXPOSURE`, `SERIOUS_EXPOSURE`, `DOWNRANK`, `COLLECT`, `FAVOURITE` and `THREE_LINK` are normalized for compatibility. `client_ts` accepts epoch milliseconds or ISO-8601. Reusing an `event_id` is idempotent; the response lists rejected event IDs without discarding accepted siblings.

An interaction that the user confirms happened on Bilibili carries provenance and state in metadata:

```json
{
  "source": "bilibili",
  "target": "video:BV...",
  "delta": 1,
  "verified": true,
  "verification": "user_confirmed",
  "dedupe_key": "bilibili:video:BV...:coin"
}
```

`delta` is `1` for an active relationship and `-1` for a later revocation. A relationship uses the same `dedupe_key` in both directions, so identical-state retries do not add evidence while `+1/-1/+1` remains an auditable append-only transition. `FOLLOW` targets the candidate creator (`up:<mid>`); content interactions target the current candidate video. The server canonicalizes targets instead of trusting arbitrary client targets.

`user_confirmed` means exactly that: Cocoon records a fact explicitly confirmed by the local user; it is not a claim that Bilibili's API verified the action. A future read adapter may use `verification: "provider"`. Unverified external interaction metadata is stored as a fact but cannot train the recommender. Existing Cocoon-native `LIKE`, `LESS` and `DISLIKE` buttons remain trusted local explicit feedback.

The interaction projector treats `TRIPLE` as the combined like/coin/favorite state, prevents component double counting, caps total current evidence contributed by one source/target relationship across feed runs, and uses weaker evidence for comments and votes. A follow updates creator evidence rather than treating every tag on one video as strongly preferred. Revocations rebuild the projection from immutable facts; they are not converted into negative preference feedback.

Each batch error includes `retryable`. Contract and target-validation rejections are permanent (`false`), while transient projection/runtime failures are retryable (`true`). The browser removes permanent failures from its offline queue and retains transient failures for a later flush.

`POST /api/interactions/current` hydrates the reduced current state for 1–100
videos. It accepts `{"bvids":["BV..."]}` and returns
`{"items":[{"bvid":"BV...","active":["TRIPLE","FOLLOW"]}]}` in request
order. `active` contains verified Bilibili state only: revoked facts are absent,
`TRIPLE` replaces its component actions, and `FOLLOW` is included for every
requested video whose uploader matches the active follow state.

`POST /api/interactions/current` accepts `{"bvids":["BV..."]}` (at most 100 unique valid IDs) and returns the reduced active, trusted Bilibili interaction state for each requested video. Component actions hidden by an active `TRIPLE`, revoked states and duplicate reports are already reduced; an active uploader follow is included as `FOLLOW` on every requested video by that uploader. The feed uses this bounded read to restore badges after refresh and overlays locally queued offline transitions until they are acknowledged.

A `WATCH` event may be user-self-reported from a clicked card (finished / half / barely watched). Its metadata must carry `watch_seconds` and `duration` in seconds; the browser marks the origin with `self_report`. This keeps attributable watch observations available while the experimental Bilibili history sync stays disabled.

After a click hides the page, the browser also submits an automatic estimate on return (`self_report: "auto_away"`) using the time spent away, clamped to the video duration and only inside a plausibility window (at most `duration * 1.5 + 120s`; longer absences are discarded entirely). Estimates carry reduced `signal_quality` (0.6, or 0.45 when the absence clearly exceeds the video length and "finished" cannot be distinguished from "interrupted") and `attribution_confidence` (0.7). An explicit correction simply appends a later observation. Per-impression metrics prefer exact history-sync observations over client estimates, then fall back to the latest observation.

## Instructions and preferences

- `POST /api/instructions/parse`: raw Chinese text to a non-authoritative draft.
- `POST /api/instructions/confirm`: confirms a draft and appends preference events.
- `POST /api/instructions/undo`: appends compensating events.
- `GET /api/preferences`: current projection plus confidence/evidence summary.
- `POST /api/preferences/rollback-preview`: projection diff at a timestamp.
- `POST /api/preferences/rollback`: append one confirmed rollback group; the matching `preview_token` from the immediately preceding preview is mandatory.

LLM output is never written directly. Backend validation, conflict rules and confirmation requirements are authoritative.

## Questions

- `GET /api/questions/next` returns zero or one eligible non-modal question.
- `POST /api/questions/{id}/answer` accepts a stable option ID or free text.
- `POST /api/questions/{id}/ignore` records dismissal and applies cooldown rules.

## Operations

- `GET /api/metrics`: experiment and engagement aggregates.
- `GET /api/system/health`: database, providers, circuit breakers, scheduler and backup state. Secret values are never returned.
- `GET|POST /api/system/cloud-settings`: read or change the DeepSeek/Kimi opt-in booleans. Enabling fails unless the corresponding secret already exists in Windows Credential Manager; the API never accepts or returns a key.
- `POST /api/system/provider/probe`: perform the one explicit experimental Bilibili contract probe required before live reads are allowed.
