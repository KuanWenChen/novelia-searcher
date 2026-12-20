# Novelia API Reference

小說相關 Base URL: `https://n.novelia.cc/api`
論壇相關 Base URL: `https://forum.novelia.cc/api/v1`
登入相關 Base URL: `https://auth.novelia.cc/api/v1`

---

## 0. 登入

**POST** `/auth/login`（注意是 auth.novelia.cc，和小說站、論壇都不同站）

```json
{ "username": "string", "password": "string", "app": "n" }
```

| 參數 | 型別 | 說明 |
|------|------|------|
| `app` | string | 權杖的目標應用：`n`(小說站)、`f`(論壇) |

**回應：** body 直接就是存取權杖（JWT 字串），不是 JSON。帳密有問題時回
4xx，原因寫在 body（例如 `用户不存在`）。

權杖的 payload 可以 base64 解出 `sub`(帳號)、`role`、`exp`(到期 Unix 秒數)，
目前有效期為 7 天。本工具在 `api.py` 依 `exp` 自動重新登入，到期前 5 分鐘
或遇到 401 時換新權杖。

> 小說站的端點全部需要 `Authorization: Bearer {token}`；論壇端點（含小說
> 留言）則是公開的，不帶權杖也能讀。另有 `POST /auth/refresh?app={app}`
> 與 `POST /auth/logout`，靠登入時寫入的 cookie 運作，本工具直接重新登入
> 就夠用，沒有實作。

---

## 1. 論壇文章列表

> 論壇在 2026-11 改版，從 `https://n.novelia.cc/api/article` 搬到
> `https://forum.novelia.cc/api/v1`，分頁從 1 開始、時間改為 ISO 8601 字串、
> 文章 ID 改為數字，回應也用 `total`（總筆數）取代 `pageNumber`（總頁數）。

**GET** `/post/?page={page}&page_size={page_size}&category={category}&sort={sort}`

| 參數 | 型別 | 說明 |
|------|------|------|
| `page` | int | 頁碼，從 1 開始 |
| `page_size` | int | 每頁筆數，上限 100 |
| `category` | string | 分類 slug，見 `/category/`：`novel`(小說交流)、`announcements`(公告)、`feedback`(反饋與建議)，只需統計 `novel` |
| `sort` | string | 只接受 `active`（依最後留言時間新→舊，置頂文章排最前） |

**回應：**
```json
{
  "total": 738,                 // 總文章數
  "items": [
    {
      "id": 1021,                               // 文章 ID（數字）
      "categoryId": 100,
      "title": "string",
      "authorId": 41882,
      "authorUsername": "string",
      "authorBlocked": false,
      "status": 0,                              // 0: 正常、2: 已刪除
      "viewsCount": 5856,
      "commentsCount": 472,
      "commentsLocked": false,
      "pinOrder": 0,                            // 置頂順序，未置頂為 null
      "favorited": false,
      "createdAt": "2026-08-08T20:51:26.252Z",  // ISO 8601
      "updatedAt": "2026-11-29T15:33:36.429266Z",
      "activeAt": "2026-11-30T07:58:17.885298Z",// 最後留言時間
      "tags": [{ "id": 6, "name": "討論", "color": 5 }]
    }
  ]
}
```

---

## 2. 論壇文章內容

**GET** `/post/{postId}`

| 參數 | 型別 | 說明 |
|------|------|------|
| `postId` | int | 文章 ID |

**回應：** 與列表項目相同，額外多一個 `content`（Markdown 格式）。

---

## 3. 論壇文章留言

**GET** `/post/{postId}/comment?page={page}&page_size={page_size}`

| 參數 | 型別 | 說明 |
|------|------|------|
| `postId` | int | 文章 ID |
| `page` | int | 頁碼，從 1 開始 |
| `page_size` | int | 每頁筆數，上限 100 |

