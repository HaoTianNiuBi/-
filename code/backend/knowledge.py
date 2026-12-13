"""Personal source files for one workspace and memory library."""

import base64
import logging
import os
import re
import shutil
import subprocess
import threading
import unicodedata
from datetime import date
from functools import lru_cache
from io import BytesIO
from pathlib import Path, PurePath
from tempfile import TemporaryDirectory
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

from fastapi import HTTPException
from attachment_images import normalize_ocr, validate_image
from pdf_extract import read_pdf

import knowledge_web


MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_TEXT_CHARS = 60_000
KINDS = {'notice', 'award', 'other'}
MIME_TYPES = {
    '.txt': 'text/plain', '.md': 'text/markdown', '.pdf': 'application/pdf',
    '.docx': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    '.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.webp': 'image/webp',
}
QUOTABLE_FIELDS = 'id,title,filename,kind,mime,size,status,created,updated,version'
SCHEMA = '''
CREATE TABLE IF NOT EXISTS knowledge_school(
    owner TEXT NOT NULL, bid TEXT NOT NULL, name TEXT NOT NULL, url TEXT NOT NULL,
    PRIMARY KEY(owner,bid)
);
CREATE TABLE IF NOT EXISTS knowledge_files(
    owner TEXT NOT NULL, bid TEXT NOT NULL, id TEXT NOT NULL, title TEXT NOT NULL,
    filename TEXT NOT NULL, kind TEXT NOT NULL, mime TEXT NOT NULL, size INTEGER NOT NULL,
    status TEXT NOT NULL, text TEXT NOT NULL, content BLOB NOT NULL,
    created INTEGER NOT NULL, updated INTEGER NOT NULL, version INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY(owner,bid,id)
);
CREATE TABLE IF NOT EXISTS knowledge_warnings(
    owner TEXT NOT NULL, bid TEXT NOT NULL, id TEXT NOT NULL, warning TEXT NOT NULL,
    PRIMARY KEY(owner,bid,id),
    FOREIGN KEY(owner,bid,id) REFERENCES knowledge_files(owner,bid,id) ON DELETE CASCADE
);
'''


def _summary(row):
    result = {field: row[field] for field in QUOTABLE_FIELDS.split(',')}
    if row['warning']:
        result['warning'] = row['warning']
    return result


def list_files(c, who, bid):
    return [_summary(row) for row in c.execute(f'''SELECT {QUOTABLE_FIELDS},warning FROM knowledge_files LEFT JOIN knowledge_warnings USING(owner,bid,id)
        WHERE owner=? AND bid=? ORDER BY updated DESC,id''', (who, bid))]


def get_file(c, who, bid, identifier):
    row = c.execute('SELECT * FROM knowledge_files LEFT JOIN knowledge_warnings USING(owner,bid,id) WHERE owner=? AND bid=? AND id=?', (who, bid, identifier)).fetchone()
    if row is None:
        raise HTTPException(404, '资料不存在或不在当前记忆库')
    return {**_summary(row), 'text': row['text'], 'content': row['content']}


def school(c, who, bid):
    row = c.execute('SELECT name,url FROM knowledge_school WHERE owner=? AND bid=?', (who, bid)).fetchone()
    return dict(row) if row else {'name': '', 'url': ''}


def save_school(c, who, bid, name, url):
    name = name.strip()
    try:
        url = knowledge_web.school_url(url)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    if len(name) > 100:
        raise HTTPException(422, '学校名称最多 100 字')
    if name or url:
        c.execute('''INSERT INTO knowledge_school(owner,bid,name,url) VALUES(?,?,?,?)
            ON CONFLICT(owner,bid) DO UPDATE SET name=excluded.name,url=excluded.url''', (who, bid, name, url))
    else:
        c.execute('DELETE FROM knowledge_school WHERE owner=? AND bid=?', (who, bid))
    return {'name': name, 'url': url}


def safe_filename(filename):
    name = filename.replace('\\', '/').rsplit('/', 1)[-1].strip()
    if not name or len(name) > 180 or re.search(r'[\x00-\x1f\x7f]', name):
        raise HTTPException(422, '文件名无效或超过 180 字')
    return name


def _file_title(title, filename):
    title = (title or '').strip() or PurePath(filename).stem
    if not title or len(title) > 180:
        raise HTTPException(422, '资料名称需为 1 到 180 字')
    return title


