"""Local Qiyu workspace API."""
import asyncio
import base64
import binascii
import hashlib
import json
import os
import re
import sqlite3
import time
import threading
import uuid
from contextlib import asynccontextmanager, contextmanager
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import quote as url_quote

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator
import deepseek_provider as deepseek
import archive
import data_control
import knowledge
import knowledge_impact
import knowledge_web
import memory_retrieval
import opportunities
import opportunity_live
import opportunity_records
import planning
import web_search
from reminders import request_candidate, resolve_time

generate_reply = deepseek.generate
judge_memories = deepseek.extract_memories
nominate_challenge = deepseek.nominate_challenge
analyze_challenge = deepseek.analyze_challenge
judge_archive = deepseek.extract_archive
judge_portrait = deepseek.summarize_portrait
_turn_locks = {}
_turn_locks_guard = threading.Lock()


@contextmanager
def turn_lock(who, turn_id):
    key = (who, turn_id)
    with _turn_locks_guard:
        item = _turn_locks.setdefault(key, [threading.Lock(), 0])
        item[1] += 1
    try:
        with item[0]: yield
    finally:
        with _turn_locks_guard:
            item[1] -= 1
            if item[1] == 0: del _turn_locks[key]

DB = Path(os.environ.get('QIYU_DB', Path(__file__).parent / 'data' / 'qiyu.sqlite3'))


@asynccontextmanager
async def lifespan(_app):
    with db() as c:
        jobs = c.execute("SELECT owner,id FROM backfill_jobs WHERE status IN ('queued','running')").fetchall()
    for job in jobs:
        schedule_backfill(job['owner'], job['id'])
    yield


app = FastAPI(title='Qiyu local memory demo', version='0.9.2', lifespan=lifespan)


def uid(): return str(uuid.uuid4())
def now(): return int(time.time() * 1000)


@contextmanager
def db():
    DB.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB, timeout=20)
    conn.row_factory = sqlite3.Row
    conn.executescript('''
    PRAGMA foreign_keys=ON;
    PRAGMA secure_delete=ON;
    CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY,owner TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS libraries(owner TEXT,id TEXT,name TEXT,PRIMARY KEY(owner,id));
    CREATE TABLE IF NOT EXISTS contexts(owner TEXT,id TEXT,cid TEXT,bid TEXT,PRIMARY KEY(owner,id));
    CREATE TABLE IF NOT EXISTS messages(owner TEXT,id TEXT,cid TEXT,sid TEXT,bid TEXT,text TEXT,created INTEGER,PRIMARY KEY(owner,id));
    CREATE TABLE IF NOT EXISTS memories(owner TEXT,id TEXT,bid TEXT,source TEXT,content TEXT,kind TEXT,slot TEXT,status TEXT,created INTEGER,updated INTEGER,expires INTEGER,version INTEGER DEFAULT 1,PRIMARY KEY(owner,id));
    CREATE TABLE IF NOT EXISTS events(owner TEXT,id TEXT,memory TEXT,action TEXT,before TEXT,after TEXT,created INTEGER);
    CREATE TABLE IF NOT EXISTS turns(owner TEXT,id TEXT,hash TEXT,result TEXT,PRIMARY KEY(owner,id));
    CREATE TABLE IF NOT EXISTS settings(owner TEXT PRIMARY KEY,value TEXT);
    CREATE TABLE IF NOT EXISTS deleted_conversations(owner TEXT,cid TEXT,PRIMARY KEY(owner,cid));
    CREATE TABLE IF NOT EXISTS challenges(
        owner TEXT,id TEXT,cid TEXT,sid TEXT,bid TEXT,source TEXT,memory TEXT,version INTEGER,
        goals TEXT,status TEXT,decision TEXT,result TEXT,created INTEGER,PRIMARY KEY(owner,id)
    );
    CREATE INDEX IF NOT EXISTS challenge_conversation ON challenges(owner,cid,status);
    CREATE TABLE IF NOT EXISTS closed_challenge_scopes(owner TEXT,cid TEXT,sid TEXT,PRIMARY KEY(owner,cid,sid));
    CREATE TABLE IF NOT EXISTS followups(owner TEXT,memory TEXT,allowed INTEGER,due INTEGER,PRIMARY KEY(owner,memory));
    CREATE TABLE IF NOT EXISTS reminders(
        owner TEXT,id TEXT,content TEXT,due INTEGER,status TEXT,PRIMARY KEY(owner,id)
    );
    CREATE INDEX IF NOT EXISTS reminder_due ON reminders(owner,status,due);
    CREATE TABLE IF NOT EXISTS backfill_jobs(
        owner TEXT,id TEXT,bid TEXT,category TEXT,start INTEGER,end INTEGER,status TEXT,
        total INTEGER,processed INTEGER,recorded INTEGER,failed INTEGER,created INTEGER,PRIMARY KEY(owner,id)
    );
    CREATE TABLE IF NOT EXISTS backfill_items(owner TEXT,job TEXT,source TEXT,PRIMARY KEY(owner,job,source));
    CREATE INDEX IF NOT EXISTS message_scope_date ON messages(owner,bid,created);
    ''' + archive.SCHEMA + planning.SCHEMA + data_control.SCHEMA + opportunity_records.SCHEMA + knowledge.SCHEMA)
    try:
        conn.execute('BEGIN IMMEDIATE')
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally: conn.close()


@app.middleware('http')
async def local_only(request: Request, call_next):
    if request.method not in ('GET', 'HEAD'):
        origin = request.headers.get('origin')
        if origin and origin not in {'http://127.0.0.1:5173', 'http://localhost:5173', 'http://127.0.0.1:8765',
                                     os.environ.get('QIYU_ORIGIN')}:
            return Response(status_code=403)
    return await call_next(request)


def owner(request, *, check_workspace=True):
    token = request.cookies.get('qiyu_session')
    with db() as c:
        row = c.execute('SELECT owner FROM sessions WHERE token=?', (token,)).fetchone()
    if not row: raise HTTPException(401, '请刷新页面以初始化本地空间')
    expected = request.headers.get('X-Qiyu-Workspace')
    if check_workspace and expected and expected != row['owner']:
        raise HTTPException(409, '数据空间已重置，请刷新页面')
    return row['owner']


def permissions(c, who):
    row = c.execute('SELECT value FROM settings WHERE owner=?', (who,)).fetchone()
    return json.loads(row['value']) if row else {'health': False, 'finance': False, 'relationship': False}


def categories(text):
    groups = {
        'health': r'健康|医院|疾病|生病|药|抑郁|焦虑|病史|诊断|失眠|血压|身体|疼痛|自残|自杀',
        'finance': r'财务|收入|工资|存款|负债|贷款|银行卡|余额|投资|欠钱|月薪|理财|资产|债务',
        'relationship': r'感情|恋爱|女友|男友|女朋友|男朋友|伴侣|分手|离婚|性生活|性取向|前任|结婚|暗恋',
        'private': r'身份证|手机号|电话号码|家庭住址|密码|密钥|验证码|精确位置|银行卡号|(?<!\d)1[3-9]\d{9}(?!\d)|(?<!\d)\d{15,19}[Xx]?(?!\d)',
    }
    return [k for k, pattern in groups.items() if re.search(pattern, text)]


def allowed(c, who, text):
    p = permissions(c, who)
    return all(p.get(k, False) for k in categories(text))


def library(c, who, bid):
    if not c.execute('SELECT id FROM libraries WHERE owner=? AND id=?', (who, bid)).fetchone():
        raise HTTPException(404, '记忆库不存在或不属于当前空间')


def visible(c, who, bid):
    rows = c.execute('''SELECT m.*, COALESCE(f.allowed,0) AS followup_allowed FROM memories m
        LEFT JOIN followups f ON f.owner=m.owner AND f.memory=m.id
        WHERE m.owner=? AND m.bid=? ORDER BY m.created DESC,m.rowid DESC''', (who, bid)).fetchall()
    result = []
    for row in rows:
        m = dict(row)
        source = c.execute('SELECT * FROM messages WHERE owner=? AND id=? AND bid=?', (who, m['source'], bid)).fetchone()
        if not source: continue
        m['sourceMessage'] = dict(source)
        if c.execute('SELECT 1 FROM deleted_conversations WHERE owner=? AND cid=?', (who, source['cid'])).fetchone():
            continue
        if m['status'] == 'active' and m['expires'] < now(): m['status'] = 'expired'
        if m['status'] == 'active' and not allowed(c, who, source['text'] + m['content']): m['status'] = 'paused'
        m['confidence'] = '用户明确表达' if m['version'] == 1 else '用户已纠正'
        result.append(m)
    return result


def extract(text):
    if re.search(r'假设|假如|如果|比如|例如|他说|她说|你说|引用|扮演|小说|故事|[“”「」"]', text): return []
    result = []
    for part in re.split(r'[。！？\n；;]', text):
        part = part.strip()
        if not 4 <= len(part) <= 220: continue
        if re.match(r'^(我(的目标是|计划|打算|想在|准备|决定)|今年我要)', part):
            kind, slot = 'goal', 'goal:' + part[:10]
        elif re.match(r'^(我(喜欢|不喜欢|希望|习惯|偏好|更喜欢|讨厌)|请(先|不要|别)|以后(请|别|不要)|记住[，,:：]?我)', part) \
                or knowledge_impact.explicit_preference(part):
            kind, slot = 'preference', ('communication' if re.search('回复|回答|建议|分析|共情|安慰|倾听', part) else 'preference:' + part[:12])
        elif (re.match(r'^(我(是|目前是|现在是|今年读|就读于|在读)|本人是)', part)
              or knowledge.SCHOOL_AFFILIATION.search(part)) and not re.search(r'[?？]|[吗呢]$', part):
            kind, slot = 'fact', 'fact:' + part[:12]
        else: continue
        result.append((part, kind, slot))
    return result


def choose_memories(text):
    # Preserve the complete source clause, including negation and qualifications.
    if re.search(r'不要记|别记|不想.*记|不要保存|不保存|不记录|不要记录', text):
        return [], 'none', False
    if re.search(r'假设|假如|如果|比如|例如|他说|她说|你说|引用|扮演|小说|故事|[“”「」"]', text):
        return [], 'none', False
    # A source span may contain commas, e.g. a list of languages or awards.
    boundary = r'[。！？!?；;，,\n]'
    failed = False
    try:
        proposed = judge_memories(text)
    except HTTPException:
        proposed, failed = [], True
    accepted = []
    for item in proposed[:deepseek.MAX_MEMORY_CANDIDATES]:
        if not isinstance(item, dict): continue
        quote, kind = item.get('quote'), item.get('kind')
        if not isinstance(quote, str) or kind not in ('fact', 'preference', 'goal'): continue
        quote = quote.strip('。！？\n；; ')
        if not 4 <= len(quote) <= 220 or re.search(r'[?？]|[吗呢]$', quote): continue
        if re.match(r'^(你|他|她|(?:我(?:该|要|需要|可以|应该)?)?(?:怎么|如何|为什么|能不能|要不要))', quote): continue
        # Bound both ends so a positive fragment cannot be cut out of a negation.
        span = rf'(?:^|{boundary})\s*{re.escape(quote)}\s*(?=$|[。！!；;，,\n])'
        if not re.search(span, text): continue
        accepted.append((quote, kind, kind + ':' + quote[:12]))
    if accepted: return list(dict.fromkeys(accepted)), 'ai', False
    fallback = [] if re.search(r'[?？]|[吗呢][。！!]*$', text) else extract(text)
    return fallback, 'rules' if fallback else 'none', failed


