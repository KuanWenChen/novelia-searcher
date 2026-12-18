import ctypes
import ctypes.wintypes
import datetime
import json
import logging
import os
import subprocess
import threading
import time as _time
import unicodedata
import webbrowser
from collections import defaultdict

from rich.text import Text

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Vertical, Horizontal, VerticalScroll, Center
from textual.widgets import (
    Header, Footer, DataTable, Input, Static, Label,
    Button, Select, SelectionList, OptionList,
)
from textual.widgets.option_list import Option
from textual.screen import Screen
from textual.reactive import reactive
import queue

from api import NoveliaAPI, merged_keywords
from personalize import get_bookmark_path

_s2twp = None
_s2twp_lock = threading.Lock()


def _get_s2twp():
    global _s2twp
    if _s2twp is None:
        with _s2twp_lock:
            if _s2twp is None:
                import opencc
                _s2twp = opencc.OpenCC("s2twp")
    return _s2twp


def _init_s2twp():
    """在背景執行緒預先載入 opencc，避免首次使用時卡頓。"""
    threading.Thread(target=_get_s2twp, daemon=True).start()

log = logging.getLogger("ui")


def _change_console_font_size(delta: int):
    """透過 Windows Console API 調整終端字體大小。"""
    STD_OUTPUT_HANDLE = -11
    handle = ctypes.windll.kernel32.GetStdHandle(STD_OUTPUT_HANDLE)

    class COORD(ctypes.Structure):
        _fields_ = [("X", ctypes.c_short), ("Y", ctypes.c_short)]

    class CONSOLE_FONT_INFOEX(ctypes.Structure):
        _fields_ = [
            ("cbSize", ctypes.wintypes.ULONG),
            ("nFont", ctypes.wintypes.DWORD),
            ("dwFontSize", COORD),
            ("FontFamily", ctypes.c_uint),
            ("FontWeight", ctypes.c_uint),
            ("FaceName", ctypes.c_wchar * 32),
        ]

    font_info = CONSOLE_FONT_INFOEX()
    font_info.cbSize = ctypes.sizeof(CONSOLE_FONT_INFOEX)
    ctypes.windll.kernel32.GetCurrentConsoleFontEx(
        handle, False, ctypes.byref(font_info)
    )
    new_y = max(8, font_info.dwFontSize.Y + delta)
    if new_y == font_info.dwFontSize.Y:
        return
    font_info.dwFontSize.Y = new_y
    font_info.dwFontSize.X = 0  # 讓 Windows 自動計算寬度
    ctypes.windll.kernel32.SetCurrentConsoleFontEx(
        handle, False, ctypes.byref(font_info)
    )


# cmd.exe 下 Ambiguous 寬度字元顯示為 2 格，但 Rich 算 1 格。
# 替換成對應的全形字元讓 Rich 的計算與終端一致。
CHAR_MAP_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "char_map.json")
_char_map: dict[str, str] = {}

TAG_MAP_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tag_map.json")
_tag_map: dict[str, str] = {}


def load_char_map():
    """從 char_map.json 載入字元替換表。"""
    global _char_map
    try:
        with open(CHAR_MAP_PATH, "r", encoding="utf-8") as f:
            _char_map = json.load(f)
        log.info(f"載入 char_map.json，共 {len(_char_map)} 筆")
    except Exception as e:
        log.warning(f"載入 char_map.json 失敗: {e}")
        _char_map = {}


def load_tag_map():
    """從 tag_map.json 載入標籤歸類表（variant → canonical）。"""
    global _tag_map
    try:
        with open(TAG_MAP_PATH, "r", encoding="utf-8") as f:
            _tag_map = json.load(f)
        log.info(f"載入 tag_map.json，共 {len(_tag_map)} 筆")
    except Exception as e:
        log.warning(f"載入 tag_map.json 失敗: {e}")
        _tag_map = {}


def normalize_tag(tag: str) -> str:
    """將標籤映射為正規化名稱，未定義則原樣回傳。"""
    return _tag_map.get(tag, tag)


load_char_map()
load_tag_map()


def normalize_for_table(s: str) -> str:
    """替換 Ambiguous 寬度字元，讓 Rich 計算與 cmd.exe 顯示一致。"""
    for old, new in _char_map.items():
        s = s.replace(old, new)
    return s


def truncate_to_width(s: str, max_width: int) -> str:
    """按 Rich 顯示寬度截斷字串，超過加 '...'。"""
    from rich.cells import cell_len
    if cell_len(s) <= max_width:
        return s
    for i in range(len(s), 0, -1):
        candidate = s[:i] + "..."
        if cell_len(candidate) <= max_width:
            return candidate
    return "..."


TRACKING_FILE = "tracking.json"


