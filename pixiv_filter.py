"""Pixiv keyword filter desktop application."""

from __future__ import annotations

import html
import json
import queue
import shutil
import sys
import threading
import time
import traceback
import webbrowser
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Callable, Iterable
from urllib.parse import quote

import requests
import tkinter as tk
from tkinter import messagebox, simpledialog, ttk


APP_NAME = "Pixiv Filter"
MAX_SEEN_IDS = 1000
DEFAULT_BOOKMARK_THRESHOLD = 500
DEFAULT_SEARCH_PAGES = 1
DETAIL_REQUEST_INTERVAL_SECONDS = 1.5
RATE_LIMIT_BACKOFF_SECONDS = (5, 15, 30)


def app_directory() -> Path:
    return Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent


BASE_DIR = app_directory()
CONFIG_PATH = BASE_DIR / "config.json"
STATE_PATH = BASE_DIR / "seen_id.json"
RESULTS_PATH = BASE_DIR / "results.json"
REPORT_PATH = BASE_DIR / "pixiv_results.html"
ASSETS_DIR = BASE_DIR / "report_assets"


def atomic_write_text(path: Path, content: str) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(content, encoding="utf-8")
    temporary.replace(path)


@dataclass
class Settings:
    keyword: str = ""
    php_sessid: str = ""
    bookmark_threshold: int = DEFAULT_BOOKMARK_THRESHOLD
    search_start_page: int = DEFAULT_SEARCH_PAGES
    search_end_page: int = DEFAULT_SEARCH_PAGES
    enabled_keywords: list[str] | None = None
    keyword_groups: list[dict] | None = None
    seen_html_only_migrated: bool = True

    @classmethod
    def load(cls) -> "Settings":
        if not CONFIG_PATH.exists():
            return cls()
        try:
            raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            keyword = str(raw.get("keyword", ""))
            saved_enabled = raw.get("enabled_keywords")
            enabled_keywords = (
                [str(value) for value in saved_enabled]
                if isinstance(saved_enabled, list)
                else [line.strip() for line in keyword.splitlines() if line.strip()]
            )
            keyword_groups = raw.get("keyword_groups")
            if not isinstance(keyword_groups, list):
                keyword_groups = None
            return cls(
                keyword=keyword,
                php_sessid=str(raw.get("php_sessid", "")),
                bookmark_threshold=int(raw.get("bookmark_threshold", DEFAULT_BOOKMARK_THRESHOLD)),
                search_start_page=int(raw.get("search_start_page", 1)),
                search_end_page=int(raw.get("search_end_page", raw.get("search_pages", DEFAULT_SEARCH_PAGES))),
                enabled_keywords=enabled_keywords,
                keyword_groups=keyword_groups,
                seen_html_only_migrated=bool(raw.get("seen_html_only_migrated", False)),
            )
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            return cls()

    def save(self) -> None:
        atomic_write_text(CONFIG_PATH, json.dumps(asdict(self), ensure_ascii=False, indent=2))

    def keywords(self) -> list[str]:
        if self.keyword_groups is not None:
            active: list[str] = []
            for group in self.keyword_groups:
                if not isinstance(group, dict):
                    continue
                for item in group.get("keywords", []):
                    if not isinstance(item, dict) or not item.get("enabled", False):
                        continue
                    word = str(item.get("word", "")).strip()
                    if word and word not in active:
                        active.append(word)
            return active
        available = [line.strip() for line in self.keyword.splitlines() if line.strip()]
        if self.enabled_keywords is None:
            return list(dict.fromkeys(available))
        enabled = set(self.enabled_keywords)
        return list(dict.fromkeys(word for word in available if word in enabled))

    def pages(self) -> range:
        return range(self.search_start_page, self.search_end_page + 1)

    def mark_keyword_searched(self, keyword: str, searched_at: str) -> None:
        for group in self.keyword_groups or []:
            if not isinstance(group, dict):
                continue
            for item in group.get("keywords", []):
                if isinstance(item, dict) and str(item.get("word", "")).strip() == keyword:
                    item["last_searched_at"] = searched_at


def load_seen() -> dict[str, None]:
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            return {}
        return dict.fromkeys(str(work_id) for work_id in data)
    except (OSError, json.JSONDecodeError):
        return {}


def save_seen(seen: dict[str, None]) -> None:
    atomic_write_text(STATE_PATH, json.dumps(list(seen)[-MAX_SEEN_IDS:], ensure_ascii=False))


def migrate_seen_to_html_results(
    seen: dict[str, None], results: dict[str, dict]
) -> tuple[dict[str, None], int]:
    migrated = {work_id: None for work_id in seen if work_id in results}
    return migrated, len(seen) - len(migrated)


