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

The response contains `run_id`, the actually selected `mode`, `algorithm_version`, `seed` and `candidates`. Each candidate contains a unique `impression_id`, `position`, `ranker`, a score explanation and a `video` object. Only this impression ID may be used for browser events. The normal UI always uses `auto`; explicit phase values exist for fixtures and controlled tests.

`GET /api/feed-runs/{run_id}/candidates` returns the same run's persisted candidate snapshot, including any details that finished loading after the first response. It never starts a new recommendation run or changes impression IDs.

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

Canonical browser types are `IMPRESSION`, `SERIOUS_IMPRESSION`, `CLICK`, `WATCH`, `LIKE`, `DISLIKE` and `LESS`. The older names `EXPOSURE`, `SERIOUS_EXPOSURE` and `DOWNRANK` are normalized for compatibility. `client_ts` accepts epoch milliseconds or ISO-8601. Reusing an `event_id` is idempotent; the response lists rejected event IDs without discarding accepted siblings.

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
