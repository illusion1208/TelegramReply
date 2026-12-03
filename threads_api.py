"""Official Meta Threads Graph API Engine for TelegramReply.

Implements ThreadsAPIEngine(Engine) and ThreadsAPIClient adapter for interacting
with comments and replies on official Meta Threads Graph API.
Private inbox (DM) is not supported by the official Threads API.
"""

import asyncio
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time
import threading
import urllib.error
import urllib.parse
import urllib.request
from urllib.parse import urlsplit

from fastapi import HTTPException
from server import Engine, Settings, SendRequest, ManualRequest

GRAPH_API_BASE = "https://graph.threads.net/v1.0"
MAX_RESPONSE_BYTES = 2 * 1024 * 1024  # 2 MiB
REQUEST_TIMEOUT = 15
MAX_PAGES_PER_POST = 3


class ThreadsAPIError(Exception):
    """Sanitized exception for Threads API operations.

    Guaranteed never to leak access tokens, full query URLs, or raw API error bodies.
    """
    pass


class ThreadsSearchUnavailable(Exception):
    """Fixed user-facing reason for falling back to web search."""
    pass


class ThreadsMessage:
    """Message object returned by client adapter for Engine processing."""

    def __init__(self, id: int, out: bool, raw_text: str):
        self.id = int(id)
        self.out = bool(out)
        self.raw_text = str(raw_text)

    def __repr__(self):
        return f"ThreadsMessage(id={self.id}, out={self.out}, text={self.raw_text[:30]!r})"


def sha48_from_id(id_val) -> int:
    """Generate a stable 48-bit unsigned numeric integer from an entity ID."""
    digest = hashlib.sha256(str(id_val).encode("utf-8")).digest()
    num = int.from_bytes(digest[:6], "big")
    return num if num > 0 else 1


class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuses all HTTP redirects to prevent security bypasses."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "Redirect refused", headers, fp)


def build_threads_opener():
    """Builds a stdlib urllib opener with ProxyHandler({}) and redirect refusal."""
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        NoRedirectHandler()
    )


def execute_api_request(method: str, endpoint_or_url: str, token: str,
                        params: dict = None, data: dict = None,
                        opener=None) -> dict:
    """Executes an HTTP request to the fixed official Threads API.

    Enforces:
    - Fixed endpoint https://graph.threads.net/v1.0
    - Authorization Bearer header
    - timeout=15s
    - Bounded 2 MiB JSON response
    - Sanitized errors (never leaking tokens, URLs, or error bodies)
    """
    if not token:
        raise ThreadsAPIError("No access token configured")

    # Enforce fixed endpoint
    if endpoint_or_url.startswith("http://") or endpoint_or_url.startswith("https://"):
        if not (endpoint_or_url == GRAPH_API_BASE or endpoint_or_url.startswith(GRAPH_API_BASE + "/")):
            raise ThreadsAPIError("Requests must target official Threads API endpoint")
        full_url = endpoint_or_url
    else:
        ep = endpoint_or_url if endpoint_or_url.startswith("/") else f"/{endpoint_or_url}"
        full_url = f"{GRAPH_API_BASE}{ep}"

    if params:
        qs = urllib.parse.urlencode(params)
        sep = "&" if "?" in full_url else "?"
        full_url = f"{full_url}{sep}{qs}"

    headers = {
        "Authorization": f"Bearer {token}",
        "User-Agent": "TelegramReply-ThreadsAPI/1.0",
        "Accept": "application/json",
    }

    body = None
    if data is not None:
        body = urllib.parse.urlencode(data).encode("utf-8")
        headers["Content-Type"] = "application/x-www-form-urlencoded"

    req = urllib.request.Request(full_url, data=body, headers=headers, method=method)
    active_opener = opener or build_threads_opener()

    try:
        with active_opener.open(req, timeout=REQUEST_TIMEOUT) as resp:
            raw_bytes = resp.read(MAX_RESPONSE_BYTES + 1)
            if len(raw_bytes) > MAX_RESPONSE_BYTES:
                raise ThreadsAPIError("Response payload exceeded 2 MiB limit")
            try:
                return json.loads(raw_bytes.decode("utf-8"))
            except Exception:
                raise ThreadsAPIError("Invalid JSON received from Threads API")
    except urllib.error.HTTPError as exc:
        # Sanitized error message without leaking URL, token, or response body
        raise ThreadsAPIError(f"Threads API HTTP error: status {exc.code}") from None
    except urllib.error.URLError as exc:
        raise ThreadsAPIError(f"Threads API network error: {type(exc.reason).__name__}") from None
    except ThreadsAPIError:
        raise
    except Exception as exc:
        raise ThreadsAPIError(f"Threads API error: {type(exc).__name__}") from None


