import base64
import json
import re
import threading
import time
from datetime import datetime

import httpx

BASE_URL = "https://n.novelia.cc/api"
FORUM_BASE_URL = "https://forum.novelia.cc/api/v1"
AUTH_BASE_URL = "https://auth.novelia.cc/api/v1"
AUTH_APP = "n"  # 權杖的目標應用，小說站為 "n"（論壇的 "f" 用不到，端點都是公開的）
TOKEN_REFRESH_MARGIN = 300  # 權杖剩不到這秒數就先換新的
FORUM_CATEGORY = "novel"
DEFAULT_PROVIDERS = "kakuyomu,syosetu,novelup,hameln,pixiv,alphapolis"

NOVELIA_LINK_PATTERN = re.compile(
    r"(?:https?://)?n\.novelia\.cc/novel/([A-Za-z0-9_]+)/([A-Za-z0-9_-]+)"
)


def _parse_iso_ts(value: str | None) -> int:
    """將 API 的 ISO 8601 時間字串轉為 Unix 秒數，無法解析時回傳 0。"""
    if not value:
        return 0
    try:
        return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return 0


def _normalize_post(post: dict) -> dict:
    """將論壇 API 的文章欄位轉為程式內部使用的格式。

    id 轉成字串（快取以 JSON 儲存，key 一律會變成字串），並補上
    createAt／updateAt（Unix 秒數）。updateAt 取 activeAt，也就是最後
    一則留言的時間，這樣新留言也會讓快取失效。
    """
    return {
        **post,
        "id": str(post["id"]),
        "createAt": _parse_iso_ts(post.get("createdAt")),
        "updateAt": _parse_iso_ts(post.get("activeAt") or post.get("updatedAt")),
    }


def login(username: str, password: str, app: str = AUTH_APP) -> str:
    """以帳號密碼登入，回傳存取權杖（JWT 字串）。

    登入服務和小說站、論壇都不同站（auth.novelia.cc），回應的 body 直接
    就是權杖本身而不是 JSON。帳密有問題時回 4xx，原因寫在 body
    （例如「用户不存在」）。
    """
    resp = httpx.post(
        f"{AUTH_BASE_URL}/auth/login",
        json={"username": username, "password": password, "app": app},
        timeout=30.0,
    )
    if resp.is_client_error:
        raise PermissionError(f"登入失敗：{resp.text.strip() or resp.status_code}")
    resp.raise_for_status()
    token = resp.text.strip()
    if not token:
        raise PermissionError("登入失敗：伺服器沒有回傳權杖。")
    return token


def token_expiry(token: str) -> int:
    """取出 JWT 的到期時間（Unix 秒數），無法解析時回傳 0。"""
    try:
        payload = token.split(".")[1]
        padded = payload + "=" * (-len(payload) % 4)
        return int(json.loads(base64.urlsafe_b64decode(padded))["exp"])
    except Exception:
        return 0


