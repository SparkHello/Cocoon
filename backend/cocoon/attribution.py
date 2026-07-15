from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence


@dataclass(frozen=True, slots=True)
class Attribution:
    history_item: Mapping[str, Any]
    impression_id: str | None
    confidence: float
    ambiguous: bool
    reason: str


def _milliseconds(value: int | float) -> int:
    numeric = int(value)
    return numeric * 1000 if numeric < 10_000_000_000 else numeric


def attribute_history(
    history_items: Sequence[Mapping[str, Any]],
    clicks: Sequence[Mapping[str, Any]],
    *,
    max_age_ms: int = 24 * 60 * 60 * 1000,
    ambiguity_window_ms: int = 60_000,
) -> list[Attribution]:
    """Attribute each observation to at most one recent click; never fan out by bvid."""
    results: list[Attribution] = []
    for item in history_items:
        observed_at = _milliseconds(item.get("viewed_at") or item.get("observed_at") or 0)
        best_by_impression: dict[str, tuple[int, Mapping[str, Any]]] = {}
        for click in clicks:
            if str(click.get("bvid")) != str(item.get("bvid")):
                continue
            item_cid, click_cid = item.get("cid"), click.get("cid")
            if item_cid and click_cid and str(item_cid) != str(click_cid):
                continue
            clicked_at = _milliseconds(click.get("clicked_at") or click.get("occurred_at") or 0)
            delta = observed_at - clicked_at
            if 0 <= delta <= max_age_ms:
                impression_key = str(click.get("impression_id"))
                current = best_by_impression.get(impression_key)
                if current is None or delta < current[0]:
                    best_by_impression[impression_key] = (delta, click)
        matches = list(best_by_impression.values())
        matches.sort(key=lambda pair: pair[0])
        if not matches:
            results.append(Attribution(item, None, 0.0, False, "no_recent_click"))
            continue
        best_delta, best = matches[0]
        ambiguous = len(matches) > 1 and abs(matches[1][0] - best_delta) <= ambiguity_window_ms
        confidence = 0.25 if ambiguous else max(0.35, 0.8 - best_delta / max_age_ms * 0.45)
        results.append(
            Attribution(
                item,
                None if ambiguous else str(best.get("impression_id")),
                confidence,
                ambiguous,
                "multiple_recent_clicks" if ambiguous else "nearest_recent_click",
            )
        )
    return results