def load_results() -> dict[str, dict]:
    try:
        data = json.loads(RESULTS_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {str(key): value for key, value in data.items() if isinstance(value, dict)}
    except (OSError, json.JSONDecodeError):
        pass
    return {}


def save_results(results: dict[str, dict]) -> None:
    atomic_write_text(RESULTS_PATH, json.dumps(results, ensure_ascii=False, indent=2))


def parse_date(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return datetime.min.replace(tzinfo=timezone.utc)


def exceeds_bookmark_threshold(bookmark_count: int, threshold: int) -> bool:
    return bookmark_count > threshold


def is_ugoira(illust_type: object) -> bool:
    try:
        return int(illust_type) == 2
    except (TypeError, ValueError):
        return False


def normalized_page_count(value: object) -> int:
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return 1


def pixiv_search_url(keyword: str) -> str:
    encoded = quote(keyword.strip(), safe="")
    return f"https://www.pixiv.net/tags/{encoded}/artworks"


def format_last_searched_at(value: str) -> str:
    if not value:
        return "尚未執行過搜尋"
    try:
        searched_at = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if searched_at.tzinfo is not None:
            searched_at = searched_at.astimezone()
        return f"上次搜尋：{searched_at.strftime('%Y-%m-%d %H:%M:%S')}"
    except ValueError:
        return "尚未執行過搜尋"


class ToolTip:
    def __init__(self, widget: tk.Widget, text: Callable[[], str]) -> None:
        self.widget = widget
        self.text = text
        self.window: tk.Toplevel | None = None
        self.after_id: str | None = None
        widget.bind("<Enter>", self.schedule, add="+")
        widget.bind("<Leave>", self.hide, add="+")
        widget.bind("<ButtonPress>", self.hide, add="+")

    def schedule(self, _event: tk.Event | None = None) -> None:
        self.cancel()
        self.after_id = self.widget.after(450, self.show)

    def cancel(self) -> None:
        if self.after_id is not None:
            self.widget.after_cancel(self.after_id)
            self.after_id = None

    def show(self) -> None:
        self.after_id = None
        if self.window is not None or not self.widget.winfo_exists():
            return
        self.window = tk.Toplevel(self.widget)
        self.window.overrideredirect(True)
        self.window.attributes("-topmost", True)
        ttk.Label(
            self.window,
            text=self.text(),
            padding=(9, 5),
            relief="solid",
            borderwidth=1,
        ).pack()
        self.window.geometry(
            f"+{self.widget.winfo_pointerx() + 12}+{self.widget.winfo_pointery() + 18}"
        )

    def hide(self, _event: tk.Event | None = None) -> None:
        self.cancel()
        if self.window is not None:
            self.window.destroy()
            self.window = None


def render_report(results: dict[str, dict], keyword_order: Iterable[str] = ()) -> None:
    configured = list(dict.fromkeys(keyword_order))
    discovered = sorted({keyword for item in results.values() for keyword in item.get("keywords", [])})
    keywords = configured + [keyword for keyword in discovered if keyword not in configured]
    sections: list[str] = []
    for keyword in keywords:
        items = [item for item in results.values() if keyword in item.get("keywords", [])]
        if not items:
            continue
        items.sort(key=lambda item: parse_date(item.get("create_date", "")), reverse=True)
        cards = []
        for item in items:
            work_id = html.escape(str(item.get("id", "")), quote=True)
            title = html.escape(str(item.get("title", "(無標題)")))
            ugoira = is_ugoira(item.get("illust_type"))
            page_count = normalized_page_count(item.get("page_count"))
            page_badge = (
                f'<span class="page-badge" title="此作品包含 {page_count} 張圖片">▣ {page_count} 張</span>'
                if page_count > 1 else ""
            )
            author = html.escape(str(item.get("author", "(未知作者)")))
            try:
                count = int(item.get("bookmark_count", 0))
            except (TypeError, ValueError):
                count = 0
            created = html.escape(str(item.get("create_date", "")))
            thumbnail_name = Path(str(item.get("thumbnail_file", ""))).name
            thumbnail = ""
            if thumbnail_name:
                thumbnail_src = html.escape(f"report_assets/{thumbnail_name}", quote=True)
                play_overlay = '<span class="play-overlay" aria-hidden="true">▶</span>' if ugoira else ""
                thumbnail = (
                    f'<a class="thumb" href="https://www.pixiv.net/artworks/{work_id}" target="_blank" '
                    f'rel="noopener noreferrer"><img src="{thumbnail_src}" alt="{title}" loading="lazy">'
                    f'{play_overlay}</a>'
                )
            cards.append(
                f'<article class="card">{page_badge}{thumbnail}<div class="details"><h3><a href="https://www.pixiv.net/artworks/{work_id}" '
                f'target="_blank" rel="noopener noreferrer">{title}</a></h3>'
                f'<p>作者：{author}</p><p class="count">收藏數：{count:,}</p>'
                f'<p>作品日期：{created or "未知"}</p></div></article>'
            )
        sections.append(
            f'<section><h2>{html.escape(keyword)} <span>({len(items)})</span></h2>'
            f'<div class="grid">{"".join(cards)}</div></section>'
        )

    generated = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
    body = "".join(sections) or '<p class="empty">目前沒有符合條件的作品。</p>'
    document = f"""<!doctype html>
<html lang="zh-Hant"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Pixiv 篩選結果</title><style>
:root{{--bg:#f6f7fb;--panel:#fff;--ink:#242632;--muted:#6a6f80;--accent:#0096fa}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--ink);font-family:"Microsoft JhengHei UI",sans-serif}}
main{{max-width:1180px;margin:auto;padding:32px 22px 60px}}header{{margin-bottom:30px}}h1{{margin-bottom:6px}}header p,p{{color:var(--muted)}}
section{{margin-top:32px}}h2{{border-left:5px solid var(--accent);padding-left:12px}}h2 span{{font-size:.7em;color:var(--muted)}}
.grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(270px,1fr));gap:14px}}.card{{position:relative;background:var(--panel);border-radius:12px;overflow:hidden;box-shadow:0 3px 15px #252a3b12}}.details{{padding:17px}}
.thumb{{position:relative;display:block;aspect-ratio:4/3;background:#e8eaf0;overflow:hidden}}.thumb img{{display:block;width:100%;height:100%;object-fit:cover;transition:transform .2s}}.thumb:hover img{{transform:scale(1.025)}}
.page-badge{{position:absolute;z-index:3;top:10px;left:10px;padding:5px 9px;border-radius:999px;background:#252936dc;color:#fff;font-size:.82rem;font-weight:700;box-shadow:0 2px 8px #11182755}}
.play-overlay{{position:absolute;z-index:2;left:50%;top:50%;display:grid;place-items:center;width:54px;height:54px;transform:translate(-50%,-50%);border-radius:50%;background:#1a1429a8;color:#fff;font-size:24px;padding-left:4px;box-shadow:0 3px 12px #0006;transition:transform .2s,background .2s}}.thumb:hover .play-overlay{{transform:translate(-50%,-50%) scale(1.08);background:#7251c7dc}}
.card h3{{margin:0 0 14px;font-size:1.05rem}}a{{color:#087dca;text-decoration:none}}a:visited{{color:#7b4bb7}}a:hover{{text-decoration:underline}}.card p{{margin:7px 0}}.count{{color:#d44971!important;font-weight:700}}.empty{{background:#fff;padding:24px;border-radius:12px}}
</style></head><body><main><header><h1>Pixiv 篩選結果</h1><p>依關鍵字分類，各分類內按作品日期由新到舊排列。產生時間：{generated}</p></header>{body}</main></body></html>"""
    atomic_write_text(REPORT_PATH, document)


def clear_report() -> None:
    save_results({})
    render_report({})
    if ASSETS_DIR.exists():
        shutil.rmtree(ASSETS_DIR)


class SearchCancelled(Exception):
    """Raised when the user stops a search during an interruptible wait."""


class PixivRateLimitError(RuntimeError):
    """Raised after Pixiv rate-limit retries have been exhausted."""


class PixivClient:
    def __init__(
        self,
        php_sessid: str,
        log: Callable[[str], None],
        stop_event: threading.Event | None = None,
    ) -> None:
        self.log = log
        self.stop_event = stop_event
        self.last_detail_request_at = 0.0
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": "Mozilla/5.0",
            "Referer": "https://www.pixiv.net/",
            "Accept": "application/json",
            "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
        })
        self.session.cookies.update({"PHPSESSID": php_sessid})

    def wait(self, seconds: float) -> None:
        if seconds <= 0:
            return
        if self.stop_event is not None:
            if self.stop_event.wait(seconds):
                raise SearchCancelled()
        else:
            time.sleep(seconds)

    @staticmethod
    def retry_after_seconds(value: str | None) -> float | None:
        if not value:
            return None
        try:
            return max(0.0, float(value))
        except ValueError:
            try:
                retry_at = parsedate_to_datetime(value)
                if retry_at.tzinfo is None:
                    retry_at = retry_at.replace(tzinfo=timezone.utc)
                return max(0.0, (retry_at - datetime.now(timezone.utc)).total_seconds())
            except (TypeError, ValueError, OverflowError):
                return None

    def get_json(self, url: str) -> dict:
        for attempt in range(len(RATE_LIMIT_BACKOFF_SECONDS) + 1):
            response = self.session.get(url, timeout=20)
            if response.status_code != 429:
                response.raise_for_status()
                payload = response.json()
                if payload.get("error"):
                    raise RuntimeError(payload.get("message") or "Pixiv API 回傳錯誤，請確認 PHPSESSID 是否有效。")
                return payload
            if attempt >= len(RATE_LIMIT_BACKOFF_SECONDS):
                raise PixivRateLimitError("Pixiv 持續回傳 429，已停止本次搜尋，請稍後再試。")
            retry_after = self.retry_after_seconds(response.headers.get("Retry-After"))
            delay = max(RATE_LIMIT_BACKOFF_SECONDS[attempt], retry_after or 0.0)
            self.log(
                f"Pixiv 請求過於頻繁（429），等待 {delay:g} 秒後重試 "
                f"（第 {attempt + 1}/{len(RATE_LIMIT_BACKOFF_SECONDS)} 次）。"
            )
            self.wait(delay)
        raise PixivRateLimitError("Pixiv 請求頻率限制重試失敗。")

    def search(self, keyword: str, page: int) -> list[dict]:
        encoded = quote(keyword)
        url = f"https://www.pixiv.net/ajax/search/artworks/{encoded}?word={encoded}&mode=tag&order=date_d&p={page}"
        payload = self.get_json(url)
        return payload.get("body", {}).get("illustManga", {}).get("data", [])

    def details(self, work_id: str) -> dict:
        elapsed = time.monotonic() - self.last_detail_request_at
        self.wait(max(0.0, DETAIL_REQUEST_INTERVAL_SECONDS - elapsed))
        self.last_detail_request_at = time.monotonic()
        return self.get_json(f"https://www.pixiv.net/ajax/illust/{quote(work_id)}").get("body", {})

    def download_thumbnail(self, work_id: str, image_url: str) -> str:
        if not image_url:
            return ""
        response = self.session.get(image_url, timeout=30)
        response.raise_for_status()
        content_type = response.headers.get("Content-Type", "").split(";", 1)[0].lower()
        extensions = {"image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif", "image/webp": ".webp"}
        extension = extensions.get(content_type)
        if extension is None:
            raise ValueError(f"不支援的縮圖格式：{content_type or '未知'}")
        ASSETS_DIR.mkdir(parents=True, exist_ok=True)
        filename = f"{work_id}{extension}"
        target = ASSETS_DIR / filename
        temporary = target.with_suffix(target.suffix + ".tmp")
        temporary.write_bytes(response.content)
        temporary.replace(target)
        return filename


