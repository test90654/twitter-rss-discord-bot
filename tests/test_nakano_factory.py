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


# 12/4・12/6 の「予約不要」の日の形式（【本日の商品】がなく、【買取点数】の下に商品が並ぶ）
POST_J = """※買取予約不要（指定数集まりましたら終了）

12/6...ゴゴゴゴ‥。

【本日の買取（J)】

【買取受付条件】
予約不要。指定数集まりましたら終了となります。

【買取点数】
20点

✨12/4 初音ミク luminasta 初音ミク×シナモロール
1,000円

✨11/27 ブルーアーカイブ　XStellar ヒカリ＆ノゾミ
各1,000円

✨進撃の巨人 grandista エレン
2,000円

【一番くじ、スケール、その他の買取受付時間】
13:00～18:30まで（閉店19:30）

【注意事項】
お1人様20点（1グループ20点）まで。
"""

# 12/7 の「予約制」の日の形式（【本日の買取（I)】の後に【本日の商品】がある）
POST_I = """【本日の買取（I)】

【買取点数】
20点

【予約】
予約はこちら↓

【本日の商品】

✨ガチアクタ vibration リヨウ
4,500円

✨BLEACH grandista 黒崎
2,500円

【買取受付時間】
13:00～18:30
"""


def test_parse_items_without_honjitsu_no_shohin_heading():
    items, _ = nf.parse_items(POST_J)
    assert items == {
        "初音ミク luminasta 初音ミク×シナモロール": 1000,
        "ブルーアーカイブ XStellar ヒカリ": 1000,
        "ブルーアーカイブ XStellar ノゾミ": 1000,
        "進撃の巨人 grandista エレン": 2000,
    }


def test_parse_items_prefers_honjitsu_no_shohin():
    items, _ = nf.parse_items(POST_I)
    assert items == {"ガチアクタ vibration リヨウ": 4500, "BLEACH grandista 黒崎": 2500}


def test_find_buyback_posts_accepts_j_format_and_ignores_kuji():
    kuji = "12/8..ゴゴゴゴ‥。\n一番くじ\nA賞 ゴジラ\n11,000円\n"
    tweets = [
        tweet("6", "Sat Dec 06 01:34:00 +0000 2026", POST_J),
        tweet("8", "Mon Dec 08 01:08:00 +0000 2026", kuji),
    ]
    assert sorted(nf.find_buyback_posts(tweets, date(2026, 12, 9))) == ["2026-12-06"]