class NoveliaAPI:
    """小說站（n.novelia.cc）與論壇（forum.novelia.cc）的 API 客戶端。

    兩邊的分頁慣例不同（小說站 0-based、論壇 1-based），對外一律用
    0-based，論壇的 +1 在本類別內部處理。

    只有小說站需要認證，權杖快過期或被拒時會用帳密自動重新登入。
    """

    FORUM_MAX_PAGE_SIZE = 100

    def __init__(self, token: str = "", scan_interval: float = 5.0,
                 username: str = "", password: str = ""):
        """token 可留空，改給 username／password 由本類別自行登入取得。"""
        self.scan_interval = scan_interval
        self._username = username
        self._password = password
        self._token = ""
        self._token_expires_at = 0
        self._auth_lock = threading.Lock()
        self.client = httpx.Client(base_url=BASE_URL, timeout=30.0)
        self.forum_client = httpx.Client(base_url=FORUM_BASE_URL, timeout=30.0)
        if token:
            self._apply_token(token)
        else:
            self._ensure_token()

    # ── 認證 ──

    @property
    def has_credentials(self) -> bool:
        return bool(self._username and self._password)

    def _apply_token(self, token: str):
        self._token = token
        self._token_expires_at = token_expiry(token)
        for client in (self.client, self.forum_client):
            client.headers["Authorization"] = f"Bearer {token}"

    def _token_fresh(self) -> bool:
        """權杖是否還夠用。解不出到期時間時當作堪用（例如手動貼上的權杖）。"""
        if not self._token:
            return False
        if not self._token_expires_at:
            return True
        return self._token_expires_at - time.time() > TOKEN_REFRESH_MARGIN

    def _refresh_token(self, stale_token: str | None = None):
        """用帳密重新登入。沒設定帳密時什麼都不做。

        stale_token 是撞到 401 的那個權杖；進鎖後發現權杖已經被別的執行緒
        換掉就不重登，避免多個背景執行緒同時撞到 401 時重複登入。
        """
        if not self.has_credentials:
            return
        with self._auth_lock:
            if stale_token is not None:
                if self._token != stale_token:
                    return
            elif self._token_fresh():
                return
            self._apply_token(login(self._username, self._password))

    def _ensure_token(self):
        """權杖不存在或快過期時先換新的。"""
        if not self._token_fresh():
            self._refresh_token()

    def close(self):
        self.client.close()
        self.forum_client.close()

    def _request(self, client: httpx.Client, path: str,
                 params: dict | None = None) -> dict:
        self._ensure_token()
        token = self._token
        resp = client.get(path, params=params)
        if resp.status_code == 401 and self.has_credentials:
            # 權杖也可能被伺服器提早作廢，重新登入後再試一次
            self._refresh_token(stale_token=token)
            resp = client.get(path, params=params)
        if resp.status_code == 401:
            if self.has_credentials:
                raise PermissionError("登入成功但 API 仍拒絕存取，請確認帳號權限。")
            raise PermissionError(
                "Token 已過期或無效，請在 config.json 改填 username／password 自動登入。")
        resp.raise_for_status()
        return resp.json()

    def _get(self, path: str, params: dict | None = None) -> dict:
        return self._request(self.client, path, params)

    def _forum_get(self, path: str, params: dict | None = None) -> dict:
        return self._request(self.forum_client, path, params)

    # ── 論壇 ──

    def get_post_list(self, page: int = 0, page_size: int = 40,
                      category: str = FORUM_CATEGORY,
                      sort: str = "active") -> dict:
        """取得論壇文章列表，回傳 {"total": 總篇數, "items": [...]}。

        sort="active" 代表依最後留言時間新→舊排序（置頂文章排在最前）。
        """
        data = self._forum_get("/post/", params={
            "page": page + 1, "page_size": page_size,
            "category": category, "sort": sort,
        })
        return {
            "total": data["total"],
            "items": [_normalize_post(p) for p in data["items"]],
        }

    def get_post(self, post_id: str) -> dict:
        return _normalize_post(self._forum_get(f"/post/{post_id}"))

    def get_post_comments(self, post_id: str, page: int = 0,
                          page_size: int = FORUM_MAX_PAGE_SIZE) -> dict:
        """取得某篇文章的根留言，回傳 {"total": 根留言數, "items": [...]}。"""
        return self._forum_get(f"/post/{post_id}/comment", params={
            "page": page + 1, "page_size": page_size,
        })

    def get_comment_replies(self, post_id: str, comment_id: str, page: int = 0,
                            page_size: int = FORUM_MAX_PAGE_SIZE) -> dict:
        return self._forum_get(
            f"/post/{post_id}/comment/{comment_id}/reply", params={
                "page": page + 1, "page_size": page_size,
            })

    def _flatten_replies(self, post_id: str, comment: dict):
        """把留言的 replies 從 {"total", "items"} 攤平成 list。

        列表回應只會內嵌前幾筆回覆，被截斷時改成自己翻頁取回全部，
        讓留言與回覆的結構一致（遞迴取連結時可以直接往下走）。
        """
        replies = comment.get("replies") or {}
        items = list(replies.get("items") or [])
        if len(items) >= replies.get("total", len(items)):
            comment["replies"] = items
            return

        items = []
        page = 0
        while True:
            data = self.get_comment_replies(post_id, comment["id"], page=page)
            items.extend(data["items"])
            if not data["items"] or len(items) >= data["total"]:
                break
            page += 1
        comment["replies"] = items

    def get_all_post_comments(self, post_id: str,
                              page_size: int = FORUM_MAX_PAGE_SIZE) -> list[dict]:
        """取得某篇文章的所有留言（自動翻頁，並補齊被截斷的巢狀回覆）。"""
        all_items: list[dict] = []
        page = 0
        while True:
            data = self.get_post_comments(post_id, page=page, page_size=page_size)
            all_items.extend(data["items"])
            if not data["items"] or len(all_items) >= data["total"]:
                break
            page += 1
        for comment in all_items:
            self._flatten_replies(post_id, comment)
        return all_items

    def get_novel_comments(self, site: str, page: int = 0,
                           page_size: int = 20) -> dict:
        """取得小說頁的留言（掛在論壇的 external comment）。

        site 格式為 "web-{provider}-{novelId}"。
        """
        return self._forum_get(f"/external/comment/novel/{site}", params={
            "page": page + 1, "page_size": page_size,
        })

    # ── 小說 ──

    def search_novels(self, page: int = 0, page_size: int = 20, query: str = "",
                      provider: str = DEFAULT_PROVIDERS,
                      novel_type: int = 0, level: int = 0, translate: int = 0, sort: int = 0) -> dict:
        return self._get("/novel", params={
            "page": page, "pageSize": page_size, "query": query,
            "provider": provider, "type": novel_type,
            "level": level, "translate": translate, "sort": sort,
        })

    def get_novel_detail(self, provider: str, novel_id: str) -> dict:
        return self._get(f"/novel/{provider}/{novel_id}")

    def get_novel_comment_count(self, provider: str, novel_id: str) -> int:
        """取得小說的根留言總數。"""
        data = self.get_novel_comments(f"web-{provider}-{novel_id}",
                                       page=0, page_size=1)
        return data["total"]

    # ── 使用者 ──

    def get_read_history(self, page: int = 0, page_size: int = 30) -> dict:
        """取得閱讀紀錄，回傳 {"items": [...], "pageNumber": 總頁數}。

        items 的欄位與小說列表相同，額外多一個 lastReadAt（Unix 秒數）。
        """
        return self._get("/user/read-history", params={
            "page": page, "pageSize": page_size,
        })

    def get_favored_list(self) -> dict:
        """取得收藏夾清單，回傳 {"favoredWeb": [{id, title}], "favoredWenku": [...]}。"""
        return self._get("/user/favored")

    def get_favored_web(self, favored_id: str = "default", page: int = 0,
                        page_size: int = 30, sort: str = "update") -> dict:
        """取得某個收藏夾中的網路小說，回傳 {"items": [...], "pageNumber": 總頁數}。

        這支端點的參數比小說列表挑剔：sort 少帶會 404，且只接受字串
        （"update" / "create"，帶數字會 500）；provider 少帶會被當成空的
        來源過濾條件，回傳空列表，所以篩選參數一律全部帶上。
        """
        return self._get(f"/user/favored-web/{favored_id}", params={
            "page": page, "pageSize": page_size, "query": "",
            "provider": DEFAULT_PROVIDERS, "type": 0,
            "level": 0, "translate": 0, "sort": sort,
        })


def merged_keywords(info: dict) -> list[str]:
    """把 attentions 併進 keywords 後回傳（去重，attentions 排前面）。

    R18、残酷描写 這類分級資訊 API 放在 attentions 而不是 keywords，
    讀取時合併才能和一般標籤一起顯示與篩選。原始資料與快取的結構
    不變，attentions 仍保留給 R18 判斷使用。
    """
    merged = list(info.get("attentions") or []) + list(info.get("keywords") or [])
    return list(dict.fromkeys(merged))


def extract_novel_links(text: str) -> list[tuple[str, str]]:
    """從文字中提取所有 novelia 小說連結，回傳 [(provider, novelId), ...]。"""
    return NOVELIA_LINK_PATTERN.findall(text)


def extract_links_from_comments(comments: list[dict]) -> list[tuple[str, str]]:
    """從留言列表（含巢狀回覆）中提取所有小說連結。"""
    links = []
    for comment in comments:
        links.extend(extract_novel_links(comment.get("content", "")))
        if comment.get("replies"):
            links.extend(extract_links_from_comments(comment["replies"]))
    return links
