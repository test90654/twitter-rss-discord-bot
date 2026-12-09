import os
import io
import re
import subprocess
import json
import unicodedata
import requests
from pathlib import Path
from urllib.parse import urlparse, parse_qs, urlencode, urlunparse
import time
from datetime import datetime, date, timedelta, timezone

from PIL import Image
from pydantic import BaseModel
from google import genai
from google.genai import types

# 監視するアカウント・店舗名・必須ハッシュタグ（環境変数で切り替えて複数アカウントに使う）
TARGET_USER = os.environ.get("TARGET_USER", "mulanakiba_chuo")
STORE_NAME = os.environ.get("STORE_NAME", "ムラ中")
REQUIRED_HASHTAG = os.environ.get("REQUIRED_HASHTAG", "#ムラ中買取")

# 買取表ではないお知らせ系ポスト（受付中断・受付終了・定休日・目標数達成など）は
# ハッシュタグが付いていても通知・OCRしない。本文にどれか1つでも含まれていればスキップする
EXCLUDE_KEYWORDS = [
    "お知らせ",      # 【買取新規受付中断のお知らせ】【本日の買取新規受付終了のお知らせ】定休日のお知らせ など
    "受付中断",
    "受付終了",
    "目標数達成",    # 💫買取目標数達成💫
    "規定数",
]

BASE_DIR = Path(__file__).resolve().parent.parent
QUEUE_DIR = BASE_DIR / "data" / "mulan_queue"
QUEUE_DIR.mkdir(parents=True, exist_ok=True)

STATE_FILE = BASE_DIR.parent / f"last_tweet_id_{TARGET_USER}.txt"
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")

# 使うモデル（上から順に試し、モデル自体が存在しない(404)ときだけ次へ）
# 環境変数 GEMINI_MODEL を設定すればそれを最優先で使う
# ※混雑(503/429)では下位モデルに落とさない。gemini-2.5-flash は小さい漢字を大きく読み違えるため、
#   混雑時は解析を見送り、次回の実行で上位モデルで再解析する。
#   gemini-2.5-pro は新規ユーザー向け提供終了(404)のため候補から外した。
MODEL_CANDIDATES = [m for m in [
    os.environ.get("GEMINI_MODEL", "").strip(),
    "gemini-3.8-flash",
    "gemini-2.5-flash",
] if m]

# 縦長画像を分割するときの設定
STRIP_ASPECT = 1.2      # 1枚の切り出しの高さ = 幅 × この値（上限）
STRIP_MAX_RATIO = 0.45  # 1枚の切り出しの高さ = 画像の高さ × この値（上限）。縦長でない表でも3分割程度にする
STRIP_OVERLAP = 0.2     # 切り出し同士の重なり（行が境目で切れて落ちるのを防ぐ）
SPLIT_THRESHOLD = 1.0   # 高さが 幅×この値 を超えたら（縦向きなら）分割する
MIN_STRIP_WIDTH = 1600  # 切り出しの幅がこれ未満なら拡大して渡す（小さい文字の読み違い対策）


# ============================================================
# 状態管理・ツイート取得（元のまま）
# ============================================================
def load_last_tweet_id():
    if STATE_FILE.exists():
        try:
            return STATE_FILE.read_text(encoding="utf-8").strip()
        except Exception:
            pass
    return None

def save_last_tweet_id(tweet_id):
    try:
        STATE_FILE.write_text(str(tweet_id), encoding="utf-8")
    except Exception as e:
        print(f"Failed to save state: {e}")