def _file_kind(kind):
    if kind not in KINDS:
        raise HTTPException(422, '资料类型无效')
    return kind


def _text(content):
    encodings = ('utf-16',) if content.startswith((b'\xff\xfe', b'\xfe\xff')) else ('utf-8-sig', 'gb18030')
    for encoding in encodings:
        try:
            result = content.decode(encoding)
        except UnicodeError:
            continue
        if '\x00' not in result:
            return result
    raise HTTPException(422, '无法读取文本文档，请另存为 UTF-8 后上传')


def _docx(content):
    namespace = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
    with ZipFile(BytesIO(content)) as archive:
        document = archive.getinfo('word/document.xml')
        if document.file_size > MAX_FILE_BYTES:
            raise HTTPException(422, 'Word 文档正文过大')
        xml = archive.read(document)
    if re.search(rb'<!\s*(?:DOCTYPE|ENTITY)', xml.replace(b'\0', b''), re.IGNORECASE):
        raise HTTPException(422, 'Word 文档格式不受支持')
    root = ElementTree.fromstring(xml)
    return '\n'.join(''.join(node.text or '' for node in paragraph.iter(namespace + 't'))
                     for paragraph in root.iter(namespace + 'p'))


WINDOWS_OCR = r'''
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName System.Runtime.WindowsRuntime
[Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime] > $null
[Windows.Storage.FileAccessMode, Windows.Storage, ContentType=WindowsRuntime] > $null
[Windows.Storage.Streams.IRandomAccessStream, Windows.Storage.Streams, ContentType=WindowsRuntime] > $null
[Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime] > $null
[Windows.Graphics.Imaging.BitmapTransform, Windows.Graphics.Imaging, ContentType=WindowsRuntime] > $null
[Windows.Graphics.Imaging.SoftwareBitmap, Windows.Graphics.Imaging, ContentType=WindowsRuntime] > $null
[Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime] > $null
[Windows.Media.Ocr.OcrResult, Windows.Foundation, ContentType=WindowsRuntime] > $null
[Windows.Globalization.Language, Windows.Globalization, ContentType=WindowsRuntime] > $null
$asTask = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.IsGenericMethod -and $_.GetGenericArguments().Length -eq 1 -and
    $_.GetParameters().Length -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
} | Select-Object -First 1
function Get-Result($operation, [Type]$type) {
    $task = $asTask.MakeGenericMethod($type).Invoke($null, @($operation))
    $task.GetAwaiter().GetResult()
}
$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage([Windows.Globalization.Language]::new('zh-Hans-CN'))
if (!$engine) { $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages() }
if (!$engine) { exit 0 }
$file = Get-Result ([Windows.Storage.StorageFile]::GetFileFromPathAsync($env:QIYU_OCR_IMAGE)) ([Windows.Storage.StorageFile])
$stream = Get-Result ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
$decoder = Get-Result ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
$maxDimension = [Math]::Max($decoder.PixelWidth, $decoder.PixelHeight)
if ($maxDimension -gt 15000 -or [long]$decoder.PixelWidth * $decoder.PixelHeight -gt 32000000) { exit 0 }
$transform = [Windows.Graphics.Imaging.BitmapTransform]::new()
$scale = [Math]::Min(1, [Windows.Media.Ocr.OcrEngine]::MaxImageDimension / $maxDimension)
$transform.ScaledWidth = [uint32][Math]::Max(1, [Math]::Floor($decoder.PixelWidth * $scale))
$transform.ScaledHeight = [uint32][Math]::Max(1, [Math]::Floor($decoder.PixelHeight * $scale))
$bitmap = Get-Result ($decoder.GetSoftwareBitmapAsync(
    [Windows.Graphics.Imaging.BitmapPixelFormat]::Bgra8, [Windows.Graphics.Imaging.BitmapAlphaMode]::Ignore,
    $transform, [Windows.Graphics.Imaging.ExifOrientationMode]::RespectExifOrientation,
    [Windows.Graphics.Imaging.ColorManagementMode]::DoNotColorManage)) ([Windows.Graphics.Imaging.SoftwareBitmap])
$result = Get-Result ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
[Console]::Write(($result.Lines | ForEach-Object { $_.Text }) -join "`n")
'''


