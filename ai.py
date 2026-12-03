import json
import urllib.request
from core import build_prompt, parse_replies, valid_endpoint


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
    if not enabled or not valid_endpoint(base) or not model.strip():
        raise ValueError('Cần bật AI và nhập endpoint/model hợp lệ')
    body = json.dumps({'model': model, 'messages': build_prompt(messages, style, previous, followup=followup, public_comment=public_comment, personalization=personalization),
                       'temperature': 0.7, 'max_tokens': 2000}).encode('utf-8')
    req = urllib.request.Request(base.rstrip('/') + '/chat/completions', data=body,
        headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + key})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    with opener.open(req, timeout=40) as response:
        raw = response.read(131073)
    if len(raw) > 131072:
        raise ValueError('Phản hồi AI quá lớn')
    choice = json.loads(raw)['choices'][0]
    if choice.get('finish_reason') != 'stop':
        raise ValueError('AI chưa hoàn tất câu trả lời; thử tạo lại')
    return parse_replies(choice['message']['content'])
