import os
import sys
from datetime import date

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import nakano_factory as nf  # noqa: E402


def tweet(tid, created, text):
    return {"id": tid, "createdAt": created, "text": text}


POST = "【本日の商品】\n✨テスト フィギュア\n1,000円\n"


def test_find_buyback_posts_uses_post_date_not_run_date():
    tweets = [
        # 12/8 11:00 JST の投稿を、翌朝 12/9 07:50 に実行しても拾う
        tweet("1", "Mon Dec 08 02:00:00 +0000 2026", POST),
        tweet("2", "Sun Dec 07 02:00:00 +0000 2026", POST),
        tweet("3", "Sun Dec 07 05:00:00 +0000 2026", POST),  # 同じ日の新しいほう
        tweet("4", "Mon Dec 08 03:00:00 +0000 2026", "ほかのお知らせ"),
        tweet("5", "Mon Nov 01 02:00:00 +0000 2026", POST),  # 古すぎる
    ]
    posts = nf.find_buyback_posts(tweets, date(2026, 12, 9))
    assert sorted(posts) == ["2026-12-07", "2026-12-08"]
    assert posts["2026-12-07"]["id"] == "3"


def test_dates_to_record_backfills_after_last_recorded():
    headers = ["ID", "商品名", "2026-12-03", "2026/12/7"]
    posts = {"2026-12-05": {}, "2026-12-07": {}, "2026-12-08": {}, "2026-12-09": {}}
    assert nf.dates_to_record(posts, headers) == ["2026-12-08", "2026-12-09"]


def test_dates_to_record_nothing_new():
    assert nf.dates_to_record({"2026-12-07": {}}, ["ID", "商品名", "2026-12-07"]) == []


def test_dates_to_record_first_time_only_latest():
    assert nf.dates_to_record({"2026-12-07": {}, "2026-12-08": {}}, ["ID", "商品名"]) == ["2026-12-08"]


def test_parse_items():
    items, _ = nf.parse_items(POST)
    assert items == {"テスト フィギュア": 1000}