@lru_cache(maxsize=1)
def _tesseract_command():
    executable = shutil.which('tesseract')
    if not executable:
        return None
    try:
        result = subprocess.run([executable, '--list-langs'], check=True, capture_output=True, timeout=5,
                                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except (OSError, subprocess.SubprocessError):
        return None
    installed = set(result.stdout.decode('utf-8', errors='replace').split())
    languages = '+'.join(language for language in ('chi_sim', 'eng') if language in installed)
    return (executable, languages) if languages else None


def _run_ocr(command, environment):
    return subprocess.run(command, check=True, capture_output=True, timeout=15, env=environment,
                          creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)).stdout.decode('utf-8').strip()


_ocr_lock = threading.Lock()


@lru_cache(maxsize=1)
def _rapid_engine():
    # The optional Linux wheel includes the models. No network OCR service.
    from rapidocr_onnxruntime import RapidOCR
    return RapidOCR(intra_op_num_threads=2, inter_op_num_threads=1)


def _image(content, extension):
    if os.getenv('QIYU_OCR_ENGINE', 'auto').lower() == 'rapidocr':
        try:
            with _ocr_lock:
                lines, _ = _rapid_engine()(content)
            result = '\n'.join(row[1] for row in (lines or []) if row[1])
            if result.strip():
                return normalize_ocr(result.strip())
        except Exception as error:
            # A broken optional runtime must not lose the original upload.
            logging.getLogger(__name__).warning('RapidOCR unavailable (%s)', type(error).__name__)
    with TemporaryDirectory(prefix='qiyu-ocr-') as directory:
        path = Path(directory, f'image{extension}').resolve()
        path.write_bytes(content)
        if os.name == 'nt':
            executable = Path(os.environ.get('SystemRoot', 'C:/Windows'), 'System32/WindowsPowerShell/v1.0/powershell.exe')
            encoded = base64.b64encode(WINDOWS_OCR.encode('utf-16-le')).decode('ascii')
            arguments = [str(executable), '-NoProfile', '-NonInteractive', '-EncodedCommand', encoded]
            try:
                text = _run_ocr(arguments, {**os.environ, 'QIYU_OCR_IMAGE': str(path)})
            except (OSError, UnicodeError, subprocess.SubprocessError):
                text = ''
            if text:
                return normalize_ocr(text)
        if command := _tesseract_command():
            executable, languages = command
            try:
                return normalize_ocr(_run_ocr([executable, str(path), 'stdout', '-l', languages, '--psm', '6'], None))
            except (OSError, UnicodeError, subprocess.SubprocessError):
                pass
    return ''


def parse_file(filename, content):
    filename = safe_filename(filename)
    extension = PurePath(filename).suffix.lower()
    mime = MIME_TYPES.get(extension)
    if mime is None:
        raise HTTPException(415, '支持 TXT、Markdown、PDF、DOCX、PNG、JPG 和 WebP')
    if not content or len(content) > MAX_FILE_BYTES:
        raise HTTPException(413, '文件需大于 0 且不超过 8 MB')
    warning = ''
    try:
        if extension in ('.txt', '.md'):
            result = _text(content)
        elif extension == '.docx':
            result = _docx(content)
        elif extension == '.pdf':
            if b'%PDF-' not in content[:1024]:
                raise HTTPException(422, '文件不是有效的 PDF')
            result, warning = read_pdf(content, _image, MAX_TEXT_CHARS)
        else:
            validate_image(content, extension)
            result = _image(content, extension)
    except (BadZipFile, KeyError, ElementTree.ParseError, RecursionError, ValueError) as error:
        raise HTTPException(422, '无法读取该文件，请检查文件格式或重新导出') from error
    result = result.replace('\x00', '').strip()
    if len(result) > MAX_TEXT_CHARS:
        warning += '正文超过 60,000 字，只保留了前 60,000 字，请拆分后上传。'
        result = result[:MAX_TEXT_CHARS]
    status = ('partial' if warning else 'ready') if result else 'needs_text'
    return {'mime': mime, 'text': result, 'status': status, **({'warning': warning} if warning else {})}


