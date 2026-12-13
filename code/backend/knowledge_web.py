"""Prefer school-controlled sources for public campus questions."""

import ipaddress
import re
from urllib.parse import urlsplit, urlunsplit

from fastapi import HTTPException

import web_search


_ACADEMIC_SUFFIXES = ('edu.cn', 'ac.cn', 'edu.hk', 'edu.mo', 'edu.tw', 'edu.au', 'ac.uk', 'edu')
_TOPIC = re.compile(r'竞赛|比赛|大赛|校赛|赛区|赛事|杯|创新训练|大创|科研项目|实践项目|校内选拔|校内通知|校园公告|'
                    r'学校通知|学校官网|学校公告|教务|校历|奖学金|助学金')
_LOOKUP = re.compile(r'查(?:一?下|询|看|找)|公告|通知|还有|剩[余多几]|报名|申报|截止|结束|开始|几[天号月日时]|'
                     r'什么时候|什么时间|哪(?:天|日|个|里|些)|时间|延期|延长|推迟|更新|安排|推荐|最新|是否|能不能|怎么')
_PRIVATE = re.compile(r'姓名|实名|我叫|本人叫|我的名字|个人信息|学生证|学号|手机号|证件号|证书编号|身份证|银行卡|护照|'
                      r'联系[方式人]|邮箱|住址|验证码|api\s*key|密[钥码]|微信号|电话|https?://|www\.|[\w.+-]+@[\w.-]+|\d{8,}', re.I)
_PERSONAL_TASK = re.compile(r'简历|自我介绍|润色|求职|个人陈述|申请文书|作品集|推荐信')
_NO_WEB = re.compile(r'(?:不(?:用|要|必|许|需要)|别|禁止)(?:再|去)?(?:联网|上网|搜(?:索)?(?:网站|网页|官网)?|查(?:网|官网))|只(?:看|用|根据|参考)(?:我上传的|本地|知识库)')
_CURRENT = re.compile(r'官网|公告|公开通知|最近|近期|最新|今年|现在|正在报名|还(?:能|可以)报名|查(?:一?下|询|找)')
_CAMPUS_SUBJECTS = ('数学建模', '数学', '编程', '软件', '人工智能', '创新创业', '英语', '电子设计', '机器人', '奖学金', '助学金', '校历', '教务')
_PUBLIC_EVENTS = ('蓝桥杯', '华为ICT大赛', '传智杯', '挑战杯', '互联网+', '数学建模竞赛', '大学生数学竞赛')
_PUBLIC_SUFFIX = r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?'


def _hostname(value):
    try:
        parts = urlsplit(value)
        if (parts.scheme not in ('http', 'https') or not parts.hostname or parts.username is not None or
                parts.password is not None or parts.port is not None):
            return None
        host = parts.hostname.rstrip('.').encode('idna').decode('ascii').lower()
        if len(host) > 253 or '.' not in host or host.endswith(('.localhost', '.local', '.internal', '.test', '.invalid')):
            return None
        labels = host.split('.')
        if not all(re.fullmatch(_PUBLIC_SUFFIX, label) for label in labels) or not re.search('[a-z]', labels[-1]):
            return None
        try:
            ipaddress.ip_address(host)
        except ValueError:
            return host
    except (ValueError, UnicodeError):
        return None
    return None


def school_url(value):
    """Normalize a school's web URL or reject inputs that have no public hostname."""
    value = value.strip()
    if not value:
        return ''
    if len(value) > 512 or '\\' in value or any(char.isspace() or ord(char) < 32 for char in value):
        raise ValueError('请填写学校官网网址，例如 https://www.example.edu.cn')
    if '://' not in value:
        value = 'https://' + value
    host = _hostname(value)
    if not host:
        raise ValueError('请填写学校官网网址，例如 https://www.example.edu.cn')
    parts = urlsplit(value)
    return urlunsplit((parts.scheme, host, parts.path.rstrip('/'), '', ''))


def _academic_root(host):
    labels = host.split('.')
    for suffix in _ACADEMIC_SUFFIXES:
        if host.endswith('.' + suffix):
            return '.'.join(labels[-(suffix.count('.') + 2):])
    return None


