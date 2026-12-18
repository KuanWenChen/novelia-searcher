"""個人化推薦：用閱讀紀錄、收藏與瀏覽器書籤建立口味畫像，再為快取中的小說評分。

資料來源分兩邊：
  * 使用者這一側 —— `/user/read-history` 與 `/user/favored-web/{id}`
    （對應網站的 /read-history 與 /favorite/web 兩頁），量很小，
    整份抓回來存在 user_profile_cache.json；再加上瀏覽器匯出的
    bookmark.html 裡指向 n.novelia.cc 的小說連結。
  * 候選這一側 —— 論壇推薦統計既有的三層快取（被提到次數、小說留言數、
    評價、更新時間），不額外發請求。
"""

import json
import math
import os
import re
import time
from collections import Counter, defaultdict

from api import NoveliaAPI, extract_novel_links, merged_keywords

USER_PROFILE_CACHE_FILE = "user_profile_cache.json"
BOOKMARK_FILE = "bookmark.html"

# 使用者資料的新鮮度門檻：超過這個秒數就重抓一次
PROFILE_TTL = 12 * 60 * 60

PAGE_SIZE = 30

# 收藏是最強的訊號：會放進收藏夾的通常是讀完而且很喜歡的，權重拉到最高
FAVORITE_WEIGHT = 4.0
# 閱讀紀錄按最後閱讀時間衰減，半衰期 90 天
HISTORY_HALF_LIFE_DAYS = 90
# 衰減到 0 會讓舊紀錄完全失聲，保留一個底線
HISTORY_BASE_WEIGHT = 0.3
# 書籤混了「準備要看」與「已看完」，不等於喜歡，份量只比讀過高一點；
# ADD_DATE 的跨度可以到好幾年，衰減的半衰期拉長到一年
BOOKMARK_WEIGHT = 1.5
BOOKMARK_HALF_LIFE_DAYS = 365
BOOKMARK_BASE_WEIGHT = 0.4

# 總分的三個面向
DEFAULT_WEIGHTS = {
    "taste": 0.55,       # 與口味畫像的相似度
    "popularity": 0.30,  # 被提到次數／留言數／評價
    "recency": 0.15,     # 最近有人討論、作品還在更新
}

# 人氣分數內部的配比；缺值的項目會被排除後重新分配比重
POPULARITY_WEIGHTS = {
    "mention": 0.45,   # 論壇被提到次數
    "comment": 0.25,   # 小說自身留言數
    "points": 0.30,    # 原站評價分數
}

MENTION_HALF_LIFE_DAYS = 120
UPDATE_HALF_LIFE_DAYS = 180


# ── 使用者資料 ──

def get_profile_path(cache_dir: str) -> str:
    return os.path.join(cache_dir, USER_PROFILE_CACHE_FILE)