def save_file(c, who, bid, identifier, filename, title, kind, content, parsed, stamp):
    name = safe_filename(filename)
    c.execute('''INSERT INTO knowledge_files(owner,bid,id,title,filename,kind,mime,size,status,text,content,created,updated)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)''',
        (who, bid, identifier, _file_title(title, name), name, _file_kind(kind), parsed['mime'],
         len(content), parsed['status'], parsed['text'], content, stamp, stamp))
    if parsed.get('warning'):
        c.execute('INSERT INTO knowledge_warnings(owner,bid,id,warning) VALUES(?,?,?,?)',
                  (who, bid, identifier, parsed['warning']))
    return _metadata(c, who, bid, identifier)


def _metadata(c, who, bid, identifier):
    row = c.execute(f'SELECT {QUOTABLE_FIELDS},warning FROM knowledge_files LEFT JOIN knowledge_warnings USING(owner,bid,id) WHERE owner=? AND bid=? AND id=?',
                    (who, bid, identifier)).fetchone()
    if row is None:
        raise HTTPException(404, '资料不存在或不在当前记忆库')
    return _summary(row)


def edit_file(c, who, bid, identifier, title, kind, text, stamp, version=None, *, confirmed=False):
    current = _metadata(c, who, bid, identifier)
    if version is not None and version != current['version']:
        raise HTTPException(409, '资料已更新，请重新打开后再修改')
    text = text.strip()
    if current['status'] == 'partial' and (not confirmed or not text):
        raise HTTPException(422, '请对照原件核对并补全可读内容后确认')
    if len(text) > MAX_TEXT_CHARS or '\x00' in text:
        raise HTTPException(422, '资料正文最多 60,000 字')
    c.execute('''UPDATE knowledge_files SET title=?,kind=?,text=?,status=?,updated=?,version=version+1
        WHERE owner=? AND bid=? AND id=?''',
        (_file_title(title, current['filename']), _file_kind(kind), text, 'ready' if text else 'needs_text',
         stamp, who, bid, identifier))
    c.execute('DELETE FROM knowledge_warnings WHERE owner=? AND bid=? AND id=?', (who, bid, identifier))
    return _metadata(c, who, bid, identifier)


def delete_file(c, who, bid, identifier):
    return bool(c.execute('DELETE FROM knowledge_files WHERE owner=? AND bid=? AND id=?',
                          (who, bid, identifier)).rowcount)


def export_library(c, who, bid):
    rows = c.execute('SELECT * FROM knowledge_files LEFT JOIN knowledge_warnings USING(owner,bid,id) WHERE owner=? AND bid=? ORDER BY created,id', (who, bid))
    return {'school': school(c, who, bid), 'files': [
        {**_summary(row), 'text': row['text'], 'base64': base64.b64encode(row['content']).decode('ascii')}
        for row in rows
    ]}


DEADLINE_QUERY = re.compile(r'截止|截至|还(?:有|剩)(?:几|多少)天|什么时候(?:结束|报名|提交|交)|'
                            r'(?:竞赛|比赛|赛事|项目).{0,8}结束')
