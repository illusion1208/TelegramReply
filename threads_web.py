"""Threads Web Engine and Browser Adapter for TelegramReply.

Provides ThreadsEngine(Engine) and ThreadsBrowser for interacting with
Threads Web via Patchright Chromium CDP connection.
"""

import asyncio
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import time
import threading
from urllib.parse import urlsplit, quote
from urllib.request import Request, urlopen

from fastapi import HTTPException
from server import Engine, Settings


class By:
    ID = 'id'
    XPATH = 'xpath'
    LINK_TEXT = 'link text'
    PARTIAL_LINK_TEXT = 'partial link text'
    NAME = 'name'
    TAG_NAME = 'tag name'
    CLASS_NAME = 'class name'
    CSS_SELECTOR = 'css selector'


class ThreadsError(Exception):
    """Base exception for Threads operations."""
    pass


class ThreadsRateLimited(ThreadsError):
    def __init__(self):
        super().__init__('Threads đang giới hạn truy cập (429). App tạm dừng đọc và tự thử lại theo thời gian chờ; không cần đăng nhập lại.')


class ThreadsSessionUnavailable(ThreadsError):
    def __init__(self):
        super().__init__('Chưa kiểm tra được phiên Threads. App sẽ tự thử kết nối lại; chưa cần đăng nhập lại.')


_navigation_lock = threading.Lock()
_navigation_blocked_until = 0
_last_navigation = 0
_navigation_failures = 0


def _threads_goto(page, url):
    with _navigation_lock:
        global _navigation_blocked_until, _last_navigation, _navigation_failures
        if time.monotonic() < _navigation_blocked_until:
            raise ThreadsRateLimited()
        delay = 3 - (time.monotonic() - _last_navigation)
        if delay > 0:
            time.sleep(delay)
        _last_navigation = time.monotonic()
        response = None
        try:
            response = page.goto(url, timeout=20000)
            limited = response is not None and response.status == 429
        except Exception:
            try:
                body = page.locator('body').inner_text(timeout=1000)
                limited = isinstance(body, str) and 'HTTP ERROR 429' in body
            except Exception:
                limited = False
            if not limited:
                raise
        if limited:
            _navigation_failures = min(_navigation_failures + 1, 4)
            delay = min(1800, 300 * 2 ** (_navigation_failures - 1))
            try:
                delay = max(delay, float(response.headers.get('retry-after', 0)))
            except (AttributeError, TypeError, ValueError):
                pass
            _navigation_blocked_until = time.monotonic() + delay
            raise ThreadsRateLimited()
        _navigation_failures = 0
        return response


class UnsupportedLayoutError(ThreadsError):
    """Raised when DOM structure is unobserved or cannot be verified safely."""
    pass


class AmbiguousActionError(ThreadsError):
    """Raised when an interactive action (Reply, editor, Post) is missing or ambiguous."""
    pass


class UncertainSendError(ThreadsError):
    """Raised when sent outgoing text cannot be verified afterwards."""
    pass


class ThreadsNavigationError(ThreadsError):
    """Raised when navigation to the exact required URL fails."""
    pass


class ThreadsMessage:
    def __init__(self, id: int, out: bool, raw_text: str, date=None):
        self.id = int(id)
        self.out = bool(out)
        self.raw_text = str(raw_text)
        self.date = date

    def __repr__(self):
        return f"ThreadsMessage(id={self.id}, out={self.out}, text={self.raw_text[:30]!r})"


def validate_and_normalize_threads_url(raw_url: str) -> tuple[str, str, str]:
    """Validate and normalize Threads URL.

    Rules:
    - exact https scheme
    - exact hostname and netloc www.threads.com
    - no credentials, no custom port
    - paths allowed:
      1) /messages/<opaqueid> (excluding 'new' and 'requests')
      2) /@<user>/post/<id>
    - query and fragment stripped
    Returns: (canonical_url, target_type, label)
    """
    if not isinstance(raw_url, str):
        raise ValueError('URL phải là chuỗi ký tự')
    s = raw_url.strip()
    u = urlsplit(s)

    if u.scheme != 'https':
        raise ValueError('URL phải dùng giao thức https')
    if u.netloc != 'www.threads.com':
        raise ValueError('URL phải có tên miền chính xác là www.threads.com')
    if u.username or u.password or u.port:
        raise ValueError('URL không được chứa thông tin đăng nhập hoặc cổng tùy chỉnh')

    path = u.path.rstrip('/')
    parts = [p for p in path.split('/') if p]

    # DM paths: /messages/<opaqueid> or /messages/t/<opaqueid>
    if parts and parts[0] == 'messages':
        if len(parts) == 2 and parts[1] not in ('new', 'requests'):
            opaque_id = parts[1]
            canonical_url = f'https://www.threads.com/messages/{opaque_id}'
            return canonical_url, 'dm', f'Threads DM ({opaque_id})'
        elif len(parts) == 3 and parts[1] == 't' and parts[2] not in ('new', 'requests'):
            opaque_id = parts[2]
            canonical_url = f'https://www.threads.com/messages/t/{opaque_id}'
            return canonical_url, 'dm', f'Threads DM (t/{opaque_id})'
        raise ValueError('Đường dẫn tin nhắn không hợp lệ hoặc bị loại trừ (new/requests)')

    # Post paths: /@user/post/<id>
    if len(parts) == 3 and parts[0].startswith('@') and len(parts[0]) > 1 and parts[1] == 'post' and parts[2]:
        user = parts[0]
        post_id = parts[2]
        canonical_url = f'https://www.threads.com/{user}/post/{post_id}'
        return canonical_url, 'post', f'Threads Post ({user}/{post_id})'

    raise ValueError('URL không thuộc định dạng bài viết (/@user/post/<id>) hoặc tin nhắn (/messages/<id>)')


def url_to_target_id(canonical_url: str) -> int:
    """Generate a stable numeric target ID under 2^48."""
    digest = hashlib.sha256(canonical_url.encode('utf-8')).digest()
    num = int.from_bytes(digest[:6], 'big')  # 48 bits: 0 to 281474976710655
    return num if num > 0 else 1


