from __future__ import annotations

from backend.bililens.attribution import attribute_history


def test_history_is_attributed_to_one_nearest_click_not_every_matching_bvid() -> None:
    observed_at = 1_700_000_000_000
    history = [
        {
            "source_id": "history-1",
            "bvid": "BV1DUPLICATE",
            "cid": 9,
            "viewed_at": observed_at,
            "progress": 120,
            "duration": 300,
        }
    ]
    clicks = [
        {
            "impression_id": "imp-old",
            "bvid": "BV1DUPLICATE",
            "cid": 9,
            "clicked_at": observed_at - 120_000,
        },
        {
            "impression_id": "imp-nearest",
            "bvid": "BV1DUPLICATE",
            "cid": 9,
            "clicked_at": observed_at - 10_000,
        },
    ]

    result = attribute_history(history, clicks)

    assert len(result) == 1
    assert result[0].impression_id == "imp-nearest"
    assert result[0].ambiguous is False
    assert result[0].reason == "nearest_recent_click"


def test_close_duplicate_clicks_remain_unattributed_when_ambiguous() -> None:
    observed_at = 1_700_000_000_000
    history = [{"bvid": "BV1AMBIG", "cid": 11, "viewed_at": observed_at}]
    clicks = [
        {
            "impression_id": "imp-a",
            "bvid": "BV1AMBIG",
            "cid": 11,
            "clicked_at": observed_at - 10_000,
        },
        {
            "impression_id": "imp-b",
            "bvid": "BV1AMBIG",
            "cid": 11,
            "clicked_at": observed_at - 30_000,
        },
    ]

    attributed = attribute_history(history, clicks)[0]

    assert attributed.impression_id is None
    assert attributed.ambiguous is True
    assert attributed.confidence == 0.25
    assert attributed.reason == "multiple_recent_clicks"


def test_repeated_clicks_on_same_impression_are_one_attribution_candidate() -> None:
    observed_at = 1_700_000_000_000
    history = [{"bvid": "BV1SAMEIMP", "cid": 12, "viewed_at": observed_at}]
    clicks = [
        {
            "impression_id": "imp-same",
            "bvid": "BV1SAMEIMP",
            "cid": 12,
            "clicked_at": observed_at - 30_000,
        },
        {
            "impression_id": "imp-same",
            "bvid": "BV1SAMEIMP",
            "cid": 12,
            "clicked_at": observed_at - 10_000,
        },
    ]

    attributed = attribute_history(history, clicks)[0]

    assert attributed.impression_id == "imp-same"
    assert attributed.ambiguous is False
    assert attributed.reason == "nearest_recent_click"


def test_cid_mismatch_and_future_click_do_not_match() -> None:
    observed_at = 1_700_000_000_000
    history = [{"bvid": "BV1CID", "cid": 1, "viewed_at": observed_at}]
    clicks = [
        {
            "impression_id": "imp-wrong-cid",
            "bvid": "BV1CID",
            "cid": 2,
            "clicked_at": observed_at - 1_000,
        },
        {
            "impression_id": "imp-future",
            "bvid": "BV1CID",
            "cid": 1,
            "clicked_at": observed_at + 1_000,
        },
    ]

    attributed = attribute_history(history, clicks)[0]

    assert attributed.impression_id is None
    assert attributed.ambiguous is False
    assert attributed.reason == "no_recent_click"