RESUME_QUERY = re.compile(r'简历|履历|自我介绍|个人陈述|求职|面试介绍')
RECOMMEND_QUERY = re.compile(r'(?:推荐|适合|机会|能(?:参加|报名)).{0,20}(?:比赛|竞赛|项目)|(?:比赛|竞赛|项目).{0,20}(?:推荐|适合|机会|能参加)')
SCHOOL_QUESTION = re.compile(
    r'(?:(?:你(?:还)?(?:记得|知道))?我(?:现在)?(?:是(?:哪(?:所|个)?|什么)(?:学校|大学|学院)(?:的)?|'
    r'(?:在|就读于|来自)(?:哪(?:所|个)?|什么)(?:学校|大学|学院)(?:(?:读书|上学|就读|读))?|'
    r'(?:在)?(?:哪儿|哪里|哪)(?:读书|上学|上大学))|我(?:的)?学校(?:是(?:哪(?:所|个)?|什么)(?:学校|大学|学院)?|叫什么))'
    r'(?:的?吗|呢|呀|啊)?[。？?！!]*'
)
SCHOOL_AFFILIATION = re.compile(
    r'(?:我(?:现在|目前)?(?:就读于|毕业于|读的是)|我的学校是|本人就读于).{1,45}(?:大学|学院|学校|中学|职校|高专)|'
    r'我(?:现在|目前)?(?:是.{1,45}(?:大学|学院|学校|中学|职校|高专)(?:的(?:学生)?|学生)|'
    r'在.{1,45}(?:大学|学院|学校|中学|职校|高专)(?:读书|上学|就读))'
)
PERSONAL_REFERENCE = re.compile(
    r'(?:我(?:(?:的|有哪些|有什么).{0,4}(?:学校|资料|证书|奖项|经历|偏好|条件|情况|目标)|'
    r'上传|保存过|传过|说过|填过|拿过|得过|获过|刚(?:获得|获奖|拿到))|'
    r'(?:适合|结合|根据|参考)我|个人(?:资料|情况|经历)|参赛偏好|记忆库)'
)
PERSONAL_OPPORTUNITY = re.compile(
    r'我(?:能|可以|符合|适合)|适合我|我.{0,6}(?:条件|资格|证书|经历|偏好)|'
    r'(?:资格|条件).{0,8}我|(?:结合|根据|参考)(?:我的|我上传|个人)'
)
QUERY_FILLER = re.compile(r'我想知道|能不能|帮我|请问|告诉我|看一下|查一下|什么时候|还有(?:几|多少)天|还剩(?:几|多少)天|多少天|什么时间|'
                          r'比赛|竞赛|竞赛通知|通知|有多久|到期|报名|截止|结束|提交|提醒|多久|这个|那个|这次|该项|是哪天|几号|'
                          r'我上传的|知识库|资料库|找一下|我要知道|时间|现在|现在是|哪天|什么时候|最新|官网|文件|资料|呢|吗')
WORD_RE = re.compile(r'[a-z0-9]+|[\u3400-\u9fff]+')
PRIVATE_FILE_TEXT = re.compile(r'学生证号|学号|证书编号|证件编号|证件号码?|电子邮箱|电子邮件|联系电话|身份证|手机号|'
                               r'[\w.+-]+@[\w.-]+\.[a-z]{2,}', re.IGNORECASE)


def _words(text):
    words = set()
    for group in WORD_RE.findall(unicodedata.normalize('NFKC', text).lower()):
        if group.isascii():
            if len(group) > 1:
                words.add(group)
        else:
            words.update(group[index:index + width] for width in (2, 3) for index in range(len(group) - width + 1))
    return words


def _kind_for(query):
    if DEADLINE_QUERY.search(query) or RECOMMEND_QUERY.search(query):
        return 'notice'
    if RESUME_QUERY.search(query):
        return 'award'
    return None


def asks_own_school(text):
    return bool(SCHOOL_QUESTION.fullmatch(text.strip()))


def personal_opportunity(text):
    return bool(re.search(r'比赛|竞赛|赛事|项目|参赛|报名|赛项', text)
                and (PERSONAL_OPPORTUNITY.search(text) or PERSONAL_REFERENCE.search(text)))


def personal_question(text):
    return bool(asks_own_school(text) or personal_opportunity(text) or RESUME_QUERY.search(text)
                or PERSONAL_REFERENCE.search(text))


def uses_school_context(text):
    return bool(asks_own_school(text) or personal_opportunity(text) or RESUME_QUERY.search(text)
                or re.search(r'学校|院校|就读|教育背景', text))