class SearchWorker:
    def __init__(
        self,
        settings: Settings,
        log: Callable[[str], None],
        stop_event: threading.Event,
        keyword_searched: Callable[[str, str], None] | None = None,
    ) -> None:
        self.settings = settings
        self.log = log
        self.stop_event = stop_event
        self.keyword_searched = keyword_searched

    def run(self) -> None:
        seen = load_seen()
        results = load_results()
        if not self.settings.seen_html_only_migrated:
            seen, removed_count = migrate_seen_to_html_results(seen, results)
            save_seen(seen)
            self.settings.seen_html_only_migrated = True
            self.settings.save()
            self.log(
                f"seen_id 已完成一次性遷移：移除 {removed_count} 個未曾收錄於 HTML 的舊 ID，"
                f"保留 {len(seen)} 個已收錄 ID。"
            )
        client = PixivClient(self.settings.php_sessid, self.log, self.stop_event)
        matched = 0
        inspected = 0
        try:
            for keyword in self.settings.keywords():
                if self.stop_event.is_set():
                    break
                searched_at = datetime.now().astimezone().isoformat(timespec="seconds")
                self.settings.mark_keyword_searched(keyword, searched_at)
                self.settings.save()
                if self.keyword_searched is not None:
                    self.keyword_searched(keyword, searched_at)
                self.log(f"開始搜尋「{keyword}」。")
                pages = list(self.settings.pages())
                for progress, page in enumerate(pages, start=1):
                    if self.stop_event.is_set():
                        break
                    works = client.search(keyword, page)
                    self.log(
                        f"「{keyword}」進度 {progress}/{len(pages)}（Pixiv 第 {page} 頁）："
                        f"取得 {len(works)} 個作品。"
                    )
                    for work in works:
                        if self.stop_event.is_set():
                            break
                        work_id = str(work.get("id", ""))
                        if not work_id:
                            continue
                        if work_id in seen:
                            if work_id in results:
                                record = results[work_id]
                                existing_keywords = record.get("keywords", [])
                                record["keywords"] = list(dict.fromkeys([*existing_keywords, keyword]))
                                if record.get("illust_type") is None and work.get("illustType") is not None:
                                    record["illust_type"] = work.get("illustType")
                                if record.get("page_count") is None and work.get("pageCount") is not None:
                                    record["page_count"] = work.get("pageCount")
                                thumbnail_file = str(record.get("thumbnail_file", ""))
                                needs_thumbnail = (
                                    not thumbnail_file
                                    or not (ASSETS_DIR / Path(thumbnail_file).name).exists()
                                )
                                if (
                                    needs_thumbnail
                                    or record.get("illust_type") is None
                                    or record.get("page_count") is None
                                ):
                                    try:
                                        detail = client.details(work_id)
                                        record["illust_type"] = detail.get(
                                            "illustType", record.get("illust_type")
                                        )
                                        record["page_count"] = normalized_page_count(
                                            detail.get("pageCount", record.get("page_count"))
                                        )
                                        thumbnail_url = str(
                                            detail.get("urls", {}).get("small")
                                            or work.get("urls", {}).get("small")
                                            or ""
                                        )
                                        if needs_thumbnail:
                                            record["thumbnail_file"] = client.download_thumbnail(
                                                work_id, thumbnail_url
                                            )
                                        self.log(f"已補上舊結果 {work_id} 的作品資料。")
                                    except PixivRateLimitError:
                                        raise
                                    except (requests.RequestException, ValueError, RuntimeError, OSError) as exc:
                                        self.log(f"舊結果 {work_id} 的縮圖補抓失敗：{exc}")
                            continue
                        inspected += 1
                        try:
                            if work.get("bookmarkCount") is not None:
                                detail = work
                            else:
                                detail = client.details(work_id)
                            bookmark_count = int(detail.get("bookmarkCount", work.get("bookmarkCount", 0)) or 0)
                            illust_type = detail.get("illustType", work.get("illustType"))
                            page_count = normalized_page_count(
                                detail.get("pageCount", work.get("pageCount"))
                            )
                            create_date = str(detail.get("createDate", work.get("createDate", "")))
                            title = str(detail.get("title", work.get("title", "(無標題)")))
                            author = str(detail.get("userName", work.get("userName", "(未知作者)")))
                            if exceeds_bookmark_threshold(bookmark_count, self.settings.bookmark_threshold):
                                record = results.get(work_id, {})
                                thumbnail_url = str(
                                    detail.get("urls", {}).get("small")
                                    or work.get("urls", {}).get("small")
                                    or ""
                                )
                                thumbnail_file = str(record.get("thumbnail_file", ""))
                                if not thumbnail_file or not (ASSETS_DIR / Path(thumbnail_file).name).exists():
                                    try:
                                        thumbnail_file = client.download_thumbnail(work_id, thumbnail_url)
                                    except (requests.RequestException, ValueError, OSError) as exc:
                                        self.log(f"作品 {work_id} 縮圖下載失敗，仍會收錄文字資料：{exc}")
                                record.update({
                                    "id": work_id,
                                    "title": title,
                                    "author": author,
                                    "bookmark_count": bookmark_count,
                                    "illust_type": illust_type,
                                    "page_count": page_count,
                                    "create_date": create_date,
                                    "found_at": record.get("found_at") or datetime.now().astimezone().isoformat(timespec="seconds"),
                                    "thumbnail_file": thumbnail_file,
                                })
                                record["keywords"] = list(dict.fromkeys([*record.get("keywords", []), keyword]))
                                results[work_id] = record
                                seen[work_id] = None
                                matched += 1
                                self.log(f"收錄：{title}（收藏數 {bookmark_count:,}）。")
                        except PixivRateLimitError:
                            raise
                        except (requests.RequestException, ValueError, RuntimeError) as exc:
                            self.log(f"作品 {work_id} 詳細資料讀取失敗，不加入 HTML 或 seen_id：{exc}")
                            continue
            save_seen(seen)
            save_results(results)
            render_report(results, self.settings.keywords())
            if self.stop_event.is_set():
                self.log(f"搜尋已停止；本次已檢查 {inspected} 個新作品，新增 {matched} 筆符合結果。")
            else:
                self.log(f"搜尋完成；本次已檢查 {inspected} 個新作品，新增 {matched} 筆符合結果。")
        except SearchCancelled:
            save_seen(seen)
            save_results(results)
            render_report(results, self.settings.keywords())
            self.log("搜尋已停止；目前進度與結果已保存。")
        except (requests.RequestException, ValueError, RuntimeError, KeyError) as exc:
            save_seen(seen)
            save_results(results)
            render_report(results, self.settings.keywords())
            self.log(f"搜尋失敗：{exc}")
            self.log("若回傳登入錯誤，請更新 Pixiv PHPSESSID。")
        except Exception as exc:
            self.log(f"未預期錯誤：{exc}")
            self.log(traceback.format_exc())


