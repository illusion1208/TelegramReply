"""One idle session shared by every mounted inbox; background workers are unaffected."""
import hashlib
import hmac
import json
import secrets
import time
from pathlib import Path
from urllib.parse import quote, urlsplit

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import FileResponse, JSONResponse, RedirectResponse


def password_record(password):
    salt = secrets.token_bytes(16)
    return {'salt': salt.hex(), 'hash': hashlib.scrypt(password.encode(), salt=salt, n=16384, r=8, p=1).hex()}


class IdleLock(BaseHTTPMiddleware):
    def __init__(self, app, credential, clock=time.monotonic):
        super().__init__(app)
        self.credential, self.clock = credential, clock
        self.sessions, self.failures = {}, {}

    async def dispatch(self, request, call_next):
        if request.url.hostname not in ('192.168.50.222','127.0.0.1','localhost','testserver'):
            return JSONResponse({'detail':'Invalid host'}, status_code=400)
        path, now = request.url.path, self.clock()
        self.sessions = {key: stamp for key, stamp in self.sessions.items() if now-stamp < 3600}
        self.failures = {key: stamps for key, stamps in self.failures.items() if stamps and now-stamps[-1] < 60}
        if path == '/health':
            return await call_next(request)
        if path == '/unlock' and request.method == 'GET':
            response = FileResponse(Path(__file__).parent / 'static' / 'unlock.html')
        elif path == '/auth/session' and request.method == 'GET':
            response = JSONResponse({'enabled':True, 'locked': request.cookies.get('reply_session') not in self.sessions})
        elif path in ('/auth/unlock', '/auth/activity') and request.method == 'POST':
            origin = request.headers.get('origin')
            if request.headers.get('x-requested-with') != 'TelegramReply' or (origin and (urlsplit(origin).scheme not in ('http','https') or urlsplit(origin).netloc != request.headers.get('host'))):
                response = JSONResponse({'detail':'Yêu cầu không hợp lệ'}, status_code=403)
            elif path == '/auth/activity':
                key = request.cookies.get('reply_session')
                if key not in self.sessions:
                    response = JSONResponse({'detail':'Vui lòng nhập mật khẩu để tiếp tục'}, status_code=401)
                else:
                    self.sessions[key] = now
                    response = JSONResponse({'ok':True})
            else:
                address = request.client.host if request.client else 'unknown'
                failures = [t for t in self.failures.get(address, []) if now-t < 60]
                total = sum(len(stamps) for stamps in self.failures.values())
                if len(failures) >= 5 or total >= 50:
                    response = JSONResponse({'detail':'Nhập sai nhiều lần. Vui lòng đợi 1 phút.'}, status_code=429)
                else:
                    # Bound input before parsing; do not retain the supplied password.
                    body = bytearray()
                    async for chunk in request.stream():
                        body.extend(chunk)
                        if len(body) > 1024:
                            break
                    try:
                        password = json.loads(body).get('password', '') if len(body) <= 1024 else ''
                        valid = isinstance(password, str) and 0 < len(password) <= 128 and hmac.compare_digest(
                            hashlib.scrypt(password.encode(), salt=bytes.fromhex(self.credential['salt']), n=16384, r=8, p=1).hex(), self.credential['hash'])
                    except (ValueError, TypeError, AttributeError):
                        valid = False
                    if not valid:
                        self.failures[address] = failures + [now]
                        response = JSONResponse({'detail':'Mật khẩu chưa đúng'}, status_code=401)
                    else:
                        self.failures.pop(address, None)
                        self.sessions.pop(request.cookies.get('reply_session'), None)
                        if len(self.sessions) >= 64:
                            self.sessions.pop(min(self.sessions, key=self.sessions.get))
                        key = secrets.token_urlsafe(32)
                        self.sessions[key] = now
                        response = JSONResponse({'ok':True})
                        response.set_cookie('reply_session', key, httponly=True, samesite='strict', secure=request.url.scheme == 'https', path='/')
        elif request.cookies.get('reply_session') not in self.sessions:
            if request.method == 'GET' and '/api/' not in path:
                response = RedirectResponse('/unlock?next=' + quote(path, safe=''), status_code=303)
            else:
                response = JSONResponse({'detail':'Vui lòng nhập mật khẩu để tiếp tục'}, status_code=401)
        else:
            return await call_next(request)
        response.headers.update({'Cache-Control':'no-store','X-Frame-Options':'DENY','X-Content-Type-Options':'nosniff','Referrer-Policy':'no-referrer', 'Content-Security-Policy':"default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"})
        return response