def evidence(c, who, bid, query, permitted, *, include_awards=False):
    if bid is None:
        return []
    target = _kind_for(query)
    terms = _words(QUERY_FILLER.sub(' ', query))
    rows = c.execute('''SELECT id,title,filename,kind,text,version FROM knowledge_files
        WHERE owner=? AND bid=? AND status='ready' ORDER BY updated DESC,id''', (who, bid)).fetchall()
    deadline = bool(DEADLINE_QUERY.search(query))
    sole_notice = not terms and deadline and sum(row['kind'] == 'notice' for row in rows) == 1
    matches = []
    for row in rows:
        personal_award = include_awards and row['kind'] == 'award'
        if target is not None and row['kind'] not in (target, 'other') and not personal_award:
            continue
        identity = (row['title'], row['filename'])
        if any(PRIVATE_FILE_TEXT.search(item) or not permitted(item) for item in identity):
            continue
        title_score = len(terms & _words(' '.join(identity))) * 4
        lines = []
        for line in (value.strip() for value in row['text'].splitlines() if value.strip()):
            # Preserve grouping while omitting private details on adjacent source lines.
            lines.append('…' if PRIVATE_FILE_TEXT.search(line) or not permitted(line) else line)
        passages = []
        for start in range(len(lines)):
            passage = '\n'.join(lines[start:start + 3])[:620]
            if not passage.replace('…', '').strip() or not permitted(passage):
                continue
            lexical = len(terms & _words(passage))
            boost = 3 * bool(DEADLINE_QUERY.search(passage)) if target == 'notice' else 0
            if (target == 'award' or row['kind'] == 'award') and re.search(r'获奖|一等奖|二等奖|三等奖|优秀奖', passage):
                boost += 3
            passages.append((lexical * 2 + boost, lexical, start, passage))
        if not passages:
            continue
        best = max(item[1] for item in passages)
        broad = target == 'award' or sole_notice or bool(RECOMMEND_QUERY.search(query) and not deadline)
        if not (title_score or best or (broad and row['kind'] == target) or personal_award):
            continue
        # A short certificate is one unit. A stride of two with three-line
        # windows previously dropped the award between event and date.
        short = '\n'.join(lines)
        if len(lines) <= 9 and len(short) <= 620 and permitted(short):
            quote = short
        else:
            chosen = []
            for _, _, start, passage in sorted(passages, key=lambda item: (-item[0], item[2])):
                if len(chosen) >= 3:
                    break
                if any(abs(start - other) < 3 for other, _ in chosen):
                    continue
                chosen.append((start, passage))
            quote = '\n…\n'.join(passage for _, passage in sorted(chosen))[:1700]
        if not permitted(quote):
            continue
        source = {key: row[key] for key in ('id', 'title', 'kind', 'filename', 'version')}
        matches.append((title_score + 2 * best + 2 * (row['kind'] == target), {**source, 'quote': quote}))
    ordered = [source for _, source in sorted(matches, key=lambda item: -item[0])]
    if include_awards:
        # Keep both kinds of evidence when eligibility depends on the applicant and the notice.
        awards = [source for source in ordered if source['kind'] == 'award']
        notices = [source for source in ordered if source['kind'] != 'award']
        selected = {source['id'] for source in [*awards[:2], *notices[:3]]}
        ordered = [source for source in ordered if source['id'] in selected] + [
            source for source in ordered if source['id'] not in selected
        ]
    return ordered[:5]


DATE_TEXT = re.compile(r'(20\d{2})\s*(?:年|[-/.])\s*(\d{1,2})\s*(?:月|[-/.])\s*(\d{1,2})(?:\s*[日号])?'
                       r'(?:[ T]*(早上|上午|中午|下午|晚上)?\s*(\d{1,2})\s*[:：时点]\s*(\d{1,2})?(?:\s*分)?)?'
                       r'(?![\d])')
EVENT_STAGE = {
    '报名': re.compile(r'报名|申报|注册'), '作品提交': re.compile(r'提交|上传|交付|交件|交稿'),
    '比赛': re.compile(r'比赛|竞赛|赛程|答辩'),
}
END_MARKER = re.compile(r'截止|截至|结束|为止')
EDITION = re.compile(r'(?<!\d)20\d{2}(?!\d)|第[0-9一二三四五六七八九十百]+届')
TOPIC_FRAMING = re.compile(r'关于(?:举办|开展|公布|组织|参加|启动)?|报名时间|作品材料|作品|材料|申报|赛事|大赛|'
                           r'组织|开展|举办|发布|公告|延期|官方|安排|多少|几天|何时|参赛|还剩|还有|倒计时|截止到|'
                           r'哪一天|哪一日|更新版|更新|参加|请问|活动名称')


def _topic_key(value):
    value = DATE_TEXT.sub(' ', unicodedata.normalize('NFKC', value).lower())
    value = EDITION.sub(' ', value)
    value = TOPIC_FRAMING.sub(' ', QUERY_FILLER.sub(' ', value))
    return ''.join(word for word in WORD_RE.findall(value) if len(word) >= 2)