def load_user_novels(cache_dir: str) -> dict:
    """載入使用者小說快取，回傳 {history, favorites, fetched_at}。"""
    path = get_profile_path(cache_dir)
    if not os.path.exists(path):
        return {"history": [], "favorites": [], "fetched_at": 0}
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_user_novels(cache_dir: str, data: dict):
    os.makedirs(cache_dir, exist_ok=True)
    with open(get_profile_path(cache_dir), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def is_profile_stale(data: dict, now: int | None = None) -> bool:
    now = now or int(time.time())
    if not data.get("history") and not data.get("favorites"):
        return True
    return now - data.get("fetched_at", 0) >= PROFILE_TTL


def _fetch_all_pages(fetch, label: str, on_progress=None,
                     max_pages: int = 100) -> list[dict]:
    """翻頁取回全部項目。

    這兩支端點回傳的是 pageNumber（總頁數）而不是總筆數，所以用
    「頁碼追上總頁數」或「這一頁沒東西」當結束條件。
    """
    items: list[dict] = []
    page = 0
    while page < max_pages:
        data = fetch(page)
        page_items = data.get("items") or []
        items.extend(page_items)
        total_pages = data.get("pageNumber", 0)
        if on_progress:
            on_progress(f"{label} {page + 1}/{max(total_pages, 1)} 頁")
        if not page_items or page + 1 >= total_pages:
            break
        page += 1
    return items


def fetch_user_novels(api: NoveliaAPI, on_progress=None) -> dict:
    """抓回完整的閱讀紀錄與所有收藏夾內容。

    on_progress(msg): 進度回報
    """
    history = _fetch_all_pages(
        lambda p: api.get_read_history(page=p, page_size=PAGE_SIZE),
        "閱讀紀錄", on_progress,
    )

    favorites: list[dict] = []
    folders = api.get_favored_list().get("favoredWeb") or []
    for folder in folders:
        folder_id = folder["id"]
        folder_items = _fetch_all_pages(
            lambda p, fid=folder_id: api.get_favored_web(
                fid, page=p, page_size=PAGE_SIZE),
            f"收藏夾「{folder.get('title', folder_id)}」", on_progress,
        )
        for item in folder_items:
            item["favoredId"] = folder_id
        favorites.extend(folder_items)

    return {
        "history": history,
        "favorites": favorites,
        "fetched_at": int(time.time()),
    }


# ── 瀏覽器書籤 ──

# Netscape 書籤格式：<DT><A HREF="..." ADD_DATE="...">標題</A>
_BOOKMARK_PATTERN = re.compile(
    r'<A\s+HREF="([^"]+)"([^>]*)>(.*?)</A>', re.IGNORECASE | re.DOTALL
)
_ADD_DATE_PATTERN = re.compile(r'ADD_DATE="(\d+)"', re.IGNORECASE)


def get_bookmark_path(base_dir: str | None = None) -> str:
    base_dir = base_dir or os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base_dir, BOOKMARK_FILE)


def parse_bookmarks(path: str | None = None) -> list[dict]:
    """從瀏覽器匯出的書籤 HTML 取出 n.novelia.cc 的小說。

    回傳 [{provider, novel_id, title, added_at}, ...]，同一部小說只留一筆
    （取最晚的 ADD_DATE）。檔案不存在時回傳空列表。

    只看 n.novelia.cc/novel/{provider}/{novelId} 這種連結，章節頁
    （後面還有章節 id）也算同一部小說；其他網站的書籤一律忽略。
    """
    from recommend import redirect_key

    path = path or get_bookmark_path()
    if not os.path.exists(path):
        return []

    with open(path, "r", encoding="utf-8", errors="replace") as f:
        html = f.read()

    found: dict[str, dict] = {}
    for href, attrs, title in _BOOKMARK_PATTERN.findall(html):
        links = extract_novel_links(href)
        if not links:
            continue
        match = _ADD_DATE_PATTERN.search(attrs)
        added_at = int(match.group(1)) if match else 0
        clean_title = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", title)).strip()
        for provider, novel_id in links:
            provider, novel_id = redirect_key(provider, novel_id)
            key = f"{provider}/{novel_id}"
            existing = found.get(key)
            if existing and existing["added_at"] >= added_at:
                continue
            found[key] = {
                "provider": provider,
                "novel_id": novel_id,
                "title": clean_title,
                "added_at": added_at,
            }
    return list(found.values())


# ── 口味畫像 ──

def novel_key(item: dict) -> str:
    """把 API 項目或快取項目都轉成 "provider/novel_id"。"""
    provider = item.get("providerId") or item.get("provider", "")
    novel_id = item.get("novelId") or item.get("novel_id", "")
    return f"{provider}/{novel_id}"


# seen 只留一種標示，收藏 > 書籤 > 讀過
_SEEN_PRIORITY = {"read": 0, "bookmark": 1, "favorite": 2}