def _same_site(host, root):
    return host == root or host.endswith('.' + root)


def declines_web(text):
    return bool(_NO_WEB.search(text))


def wants_school_lookup(text):
    return bool(_TOPIC.search(text) and _LOOKUP.search(text) and not _PRIVATE.search(text)
                and not _PERSONAL_TASK.search(text) and not declines_web(text))


def personal_campus_query(text, web_enabled):
    """Build the public part of a personal campus request from known topics."""
    if declines_web(text) or not _TOPIC.search(text) or not (web_enabled or _CURRENT.search(text)):
        return ''
    clauses = re.split(r'[，,。；;\n]', text)
    request = next((part for part in reversed(clauses) if _TOPIC.search(part) and _LOOKUP.search(part)), text)
    subjects = [topic for topic in _CAMPUS_SUBJECTS if topic in request]
    compact = re.sub(r'\s+', '', request).lower()
    named_events = [event for event in _PUBLIC_EVENTS if event.lower() in compact]
    if re.search(r'竞赛|比赛|大赛|赛事|项目|赛项|参赛', text):
        return ' '.join(['学校官网', *(named_events or subjects)[:3], '近期竞赛 报名 参赛资格 公告'])
    return ' '.join(['学校官网', *subjects[:3], '最新通知 公告'])


def _find_school_host(name, search):
    if not name or _PRIVATE.search(name):
        return None
    escaped_name = re.escape(name)
    trailing_title = r'首页|官网|官方网站|主页|校园网'
    if re.search(r'[\u3400-\u9fff]', name):
        english_school = r'[A-Z][A-Za-z .&()-]{0,90}\b(?:University|College|Institute|Polytechnic|Academy)\b[A-Za-z .&()-]*'
        trailing_title += '|' + english_school
    school_title = re.compile(rf'^(?:首页\s*[-—_|·｜]\s*)?{escaped_name}'
                              rf'(?:\s*[-—_|·｜]?\s*(?:{trailing_title}))?$', re.I)
    roots = set()
    for result in search(f'{name} 官方网站'):
        url = result.get('url', '')
        if not web_search.is_web_url(url):
            continue
        host = _hostname(url)
        root = _academic_root(host) if host else None
        path = urlsplit(url).path.lower().rstrip('/')
        if (root and path in ('', '/index.html', '/index.htm', '/default.htm', '/main.htm') and
                school_title.fullmatch(result.get('title', '').strip())):
            roots.add(root)
    return next(iter(roots)) if len(roots) == 1 else None


def official_lookup(text, *, school_name='', school_url='', search=None):
    """Search the school site using only the current public question and school settings."""
    if not (school_name or school_url) or not wants_school_lookup(text):
        return [], None
    search = search or web_search.search
    root = None
    try:
        host = _hostname(school_url) if school_url else None
        name = ' '.join(school_name.split())[:50]
        if host:
            root = _academic_root(host) or host.removeprefix('www.')
        else:
            root = _find_school_host(name, search)
        if not root:
            return [], '请填写学校官网链接，以便核对公告来源。'

        # A caller's search operators must not override the school domain restriction.
        question = re.sub(r'(?i)(?:-?(?:site|lang|before|after|filetype):\S+|\bOR\b)', ' ', text)
        question = ' '.join(question.split())
        suffix = f' site:{root}'
        query = question[:web_search.MAX_QUERY_LENGTH - len(suffix)].strip() + suffix
        results = []
        seen = set()
        for result in search(query):
            url = result['url']
            result_host = _hostname(url) if web_search.is_web_url(url) else None
            if result_host and _same_site(result_host, root) and url not in seen:
                seen.add(url)
                results.append({**result, 'number': len(results) + 1})
        return (results, None) if results else ([], '这次没有在学校官网找到相关公告。')
    except HTTPException as error:
        if error.status_code == 404:
            return [], '这次没有在学校官网找到相关公告。' if root else '请填写学校官网链接，以便核对公告来源。'
        return [], '学校官网检索暂不可用。'
