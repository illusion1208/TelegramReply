import json
import re
import urllib.request
from core import PUBLIC_REPLY_COUNT, REPLY_COUNT, build_memory_prompt, build_prompt, parse_memory, parse_replies, valid_endpoint

MAX_REQUEST_BYTES = 256 * 1024
MAX_RESPONSE_BYTES = 128 * 1024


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
    prompt = build_prompt(messages, style, previous, followup=followup, public_comment=public_comment, personalization=personalization)
    count = PUBLIC_REPLY_COUNT if public_comment else REPLY_COUNT
    result = parse_replies(request_completion(base, model, key, prompt, temperature=0.7), count)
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
    if not (followup or public_comment):
        mood = result.mood or {}
        guess = mood.get('guess', '').casefold()
        signals = mood.get('signals', '').casefold()
        reason = (result.best or {}).get('reason', '').casefold()
        for reply in result.replies:
            body = ' '.join(reply.casefold().split())
            copied_guess = guess not in ('', 'chưa rõ') and (body == guess or (len(guess.split()) >= 3 and guess in body))
            note_label = re.search(r'\b(nhận xét riêng|nhận xét tâm trạng|độ tin cậy|mood|hợp nhất lúc này)\s*:', body)
            if (note_label or copied_guess or (len(signals) >= 18 and signals in body)
                    or (reason and (reason == body or (len(reason) >= 18 and reason in body)))):
                raise ValueError('AI đã trộn nhận xét riêng vào bản nháp')
    return result


def request_contact_memory(base, model, key, messages, profile):
    return parse_memory(request_completion(base, model, key, build_memory_prompt(messages, profile), temperature=0.2))


def request_completion(base, model, key, messages, temperature):
    if not valid_endpoint(base) or not model.strip():
        raise ValueError('Cần endpoint/model hợp lệ')
    body = json.dumps({'model': model, 'messages': messages, 'temperature': temperature, 'max_tokens': 2000},
                      ensure_ascii=False).encode('utf-8')
    if len(body) > MAX_REQUEST_BYTES:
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
