"""Reviewed existing-message scope for the shared article-layout migration.

This is delivery authorization, not article-specific formatting. Rendering is
shared for every source. Only the owner's supplied article's eight production
receipts may be proactively checked; all normal route/window/page-count/media
and PATCH failure guards remain in runner.run_news. No discovery/backfill.
"""
from __future__ import annotations

# The heading-fit revision uses heading_fit_checks, independent of the completed
# list_format_checks revision. Never reset old receipts or broaden discovery.
RECEIPTS = {
    ("genshin", "47807626"): (1797375606, (
        "1582532930243137609", "1582532935402135597", "1582532940284428289", "1582532945296761025",
        "1582532950287847646", "1582532955472142497", "1582532960383668306", "1582532965517230203",
    )),
}


def eligible(game_key, row, receipt):
    expected = RECEIPTS.get((game_key, row.get("id")))
    return bool(expected and receipt.get("status") == "posted" and not receipt.get("ambiguous")
                and row.get("ts") == receipt.get("ts") == expected[0]
                and receipt.get("messages") == list(expected[1]))