def _to_selector(by: str, value: str) -> str:
    """Map By type and selector string to Playwright/Patchright selector."""
    if by == By.CSS_SELECTOR:
        return f"css={value}"
    elif by == By.TAG_NAME:
        return f"css={value}"
    elif by == By.XPATH:
        if value == '..':
            return "xpath=.."
        return f"xpath={value}"
    elif by == By.ID:
        return f"css=#{value}"
    elif by == By.CLASS_NAME:
        return f"css=.{value}"
    elif by == By.NAME:
        return f'css=[name="{value}"]'
    elif by == By.LINK_TEXT:
        return f'text="{value}"'
    elif by == By.PARTIAL_LINK_TEXT:
        return f'text={value}'
    return value


def _cdp_endpoint(endpoint):
    if endpoint.startswith(('ws://', 'wss://')):
        return endpoint
    remote = urlsplit(endpoint)
    # Chromium accepts only IP/localhost Host headers for its discovery endpoint.
    request = Request(endpoint.rstrip('/') + '/json/version', headers={'Host': 'localhost'})
    with urlopen(request, timeout=10) as response:
        websocket = urlsplit(json.load(response)['webSocketDebuggerUrl'])
    return websocket._replace(netloc=remote.netloc).geturl()


class PatchrightElementAdapter:
    """Adapts Patchright ElementHandle to existing DOM element interface."""

    def __init__(self, handle, page):
        self._handle = handle
        self._page = page

    @property
    def text(self) -> str:
        try:
            return self._handle.inner_text()
        except Exception:
            return ""

    @property
    def tag_name(self) -> str:
        try:
            return self._handle.evaluate("el => el.tagName.toLowerCase()")
        except Exception:
            return ""

    def get_attribute(self, name: str):
        try:
            if name == 'href':
                return self._handle.evaluate('el => el.href')
            return self._handle.get_attribute(name)
        except Exception:
            return None

    def is_displayed(self) -> bool:
        try:
            return self._handle.is_visible()
        except Exception:
            return False

    def click(self):
        self._handle.click()

    def send_keys(self, *keys):
        """Append literal multiline text without triggering Enter send."""
        text = ''.join(str(k) for k in keys)
        self._handle.focus()
        self._page.keyboard.insert_text(text)

    def find_elements(self, by: str, value: str):
        if by == By.XPATH and value in ('..', 'parent::*'):
            parent = self._get_parent()
            return [parent] if parent else []
        sel = _to_selector(by, value)
        try:
            handles = self._handle.query_selector_all(sel)
            return [PatchrightElementAdapter(h, self._page) for h in handles]
        except Exception:
            return []

    def find_element(self, by: str, value: str):
        if by == By.XPATH and value in ('..', 'parent::*'):
            parent = self._get_parent()
            if parent:
                return parent
            raise RuntimeError("Parent element not found")
        sel = _to_selector(by, value)
        handle = self._handle.query_selector(sel)
        if not handle:
            raise RuntimeError(f"Element not found by {by}: {value}")
        return PatchrightElementAdapter(handle, self._page)

    def _get_parent(self):
        try:
            parent_handle = self._handle.evaluate_handle("el => el.parentElement")
            as_elem = parent_handle.as_element()
            if as_elem:
                return PatchrightElementAdapter(as_elem, self._page)
        except Exception:
            pass
        return None

    def __eq__(self, other):
        if self is other:
            return True
        if not isinstance(other, PatchrightElementAdapter):
            return False
        try:
            return bool(self._handle.evaluate("(el1, el2) => el1 === el2", other._handle))
        except Exception:
            return False


class PatchrightPageAdapter:
    """Adapts Patchright Page to existing WebDriver-like interface."""

    def __init__(self, page, browser_ctx=None, browser=None):
        self.page = page
        self.browser_ctx = browser_ctx
        self.browser = browser

    @property
    def current_url(self) -> str:
        try:
            return self.page.url
        except Exception:
            return ""

    def get(self, url: str):
        _threads_goto(self.page, url)

    def wait_for_selector(self, selector: str, timeout: int = 8000):
        try:
            self.page.wait_for_selector(selector, timeout=timeout)
            time.sleep(1)
        except Exception:
            pass

    def find_elements(self, by: str, value: str):
        sel = _to_selector(by, value)
        try:
            handles = self.page.query_selector_all(sel)
            return [PatchrightElementAdapter(h, self.page) for h in handles]
        except Exception:
            return []

    def find_element(self, by: str, value: str):
        elems = self.find_elements(by, value)
        if not elems:
            raise RuntimeError(f"Element not found by {by}: {value}")
        return elems[0]

    def is_connected(self) -> bool:
        if self.browser and hasattr(self.browser, 'is_connected'):
            try:
                return bool(self.browser.is_connected())
            except Exception:
                return False
        return True


def _find_column_body(driver):
    """Find the main column body container, ignoring sidebars."""
    columns = driver.find_elements(By.CSS_SELECTOR, '[aria-label="Column body"]')
    if columns:
        return columns[0]
    # Look for main element
    try:
        mains = driver.find_elements(By.TAG_NAME, 'main')
        if mains:
            return mains[0]
    except Exception:
        pass
    try:
        role_mains = driver.find_elements(By.CSS_SELECTOR, '[role="main"]')
        if role_mains:
            return role_mains[0]
    except Exception:
        pass
    # Fallback to driver root
    return driver


def _dom_parent(element):
    try:
        return element.find_element(By.XPATH, '..')
    except Exception:
        return None


def _is_inside_sidebar(element):
    curr = _dom_parent(element)
    for _ in range(40):
        if curr is None:
            break
        if curr.tag_name.lower() in ('nav', 'aside', 'header') or curr.get_attribute('role') in ('navigation', 'banner'):
            return True
        curr = _dom_parent(curr)
    return False


def _is_inside_navigation(element):
    current = _dom_parent(element)
    for _ in range(40):
        if current is None:
            return False
        if current.tag_name.lower() == 'nav' or current.get_attribute('role') == 'navigation':
            return True
        current = _dom_parent(current)
    return False