def fetch_tweets():
    print(f"Fetching tweets for @{TARGET_USER} (Hashtag Filter Test)...")
    env = os.environ.copy()
    result = subprocess.run(
        ["python", "-m", "twitter_cli.cli", "user-posts", TARGET_USER, "--max", "20", "--json"],
        capture_output=True, text=True, encoding="utf-8", errors="ignore", env=env
    )
    if result.returncode != 0:
        print(f"Error: {result.stderr}")
        return []

    raw_output = result.stdout.strip()
    if not raw_output:
        return []

    try:
        data = json.loads(raw_output)
        tweets = data.get("tweets", data.get("data", data if isinstance(data, list) else [data]))
        return tweets if isinstance(tweets, list) else []
    except json.JSONDecodeError as e:
        print(f"JSON Decode Error: {e}")
        return []


# ============================================================
# 投稿日時の取得と、更新日の補正
# ============================================================
JST = timezone(timedelta(hours=9))
DATE_TOLERANCE_DAYS = 45  # 投稿日からこれ以上離れた更新日は読み間違いとみなし、投稿日を使う

def get_post_datetime(tweet, tweet_id):
    """
    ポストの投稿日時（日本時間）を取得する。
    created_at があればそれを使い、無ければツイートIDから計算する（IDに投稿時刻が埋め込まれている）。
    """
    created = tweet.get("created_at") or tweet.get("createdAt") or ""
    if created:
        for fmt in ("%a %b %d %H:%M:%S %z %Y", "%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S%z"):
            try:
                return datetime.strptime(created.replace("Z", "+00:00"), fmt).astimezone(JST)
            except ValueError:
                pass
        try:
            return datetime.fromisoformat(created.replace("Z", "+00:00")).astimezone(JST)
        except ValueError:
            pass
    try:
        ms = (int(tweet_id) >> 22) + 1288834974657
        return datetime.fromtimestamp(ms / 1000, tz=JST)
    except (ValueError, TypeError):
        return datetime.now(JST)

def normalize_update_date(raw, post_dt):
    """
    OCRで読んだ更新日を、ポストの年に紐付けた正しい日付（YYYY/MM/DD）にする。
    - 画像の日付は「10/3」「10月3日」など年なしが多く、Geminiが年をでっち上げるため、年は無視して月日だけ使う
    - 年は投稿日に一番近くなるものを選ぶ（12/31の表を1/2に投稿、のような年またぎにも対応）
    - 月日が読めない・ありえない日付・投稿日から大きく離れている場合は投稿日を使う
    """
    post_date = post_dt.date()
    s = unicodedata.normalize("NFKC", str(raw or ""))
    nums = re.findall(r"\d+", s)

    month = day = None
    # 年(4桁 or 2桁)を含む書き方 → 後ろの2つを月日として使う
    if len(nums) >= 3:
        month, day = int(nums[-2]), int(nums[-1])
    elif len(nums) == 2:
        month, day = int(nums[0]), int(nums[1])

    if month and day:
        candidates = []
        for y in (post_date.year - 1, post_date.year, post_date.year + 1):
            try:
                candidates.append(date(y, month, day))
            except ValueError:
                pass
        if candidates:
            best = min(candidates, key=lambda d: abs((d - post_date).days))
            if abs((best - post_date).days) <= DATE_TOLERANCE_DAYS:
                return best.strftime("%Y/%m/%d")
            print(f"  ⚠️ 更新日「{raw}」が投稿日 {post_date} から離れすぎているため投稿日を使用")
    elif s.strip():
        print(f"  ⚠️ 更新日「{raw}」を日付として読めないため投稿日を使用")

    return post_date.strftime("%Y/%m/%d")


# ============================================================
# 画像の取得（原寸で取る）
# ============================================================
def to_original_size_url(url):
    """
    X(Twitter)の画像URLはそのままだと縮小版が返ることがある。
    name=orig を付けて原寸画像を取得する（小さい文字の読み落とし対策）。
    """
    if not url or "pbs.twimg.com/media" not in url:
        return url
    p = urlparse(url)
    q = parse_qs(p.query)
    path = p.path
    # 例: /media/XXXX.jpg → /media/XXXX + format=jpg
    m = re.match(r"^(.*?/media/[^./]+)\.(jpg|jpeg|png|webp)$", path)
    if m:
        path = m.group(1)
        q["format"] = [m.group(2)]
    q["name"] = ["orig"]
    return urlunparse(p._replace(path=path, query=urlencode({k: v[0] for k, v in q.items()})))