def validate_and_normalize_threads_post_url(raw_url: str) -> tuple[str, str, str]:
    """Validates Threads post URL and returns canonical URL, username, and post_id.

    Rejects private inbox / DM paths explicitly.
    """
    if not isinstance(raw_url, str):
        raise ValueError("URL phải là chuỗi ký tự")
    s = raw_url.strip()
    u = urlsplit(s)

    if u.scheme != "https":
        raise ValueError("URL phải dùng giao thức https")
    if u.netloc not in ("www.threads.com", "threads.com", "www.threads.net", "threads.net"):
        raise ValueError("URL phải thuộc tên miền threads.com hoặc threads.net")
    if u.username or u.password or u.port:
        raise ValueError("URL không được chứa thông tin xác thực hoặc cổng tùy chỉnh")

    path = u.path.rstrip("/")
    parts = [p for p in path.split("/") if p]

    # Explicit DM rejection
    if parts and parts[0] == "messages":
        raise ValueError("Threads API không hỗ trợ tin nhắn riêng (DM); chỉ hỗ trợ bình luận bài viết chính chủ.")

    # Match /@user/post/post_id
    if len(parts) == 3 and parts[0].startswith("@") and len(parts[0]) > 1 and parts[1] == "post" and parts[2]:
        user = parts[0][1:]
        post_id = parts[2]
        canonical_url = f"https://www.threads.com/@{user}/post/{post_id}"
        return canonical_url, user, post_id

    raise ValueError("URL không đúng định dạng bài viết Threads (https://www.threads.com/@user/post/<id>)")