class LibraryInput(BaseModel):
    id: str = Field(min_length=1, max_length=80)
    name: str = Field(min_length=1, max_length=24)


class Turn(BaseModel):
    id: str = Field(min_length=1, max_length=80)
    conversation: str = Field(min_length=1, max_length=80)
    segment: str = Field(min_length=1, max_length=80)
    library: str | None = Field(default=None, max_length=80)
    text: str = Field(min_length=1, max_length=4000)
    mode: str
    webSearch: bool = False


class MemoryChange(BaseModel):
    action: str
    content: str | None = Field(default=None, max_length=400)
    version: int


class EraseMemory(BaseModel):
    version: int = Field(ge=1)
    scope: Literal['memory', 'source']
    blockSource: bool = True


class PermissionInput(BaseModel):
    health: bool = False
    finance: bool = False
    relationship: bool = False


class ChallengeDecision(BaseModel):
    segment: str
    decision: Literal['confirmed', 'record_wrong', 'situation_changed', 'goal_changed', 'skip']
    record_ok: bool = False
    situation_same: bool = False
    goal_same: bool = False


class FollowupPermission(BaseModel):
    allowed: bool


class FollowupAction(BaseModel):
    action: Literal['start', 'later', 'ignore', 'stop']


class ReminderAction(BaseModel):
    action: Literal['done', 'later', 'cancel']


class BackfillInput(BaseModel):
    library: str = Field(min_length=1, max_length=80)
    category: Literal['health', 'finance', 'relationship']
    start: int = Field(ge=0)
    end: int = Field(gt=0)


@app.get('/api/health')
def health(): return {'version': app.version, 'provider': 'deepseek'}


@app.get('/api/model')
def model_status(request: Request):
    owner(request)
    return {**deepseek.status(), 'keyEditable': os.environ.get('QIYU_KEY_MODE') != 'environment'}


@app.post('/api/model/test')
def test_model(request: Request):
    owner(request)
    _, model = deepseek.completion([{'role': 'user', 'content': '请只回复 OK。'}], test=True)
    return {'ok': True, 'provider': 'deepseek', 'model': model}


@app.put('/api/model/key')
async def save_model_key(request: Request):
    owner(request)
    if os.environ.get('QIYU_KEY_MODE') == 'environment':
        raise HTTPException(403, '模型密钥由部署端配置')
    raw = await request.body()
    if len(raw) > 4096:
        raise HTTPException(422, 'API Key 格式不正确，请检查后重试')
    try:
        body = json.loads(raw)
    except (ValueError, UnicodeError):
        raise HTTPException(422, '配置格式不正确，请重试') from None
    # Validate without echoing credential input in standard validation errors.
    if not isinstance(body, dict):
        raise HTTPException(422, '配置格式不正确，请重试')
    return deepseek.save_key(body.get('apiKey'))


@app.post('/api/model/search/test')
def test_search(request: Request):
    owner(request)
    web_search.search('Python programming language official documentation')
    return {'ok': True}


@app.post('/api/bootstrap')
def bootstrap(request: Request, response: Response):
    token = request.cookies.get('qiyu_session')
    with db() as c:
        row = c.execute('SELECT owner FROM sessions WHERE token=?', (token,)).fetchone()
        if not row:
            token, who = uid(), uid()
            c.execute('INSERT INTO sessions VALUES(?,?)', (token, who))
        else: who = row['owner']
        c.execute('''INSERT OR IGNORE INTO workspace_started
            SELECT ?,COALESCE(MIN(created),?) FROM messages WHERE owner=?''', (who, now(), who))
        response.set_cookie('qiyu_session', token, httponly=True, secure=request.url.scheme == 'https',
                            samesite='strict', max_age=31536000, path='/api')
        response.headers['Cache-Control'] = 'no-store'
        return {'provider': 'deepseek', 'permissions': permissions(c, who), **data_control.state(c, who)}


@app.put('/api/libraries')
def put_library(body: LibraryInput, request: Request):
    who = owner(request)
    if not body.name.strip(): raise HTTPException(422, '名称不能为空')
    with db() as c:
        data_control.require_workspace(c, who)
        c.execute('INSERT INTO libraries VALUES(?,?,?) ON CONFLICT(owner,id) DO UPDATE SET name=excluded.name', (who, body.id, body.name.strip()))
    return {'ok': True}


@app.get('/api/permissions')
def get_permissions(request: Request):
    who = owner(request)
    with db() as c: return permissions(c, who)


@app.put('/api/permissions')
def set_permissions(body: PermissionInput, request: Request):
    who = owner(request)
    with db() as c:
        data_control.require_workspace(c, who)
        values = body.model_dump()
        c.execute('INSERT INTO settings VALUES(?,?) ON CONFLICT(owner) DO UPDATE SET value=excluded.value', (who, json.dumps(values)))
        for category, enabled in values.items():
            if not enabled:
                c.execute("UPDATE backfill_jobs SET status='cancelled' WHERE owner=? AND category=? AND status IN ('queued','running')", (who, category))
        # A permission change invalidates pending authorizations, even if later reversed.
        invalidate_challenges(c, who, invalid_only=True)
    return body.model_dump()


@app.get('/api/memories')
def memories(library_id: str, request: Request):
    who = owner(request)
    with db() as c:
        library(c, who, library_id)
        return visible(c, who, library_id)


@app.get('/api/memories/{memory_id}/history')
def history(memory_id: str, request: Request):
    who = owner(request)
    with db() as c:
        if not c.execute('SELECT id FROM memories WHERE owner=? AND id=?', (who, memory_id)).fetchone(): raise HTTPException(404)
        return [dict(r) for r in c.execute('SELECT action,before,after,created FROM events WHERE owner=? AND memory=? ORDER BY created', (who, memory_id))]


@app.patch('/api/memories/{memory_id}')
def change_memory(memory_id: str, body: MemoryChange, request: Request):
    who = owner(request)
    with db() as c:
        row = c.execute('SELECT * FROM memories WHERE owner=? AND id=?', (who, memory_id)).fetchone()
        if not row: raise HTTPException(404)
        if row['version'] != body.version: raise HTTPException(409, '条目已更新，请刷新后重试')
        status, content = row['status'], row['content']
        if body.action == 'reject': status = 'rejected'
        elif body.action == 'change_goal': status = 'superseded'
        elif body.action == 'edit':
            if row['status'] != 'active' or row['expires'] < now(): raise HTTPException(409, '仅可修改仍有效的条目')
            content = (body.content or '').strip()
            if not content: raise HTTPException(422, '内容不能为空')
            source = c.execute('SELECT text FROM messages WHERE owner=? AND id=?', (who, row['source'])).fetchone()
            if not allowed(c, who, source['text'] + content): raise HTTPException(403, '相关敏感类别未获授权')
        else: raise HTTPException(422, '不支持此操作')
        c.execute('UPDATE memories SET content=?,status=?,updated=?,version=version+1 WHERE owner=? AND id=?', (content, status, now(), who, memory_id))
        c.execute('INSERT INTO events VALUES(?,?,?,?,?,?,?)', (who, uid(), memory_id, body.action, json.dumps(dict(row), ensure_ascii=False), json.dumps({'content': content, 'status': status}, ensure_ascii=False), now()))
        c.execute('DELETE FROM opportunity_conditions WHERE owner=? AND source=?', (who, row['source']))
        data_control.invalidate_knowledge_replies(c, who, row['bid'], memory_id, memory=True)
        invalidate_challenges(c, who, bid=row['bid'], invalid_only=True)
    return {'ok': True}


@app.post('/api/conversations/{cid}/trash')
def trash_conversation(cid: str, request: Request):
    who = owner(request)
    with db() as c:
        data_control.require_workspace(c, who)
        if data_control.erased(c, who, 'conversation', cid):
            raise HTTPException(410, '此对话已永久删除')
        c.execute('INSERT OR IGNORE INTO deleted_conversations VALUES(?,?)', (who, cid))
        invalidate_challenges(c, who, invalid_only=True)
    return {'ok': True}


@app.post('/api/conversations/{cid}/restore')
def restore_conversation(cid: str, request: Request):
    who = owner(request)
    with db() as c:
        if data_control.erased(c, who, 'conversation', cid):
            raise HTTPException(410, '此对话已永久删除')
        c.execute('DELETE FROM deleted_conversations WHERE owner=? AND cid=?', (who, cid))
    return {'ok': True}


def evidence_valid(result, live):
    if any(mid not in live or live[mid]['version'] != version
           for mid, version in result.get('memory_input_versions', {}).items()):
        return False
    for item in result.get('memoryImpact', []):
        if item['id'] not in live or live[item['id']]['version'] != item['version']:
            return False
    for mid in result.get('citations', []):
        if mid not in live: return False
        versions = result.get('evidence_versions')
        if versions is not None:
            if versions.get(mid) != live[mid]['version']: return False
        elif live[mid]['content'] not in result['text']: return False
    return True


def allowed_capsule_versions(c, who, bid):
    return {row['id']: row['version'] for row in planning.current_capsules(c, who, bid)
            if allowed(c, who, row['title'] + '\n' + row['body'])} if bid else {}


def capsule_evidence_valid(result, live):
    return all(live.get(identifier) == version for identifier, version in result.get('capsule_versions', {}).items())


def knowledge_evidence_valid(c, who, bid, result):
    if 'school_settings' in result and (not bid or result['school_settings'] != knowledge.school(c, who, bid)):
        return False
    used = result.get('knowledge_versions', {})
    if not used:
        return True
    current = {item['id']: item['version'] for item in knowledge.list_files(c, who, bid)} if bid else {}
    return all(current.get(identifier) == version for identifier, version in used.items())


def knowledge_snapshot(c, who, body, records, *, personal, official_query):
    if not body.library or not allowed(c, who, body.text):
        return [], {}, {}
    school = knowledge.school(c, who, body.library) if official_query or (personal and knowledge.uses_school_context(body.text)) else {}
    if school and not allowed(c, who, school['name']):
        school = {}
    if (body.webSearch and not personal and not knowledge_web.declines_web(body.text)) or knowledge.asks_own_school(body.text):
        return [], school, {}
    access = permissions(c, who)
    files = knowledge.evidence(c, who, body.library, body.text,
                               lambda text: all(access.get(key, False) for key in categories(text)),
                               include_awards=knowledge.personal_opportunity(body.text))
    recommendation = knowledge_impact.recommendation_question(body.text)
    preferences = (knowledge_impact.active_preferences(records, datetime.now(opportunity_records.CHINA_TIME).date())
                   if recommendation and (files or official_query) else {})
    return files, school, preferences