def download_image(url, save_path):
    for target in [to_original_size_url(url), url]:  # 原寸が取れなければ元のURLで再挑戦
        try:
            res = requests.get(target, timeout=20)
            if res.status_code == 200 and res.content:
                with open(save_path, "wb") as f:
                    f.write(res.content)
                return res.content
        except Exception as e:
            print(f"Failed to download image {target}: {e}")
    return None


# ============================================================
# Gemini OCR
# ============================================================
class OcrItem(BaseModel):
    category: str       # 見出し（赤文字などのシリーズ名・カテゴリー名）。無ければ空
    name: str           # 商品名（キャラ名・バージョン・状態なども含める）
    price: str          # 買取価格（数字のみ。数字でない表記はそのまま）
    update_date: str    # 更新日（行ごとに無ければ空）
    model_number: str   # 型番・JAN（無ければ空）

class OcrResult(BaseModel):
    update_date: str    # 画像全体の更新日（無ければ空）
    items: list[OcrItem]


BASE_RULES = """
あなたは買取表の画像から商品データを1行も漏らさず書き起こすデータ入力担当です。

【最重要】
- 表に載っている商品は「すべて」出力すること。要約・省略・「他○件」などのまとめは絶対にしない。
- 似た商品・同じシリーズの商品が続いても、1行ずつ別々に出力する。
- 型番が同じでも、キャラクター違い・バージョン違い・状態違い（新品/開封品など）は別の行にする。
- 読み取りにくい文字も推測して埋め、行自体は必ず出力する（価格や型番が読めなければその欄だけ空にする）。
- 表が複数列（左右2段など）に分かれている場合は、左の列を上から下まで読み、次に右の列を読む。

【各欄のルール】
- category: その商品が属する見出し（赤文字・色付き帯・太字などのシリーズ名/カテゴリー名）。直前の見出しを引き継ぐ。無ければ空文字。
- name: 商品名。category と同じ文字は繰り返さなくてよい。
- price: 買取価格。「¥」「円」「,」は除き数字だけ（例: 12000）。「要相談」など数字でない場合はその文字列のまま。
- update_date: 画像内に書かれた更新日を、書かれている月日のまま（例: 10/3）。年が書かれていなければ年は付けない。行ごとに無ければ空文字（全体の更新日は update_date に別途入れる）。
- model_number: 型番やJANコード。無ければ空文字。

【除外するもの】
注意事項、営業時間、住所、宣伝文句、更新アナウンス、ロゴなど商品ではない文言。
"""


def _detect_mime(img_bytes):
    try:
        fmt = (Image.open(io.BytesIO(img_bytes)).format or "JPEG").lower()
        return {"jpeg": "image/jpeg", "jpg": "image/jpeg", "png": "image/png", "webp": "image/webp"}.get(fmt, "image/jpeg")
    except Exception:
        return "image/jpeg"

def _img_part(img_bytes):
    return types.Part.from_bytes(data=img_bytes, mime_type=_detect_mime(img_bytes))

def _make_config():
    kwargs = dict(
        response_mime_type="application/json",
        response_schema=OcrResult,
        max_output_tokens=32768,
    )
    # 画像を高解像度で読ませる（対応していないSDKバージョンなら付けない）
    try:
        return types.GenerateContentConfig(media_resolution=types.MediaResolution.MEDIA_RESOLUTION_HIGH, **kwargs)
    except Exception:
        return types.GenerateContentConfig(**kwargs)


class ModelUnavailable(Exception):
    pass

_working_model = None  # 一度使えたモデルを覚えておく