class Application(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title(APP_NAME)
        self.geometry("780x690")
        self.minsize(680, 560)
        self.settings = Settings.load()
        self.log_queue: queue.Queue[str] = queue.Queue()
        self.keyword_time_queue: queue.Queue[tuple[str, str]] = queue.Queue()
        self.worker_thread: threading.Thread | None = None
        self.stop_event: threading.Event | None = None
        self.build_ui()
        self.after(150, self.flush_logs)
        self.protocol("WM_DELETE_WINDOW", self.on_close)

    def build_ui(self) -> None:
        root = ttk.Frame(self, padding=16)
        root.pack(fill="both", expand=True)
        settings = ttk.LabelFrame(root, text="設定（儲存於程式同資料夾的 config.json）", padding=10)
        settings.pack(fill="x")
        ttk.Label(settings, text="Pixiv PHPSESSID", width=20).grid(row=0, column=0, sticky="w", pady=3)
        self.sessid_entry = ttk.Entry(settings, show="•")
        self.sessid_entry.insert(0, self.settings.php_sessid)
        self.sessid_entry.grid(row=0, column=1, sticky="ew", pady=3)
        ttk.Label(settings, text="關鍵字", width=20).grid(row=1, column=0, sticky="nw", pady=3)
        keyword_editor = ttk.Frame(settings)
        keyword_editor.grid(row=1, column=1, sticky="ew", pady=3)
        list_area = ttk.Frame(keyword_editor)
        list_area.pack(fill="x")
        self.keyword_canvas = tk.Canvas(list_area, height=210, highlightthickness=1, highlightbackground="#c8c8c8")
        scrollbar = ttk.Scrollbar(list_area, orient="vertical", command=self.keyword_canvas.yview)
        self.keyword_canvas.configure(yscrollcommand=scrollbar.set)
        self.keyword_canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        self.keyword_list_frame = ttk.Frame(self.keyword_canvas, padding=5)
        canvas_window = self.keyword_canvas.create_window((0, 0), window=self.keyword_list_frame, anchor="nw")
        self.keyword_list_frame.bind(
            "<Configure>", lambda _event: self.keyword_canvas.configure(scrollregion=self.keyword_canvas.bbox("all"))
        )
        self.keyword_canvas.bind(
            "<Configure>", lambda event: self.keyword_canvas.itemconfigure(canvas_window, width=event.width)
        )
        self.keyword_groups: list[dict[str, object]] = []
        self.drag_state: dict[str, object] | None = None
        saved_groups = self.settings.keyword_groups
        if not saved_groups:
            saved_words = [line.strip() for line in self.settings.keyword.splitlines() if line.strip()]
            enabled_words = set(self.settings.enabled_keywords if self.settings.enabled_keywords is not None else saved_words)
            saved_groups = [{
                "name": "預設群組",
                "collapsed": False,
                "keywords": [{"word": word, "enabled": word in enabled_words} for word in saved_words],
            }]
        for group_data in saved_groups:
            if isinstance(group_data, dict):
                self.add_keyword_group(
                    str(group_data.get("name", "未命名群組")),
                    bool(group_data.get("collapsed", False)),
                    group_data.get("keywords", []),
                )
        if not self.keyword_groups:
            self.add_keyword_group()
        ttk.Button(keyword_editor, text="＋ 新增群組", command=self.add_keyword_group).pack(anchor="w", pady=(5, 0))
        ttk.Label(settings, text="勾選群組可全選／取消全選；群組可收合，搜尋順序依群組及列出順序。", foreground="#666").grid(row=2, column=1, sticky="w")
        ttk.Label(settings, text="收藏數門檻（嚴格大於）", width=20).grid(row=3, column=0, sticky="w", pady=3)
        self.threshold_var = tk.StringVar(value=str(self.settings.bookmark_threshold))
        ttk.Entry(settings, textvariable=self.threshold_var, width=12).grid(row=3, column=1, sticky="w", pady=3)
        ttk.Label(settings, text="每個關鍵字搜尋頁面", width=20).grid(row=4, column=0, sticky="w", pady=3)
        page_range = ttk.Frame(settings)
        page_range.grid(row=4, column=1, sticky="w", pady=3)
        self.start_page_var = tk.StringVar(value=str(self.settings.search_start_page))
        self.end_page_var = tk.StringVar(value=str(self.settings.search_end_page))
        ttk.Label(page_range, text="第").pack(side="left")
        ttk.Spinbox(page_range, from_=1, to=50, textvariable=self.start_page_var, width=6).pack(side="left", padx=3)
        ttk.Label(page_range, text="頁 ～ 第").pack(side="left")
        ttk.Spinbox(page_range, from_=1, to=50, textvariable=self.end_page_var, width=6).pack(side="left", padx=3)
        ttk.Label(page_range, text="頁（包含起訖頁）").pack(side="left")
        settings.columnconfigure(1, weight=1)

        controls = ttk.Frame(root)
        controls.pack(fill="x", pady=12)
        self.start_button = ttk.Button(controls, text="開始搜尋", command=self.start)
        self.start_button.pack(side="left")
        self.stop_button = ttk.Button(controls, text="停止", command=self.stop, state="disabled")
        self.stop_button.pack(side="left", padx=(8, 0))
        ttk.Button(controls, text="儲存設定", command=self.save_settings).pack(side="left", padx=(8, 0))
        ttk.Button(controls, text="開啟報表", command=self.open_report).pack(side="left", padx=(8, 0))
        ttk.Button(controls, text="清除報表", command=self.clear_report_ui).pack(side="left", padx=(8, 0))
        self.status = tk.StringVar(value="待命")
        ttk.Label(controls, textvariable=self.status).pack(side="right")

        ttk.Label(root, text="執行日誌").pack(anchor="w")
        self.log_text = tk.Text(root, state="disabled", wrap="word", font=("Microsoft JhengHei UI", 10))
        self.log_text.pack(fill="both", expand=True, pady=(4, 0))

    def add_keyword_group(
        self,
        name: str = "新群組",
        collapsed: bool = False,
        keyword_items: object = None,
    ) -> None:
        outer = ttk.Frame(self.keyword_list_frame, padding=5, relief="groove")
        outer.pack(fill="x", pady=3)
        header = ttk.Frame(outer)
        header.pack(fill="x")
        group_var = tk.IntVar(value=0)
        name_var = tk.StringVar(value=name)
        collapsed_var = tk.BooleanVar(value=collapsed)
        group: dict[str, object] = {
            "frame": outer,
            "enabled": group_var,
            "name": name_var,
            "collapsed": collapsed_var,
            "keywords": [],
        }
        drag_handle = ttk.Label(header, text="☰", cursor="fleur", width=3, anchor="center")
        drag_handle.pack(side="left")
        group["drag_handle"] = drag_handle
        self.bind_drag_handle(drag_handle, "group", None, group)
        collapse_label = ttk.Label(
            header,
            text="+" if collapsed else "−",
            cursor="hand2",
            width=3,
            anchor="center",
            font=("Microsoft JhengHei UI", 11, "bold"),
        )
        collapse_label.pack(side="left")
        collapse_label.bind("<Button-1>", lambda _event: self.toggle_keyword_group(group))
        group_checkbox = ttk.Checkbutton(
            header,
            variable=group_var,
            onvalue=1,
            offvalue=0,
            command=lambda: self.set_group_enabled(group),
        )
        group_checkbox.pack(side="left")
        group["checkbox"] = group_checkbox
        ttk.Entry(header, textvariable=name_var).pack(side="left", fill="x", expand=True)
        ttk.Button(header, text="＋關鍵字", command=lambda: self.add_keyword_row(group, prompt=True)).pack(side="left", padx=(5, 2))
        ttk.Button(header, text="刪除群組", command=lambda: self.remove_keyword_group(group)).pack(side="left")
        body = ttk.Frame(outer, padding=(30, 4, 0, 0))
        group["body"] = body
        group["collapse_label"] = collapse_label
        self.keyword_groups.append(group)
        valid_items = keyword_items if isinstance(keyword_items, list) else []
        for item in valid_items:
            if isinstance(item, dict):
                self.add_keyword_row(
                    group,
                    str(item.get("word", "")),
                    bool(item.get("enabled", False)),
                    last_searched_at=str(item.get("last_searched_at", "")),
                )
        if not collapsed:
            body.pack(fill="x")
        self.sync_group_checkbox(group)

    def add_keyword_row(
        self,
        group: dict[str, object],
        word: str = "",
        enabled: bool = True,
        prompt: bool = False,
        last_searched_at: str = "",
    ) -> None:
        body = group["body"]
        assert isinstance(body, ttk.Frame)
        row_frame = ttk.Frame(body)
        row_frame.pack(fill="x", pady=2)
        enabled_var = tk.BooleanVar(value=enabled)
        word_var = tk.StringVar(value=word)
        row: dict[str, object] = {
            "frame": row_frame,
            "enabled": enabled_var,
            "word": word_var,
            "last_searched_at": last_searched_at,
        }
        drag_handle = ttk.Label(row_frame, text="☰", cursor="fleur", width=3, anchor="center")
        drag_handle.pack(side="left")
        row["drag_handle"] = drag_handle
        self.bind_drag_handle(drag_handle, "keyword", group, row)
        ttk.Checkbutton(row_frame, variable=enabled_var, command=lambda: self.sync_group_checkbox(group)).pack(side="left")
        keyword_button = ttk.Button(
            row_frame,
            text=word or "（點此設定關鍵字）",
            command=lambda: self.keyword_clicked(row),
        )
        keyword_button.pack(side="left", fill="x", expand=True, padx=(4, 6))
        row["keyword_button"] = keyword_button
        row["tooltip"] = ToolTip(
            keyword_button,
            lambda: format_last_searched_at(str(row.get("last_searched_at", ""))),
        )
        ttk.Button(row_frame, text="編輯", width=5, command=lambda: self.edit_keyword(row)).pack(side="left")
        ttk.Button(row_frame, text="刪除", width=5, command=lambda: self.remove_keyword_row(group, row)).pack(side="right")
        rows = group["keywords"]
        assert isinstance(rows, list)
        rows.append(row)
        self.sync_group_checkbox(group)
        if prompt:
            self.edit_keyword(row)

    def keyword_clicked(self, row: dict[str, object]) -> None:
        word_var = row["word"]
        assert isinstance(word_var, tk.StringVar)
        word = word_var.get().strip()
        if not word:
            self.edit_keyword(row)
            return
        webbrowser.open(pixiv_search_url(word))

    def edit_keyword(self, row: dict[str, object]) -> None:
        word_var = row["word"]
        button = row["keyword_button"]
        assert isinstance(word_var, tk.StringVar)
        assert isinstance(button, ttk.Button)
        value = simpledialog.askstring(APP_NAME, "輸入關鍵字：", initialvalue=word_var.get(), parent=self)
        if value is None:
            return
        new_word = value.strip()
        if new_word != word_var.get().strip():
            row["last_searched_at"] = ""
        word_var.set(new_word)
        button.configure(text=new_word or "（點此設定關鍵字）")

    def bind_drag_handle(
        self,
        widget: ttk.Label,
        kind: str,
        group: dict[str, object] | None,
        item: dict[str, object],
    ) -> None:
        widget.bind("<ButtonPress-1>", lambda event: self.start_drag(event, kind, group, item))
        widget.bind("<B1-Motion>", self.drag_motion)
        widget.bind("<ButtonRelease-1>", self.end_drag)

    def start_drag(
        self,
        event: tk.Event,
        kind: str,
        group: dict[str, object] | None,
        item: dict[str, object],
    ) -> None:
        container = self.keyword_list_frame if kind == "group" else group["body"]
        assert isinstance(container, ttk.Frame)
        indicator = tk.Frame(container, bg="#ef3340", height=4)
        self.drag_state = {
            "kind": kind,
            "group": group,
            "item": item,
            "handle": event.widget,
            "indicator": indicator,
        }
        event.widget.configure(cursor="fleur")

    def drag_drop_target(
        self,
        pointer_y: int,
        items: list[dict[str, object]],
        item: dict[str, object],
        pady: int,
    ) -> tuple[list[dict[str, object]], int, int]:
        remaining = [candidate for candidate in items if candidate is not item]
        target = len(remaining)
        line_y = 0
        for index, candidate in enumerate(remaining):
            frame = candidate["frame"]
            assert isinstance(frame, ttk.Frame)
            if pointer_y < frame.winfo_rooty() + frame.winfo_height() / 2:
                target = index
                line_y = max(0, frame.winfo_y() - pady)
                break
        else:
            if remaining:
                last_frame = remaining[-1]["frame"]
                assert isinstance(last_frame, ttk.Frame)
                line_y = last_frame.winfo_y() + last_frame.winfo_height() + pady
        return remaining, target, line_y

    def drag_motion(self, event: tk.Event) -> None:
        if self.drag_state is None:
            return
        kind = self.drag_state["kind"]
        item = self.drag_state["item"]
        if kind == "group":
            items = self.keyword_groups
            container = self.keyword_list_frame
            pady = 3
        else:
            group = self.drag_state["group"]
            assert isinstance(group, dict)
            items = group["keywords"]
            assert isinstance(items, list)
            container = group["body"]
            assert isinstance(container, ttk.Frame)
            pady = 2
        canvas_top = self.keyword_canvas.winfo_rooty()
        canvas_bottom = canvas_top + self.keyword_canvas.winfo_height()
        if event.y_root < canvas_top + 28:
            self.keyword_canvas.yview_scroll(-1, "units")
            self.update_idletasks()
        elif event.y_root > canvas_bottom - 28:
            self.keyword_canvas.yview_scroll(1, "units")
            self.update_idletasks()
        _remaining, target, line_y = self.drag_drop_target(event.y_root, items, item, pady)
        indicator = self.drag_state["indicator"]
        assert isinstance(indicator, tk.Frame)
        indicator.place(
            x=4,
            y=max(0, line_y - 2),
            width=max(20, container.winfo_width() - 8),
            height=4,
        )
        indicator.lift()
        self.drag_state["target"] = target

    def end_drag(self, event: tk.Event) -> None:
        if self.drag_state is None:
            return
        kind = self.drag_state["kind"]
        item = self.drag_state["item"]
        indicator = self.drag_state["indicator"]
        assert isinstance(item, dict)
        assert isinstance(indicator, tk.Frame)
        if kind == "group":
            items = self.keyword_groups
            pady = 3
        else:
            group = self.drag_state["group"]
            assert isinstance(group, dict)
            items = group["keywords"]
            assert isinstance(items, list)
            pady = 2
        remaining, target, _line_y = self.drag_drop_target(event.y_root, items, item, pady)
        remaining.insert(target, item)
        items[:] = remaining
        indicator.destroy()
        for candidate in items:
            frame = candidate["frame"]
            assert isinstance(frame, ttk.Frame)
            frame.pack_forget()
            frame.pack(fill="x", pady=pady)
        self.drag_state = None

    def remove_keyword_row(self, group: dict[str, object], row: dict[str, object]) -> None:
        rows = group["keywords"]
        assert isinstance(rows, list)
        word_var = row["word"]
        assert isinstance(word_var, tk.StringVar)
        keyword_name = word_var.get().strip() or "未設定關鍵字"
        if not messagebox.askyesno(APP_NAME, f"確定要刪除關鍵字「{keyword_name}」嗎？", parent=self):
            return
        frame = row["frame"]
        assert isinstance(frame, ttk.Frame)
        frame.destroy()
        rows.remove(row)
        self.sync_group_checkbox(group)

    def set_group_enabled(self, group: dict[str, object]) -> None:
        group_var = group["enabled"]
        checkbox = group["checkbox"]
        rows = group["keywords"]
        assert isinstance(group_var, tk.IntVar)
        assert isinstance(checkbox, ttk.Checkbutton)
        assert isinstance(rows, list)
        enabled = group_var.get() == 1
        checkbox.state(["!alternate"])
        for row in rows:
            enabled_var = row["enabled"]
            assert isinstance(enabled_var, tk.BooleanVar)
            enabled_var.set(enabled)

    def sync_group_checkbox(self, group: dict[str, object]) -> None:
        group_var = group["enabled"]
        checkbox = group["checkbox"]
        rows = group["keywords"]
        assert isinstance(group_var, tk.IntVar)
        assert isinstance(checkbox, ttk.Checkbutton)
        assert isinstance(rows, list)
        enabled_count = sum(bool(row["enabled"].get()) for row in rows)
        if rows and enabled_count == len(rows):
            group_var.set(1)
            checkbox.state(["!alternate", "selected"])
        elif enabled_count == 0:
            group_var.set(0)
            checkbox.state(["!alternate", "!selected"])
        else:
            group_var.set(-1)
            checkbox.state(["alternate", "!selected"])

    def toggle_keyword_group(self, group: dict[str, object]) -> None:
        collapsed_var = group["collapsed"]
        body = group["body"]
        label = group["collapse_label"]
        assert isinstance(collapsed_var, tk.BooleanVar)
        assert isinstance(body, ttk.Frame)
        assert isinstance(label, ttk.Label)
        collapsed = not collapsed_var.get()
        collapsed_var.set(collapsed)
        if collapsed:
            body.pack_forget()
            label.configure(text="+")
        else:
            body.pack(fill="x")
            label.configure(text="−")

    def remove_keyword_group(self, group: dict[str, object]) -> None:
        if len(self.keyword_groups) == 1:
            messagebox.showinfo(APP_NAME, "至少需要保留一個關鍵字群組。")
            return
        name_var = group["name"]
        assert isinstance(name_var, tk.StringVar)
        group_name = name_var.get().strip() or "未命名群組"
        if not messagebox.askyesno(
            APP_NAME,
            f"確定要刪除群組「{group_name}」及其中所有關鍵字嗎？",
            parent=self,
        ):
            return
        frame = group["frame"]
        assert isinstance(frame, ttk.Frame)
        frame.destroy()
        self.keyword_groups.remove(group)

    def collect_settings(self) -> Settings | None:
        words: list[str] = []
        enabled_words: list[str] = []
        saved_groups: list[dict] = []
        for group in self.keyword_groups:
            name_var = group["name"]
            collapsed_var = group["collapsed"]
            rows = group["keywords"]
            assert isinstance(name_var, tk.StringVar)
            assert isinstance(collapsed_var, tk.BooleanVar)
            assert isinstance(rows, list)
            saved_items: list[dict] = []
            for row in rows:
                word_var = row["word"]
                enabled_var = row["enabled"]
                assert isinstance(word_var, tk.StringVar)
                assert isinstance(enabled_var, tk.BooleanVar)
                word = word_var.get().strip()
                if not word:
                    continue
                saved_items.append({
                    "word": word,
                    "enabled": enabled_var.get(),
                    "last_searched_at": str(row.get("last_searched_at", "")),
                })
                if word not in words:
                    words.append(word)
                if enabled_var.get() and word not in enabled_words:
                    enabled_words.append(word)
            saved_groups.append({
                "name": name_var.get().strip() or "未命名群組",
                "collapsed": collapsed_var.get(),
                "keywords": saved_items,
            })
        keywords = "\n".join(words)
        sessid = self.sessid_entry.get().strip()
        try:
            threshold = int(self.threshold_var.get())
            start_page = int(self.start_page_var.get())
            end_page = int(self.end_page_var.get())
        except ValueError:
            messagebox.showwarning(APP_NAME, "收藏數門檻與搜尋起訖頁必須是整數。")
            return None
        if threshold < 0 or not 1 <= start_page <= end_page <= 50:
            messagebox.showwarning(
                APP_NAME,
                "收藏數門檻不可小於 0；搜尋頁須介於 1 到 50，且起始頁不可大於結束頁。",
            )
            return None
        return Settings(
            keyword=keywords,
            php_sessid=sessid,
            bookmark_threshold=threshold,
            search_start_page=start_page,
            search_end_page=end_page,
            enabled_keywords=enabled_words,
            keyword_groups=saved_groups,
            seen_html_only_migrated=self.settings.seen_html_only_migrated,
        )

    def save_settings(self) -> bool:
        settings = self.collect_settings()
        if settings is None:
            return False
        try:
            settings.save()
        except OSError as exc:
            messagebox.showerror(APP_NAME, f"設定儲存失敗：{exc}")
            return False
        self.settings = settings
        self.enqueue_log("設定已儲存。")
        return True

    def start(self) -> None:
        if self.worker_thread is not None and self.worker_thread.is_alive():
            return
        if not self.save_settings():
            return
        if not self.settings.keywords():
            messagebox.showwarning(APP_NAME, "請至少勾選一個要搜尋的關鍵字。")
            return
        if not self.settings.php_sessid:
            messagebox.showwarning(APP_NAME, "請填寫 Pixiv PHPSESSID 後再開始搜尋。")
            return
        self.stop_event = threading.Event()
        worker = SearchWorker(
            self.settings,
            self.enqueue_log,
            self.stop_event,
            self.enqueue_keyword_search_time,
        )
        self.worker_thread = threading.Thread(target=self.run_worker, args=(worker,), daemon=True)
        self.worker_thread.start()
        self.start_button.configure(state="disabled")
        self.stop_button.configure(state="normal")
        self.status.set("搜尋中")
        self.enqueue_log("開始單次搜尋。")

    def run_worker(self, worker: SearchWorker) -> None:
        worker.run()
        self.after(0, self.search_finished)

    def search_finished(self) -> None:
        self.start_button.configure(state="normal")
        self.stop_button.configure(state="disabled")
        self.status.set("待命")

    def stop(self) -> None:
        if self.stop_event is not None:
            self.stop_event.set()
            self.stop_button.configure(state="disabled")
            self.status.set("停止中")
            self.enqueue_log("已要求停止，正在保存目前結果。")

    def open_report(self) -> None:
        if not REPORT_PATH.exists():
            render_report(load_results(), self.settings.keywords())
        webbrowser.open(REPORT_PATH.as_uri())

    def clear_report_ui(self) -> None:
        if not messagebox.askyesno(APP_NAME, "確定清除累積的 HTML 報表內容？\nseen_id.json 不會被清除。"):
            return
        try:
            clear_report()
            self.enqueue_log("報表已清除；已檢查作品紀錄仍保留。")
        except OSError as exc:
            messagebox.showerror(APP_NAME, f"清除報表失敗：{exc}")

    def enqueue_log(self, message: str) -> None:
        self.log_queue.put(f"[{time.strftime('%H:%M:%S')}] {message}\n")

    def enqueue_keyword_search_time(self, keyword: str, searched_at: str) -> None:
        self.keyword_time_queue.put((keyword, searched_at))

    def apply_keyword_search_time(self, keyword: str, searched_at: str) -> None:
        for group in self.keyword_groups:
            rows = group["keywords"]
            assert isinstance(rows, list)
            for row in rows:
                word_var = row["word"]
                assert isinstance(word_var, tk.StringVar)
                if word_var.get().strip() == keyword:
                    row["last_searched_at"] = searched_at

    def flush_logs(self) -> None:
        while not self.keyword_time_queue.empty():
            keyword, searched_at = self.keyword_time_queue.get_nowait()
            self.apply_keyword_search_time(keyword, searched_at)
        while not self.log_queue.empty():
            self.log_text.configure(state="normal")
            self.log_text.insert("end", self.log_queue.get_nowait())
            self.log_text.see("end")
            self.log_text.configure(state="disabled")
        self.after(150, self.flush_logs)

    def on_close(self) -> None:
        if self.worker_thread is not None and self.worker_thread.is_alive():
            messagebox.showwarning(APP_NAME, "搜尋仍在進行，請先按「停止」並等待完成。")
            return
        choice = messagebox.askyesnocancel(
            APP_NAME,
            "關閉前要清除累積報表嗎？\n\n是：清除報表後關閉\n否：保留報表並關閉\n取消：返回程式（可按「清除報表」）",
        )
        if choice is None:
            return
        if choice:
            try:
                clear_report()
            except OSError as exc:
                messagebox.showerror(APP_NAME, f"清除報表失敗，尚未關閉：{exc}")
                return
        self.destroy()


if __name__ == "__main__":
    Application().mainloop()