**回應：**
```json
{
  "total": 401,                 // 根留言總數（不含巢狀回覆）
  "items": [
    {
      "id": 327360,
      "postId": 1021,
      "rootId": null,           // 根留言為 null，回覆則是根留言 ID
      "content": "string",
      "authorId": 59605,
      "authorUsername": "string",
      "authorBlocked": false,
      "status": 0,              // 2: 已刪除，content 為空字串
      "createdAt": "2026-11-30T07:58:17.883079Z",
      "updatedAt": "2026-11-30T07:58:17.883079Z",
      "replyCount": 0,
      "replies": {              // 注意：是物件而非陣列，且 items 只有前幾筆
        "total": 1,
        "items": [ /* 同上，但沒有 replies 欄位 */ ]
      }
    }
  ]
}
```

`replies.items` 被截斷時（`len(items) < total`），用下面的端點取回完整回覆。

---

## 3b. 根留言的回覆

**GET** `/post/{postId}/comment/{rootId}/reply?page={page}&page_size={page_size}`

回應格式為 `{"total": int, "items": [...]}`，巢狀只有一層（回覆沒有回覆）。

---

## 3c. 小說留言

小說頁的留言也掛在論壇上，但走另一組 external 端點。

**GET** `/external/comment/novel/{site}?page={page}&page_size={page_size}`

| 參數 | 型別 | 說明 |
|------|------|------|
| `site` | string | `web-{provider}-{novelId}` |

**回應：** 與文章留言相同，只是欄位 `postId` 換成 `subjectKey`（值為 `site`）。
取留言數時用 `page_size=1` 再讀 `total` 即可。

---

## 4. 小說列表

> **注意：此 API 回傳 401，可能需要認證（Cookie / Token），待確認。**

**GET** `/novel?page={page}&pageSize={pageSize}&query={query}&provider={provider}&type={type}&level={level}&translate={translate}&sort={sort}`

| 參數 | 型別 | 說明 |
|------|------|------|
| `page` | int | 頁碼，從 0 開始 |
| `pageSize` | int | 每頁筆數 |
| `query` | string | 搜尋關鍵字 |
| `provider` | string | 來源平台，逗號分隔。已知值：`kakuyomu`, `syosetu`, `novelup`, `hameln`, `pixiv`, `alphapolis` |
| `type` | int | 0: 全部、1: 連載中、2: 已完結、3: 短篇 |
| `level` | int | 0: 全部、1: 一般向、2: R18 |
| `translate` | int | 0: 全部、1: GPT、2: Sakura |
| `sort` | int | 0: 更新、1: 點擊、2: 相關 |

**認證：** 需要 Bearer Token，放在 `Authorization` header。