def _call_gemini(client, contents):
    """モデル候補を順に試し、混雑・レート制限は待って再試行する"""
    global _working_model
    models = [_working_model] if _working_model else MODEL_CANDIDATES
    last_err = None
    for model in models:
        for attempt in range(5):
            try:
                resp = client.models.generate_content(model=model, contents=contents, config=_make_config())
                _working_model = model
                return resp
            except Exception as e:
                msg = str(e)
                last_err = e
                if any(s in msg for s in ["404", "NOT_FOUND", "not found", "is not supported"]):
                    print(f"  ⚠️ モデル {model} は使えないため次の候補へ: {msg[:120]}")
                    break
                if any(s in msg for s in ["429", "500", "502", "503", "504", "UNAVAILABLE", "RESOURCE_EXHAUSTED", "DEADLINE", "timed out", "overloaded",
                                          "disconnected", "Connection", "connection", "reset", "EOF", "Timeout"]):
                    wait = 5 * (2 ** attempt)
                    print(f"  ⚠️ Gemini混雑/制限中。{wait}秒後に再試行 ({attempt+1}/5)")
                    time.sleep(wait)
                    continue
                raise
        else:
            # 混雑が続いた場合は下位モデルに落とさず、今回は見送る（次回の実行で再解析）
            raise ModelUnavailable(f"{model} が混雑のため今回は解析を見送ります: {str(last_err)[:120]}")
    raise ModelUnavailable(f"どのモデルでも解析できませんでした: {last_err}")

def _parse_response(resp):
    """構造化出力をパース（parsed が無いときは text を JSON として読む）"""
    try:
        cands = getattr(resp, "candidates", None) or []
        if cands and str(getattr(cands[0], "finish_reason", "")).endswith("MAX_TOKENS"):
            print("  ⚠️ 出力が上限で途中終了しました（この部分は取りこぼしの可能性あり）")
    except Exception:
        pass

    result = getattr(resp, "parsed", None)
    if isinstance(result, OcrResult):
        return result
    text = (getattr(resp, "text", "") or "").strip()
    text = re.sub(r"^```(?:json)?|```$", "", text).strip()
    try:
        return OcrResult.model_validate(json.loads(text))
    except Exception as e:
        print(f"  ⚠️ OCR結果のJSON解析に失敗: {e}")
        return OcrResult(update_date="", items=[])


def split_into_strips(img_bytes):
    """
    縦長の買取表を、重なりを持たせた横長の帯に分割する。
    1枚の画像に商品が大量にあると、モデルが途中を読み飛ばしやすく、
    小さい文字（グリッド型の表の商品名など）も読み違えやすいため。
    幅が小さい画像は帯ごとに拡大してから渡す。
    """
    img = Image.open(io.BytesIO(img_bytes)).convert("RGB")
    w, h = img.size
    if h <= w * SPLIT_THRESHOLD:
        return []
    strip_h = min(int(w * STRIP_ASPECT), int(h * STRIP_MAX_RATIO))
    scale = MIN_STRIP_WIDTH / w if w < MIN_STRIP_WIDTH else 1.0
    step = int(strip_h * (1 - STRIP_OVERLAP))
    strips = []
    top = 0
    while True:
        bottom = min(top + strip_h, h)
        buf = io.BytesIO()
        part = img.crop((0, top, w, bottom))
        if scale > 1.0:
            part = part.resize((int(w * scale), int((bottom - top) * scale)), Image.LANCZOS)
        part.save(buf, format="JPEG", quality=95)
        strips.append(buf.getvalue())
        if bottom >= h:
            break
        top += step
    return strips


def _norm(s):
    s = unicodedata.normalize("NFKC", str(s or ""))
    return re.sub(r"\s+", "", s).lower()

def _dedupe_key(it):
    return (_norm(it.category), _norm(it.name), _norm(it.price), _norm(it.model_number))

def _merge(base, extra):
    """重複（分割の重なり部分など）を除いて追加する"""
    seen = {_dedupe_key(it) for it in base}
    added = 0
    for it in extra:
        k = _dedupe_key(it)
        if k not in seen and it.name.strip():
            base.append(it)
            seen.add(k)
            added += 1
    return added