def _decay(ts: int, now: int, half_life_days: float) -> float:
    """時間衰減，越久以前越接近 0。無時間戳記回傳 0。"""
    if not ts:
        return 0.0
    age_days = max(0.0, (now - ts) / 86400)
    return 0.5 ** (age_days / half_life_days)


def build_taste_profile(user_novels: dict, bookmarks: list[dict] | None = None,
                        novel_info: dict[str, dict] | None = None,
                        normalize=None, now: int | None = None) -> dict:
    """從閱讀紀錄、收藏與書籤算出標籤偏好。

    回傳 {"tag_weights": {標籤: 0~1},
          "seen": {key: "favorite"|"bookmark"|"read"},
          "history_count"／"favorite_count"／"bookmark_count": int,
          "unresolved_bookmarks": [key, ...]}。

    normalize(tag) 用來套用標籤歸類表（tag_map），省略則不歸類。
    書籤只有連結沒有標籤，要靠 novel_info（novel_info_cache 的內容）補；
    查不到標籤的書籤會列在 unresolved_bookmarks，呼叫端可以去補抓。
    """
    now = now or int(time.time())
    norm = normalize or (lambda t: t)
    novel_info = novel_info or {}

    raw: dict[str, float] = defaultdict(float)
    seen: dict[str, str] = {}
    unresolved: list[str] = []

    # (項目, 權重, 種類, 標籤來源)；種類的優先序見下面的 _SEEN_PRIORITY
    weighted_items: list[tuple[dict, float, str, list[str]]] = []
    for item in user_novels.get("favorites") or []:
        weighted_items.append(
            (item, FAVORITE_WEIGHT, "favorite", merged_keywords(item)))
    for item in user_novels.get("history") or []:
        decay = _decay(item.get("lastReadAt", 0), now, HISTORY_HALF_LIFE_DAYS)
        weight = HISTORY_BASE_WEIGHT + (1.0 - HISTORY_BASE_WEIGHT) * decay
        weighted_items.append((item, weight, "read", merged_keywords(item)))
    for item in bookmarks or []:
        decay = _decay(item.get("added_at", 0), now, BOOKMARK_HALF_LIFE_DAYS)
        weight = BOOKMARK_WEIGHT * (
            BOOKMARK_BASE_WEIGHT + (1.0 - BOOKMARK_BASE_WEIGHT) * decay)
        info = novel_info.get(novel_key(item))
        keywords = merged_keywords(info) if info else []
        if not keywords:
            unresolved.append(novel_key(item))
        weighted_items.append((item, weight, "bookmark", keywords))

    for item, weight, kind, keywords in weighted_items:
        key = novel_key(item)
        # 一部小說可能同時收藏、加書籤又讀過，取最強的訊號標示排除原因
        if _SEEN_PRIORITY[kind] > _SEEN_PRIORITY.get(seen.get(key), -1):
            seen[key] = kind
        for tag in {norm(t) for t in keywords}:
            raw[tag] += weight

    max_weight = max(raw.values(), default=0.0)
    tag_weights = ({t: w / max_weight for t, w in raw.items()}
                   if max_weight > 0 else {})

    return {
        "tag_weights": tag_weights,
        "seen": seen,
        "history_count": len(user_novels.get("history") or []),
        "favorite_count": len(user_novels.get("favorites") or []),
        "bookmark_count": len(bookmarks or []),
        "unresolved_bookmarks": unresolved,
    }


# ── 候選評分 ──

def _max_normalizer(values: list[float]):
    """回傳把數值壓到 0~1 的函式（除以最大值）。"""
    mx = max(values, default=0.0)
    if mx <= 0:
        return lambda v: 0.0
    return lambda v: v / mx


