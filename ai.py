import json
import re
import urllib.request
from urllib.error import HTTPError
from core import MAX_IMAGES, PUBLIC_REPLY_COUNT, REPLY_COUNT, build_memory_prompt, build_prompt, parse_memory, parse_replies, valid_endpoint

MAX_REQUEST_BYTES = 256 * 1024
MAX_RESPONSE_BYTES = 128 * 1024
MAX_IMAGE_BYTES = 4 * 1024 * 1024
REPLY_MAX_TOKENS = 3000


class ImagesRejected(ValueError):
    """The endpoint refused a request because of its attached images."""


def comparable(text):
    return ' '.join(re.sub(r'[\W_]+', ' ', text.casefold()).split())


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ValueError('Proxy chuyển hướng; kiểm tra lại địa chỉ')


def request_models(base, key):
    if not valid_endpoint(base):
        raise ValueError('Địa chỉ API không hợp lệ')
    req = urllib.request.Request(base.rstrip('/') + '/models',
        headers={'Authorization': 'Bearer ' + key})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    with opener.open(req, timeout=15) as response:
        raw = response.read(1048577)
    if len(raw) > 1048576:
        raise ValueError('Danh sách model quá lớn')
    data = json.loads(raw)['data']
    if not isinstance(data, list):
        raise ValueError('Danh sách model không hợp lệ')
    return sorted({item['id'] for item in data if isinstance(item, dict)
                   and isinstance(item.get('id'), str) and item['id'].strip()}, key=str.casefold)


def request_replies(config, messages, previous=None, followup=False, public_comment=False, personalization=None):
    base, model, key, enabled, style = config
    if not enabled:
        raise ValueError('Cần bật AI')
    personal = personalization or {}
    images = [image for image in personal.get('images') or []
              if isinstance(image.get('data'), bytes) and 0 < len(image['data']) <= MAX_IMAGE_BYTES][:MAX_IMAGES]
    personal = {**personal, 'images': images}
    prompt = build_prompt(messages, style, previous, followup=followup, public_comment=public_comment, personalization=personal)
    count = PUBLIC_REPLY_COUNT if public_comment else REPLY_COUNT
    allowance = sum(len(image['data']) * 4 // 3 + 64 for image in images)
    try:
        raw = request_completion(base, model, key, prompt, temperature=0.7, max_tokens=REPLY_MAX_TOKENS,
                                 limit=MAX_REQUEST_BYTES + allowance)
    except HTTPError as exc:
        if images and exc.code in (400, 413, 415, 422):
            raise ImagesRejected('Model chưa nhận ảnh') from None
        raise
    result = parse_replies(raw, count)
    effective = result.replies
    index = (personalization or {}).get('reply_index')
    if index is not None and previous:
        effective = previous.copy()
        effective[index] = result.replies[index]
    if len(effective) == REPLY_COUNT and index in (None, 2, 3):
        creative = [re.sub(r'[\W_]+', ' ', text.casefold()).strip() or text.strip()
                    for text in effective[2:]]
        if creative[0] == creative[1]:
            raise ValueError('Hai gợi ý sáng tạo bị trùng')
    if not public_comment:
        mood = result.mood or {}
        guess = mood.get('guess', '')
        notes = [guess if guess.casefold().rstrip('.') != 'chưa rõ' else '', mood.get('signals', ''),
                 (result.best or {}).get('reason', '')]
        notes.extend((result.read or {}).values())
        notes.extend((result.goal or {}).get(key, '') for key in ('concerns', 'next'))
        notes.append(personal.get('goal', ''))
        prior_goal = personal.get('goal_progress') or {}
        notes.extend(prior_goal.get(key, '') for key in ('concerns', 'next'))
        for direction in result.directions:
            notes.extend(direction.values())
        # Compare normalized whole phrases, including short notes, without matching partial words.
        phrases = {comparable(note) for note in notes if isinstance(note, str)} - {''}
        for reply in result.replies:
            body = comparable(reply)
            note_label = re.search(r'\b(nhận xét riêng|nhận xét tâm trạng|độ tin cậy|mood|hợp nhất lúc này|đọc ý|ẩn ý)\s*:', reply.casefold())
            if note_label or any(re.search(r'(?<!\w)' + re.escape(note) + r'(?!\w)', body) for note in phrases):
                raise ValueError('AI đã trộn nhận xét riêng vào bản nháp')
    return result


def request_contact_memory(base, model, key, messages, profile):
    return parse_memory(request_completion(base, model, key, build_memory_prompt(messages, profile), temperature=0.2))


def request_completion(base, model, key, messages, temperature, max_tokens=2000, limit=MAX_REQUEST_BYTES):
    if not valid_endpoint(base) or not model.strip():
        raise ValueError('Cần endpoint/model hợp lệ')
    body = json.dumps({'model': model, 'messages': messages, 'temperature': temperature, 'max_tokens': max_tokens},
                      ensure_ascii=False).encode('utf-8')
    if len(body) > limit:
        raise ValueError('Ngữ cảnh AI quá lớn')
    req = urllib.request.Request(base.rstrip('/') + '/chat/completions', data=body,
        headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + key})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    with opener.open(req, timeout=40) as response:
        raw = response.read(MAX_RESPONSE_BYTES + 1)
    if len(raw) > MAX_RESPONSE_BYTES:
        raise ValueError('Phản hồi AI quá lớn')
    choice = json.loads(raw)['choices'][0]
    if choice.get('finish_reason') != 'stop':
        raise ValueError('AI chưa hoàn tất câu trả lời; thử tạo lại')
    return choice['message']['content']