def analyze_image_with_gemini(image_bytes, post_dt=None):
    """
    買取表画像から商品リストを抽出する。
      1. 縦長なら帯に分割し、帯ごとに抽出（全体画像も一緒に渡して見出しや更新日を判断させる）
      2. 最後に全体画像と抽出結果を見比べさせ、漏れている商品だけを追加で抽出
    戻り値: (items: list[dict], 使ったモデル名)。解析に失敗したときは (None, None)
    """
    if not GEMINI_API_KEY:
        print("❌ GEMINI_API_KEY が設定されていません。")
        return None, None

    # 応答が返らないまま待ち続けないよう、1リクエスト5分で打ち切る（打ち切りは再試行の対象）
    client = genai.Client(api_key=GEMINI_API_KEY, http_options=types.HttpOptions(timeout=300_000))
    full_part = _img_part(image_bytes)
    items: list[OcrItem] = []
    overall_date = ""

    try:
        strips = split_into_strips(image_bytes)
        if not strips:
            print("  - 全体を一括で解析")
            res = _parse_response(_call_gemini(client, [full_part, BASE_RULES + "\n上の買取表画像から商品をすべて抽出してください。"]))
            overall_date = res.update_date
            _merge(items, res.items)
        else:
            print(f"  - 縦長のため {len(strips)} 分割して解析")
            for i, strip in enumerate(strips, 1):
                prompt = BASE_RULES + f"""
1枚目は買取表の全体画像、2枚目はその一部を切り出した画像（{i}/{len(strips)}枚目、上から順）です。
【2枚目に写っている商品行だけ】をすべて抽出してください。
- 見出し（category）が2枚目の範囲より上にある場合は、1枚目の全体画像から判断して付けること。
- 更新日も1枚目の全体画像から読み取ること。
- 2枚目の上端・下端で文字が半分切れている行は、1枚目の全体画像で確認して出力してよい（重複は後で除くので漏らさないことを優先）。
"""
                res = _parse_response(_call_gemini(client, [full_part, _img_part(strip), prompt]))
                overall_date = overall_date or res.update_date
                added = _merge(items, res.items)
                print(f"    分割 {i}/{len(strips)}: {len(res.items)} 件読み取り（新規 {added} 件）")
    except Exception as e:
        # 本体の抽出に失敗したら結果を使わない（呼び出し側で次回に再解析させる）
        print(f"❌ Gemini解析エラー: {e}")
        return None, None

    try:
        # --- 漏れチェック（見直しパス） ---
        listed = "\n".join(f"- [{it.category}] {it.name} / {it.price} / {it.model_number}" for it in items)
        check_prompt = BASE_RULES + f"""
以下は、上の買取表画像からすでに抽出済みの商品リストです（{len(items)}件）。
画像の上から下まで1行ずつ見比べ、【このリストに載っていない商品だけ】を抽出してください。
すべて載っている場合は items を空配列にしてください。リストにある商品を再度出力しないこと。

{listed}
"""
        res = _parse_response(_call_gemini(client, [full_part, check_prompt]))
        added = _merge(items, res.items)
        print(f"  - 見直しパス: 漏れ {added} 件を追加")
    except Exception as e:
        print(f"  ⚠️ 見直しパスに失敗（抽出済みの {len(items)} 件はそのまま使う）: {e}")

    # ダッシュボード用の形式に変換（シリーズ名・カテゴリー名を商品名の先頭に付ける）
    # 更新日はポストの投稿日をもとに年を決めて YYYY/MM/DD にそろえる
    post_dt = post_dt or datetime.now(JST)
    date_cache = {}
    out = []
    for it in items:
        raw_date = (it.update_date or overall_date).strip()
        if raw_date not in date_cache:
            date_cache[raw_date] = normalize_update_date(raw_date, post_dt)
        cat, name = it.category.strip(), it.name.strip()
        full_name = name if (not cat or name.startswith(cat)) else f"{cat} {name}"
        out.append({
            "name": full_name,
            "price": it.price.replace("¥", "").replace("円", "").replace(",", "").strip(),
            "update_date": date_cache[raw_date],
            "model_number": it.model_number.strip(),
        })
    return out, _working_model