class ThreadsAPIClient:
    """Client adapter for official Meta Threads Graph API."""

    def __init__(self, access_token: str = None, send_db: Path = None, request_func=None):
        self.access_token = access_token
        self.send_db = send_db
        self.request_func = request_func or execute_api_request
        self.targets = {}  # chat_id -> target dict
        self.me_id = None
        self.me_username = None
        self._connected = False

    def is_connected(self) -> bool:
        """Returns local boolean indicating connection state."""
        return bool(self._connected and self.access_token)

    def close(self):
        """Closes client with no external side effects."""
        self._connected = False

    async def disconnect(self):
        self.close()

    def _req(self, method: str, endpoint: str, params: dict = None, data: dict = None) -> dict:
        result = self.request_func(method, endpoint, self.access_token, params=params, data=data)
        if not isinstance(result, dict) or 'error' in result:
            raise ThreadsAPIError('Phản hồi API không hợp lệ')
        if endpoint.endswith(('/conversation', '/threads')) and method == 'GET' and not isinstance(result.get('data'), list):
            raise ThreadsAPIError('API chưa trả danh sách hợp lệ')
        return result

    def get_me(self) -> dict:
        """GET /me fields=id,username."""
        data = self._req("GET", "/me", params={"fields": "id,username"})
        if not data or "id" not in data:
            raise ThreadsAPIError("Invalid response for /me")
        self.me_id = str(data["id"])
        self.me_username = str(data.get("username", ""))
        return data

    def get_owned_threads(self, limit: int = 25) -> list[dict]:
        """GET /me/threads fields=id,text,permalink,timestamp limit25."""
        params = {"fields": "id,text,permalink,timestamp", "limit": str(limit)}
        resp = self._req("GET", "/me/threads", params=params)
        return resp.get("data", [])

    def get_post_conversation(self, post_id: str, max_pages: int = MAX_PAGES_PER_POST) -> list[dict]:
        """GET /{owned-post-id}/conversation fields=id,text,username,timestamp,permalink,replied_to,is_reply_owned_by_me limit50 reverse=false.

        Follows paging cursors only using the same constructed endpoint with after param.
        """
        items = []
        params = {
            "fields": "id,text,username,timestamp,permalink,replied_to,is_reply_owned_by_me",
            "limit": "50",
            "reverse": "false"
        }
        resp = self._req("GET", f"/{post_id}/conversation", params=params.copy())
        items.extend(resp.get("data", []))

        pages = 1
        while pages < max_pages:
            paging = resp.get("paging") or {}
            cursors = paging.get("cursors") or {}
            after = cursors.get("after")
            if not after:
                break
            page_params = params.copy()
            page_params["after"] = after
            resp = self._req("GET", f"/{post_id}/conversation", params=page_params)
            items.extend(resp.get("data", []))
            pages += 1

        return items

    def get_comment_replies(self, comment_id: str, max_pages: int = MAX_PAGES_PER_POST) -> list[dict]:
        """GET /{comment-id}/conversation fields=id,text,username,timestamp,permalink,replied_to,is_reply_owned_by_me limit50 reverse=false.

        Follows paging cursors only using the same constructed endpoint with after param.
        """
        items = []
        params = {
            "fields": "id,text,username,timestamp,permalink,replied_to,is_reply_owned_by_me",
            "limit": "50",
            "reverse": "false"
        }
        try:
            resp = self._req("GET", f"/{comment_id}/conversation", params=params.copy())
            items.extend(resp.get("data", []))

            pages = 1
            while pages < max_pages:
                paging = resp.get("paging") or {}
                cursors = paging.get("cursors") or {}
                after = cursors.get("after")
                if not after:
                    break
                page_params = params.copy()
                page_params["after"] = after
                resp = self._req("GET", f"/{comment_id}/conversation", params=page_params)
                items.extend(resp.get("data", []))
                pages += 1
        except Exception:
            raise ThreadsAPIError('Chưa tải được bình luận mới; chưa dùng ngữ cảnh cũ để gửi') from None

        return items

    async def get_messages(self, chat_id: int, limit: int = 20) -> list[ThreadsMessage]:
        """Fetches messages for the specified registered target chat asynchronously."""
        return await asyncio.to_thread(self._get_messages_sync, chat_id, limit)

    def _get_messages_sync(self, chat_id: int, limit: int = 20) -> list[ThreadsMessage]:
        target = self.targets.get(chat_id)
        if not target:
            return []
        if not self.me_id and not self.me_username:
            self.get_me()

        if target.get('type') == 'public_post':
            current = self._req('GET', '/' + target['post_id'], params={'fields':'id,text,username,permalink,timestamp'})
            if str(current.get('id','')) != target['post_id'] or not isinstance(current.get('text'),str) or not current['text'].strip():
                raise ThreadsAPIError('Không đọc được nội dung bài viết đã chọn')
            target['post_text'] = current['text'][:8000]
            target['last_incoming_id'] = target['post_id']
            self._last_public_post = current
            return [ThreadsMessage(id=sha48_from_id(target['post_id']),out=False,raw_text=target['post_text'])]
        post_id = target.get("post_id")
        reply_id = target.get("reply_id")
        current = self._req('GET', f'/{reply_id}', params={'fields': 'id,text,timestamp'})
        if str(current.get('id', '')) != str(reply_id):
            raise ThreadsAPIError('Không xác nhận được bình luận hiện tại')
        target['comment_text'] = current.get('text', '')
        target['comment_timestamp'] = current.get('timestamp', '')

        # 1. Root post context (own out=True)
        root_item = {
            "key": f"post_{post_id}",
            "id_raw": str(post_id),
            "out": True,
            "raw_text": target.get("post_text") or "[Bài viết Threads]",
            "timestamp": target.get("post_timestamp", "")
        }

        # 2. Selected incoming comment context (incoming out=False)
        comment_item = {
            "key": f"comment_{reply_id}",
            "id_raw": str(reply_id),
            "out": False,
            "raw_text": target.get("comment_text") or "",
            "timestamp": target.get("comment_timestamp", "")
        }

        # 3. Replies on /{comment-id}/conversation
        replies_raw = self.get_comment_replies(reply_id)
        reply_items = []
        for r in replies_raw:
            r_user = r.get("username", "")
            is_own = (bool(self.me_username and r_user == self.me_username) or
                      bool(r.get("is_reply_owned_by_me")))
            if not is_own and (not target.get('comment_username') or r_user != target['comment_username']):
                continue
            reply_items.append({
                "key": f"reply_{r.get('id')}",
                "id_raw": str(r.get("id")),
                "out": is_own,
                "raw_text": r.get("text", "") or "[Không có văn bản]",
                "timestamp": r.get("timestamp", "")
            })

        # Sort replies by timestamp
        reply_items.sort(key=lambda x: x.get("timestamp", ""))

        chronological = [root_item, comment_item] + reply_items

        # Update last incoming reply ID
        for item in reversed(chronological):
            if not item["out"]:
                target["last_incoming_id"] = item["id_raw"]
                break

        # Assign stable per-message ordinals persisted in SQLite
        if self.send_db:
            with closing(sqlite3.connect(self.send_db)) as db, db:
                db.execute(
                    "CREATE TABLE IF NOT EXISTS threads_ordinals "
                    "(target_id INTEGER, message_key TEXT, ordinal INTEGER, PRIMARY KEY (target_id, message_key))"
                )
                row = db.execute(
                    "SELECT MAX(ordinal) FROM threads_ordinals WHERE target_id=?",
                    (chat_id,)
                ).fetchone()
                max_ord = row[0] if (row and row[0] is not None) else 0

                assigned = []
                for item in chronological:
                    key = item["key"]
                    existing = db.execute(
                        "SELECT ordinal FROM threads_ordinals WHERE target_id=? AND message_key=?",
                        (chat_id, key)
                    ).fetchone()
                    if existing:
                        ord_id = existing[0]
                    else:
                        max_ord += 1
                        db.execute(
                            "INSERT INTO threads_ordinals VALUES (?, ?, ?)",
                            (chat_id, key, max_ord)
                        )
                        ord_id = max_ord
                    assigned.append(ThreadsMessage(id=ord_id, out=item["out"], raw_text=item["raw_text"]))
        else:
            assigned = [
                ThreadsMessage(id=idx + 1, out=it["out"], raw_text=it["raw_text"])
                for idx, it in enumerate(chronological)
            ]

        # Engine requires returned message objects newest first
        newest_first = list(reversed(assigned))
        return newest_first[:limit] if limit else newest_first

    async def send_message(self, chat_id: int, text: str, **kwargs) -> ThreadsMessage:
        """Sends message asynchronously via to_thread using fixed destination registry."""
        cancelled = threading.Event()
        try:
            return await asyncio.to_thread(self._send_message_sync, chat_id, text, cancelled)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    def _send_message_sync(self, chat_id: int, text: str, cancelled=None) -> ThreadsMessage:
        deadline = time.monotonic() + 90
        if cancelled and cancelled.is_set():
            raise ThreadsAPIError('Đã hủy; chưa tạo bình luận')
        if chat_id not in self.targets:
            raise ValueError("Chat không nằm trong danh sách đăng ký")

        target = self.targets[chat_id]
        reply_to_id = target.get("last_incoming_id") or target.get("reply_id")
        if not reply_to_id:
            raise ValueError("Không tìm thấy ID bình luận để trả lời")

        if not self.me_id:
            self.get_me()

        # Step 1: Create TEXT container: POST /{me-id}/threads
        create_data = {
            "media_type": "TEXT",
            "text": text,
            "reply_to_id": reply_to_id
        }
        res_create = self._req("POST", f"/{self.me_id}/threads", data=create_data)
        creation_id = res_create.get("id")
        if not creation_id:
            raise ThreadsAPIError("Không nhận được creation_id từ Threads API")

        # Allow normal Meta processing time within the engine send timeout.
        container_ready = False
        for _ in range(35):
            if (cancelled and cancelled.is_set()) or time.monotonic() + REQUEST_TIMEOUT + 1 >= deadline:
                break
            time.sleep(1)
            status_res = self._req("GET", f"/{creation_id}", params={"fields": "status,error_message"})
            st = status_res.get("status")
            if st == "FINISHED":
                container_ready = True
                break
            elif st == "ERROR":
                raise ThreadsAPIError("Media container creation status reported ERROR")

        if not container_ready:
            raise ThreadsAPIError("Media container chưa sẵn sàng; chưa publish bình luận")

        # Step 3: Publish container: POST /{me-id}/threads_publish creation_id
        if (cancelled and cancelled.is_set()) or time.monotonic() + REQUEST_TIMEOUT >= deadline:
            raise ThreadsAPIError('Đã hủy hoặc hết thời gian; chưa publish')
        pub_res = self._req("POST", f"/{self.me_id}/threads_publish", data={"creation_id": creation_id})
        pub_id = pub_res.get("id")
        if not pub_id:
            raise ThreadsAPIError("Không nhận được published ID từ Threads API")

        # SQLite INTEGER supports values up to ~9e18
        try:
            num_id = int(pub_id)
            if not (0 < num_id <= 9_000_000_000_000_000_000):
                num_id = sha48_from_id(str(pub_id))
        except (ValueError, TypeError):
            num_id = sha48_from_id(str(pub_id))

        return ThreadsMessage(id=num_id, out=True, raw_text=text)


