import os
import subprocess
import json
import unicodedata
import requests

TARGET_USER = "bookoffnishigu1"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(BASE_DIR, "..", "last_tweet_id_bookoffnishigu1.txt")

# 通知するのは「買取」を含み、かつプライズ／フィギュアに関するポストだけ
REQUIRED_KEYWORDS = ["買取"]
INCLUDE_KEYWORDS = [
    "プライズ",
    "フィギュア",
]

# 上の条件に合っていても送らないポスト
EXCLUDE_KEYWORDS = [
    # お知らせ類
    "営業時間",
    "査定受付",
    "精算時間",
    "おはようございます",
    "定休日",
    "店頭買取業務休止",
    "買取価格等に関するお問い合わせ",
    # アクスタ
    "アクスタ",
    "アクリルスタンド",
    # ガンプラ
    "ガンプラ",
    "プラモ",  # プラモデルも含む
    "hguc",
    "mgex",
    "1/144",
    "1/100",
    # トミカ
    "トミカ",
    "tomica",
]

def load_last_tweet_id():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return f.read().strip()
        except Exception:
            pass
    return None

def save_last_tweet_id(tweet_id):
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            f.write(str(tweet_id))
    except Exception as e:
        print(f"Failed to save state: {e}")

def fetch_tweets():
    print(f"Fetching tweets for @{TARGET_USER}...")
    env = os.environ.copy()
    result = subprocess.run(
        ["python", "-m", "twitter_cli.cli", "user-posts", TARGET_USER, "--max", "20", "--json"],
        capture_output=True, text=True, encoding="utf-8", errors="ignore", env=env
    )
    if result.returncode != 0:
        return []
    raw_output = result.stdout.strip()
    if not raw_output:
        return []
    try:
        return json.loads(raw_output)
    except json.JSONDecodeError:
        return []

def _normalize(text: str) -> str:
    # 全角英数（ＨＧＵＣ、１／１４４など）や大文字小文字の違いを吸収する
    return unicodedata.normalize("NFKC", text).lower()

def _contains_any(text: str, keywords) -> bool:
    normalized = _normalize(text)
    return any(_normalize(k) in normalized for k in keywords)

def should_notify(text: str) -> bool:
    return (
        _contains_any(text, REQUIRED_KEYWORDS)
        and _contains_any(text, INCLUDE_KEYWORDS)
        and not _contains_any(text, EXCLUDE_KEYWORDS)
    )

def send_to_discord(webhook_url, tweet_text, tweet_url):
    payload = {
        "content": f"🚨 **【@{TARGET_USER} 買取情報】** 🚨\n\n{tweet_text}\n\n👉 元ツイート: <{tweet_url}>"
    }
    response = requests.post(webhook_url, json=payload)
    if response.status_code == 204:
        print("Successfully sent to Discord!")

def _is_not_newer(tweet_id: str, last_sent_id: str) -> bool:
    try:
        return int(tweet_id) <= int(last_sent_id)
    except ValueError:
        return tweet_id == last_sent_id

def main():
    webhook_url = os.environ.get("DISCORD_WEBHOOK_URL")
    if not webhook_url:
        return
    tweets = fetch_tweets()
    if not tweets:
        return
    if isinstance(tweets, dict):
        tweets = tweets.get("tweets", tweets.get("data", [tweets]))
    if not isinstance(tweets, list):
        return
    last_sent_id = load_last_tweet_id()
    valid_tweets_to_send = []
    newest_fetched_id = None
    for i, tweet in enumerate(tweets):
        if isinstance(tweet, dict):
            text = tweet.get("text", tweet.get("full_text", ""))
            tweet_id = str(tweet.get("id", tweet.get("id_str", "")))
        else:
            continue
        if not tweet_id or not text:
            continue
        if i == 0:
            newest_fetched_id = tweet_id
        if last_sent_id and _is_not_newer(tweet_id, last_sent_id):
            break
        if not should_notify(text):
            continue
        tweet_url = f"https://x.com/{TARGET_USER}/status/{tweet_id}"
        valid_tweets_to_send.append({"id": tweet_id, "text": text, "url": tweet_url})
    valid_tweets_to_send.reverse()
    for vt in valid_tweets_to_send:
        send_to_discord(webhook_url, vt["text"], vt["url"])
    # 送るものが無かった回も既読位置を進める（古いポストの再送を防ぐ）
    if newest_fetched_id and newest_fetched_id != last_sent_id:
        save_last_tweet_id(newest_fetched_id)

if __name__ == "__main__":
    main()