def _extract_posts_from_dom(driver, current_user=''):
    """Extract post cards from visible column body region."""
    col = _find_column_body(driver)
    current_norm = current_user.lower().lstrip('@')

    links = col.find_elements(By.TAG_NAME, 'a')
    post_links = []
    for link in links:
        if _is_inside_sidebar(link):
            continue
        href = link.get_attribute('href') or ''
        m = re.search(r'/(?:@([a-zA-Z0-9_.-]+)/post/([a-zA-Z0-9_.-]+))', href)
        if m:
            author, post_id = m.group(1), m.group(2)
            post_links.append((link, author, post_id, f'https://www.threads.com/@{author}/post/{post_id}'))

    # Find minimal permalink ancestor containing matching post link, author, and Reply action
    posts = []
    seen_permalinks = set()

    for link, author, post_id, permalink in post_links:
        if permalink in seen_permalinks:
            continue

        # Traverse upwards to find minimal card container
        curr = link
        card = None
        while curr:
            if getattr(curr, 'tag_name', '').lower() == 'main' or curr is col or curr == col:
                break
            contained = {a.get_attribute('href') for a in curr.find_elements(By.TAG_NAME, 'a')
                         if '/post/' in (a.get_attribute('href') or '')}
            if len(contained) > 1:
                break
            # Check if curr contains reply button and author
            buttons = curr.find_elements(By.CSS_SELECTOR, '[role="button"]') + curr.find_elements(By.TAG_NAME, 'button')
            has_reply = any(
                (b.get_attribute('aria-label') or '').strip().lower() in ('reply', 'trả lời') or
                (getattr(b, 'text', '') or '').strip().lower() in ('reply', 'trả lời')
                or b.find_elements(By.CSS_SELECTOR, 'svg[aria-label="Reply"]')
                or b.find_elements(By.CSS_SELECTOR, 'svg[aria-label="Trả lời"]')
                for b in buttons
            )
            if has_reply:
                card = curr
                break
            curr = _dom_parent(curr)

        if not card:
            continue

        seen_permalinks.add(permalink)

        # Extract text: exclude reply buttons and action controls
        body_text = getattr(card, 'text', '') or ''
        # Clean common button words
        cleaned_text = re.sub(r'\b(Reply|Trả lời|Post|Đăng|Like|Thích|Repost|Chia sẻ)\b', '', body_text).strip()
        if not cleaned_text:
            cleaned_text = body_text.strip() or '[Nội dung bài viết]'

        is_out = bool(current_norm and author.lower().lstrip('@') == current_norm)
        posts.append({
            'permalink': permalink,
            'author': author,
            'post_id': post_id,
            'raw_text': cleaned_text,
            'out': is_out,
            'container': card,
        })

    if not posts:
        raise UnsupportedLayoutError('Chưa nhận diện được khối bài viết Threads; chưa đọc nội dung.')
    return posts


def _validate_rendered_dm_rows(rows):
    messages = []
    seen = set()
    for row in rows:
        if row.get('admin'):
            continue
        key, timestamp = row.get('key'), row.get('timestamp_ms')
        if (row.get('unknown') or not isinstance(key, str) or not key or key in seen
                or type(row.get('out')) is not bool or not isinstance(row.get('raw_text'), str)
                or not str(timestamp).isdigit() or not 0 < int(timestamp) < 10**15):
            raise UnsupportedLayoutError('Chưa xác minh được người gửi hoặc mã tin Threads; không tạo gợi ý từ dữ liệu chưa rõ.')
        seen.add(key)
        messages.append(row)
    if not messages:
        raise UnsupportedLayoutError('Chưa đọc được tin nhắn trong hội thoại Threads này.')
    return sorted(messages, key=lambda message: int(message['timestamp_ms']))


def _extract_dm_messages_from_dom(driver):
    """Extract DM messages from DOM. Fail closed if layout is unobserved/unknown."""
    col = _find_column_body(driver)

    # Search for message candidate elements
    candidates = col.find_elements(By.CSS_SELECTOR, '[data-message-id]')
    if not candidates:
        candidates = col.find_elements(By.CSS_SELECTOR, '[data-testid="message-item"]')
    if not candidates:
        # Check if any element has explicit data-is-outgoing
        candidates = col.find_elements(By.CSS_SELECTOR, '[data-is-outgoing]')

    if not candidates:
        raise UnsupportedLayoutError('Chưa hỗ trợ cấu trúc DM Threads: không tìm thấy tin nhắn có metadata')

    messages = []
    for el in candidates:
        msg_id = el.get_attribute('data-message-id') or el.get_attribute('id') or ''
        is_out_attr = el.get_attribute('data-is-outgoing') or el.get_attribute('data-outgoing')
        aria_label = (el.get_attribute('aria-label') or '').lower()

        # Check explicit outgoing attribute
        if is_out_attr is not None:
            if is_out_attr.lower() in ('true', '1'):
                out = True
            elif is_out_attr.lower() in ('false', '0'):
                out = False
            else:
                out = None
        else:
            out = None

        # Check accessible evidence if attribute was not explicit
        if out is None:
            if any(phrase in aria_label for phrase in ('sent by you', 'you sent', 'bạn đã gửi')):
                out = True
            elif any(phrase in aria_label for phrase in ('received', 'đã nhận')):
                out = False

        # If direction is not explicitly determined: NEVER infer from CSS or alignment!
        if out is None:
            raise UnsupportedLayoutError('Chưa hỗ trợ cấu trúc DM Threads: không thể xác định hướng tin nhắn an toàn')

        text = getattr(el, 'text', '').strip()
        if not text and aria_label:
            # Fallback to accessible text
            text = aria_label
        if not text:
            text = '[Tin nhắn ảnh, âm thanh hoặc nội dung khác]'

        messages.append({
            'key': msg_id or f'msg_{len(messages)+1}',
            'raw_text': text,
            'out': out,
            'element': el,
        })

    return messages


def normalize_browse_posts(rows):
    posts = []
    seen = set()
    for row in rows[:100]:
        try:
            url, kind, _ = validate_and_normalize_threads_url(row.get('url', ''))
        except (ValueError, AttributeError):
            continue
        if kind != 'post' or url in seen or not isinstance(row.get('text'), str):
            continue
        seen.add(url)
        posts.append({'url': url, 'author': urlsplit(url).path.split('/')[1].lstrip('@'),
                      'text': row['text'][:8000] or '[Bài viết có ảnh hoặc video]'})
    return posts