def _deadline_sources(query, evidence):
    notices = [item for item in evidence if item['kind'] == 'notice']
    topic = _topic_key(query)
    if not topic:
        return notices if len(notices) == 1 else []

    editions = set(EDITION.findall(query))
    candidates = []
    for source in notices:
        title, filename = source['title'], PurePath(source['filename']).stem
        first_line = source['quote'].partition('\n')[0]
        described_editions = set(EDITION.findall(title + ' ' + filename + ' ' + first_line))
        if editions - described_editions:
            continue
        title_key = _topic_key(title) or _topic_key(filename)
        if topic in title_key:
            candidates.append((title_key, source))
        elif not title_key or title_key in ('扫描件', '附件', '竞赛资料', '原文'):
            first_topic = _topic_key(first_line)
            if topic in first_topic:
                candidates.append((first_topic, source))

    direct = [source for source_topic, source in candidates if source_topic == topic]
    if direct:
        return direct
    if len({source_topic for source_topic, _ in candidates}) == 1:
        return [source for _, source in candidates]
    return []


def _requested_stages(query):
    stages = set()
    if re.search(r'报名|申报|注册', query):
        stages.add('报名')
    if re.search(r'提交|交稿|交件|交作品|材料截止|作品截止', query):
        stages.add('作品提交')
    if re.search(r'(?:比赛|竞赛|赛事|答辩)(?:本身|整体|什么时候|何时|哪天)?结束|赛程截止', query):
        stages.add('比赛')
    return stages


def _deadline_entries(quote):
    # Also recognize dates from earlier OCR imports without rewriting stored quotations.
    quote = normalize_ocr(quote)
    lines = [line.strip() for line in quote.splitlines() if line.strip()]
    for index, line in enumerate(lines):
        for clause in re.split(r'[；;。]|[，,](?=\s*(?:报名|作品|材料|提交|比赛|竞赛|赛程|答辩))', line):
            found = list(DATE_TEXT.finditer(clause))
            if not found:
                continue
            preceding = lines[index - 1] if index else ''
            previous_label = END_MARKER.search(preceding) and not DATE_TEXT.search(preceding)
            explicit_stage = any(pattern.search(clause) for pattern in EVENT_STAGE.values())
            context = preceding + ' ' + clause if previous_label and not explicit_stage else clause
            is_range = len(found) > 1 and re.search(r'至|到|[~～—–]', clause[found[-2].end():found[-1].start()])
            if not (END_MARKER.search(context) or (is_range and explicit_stage)):
                continue
            if re.search(r'暂定|待定|另行通知|预计', context):
                continue
            selected = found[-1]
            if len(found) > 1 and not is_range:
                continue
            label = next((name for name, pattern in EVENT_STAGE.items() if pattern.search(context)), '截止')
            year, month, day, period, hour, minute = selected.groups()
            try:
                calendar_day = date(int(year), int(month), int(day))
            except ValueError:
                continue
            time = ''
            if hour is not None:
                hours, minutes = int(hour), int(minute or 0)
                if period in ('中午', '下午', '晚上') and 1 <= hours < 12:
                    hours += 12
                if hours > 24 or minutes > 59 or (hours == 24 and minutes != 0):
                    continue
                time = f' {hours:02d}:{minutes:02d}'
            yield label, calendar_day, time


def registration_closed(excerpt, now):
    deadlines = {(day, time) for stage, day, time in _deadline_entries(excerpt) if stage == '报名'}
    if len(deadlines) != 1:
        return False
    day, time = deadlines.pop()
    return day < now.date() or (day == now.date() and bool(time) and time.strip() < now.strftime('%H:%M'))


def deadline_answer(query, evidence, today):
    """Return verified day counts when an uploaded notice has explicit dated deadlines."""
    if not DEADLINE_QUERY.search(query):
        return None
    answer, sources = [], []
    stages = _requested_stages(query)
    for source in _deadline_sources(query, evidence):
        entries = dict.fromkeys(entry for entry in _deadline_entries(source['quote']) if not stages or entry[0] in stages)
        if not entries:
            continue
        sources.append(source)
        for stage, value, time in entries:
            days = (value - today).days
            remaining = f'还有 {days} 天' if days > 0 else ('截止日期是今天' if days == 0 else f'截止日期已过 {-days} 天')
            label = '截止日期' if stage == '截止' else f'{stage}截止'
            answer.append(f'- 《{source["title"]}》{label}：{value:%Y年%m月%d日}{time}，{remaining}。')
    if not answer:
        return None
    text = '\n'.join([f'按 {today:%Y年%m月%d日} 计算，资料里写明的日期如下。', *answer])
    return {'text': text, 'knowledgeSources': sources}