# ============================================================
# Discord通知・メイン処理
# ============================================================
DISCORD_MAX_LEN = 1900  # Discordの上限2000文字に余裕を持たせる

def _format_price(price):
    return f"¥{int(price):,}" if price.isdigit() else (price or "価格不明")

def _build_item_messages(items):
    """商品リストを「商品名 … 価格」の行にし、Discordの文字数上限で分割する"""
    lines = [f"・{it['name']} … **{_format_price(it['price'])}**" for it in items]
    chunks, cur = [], ""
    for line in lines:
        if len(line) > DISCORD_MAX_LEN:
            line = line[:DISCORD_MAX_LEN - 1] + "…"
        if cur and len(cur) + 1 + len(line) > DISCORD_MAX_LEN:
            chunks.append(cur)
            cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    if cur:
        chunks.append(cur)
    return chunks

def _post_discord(webhook_url, content):
    for attempt in range(3):
        response = requests.post(webhook_url, json={"content": content, "allowed_mentions": {"parse": []}})
        if response.status_code == 429:  # レート制限は指定秒数待って再送
            time.sleep(float(response.json().get("retry_after", 1)))
            continue
        return response.status_code in (200, 204)
    return False

def send_to_discord(webhook_url, tweet_text, tweet_url, items):
    header = f"🚨 **【{STORE_NAME}（@{TARGET_USER}） 買取情報・OCR解析完了】** 🚨\n\n📌 **抽出された商品数:** `{len(items)}件`\n\n{tweet_text}\n\n👉 元ツイート: <{tweet_url}>"
    ok = _post_discord(webhook_url, header[:2000])
    chunks = _build_item_messages(items)
    for i, chunk in enumerate(chunks, 1):
        title = f"📋 **抽出商品一覧** ({i}/{len(chunks)})\n" if len(chunks) > 1 else "📋 **抽出商品一覧**\n"
        ok = _post_discord(webhook_url, title + chunk) and ok
    if ok:
        print("Successfully sent to Discord with OCR info!")
    else:
        print("⚠️ Discordへの送信に一部失敗しました")