**回應：**
```json
{
  "items": [
    {
      "providerId": "string",     // 來源平台，如 "kakuyomu", "syosetu"
      "novelId": "string",        // 小說 ID
      "titleJp": "string",        // 日文標題
      "titleZh": "string",        // 中文標題（可能為 null）
      "type": "string",           // 小說類型
      "attentions": ["string"],   // 注意事項標籤
      "keywords": ["string"],     // 關鍵字標籤
      "total": 10,                // 總章數
      "jp": 0,                    // 原文總計數量
      "baidu": 0,                 // 百度翻譯數量
      "youdao": 0,                // 有道翻譯數量
      "gpt": 0,                   // GPT 翻譯數量
      "sakura": 0,                // sakura 翻譯數量
      "updateAt": 1778739231      // 更新時間 (Unix timestamp)
    }
  ],
  "pageNumber": 5000              // 總頁數
}

---

## 5. 小說詳情

**GET** `/novel/{provider}/{novelId}`

| 參數 | 型別 | 說明 |
|------|------|------|
| `provider` | string | 來源平台，例如 `syosetu` |
| `novelId` | string | 小說 ID |

**回應：**
```json
{
  "titleJp": "string",         // 日文標題
  "titleZh": "string",         // 中文標題
  "authors": [
    {
      "name": "string",
      "link": "string"          // 作者頁面連結
    }
  ],
  "type": "string",             // 小說類型
  "attentions": ["string"],     // 注意事項標籤
  "keywords": ["string"],       // 關鍵字標籤
  "points": 0,                  // 評分/點數
  "totalCharacters": 0,         // 總字數
  "introductionJp": "string",   // 日文簡介
  "introductionZh": "string",   // 中文簡介
  "glossary": {                 // 術語對照表（日→中）
    "key": "value"
  },
  "toc": [                      // 目錄
    {
      "titleJp": "string",
      "titleZh": "string",
      "chapterId": "string",
      "createAt": 0
    }
  ],
  "visited": 0,                 // 瀏覽次數
  "syncAt": 0,                  // 最後同步時間
  "jp": 0,                      // 原文總計數量
  "baidu": 0,                   // 百度翻譯數量
  "youdao": 0,                  // 有道翻譯數量
  "gpt": 0,                     // GPT 翻譯數量
  "sakura": 0                   // sakura 翻譯數量
}
```

登入後額外會多兩個欄位：`favored`（這本在哪個收藏夾，未收藏為 null）、
`lastReadChapterId`（最後讀到的章節）。

---

## 6. 閱讀紀錄

對應網站的 `https://n.novelia.cc/read-history`。

**GET** `/user/read-history?page={page}&pageSize={pageSize}`

| 參數 | 型別 | 說明 |
|------|------|------|
| `page` | int | 頁碼，從 0 開始 |
| `pageSize` | int | 每頁筆數 |

**回應：** 與小說列表相同（`items` + `pageNumber` 總頁數），`items` 額外多一個
`lastReadAt`（Unix timestamp，最後閱讀時間）。

---

## 7. 收藏夾

對應網站的 `https://n.novelia.cc/favorite/web`。

**GET** `/user/favored`

**回應：**
```json
{
  "favoredWeb":   [{ "id": "default", "title": "默认收藏夹" }],
  "favoredWenku": [{ "id": "default", "title": "默认收藏夹" }]
}
```

**GET** `/user/favored-web/{favoredId}?page={page}&pageSize={pageSize}&sort={sort}&...`

| 參數 | 型別 | 說明 |
|------|------|------|
| `favoredId` | string | 收藏夾 ID，預設收藏夾是 `default` |
| `page` | int | 頁碼，從 0 開始 |
| `pageSize` | int | 每頁筆數 |
| `sort` | string | **必填**，只接受 `update` / `create`，帶數字會 500 |
| `query`、`provider`、`type`、`level`、`translate` | | 同小說列表 |

這支端點的參數比小說列表挑剔，踩過的坑：

- 少帶 `sort` 會回 404（而不是 400）。
- 少帶 `provider` 會回 200 但 `items` 是空的——空字串被當成「不符合任何來源」，
  所以篩選參數要全部帶齊。

**回應：** 與小說列表相同（`items` + `pageNumber` 總頁數）。

> 其餘 `user/favored-web` 相關端點是寫入用的：`POST` 建立收藏夾、
> `PUT`／`DELETE /user/favored-web/{id}` 改名與刪除、
> `PUT`／`DELETE /user/favored-web/{id}/{provider}/{novelId}` 收藏與取消收藏。
> 本工具只讀不寫，沒有實作。

---

## 待確認事項

- [x] 小說列表 API 的認證方式（Cookie? Bearer Token?）
  - Bearer Token，見「0. 登入」

- [ ] `type`, `level`, `translate`, `sort` 各數值的對應意義
  - 已填寫
- [ ] `jp`, `baidu`, `youdao`, `gpt`, `sakura` 欄位意義
  - 已填寫
- [ ] `category` 的完整列表
  - 已填寫
- [ ] 是否有其他未列出的 API 端點
  - 不知道