def load_tracking() -> list[dict]:
    """載入追蹤清單，回傳 [{provider, novel_id, tracked_at, no_refresh}, ...]。"""
    if not os.path.exists(TRACKING_FILE):
        return []
    with open(TRACKING_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def save_tracking(data: list[dict]):
    with open(TRACKING_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


# ── 詳情頁 ──


# ── 標籤篩選頁 ──

class TagFilterScreen(Screen):
    """標籤篩選：多個 OR 群組以 AND 連結。

    例：群組1(A|B) AND 群組2(C|D) → 作品需同時符合兩組。
    """
    BINDINGS = [
        Binding("escape", "cancel", "取消"),
        Binding("c", "copy_tag", "複製標籤"),
        Binding("a", "add_group", "加入群組"),
        Binding("d", "remove_group", "刪除上一群組"),
        Binding("q", "apply", "確認篩選"),
        Binding("backspace", "clear_all", "清除全部"),
    ]

    def __init__(self, tags_with_counts: list[tuple[str, int]],
                 groups: list[set[str]]):
        super().__init__()
        self._tags_with_counts = tags_with_counts
        self._groups: list[set[str]] = [set(g) for g in groups]

    def compose(self) -> ComposeResult:
        yield Header()
        with VerticalScroll():
            yield Static("", id="groups-display")
            yield Label("  選擇標籤，加入新的 OR 群組（Space 切換）:")
            selections = []
            for tag, count in self._tags_with_counts:
                display = f"{_get_s2twp().convert(tag)} ({count})"
                selections.append((display, tag, False))
            yield SelectionList(*selections, id="tag-list")
        yield Footer()

    def on_mount(self):
        self._update_groups_display()
        self.query_one("#tag-list", SelectionList).focus()

    def _update_groups_display(self):
        if not self._groups:
            text = "  （尚未建立篩選群組）"
        else:
            lines = []
            for i, group in enumerate(self._groups, 1):
                tags_str = " | ".join(
                    _get_s2twp().convert(t) for t in sorted(group)
                )
                lines.append(f"  群組 {i}: {tags_str}")
            lines.append("")
            lines.append("  群組之間為 AND，群組內為 OR")
            text = "\n".join(lines)
        self.query_one("#groups-display", Static).update(text)

    def _get_selected_tags(self) -> set[str]:
        return set(self.query_one("#tag-list", SelectionList).selected)

    def _clear_selection(self):
        tag_list = self.query_one("#tag-list", SelectionList)
        for tag, _count in self._tags_with_counts:
            tag_list.deselect(tag)

    def action_add_group(self):
        selected = self._get_selected_tags()
        if selected:
            self._groups.append(selected)
            self._clear_selection()
            self._update_groups_display()
        else:
            self.notify("請先選擇至少一個標籤", timeout=2)

    def action_remove_group(self):
        if self._groups:
            self._groups.pop()
            self._update_groups_display()

    def action_apply(self):
        selected = self._get_selected_tags()
        if selected:
            self._groups.append(selected)
        self.dismiss(self._groups)

    def action_clear_all(self):
        self.dismiss([])

    def action_copy_tag(self):
        tag_list = self.query_one("#tag-list", SelectionList)
        idx = tag_list.highlighted
        if idx is not None and 0 <= idx < len(self._tags_with_counts):
            tag = self._tags_with_counts[idx][0]
            subprocess.run(
                ["clip"], input=tag.encode("utf-16le"),
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            self.notify(f"已複製: {tag}", timeout=2)

    def action_cancel(self):
        self.dismiss(None)


# ── 列表頁（通用） ──

class NovelListScreen(Screen):
    BINDINGS = [
        Binding("slash", "start_filter", "搜尋過濾"),
        Binding("escape", "cancel_filter_or_back", "取消/返回"),
        Binding("left", "prev_page", "上一頁"),
        Binding("right", "next_page", "下一頁"),
        Binding("z", "prev_page", "上一頁(z)"),
        Binding("x", "next_page", "下一頁(x)"),
        Binding("space", "toggle_mark", "標記"),
        Binding("o", "open_in_browser", "瀏覽器開啟"),
        Binding("c", "copy_title", "複製標題"),
        Binding("s", "cycle_sort", "切換排序"),
        Binding("t", "tag_filter", "標籤篩選"),
        Binding("r", "reload_char_map", "重載字元表"),
        Binding("a", "add_tracking", "加入追蹤"),
    ]

    current_page = reactive(0)
    filter_text = reactive("")

    SORT_MODES = [
        ("預設", None),
        ("更新時間", "updateAt"),
        ("最後更新", "last_updated_at"),
        ("被提到時間", "last_mentioned_at"),
        ("留言數", "commentCount"),
        ("小說留言數", "novel_comment_count"),
        ("總提到", "total_count"),
        ("追蹤日期", "tracked_at"),
        ("快取時間", "cached_at"),
    ]

    def __init__(self, api: NoveliaAPI, title: str = "小說列表"):
        super().__init__()
        self.api = api
        self.screen_title = title
        self.items: list[dict] = []
        self._items_original: list[dict] = []
        self.total_pages: int = 0
        self.marked: set[int] = set()
        self._filtering = False
        self._sort_index = 0
        self._tag_filter: list[set[str]] = []

    def compose(self) -> ComposeResult:
        yield Header()
        with Vertical():
            yield Label("", id="status-bar")
            yield Input(placeholder="輸入關鍵字過濾...", id="filter-input")
            yield DataTable(id="novel-table")
        yield Footer()

    def on_mount(self):
        self.query_one("#filter-input", Input).display = False
        table = self.query_one("#novel-table", DataTable)
        table.cursor_type = "row"
        table.focus()
        self._setup_columns(table)
        self._load_data()

    def _setup_columns(self, table: DataTable):
        table.add_columns(" ", "標題", "資訊")

    def _load_data(self):
        pass

    def _get_display_title(self, item: dict) -> str:
        title = item.get("titleZh") or item.get("titleJp") or item.get("title", "")
        title = " ".join(title.split())
        return normalize_for_table(_get_s2twp().convert(title))

    def _is_r18(self, item: dict) -> bool:
        attentions = item.get("attentions", [])
        for a in attentions:
            if "R18" in a or "r18" in a.lower():
                return True
        return False

    def _refresh_table(self):
        table = self.query_one("#novel-table", DataTable)
        prev_cursor = table.cursor_row if table.row_count > 0 else 0
        table.clear()
        filter_lower = self.filter_text.lower()
        for i, item in enumerate(self.items):
            title = self._get_display_title(item)
            if filter_lower and filter_lower not in title.lower():
                continue
            if self._tag_filter:
                item_tags = {normalize_tag(t) for t in item.get("keywords") or []}
                if not all(group & item_tags for group in self._tag_filter):
                    continue
            mark = "*" if i in self.marked else " "
            row_data = self._get_row_data(item)
            if self._is_r18(item):
                row_data = tuple(
                    Text(str(cell), style="bold magenta") for cell in row_data
                )
                mark = Text(mark, style="bold magenta")
            table.add_row(mark, *row_data, key=str(i))
        if table.row_count > 0:
            table.move_cursor(row=min(prev_cursor, table.row_count - 1))
        self._update_status()

    def _get_row_data(self, item: dict) -> tuple:
        title = self._get_display_title(item)
        return (title,)

    def _apply_sort(self):
        """根據目前排序模式排序 items。"""
        sort_name, sort_key = self.SORT_MODES[self._sort_index]
        if sort_key is None:
            self.items = list(self._items_original)
        else:
            def _sort_val(x):
                v = x.get(sort_key, 0)
                return v if isinstance(v, (int, float)) else 0
            self.items = sorted(
                self._items_original,
                key=_sort_val,
                reverse=True,
            )

    def _collect_tags(self) -> list[tuple[str, int]]:
        """從所有項目收集正規化後的標籤及出現次數，按次數降序排列。"""
        tag_counts: dict[str, int] = defaultdict(int)
        for item in self._items_original:
            for tag in item.get("keywords") or []:
                tag_counts[normalize_tag(tag)] += 1
        return sorted(tag_counts.items(), key=lambda x: (-x[1], x[0]))

    def action_tag_filter(self):
        tags = self._collect_tags()
        if not tags:
            self.notify("目前列表沒有標籤資料", timeout=2)
            return
        self.app.push_screen(
            TagFilterScreen(tags, list(self._tag_filter)),
            callback=self._on_tag_filter_result,
        )

    def _on_tag_filter_result(self, result):
        if result is None:
            return
        self._tag_filter = result
        self._refresh_table()

    def _update_status(self):
        sort_name = self.SORT_MODES[self._sort_index][0]
        status = self.query_one("#status-bar", Label)
        msg = (
            f"  第 {self.current_page + 1} 頁 / 共 {self.total_pages} 頁"
            f"    共 {len(self.items)} 筆"
            f"    排序: {sort_name}"
        )
        if self._tag_filter:
            msg += f"    標籤篩選: {len(self._tag_filter)} 組"
        status.update(msg)

    def _get_selected_item(self) -> dict | None:
        table = self.query_one("#novel-table", DataTable)
        if table.row_count == 0:
            return None
        cursor_key = list(table.rows.keys())[table.cursor_row]
        idx = int(cursor_key.value)
        if 0 <= idx < len(self.items):
            return self.items[idx]
        return None

    def _get_novel_url(self, item: dict) -> str | None:
        provider = item.get("providerId") or item.get("provider", "")
        novel_id = item.get("novelId") or item.get("novel_id", "")
        if provider and novel_id:
            return f"https://n.novelia.cc/novel/{provider}/{novel_id}"
        return None

    def on_data_table_row_selected(self, event: DataTable.RowSelected):
        """Enter / 滑鼠雙擊：用瀏覽器開啟"""
        self.action_open_in_browser()

    _last_open_time: float = 0.0

    def action_open_in_browser(self):
        """按 o：用瀏覽器開啟"""
        now = _time.monotonic()
        if now - self._last_open_time < 1.0:
            return
        self._last_open_time = now
        item = self._get_selected_item()
        if item:
            url = self._get_novel_url(item)
            if url:
                webbrowser.open(url)

    def action_copy_title(self):
        """按 c：複製標題到剪貼簿"""
        item = self._get_selected_item()
        if item:
            title = self._get_display_title(item)
            if title:
                subprocess.run(
                    ["clip"], input=title.encode("utf-16le"),
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
                self.notify(f"已複製: {title}", timeout=2)

    def action_start_filter(self):
        self._filtering = True
        filter_input = self.query_one("#filter-input", Input)
        filter_input.display = True
        filter_input.focus()

    def action_cancel_filter_or_back(self):
        if self._filtering:
            self._filtering = False
            filter_input = self.query_one("#filter-input", Input)
            filter_input.display = False
            filter_input.value = ""
            self.filter_text = ""
            self._refresh_table()
            self.query_one("#novel-table", DataTable).focus()
        else:
            self.app.pop_screen()

    def on_input_submitted(self, event: Input.Submitted):
        if event.input.id == "filter-input":
            self.filter_text = event.value
            self._refresh_table()
            self._filtering = False
            event.input.display = False
            self.query_one("#novel-table", DataTable).focus()

    def on_input_changed(self, event: Input.Changed):
        if event.input.id == "filter-input":
            self.filter_text = event.value
            self._refresh_table()

    def action_prev_page(self):
        if self.current_page > 0:
            self.current_page -= 1
            self._load_data()

    def action_next_page(self):
        if self.current_page + 1 < self.total_pages:
            self.current_page += 1
            self._load_data()

    def action_toggle_mark(self):
        table = self.query_one("#novel-table", DataTable)
        if table.row_count == 0:
            return
        cursor_key = list(table.rows.keys())[table.cursor_row]
        idx = int(cursor_key.value)
        if idx in self.marked:
            self.marked.discard(idx)
        else:
            self.marked.add(idx)
        self._refresh_table()

    def action_reload_char_map(self):
        from recommend import load_novel_redirect
        load_char_map()
        load_tag_map()
        redirect = load_novel_redirect()
        self._refresh_table()
        status = self.query_one("#status-bar", Label)
        status.update(
            f"  字元替換表已重載（{len(_char_map)} 筆）"
            f"  標籤歸類表已重載（{len(_tag_map)} 筆）"
            f"  小說重導向已重載（{len(redirect)} 筆）"
        )

    def _sort_mode_available(self, sort_key: str | None) -> bool:
        """檢查當前項目是否包含此排序欄位。"""
        if sort_key is None:
            return True
        for item in self._items_original[:1]:
            if sort_key in item:
                return True
        return not self._items_original

    def action_cycle_sort(self):
        n = len(self.SORT_MODES)
        for _ in range(n):
            self._sort_index = (self._sort_index + 1) % n
            _, sort_key = self.SORT_MODES[self._sort_index]
            if self._sort_mode_available(sort_key):
                break
        self._apply_sort()
        self._refresh_table()

    def action_add_tracking(self):
        """將目前選取的小說加入追蹤清單。"""
        item = self._get_selected_item()
        if not item:
            return
        provider = item.get("providerId") or item.get("provider", "")
        novel_id = item.get("novelId") or item.get("novel_id", "")
        if not provider or not novel_id:
            return
        tracking = load_tracking()
        for t in tracking:
            if t["provider"] == provider and t["novel_id"] == novel_id:
                self.notify("已在追蹤清單中")
                return
        tracking.append({
            "provider": provider,
            "novel_id": novel_id,
            "tracked_at": int(_time.time()),
            "no_refresh": False,
        })
        save_tracking(tracking)
        title = self._get_display_title(item)
        self.notify(f"已加入追蹤: {title}")


# ── 搜尋參數設定頁 ──

class SearchFormScreen(Screen):
    BINDINGS = [
        Binding("escape", "go_back", "返回"),
    ]

    def __init__(self, api: NoveliaAPI, cache_dir: str = "./cache"):
        super().__init__()
        self.api = api
        self.cache_dir = cache_dir

    def compose(self) -> ComposeResult:
        yield Header()
        with VerticalScroll():
            yield Static("  搜尋條件設定", classes="form-title")
            yield Static("")

            yield Label("  關鍵字:")
            yield Input(placeholder="輸入搜尋關鍵字（可留空）", id="query")

            yield Label("  來源平台（Space 切換選取）:")
            yield SelectionList(
                ("Syosetu", "syosetu", True),
                ("Kakuyomu", "kakuyomu", True),
                ("NovelUp", "novelup", True),
                ("Hameln", "hameln", True),
                ("Pixiv", "pixiv", False),
                ("Alphapolis", "alphapolis", True),
                id="provider",
            )

            with Horizontal(classes="form-row"):
                with Vertical(classes="form-field"):
                    yield Label("  類型:")
                    yield Select(
                        [("全部", 0), ("連載中", 1), ("已完結", 2), ("短篇", 3)],
                        value=0, id="novel-type",
                    )
                with Vertical(classes="form-field"):
                    yield Label("  分級:")
                    yield Select(
                        [("全部", 0), ("一般向", 1), ("R18", 2)],
                        value=0, id="level",
                    )

            with Horizontal(classes="form-row"):
                with Vertical(classes="form-field"):
                    yield Label("  翻譯:")
                    yield Select(
                        [("全部", 0), ("GPT", 1), ("Sakura", 2)],
                        value=0, id="translate",
                    )
                with Vertical(classes="form-field"):
                    yield Label("  排序:")
                    yield Select(
                        [("更新", 0), ("點擊", 1), ("相關", 2)],
                        value=0, id="sort",
                    )

            yield Static("")
            yield Label("  進階篩選（留空表示不限）:")

            with Horizontal(classes="form-row"):
                with Vertical(classes="form-field"):
                    yield Label("  最低留言數:")
                    yield Input(placeholder="例: 10", id="min-comments")
                with Vertical(classes="form-field"):
                    yield Label("  每頁筆數:")
                    yield Input(value="20", id="page-size")

            yield Static("")
            with Center():
                yield Button("開始搜尋", variant="primary", id="btn-search")

        yield Footer()

    def on_button_pressed(self, event: Button.Pressed):
        if event.button.id == "btn-search":
            self._do_search()

    def _parse_int(self, input_id: str) -> int | None:
        val = self.query_one(f"#{input_id}", Input).value.strip()
        if not val:
            return None
        try:
            return int(val)
        except ValueError:
            return None

    def _do_search(self):
        params = {
            "query": self.query_one("#query", Input).value.strip(),
            "provider": ",".join(self.query_one("#provider", SelectionList).selected),
            "novel_type": self.query_one("#novel-type", Select).value,
            "level": self.query_one("#level", Select).value,
            "translate": self.query_one("#translate", Select).value,
            "sort": self.query_one("#sort", Select).value,
        }

        min_c = self._parse_int("min-comments")
        page_size = self._parse_int("page-size") or 20
        if min_c is not None:
            params["min_comments"] = min_c
        params["page_size"] = page_size

        self.app.push_screen(SearchScreen(self.api, params, self.cache_dir))

    def action_go_back(self):
        self.app.pop_screen()


# ── 搜尋結果列表頁 ──

class SearchScreen(NovelListScreen):
    def __init__(self, api: NoveliaAPI, search_params: dict,
                 cache_dir: str = "./cache"):
        super().__init__(api, title="小說搜尋")
        self.min_comments = search_params.pop("min_comments", None)
        self.search_params = search_params
        self._cache_dir = cache_dir

    def _setup_columns(self, table: DataTable):
        table.add_columns(" ", "標題", "章數", "留言", "更新時間", "標籤")

    def _load_data(self):
        status = self.query_one("#status-bar", Label)
        status.update("  載入中...")
        self.run_worker(self._load_list_thread, thread=True)

    def _load_list_thread(self):
        """第一階段：取得列表，立即顯示。"""
        from search import search_novels
        try:
            items, total_pages = search_novels(
                self.api,
                page=self.current_page,
                **self.search_params,
            )
            self.app.call_from_thread(self._on_list_ready, items, total_pages)
        except PermissionError as e:
            self.app.call_from_thread(
                self.query_one("#status-bar", Label).update, f"  錯誤: {e}"
            )
        except Exception as e:
            self.app.call_from_thread(
                self.query_one("#status-bar", Label).update, f"  錯誤: {e}"
            )

    def _on_list_ready(self, items, total_pages):
        """列表到手，先顯示，再背景補留言數。"""
        self._items_original = list(items)
        self.total_pages = total_pages
        self._apply_sort()
        self._refresh_table()
        self.run_worker(self._enrich_thread, thread=True)

    def _enrich_thread(self):
        """第二階段：背景逐筆補留言數（含快取）。"""
        from search import enrich_comment_count, _load_comment_cache, _save_comment_cache
        cache = _load_comment_cache(self._cache_dir)
        items = self._items_original
        total = len(items)
        for i, item in enumerate(items):
            if item.get("commentCount") != "...":
                continue
            enrich_comment_count(self.api, item, cache=cache)
            # 留言數篩選
            if self.min_comments is not None and item["commentCount"] < self.min_comments:
                item["_hidden"] = True
            self.app.call_from_thread(self._on_enrich_update, i + 1, total)
        _save_comment_cache(self._cache_dir, cache)

    def _on_enrich_update(self, current, total):
        # 過濾掉被隱藏的項目
        self._items_original = [i for i in self._items_original if not i.get("_hidden")]
        self._apply_sort()
        self._refresh_table()
        status = self.query_one("#status-bar", Label)
        sort_name = self.SORT_MODES[self._sort_index][0]
        if current < total:
            status.update(
                f"  第 {self.current_page + 1} 頁 / 共 {self.total_pages} 頁"
                f"    共 {len(self.items)} 筆"
                f"    排序: {sort_name}"
                f"    留言載入中 {current}/{total}"
            )

    TITLE_WIDTH = 140
    KEYWORDS_WIDTH = 50

    def _get_row_data(self, item: dict) -> tuple:
        title = self._get_display_title(item)
        title = truncate_to_width(title, self.TITLE_WIDTH)
        total = item.get("total", 0)
        comments = item.get("commentCount", 0)
        update_at = item.get("updateAt", 0)
        date_str = _time.strftime("%Y-%m-%d", _time.localtime(update_at)) if update_at else ""
        keywords = ", ".join(dict.fromkeys(normalize_tag(k) for k in item.get("keywords", [])))
        keywords = truncate_to_width(normalize_for_table(keywords), self.KEYWORDS_WIDTH)
        return (title, str(total), str(comments), date_str, keywords)


# ── 推薦統計列表頁 ──

class RecommendScreen(NovelListScreen):
    """三執行緒並行：掃描論壇 / 載入小說資訊 / 使用者操作列表。"""

    BINDINGS = NovelListScreen.BINDINGS + [
        Binding("f", "refresh_nearby", "重載附近小說資訊"),
        Binding("w", "cycle_type_filter", "篩選狀態"),
    ]

    TYPE_FILTERS = [
        ("全部", None),
        ("連載", "连载中"),
        ("完結", "已完结"),
        ("短篇", "短篇"),
    ]

    def __init__(self, api: NoveliaAPI, cache_dir: str, full_scan: bool = False):
        super().__init__(api, title="論壇推薦統計")
        self._cache_dir = cache_dir
        self._full_scan = full_scan
        self._cancel_event = threading.Event()
        # 掃描統計（由 scan 執行緒寫入，主執行緒讀取）
        self._stats: dict[tuple[str, str], dict] = {}
        self._stats_lock = threading.Lock()
        # 小說資訊並行載入
        self._novel_cache: dict[str, dict] = {}
        self._novel_cache_lock = threading.Lock()
        self._seen_novels: set[tuple[str, str]] = set()
        self._enrich_queue: queue.PriorityQueue[tuple[int, str, str]] = None  # type: ignore
        self._scan_done = threading.Event()
        self._enrich_done = threading.Event()
        self._article_stats: dict[str, dict] = {}
        self._scan_article_count = 0
        self._enrich_count = [0, 0]  # [completed, total_queued]
        self._fail_cache: dict[str, int] = {}
        self._scan_status_msg = ""
        self._type_filter_index = 0

    KEYWORD_WIDTH = 50
    TITLE_WIDTH = 140
    PAGE_SIZE = 100

    def _setup_columns(self, table: DataTable):
        table.add_columns(" ", "標題", "狀態", "最後更新", "被提到時間", "總提到", "小說留言數", "快取時間", "標籤")

    def _load_data(self):
        from recommend import (load_novel_info_cache, load_stats_cache,
                               build_stats_from_article_stats, load_fail_cache)

        self._enrich_queue = queue.PriorityQueue()
        self._novel_cache = load_novel_info_cache(self._cache_dir)
        self._fail_cache = load_fail_cache(self._cache_dir)
        _required_keys = {"title", "keywords", "novel_comment_count", "attentions", "type", "last_updated_at"}
        self._seen_novels = set(
            tuple(k.split("/", 1)) for k, v in self._novel_cache.items()
            if "/" in k and _required_keys.issubset(v)
        )

        # 載入 per-article 統計快取 → 立即顯示列表
        self._article_stats = load_stats_cache(self._cache_dir)
        if self._article_stats:
            with self._stats_lock:
                self._stats = build_stats_from_article_stats(self._article_stats)
                # 將已知小說加入 enrich 佇列（依推薦次數高→低）
                for key in self._stats.keys():
                    if key not in self._seen_novels:
                        self._seen_novels.add(key)
                        self._enrich_count[1] += 1
                        total = self._stats[key]["total_count"]
                        self._enrich_queue.put((-total, key[0], key[1]))
            self._rebuild_items()

        # 啟動兩個背景執行緒
        self.run_worker(self._scan_worker, thread=True)
        self.run_worker(self._enrich_worker, thread=True)

    # ── 執行緒 1：掃描論壇 ──

    def _scan_worker(self):
        from recommend import (scan_forum_incremental, compute_entry_links,
                               save_stats_cache, build_stats_from_article_stats)

        changed = False

        def on_progress(current, total, msg):
            self._scan_status_msg = msg
            self.app.call_from_thread(self._update_status_bar)

        def on_article(entry, is_cached):
            nonlocal changed
            aid = entry["article"]["id"]
            update_at = entry.get("updateAt", 0)
            self._scan_article_count += 1

            # 統計快取命中 → 跳過
            cached = self._article_stats.get(aid)
            if cached and cached.get("updateAt") == update_at:
                self.app.call_from_thread(self._update_status_bar)
                return

            # 新文章或已更新 → 計算連結並更新快取
            changed = True
            links = compute_entry_links(entry)
            self._article_stats[aid] = {
                "updateAt": update_at,
                "title": links["title"],
                "article_links": links["article_links"],
                "comment_links": links["comment_links"],
            }

            with self._stats_lock:
                self._stats = build_stats_from_article_stats(self._article_stats)
                for key in self._stats.keys():
                    if key not in self._seen_novels:
                        self._seen_novels.add(key)
                        self._enrich_count[1] += 1
                        total = self._stats[key]["total_count"]
                        self._enrich_queue.put((-total, key[0], key[1]))
            save_stats_cache(self._cache_dir, self._article_stats)
            self.app.call_from_thread(self._rebuild_items)

        try:
            forum_data = scan_forum_incremental(
                self.api, self._cache_dir,
                force_refresh=False,
                full_scan=self._full_scan,
                on_progress=on_progress,
                on_article=on_article,
                cancel_check=lambda: self._cancel_event.is_set(),
            )

            # 清理已刪除的文章
            current_ids = {e["article"]["id"] for e in forum_data}
            deleted = [aid for aid in list(self._article_stats.keys())
                       if aid not in current_ids]
            if deleted:
                for aid in deleted:
                    del self._article_stats[aid]
                with self._stats_lock:
                    self._stats = build_stats_from_article_stats(self._article_stats)
                save_stats_cache(self._cache_dir, self._article_stats)
                self.app.call_from_thread(self._rebuild_items)

        except Exception as e:
            log.exception("論壇掃描失敗")
            self.app.call_from_thread(
                self.notify, f"掃描錯誤: {e}", severity="error"
            )
        finally:
            self._scan_done.set()
            self.app.call_from_thread(self._update_status_bar)

    # ── 執行緒 2：載入小說資訊 ──

    def _enrich_worker(self):
        from recommend import fetch_novel_info, save_novel_info_cache, save_fail_cache

        max_retries = 5
        required_keys = {"title", "keywords", "novel_comment_count", "attentions", "type", "last_updated_at"}

        while not self._cancel_event.is_set():
            try:
                _priority, provider, novel_id = self._enrich_queue.get(timeout=0.5)
            except queue.Empty:
                if self._scan_done.is_set() and self._enrich_queue.empty():
                    break
                continue

            key = f"{provider}/{novel_id}"
            with self._novel_cache_lock:
                cached_info = self._novel_cache.get(key)
                if cached_info and required_keys.issubset(cached_info):
                    self._enrich_count[0] += 1
                    self._enrich_queue.task_done()
                    self.app.call_from_thread(self._rebuild_items)
                    continue

            if self._fail_cache.get(key, 0) >= max_retries:
                self._enrich_count[0] += 1
                self._enrich_queue.task_done()
                continue

            info = fetch_novel_info(self.api, provider, novel_id)
            if info:
                with self._novel_cache_lock:
                    self._novel_cache[key] = info
                    save_novel_info_cache(self._cache_dir, self._novel_cache)
                self._fail_cache.pop(key, None)
            else:
                self._fail_cache[key] = self._fail_cache.get(key, 0) + 1
                save_fail_cache(self._cache_dir, self._fail_cache)
            self._enrich_count[0] += 1
            self._enrich_queue.task_done()
            self.app.call_from_thread(self._rebuild_items)

        self._enrich_done.set()
        self.app.call_from_thread(self._update_status_bar)

    # ── 主執行緒：更新 UI ──

    def _rebuild_items(self):
        """從 stats + novel_cache 重建列表資料並刷新表格。"""
        with self._stats_lock:
            stats_snapshot = dict(self._stats)

        results = []
        for (provider, novel_id), val in stats_snapshot.items():
            key = f"{provider}/{novel_id}"
            with self._novel_cache_lock:
                cached = self._novel_cache.get(key)
            if cached:
                title = cached.get("title", key)
                keywords = merged_keywords(cached)
                novel_comment_count = cached.get("novel_comment_count", 0)
                attentions = cached.get("attentions", [])
                novel_type = cached.get("type", "")
                last_updated_at = cached.get("last_updated_at", 0)
                cached_at = cached.get("cached_at", 0)
            else:
                title = key
                keywords = []
                novel_comment_count = 0
                attentions = []
                novel_type = ""
                last_updated_at = 0
                cached_at = 0

            results.append({
                "provider": provider,
                "novel_id": novel_id,
                "title": title,
                "total_count": val["total_count"],
                "article_count": val["article_count"],
                "comment_count": val["comment_count"],
                "novel_comment_count": novel_comment_count,
                "last_mentioned_at": val.get("last_mentioned_at", 0),
                "link": f"https://n.novelia.cc/novel/{provider}/{novel_id}",
                "keywords": keywords,
                "attentions": attentions,
                "novel_type": novel_type,
                "last_updated_at": last_updated_at,
                "cached_at": cached_at,
            })

        results.sort(key=lambda x: x["total_count"], reverse=True)
        self._items_original = results
        self._apply_sort()
        self._refresh_table()
        self._update_status_bar()

    def _get_filtered_items(self):
        """回傳過濾後的 (原始索引, item) 列表。"""
        filter_lower = self.filter_text.lower()
        type_filter = self.TYPE_FILTERS[self._type_filter_index][1]
        result = []
        for i, item in enumerate(self.items):
            if filter_lower and filter_lower not in self._get_display_title(item).lower():
                continue
            if self._tag_filter:
                item_tags = {normalize_tag(t) for t in item.get("keywords") or []}
                if not all(group & item_tags for group in self._tag_filter):
                    continue
            if type_filter and item.get("novel_type", "") != type_filter:
                continue
            result.append((i, item))
        return result

    def _update_total_pages(self):
        filtered = self._get_filtered_items()
        self.total_pages = max(1, -(-len(filtered) // self.PAGE_SIZE))
        if self.current_page >= self.total_pages:
            self.current_page = max(0, self.total_pages - 1)

    def _refresh_table(self):
        filtered = self._get_filtered_items()
        self.total_pages = max(1, -(-len(filtered) // self.PAGE_SIZE))
        if self.current_page >= self.total_pages:
            self.current_page = max(0, self.total_pages - 1)

        start = self.current_page * self.PAGE_SIZE
        end = start + self.PAGE_SIZE
        page_items = filtered[start:end]

        table = self.query_one("#novel-table", DataTable)
        prev_cursor = table.cursor_row if table.row_count > 0 else 0
        table.clear()
        for i, item in page_items:
            mark = "*" if i in self.marked else " "
            row_data = self._get_row_data(item)
            if self._is_r18(item):
                row_data = tuple(
                    Text(str(cell), style="bold magenta") for cell in row_data
                )
                mark = Text(mark, style="bold magenta")
            table.add_row(mark, *row_data, key=str(i))
        if table.row_count > 0:
            table.move_cursor(row=min(prev_cursor, table.row_count - 1))
        self._update_status_bar()

    def action_prev_page(self):
        if self.current_page > 0:
            self.current_page -= 1
            self._refresh_table()

    def action_next_page(self):
        if self.current_page + 1 < self.total_pages:
            self.current_page += 1
            self._refresh_table()

    def _update_status_bar(self):
        sort_name = self.SORT_MODES[self._sort_index][0]
        parts = [
            f"  第 {self.current_page + 1}/{self.total_pages} 頁",
            f"共 {len(self.items)} 筆",
            f"排序: {sort_name}",
        ]

        if not self._scan_done.is_set():
            parts.append(f"掃描: {self._scan_status_msg}")
        else:
            parts.append(f"掃描完成（{self._scan_article_count} 篇）")

        if not self._enrich_done.is_set() and self._enrich_count[1] > 0:
            parts.append(f"小說資訊: {self._enrich_count[0]}/{self._enrich_count[1]}")
        elif self._enrich_done.is_set():
            parts.append("小說資訊載入完成")

        if self._tag_filter:
            parts.append(f"標籤篩選: {len(self._tag_filter)} 組")

        type_name = self.TYPE_FILTERS[self._type_filter_index][0]
        if type_name != "全部":
            parts.append(f"狀態: {type_name}")

        status = self.query_one("#status-bar", Label)
        status.update("    ".join(parts))

    def _get_display_title(self, item: dict) -> str:
        title = item.get("title", "")
        title = " ".join(title.split())
        return normalize_for_table(_get_s2twp().convert(title))

    def _get_row_data(self, item: dict) -> tuple:
        title = self._get_display_title(item)
        title = truncate_to_width(title, self.TITLE_WIDTH)
        keywords = ", ".join(dict.fromkeys(normalize_tag(k) for k in item.get("keywords") or []))
        keywords = truncate_to_width(normalize_for_table(keywords), self.KEYWORD_WIDTH)
        novel_type = item.get("novel_type", "")
        if novel_type == "已完结":
            status = "完結"
        elif novel_type == "连载中":
            status = "連載"
        elif novel_type == "短篇":
            status = "短篇"
        else:
            status = ""
        last_updated_at = item.get("last_updated_at", 0)
        if last_updated_at:
            updated_str = datetime.datetime.fromtimestamp(last_updated_at).strftime("%Y-%m-%d")
        else:
            updated_str = ""
        last_mentioned_at = item.get("last_mentioned_at", 0)
        if last_mentioned_at:
            mentioned_str = datetime.datetime.fromtimestamp(last_mentioned_at).strftime("%Y-%m-%d")
        else:
            mentioned_str = ""
        cached_at = item.get("cached_at", 0)
        if cached_at:
            cached_str = datetime.datetime.fromtimestamp(cached_at).strftime("%Y-%m-%d")
        else:
            cached_str = ""
        return (
            title,
            status,
            updated_str,
            mentioned_str,
            str(item.get("total_count", 0)),
            str(item.get("novel_comment_count", 0)),
            cached_str,
            keywords,
        )

    def _get_selected_item(self) -> dict | None:
        table = self.query_one("#novel-table", DataTable)
        if table.row_count == 0:
            return None
        cursor_key = list(table.rows.keys())[table.cursor_row]
        idx = int(cursor_key.value)
        if 0 <= idx < len(self.items):
            return self.items[idx]
        return None

    def on_data_table_row_selected(self, event: DataTable.RowSelected):
        self.action_open_in_browser()

    def action_cycle_type_filter(self):
        self._type_filter_index = (self._type_filter_index + 1) % len(self.TYPE_FILTERS)
        self.current_page = 0
        self._refresh_table()

    def action_refresh_nearby(self):
        """重新載入游標附近 ±5 筆小說資訊（快取 < 1 週則跳過），從最近的開始。"""
        table = self.query_one("#novel-table", DataTable)
        if table.row_count == 0:
            return
        cursor_row = table.cursor_row
        filtered = self._get_filtered_items()
        start = self.current_page * self.PAGE_SIZE
        page_items = filtered[start:start + self.PAGE_SIZE]
        if not page_items:
            return

        # 依距離游標由近到遠排序
        lo = max(0, cursor_row - 5)
        hi = min(len(page_items), cursor_row + 6)
        indices = list(range(lo, hi))
        indices.sort(key=lambda x: abs(x - cursor_row))

        one_week = 7 * 24 * 3600
        now = int(_time.time())
        to_refresh = []
        for idx in indices:
            _i, item = page_items[idx]
            cached_at = item.get("cached_at", 0)
            if cached_at and (now - cached_at) < one_week:
                continue
            provider = item.get("provider", "")
            novel_id = item.get("novel_id", "")
            if provider and novel_id:
                to_refresh.append((provider, novel_id))

        if not to_refresh:
            self.notify("附近小說快取皆為最新（< 1 週）")
            return

        self.notify(f"重新載入 {len(to_refresh)} 筆小說資訊...")

        def _do_refresh():
            from recommend import fetch_novel_info, save_novel_info_cache
            for provider, novel_id in to_refresh:
                if self._cancel_event.is_set():
                    break
                info = fetch_novel_info(self.api, provider, novel_id)
                if info:
                    key = f"{provider}/{novel_id}"
                    with self._novel_cache_lock:
                        self._novel_cache[key] = info
                        save_novel_info_cache(self._cache_dir, self._novel_cache)
                    self.app.call_from_thread(self._rebuild_items)
            self.app.call_from_thread(
                self.notify, f"重新載入完成（{len(to_refresh)} 筆）"
            )

        threading.Thread(target=_do_refresh, daemon=True).start()

    def action_cancel_filter_or_back(self):
        if self._filtering:
            self._filtering = False
            filter_input = self.query_one("#filter-input", Input)
            filter_input.display = False
            filter_input.value = ""
            self.filter_text = ""
            self._refresh_table()
            self.query_one("#novel-table", DataTable).focus()
        else:
            self._cancel_event.set()
            self.app.pop_screen()

    def on_unmount(self):
        self._cancel_event.set()


# ── 個人化推薦列表頁 ──

class AutoRecommendScreen(NovelListScreen):
    """依閱讀紀錄與收藏的口味，為論壇推薦快取中的小說評分排序。

    兩個背景執行緒：
      * _prepare_worker —— 讀快取組出候選池、抓使用者的閱讀紀錄與收藏、
        算出口味畫像後評分。
      * _rating_worker —— 為分數最高的前幾百筆補抓原站評價（points），
        補到的部分會即時重算分數。
    """

    BINDINGS = NovelListScreen.BINDINGS + [
        Binding("w", "cycle_type_filter", "篩選狀態"),
        Binding("e", "cycle_exclude", "切換排除"),
        Binding("u", "refresh_profile", "重抓閱讀紀錄"),
    ]

    SORT_MODES = [("推薦分數", "score")] + NovelListScreen.SORT_MODES[1:]

    TYPE_FILTERS = [
        ("全部", None),
        ("連載", "连载中"),
        ("完結", "已完结"),
        ("短篇", "短篇"),
    ]

    # 已讀過、已收藏或已加書籤的作品沒有再推薦的必要，預設排除
    EXCLUDE_MODES = [
        ("已讀/收藏/書籤/追蹤", "all"),
        ("僅收藏與書籤", "saved"),
        ("不排除", "none"),
    ]

    MATCH_TAG_WIDTH = 40
    KEYWORD_WIDTH = 50
    TITLE_WIDTH = 110
    PAGE_SIZE = 100
    # 補抓評價的筆數上限（每筆 2 次請求，抓太多會等很久）
    RATING_FETCH_LIMIT = 200

    def __init__(self, api: NoveliaAPI, cache_dir: str):
        super().__init__(api, title="個人化推薦")
        self._cache_dir = cache_dir
        self._cancel_event = threading.Event()
        self._pool: list[dict] = []
        self._pool_by_key: dict[str, dict] = {}
        self._novel_info: dict[str, dict] = {}
        self._profile: dict = {}
        self._bookmarks: list[dict] = []
        self._bookmark_path = get_bookmark_path()
        self._tracked_keys: set[str] = set()
        self._scored: list[dict] = []
        self._state_lock = threading.Lock()
        self._scored_once = threading.Event()
        self._prepare_done = threading.Event()
        self._rating_done = threading.Event()
        self._prepare_status = "載入快取中..."
        self._rating_status = ""
        self._type_filter_index = 0
        self._exclude_index = 0

    def _setup_columns(self, table: DataTable):
        table.add_columns(" ", "標題", "分數", "狀態", "最後更新",
                          "總提到", "小說留言數", "評價", "命中標籤")

    def _load_data(self):
        self.run_worker(self._prepare_worker, thread=True)
        self.run_worker(self._rating_worker, thread=True)

    # ── 執行緒 1：組候選池 + 口味畫像 ──

    def _build_profile(self, user_novels: dict):
        """用目前手上的資料重算口味畫像。"""
        from personalize import build_taste_profile
        with self._state_lock:
            novel_info = dict(self._novel_info)
        self._profile = build_taste_profile(
            user_novels, bookmarks=self._bookmarks, novel_info=novel_info,
            normalize=normalize_tag,
        )

    def _prepare_worker(self, force_profile: bool = False):
        from recommend import build_candidate_pool, load_novel_info_cache
        from personalize import (fetch_user_novels, is_profile_stale,
                                 load_user_novels, novel_key, parse_bookmarks,
                                 save_user_novels)

        try:
            if not self._pool:
                novel_info = load_novel_info_cache(self._cache_dir)
                pool = [c for c in build_candidate_pool(
                    self._cache_dir, novel_cache=novel_info) if c.get("enriched")]
                with self._state_lock:
                    self._novel_info = novel_info
                    self._pool = pool
                    self._pool_by_key = {novel_key(c): c for c in pool}

            # 追蹤清單與書籤每次都重讀，按 u 就能反映剛加的項目
            self._tracked_keys = {
                f"{t['provider']}/{t['novel_id']}" for t in load_tracking()
            }
            self._bookmarks = parse_bookmarks(self._bookmark_path)

            user_novels = load_user_novels(self._cache_dir)
            stale = force_profile or is_profile_stale(user_novels)

            # 先用既有快取算一輪，使用者不用等網路。即使完全沒有口味資料也要算，
            # 相似度一律是 0，列表會退化成「人氣 + 新鮮度」的排序
            self._build_profile(user_novels)
            self._prepare_status = "更新閱讀紀錄中..." if stale else ""
            self._rescore()

            if stale:
                def on_progress(msg):
                    self._prepare_status = msg
                    self.app.call_from_thread(self._update_status_bar)

                user_novels = fetch_user_novels(self.api, on_progress=on_progress)
                save_user_novels(self._cache_dir, user_novels)
                self._build_profile(user_novels)
                self._rescore()

            # 書籤只有連結，標籤查不到的要補抓才能算進口味
            self._resolve_bookmarks(user_novels)

            if not self._profile.get("tag_weights"):
                self.app.call_from_thread(
                    self.notify, "閱讀紀錄、收藏與書籤都是空的，無法建立口味畫像",
                    severity="warning",
                )
        except Exception as e:
            log.exception("個人化推薦準備失敗")
            self.app.call_from_thread(
                self.notify, f"讀取閱讀紀錄失敗: {e}", severity="error"
            )
        finally:
            self._prepare_status = ""
            self._prepare_done.set()
            self.app.call_from_thread(self._update_status_bar)

    def _resolve_bookmarks(self, user_novels: dict):
        """為查不到標籤的書籤補抓小說資訊，抓完重算口味畫像。"""
        from recommend import fetch_novel_info, save_novel_info_cache

        pending = list(self._profile.get("unresolved_bookmarks") or [])
        if not pending:
            return

        fetched = 0
        for i, key in enumerate(pending):
            if self._cancel_event.is_set():
                break
            self._prepare_status = f"書籤資訊 {i + 1}/{len(pending)}"
            self.app.call_from_thread(self._update_status_bar)
            provider, novel_id = key.split("/", 1)
            info = fetch_novel_info(self.api, provider, novel_id)
            if not info:
                continue
            with self._state_lock:
                self._novel_info[key] = info
                save_novel_info_cache(self._cache_dir, self._novel_info)
            fetched += 1

        if fetched:
            self._build_profile(user_novels)
            self._rescore()

    # ── 執行緒 2：補抓原站評價 ──

    def _rating_worker(self):
        from personalize import novel_key
        from recommend import fetch_novel_info, save_novel_info_cache

        # 等第一輪評分出爐才知道要補哪幾筆
        while not self._scored_once.wait(timeout=0.5):
            if self._cancel_event.is_set():
                self._rating_done.set()
                return

        with self._state_lock:
            targets = [novel_key(c) for c in self._scored
                       if not c.get("has_rating")][:self.RATING_FETCH_LIMIT]

        if not targets:
            self._rating_done.set()
            self.app.call_from_thread(self._update_status_bar)
            return

        for i, key in enumerate(targets):
            if self._cancel_event.is_set():
                break
            provider, novel_id = key.split("/", 1)
            info = fetch_novel_info(self.api, provider, novel_id)
            if info:
                # 書籤補抓那邊也會寫這份快取，共用同一個 dict 才不會互相覆蓋
                with self._state_lock:
                    self._novel_info[key] = info
                    save_novel_info_cache(self._cache_dir, self._novel_info)
                    cand = self._pool_by_key.get(key)
                    if cand:
                        cand["points"] = info.get("points", 0)
                        cand["visited"] = info.get("visited", 0)
                        cand["has_rating"] = True
                        cand["novel_comment_count"] = info.get("novel_comment_count", 0)
                        cand["last_updated_at"] = info.get("last_updated_at", 0)
                        cand["cached_at"] = info.get("cached_at", 0)
            self._rating_status = f"評價 {i + 1}/{len(targets)}"
            # 每筆都重算全部候選太浪費，累積一批再更新
            if (i + 1) % 20 == 0:
                self._rescore()
            else:
                self.app.call_from_thread(self._update_status_bar)

        self._rescore()
        self._rating_done.set()
        self.app.call_from_thread(self._update_status_bar)

    # ── 評分 ──

    def _excluded_keys(self) -> set[str]:
        """依目前排除模式算出要略過的小說。"""
        mode = self.EXCLUDE_MODES[self._exclude_index][1]
        seen = self._profile.get("seen", {})
        if mode == "none":
            return set()
        if mode == "saved":
            return {k for k, kind in seen.items()
                    if kind in ("favorite", "bookmark")}
        return set(seen) | self._tracked_keys

    def _rescore(self):
        """在背景執行緒重算分數，算完才請主執行緒更新表格。"""
        from personalize import novel_key, score_candidates

        with self._state_lock:
            pool = list(self._pool)
        excluded = self._excluded_keys()
        candidates = [c for c in pool if novel_key(c) not in excluded]
        score_candidates(candidates, self._profile, normalize=normalize_tag)

        with self._state_lock:
            self._scored = candidates
        self._scored_once.set()
        self.app.call_from_thread(self._apply_scored)

    def _apply_scored(self):
        with self._state_lock:
            self._items_original = list(self._scored)
        self._apply_sort()
        self._refresh_table()

    # ── 表格 ──

    def _get_filtered_items(self):
        """回傳過濾後的 (原始索引, item) 列表。"""
        filter_lower = self.filter_text.lower()
        type_filter = self.TYPE_FILTERS[self._type_filter_index][1]
        result = []
        for i, item in enumerate(self.items):
            if filter_lower and filter_lower not in self._get_display_title(item).lower():
                continue
            if self._tag_filter:
                item_tags = {normalize_tag(t) for t in item.get("keywords") or []}
                if not all(group & item_tags for group in self._tag_filter):
                    continue
            if type_filter and item.get("novel_type", "") != type_filter:
                continue
            result.append((i, item))
        return result

    def _refresh_table(self):
        filtered = self._get_filtered_items()
        self.total_pages = max(1, -(-len(filtered) // self.PAGE_SIZE))
        if self.current_page >= self.total_pages:
            self.current_page = max(0, self.total_pages - 1)

        start = self.current_page * self.PAGE_SIZE
        page_items = filtered[start:start + self.PAGE_SIZE]

        table = self.query_one("#novel-table", DataTable)
        prev_cursor = table.cursor_row if table.row_count > 0 else 0
        table.clear()
        for i, item in page_items:
            mark = "*" if i in self.marked else " "
            row_data = self._get_row_data(item)
            if self._is_r18(item):
                row_data = tuple(
                    Text(str(cell), style="bold magenta") for cell in row_data
                )
                mark = Text(mark, style="bold magenta")
            table.add_row(mark, *row_data, key=str(i))
        if table.row_count > 0:
            table.move_cursor(row=min(prev_cursor, table.row_count - 1))
        self._update_status_bar()

    def action_prev_page(self):
        if self.current_page > 0:
            self.current_page -= 1
            self._refresh_table()

    def action_next_page(self):
        if self.current_page + 1 < self.total_pages:
            self.current_page += 1
            self._refresh_table()

    def _update_status_bar(self):
        parts = [
            f"  第 {self.current_page + 1}/{self.total_pages} 頁",
            f"共 {len(self.items)} 筆",
            f"排序: {self.SORT_MODES[self._sort_index][0]}",
        ]

        if self._prepare_status:
            parts.append(self._prepare_status)
        elif self._profile:
            parts.append(
                f"口味: 收藏 {self._profile.get('favorite_count', 0)}"
                f" + 紀錄 {self._profile.get('history_count', 0)}"
                f" + 書籤 {self._profile.get('bookmark_count', 0)}"
            )

        if self._rating_status:
            if self._rating_done.is_set():
                parts.append("評價補齊完成")
            else:
                parts.append(self._rating_status)

        parts.append(f"排除: {self.EXCLUDE_MODES[self._exclude_index][0]}")

        if self._tag_filter:
            parts.append(f"標籤篩選: {len(self._tag_filter)} 組")
        type_name = self.TYPE_FILTERS[self._type_filter_index][0]
        if type_name != "全部":
            parts.append(f"狀態: {type_name}")

        self.query_one("#status-bar", Label).update("    ".join(parts))

    def _get_display_title(self, item: dict) -> str:
        title = " ".join(item.get("title", "").split())
        return normalize_for_table(_get_s2twp().convert(title))

    def _get_row_data(self, item: dict) -> tuple:
        title = truncate_to_width(self._get_display_title(item), self.TITLE_WIDTH)
        match_tags = ", ".join(item.get("match_tags") or [])
        match_tags = truncate_to_width(
            normalize_for_table(match_tags), self.MATCH_TAG_WIDTH)
        novel_type = item.get("novel_type", "")
        status = {"已完结": "完結", "连载中": "連載", "短篇": "短篇"}.get(novel_type, "")
        last_updated_at = item.get("last_updated_at", 0)
        updated_str = (datetime.datetime.fromtimestamp(last_updated_at)
                       .strftime("%Y-%m-%d") if last_updated_at else "")
        return (
            title,
            f"{item.get('score', 0):.1f}",
            status,
            updated_str,
            str(item.get("total_count", 0)),
            str(item.get("novel_comment_count", 0)),
            str(item.get("points", 0)) if item.get("has_rating") else "-",
            match_tags,
        )

    def _get_selected_item(self) -> dict | None:
        table = self.query_one("#novel-table", DataTable)
        if table.row_count == 0:
            return None
        idx = int(list(table.rows.keys())[table.cursor_row].value)
        if 0 <= idx < len(self.items):
            return self.items[idx]
        return None

    def on_data_table_row_selected(self, event: DataTable.RowSelected):
        self.action_open_in_browser()

    def action_cycle_type_filter(self):
        self._type_filter_index = (self._type_filter_index + 1) % len(self.TYPE_FILTERS)
        self.current_page = 0
        self._refresh_table()

    def action_cycle_exclude(self):
        self._exclude_index = (self._exclude_index + 1) % len(self.EXCLUDE_MODES)
        self.current_page = 0
        threading.Thread(target=self._rescore, daemon=True).start()

    def action_refresh_profile(self):
        """重抓閱讀紀錄與收藏（忽略快取的新鮮度）。"""
        if not self._prepare_done.is_set():
            self.notify("正在讀取閱讀紀錄，請稍候")
            return
        self._prepare_done.clear()
        self._prepare_status = "重抓閱讀紀錄中..."
        self._update_status_bar()
        self.run_worker(
            lambda: self._prepare_worker(force_profile=True), thread=True
        )

    def action_cancel_filter_or_back(self):
        if self._filtering:
            self._filtering = False
            filter_input = self.query_one("#filter-input", Input)
            filter_input.display = False
            filter_input.value = ""
            self.filter_text = ""
            self._refresh_table()
            self.query_one("#novel-table", DataTable).focus()
        else:
            self._cancel_event.set()
            self.app.pop_screen()

    def on_unmount(self):
        self._cancel_event.set()


# ── 追蹤清單頁 ──

class TrackingScreen(NovelListScreen):
    """顯示使用者追蹤的小說，自動更新過期快取。"""

    BINDINGS = NovelListScreen.BINDINGS + [
        Binding("d", "remove_tracking", "移除追蹤"),
        Binding("n", "toggle_no_refresh", "切換免更新"),
    ]

    KEYWORD_WIDTH = 50
    TITLE_WIDTH = 140
    PAGE_SIZE = 100

    def __init__(self, api: NoveliaAPI, cache_dir: str):
        super().__init__(api, title="追蹤清單")
        self._cache_dir = cache_dir
        self._cancel_event = threading.Event()
        self._novel_cache: dict[str, dict] = {}
        self._novel_cache_lock = threading.Lock()
        self._refresh_status = ""
        self._refresh_done = threading.Event()

    def _setup_columns(self, table: DataTable):
        table.add_columns(" ", "標題", "狀態", "最後更新", "追蹤日期", "標籤")

    def _load_data(self):
        from recommend import load_novel_info_cache
        self._novel_cache = load_novel_info_cache(self._cache_dir)
        self._rebuild_items()
        self.run_worker(self._refresh_worker, thread=True)

    def _rebuild_items(self):
        tracking = load_tracking()
        results = []
        for entry in tracking:
            provider = entry["provider"]
            novel_id = entry["novel_id"]
            key = f"{provider}/{novel_id}"
            with self._novel_cache_lock:
                cached = self._novel_cache.get(key)
            if cached:
                title = cached.get("title", key)
                keywords = merged_keywords(cached)
                attentions = cached.get("attentions", [])
                novel_type = cached.get("type", "")
                last_updated_at = cached.get("last_updated_at", 0)
            else:
                title = key
                keywords = []
                attentions = []
                novel_type = ""
                last_updated_at = 0

            results.append({
                "provider": provider,
                "novel_id": novel_id,
                "title": title,
                "novel_type": novel_type,
                "last_updated_at": last_updated_at,
                "tracked_at": entry.get("tracked_at", 0),
                "no_refresh": entry.get("no_refresh", False),
                "keywords": keywords,
                "attentions": attentions,
                "link": f"https://n.novelia.cc/novel/{provider}/{novel_id}",
            })

        results.sort(key=lambda x: x["last_updated_at"], reverse=True)
        self._items_original = results
        self._apply_sort()
        self._refresh_table()
        self._update_status_bar()

    def _refresh_worker(self):
        """背景更新快取超過一週的追蹤小說。"""
        from recommend import fetch_novel_info, save_novel_info_cache

        tracking = load_tracking()
        one_week = 7 * 24 * 3600
        now = int(_time.time())
        to_refresh = []
        for entry in tracking:
            if entry.get("no_refresh"):
                continue
            key = f"{entry['provider']}/{entry['novel_id']}"
            with self._novel_cache_lock:
                cached = self._novel_cache.get(key)
            cached_at = cached.get("cached_at", 0) if cached else 0
            if not cached or (now - cached_at) >= one_week:
                to_refresh.append((entry["provider"], entry["novel_id"]))

        for i, (provider, novel_id) in enumerate(to_refresh):
            if self._cancel_event.is_set():
                break
            self._refresh_status = f"更新 {i + 1}/{len(to_refresh)}"
            self.app.call_from_thread(self._update_status_bar)
            info = fetch_novel_info(self.api, provider, novel_id)
            if info:
                key = f"{provider}/{novel_id}"
                with self._novel_cache_lock:
                    self._novel_cache[key] = info
                    save_novel_info_cache(self._cache_dir, self._novel_cache)
                self.app.call_from_thread(self._rebuild_items)

        self._refresh_done.set()
        self.app.call_from_thread(self._update_status_bar)

    def _get_filtered_items(self):
        filter_lower = self.filter_text.lower()
        result = []
        for i, item in enumerate(self.items):
            if filter_lower and filter_lower not in self._get_display_title(item).lower():
                continue
            if self._tag_filter:
                item_tags = {normalize_tag(t) for t in item.get("keywords") or []}
                if not all(group & item_tags for group in self._tag_filter):
                    continue
            result.append((i, item))
        return result

    def _update_total_pages(self):
        filtered = self._get_filtered_items()
        self.total_pages = max(1, -(-len(filtered) // self.PAGE_SIZE))
        if self.current_page >= self.total_pages:
            self.current_page = max(0, self.total_pages - 1)

    def _refresh_table(self):
        filtered = self._get_filtered_items()
        self.total_pages = max(1, -(-len(filtered) // self.PAGE_SIZE))
        if self.current_page >= self.total_pages:
            self.current_page = max(0, self.total_pages - 1)

        start = self.current_page * self.PAGE_SIZE
        end = start + self.PAGE_SIZE
        page_items = filtered[start:end]

        table = self.query_one("#novel-table", DataTable)
        prev_cursor = table.cursor_row if table.row_count > 0 else 0
        table.clear()
        for i, item in page_items:
            mark = "N" if item.get("no_refresh") else " "
            row_data = self._get_row_data(item)
            if self._is_r18(item):
                row_data = tuple(
                    Text(str(cell), style="bold magenta") for cell in row_data
                )
                mark = Text(mark, style="bold magenta")
            table.add_row(mark, *row_data, key=str(i))
        if table.row_count > 0:
            table.move_cursor(row=min(prev_cursor, table.row_count - 1))
        self._update_status_bar()

    def _update_status_bar(self):
        parts = [
            f"  第 {self.current_page + 1}/{self.total_pages} 頁",
            f"共 {len(self.items)} 筆",
        ]
        if not self._refresh_done.is_set():
            if self._refresh_status:
                parts.append(self._refresh_status)
            else:
                parts.append("檢查更新中...")
        else:
            parts.append("更新完成")
        if self._tag_filter:
            parts.append(f"標籤篩選: {len(self._tag_filter)} 組")
        status = self.query_one("#status-bar", Label)
        status.update("    ".join(parts))

    def _get_display_title(self, item: dict) -> str:
        title = item.get("title", "")
        title = " ".join(title.split())
        return normalize_for_table(_get_s2twp().convert(title))

    def _get_row_data(self, item: dict) -> tuple:
        title = self._get_display_title(item)
        title = truncate_to_width(title, self.TITLE_WIDTH)
        keywords = ", ".join(dict.fromkeys(normalize_tag(k) for k in item.get("keywords") or []))
        keywords = truncate_to_width(normalize_for_table(keywords), self.KEYWORD_WIDTH)
        novel_type = item.get("novel_type", "")
        if novel_type == "已完结":
            status = "完結"
        elif novel_type == "连载中":
            status = "連載"
        elif novel_type == "短篇":
            status = "短篇"
        else:
            status = ""
        last_updated_at = item.get("last_updated_at", 0)
        updated_str = datetime.datetime.fromtimestamp(last_updated_at).strftime("%Y-%m-%d") if last_updated_at else ""
        tracked_at = item.get("tracked_at", 0)
        tracked_str = datetime.datetime.fromtimestamp(tracked_at).strftime("%Y-%m-%d") if tracked_at else ""
        return (
            title,
            status,
            updated_str,
            tracked_str,
            keywords,
        )

    def _get_selected_item(self) -> dict | None:
        table = self.query_one("#novel-table", DataTable)
        if table.row_count == 0:
            return None
        cursor_key = list(table.rows.keys())[table.cursor_row]
        idx = int(cursor_key.value)
        if 0 <= idx < len(self.items):
            return self.items[idx]
        return None

    def on_data_table_row_selected(self, event: DataTable.RowSelected):
        self.action_open_in_browser()

    def action_remove_tracking(self):
        """移除目前選取的小說追蹤。"""
        item = self._get_selected_item()
        if not item:
            return
        provider = item.get("provider", "")
        novel_id = item.get("novel_id", "")
        tracking = load_tracking()
        tracking = [t for t in tracking
                    if not (t["provider"] == provider and t["novel_id"] == novel_id)]
        save_tracking(tracking)
        self._rebuild_items()
        self.notify("已移除追蹤")

    def action_toggle_no_refresh(self):
        """切換目前選取小說的免更新標記。"""
        item = self._get_selected_item()
        if not item:
            return
        provider = item.get("provider", "")
        novel_id = item.get("novel_id", "")
        tracking = load_tracking()
        for t in tracking:
            if t["provider"] == provider and t["novel_id"] == novel_id:
                t["no_refresh"] = not t.get("no_refresh", False)
                status = "開啟" if t["no_refresh"] else "關閉"
                self.notify(f"免更新: {status}")
                break
        save_tracking(tracking)
        self._rebuild_items()

    def action_cancel_filter_or_back(self):
        if self._filtering:
            self._filtering = False
            filter_input = self.query_one("#filter-input", Input)
            filter_input.display = False
            filter_input.value = ""
            self.filter_text = ""
            self._refresh_table()
            self.query_one("#novel-table", DataTable).focus()
        else:
            self._cancel_event.set()
            self.app.pop_screen()

    def on_unmount(self):
        self._cancel_event.set()


# ── 主應用（含主選單） ──

class NoveliaApp(App):
    CSS = """
    #status-bar {
        height: 1;
        background: $primary-background;
        color: $text;
        padding: 0 1;
    }
    #filter-input {
        height: 3;
        margin: 0 1;
    }
    #detail-content {
        padding: 1 2;
    }
    #loading-status {
        padding: 1 2;
    }
    DataTable {
        height: 1fr;
    }
    #menu-title {
        text-style: bold;
        padding: 1 2;
    }
    #main-menu {
        height: auto;
        margin: 0 2;
    }
    #provider {
        height: 8;
        margin: 0 2;
    }
    #tag-list {
        height: auto;
        max-height: 80vh;
        margin: 0 2;
    }
    .form-title {
        text-style: bold;
        padding: 1 0;
    }
    .form-row {
        height: auto;
    }
    .form-field {
        width: 1fr;
        height: auto;
        padding: 0 1;
    }
    """

    TITLE = "Novelia Searcher"

    def on_key(self, event):
        # Ctrl+= (放大) / Ctrl+- (縮小) 調整終端字體大小
        # 終端送出的按鍵名稱不一定是 ctrl+equal，需要多種名稱都攔截
        key = event.key
        log.info(f"按鍵事件: key={key!r} character={event.character!r}")
        if key in ("ctrl+equal", "ctrl+plus_sign", "ctrl+=", "ctrl+shift+equal"):
            _change_console_font_size(2)
            self.refresh()
            event.prevent_default()
        elif key in ("ctrl+minus", "ctrl+hyphen_minus", "ctrl+-", "ctrl+underscore"):
            _change_console_font_size(-2)
            self.refresh()
            event.prevent_default()

    def __init__(self, api: NoveliaAPI, cache_dir: str = "./cache"):
        log.info("NoveliaApp.__init__ 開始")
        super().__init__()
        self.api = api
        self.cache_dir = cache_dir
        _init_s2twp()
        log.info("NoveliaApp.__init__ 完成")

    def compose(self) -> ComposeResult:
        log.info("NoveliaApp.compose 開始")
        yield Header()
        yield Static("\n  Novelia Searcher\n", id="menu-title")
        yield OptionList(
            Option("搜尋小說", id="search"),
            Option("追蹤清單", id="tracking"),
            Option("個人化推薦", id="auto-recommend"),
            Option("論壇推薦統計", id="recommend"),
            Option("論壇推薦統計（完整掃描）", id="recommend-full"),
            Option("離開", id="quit"),
            id="main-menu",
        )
        yield Footer()
        log.info("NoveliaApp.compose 完成")

    def on_mount(self):
        log.info("NoveliaApp.on_mount 觸發")

    def on_option_list_option_selected(self, event: OptionList.OptionSelected):
        log.info(f"選單選擇: {event.option.id}")
        option_id = event.option.id
        if option_id == "search":
            self.push_screen(SearchFormScreen(self.api, self.cache_dir))
        elif option_id == "auto-recommend":
            self.push_screen(AutoRecommendScreen(self.api, self.cache_dir))
        elif option_id == "tracking":
            self.push_screen(TrackingScreen(self.api, self.cache_dir))
        elif option_id == "recommend":
            self.push_screen(
                RecommendScreen(self.api, self.cache_dir)
            )
        elif option_id == "recommend-full":
            self.push_screen(
                RecommendScreen(self.api, self.cache_dir, full_scan=True)
            )
        elif option_id == "quit":
            self.exit()