def snapshot(c, who, body):
    data_control.require_workspace(c, who)
    if (data_control.erased(c, who, 'conversation', body.conversation)
            or data_control.erased(c, who, 'message', body.id)):
        raise HTTPException(410, '此消息或对话已永久删除')
    if c.execute('SELECT 1 FROM deleted_conversations WHERE owner=? AND cid=?', (who, body.conversation)).fetchone():
        raise HTTPException(409, '此对话已删除，请恢复后继续')
    if body.library: library(c, who, body.library)
    context = c.execute('SELECT * FROM contexts WHERE owner=? AND id=?', (who, body.segment)).fetchone()
    if context and (context['bid'] != body.library or context['cid'] != body.conversation):
        raise HTTPException(409, '上下文段归属不一致')
    records = visible(c, who, body.library) if body.library else []
    live = {m['id']: m for m in records if m['status'] == 'active'}
    school_question = knowledge.asks_own_school(body.text)
    personal = bool(body.library and allowed(c, who, body.text) and knowledge.personal_question(body.text))
    official_query = (knowledge_web.personal_campus_query(body.text, body.webSearch) if personal
                      else body.text if knowledge_web.wants_school_lookup(body.text) else '')
    knowledge_files, school, preferences = knowledge_snapshot(
        c, who, body, list(live.values()), personal=personal, official_query=official_query)
    knowledge_deadline = bool(body.library and official_query
                              and knowledge.DEADLINE_QUERY.search(body.text))
    active_memories = list(live.values())
    if school_question:
        memories = [row for row in active_memories if knowledge.SCHOOL_AFFILIATION.search(row['content'])][:3]
    else:
        preferred = {item[1] for item in preferences.values()}
        memories = memory_retrieval.select_memories(
            body.text, [row for row in active_memories if row['id'] not in preferred], limit=12 - len(preferred))
        memories = [row for row in active_memories if row['id'] in preferred] + memories
    versions = allowed_capsule_versions(c, who, body.library)
    capsules = planning.capsule_evidence(planning.current_capsules(c, who, body.library),
                                        lambda text: allowed(c, who, text), body.text) if body.library and not body.webSearch else []
    history, history_messages, history_replies = [], [], []
    prior = c.execute('''SELECT m.*,t.result FROM messages m JOIN turns t ON t.owner=m.owner AND t.id=m.id
        WHERE m.owner=? AND m.cid=? AND m.sid=? AND m.bid IS ?
        AND json_extract(t.result, '$.extraction') IS NOT 'search_only'
        ORDER BY m.created DESC,m.rowid DESC LIMIT 12''',
        (who, body.conversation, body.segment, body.library)).fetchall()
    for row in reversed(prior):
        source_records = [m for m in records if m['source'] == row['id']]
        # Corrected/denied facts must not re-enter through their original chat text.
        if (data_control.blocked(c, who, row['id']) or not allowed(c, who, row['text'])
                or any(m['status'] != 'active' or m['version'] > 1 for m in source_records)):
            continue
        result = json.loads(row['result'])
        history.append({'role': 'user', 'content': row['text']})
        history_messages.append(row['id'])
        if (not result.get('redacted') and evidence_valid(result, live) and capsule_evidence_valid(result, versions)
                and knowledge_evidence_valid(c, who, body.library, result)):
            history.append({'role': 'assistant', 'content': result['text']})
            history_replies.append(row['id'])
    return {'memories': memories, 'history': history, 'knowledge_files': knowledge_files,
            'school': school, 'knowledge_preferences': preferences,
            'knowledge_deadline': knowledge_deadline, 'school_question': school_question,
            'personal': personal, 'official_query': official_query,
            'capsules': capsules, 'data_revision': data_control.revision(c, who),
            'history_messages': history_messages, 'history_replies': history_replies,
            'permissions': permissions(c, who), 'challenge_scope_closed': bool(c.execute(
                'SELECT 1 FROM closed_challenge_scopes WHERE owner=? AND cid=? AND sid=?',
                (who, body.conversation, body.segment)).fetchone())}


def cached_turn(c, who, body, payload_hash):
    old = c.execute('SELECT * FROM turns WHERE owner=? AND id=?', (who, body.id)).fetchone()
    if not old: return None
    if old['hash'] != payload_hash: raise HTTPException(409, '请求标识已经用于另一条消息')
    result = json.loads(old['result'])
    if result.get('redacted'):
        raise HTTPException(410, '这条回复已随关联数据清除，请发送新消息')
    result.pop('input_sources', None)
    result['created'] = [mid for mid in result['created'] if not data_control.erased(c, who, 'memory', mid)]
    live = {m['id']: m for m in visible(c, who, body.library) if m['status'] == 'active'} if body.library else {}
    if not knowledge_evidence_valid(c, who, body.library, result):
        raise HTTPException(410, '资料已更新或删除，请重新提问')
    if not evidence_valid(result, live) or not capsule_evidence_valid(result, allowed_capsule_versions(c, who, body.library)):
        result['text'] = '引用记录已经更新，请重新提问。'
        result['citations'] = []
        result.pop('capsuleRefs', None)
        result.pop('memoryImpact', None)
        result.pop('knowledgeSources', None)
        result.pop('schoolSource', None)
    return result


def goal_versions(records):
    return {m['id']: m['version'] for m in records if m['status'] == 'active' and m['kind'] == 'goal'}


def challenge_evidence(c, row):
    who = row['owner']
    if c.execute('SELECT 1 FROM deleted_conversations WHERE owner=? AND cid=?', (who, row['cid'])).fetchone():
        return None
    if c.execute('SELECT 1 FROM closed_challenge_scopes WHERE owner=? AND cid=? AND sid=?', (who, row['cid'], row['sid'])).fetchone():
        return None
    source = c.execute('SELECT * FROM messages WHERE owner=? AND id=? AND cid=? AND sid=? AND bid=?',
                       (who, row['source'], row['cid'], row['sid'], row['bid'])).fetchone()
    if not source or not allowed(c, who, source['text']):
        return None
    records = visible(c, who, row['bid'])
    if goal_versions(records) != json.loads(row['goals']):
        return None
    memory = next((m for m in records if m['id'] == row['memory'] and m['version'] == row['version'] and m['status'] == 'active'), None)
    return (memory, source) if memory else None


def invalidate_challenges(c, who, *, bid=None, invalid_only=False):
    pending = c.execute("SELECT * FROM challenges WHERE owner=? AND status='pending' AND (? IS NULL OR bid=?)",
                        (who, bid, bid)).fetchall()
    for row in pending:
        if not invalid_only or not challenge_evidence(c, row):
            c.execute("UPDATE challenges SET status='invalidated' WHERE owner=? AND id=?", (who, row['id']))


@app.get('/api/challenges/pending')
def pending_challenge(conversation: str, segment: str, request: Request):
    who = owner(request)
    with db() as c:
        row = c.execute("SELECT * FROM challenges WHERE owner=? AND cid=? AND sid=? AND status='pending' ORDER BY created DESC LIMIT 1",
                        (who, conversation, segment)).fetchone()
        evidence = challenge_evidence(c, row) if row else None
        if not evidence:
            if row:
                c.execute("UPDATE challenges SET status='invalidated' WHERE owner=? AND id=?", (who, row['id']))
            return None
        memory, source = evidence
        return {'id': row['id'], 'library': row['bid'], 'segment': row['sid'], 'memory': memory,
                'text': source['text']}


@app.post('/api/conversations/{cid}/challenge-scope')
def leave_challenge_scope(cid: str, segment: str, request: Request):
    who = owner(request)
    with db() as c:
        data_control.require_workspace(c, who)
        if data_control.erased(c, who, 'conversation', cid):
            raise HTTPException(410, '此对话已永久删除')
        c.execute('INSERT OR IGNORE INTO closed_challenge_scopes VALUES(?,?,?)', (who, cid, segment))
        c.execute("UPDATE challenges SET status='invalidated' WHERE owner=? AND cid=? AND sid=? AND status='pending'",
                  (who, cid, segment))
    return {'ok': True}


@app.post('/api/challenges/{challenge_id}/resolve')
def resolve_challenge(challenge_id: str, body: ChallengeDecision, request: Request):
    who = owner(request)
    with turn_lock(who, 'challenge:' + challenge_id):
        return apply_challenge_decision(who, challenge_id, body)


def apply_challenge_decision(who, challenge_id, body):
    if body.decision == 'confirmed' and not (body.record_ok and body.situation_same and body.goal_same):
        raise HTTPException(422, '请先确认记录、情况和目标')
    with db() as c:
        row = c.execute('SELECT * FROM challenges WHERE owner=? AND id=? AND sid=?',
                        (who, challenge_id, body.segment)).fetchone()
        if not row:
            raise HTTPException(404, '找不到这次待确认事项')
        evidence = challenge_evidence(c, row)
        if row['status'] == 'resolved' and row['decision'] == body.decision and (body.decision != 'confirmed' or evidence):
            return json.loads(row['result'])
        if row['status'] != 'pending' or not evidence:
            raise HTTPException(409, '记录、范围或权限已变化，请重新核对')
        memory, source = evidence
        if body.decision != 'confirmed':
            new_status = {'record_wrong': 'rejected', 'goal_changed': 'superseded'}.get(body.decision)
            if body.decision == 'goal_changed' and memory['kind'] != 'goal':
                new_status = None
            if new_status:
                c.execute('UPDATE memories SET status=?,updated=?,version=version+1 WHERE owner=? AND id=?',
                          (new_status, now(), who, memory['id']))
                c.execute('DELETE FROM opportunity_conditions WHERE owner=? AND source=?', (who, memory['source']))
                data_control.invalidate_knowledge_replies(c, who, memory['bid'], memory['id'], memory=True)
                c.execute('INSERT INTO events VALUES(?,?,?,?,?,?,?)', (who, uid(), memory['id'], body.decision,
                          json.dumps({'status': memory['status'], 'content': memory['content'], 'version': memory['version']}, ensure_ascii=False),
                          json.dumps({'status': new_status}), now()))
            result = {'id': challenge_id, 'decision': body.decision, 'timestamp': now()}
            finish_challenge(c, who, challenge_id, result)
            invalidate_challenges(c, who, bid=row['bid'], invalid_only=True)
            return result
    text, model = analyze_challenge(memory['content'], source['text'])
    with db() as c:
        row = c.execute('SELECT * FROM challenges WHERE owner=? AND id=?', (who, challenge_id)).fetchone()
        if not row or row['status'] != 'pending' or not challenge_evidence(c, row):
            raise HTTPException(409, '分析期间记录已变化，请重新核对')
        result = {'id': challenge_id, 'decision': 'confirmed', 'text': text, 'model': model,
                  'library': row['bid'], 'citations': [memory['id']], 'timestamp': now()}
        finish_challenge(c, who, challenge_id, result)
        return result


def finish_challenge(c, who, challenge_id, result):
    c.execute("UPDATE challenges SET status='resolved',decision=?,result=? WHERE owner=? AND id=?",
              (result['decision'], json.dumps(result, ensure_ascii=False), who, challenge_id))


