"""Bounded raster download from the Zalo CDN, with no redirects or browser tracking."""
from http.client import HTTPSConnection
from urllib.parse import urlsplit


def download_preview(url):
    parsed = urlsplit(url)
    host = parsed.hostname or ''
    if (parsed.scheme != 'https' or parsed.username or parsed.password or parsed.port not in (None,443)
            or not (host == 'zalo-api.zadn.vn' or any(host == domain or host.endswith('.'+domain) for domain in ('zdn.vn','zaloapp.com')))):
        raise ValueError('Invalid media host')
    connection = HTTPSConnection(host, timeout=10)
    try:
        connection.request('GET', parsed.path + ('?'+parsed.query if parsed.query else ''), headers={'User-Agent':'ReplyAssistant/1.0'})
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError('Media unavailable')
        content = response.read(10*1024*1024+1)
        if len(content) > 10*1024*1024:
            raise ValueError('Media too large')
        if content.startswith(b'\x89PNG\r\n\x1a\n'):
            kind = 'image/png'
        elif content.startswith(b'\xff\xd8\xff'):
            kind = 'image/jpeg'
        elif content[:6] in (b'GIF87a',b'GIF89a'):
            kind = 'image/gif'
        elif content[:4] == b'RIFF' and content[8:12] == b'WEBP':
            kind = 'image/webp'
        else:
            raise ValueError('Unsupported raster format')
        return content, kind
    finally:
        connection.close()