class ThreadsBrowser:
    """Browser adapter managing Patchright Chromium CDP connection with serialized operations."""

    def __init__(self, cdp_url=None, driver=None, data_dir=None, **kwargs):
        self.cdp_url = cdp_url or kwargs.get('webdriver_url') or os.environ.get('THREADS_CDP_URL', 'http://threads-browser:9223')
        self.driver = driver
        self.data_dir = Path(data_dir) if data_dir else None
        if self.data_dir:
            self.data_dir.mkdir(parents=True, exist_ok=True)
        self._lock = asyncio.Lock()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='threads-browser')
        self._playwright = None
        self._browser = None
        self.current_user = ''
        self.targets = {}
        self.send_db = (self.data_dir / 'send.sqlite') if self.data_dir else None
        self._browse_page = None
        self._browse_cursor = ''
        self._browse_query = ''
        self._browse_seen = set()
        self._home_cache = None
        self._home_cached_at = 0
        self._browse_used = 0
        self._own_page = kwargs.get('own_page', False)
        self._last_session_recovery = float('-inf')

    def is_connected(self) -> bool:
        """Sync check if browser driver is active."""
        if not self.driver:
            return False
        if self._browser is not None and hasattr(self._browser, 'is_connected'):
            try:
                return bool(self._browser.is_connected())
            except Exception:
                return False
        if hasattr(self.driver, 'is_connected'):
            try:
                return bool(self.driver.is_connected())
            except Exception:
                return False
        return getattr(self.driver, '_is_alive', True)

    async def _run_sync(self, func, *args):
        """Execute sync function on the dedicated single-worker ThreadPoolExecutor."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, func, *args)

    async def connect(self):
        """Connect/start remote browser driver once."""
        async with self._lock:
            await self._run_sync(self._sync_connect)

    async def start(self):
        """Alias for connect."""
        await self.connect()

    async def disconnect(self):
        """Disconnect client driver while preserving remote browser."""
        async with self._lock:
            await self._run_sync(self._sync_disconnect)

    def _sync_cleanup(self):
        if self._browse_page:
            try:
                self._browse_page.close()
            except Exception:
                pass
        self._browse_page = None
        self._browse_cursor = ''
        self._home_cache = None
        if self._playwright:
            try:
                self._playwright.stop()
            except Exception:
                pass
            finally:
                self._playwright = None
        self._browser = None

    def _sync_connect(self):
        if self.driver and self.is_connected():
            return

        self._sync_cleanup()

        try:
            from patchright.sync_api import sync_playwright
            pw = sync_playwright().start()
            self._playwright = pw
            browser = pw.chromium.connect_over_cdp(_cdp_endpoint(self.cdp_url), timeout=20000,
                                                 headers={'Host': 'localhost'})
            self._browser = browser

            contexts = browser.contexts
            context = contexts[0] if contexts else browser.new_context()

            pages = context.pages
            target_page = None
            for p in ([] if self._own_page else pages):
                u = (getattr(p, 'url', '') or '').lower()
                if 'threads.com' in u or 'instagram.com' in u:
                    target_page = p
                    break
            if target_page is None and pages and not self._own_page:
                target_page = pages[0]
            if target_page is None:
                target_page = context.new_page()
            if self._own_page:
                self._browse_page = target_page

            current_url = getattr(target_page, 'url', '') or ''
            is_login_page = ('login' in current_url.lower()) or ('instagram.com' in current_url.lower())
            is_threads_page = 'threads.com' in current_url.lower()
            if not (is_login_page or is_threads_page):
                _threads_goto(target_page, 'https://www.threads.com/')

            self.driver = PatchrightPageAdapter(target_page, browser_ctx=context, browser=browser)
            if self._own_page:
                self._browse_page = target_page
        except Exception:
            self._sync_cleanup()
            self.driver = None
            raise

    def _sync_disconnect(self):
        # Disconnect stops client but MUST NOT close remote browser/context.
        self._sync_cleanup()
        if self.driver:
            if not isinstance(self.driver, PatchrightPageAdapter):
                try:
                    if hasattr(self.driver, 'quit'):
                        self.driver.quit()
                    elif hasattr(self.driver, 'close'):
                        self.driver.close()
                except Exception:
                    pass
            self.driver = None

    async def check_login(self) -> tuple[bool, str]:
        """Check login status without navigating away or restarting browser."""
        async with self._lock:
            return await self._run_sync(self._sync_check_login)

    def _sync_check_login(self) -> tuple[bool, str]:
        global _navigation_blocked_until
        if not self.driver:
            raise ThreadsSessionUnavailable()
        current_url = getattr(self.driver, 'current_url', '') or ''
        if time.monotonic() < _navigation_blocked_until:
            raise ThreadsRateLimited()
        # Recover a failed navigation after cooldown, preserving the browser profile.
        if current_url in ('', 'about:blank', 'data:,') or current_url.startswith('chrome-error:'):
            self.driver.get('https://www.threads.com')
            current_url = getattr(self.driver, 'current_url', '') or ''
        bodies = self.driver.find_elements(By.TAG_NAME, 'body')
        if any('HTTP ERROR 429' in body.text for body in bodies):
            # Retry the network once after cooldown, rather than re-arm it from stale HTML.
            self.driver.get('https://www.threads.com/messages')
            bodies = self.driver.find_elements(By.TAG_NAME, 'body')
            if any('HTTP ERROR 429' in body.text for body in bodies):
                _navigation_blocked_until = time.monotonic() + 300
                raise ThreadsRateLimited()
        parsed = urlsplit(current_url)
        if (parsed.hostname in ('threads.com', 'www.threads.com', 'instagram.com', 'www.instagram.com')
                and 'login' in parsed.path.lower()):
            self.current_user = ''
            return False, ''

        # Waiting for login must NOT navigate away or restart browser!
        # Detect login by own Profile link
        try:
            links = self.driver.find_elements(By.TAG_NAME, 'a')
            for link in links:
                href = link.get_attribute('href') or ''
                aria = (link.get_attribute('aria-label') or '').lower()
                # Profile link in nav typically has aria-label='Profile' or 'Trang cá nhân' or href='/@username'
                m = re.search(r'/@([a-zA-Z0-9_.-]+)/?$', href)
                if m:
                    candidate = m.group(1)
                    if candidate not in ('login', 'signup', 'explore', 'messages', 'terms'):
                        if (_is_inside_navigation(link) or aria in ('profile', 'profile profile', 'trang cá nhân')
                                or link.find_elements(By.CSS_SELECTOR, 'svg[aria-label="Profile"]')):
                            self.current_user = candidate
                            return True, self.current_user
        except Exception:
            pass

        if time.monotonic() - self._last_session_recovery >= 300:
            self._last_session_recovery = time.monotonic()
            self.driver.get('https://www.threads.com/messages')
            return self._sync_check_login()
        raise ThreadsSessionUnavailable()

    async def discover_targets(self) -> list[dict]:
        """Discover own posts and DM links."""
        async with self._lock:
            return await self._run_sync(self._sync_discover_targets)

    def _cached_home(self):
        cached = self._home_cache
        if (cached and time.monotonic() - self._home_cached_at < 60 and
                not self._browse_query and cached['cursor'] == self._browse_cursor):
            return {**cached, 'cached': True}

    async def browse(self, query='', cursor='', force=False, prefetch=False):
        if not prefetch:
            self._browse_used = time.monotonic()
        if not query and not cursor and not force:
            cached = self._cached_home()
            if cached:
                return cached
        async with self._lock:
            if not query and not cursor and not force:
                cached = self._cached_home()
                if cached:
                    return cached
            try:
                result = await self._run_sync(self._sync_browse, query, cursor)
            except ThreadsRateLimited as exc:
                raise HTTPException(429, str(exc), headers={'Retry-After':'300'}) from None
            except ThreadsSessionUnavailable as exc:
                raise HTTPException(503, str(exc)) from None
            if not query and not cursor and result['posts']:
                self._home_cache = result.copy()
                self._home_cached_at = time.monotonic()
            return {**result, 'cached': False}

    async def warm_feed(self):
        while True:
            try:
                # Refresh only while idle; preserve cursors during active browsing.
                if not self._browse_used or time.monotonic() - self._browse_used > 120:
                    await self.browse(force=True, prefetch=True)
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            await asyncio.sleep(45)

    def _sync_browse(self, query, cursor):
        if time.monotonic() < _navigation_blocked_until:
            raise ThreadsRateLimited()
        reconnect = not self.is_connected()
        if reconnect:
            self._sync_connect()
        if reconnect or not self.current_user:
            logged_in, user = self._sync_check_login()
            self.current_user = user if logged_in else ''
            if not logged_in:
                url = getattr(self.driver, 'current_url', '') or ''
                if '/login' in url or urlsplit(url).hostname in ('www.instagram.com', 'instagram.com'):
                    raise HTTPException(401, 'Phiên Threads đã hết. Mở VNC để đăng nhập lại.')
                raise HTTPException(503, 'Đang kết nối lại Threads. Vui lòng thử lại sau vài giây.')
        if cursor and (cursor != self._browse_cursor or query != self._browse_query):
            raise HTTPException(409, 'Bảng tin đã thay đổi. Hãy tải lại từ đầu.')
        if self._browse_page is None or self._browse_page.is_closed():
            if cursor:
                raise HTTPException(409, 'Phiên lướt đã hết. Hãy tải lại bảng tin.')
            self._browse_page = self._browser.contexts[0].new_page()
        page = self._browse_page
        script = (Path(__file__).parent / 'static' / 'threads-feed.js').read_text('utf-8')
        if not cursor:
            self._browse_cursor = ''
            self._browse_seen.clear()
            self._browse_query = query
            url = 'https://www.threads.com/search?q=' + quote(query, safe='') if query else 'https://www.threads.com/'
            _threads_goto(page, url)
        else:
            page.mouse.wheel(0, 900)
        # shortcut: read rendered cards only; adapt this reader when Threads changes its layout.
        rows = []
        for _ in range(8):
            rows = page.evaluate(script, isolated_context=False)
            if any(p.get('url') not in self._browse_seen for p in rows):
                break
            page.wait_for_timeout(1000)
        if '/login' in page.url or 'instagram.com' in page.url:
            raise HTTPException(401, 'Phiên Threads đã hết. Mở VNC để đăng nhập lại.')
        posts = [p for p in normalize_browse_posts(rows)
                 if p['url'] not in self._browse_seen][:30]
        self._browse_seen.update(p['url'] for p in posts)
        self._browse_cursor = secrets.token_urlsafe(18) if posts and len(self._browse_seen) < 300 else ''
        return {'posts': posts, 'cursor': self._browse_cursor, 'query': query, 'account': self.current_user}

    def _wait_render(self):
        # Replace WebDriverWait with Patchright wait_for_selector via adapter and no wait in fakes.
        if self.driver and hasattr(self.driver, 'wait_for_selector'):
            try:
                self.driver.wait_for_selector('[aria-label="Column body"]', timeout=8000)
            except Exception:
                pass

    def _sync_discover_targets(self) -> list[dict]:
        if not self.driver or not self.current_user:
            return []
        discovered = {}
        for page in ('https://www.threads.com/messages',):
            self.driver.get(page)
            self._wait_render()
            for link in self.driver.find_elements(By.TAG_NAME, 'a'):
                try:
                    canon, kind, label = validate_and_normalize_threads_url(link.get_attribute('href') or '')
                    if kind != 'dm':
                        continue
                    tid = url_to_target_id(canon)
                    name = ('Inbox · ' if kind == 'dm' else 'Bình luận · ') + (link.text.strip()[:80] or label)
                    discovered[tid] = {'id': tid, 'url': canon, 'type': kind, 'name': name}
                except ValueError:
                    continue
        return list(discovered.values())

    def _get_target_info(self, target) -> dict:
        if isinstance(target, dict):
            return target
        if isinstance(target, int):
            if target in self.targets:
                return self.targets[target]
            raise ValueError(f'Không tìm thấy hội thoại Threads với ID {target}')
        raise ValueError(f'Mục tiêu không hợp lệ: {target}')

    async def get_messages(self, target, limit: int = 20) -> list[ThreadsMessage]:
        """Fetch messages for a target. Returns in DESCENDING order (newest first)."""
        target_info = self._get_target_info(target)
        async with self._lock:
            return await self._run_sync(self._sync_get_messages, target_info, limit)

    def _sync_get_messages(self, target_info: dict, limit: int) -> list[ThreadsMessage]:
        if time.monotonic() < _navigation_blocked_until:
            raise ThreadsRateLimited()
        if not self.driver:
            raise RuntimeError('Browser driver chưa kết nối')

        target_url = target_info['url']
        if self.driver.current_url.rstrip('/') != target_url.rstrip('/'):
            self.driver.get(target_url)
        if self.driver.current_url.rstrip('/') != target_url.rstrip('/'):
            raise ThreadsNavigationError('Threads chuyển hướng khỏi nội dung đã chọn; cần kiểm tra đăng nhập.')

        target_type = target_info.get('type') or ('post' if '/post/' in target_url else 'dm')

        if target_type == 'post':
            self._wait_render()
            raw_posts = _extract_posts_from_dom(self.driver, self.current_user)
            # Assign persistent ordinals
            messages_desc = self._assign_ordinals_and_reverse(target_info['id'], raw_posts, key_field='permalink')
            return messages_desc[:limit]
        elif target_type == 'dm':
            if isinstance(self.driver, PatchrightPageAdapter):
                self.driver.page.locator('[role="grid"] [data-virtualized]').first.wait_for(state='attached', timeout=12000)
                script = (Path(__file__).parent / 'static' / 'threads-messages.js').read_text('utf-8')
                rows = self.driver.page.locator('[role="grid"] [data-virtualized]').evaluate_all(script, isolated_context=False)
                raw_dms = _validate_rendered_dm_rows(rows)
            else:
                raw_dms = _extract_dm_messages_from_dom(self.driver)
            messages_desc = self._assign_ordinals_and_reverse(target_info['id'], raw_dms, key_field='key')
            return messages_desc[:limit]
        else:
            raise UnsupportedLayoutError(f'Loại mục tiêu không hỗ trợ: {target_type}')

    def _assign_ordinals_and_reverse(self, target_id: int, items_chronological: list[dict], key_field: str) -> list[ThreadsMessage]:
        """Assign monotonic ordinals to chronological items and return in descending order."""
        if not self.send_db:
            # Fallback in-memory monotonic ids
            msgs = [
                ThreadsMessage(id=i + 1, out=item['out'], raw_text=item['raw_text'])
                for i, item in enumerate(items_chronological)
            ]
            return list(reversed(msgs))

        with closing(sqlite3.connect(self.send_db)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS threads_ordinals (target_id INTEGER, message_key TEXT, ordinal INTEGER, PRIMARY KEY (target_id, message_key))')
            row = db.execute('SELECT MAX(ordinal) FROM threads_ordinals WHERE target_id=?', (target_id,)).fetchone()
            max_ord = row[0] if (row and row[0] is not None) else 0

            assigned = []
            for item in items_chronological:
                key = item[key_field]
                existing = db.execute('SELECT ordinal FROM threads_ordinals WHERE target_id=? AND message_key=?', (target_id, key)).fetchone()
                if existing:
                    ord_id = existing[0]
                else:
                    max_ord += 1
                    db.execute('INSERT INTO threads_ordinals VALUES (?, ?, ?)', (target_id, key, max_ord))
                    ord_id = max_ord
                assigned.append(ThreadsMessage(id=ord_id, out=item['out'], raw_text=item['raw_text'],
                    date=datetime.fromtimestamp(float(item['timestamp_ms']) / 1000, timezone.utc) if item.get('timestamp_ms') else None))

        return list(reversed(assigned))

    async def send_message(self, target, text: str, **kwargs) -> ThreadsMessage:
        """Send message (public reply or DM) with exact context and verification."""
        target_info = self._get_target_info(target)
        async with self._lock:
            return await self._run_sync(self._sync_send_message, target_info, text)

    def _sync_send_message(self, target_info: dict, text: str) -> ThreadsMessage:
        if not self.driver:
            raise RuntimeError('Browser driver chưa kết nối')

        target_url = target_info['url']
        target_type = target_info.get('type') or ('post' if '/post/' in target_url else 'dm')

        if target_type == 'post':
            return self._sync_send_post_reply(target_info, text)
        elif target_type == 'dm':
            return self._sync_send_dm(target_info, text)
        else:
            raise UnsupportedLayoutError(f'Loại mục tiêu không hỗ trợ: {target_type}')

    def _sync_send_post_reply(self, target_info: dict, text: str) -> ThreadsMessage:
        # 1. Ensure on post page
        current_url = getattr(self.driver, 'current_url', '') or ''
        if current_url.rstrip('/') != target_info['url'].rstrip('/'):
            self.driver.get(target_info['url'])

        # 2. Extract current posts
        posts = _extract_posts_from_dom(self.driver, self.current_user)
        incoming = [p for p in posts if not p['out']]
        if not incoming:
            raise RuntimeError('Không tìm thấy bài viết đến để trả lời')

        target_post = incoming[-1]  # Latest incoming post
        card = target_post['container']

        # 3. Find unique Reply action button on the target post card
        buttons = card.find_elements(By.CSS_SELECTOR, '[role="button"]') + card.find_elements(By.TAG_NAME, 'button')
        reply_buttons = [
            b for b in buttons
            if (b.get_attribute('aria-label') or '').strip().lower() in ('reply', 'trả lời') or
               (getattr(b, 'text', '') or '').strip().lower() in ('reply', 'trả lời')
        ]
        if len(reply_buttons) != 1:
            raise AmbiguousActionError(f'Nút Reply/Trả lời không duy nhất hoặc không tìm thấy (tìm thấy {len(reply_buttons)})')

        # Click Reply
        reply_buttons[0].click()

        # 4. Find unique editor in dialog/composer (dialogs are often in root portals)
        try:
            dialogs = self.driver.find_elements(By.CSS_SELECTOR, '[role="dialog"]')
        except Exception:
            dialogs = []
        scope = dialogs[0] if dialogs else _find_column_body(self.driver)

        editors = scope.find_elements(By.CSS_SELECTOR, '[role="textbox"]')
        if not editors:
            editors = scope.find_elements(By.CSS_SELECTOR, '[contenteditable="true"]')
        if not editors:
            editors = scope.find_elements(By.TAG_NAME, 'textarea')

        if len(editors) != 1:
            raise AmbiguousActionError(f'Khung soạn thảo không duy nhất hoặc không tìm thấy (tìm thấy {len(editors)})')

        editors[0].send_keys(text)

        # 5. Find exact Post button (EN: Post / VI: Đăng)
        post_buttons = [
            b for b in (scope.find_elements(By.CSS_SELECTOR, '[role="button"]') + scope.find_elements(By.TAG_NAME, 'button'))
            if (b.get_attribute('aria-label') or '').strip().lower() in ('post', 'đăng') or
               (getattr(b, 'text', '') or '').strip().lower() in ('post', 'đăng')
        ]
        if len(post_buttons) != 1:
            raise AmbiguousActionError(f'Nút Post/Đăng không duy nhất hoặc không tìm thấy (tìm thấy {len(post_buttons)})')

        post_buttons[0].click()

        # 6. Verify sent outgoing text afterwards
        verified = False
        for _ in range(10):
            try:
                new_posts = _extract_posts_from_dom(self.driver, self.current_user)
                if any(p['out'] and text in p['raw_text'] for p in new_posts):
                    verified = True
                    break
            except Exception:
                pass
            time.sleep(0.5)

        if not verified:
            raise UncertainSendError('Chưa xác định Threads đã đăng bình luận thành công chưa. App không tự gửi lại.')

        return ThreadsMessage(id=int(time.time()), out=True, raw_text=text)

    def _sync_send_dm(self, target_info: dict, text: str) -> ThreadsMessage:
        # 1. Exact known conversation URL
        current_url = getattr(self.driver, 'current_url', '') or ''
        if current_url.rstrip('/') != target_info['url'].rstrip('/'):
            self.driver.get(target_info['url'])
            current_url = getattr(self.driver, 'current_url', '') or ''
            if current_url.rstrip('/') != target_info['url'].rstrip('/'):
                raise ThreadsNavigationError('Không thể chuyển đến đúng URL hội thoại DM')

        col = _find_column_body(self.driver)

        # 2. Find unique editor
        editors = col.find_elements(By.CSS_SELECTOR, '[role="textbox"]')
        if not editors:
            editors = col.find_elements(By.CSS_SELECTOR, '[contenteditable="true"]')
        if not editors:
            editors = col.find_elements(By.TAG_NAME, 'textarea')
        if len(editors) != 1:
            raise AmbiguousActionError(f'Khung soạn tin nhắn DM không duy nhất (tìm thấy {len(editors)})')

        editors[0].send_keys(text)

        # 3. Find unique Send button (EN: Send / VI: Gửi)
        send_buttons = [
            b for b in (col.find_elements(By.CSS_SELECTOR, '[role="button"]') + col.find_elements(By.TAG_NAME, 'button'))
            if (b.get_attribute('aria-label') or '').strip().lower() in ('send', 'gửi') or
               (getattr(b, 'text', '') or '').strip().lower() in ('send', 'gửi')
        ]
        if len(send_buttons) != 1:
            raise AmbiguousActionError(f'Nút gửi tin nhắn DM không duy nhất (tìm thấy {len(send_buttons)})')

        send_buttons[0].click()

        # 4. Verify sent outgoing text afterwards
        verified = False
        for _ in range(10):
            try:
                dms = _extract_dm_messages_from_dom(self.driver)
                if any(m['out'] and text in m['raw_text'] for m in dms):
                    verified = True
                    break
            except Exception:
                pass
            time.sleep(0.5)

        if not verified:
            raise UncertainSendError('Chưa xác định tin nhắn DM đã gửi thành công chưa')

        return ThreadsMessage(id=int(time.time()), out=True, raw_text=text)


class ThreadsEngine(Engine):
    """Engine subclass adapted for Threads Web."""

    def __init__(self, data_dir='/data/threads', proxy_url='', proxy_key='', api_id=0, api_hash='',
                 cdp_url=None, browser=None, **kwargs):
        target_dir = Path(data_dir)
        if target_dir.name != 'threads':
            target_dir = target_dir / 'threads'

        super().__init__(target_dir, proxy_url, proxy_key, api_id, api_hash)

        self.targets_path = self.data_dir / 'targets.json'
        self.targets = {}
        self._load_targets()

        self.cdp_url = cdp_url or kwargs.get('webdriver_url') or os.environ.get('THREADS_CDP_URL', 'http://threads-browser:9223')
        self.browser = browser or ThreadsBrowser(cdp_url=self.cdp_url, data_dir=self.data_dir)
        self.browse_browser = ThreadsBrowser(cdp_url=self.cdp_url, own_page=True)
        self.browser.targets = self.targets
        self.browser.send_db = self.send_db
        self.client = self.browser
        self.login_required = False
        self._inbox_read_lock = asyncio.Lock()
        self._last_reads = {}
        self._last_discovery = 0
        self._poll_cursor = 0

        with closing(sqlite3.connect(self.send_db)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS threads_ordinals (target_id INTEGER, message_key TEXT, ordinal INTEGER, PRIMARY KEY (target_id, message_key))')

    def _load_targets(self):
        if self.targets_path.exists():
            try:
                data = json.loads(self.targets_path.read_text('utf-8'))
                self.targets = {int(k): v for k, v in data.items()}
                for tid, t in self.targets.items():
                    self.chats[tid] = t['name']
            except Exception:
                self.targets = {}

    def _persist_targets(self):
        temp = self.targets_path.with_suffix('.tmp')
        with temp.open('w', encoding='utf-8') as f:
            try:
                os.chmod(temp, 0o600)
            except OSError:
                pass
            json.dump({str(k): v for k, v in self.targets.items()}, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        temp.replace(self.targets_path)

    def public_state(self):
        state = super().public_state()
        state['platform'] = 'threads'
        state['chats'] = [chat for chat in state['chats'] if self.targets.get(chat['id'], {}).get('type', 'dm') == 'dm']
        state['send_supported'] = False
        state['login_required'] = self.login_required
        remaining = max(0, max(self.retry_after, _navigation_blocked_until) - time.monotonic())
        state['rate_limited'] = remaining > 0
        state['retry_after_seconds'] = int(remaining + 0.999)
        state['login_url'] = 'http://192.168.50.222:8791/vnc.html?autoconnect=1&resize=scale'
        return state

    async def refresh(self, chat_id):
        async with self._inbox_read_lock:
            # Shared cache also coalesces UI requests with the background worker.
            if time.monotonic() - self._last_reads.get(chat_id, float('-inf')) < 60:
                return False
            result = await self._refresh_inbox(chat_id)
            if result is not None:
                self._last_reads[chat_id] = time.monotonic()
            return result

    async def _refresh_inbox(self, chat_id):
        remaining = max(self.retry_after, _navigation_blocked_until) - time.monotonic()
        if remaining > 0:
            raise HTTPException(429, str(ThreadsRateLimited()), headers={'Retry-After': str(int(remaining + 0.999))})
        try:
            return await super().refresh(chat_id)
        except ThreadsRateLimited:
            self.login_required = False
            self.error = str(ThreadsRateLimited())
            self.retry_after = max(self.retry_after, _navigation_blocked_until, time.monotonic() + 300)
            raise HTTPException(429, self.error, headers={'Retry-After': str(int(max(0, self.retry_after - time.monotonic()) + 0.999))}) from None
        except ThreadsSessionUnavailable:
            raise HTTPException(503, str(ThreadsSessionUnavailable())) from None
        except UnsupportedLayoutError:
            raise HTTPException(422, 'Chưa nhận diện an toàn nội dung hoặc người gửi trong hội thoại Threads này. Chưa dùng dữ liệu này để tạo gợi ý.') from None
        except ThreadsNavigationError:
            raise HTTPException(503, 'Threads chưa mở được đúng hội thoại. App sẽ thử lại; chưa cần đăng nhập lại.') from None
        except asyncio.TimeoutError:
            raise HTTPException(504, 'Đọc tin Threads quá thời gian chờ. Trình duyệt đang bận; vui lòng thử lại sau.') from None

    async def _connect(self):
        self.login_required = False
        self.connected = False
        if time.monotonic() < _navigation_blocked_until:
            raise ThreadsRateLimited()
        if not self.browser.is_connected():
            await self.browser.start()
        logged_in, user = await self.browser.check_login()
        if logged_in:
            self.connected = True
            self.account = user or 'Threads'
            self.error = ''
        else:
            self.login_required = True
            self.connected = False
            self.account = ''
            self.error = 'Chưa đăng nhập Threads. Vui lòng mở VNC để đăng nhập.'

    async def run(self):
        while not self.stopping:
            try:
                if time.monotonic() < self.retry_after:
                    await asyncio.sleep(min(30, self.retry_after - time.monotonic()))
                    continue
                await self._connect()
                if self.connected:
                    try:
                        discovered = []
                        if time.monotonic() - self._last_discovery >= 300:
                            discovered = await self.browser.discover_targets()
                            self._last_discovery = time.monotonic()
                        changed = False
                        for target in discovered:
                            tid = target['id']
                            if tid not in self.targets:
                                self.targets[tid] = target
                                self.chats[tid] = target['name']
                                if len(self.config.watched) < 30:
                                    self.config.watched.append(tid)
                                    self.persist_settings(self.config)
                                changed = True
                        if changed:
                            self._persist_targets()
                    except ThreadsRateLimited:
                        raise
                    except Exception:
                        pass

                    watched = [cid for cid in self.config.watched if self.targets.get(cid, {}).get('type', 'dm') == 'dm']
                    # One conversation per cycle bounds browser traffic even with 30 watched chats.
                    if watched:
                        self._poll_cursor %= len(watched)
                        watched = [watched[self._poll_cursor]]
                        self._poll_cursor += 1
                    for chat_id in watched:
                        if chat_id in self.chats and (chat_id not in self.jobs or self.jobs[chat_id].done()):
                            try:
                                changed = await self.refresh(chat_id)
                                if changed or (chat_id in self.retry_chats and time.monotonic() >= self.retry_chats[chat_id]) or self.followup_due(chat_id):
                                    self.schedule(chat_id)
                            except HTTPException as exc:
                                self.chat_state(chat_id)['status'] = str(exc.detail)
                                if exc.status_code == 429:
                                    raise
                                self.retry_chats[chat_id] = time.monotonic() + 60
                            except ThreadsRateLimited as exc:
                                self.chat_state(chat_id)['status'] = str(exc)
                                raise
                            except ThreadsError as exc:
                                self.chat_state(chat_id)['status'] = str(exc)
                                self.retry_chats[chat_id] = time.monotonic() + 60
                await asyncio.sleep(30)
            except HTTPException as exc:
                if exc.status_code == 429:
                    self.login_required = False
                    self.error = str(exc.detail)
                    self.retry_after = max(self.retry_after, _navigation_blocked_until, time.monotonic() + 300)
                else:
                    await asyncio.sleep(30)
            except ThreadsRateLimited as exc:
                self.login_required = False
                self.error = str(exc)
                self.retry_after = max(_navigation_blocked_until, time.monotonic() + 300)
            except ThreadsSessionUnavailable as exc:
                self.connected = False
                self.login_required = False
                self.error = str(exc)
                await asyncio.sleep(30)
            except Exception as exc:
                self.connected = False
                self.login_required = False
                self.error = f'Kết nối Threads chưa sẵn sàng: {type(exc).__name__}'
                await self.browser.disconnect()
                await asyncio.sleep(15)

    async def stop(self):
        await super().stop()
        await self.browse_browser.disconnect()
        self.browse_browser._executor.shutdown(wait=False)

    async def send(self, chat_id, request, automatic=False):
        raise HTTPException(409, 'Chưa kiểm chứng đích gửi Threads thực tế. Dùng Sao chép và mở Threads để gửi trong lúc hoàn tất kết nối.')

    async def save_settings(self, config: Settings):
        if config.auto_chats:
            raise ValueError('Tự động gửi tin nhắn (auto-send) trên Threads chưa được hỗ trợ / xác minh')
        return await super().save_settings(config)

    async def add_url(self, url: str) -> dict:
        canonical_url, target_type, label = validate_and_normalize_threads_url(url)
        if target_type != 'dm':
            raise ValueError('Chỉ thêm liên kết hội thoại tin nhắn Threads vào hộp thư này.')
        tid = url_to_target_id(canonical_url)

        # Handle potential collision
        while tid in self.targets and self.targets[tid]['url'] != canonical_url:
            tid = (tid + 1) % (2**48 - 1) + 1

        if tid in self.hidden_chats:
            raise ValueError('Hội thoại đã xóa khỏi app. Khôi phục trước khi thêm lại.')

        target = {
            'id': tid,
            'url': canonical_url,
            'type': target_type,
            'name': label,
        }
        self.targets[tid] = target
        self.chats[tid] = label
        self.browser.targets[tid] = target
        self._persist_targets()

        # Watch by default if under limit (max 30)
        if tid not in self.config.watched and len(self.config.watched) < 30:
            self.config.watched.append(tid)
            self.persist_settings(self.config)
            self.schedule(tid)

        return target