def record_candidates(c, who, bid, source, candidates, stamp):
    if data_control.blocked(c, who, source):
        return []
    created = []
    for content, kind, slot in candidates:
        if c.execute('SELECT 1 FROM memories WHERE owner=? AND bid=? AND content=?', (who, bid, content)).fetchone():
            continue
        mid = uid()
        c.execute('INSERT INTO memories VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                  (who, mid, bid, source, content, kind, slot, 'active', stamp, stamp, stamp + 90*86400000, 1))
        created.append(mid)
    return created


@app.put('/api/memories/{memory_id}/followup')
def set_followup(memory_id: str, body: FollowupPermission, request: Request):
    who = owner(request)
    with db() as c:
        row = c.execute('SELECT bid FROM memories WHERE owner=? AND id=?', (who, memory_id)).fetchone()
        if not row:
            raise HTTPException(404, '记忆不存在')
        if body.allowed and not any(m['id'] == memory_id and m['status'] == 'active' for m in visible(c, who, row['bid'])):
            raise HTTPException(409, '只能对有效记忆开启首页提醒')
        c.execute('''INSERT INTO followups VALUES(?,?,?,?) ON CONFLICT(owner,memory) DO UPDATE SET
            due=CASE WHEN followups.allowed=excluded.allowed THEN followups.due ELSE excluded.due END,
            allowed=excluded.allowed''', (who, memory_id, body.allowed, now()))
    return {'allowed': body.allowed}


@app.get('/api/followups')
def followups(library_id: str, request: Request):
    who = owner(request)
    with db() as c:
        library(c, who, library_id)
        active = {m['id']: m for m in visible(c, who, library_id) if m['status'] == 'active'}
        due = c.execute('SELECT memory FROM followups WHERE owner=? AND allowed=1 AND due<=? ORDER BY due, memory',
                        (who, now())).fetchall()
        return [active[row['memory']] for row in due if row['memory'] in active][:3]


@app.post('/api/followups/{memory_id}/act')
def act_on_followup(memory_id: str, body: FollowupAction, request: Request):
    who = owner(request)
    with db() as c:
        row = c.execute('''SELECT m.bid,f.due FROM memories m JOIN followups f ON f.owner=m.owner AND f.memory=m.id
            WHERE m.owner=? AND m.id=? AND f.allowed=1''', (who, memory_id)).fetchone()
        if not row:
            raise HTTPException(404, '提醒已关闭')
        memory = next((m for m in visible(c, who, row['bid']) if m['id'] == memory_id and m['status'] == 'active'), None)
        if body.action == 'stop':
            c.execute('UPDATE followups SET allowed=0 WHERE owner=? AND memory=?', (who, memory_id))
        elif not memory or row['due'] > now():
            raise HTTPException(409, '提醒已更新，请刷新')
        else:
            days = {'start': 7, 'later': 1, 'ignore': 30}[body.action]
            c.execute('UPDATE followups SET due=? WHERE owner=? AND memory=?', (now() + days * 86400000, who, memory_id))
        return {'ok': True, 'memory': memory if body.action == 'start' else None}


def reminder_is_visible(c, who, row):
    deleted = c.execute('SELECT 1 FROM deleted_conversations WHERE owner=? AND cid=?', (who, row['cid'])).fetchone()
    return not deleted and allowed(c, who, row['text'] + '\n' + row['content'])


@app.get('/api/reminders')
def reminders(request: Request, library_id: str | None = None):
    who = owner(request)
    with db() as c:
        if library_id is not None:
            library(c, who, library_id)
        rows = c.execute('''SELECT r.id,r.content,r.due,m.text,m.cid FROM reminders r
            JOIN messages m ON m.owner=r.owner AND m.id=r.id
            WHERE r.owner=? AND m.bid IS ? AND r.status='pending' AND r.due<=? ORDER BY r.due,r.id''',
            (who, library_id, now()))
        return [{key: row[key] for key in ('id', 'content', 'due')}
                for row in rows if reminder_is_visible(c, who, row)][:3]


@app.post('/api/reminders/{reminder_id}/act')
def act_on_reminder(reminder_id: str, body: ReminderAction, request: Request):
    who = owner(request)
    with db() as c:
        row = c.execute('''SELECT r.*,m.text,m.cid FROM reminders r JOIN messages m ON m.owner=r.owner AND m.id=r.id
            WHERE r.owner=? AND r.id=?''', (who, reminder_id)).fetchone()
        if not row:
            raise HTTPException(404, '提醒不存在')
        status = row['status']
        if status != 'pending':
            return {'status': status}
        if body.action == 'cancel':
            status = 'cancelled'
        elif row['due'] > now() or not reminder_is_visible(c, who, row):
            raise HTTPException(409, '提醒已更新，请刷新')
        elif body.action == 'done':
            status = 'done'
        else:
            c.execute('UPDATE reminders SET due=? WHERE owner=? AND id=?', (now() + 86_400_000, who, reminder_id))
        c.execute('UPDATE reminders SET status=? WHERE owner=? AND id=?', (status, who, reminder_id))
        return {'status': status}


def interpret_reminder(text, grants):
    match = request_candidate(text)
    if not match:
        return None
    result = deepseek.extract_reminder(text)
    if result['intent'] == 'none':
        return None
    if any(not grants.get(kind, False) for kind in categories(text)):
        return {'text': '这条提醒涉及当前未开启的敏感记忆，未设置提醒。'}
    if result['intent'] == 'clarify':
        return {'text': '可以一次告诉我一件事，比如「下周一提醒我交报名表」。'}
    task, when = result.get('task'), result.get('when')
    if not isinstance(task, str) or not task.strip() or task.strip() not in match['task'] or len(task.strip()) > 400:
        return {'text': '请再说一下要提醒的事。'}
    if not isinstance(when, str) or (when and when not in match['prefix'] and not match['task'].startswith(when)):
        return {'text': '请再说一下提醒时间，比如「下次」或「下周一」。'}
    prefix = re.sub(r'麻烦(?:你)?|可以|能不能|记得|别忘了|到时候|请|帮我|给我|能|[，,\s]', '', match['prefix'])
    if prefix and not when:
        return {'text': '请再说一下提醒时间，比如「下次」或「下周一」。'}
    if prefix and when in match['prefix']:
        when = prefix
    schedule = resolve_time(when, now())
    if schedule is None:
        return {'text': '这个时间还不能确定。可以说「下次」、「明天」或「下周一下午3点」。'}
    due, date_only = schedule
    if not when or when.startswith('下次'):
        label = '下次到首页'
    else:
        local = datetime.fromtimestamp(due / 1000)
        label = local.strftime('%Y年%m月%d日' if date_only else '%Y年%m月%d日 %H:%M')
    return {'text': f'已设置提醒 · {label}', 'content': task.strip(), 'due': due}

backfill_executor = ThreadPoolExecutor(max_workers=1)
backfill_active = set()
backfill_lock = threading.Lock()


def schedule_backfill(who, job_id):
    key = (who, job_id)
    with backfill_lock:
        if key in backfill_active:
            return
        backfill_active.add(key)
    backfill_executor.submit(run_backfill, who, job_id)


def backfill_source(c, job, source_id):
    source = c.execute('''SELECT m.* FROM messages m WHERE m.owner=? AND m.bid=? AND m.id=? AND m.created>=? AND m.created<?
        AND NOT EXISTS(SELECT 1 FROM deleted_conversations d WHERE d.owner=m.owner AND d.cid=m.cid)
        AND NOT EXISTS(SELECT 1 FROM reminders r WHERE r.owner=m.owner AND r.id=m.id)
        AND NOT EXISTS(SELECT 1 FROM blocked_memory_sources b WHERE b.owner=m.owner AND b.source=m.id)
        AND NOT EXISTS(SELECT 1 FROM turns t WHERE t.owner=m.owner AND t.id=m.id
            AND json_extract(t.result, '$.extraction')='search_only')''',
                       (job['owner'], job['bid'], source_id, job['start'], job['end'])).fetchone()
    if not source or job['category'] not in categories(source['text']) or not allowed(c, job['owner'], source['text']):
        return None
    if c.execute("SELECT 1 FROM memories WHERE owner=? AND bid=? AND source=? AND (status<>'active' OR version>1)",
                 (job['owner'], job['bid'], source_id)).fetchone():
        return None
    return source


def run_backfill(who, job_id):
    try:
        while True:
            with db() as c:
                job = c.execute('SELECT * FROM backfill_jobs WHERE owner=? AND id=?', (who, job_id)).fetchone()
                if not job or job['status'] not in ('queued', 'running'):
                    return
                if not permissions(c, who).get(job['category']):
                    c.execute("UPDATE backfill_jobs SET status='cancelled' WHERE owner=? AND id=?", (who, job_id))
                    return
                item = c.execute('SELECT source FROM backfill_items WHERE owner=? AND job=? ORDER BY rowid LIMIT 1', (who, job_id)).fetchone()
                if not item:
                    c.execute("UPDATE backfill_jobs SET status='completed' WHERE owner=? AND id=?", (who, job_id))
                    return
                c.execute("UPDATE backfill_jobs SET status='running' WHERE owner=? AND id=?", (who, job_id))
                source = backfill_source(c, job, item['source'])
            candidates, _, failed = choose_memories(source['text']) if source else ([], 'none', False)
            with db() as c:
                current = c.execute('SELECT status FROM backfill_jobs WHERE owner=? AND id=?', (who, job_id)).fetchone()
                if not current or current['status'] != 'running':
                    return
                if not c.execute('SELECT 1 FROM backfill_items WHERE owner=? AND job=? AND source=?',
                                 (who, job_id, item['source'])).fetchone():
                    continue
                added = []
                if source and backfill_source(c, job, item['source']):
                    scoped = [item for item in candidates if job['category'] in categories(item[0])]
                    added = record_candidates(c, who, job['bid'], source['id'], scoped, now())
                    invalidate_challenges(c, who, bid=job['bid'], invalid_only=True)
                c.execute('DELETE FROM backfill_items WHERE owner=? AND job=? AND source=?', (who, job_id, item['source']))
                c.execute('UPDATE backfill_jobs SET processed=processed+1,recorded=recorded+?,failed=failed+? WHERE owner=? AND id=?',
                          (len(added), int(failed and not added), who, job_id))
    except Exception:
        deepseek.logger.exception('Memory backfill failed')
        with db() as c:
            c.execute("UPDATE backfill_jobs SET status='failed' WHERE owner=? AND id=? AND status IN ('queued','running')", (who, job_id))
    finally:
        with backfill_lock:
            backfill_active.discard((who, job_id))


@app.post('/api/backfills')
def start_backfill(body: BackfillInput, request: Request):
    who = owner(request)
    if body.end <= body.start:
        raise HTTPException(422, '结束时间必须晚于开始时间')
    with db() as c:
        library(c, who, body.library)
        if not permissions(c, who).get(body.category):
            raise HTTPException(403, '请先开启对应的敏感记忆类别')
        existing = c.execute('''SELECT * FROM backfill_jobs WHERE owner=? AND bid=? AND category=? AND start=? AND end=?
            AND status IN ('queued','running')''', (who, body.library, body.category, body.start, body.end)).fetchone()
        if existing:
            return dict(existing)
        messages = c.execute('''SELECT m.id,m.text FROM messages m WHERE m.owner=? AND m.bid=? AND m.created>=? AND m.created<?
            AND NOT EXISTS(SELECT 1 FROM deleted_conversations d WHERE d.owner=m.owner AND d.cid=m.cid)
            AND NOT EXISTS(SELECT 1 FROM blocked_memory_sources b WHERE b.owner=m.owner AND b.source=m.id)
            AND NOT EXISTS(SELECT 1 FROM turns t WHERE t.owner=m.owner AND t.id=m.id
                AND json_extract(t.result, '$.extraction')='search_only') ORDER BY m.created''',
                             (who, body.library, body.start, body.end)).fetchall()
        sources = [m['id'] for m in messages if body.category in categories(m['text']) and allowed(c, who, m['text'])]
        job_id = uid()
        status = 'queued' if sources else 'completed'
        c.execute('INSERT INTO backfill_jobs VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                  (who, job_id, body.library, body.category, body.start, body.end, status, len(sources), 0, 0, 0, now()))
        c.executemany('INSERT INTO backfill_items VALUES(?,?,?)', ((who, job_id, source) for source in sources))
        job = dict(c.execute('SELECT * FROM backfill_jobs WHERE owner=? AND id=?', (who, job_id)).fetchone())
    if sources:
        schedule_backfill(who, job_id)
    return job


@app.get('/api/backfills')
def backfills(library_id: str, request: Request):
    who = owner(request)
    with db() as c:
        library(c, who, library_id)
        return [dict(row) for row in c.execute('SELECT * FROM backfill_jobs WHERE owner=? AND bid=? ORDER BY created DESC,rowid DESC LIMIT 5',
                                              (who, library_id))]


@app.post('/api/turn')
def turn(body: Turn, request: Request):
    who = owner(request)
    with turn_lock(who, body.id):
        return process_turn(body, who)


@app.post('/api/turn/stream')
def turn_stream(body: Turn, request: Request):
    who = owner(request)

    async def events():
        loop = asyncio.get_running_loop()
        queue = asyncio.Queue()
        closed = threading.Event()

        def emit(event):
            if not closed.is_set():
                loop.call_soon_threadsafe(queue.put_nowait, event)

        def run():
            try:
                with turn_lock(who, body.id):
                    result = process_turn(body, who, on_text=lambda text: emit({'type': 'text', 'text': text}))
                emit({'type': 'done', 'result': result})
            except HTTPException as error:
                emit({'type': 'error', 'detail': error.detail})
            except Exception:
                deepseek.logger.exception('Chat stream failed')
                emit({'type': 'error', 'detail': '本地服务暂不可用，请重试'})

        loop.run_in_executor(None, run)
        try:
            while True:
                event = await queue.get()
                yield json.dumps(event, ensure_ascii=False) + '\n'
                if event['type'] != 'text':
                    break
        finally:
            closed.set()

    return StreamingResponse(events(), media_type='application/x-ndjson', headers={'Cache-Control': 'no-cache'})


def archive_context(c, who, body):
    if not body.library or not allowed(c, who, body.text):
        return [], []
    if re.search(r'(?:^|[，。；\n])\s*(?:请)?(?:不要|别|不用|不必)(?:记|保存)|不想让你[^。；\n]*记', body.text):
        return [], []

    def permitted(text):
        return allowed(c, who, text)
    trackers = archive.trackers(c, who, body.library, permitted)
    evidence = []
    if re.search(r'我|目标|原本|以前|现在|改主意|不再', body.text):
        evidence = archive.change_candidates(visible(c, who, body.library), permitted)
    return trackers, evidence


def reply_for_school(body, before):
    school = before['school']
    memories = before['memories']
    result = {'behavior': body.mode if body.mode != '自动' else '分析',
              'citations': [], 'provider': 'local-school'}
    if school.get('name'):
        result.update(text=f"你在当前记忆库里填写的学校是{school['name']}。", schoolSource=school)
    elif memories:
        result['text'] = '当前记忆库里有这些就读记录：\n' + '\n'.join(f"「{row['content']}」" for row in memories)
        result['citations'] = [row['id'] for row in memories]
        result['memory_input_versions'] = {row['id']: row['version'] for row in memories}
    elif school.get('url'):
        result.update(text='当前记忆库只填了官网链接。你可以在知识库的「学校信息」里补上学校名称。',
                      schoolSource=school)
    elif body.library:
        result['text'] = '当前记忆库还没有你的学校记录。你可以在知识库的「学校信息」里填写学校。'
    else:
        result['text'] = '这段对话没有选用记忆库。选好记忆库后，我可以帮你核对其中的学校记录。'
    if school:
        result['school_settings'] = school
    return result


def reply_with_knowledge(body, before):
    current_time = datetime.now(opportunity_records.CHINA_TIME)
    today = current_time.date()
    files = before['knowledge_files']
    school = before['school']
    kept, impact = knowledge_impact.filter_recommendations(body.text, files, before['knowledge_preferences'])
    sources, lookup_note = [], None
    if before['official_query'] and (not impact or before['personal']):
        sources, lookup_note = knowledge_web.official_lookup(before['official_query'], school_name=school.get('name', ''),
                                                              school_url=school.get('url', ''))
        if before['personal'] and not any(school.values()):
            lookup_note = '填上学校名称或官网链接后，我可以核对学校的最新公告。'
    used_school_site = bool(sources)
    if sources and before['personal'] and before['knowledge_preferences']:
        candidates = [{'id': item['url'], 'kind': 'notice', 'title': item['title'], 'quote': item['content']}
                      for item in sources]
        _, web_impact = knowledge_impact.filter_recommendations(body.text, candidates, before['knowledge_preferences'])
        if web_impact:
            sources_by_url = {item['url']: item for item in sources}
            for omitted in web_impact:
                page = sources_by_url[omitted.pop('source')['id']]
                omitted['webSource'] = {key: page[key] for key in ('number', 'title', 'url')}
            excluded = {item['webSource']['url'] for item in web_impact}
            sources = [item for item in sources if item['url'] not in excluded]
            impact.extend(web_impact)
    compare_eligibility = knowledge.personal_opportunity(body.text)
    closed_files, closed_pages = [], []
    if compare_eligibility:
        closed_files = [item for item in kept
                        if item['kind'] == 'notice' and knowledge.registration_closed(item['quote'], current_time)]
        closed_pages = [item for item in sources if knowledge.registration_closed(item['content'], current_time)]
        kept = [item for item in kept if item not in closed_files]
        sources = [item for item in sources if item not in closed_pages]
    sources = [{**item, 'number': number} for number, item in enumerate(sources, 1)]
    has_candidate = bool(sources or any(item['kind'] == 'notice' for item in kept))
    deadlines = knowledge.deadline_answer(body.text, kept, today) if kept and not compare_eligibility else None
    browse_deadline = None
    if sources and not compare_eligibility:
        public_text = [{'id': f"site-{item['number']}", 'title': item['title'], 'filename': '',
                        'kind': 'notice', 'quote': item['content'], 'version': 1} for item in sources]
        browse_deadline = knowledge.deadline_answer(body.text, public_text, today)
    if deadlines and not sources:
        generated = {**deadlines, 'behavior': body.mode if body.mode != '自动' else '分析', 'citations': [],
                     'provider': 'local-knowledge'}
    elif deadlines and browse_deadline:
        source_ids = {source['id'] for source in browse_deadline['knowledgeSources']}
        generated = {
            'text': f"学校网站\n{browse_deadline['text']}\n\n知识库资料\n{deadlines['text']}",
            'knowledgeSources': deadlines['knowledgeSources'],
            'webSources': [{key: item[key] for key in ('number', 'title', 'url')} for item in sources
                           if f"site-{item['number']}" in source_ids],
            'webSourcesCited': True, 'citations': [],
            'behavior': body.mode if body.mode != '自动' else '分析', 'provider': 'local-knowledge',
        }
    elif browse_deadline and not kept:
        source_ids = {source['id'] for source in browse_deadline['knowledgeSources']}
        generated = {
            'text': browse_deadline['text'],
            'webSources': [{key: item[key] for key in ('number', 'title', 'url')} for item in sources
                           if f"site-{item['number']}" in source_ids],
            'webSourcesCited': True, 'citations': [],
            'behavior': body.mode if body.mode != '自动' else '分析', 'provider': 'local-knowledge',
        }
    elif (closed_files or closed_pages) and not has_candidate:
        generated = {'text': '能核对的报名已经截止，暂时没有可推荐的项目。',
                     'knowledgeSources': closed_files,
                     'webSources': [{key: item[key] for key in ('number', 'title', 'url')} for item in closed_pages],
                     'webSourcesCited': True, 'citations': [], 'provider': 'local-knowledge',
                     'behavior': body.mode if body.mode != '自动' else '分析'}
    elif impact and not has_candidate:
        generated = {'text': '按这次使用的参与条件，暂时没有适合推荐的项目。你可以在「记忆影响」里查看被筛掉的项目。',
                     'behavior': body.mode if body.mode != '自动' else '分析', 'citations': [],
                     'provider': 'local-knowledge'}
    elif before['knowledge_deadline'] and not (kept or sources or compare_eligibility):
        generated = {'text': '暂时没有可核对的公告。你可以把竞赛通知上传到知识库，再问一次。',
                     'behavior': body.mode if body.mode != '自动' else '分析', 'citations': [],
                     'provider': 'local-knowledge'}
    else:
        instruction = (f'当前北京时间日期是 {today.isoformat()}。必须核对赛事名称、届次和事项。'
                       '索引及其他届次不能覆盖当前文件，不可从缺失的年份推算剩余天数。')
        if compare_eligibility or impact:
            instruction += ('\n只从本轮公告候选中推荐项目。逐项对照报名、参赛条件与个人证据，并引用相应来源。'
                            '过期或不符硬条件的项目不可推荐。截止或资格缺少依据时标为待核实，'
                            '说明具体缺哪一项。证书仅证明其原文写明的奖项或经历。'
                            '用户本次放宽偏好时仍须核对公告硬条件。')
        school_context = {'school': school} if before['personal'] and school.get('name') else {}
        generated = deepseek.generate(body.text, body.mode, before['memories'],
                                      [] if compare_eligibility or impact else before['history'],
                                      knowledge_files=kept, web_results=sources, knowledge_instruction=instruction,
                                      **school_context)
        if before['personal']:
            generated['memory_input_versions'] = {row['id']: row['version'] for row in before['memories']}
    if used_school_site:
        generated['schoolSource'] = school
    if school and (before['personal'] or before['official_query']):
        generated['school_settings'] = school
    if lookup_note:
        generated['text'] += '\n\n' + lookup_note
    if impact:
        versions = {m['id']: m['version'] for m in before['memories']}
        generated['memoryImpact'] = [{**item, 'version': versions[item['id']]} for item in impact if item['id'] in versions]
        if not generated['memoryImpact']:
            generated.pop('memoryImpact')
    generated['knowledge_versions'] = {item['id']: item['version'] for item in files}
    return generated


def process_turn(body, who, on_text=None):
    if body.mode not in ['共情', '分析', '挑战', '自动']: raise HTTPException(422, '模式不正确')
    if not body.text.strip(): raise HTTPException(422, '消息不能为空')
    # Preserve hashes written by previous versions for ordinary chat retries.
    payload = body.model_dump_json(exclude=None if body.webSearch else {'webSearch'})
    payload_hash = hashlib.sha256(payload.encode()).hexdigest()
    with db() as c:
        before = snapshot(c, who, body)
        cached = cached_turn(c, who, body, payload_hash)
        if cached is not None: return cached
        turn_started = now()
        trackers, previous_views = ([], []) if body.webSearch else archive_context(c, who, body)
        open_challenge = c.execute("SELECT * FROM challenges WHERE owner=? AND cid=? AND sid=? AND status='pending'",
                                   (who, body.conversation, body.segment)).fetchone()
        if open_challenge and not challenge_evidence(c, open_challenge):
            c.execute("UPDATE challenges SET status='invalidated' WHERE owner=? AND id=?", (who, open_challenge['id']))
            open_challenge = None
    # Network I/O never holds the SQLite write lock. Failures leave no partial turn.
    reminder = None if body.webSearch else interpret_reminder(body.text, before['permissions'])
    candidate = None
    proposal, archive_failed = None, False
    candidates, memory_method, memory_failed = [], 'none', False
    use_knowledge = bool(before['knowledge_files'] or before['school'] or before['knowledge_deadline'])
    public_only = False
    if before['school_question']:
        generated = reply_for_school(body, before)
    elif body.webSearch and before['personal']:
        generated = reply_with_knowledge(body, before)
    elif body.webSearch and knowledge.personal_question(body.text):
        generated = {'text': '选用包含你个人资料的记忆库后，我可以结合获准使用的内容核对。',
                     'behavior': body.mode if body.mode != '自动' else '分析', 'citations': [],
                     'provider': 'local-knowledge'}
    elif body.webSearch and not knowledge_web.declines_web(body.text):
        public_only = True
        school = before['school']
        sources, note = knowledge_web.official_lookup(before['official_query'], school_name=school.get('name', ''),
                                                       school_url=school.get('url', ''))
        generated = deepseek.generate(body.text, body.mode, [], [], on_text=on_text,
                                      web_results=sources or web_search.search(body.text))
        if school and before['official_query']:
            generated['school_settings'] = school
            if sources:
                generated['schoolSource'] = school
        if note:
            generated['text'] += '\n\n' + note
    elif reminder:
        generated = {'text': reminder['text'], 'behavior': '提醒', 'citations': [], 'provider': 'local-reminder'}
    else:
        can_extract = body.library and all(before['permissions'].get(k, False) for k in categories(body.text))
        # Memory classification cannot turn a valid conversational reply into an error.
        with ThreadPoolExecutor(max_workers=2) as pool:
            memory_job = pool.submit(choose_memories, body.text) if can_extract else None
            archive_job = None
            if trackers or previous_views:
                archive_job = pool.submit(
                    judge_archive, body.text,
                    [{key: t[key] for key in ('id', 'name', 'unit')} for t in trackers],
                    [{key: m[key] for key in ('id', 'content', 'kind')} for m in previous_views],
                )
            args = (body.text, body.mode, before['memories'], before['history'])
            candidate_id = None
            if can_extract and body.mode in ('挑战', '自动') and before['memories'] and not before['challenge_scope_closed'] and not open_challenge:
                try:
                    candidate_id = nominate_challenge(body.text, before['memories'], body.mode)
                except HTTPException:
                    pass
            candidate = next((m for m in before['memories'] if m['id'] == candidate_id), None)
            if candidate:
                generated = {'text': '这次的话和一条旧记录可能有关。我们先核对，再决定要不要继续分析。',
                             'behavior': '挑战', 'citations': [candidate['id']], 'provider': 'local-confirmation'}
            elif use_knowledge:
                generated = reply_with_knowledge(body, before)
            elif before['capsules']:
                # Capsule-derived text is sent only after the permission and version check below.
                generated = deepseek.generate(*args, capsules=before['capsules'])
                generated['capsule_versions'] = {row['id']: row['version'] for row in before['capsules']}
            else:
                generated = deepseek.generate(*args, on_text=on_text) if on_text else generate_reply(*args)
            if memory_job:
                candidates, memory_method, memory_failed = memory_job.result()
            if archive_job:
                try:
                    proposal = archive_job.result()
                except HTTPException:
                    archive_failed = True
    with db() as c:
        after = snapshot(c, who, body)
        cached = cached_turn(c, who, body, payload_hash)
        if cached is not None: return cached
        if before != after:
            raise HTTPException(409, '对话或记忆在回复期间发生变化，请重试')
        if not c.execute('SELECT 1 FROM contexts WHERE owner=? AND id=?', (who, body.segment)).fetchone():
            c.execute('INSERT INTO contexts VALUES(?,?,?,?)', (who, body.segment, body.conversation, body.library))
        stamp = now()
        c.execute('INSERT INTO messages VALUES(?,?,?,?,?,?,?)', (who, body.id, body.conversation, body.segment, body.library, body.text, stamp))
        c.execute("UPDATE challenges SET status='invalidated' WHERE owner=? AND cid=? AND sid<>? AND status='pending'",
                  (who, body.conversation, body.segment))
        extraction, created = 'no_match', []
        if body.webSearch:
            extraction = 'search_only'
        elif before['school_question']:
            extraction = 'lookup_only'
        elif reminder:
            extraction = 'reminder'
            if 'content' in reminder:
                c.execute("INSERT INTO reminders VALUES(?,?,?,?,'pending')", (who, body.id, reminder['content'], reminder['due']))
                generated['reminderId'] = body.id
        elif not body.library: extraction = 'unbound'
        elif not allowed(c, who, body.text): extraction = 'sensitive_skipped'
        elif candidate:
            extraction, memory_method = 'deferred', 'none'
            goals = goal_versions(visible(c, who, body.library))
            c.execute("UPDATE challenges SET status='invalidated' WHERE owner=? AND cid=? AND status='pending'",
                      (who, body.conversation))
            c.execute('INSERT INTO challenges VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                      (who, uid(), body.conversation, body.segment, body.library, body.id, candidate['id'],
                       candidate['version'], json.dumps(goals), 'pending', None, None, stamp))
        else:
            created = record_candidates(c, who, body.library, body.id, candidates, stamp)
            extraction = 'recorded' if created else ('duplicate' if candidates else ('unavailable' if memory_failed else 'no_match'))
            if created:
                invalidate_challenges(c, who, bid=body.library, invalid_only=True)
        if proposal and any(proposal.values()):
            live_trackers, live_views = archive_context(c, who, body)
            def permitted(text):
                return allowed(c, who, text)
            counts = archive.record_proposals(c, who, body.library, body.id, body.text, turn_started, proposal,
                                              [t for t in trackers if t in live_trackers],
                                              [m for m in previous_views if m in live_views], permitted)
            if any(counts.values()):
                generated['archive'] = counts
        if archive_failed:
            generated['archive'] = {'recorded': 0, 'pending': 0, 'changes': 0, 'unavailable': True}
        if body.library and not body.webSearch and not reminder and allowed(c, who, body.text):
            quote = planning.draft_from_chat(body.text)
            if quote and not re.search(r'(?:不要|别|不用|不必)(?:记|保存)', body.text):
                generated['decisionDraftId'] = planning.save_draft(c, who, body.library, body.id, quote, stamp)
        result = {**generated, 'extraction': extraction, 'created': created, 'timestamp': stamp,
                  'memory_method': memory_method,
                  'evidence_versions': {m['id']: m['version'] for m in before['memories'] if m['id'] in generated['citations']}}
        uses_history = not (public_only or before['school_question'])
        inputs = {'messages': before['history_messages'] if uses_history else [],
                  'replies': before['history_replies'] if uses_history else [],
                  'memories': [] if public_only else [memory['id'] for memory in before['memories']],
                  'knowledge': list(generated.get('knowledge_versions', {}))}
        c.execute('INSERT INTO turns VALUES(?,?,?,?)', (who, body.id, payload_hash,
                  json.dumps({**result, 'input_sources': inputs}, ensure_ascii=False)))
        return result


def archive_tracker(c, who, bid, tracker_id, permitted):
    tracker = next((item for item in archive.trackers(c, who, bid, permitted) if item['id'] == tracker_id), None)
    if not tracker:
        raise HTTPException(404, '找不到这个跟踪项')
    return tracker


@app.get('/api/archive')
def read_archive(library_id: str, request: Request):
    who = owner(request)
    with db() as c:
        library(c, who, library_id)
        def permitted(text):
            return allowed(c, who, text)
        stamp = now()
        memories = [m for m in visible(c, who, library_id)
                    if permitted(m['content'] + '\n' + m['sourceMessage']['text'])]
        timeline = [m for m in memories if m['status'] in ('active', 'superseded', 'expired')]
        all_trackers = [archive.tracker_view(c, who, t, stamp, permitted)
                        for t in archive.trackers(c, who, library_id, permitted)]
        first = c.execute('SELECT created FROM workspace_started WHERE owner=?', (who,)).fetchone()
        days = max(1, (archive.today(stamp) - archive.today(first['created'] if first else stamp)).days + 1)
        relevant = {m['id']: m['content'] if m['status'] != 'rejected' else None for m in memories}
        corrections = [
            {'id': row['id'], 'action': row['action'], 'created': row['created'], 'content': relevant[row['memory']]}
            for row in c.execute('''SELECT e.id,e.action,e.created,e.memory FROM events e
                JOIN memories m ON m.owner=e.owner AND m.id=e.memory
                WHERE e.owner=? AND m.bid=? AND e.action IN ('edit','change_goal','goal_changed','reject','record_wrong')
                ORDER BY e.created DESC,e.rowid DESC''', (who, library_id))
            if row['memory'] in relevant
        ]
        evidence = archive.portrait_evidence(memories)
        return {'memories': timeline, 'trackers': all_trackers,
                'decisions': planning.decisions(c, who, library_id),
                'changes': archive.changes(c, who, library_id, memories, permitted),
                'portrait': archive.read_portrait(c, who, library_id, evidence, permitted),
                'portraitNeedsRefresh': archive.portrait_needs_refresh(c, who, library_id, evidence),
                'relation': {'days': days, 'corrections': corrections[:10]}}


def portrait_snapshot(c, who, bid):
    library(c, who, bid)
    return archive.portrait_evidence([
        m for m in visible(c, who, bid) if allowed(c, who, m['content'] + '\n' + m['sourceMessage']['text'])
    ])


@app.post('/api/archive/{bid}/portrait/refresh')
def refresh_portrait(bid: str, request: Request):
    who = owner(request)
    with turn_lock(who, ('portrait', bid)):
        with db() as c:
            evidence = portrait_snapshot(c, who, bid)
            if not archive.portrait_needs_refresh(c, who, bid, evidence):
                return {'ok': True}
        compact = [{'id': m['id'], 'kind': m['kind'], 'content': m['content'],
                    'message': m['sourceMessage']['id']} for m in evidence]
        proposed = judge_portrait(compact, archive.PORTRAIT_FACETS)
        with db() as c:
            current = portrait_snapshot(c, who, bid)
            fingerprint = archive.portrait_fingerprint(current)
            if fingerprint != archive.portrait_fingerprint(evidence):
                raise HTTPException(409, '记忆已变化，请重新读取画像')
            leaves = archive.clean_portrait(proposed, current, lambda text: allowed(c, who, text))
            c.execute('''INSERT INTO archive_portraits VALUES(?,?,?,?) ON CONFLICT(owner,bid) DO UPDATE SET
                fingerprint=excluded.fingerprint,leaves=excluded.leaves''',
                (who, bid, fingerprint, json.dumps(leaves, ensure_ascii=False)))
    return {'ok': True}


@app.post('/api/archive/{bid}/portrait/{facet}/dismiss')
def dismiss_portrait(bid: str, facet: str, request: Request):
    who = owner(request)
    if facet not in archive.PORTRAIT_FACETS:
        raise HTTPException(404, '找不到这片叶子')
    with db() as c:
        evidence = portrait_snapshot(c, who, bid)
        leaves = archive.read_portrait(c, who, bid, evidence, lambda text: allowed(c, who, text))
        leaf = next((item for item in leaves if item['facet'] == facet), None)
        if leaf:
            c.execute('INSERT OR IGNORE INTO archive_portrait_corrections VALUES(?,?,?,?,?,?)',
                      (who, bid, facet, json.dumps(sorted(leaf['evidence'])), leaf['title'], leaf['summary']))
    return {'ok': True}


@app.post('/api/archive/{bid}/trackers')
def new_tracker(bid: str, body: archive.TrackerInput, request: Request):
    who = owner(request)
    with db() as c:
        library(c, who, bid)
        archive.create_tracker(c, who, bid, body, now(), lambda text: allowed(c, who, text))
    return {'ok': True}


@app.put('/api/archive/{bid}/trackers/{tracker_id}/target')
def change_tracker_target(bid: str, tracker_id: str, body: archive.TargetInput, request: Request):
    who = owner(request)
    with db() as c:
        tracker = archive_tracker(c, who, bid, tracker_id, lambda text: allowed(c, who, text))
        archive.set_target(c, who, tracker, body, now())
    return {'ok': True}


@app.post('/api/archive/{bid}/trackers/{tracker_id}/entries')
def add_checkin(bid: str, tracker_id: str, body: archive.CheckIn, request: Request):
    who = owner(request)
    with db() as c:
        def permitted(text):
            return allowed(c, who, text)
        tracker = archive_tracker(c, who, bid, tracker_id, permitted)
        status = archive.write_checkin(c, who, tracker, body, now(), permitted)
    return {'status': status}


@app.patch('/api/archive/{bid}/trackers/{tracker_id}/entries/{entry_id}')
def change_checkin(bid: str, tracker_id: str, entry_id: str, body: archive.CheckInAction, request: Request):
    who = owner(request)
    with db() as c:
        def permitted(text):
            return allowed(c, who, text)
        tracker = archive_tracker(c, who, bid, tracker_id, permitted)
        archive.checkin_action(c, who, tracker, entry_id, body, permitted)
    return {'ok': True}


@app.patch('/api/archive/{bid}/changes/{change_id}')
def correct_change(bid: str, change_id: str, body: archive.ChangeAction, request: Request):
    who = owner(request)
    with db() as c:
        updated = c.execute('UPDATE cognitive_changes SET status=? WHERE owner=? AND bid=? AND id=?',
                            (body.action, who, bid, change_id))
        if not updated.rowcount:
            raise HTTPException(404, '找不到这条变化')
    return {'ok': True}


@contextmanager
def planning_scope(request, bid):
    who = owner(request)
    with db() as c:
        library(c, who, bid)
        yield c, who


class KnowledgeSchoolInput(BaseModel):
    name: str = Field(default='', max_length=100)
    url: str = Field(default='', max_length=500)


class KnowledgeFileInput(BaseModel):
    filename: str = Field(min_length=1, max_length=240)
    title: str = Field(default='', max_length=240)
    kind: Literal['notice', 'award', 'other']
    content: str = Field(min_length=1)

    @field_validator('content', mode='before')
    @classmethod
    def limit_upload(cls, value):
        if isinstance(value, str) and len(value) > ((knowledge.MAX_FILE_BYTES + 2) // 3) * 4:
            raise HTTPException(413, '文件需大于 0 且不超过 8 MB')
        return value


class KnowledgeEditInput(BaseModel):
    confirmed: bool = False
    title: str = Field(min_length=1, max_length=240)
    kind: Literal['notice', 'award', 'other']
    text: str = Field(max_length=knowledge.MAX_TEXT_CHARS)
    version: int = Field(ge=1)


@app.get('/api/knowledge/{bid}')
def read_knowledge(bid: str, request: Request, response: Response):
    response.headers['Cache-Control'] = 'private, no-store'
    with planning_scope(request, bid) as (c, who):
        return {'school': knowledge.school(c, who, bid), 'files': knowledge.list_files(c, who, bid)}


@app.put('/api/knowledge/{bid}/school')
def write_knowledge_school(bid: str, body: KnowledgeSchoolInput, request: Request):
    with planning_scope(request, bid) as (c, who):
        data_control.require_workspace(c, who)
        previous = knowledge.school(c, who, bid)
        saved = knowledge.save_school(c, who, bid, body.name, body.url)
        if saved != previous:
            data_control.invalidate_knowledge_replies(c, who, bid)
        return saved


@app.post('/api/knowledge/{bid}/files', status_code=201)
def upload_knowledge_file(bid: str, body: KnowledgeFileInput, request: Request):
    with planning_scope(request, bid) as (c, who):
        data_control.require_workspace(c, who)
    try:
        content = base64.b64decode(body.content, validate=True)
        parsed = knowledge.parse_file(body.filename, content)
    except (binascii.Error, ValueError) as error:
        raise HTTPException(422, str(error) or '不能读取附件') from error
    with planning_scope(request, bid) as (c, current_owner):
        if current_owner != who:
            raise HTTPException(409, '数据空间已变化，请重新上传')
        data_control.require_workspace(c, who)
        saved = knowledge.save_file(c, who, bid, uid(), body.filename, body.title, body.kind, content, parsed, now())
        data_control.advance(c, who)
        return saved


@app.get('/api/knowledge/{bid}/files/{identifier}')
def read_knowledge_file(bid: str, identifier: str, request: Request, response: Response):
    response.headers['Cache-Control'] = 'private, no-store'
    with planning_scope(request, bid) as (c, who):
        item = knowledge.get_file(c, who, bid, identifier)
        return {key: value for key, value in item.items() if key != 'content'}


@app.post('/api/knowledge/{bid}/files/{identifier}/extract')
def preview_knowledge_file(bid: str, identifier: str, request: Request, response: Response,
                           version: int = Query(ge=1)):
    response.headers['Cache-Control'] = 'private, no-store'
    with planning_scope(request, bid) as (c, who):
        data_control.require_workspace(c, who)
        item = knowledge.get_file(c, who, bid, identifier)
        planning.check_version(item, version)
    # OCR does not hold a database transaction. Never overwrite a handwritten edit.
    parsed = knowledge.parse_file(item['filename'], item['content'])
    with planning_scope(request, bid) as (c, current):
        if current != who:
            raise HTTPException(409, '数据空间已变化，请重新打开资料')
        data_control.require_workspace(c, current)
        planning.check_version(knowledge.get_file(c, current, bid, identifier), version)
    return parsed


@app.get('/api/knowledge/{bid}/files/{identifier}/download')
def download_knowledge_file(bid: str, identifier: str, request: Request):
    with planning_scope(request, bid) as (c, who):
        item = knowledge.get_file(c, who, bid, identifier)
    return Response(item['content'], media_type='application/octet-stream', headers={
        'Content-Disposition': "attachment; filename*=UTF-8''" + url_quote(item['filename'], safe=''),
        'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff',
    })


@app.put('/api/knowledge/{bid}/files/{identifier}')
def revise_knowledge_file(bid: str, identifier: str, body: KnowledgeEditInput, request: Request):
    with planning_scope(request, bid) as (c, who):
        data_control.require_workspace(c, who)
        previous = knowledge.get_file(c, who, bid, identifier)
        planning.check_version(previous, body.version)
        try:
            revised = knowledge.edit_file(c, who, bid, identifier, body.title, body.kind, body.text, now(),
                                          confirmed=body.confirmed)
        except ValueError as error:
            raise HTTPException(422, str(error)) from error
        if revised['version'] != previous['version']:
            data_control.invalidate_knowledge_replies(c, who, bid, identifier)
        return revised


@app.delete('/api/knowledge/{bid}/files/{identifier}')
def remove_knowledge_file(bid: str, identifier: str, request: Request, version: int = Query(ge=1)):
    with planning_scope(request, bid) as (c, who):
        data_control.require_workspace(c, who)
        if not data_control.erased(c, who, 'knowledge', identifier):
            planning.check_version(knowledge.get_file(c, who, bid, identifier), version)
            knowledge.delete_file(c, who, bid, identifier)
            data_control.mark_erased(c, who, 'knowledge', [identifier])
            data_control.invalidate_knowledge_replies(c, who, bid, identifier)
    return {'ok': True}


@app.get('/api/planning/{bid}/home')
def planning_home(bid: str, request: Request):
    with planning_scope(request, bid) as (c, who):
        day = archive.today(now()).isoformat()
        due_capsules = [row for row in planning.current_capsules(c, who, bid) if planning.capsule_due(row, day)]
        due_decisions = [row for row in planning.decisions(c, who, bid)
                         if not row['draft'] and not row['result'] and row['due'] and row['due'] <= day]
        return {'capsules': [{key: row[key] for key in ('id', 'kind', 'due', 'version')}
                             for row in sorted(due_capsules, key=lambda row: row['due'])[:3]],
                'decisions': [{'id': row['id'], 'title': row['title'] if allowed(c, who, row['title']) else '一项决定'}
                              for row in sorted(due_decisions, key=lambda row: row['due'])[:3]]}


@app.get('/api/planning/{bid}/decisions')
def read_decisions(bid: str, request: Request):
    with planning_scope(request, bid) as (c, who):
        return planning.decisions(c, who, bid)


@app.put('/api/planning/{bid}/decisions')
def put_decision(bid: str, body: planning.DecisionInput, request: Request):
    with planning_scope(request, bid) as (c, who):
        planning.save_decision(c, who, bid, body, now())
        return planning.decision(c, who, bid, body.id)


@app.delete('/api/planning/{bid}/decisions/{identifier}')
def delete_decision(bid: str, identifier: str, version: int, request: Request):
    with planning_scope(request, bid) as (c, who):
        planning.check_version(planning.decision(c, who, bid, identifier), version)
        c.execute('DELETE FROM decisions WHERE owner=? AND bid=? AND id=?', (who, bid, identifier))
        return {'ok': True}


@app.post('/api/planning/{bid}/decisions/{identifier}/review')
def review_decision(bid: str, identifier: str, body: planning.VersionInput, request: Request):
    who = owner(request)
    with turn_lock(who, ('decision-review', bid, identifier)):
        def read(c):
            library(c, who, bid)
            row = planning.decision(c, who, bid, identifier)
            planning.check_version(row, body.version)
            if row['draft'] or not row['result']:
                raise HTTPException(422, '请先保存决定和实际结果')
            evidence = {key: row[key] for key in ('title', 'choice', 'options', 'reason', 'expectation', 'result')}
            if not allowed(c, who, '\n'.join(evidence.values()) + '\n' + (row['original'] or '')):
                raise HTTPException(403, '相关敏感类别尚未授权给 AI')
            return row, evidence

        with db() as c:
            row, evidence = read(c)
            if row['review']:
                return {'review': row['review']}
        result = deepseek.review_decision(evidence)
        with db() as c:
            read(c)
            c.execute('UPDATE decisions SET review=? WHERE owner=? AND bid=? AND id=?', (result, who, bid, identifier))
        return {'review': result}


@app.get('/api/planning/{bid}/capsules')
def read_capsules(bid: str, request: Request, preview_day: date | None = None):
    with planning_scope(request, bid) as (c, who):
        day = (preview_day or archive.today(now())).isoformat()
        return {'preview': preview_day is not None, 'day': day,
                'items': [{**planning.capsule_metadata(row), 'dueNow': bool(planning.capsule_due(row, day))}
                          for row in planning.current_capsules(c, who, bid)]}


@app.get('/api/planning/{bid}/capsules/{identifier}')
def read_capsule(bid: str, identifier: str, request: Request):
    with planning_scope(request, bid) as (c, who):
        row = planning.capsule(c, who, bid, identifier)
        return {**row, 'dueNow': bool(planning.capsule_due(row, archive.today(now()).isoformat())),
                'versions': planning.capsule_versions(c, who, bid, identifier)}


@app.get('/api/planning/{bid}/capsules/{identifier}/images/{image_id}')
def read_capsule_image(bid: str, identifier: str, image_id: str, request: Request):
    with planning_scope(request, bid) as (c, who):
        image = c.execute('''SELECT mime,data FROM capsule_images WHERE owner=? AND bid=? AND id=? AND digest=?''',
                          (who, bid, identifier, image_id)).fetchone()
        if not image:
            raise HTTPException(404, '找不到这张胶囊图片')
        return Response(image['data'], media_type=image['mime'], headers={
            'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff',
        })


@app.put('/api/planning/{bid}/capsules')
def put_capsule(bid: str, body: planning.CapsuleInput, request: Request):
    with planning_scope(request, bid) as (c, who):
        planning.save_capsule(c, who, bid, body, now())
        return {'id': body.id}


@app.post('/api/planning/{bid}/capsules/{identifier}/act')
def capsule_action(bid: str, identifier: str, body: planning.CapsuleAction, request: Request):
    with planning_scope(request, bid) as (c, who):
        planning.act_on_capsule(c, who, bid, identifier, body, now())
        return {'ok': True}


@app.delete('/api/planning/{bid}/capsules/{identifier}')
def delete_capsule(bid: str, identifier: str, version: int, request: Request):
    with planning_scope(request, bid) as (c, who):
        planning.check_version(planning.capsule(c, who, bid, identifier), version)
        c.execute('DELETE FROM capsules WHERE owner=? AND bid=? AND id=?', (who, bid, identifier))
        return {'ok': True}


@app.get('/api/context-summary')
def context_summary(library_id: str, request: Request):
    """Recomputed from usable records, so corrections cannot leave stale summaries."""
    who = owner(request)
    with db() as c:
        library(c, who, library_id)
        rows = [m for m in visible(c, who, library_id) if m['status'] == 'active']
        return {'provider': 'local-rules', 'summary': '\n'.join(m['content'] for m in rows[:12]), 'sources': [m['source'] for m in rows[:12]]}


@app.get('/api/opportunities/demo')
def demo_opportunities(scenario: str = 'internship', relax: str | None = None):
    try:
        return opportunities.evaluate(scenario, relax)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error


class OpportunitySourceInput(BaseModel):
    libraryId: str = Field(min_length=1, max_length=128)
    sourceId: str = Field(min_length=1, max_length=128)


class OpportunityConditionInput(OpportunitySourceInput):
    kind: Literal['venue', 'timing']
    value: Literal['online_only', 'onsite_only', 'weekday_only', 'weekend_only']
    quote: str | None = Field(default=None, max_length=3000)
    effectiveFrom: date | None = None
    effectiveUntil: date | None = None
    limitUntil: date | None = None
    token: str | None = Field(default=None, max_length=100)


@lru_cache(maxsize=1)
def opportunity_catalog_data():
    return opportunity_live.load_catalog()


def opportunity_source(c, who, bid, source_id):
    row = opportunity_records.sources(c, who, bid, source_id).fetchone()
    if not row or not 0 < len(row['text'].strip()) <= 3000 or categories(row['text']):
        raise HTTPException(404, '原话不可用，请从当前库重新选择')
    return row


def opportunity_candidate_scope(c, who, bid, row):
    return [who, bid, row['id'], row['created'], data_control.revision(c, who),
            hashlib.sha256(row['text'].encode()).hexdigest()]


@app.get('/api/opportunities/catalog')
def catalog_opportunities(request: Request, response: Response, library_id: str | None = None,
                          day: date | None = None, year: int | None = Query(default=None, ge=1, le=5),
                          relax: str | None = None, example: bool = False):
    response.headers['Cache-Control'] = 'private, no-store'
    reference_now = datetime.now(opportunity_records.CHINA_TIME)
    today = reference_now.date()
    if day is not None and day > today:
        raise HTTPException(422, '参考日期不能晚于今天')

    conditions = []
    if example:
        day, year = date(2026, 10, 1), 2
        conditions = [{
            'id': 'example-online', 'kind': 'venue', 'value': 'online_only', 'label': '只看线上',
            'quote': '下个月我先只看线上项目。', 'date': '2026-09-30', 'confirmedAt': '2026-09-30',
            'effectiveFrom': '2026-10-01', 'effectiveUntil': '2026-10-31',
        }]
    elif library_id:
        with planning_scope(request, library_id) as (c, who):
            for row in opportunity_records.records(c, who, library_id):
                if (not categories(row['text']) and
                        opportunity_records.sources(c, who, library_id, row['source']).fetchone()):
                    conditions.append(opportunity_records.present(row))

    catalog = opportunity_catalog_data()
    evaluation_day = day or today
    relevant = [item for item in conditions if not item.get('supersededFrom')
                or item['supersededFrom'] > evaluation_day.isoformat()]
    try:
        result = opportunity_live.evaluate(catalog, relevant, as_of=evaluation_day,
                                           student_year=year, relax=relax,
                                           now=reference_now if day is None else None, include_closed=day is not None)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    active_ids = {item['id'] for item in result['preferences']}
    inactive = [{**item, 'reason': '该条件在所选日期未生效'} for item in relevant
                if item['id'] not in active_ids and not item.get('supersededFrom')]
    return {**result, 'school': catalog['school'], 'today': today.isoformat(),
            'isReplay': day is not None, 'isExample': example, 'year': year,
            'inactiveConditions': inactive}


@app.get('/api/opportunities/sources')
def opportunity_sources(request: Request, response: Response, library_id: str):
    response.headers['Cache-Control'] = 'private, no-store'
    with planning_scope(request, library_id) as (c, who):
        result = []
        for row in opportunity_records.sources(c, who, library_id):
            if 0 < len(row['text'].strip()) <= 3000 and not categories(row['text']):
                result.append({'id': row['id'], 'conversation': row['cid'], 'text': row['text'],
                               'date': opportunity_records.source_day(row['created']).isoformat()})
                if len(result) == 30:
                    break
    return {'sources': result}


@app.post('/api/opportunities/conditions/extract')
def extract_opportunity_conditions(body: OpportunitySourceInput, request: Request, response: Response):
    response.headers['Cache-Control'] = 'private, no-store'
    with planning_scope(request, body.libraryId) as (c, who):
        row = opportunity_source(c, who, body.libraryId, body.sourceId)
        scope = opportunity_candidate_scope(c, who, body.libraryId, row)
    result = opportunity_live.extract_conditions(row['text'], source_date=opportunity_records.source_day(row['created']))
    with planning_scope(request, body.libraryId) as (c, current_owner):
        current = opportunity_source(c, current_owner, body.libraryId, body.sourceId)
        if scope != opportunity_candidate_scope(c, current_owner, body.libraryId, current):
            raise HTTPException(409, '原话或数据范围已变化，请重新提取')
        stamp = now()
        candidates = [{**item, 'token': opportunity_records.issue(scope, item, stamp)} for item in result['candidates']]
    return {**result, 'candidates': candidates}


@app.post('/api/opportunities/conditions')
def confirm_opportunity_condition(body: OpportunityConditionInput, request: Request):
    with planning_scope(request, body.libraryId) as (c, who):
        row = opportunity_source(c, who, body.libraryId, body.sourceId)
        source_date = opportunity_records.source_day(row['created'])
        stamp = now()
        if body.token:
            candidate = {'kind': body.kind, 'value': body.value, 'quote': body.quote,
                         'effectiveFrom': body.effectiveFrom.isoformat() if body.effectiveFrom else None,
                         'effectiveUntil': body.effectiveUntil.isoformat() if body.effectiveUntil else None}
            scope = opportunity_candidate_scope(c, who, body.libraryId, row)
            if not opportunity_records.verify(scope, candidate, body.token, stamp):
                raise HTTPException(409, '候选条件已变化，请重新提取或手动确认')
        else:
            if body.quote is not None or body.effectiveFrom is not None or body.limitUntil is not None:
                raise HTTPException(422, '手动确认使用所选原话及其适用时间')
            try:
                candidate = opportunity_live.manual_candidate(row['text'], body.kind, body.value,
                                                              source_date=source_date, effective_until=body.effectiveUntil)
            except ValueError as error:
                raise HTTPException(422, str(error)) from error
        quote = candidate.get('quote')
        start = row['text'].find(quote) if isinstance(quote, str) and quote else -1
        if start < 0:
            raise HTTPException(422, '条件需要在原话中有明确依据')
        effective_until = candidate['effectiveUntil']
        if body.limitUntil:
            limit = body.limitUntil.isoformat()
            if limit < candidate['effectiveFrom'] or (effective_until and limit > effective_until):
                raise HTTPException(422, '结束日期需落在原话的适用时间内')
            effective_until = limit
        identifier = uid()
        replacement_day = max(candidate['effectiveFrom'], opportunity_records.source_day(stamp).isoformat())
        c.execute('''UPDATE opportunity_conditions SET superseded_from=?
            WHERE owner=? AND bid=? AND kind=? AND (superseded_from IS NULL OR superseded_from>?)''',
            (replacement_day, who, body.libraryId, body.kind, replacement_day))
        c.execute('INSERT INTO opportunity_conditions VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
            (who, body.libraryId, identifier, body.kind, body.value, body.sourceId, start, start + len(quote),
             candidate['effectiveFrom'], effective_until, None, stamp))
        data_control.advance(c, who)
    return {'id': identifier}


@app.delete('/api/opportunities/conditions/{identifier}')
def withdraw_opportunity_condition(identifier: str, library_id: str, request: Request):
    with planning_scope(request, library_id) as (c, who):
        deleted = c.execute('DELETE FROM opportunity_conditions WHERE owner=? AND bid=? AND id=?',
                            (who, library_id, identifier))
        if deleted.rowcount:
            data_control.advance(c, who)
    return {'ok': True}


@app.get('/api/data/state')
def workspace_data_state(request: Request, response: Response):
    who = owner(request, check_workspace=False)
    with db() as c:
        data_control.require_workspace(c, who)
        response.headers['Cache-Control'] = 'no-store'
        return data_control.state(c, who)


@app.get('/api/data/export')
def export_workspace_data(request: Request, response: Response, library_id: str | None = None):
    who = owner(request)
    with db() as c:
        data_control.require_workspace(c, who)
        timeline, portrait = [], []
        if library_id is not None:
            library(c, who, library_id)
            records = visible(c, who, library_id)
            timeline = [
                {key: memory[key] for key in ('id', 'source', 'content', 'kind', 'status', 'created', 'updated')}
                for memory in records if memory['status'] in ('active', 'superseded', 'expired')
            ]
            portrait = archive.read_portrait(c, who, library_id, portrait_snapshot(c, who, library_id),
                                             lambda text: allowed(c, who, text))
        response.headers['Cache-Control'] = 'private, no-store'
        return {'workspace': who, 'revision': data_control.revision(c, who),
                **data_control.export_library(c, who, library_id, now(), timeline, portrait)}


@app.delete('/api/data/memories/{memory_id}')
def permanently_delete_memory(memory_id: str, body: EraseMemory, request: Request):
    who = owner(request)
    with db() as c:
        data_control.require_workspace(c, who)
        data_control.erase_memory(c, who, memory_id, body.version, body.scope == 'source', body.blockSource)
        return data_control.state(c, who)


@app.delete('/api/data/conversations/{conversation_id}')
def permanently_delete_conversation(conversation_id: str, request: Request):
    who = owner(request)
    with db() as c:
        data_control.require_workspace(c, who)
        data_control.erase_conversation(c, who, conversation_id)
        return data_control.state(c, who)


@app.delete('/api/data/workspace')
def erase_workspace_data(request: Request):
    who = owner(request)
    with db() as c:
        new_owner = uid()
        data_control.reset_workspace(c, who, new_owner, now())
        return data_control.state(c, new_owner)


if static_dir := os.environ.get('QIYU_STATIC_DIR'):
    app.mount('/', StaticFiles(directory=static_dir, html=True), name='frontend')