def score_candidates(candidates: list[dict], profile: dict, normalize=None,
                     weights: dict | None = None,
                     now: int | None = None) -> list[dict]:
    """為候選小說算出推薦分數，就地寫入並回傳同一個列表（已依分數排序）。

    candidates 用 prepare_recommend_data 的項目格式（provider、novel_id、
    keywords、total_count、novel_comment_count、points、has_rating、
    last_mentioned_at、last_updated_at）。每筆會加上：

      score          0~100 的總分
      taste_score    口味相似度 0~1
      pop_score      人氣 0~1
      recency_score  新鮮度 0~1
      match_tags     命中的標籤（貢獻高→低，最多 5 個）
    """
    now = now or int(time.time())
    norm = normalize or (lambda t: t)
    w = {**DEFAULT_WEIGHTS, **(weights or {})}

    if not candidates:
        return candidates

    # 標籤 IDF：從候選池本身算，壓低「異世界転生」這種人人都有的標籤
    total = len(candidates)
    doc_freq: Counter = Counter()
    tag_sets: list[set[str]] = []
    for cand in candidates:
        tags = {norm(t) for t in merged_keywords(cand)}
        tag_sets.append(tags)
        doc_freq.update(tags)
    idf = {t: max(0.0, math.log(total / (1 + df)))
           for t, df in doc_freq.items()}

    # 使用者向量只留候選池裡有的標籤，沒出現過的標籤永遠不可能命中
    user_vec = {t: weight * idf[t]
                for t, weight in profile.get("tag_weights", {}).items()
                if idf.get(t, 0.0) > 0}
    user_norm = math.sqrt(sum(v * v for v in user_vec.values()))

    # 人氣：各取對數再除以池內最大值，避免少數爆紅作品壓平其他人
    mention_vals = [math.log1p(max(0, c.get("total_count", 0))) for c in candidates]
    comment_vals = [math.log1p(max(0, c.get("novel_comment_count", 0))) for c in candidates]
    points_vals = [math.log1p(max(0, c.get("points") or 0)) for c in candidates]
    norm_mention = _max_normalizer(mention_vals)
    norm_comment = _max_normalizer(comment_vals)
    norm_points = _max_normalizer(points_vals)

    for i, cand in enumerate(candidates):
        # 口味相似度（cosine）
        tags = tag_sets[i]
        if user_norm > 0 and tags:
            contributions = {t: user_vec[t] * idf[t]
                             for t in tags if t in user_vec}
            dot = sum(contributions.values())
            cand_norm = math.sqrt(sum(idf[t] ** 2 for t in tags))
            taste = dot / (user_norm * cand_norm) if cand_norm > 0 else 0.0
            match_tags = [t for t, _ in sorted(
                contributions.items(), key=lambda x: -x[1])[:5]]
        else:
            taste = 0.0
            match_tags = []

        # 人氣：points 是後來才加的快取欄位，沒抓過的只用另外兩項重新分配比重
        # （評價本身可能就是 0 分，所以看 has_rating 而不是看 points 真假）
        comps = [
            (POPULARITY_WEIGHTS["mention"], norm_mention(mention_vals[i])),
            (POPULARITY_WEIGHTS["comment"], norm_comment(comment_vals[i])),
        ]
        if cand.get("has_rating"):
            comps.append((POPULARITY_WEIGHTS["points"], norm_points(points_vals[i])))
        weight_sum = sum(cw for cw, _ in comps)
        pop = sum(cw * cv for cw, cv in comps) / weight_sum if weight_sum else 0.0

        # 新鮮度：最近有人在論壇提到，以及作品本身還在更新
        recency = (
            0.6 * _decay(cand.get("last_mentioned_at", 0), now, MENTION_HALF_LIFE_DAYS)
            + 0.4 * _decay(cand.get("last_updated_at", 0), now, UPDATE_HALF_LIFE_DAYS)
        )

        cand["taste_score"] = taste
        cand["pop_score"] = pop
        cand["recency_score"] = recency
        cand["match_tags"] = match_tags
        cand["score"] = 100.0 * (
            w["taste"] * taste + w["popularity"] * pop + w["recency"] * recency
        )

    candidates.sort(key=lambda c: c["score"], reverse=True)
    return candidates