def main():
    webhook_url = os.environ.get("DISCORD_WEBHOOK_URL")
    tweets = fetch_tweets()
    if not tweets:
        print("No tweets fetched.")
        return

    last_sent_id = load_last_tweet_id()
    newest_fetched_id = None
    had_ocr_failure = False  # 1枚でもOCRを見送ったら、処理済みIDを進めない（次回そのポストまで遡って再解析する）
    count = 0
    valid_tweets_to_send = []

    for i, tweet in enumerate(tweets):
        if not isinstance(tweet, dict):
            continue

        tweet_id = str(tweet.get("id", tweet.get("id_str", "")))
        text = tweet.get("text", tweet.get("full_text", ""))

        if not tweet_id:
            continue

        if i == 0:
            newest_fetched_id = tweet_id

        # 前回の処理済みIDに到達したら終了
        if tweet_id == last_sent_id:
            print(f"Reached last processed tweet ID: {tweet_id}")
            break

        # 【重要】「#ムラ中買取」が含まれていない場合はスキップする
        if REQUIRED_HASHTAG not in text:
            print(f"Skipping tweet {tweet_id} (No hashtag)")
            continue

        # お知らせ系のポストは買取表ではないのでスキップする
        excluded = next((k for k in EXCLUDE_KEYWORDS if k in text), None)
        if excluded:
            print(f"Skipping tweet {tweet_id} (お知らせ系: 「{excluded}」を含む)")
            continue

        post_dt = get_post_datetime(tweet, tweet_id)
        print(f"Target tweet found! ID: {tweet_id}（投稿日時: {post_dt:%Y/%m/%d %H:%M}）")

        # メディア（画像）のURLを抽出
        image_urls = []
        entities = tweet.get("entities", {})
        media_list = entities.get("media", [])
        for m in media_list:
            if m.get("type") == "photo":
                image_urls.append(m.get("media_url_https") or m.get("media_url"))

        if not image_urls and "media" in tweet:
            for m in tweet.get("media", []):
                if isinstance(m, dict):
                    image_urls.append(m.get("url") or m.get("media_url") or m.get("media_url_https"))

        if not image_urls:
            print(f"-> Tweet {tweet_id} has hashtag, but no images attached.")
            continue

        tweet_items = []
        has_new_media = False

        # 画像のダウンロードとメタデータ保存 ＆ OCR処理
        for idx, img_url in enumerate(image_urls):
            if not img_url:
                continue
            file_extension = img_url.split("?")[0].split(".")[-1]
            if file_extension not in ["jpg", "jpeg", "png"]:
                file_extension = "jpg"

            img_filename = f"{tweet_id}_{idx+1}.{file_extension}"
            img_path = QUEUE_DIR / img_filename
            meta_path = QUEUE_DIR / f"{tweet_id}_{idx+1}.json"

            if img_path.exists():
                print(f"-> Image already exists: {img_filename}")
                continue

            print(f"Downloading image: {img_filename}")
            img_bytes = download_image(img_url, img_path)
            if img_bytes:
                print(f"🤖 GeminiでOCR解析を実行中 ({img_filename})...")
                parsed_items, used_model = analyze_image_with_gemini(img_bytes, post_dt)
                if parsed_items is None:
                    # 画像を残すと「処理済み」扱いになるため削除し、次回の実行で再解析する
                    img_path.unlink(missing_ok=True)
                    had_ocr_failure = True
                    print(f"-> OCRに失敗したため {img_filename} は次回の実行で再解析します")
                    continue
                print(f"✨ 抽出結果: {len(parsed_items)} 件（モデル: {used_model}）")

                tweet_items.extend(parsed_items)
                has_new_media = True

                tweet_url = f"https://x.com/{TARGET_USER}/status/{tweet_id}"
                meta_data = {
                    "tweet_id": f"{tweet_id}_{idx+1}",
                    "original_tweet_id": tweet_id,
                    "store": STORE_NAME,
                    "text": text,
                    "image_file": img_filename,
                    "tweet_url": tweet_url,
                    "posted_at": post_dt.strftime("%Y/%m/%d %H:%M"),
                    # OCRした日時。自動登録はこれを基準に新しいデータかを判断する
                    # （Geminiの上限で解析が数日遅れたポストも、解析した直後に自動照合されるように）
                    "ocr_at": datetime.now(JST).strftime("%Y/%m/%d %H:%M"),
                    "ocr_model": used_model,
                    "parsed_items": parsed_items
                }
                with open(meta_path, "w", encoding="utf-8") as f:
                    json.dump(meta_data, f, ensure_ascii=False, indent=2)
                count += 1

        if has_new_media:
            valid_tweets_to_send.append({
                "text": text,
                "url": f"https://x.com/{TARGET_USER}/status/{tweet_id}",
                "items": tweet_items
            })

    # Discord通知と状態保存
    if valid_tweets_to_send:
        valid_tweets_to_send.reverse()
        for vt in valid_tweets_to_send:
            if webhook_url:
                send_to_discord(webhook_url, vt["text"], vt["url"], vt["items"])
        if newest_fetched_id and not had_ocr_failure:
            save_last_tweet_id(newest_fetched_id)

    print(f"Successfully collected {count} new valid買取 images/metadata with OCR.")

if __name__ == "__main__":
    main()