class ThreadsAPIEngine(Engine):
    """Engine subclass for official Meta Threads Graph API."""

    def __init__(self, data_dir="/data/threads-api", proxy_url="", proxy_key="",
                 api_id=0, api_hash="", access_token=None, client=None):
        target_dir = Path(data_dir)
        if target_dir.name != "threads-api":
            target_dir = target_dir / "threads-api"

        super().__init__(target_dir, proxy_url, proxy_key, api_id, api_hash)

        self.send_timeout = 120
        self.block_uncertain_target = True
        self.max_send_length = 500
        self.owner_path = self.data_dir / 'owner.txt'

        self.token_path = self.data_dir / "token.txt"
        self.access_token = (access_token or os.environ.get("THREADS_ACCESS_TOKEN") or self._load_token() or '').strip() or None

        self.targets_path = self.data_dir / "targets.json"
        self.targets = {}
        self.public_selection_lock = asyncio.Lock()
        self._load_targets()

        self.client = client or ThreadsAPIClient(access_token=self.access_token, send_db=self.send_db)
        self.client.targets = self.targets
        self.client.send_db = self.send_db
        if self.access_token:
            self.client.access_token = self.access_token

        with closing(sqlite3.connect(self.send_db)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS threads_ordinals "
                "(target_id INTEGER, message_key TEXT, ordinal INTEGER, PRIMARY KEY (target_id, message_key))"
            )

    def _load_token(self) -> str | None:
        if self.token_path.exists():
            try:
                tok = self.token_path.read_text("utf-8").strip()
                return tok if tok else None
            except Exception:
                return None
        return None

    def _persist_token(self, token: str):
        temp = self.token_path.with_suffix(".tmp")
        with temp.open("w", encoding="utf-8") as f:
            try:
                os.chmod(temp, 0o600)
            except OSError:
                pass
            f.write(token.strip())
            f.flush()
            os.fsync(f.fileno())
        temp.replace(self.token_path)

    async def configure_token(self, access_token: str) -> dict:
        """Validates new access_token via GET /me BEFORE replacing current stored token."""
        tok = (access_token or "").strip()
        if not tok:
            raise ValueError("Access token không được để trống")

        try:
            val_data = await asyncio.to_thread(self.client.request_func, "GET", "/me", tok, {"fields": "id,username"})
            if not val_data or "id" not in val_data:
                raise ThreadsAPIError("Phản hồi /me không hợp lệ")
        except Exception as exc:
            raise ValueError(f"Xác thực token Threads thất bại: {type(exc).__name__}") from None

        previous_owner = self.owner_path.read_text('utf-8').strip() if self.owner_path.exists() else self.client.me_id
        if self.targets and not previous_owner:
            raise ValueError('Chưa xác định chủ dữ liệu đã lưu; chưa thay token.')
        if previous_owner and str(previous_owner) != str(val_data['id']):
            raise ValueError('Token thuộc tài khoản khác; cần tách dữ liệu trước khi đổi tài khoản.')
        self._persist_token(tok)
        self.owner_path.write_text(str(val_data['id']), encoding='utf-8')
        self.access_token = tok
        self.client.access_token = tok
        self.client.me_id = str(val_data["id"])
        self.client.me_username = str(val_data.get("username", ""))
        self.client._connected = True
        self._public_posts = {}
        self._public_search_queries = set()
        self.connected = True
        self.account = self.client.me_username or self.client.me_id or "Threads"
        self.error = ""
        return {"ok": True, "account": self.account}

    async def search_public(self, query, cursor=''):
        token = self.access_token
        if not token or not self.connected or not self.account:
            raise ThreadsSearchUnavailable('API tìm kiếm chưa sẵn sàng. Kiểm tra kết nối token Threads.')
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        try:
            if (getattr(self, '_search_token_hash', '') != token_hash or
                    time.monotonic() - getattr(self, '_search_checked', 0) >= 300):
                data = await asyncio.to_thread(self.client.request_func, 'GET', '/debug_token', token,
                                              params={'input_token': token})
                if self.access_token != token:
                    raise ThreadsSearchUnavailable('Token vừa thay đổi; chỉ dùng API, chưa tìm kiếm được.')
                info = data.get('data', {})
                self._search_has_scope = info.get('is_valid') is True and 'threads_keyword_search' in info.get('scopes', [])
                self._search_token_hash = token_hash
                self._search_checked = time.monotonic()
                self._public_search_queries = set()
                self._public_posts = {}
            if not self._search_has_scope:
                raise ThreadsSearchUnavailable('Token chưa có quyền threads_keyword_search. Cấp quyền này trong Meta, tạo token mới rồi kết nối lại. Tìm bài công khai còn cần Meta duyệt quyền cho app.')
            params = {'q': query, 'search_type':'TOP', 'fields':'id,text,username,permalink,timestamp', 'limit':'25'}
            if cursor:
                if len(cursor) > 1000 or query not in self._public_search_queries:
                    raise ThreadsSearchUnavailable('Phiên tìm kiếm API đã hết; hãy tìm lại.')
                params['after'] = cursor
            result = await asyncio.to_thread(self.client.request_func, 'GET', '/keyword_search', token, params=params)
            if self.access_token != token or not isinstance(result.get('data'), list) or 'error' in result:
                raise ThreadsSearchUnavailable('API tìm kiếm chưa sẵn sàng. Kiểm tra kết nối token Threads.')
            posts, seen = [], set()
            for row in result['data'][:25]:
                try:
                    url, author, _ = validate_and_normalize_threads_post_url(row.get('permalink', ''))
                except (ValueError, AttributeError):
                    continue
                if url in seen or not isinstance(row.get('text', ''), str):
                    continue
                seen.add(url)
                posts.append({'url':url, 'author':author, 'text':row.get('text', '')[:8000] or '[Bài viết có ảnh hoặc video]',
                              'id':str(row['id']) if isinstance(row.get('id'),(str,int)) and not isinstance(row.get('id'),bool) else '',
                              'timestamp':row.get('timestamp','')})
            if not cursor:
                if posts and not any(p['author'].casefold() != self.account.casefold() for p in posts):
                    raise ThreadsSearchUnavailable('API chỉ trả bài của chính anh. Meta có thể chưa duyệt quyền threads_keyword_search để tìm bài công khai.')
                if len(self._public_search_queries) >= 16:
                    self._public_search_queries.clear()
                self._public_search_queries.add(query)
            if not hasattr(self, '_public_posts'):
                self._public_posts = {}
            if len(self._public_posts) >= 500:
                self._public_posts.clear()
            for post in posts:
                if post['id'].isdigit() and len(post['id']) <= 100:
                    tid=sha48_from_id('public-post:' + post['id'])
                    post['selected']=tid in self.config.watched and self.targets.get(tid,{}).get('post_id')==post['id']
                    self._public_posts[post['id']] = post.copy()
            after = ((result.get('paging') or {}).get('cursors') or {}).get('after')
            after = after if posts and isinstance(after, str) and len(after) <= 1000 else ''
            return {'posts':posts, 'cursor':after, 'query':query, 'account':self.account, 'source':'api', 'cached':False}
        except ThreadsSearchUnavailable:
            raise
        except Exception:
            raise ThreadsSearchUnavailable('Chưa dùng được API tìm kiếm; chỉ dùng API, chưa tìm kiếm được.') from None

    async def select_public_post(self, post_id):
        async with self.public_selection_lock:
            return await self._select_public_post(post_id)

    async def deselect_public_post(self, post_id):
        async with self.public_selection_lock:
            tid=sha48_from_id('public-post:' + post_id)
            config=self.config.model_copy(deep=True)
            config.watched=[cid for cid in config.watched if cid != tid]
            config.auto_chats=[cid for cid in config.auto_chats if cid != tid]
            self.settings_revision += 1
            self.persist_settings(config)
            self.invalidate(tid)
            self.pending.discard(tid)
            return {'ok':True}

    async def _select_public_post(self, post_id):
        if not self.connected:
            raise HTTPException(503, 'Threads API chưa kết nối.')
        post = getattr(self, '_public_posts', {}).get(post_id)
        if not post:
            raise HTTPException(409, 'Bài không còn trong lượt tìm kiếm này. Tìm lại rồi chọn bài.')
        if not post.get('text','').strip() or post['text'] == '[Bài viết có ảnh hoặc video]':
            raise HTTPException(400, 'Bài chưa có văn bản để tạo gợi ý bình luận.')
        tid = sha48_from_id('public-post:' + post_id)
        if tid in self.hidden_chats:
            raise HTTPException(409, 'Hội thoại đã xóa khỏi app. Khôi phục trước khi chọn lại.')
        existing = self.targets.get(tid)
        if existing and (existing.get('type') != 'public_post' or existing.get('post_id') != post_id):
            raise HTTPException(409, 'Mã mục tiêu trùng; chưa chọn bài.')
        if tid not in self.config.watched and len(self.config.watched) >= 30:
            raise HTTPException(400, 'Tối đa 30 bài theo dõi. Bỏ chọn bớt trước khi thêm.')
        target = {'id':tid,'type':'public_post','post_id':post_id,'reply_id':post_id,'last_incoming_id':post_id,
                  'post_text':post['text'],'post_permalink':post['url'],'post_username':post['author'],
                  'name':'@' + post['author'] + ': ' + post['text'][:70]}
        self.targets[tid] = target
        self.chats[tid] = target['name']
        self._persist_targets()
        config = self.config.model_copy(deep=True)
        config.watched = list(dict.fromkeys(config.watched + [tid]))
        config.auto_chats = [c for c in config.auto_chats if c != tid]
        await self.refresh(tid)
        if tid in self.hidden_chats:
            raise HTTPException(409, 'Hội thoại đã xóa khỏi app. Khôi phục trước khi chọn lại.')
        self.settings_revision += 1
        self.persist_settings(config)
        result = {'ok':True,'chat_id':tid,'name':target['name']}
        try:
            if not self.models:
                await self.load_models()
            if config.model not in self.models or (config.backup_model and config.backup_model not in self.models):
                raise ValueError('Unavailable model')
            choice=ManualRequest(model=config.model,backup_model=config.backup_model,style=config.style,styles=config.styles)
            if not await self.generate_once(tid,manual=choice):
                result['generation_error']='Ngữ cảnh hoặc cấu hình đã đổi. Mở bài rồi bấm Tạo gợi ý.'
        except Exception:
            result['generation_error']='Đã chọn bài nhưng AI chưa tạo được gợi ý. Mở bài để tạo lại hoặc đổi model.'
        return result

    async def save_settings(self, config):
        if any(self.targets.get(cid,{}).get('type') == 'public_post' for cid in config.auto_chats):
            raise ValueError('Bài tìm kiếm chỉ gửi bình luận khi anh chọn Gửi; không bật Tự chat.')
        return await super().save_settings(config)

    def followup_due(self, chat_id, now=None):
        if self.targets.get(chat_id,{}).get('type') == 'public_post':
            return False
        return super().followup_due(chat_id,now)

    async def auto_reply(self, chat_id):
        if self.targets.get(chat_id,{}).get('type') != 'public_post':
            await super().auto_reply(chat_id)

    async def generate_once(self, chat_id, manual=None, previous=None, reply_index=None, followup=False, action=''):
        if self.targets.get(chat_id,{}).get('type') == 'public_post':
            followup = False
        return await super().generate_once(chat_id, manual, previous, reply_index, followup, action)

    def _load_targets(self):
        if self.targets_path.exists():
            try:
                data = json.loads(self.targets_path.read_text("utf-8"))
                self.targets = {int(k): v for k, v in data.items()}
                for tid, t in self.targets.items():
                    self.chats[tid] = t.get("name") or f"Threads Target ({tid})"
            except Exception:
                self.targets = {}

    def _persist_targets(self):
        temp = self.targets_path.with_suffix(".tmp")
        with temp.open("w", encoding="utf-8") as f:
            try:
                os.chmod(temp, 0o600)
            except OSError:
                pass
            json.dump({str(k): v for k, v in self.targets.items()}, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        temp.replace(self.targets_path)

    def public_state(self):
        """Returns truthful public state containing NO secrets."""
        state = super().public_state()
        state["platform"] = "threads-api"
        state["connection_method"] = "official-api"
        state["token_configured"] = bool(self.access_token)
        state["dm_supported"] = False
        state["comments_only"] = True
        state["message_api_scope"] = "comments_only"
        return state

    async def _connect(self):
        """Validates account via /me."""
        if not self.access_token:
            self.connected = False
            self.account = ""
            self.error = "Chưa cấu hình Threads API access token"
            if self.client:
                self.client.close()
            return

        try:
            me = await asyncio.to_thread(self.client.get_me)
            if self.targets and not self.owner_path.exists():
                raise ThreadsAPIError('Missing stored target owner')
            if self.owner_path.exists() and self.owner_path.read_text('utf-8').strip() != str(me['id']):
                raise ThreadsAPIError('Account differs from stored targets')
            self.owner_path.write_text(str(me['id']), encoding='utf-8')
            self.account = me.get("username") or str(me.get("id", "")) or "Threads"
            self.client.me_id = str(me["id"])
            self.client.me_username = str(me.get("username", ""))
            self.client._connected = True
            self.connected = True
            self.error = ""
        except Exception:
            self.connected = False
            self.account = ""
            self.error = "Threads API token không hợp lệ hoặc lỗi kết nối"
            if self.client:
                self.client.close()

    async def discover_targets(self) -> list[dict]:
        """Discovers owned posts and incoming comments/replies.

        Enforces:
        - Max 30 watched targets
        - Auto-opt in never implicit (auto_chats never populated automatically)
        - New targets default watched once; user unwatches preserved
        - Ignores own replies
        """
        if not self.connected or not self.client:
            return []

        discovered = []
        try:
            posts = await asyncio.to_thread(self.client.get_owned_threads, 25)
        except Exception:
            self.error = 'Chưa đọc được bài viết qua API; kiểm tra token và quyền threads_basic.'
            return []

        self.error = ''
        me_user = self.client.me_username or ""
        changed = False

        for post in posts:
            if self.stopping:
                break
            post_id = str(post.get("id"))
            if post.get('id') is None or not post_id:
                continue
            try:
                conv_items = await asyncio.to_thread(
                    self.client.get_post_conversation, post_id, MAX_PAGES_PER_POST
                )
            except Exception:
                self.error = 'Chưa đọc được bình luận qua API; kiểm tra quyền threads_read_replies.'
                continue

            for item in conv_items:
                parent = item.get('replied_to') or {}
                parent_id = parent.get('id') if isinstance(parent, dict) else str(parent)
                if parent_id and str(parent_id) != post_id:
                    continue
                author = item.get("username", "")
                is_reply_owned = bool(item.get("is_reply_owned_by_me"))
                # Discovery ignores own replies
                if is_reply_owned or (me_user and author == me_user):
                    continue

                reply_id = str(item.get("id"))
                if item.get('id') is None or not reply_id:
                    continue

                tid = sha48_from_id(reply_id)
                is_new = tid not in self.targets
                label = f"Threads @{author or 'user'} on post {post_id[:8]}"

                target_dict = {
                    "id": tid,
                    "reply_id": reply_id,
                    "last_incoming_id": reply_id,
                    "post_id": post_id,
                    "post_text": post.get("text", ""),
                    "post_permalink": post.get("permalink", ""),
                    "post_timestamp": post.get("timestamp", ""),
                    "comment_text": item.get("text", ""),
                    "comment_username": author,
                    "comment_timestamp": item.get("timestamp", ""),
                    "comment_permalink": item.get("permalink", ""),
                    "name": label,
                    "type": "comment"
                }

                if is_new:
                    self.targets[tid] = target_dict
                    self.chats[tid] = label
                    discovered.append(target_dict)
                    changed = True
                    # Default watch once if under 30 limit; auto_chats never modified
                    if len(self.config.watched) < 30 and tid not in self.config.watched:
                        self.config.watched.append(tid)
                        self.settings_revision += 1
                        self.persist_settings(self.config)
                else:
                    if any(self.targets[tid].get(k) != target_dict[k] for k in ('post_text', 'comment_text')):
                        changed = True
                        self.invalidate(tid)
                    self.targets[tid].update({
                        "post_text": target_dict["post_text"],
                        "comment_text": target_dict["comment_text"],
                    })

        if changed:
            self._persist_targets()
            self.client.targets = self.targets

        return discovered

    async def run(self):
        """Runs periodic loop per 30 seconds discovering and refreshing only watched targets."""
        while not self.stopping:
            try:
                if time.monotonic() < self.retry_after:
                    await asyncio.sleep(min(30, max(0.1, self.retry_after - time.monotonic())))
                    continue

                if not self.access_token:
                    self.connected = False
                    self.account = ""
                    self.error = "Chưa cấu hình Threads API access token"
                    await asyncio.sleep(30)
                    continue

                await self._connect()

                if self.connected:
                    for chat_id in list(self.config.watched):
                        if chat_id in self.chats and (chat_id not in self.jobs or self.jobs[chat_id].done()):
                            try:
                                changed = await self.refresh(chat_id)
                                if changed or (chat_id in self.retry_chats and time.monotonic() >= self.retry_chats[chat_id]) or self.followup_due(chat_id):
                                    self.schedule(chat_id)
                            except Exception:
                                # Per-target errors do not disconnect healthy account
                                pass

                await asyncio.sleep(30)
            except Exception:
                await asyncio.sleep(15)

    async def add_url(self, url: str) -> dict:
        """Validates exact threads post URL and resolves registered permalink."""
        canonical_url, user, post_id = validate_and_normalize_threads_post_url(url)

        def normalized(value):
            try:
                return validate_and_normalize_threads_post_url(value)[0]
            except (ValueError, TypeError):
                return ''

        def matching():
            exact = [tid for tid, t in self.targets.items()
                     if str(t.get('reply_id')) == post_id or normalized(t.get('comment_permalink')) == canonical_url]
            if len(exact) == 1:
                return exact[0]
            roots = [tid for tid, t in self.targets.items()
                     if str(t.get('post_id')) == post_id or normalized(t.get('post_permalink')) == canonical_url]
            if len(roots) > 1 or len(exact) > 1:
                raise ValueError('Bài có nhiều bình luận; hãy chọn mục trong danh sách hoặc thêm liên kết bình luận cụ thể.')
            return roots[0] if roots else None

        matching_tid = matching()
        if matching_tid is None:
            if not self.connected:
                await self._connect()
            if self.connected:
                await self.discover_targets()
                matching_tid = matching()
        if matching_tid is None:
            raise ValueError('Không tìm thấy bài viết hoặc bình luận đã đồng bộ. API chỉ hỗ trợ bài viết chính chủ và bình luận trên đó.')

        target = self.targets[matching_tid]
        if matching_tid in self.hidden_chats:
            raise ValueError('Hội thoại đã xóa khỏi app. Khôi phục trước khi thêm lại.')
        if matching_tid not in self.config.watched and len(self.config.watched) < 30:
            self.config.watched.append(matching_tid)
            self.settings_revision += 1
            self.persist_settings(self.config)
            self.schedule(matching_tid)

        return target

    def close(self):
        """Closes engine and client cleanly with no external side effects."""
        self.stopping = True
        self.connected = False
        if self.client:
            self.client.close()
