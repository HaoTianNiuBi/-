"""Deterministic coverage tests. Real OCR is exercised separately on the release samples."""

import base64
from io import BytesIO
from datetime import date

from PIL import Image, ImageDraw
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

import knowledge
import pdf_extract
from test_memory import client


def sample(*kinds):
    writer = PdfWriter()
    for n, kind in enumerate(kinds):
        page = writer.add_blank_page(240, 200)
        if kind in ('text', 'mixed'):
            font = DictionaryObject({NameObject('/Type'): NameObject('/Font'),
                                     NameObject('/Subtype'): NameObject('/Type1'),
                                     NameObject('/BaseFont'): NameObject('/Helvetica')})
            page[NameObject('/Resources')] = DictionaryObject({
                NameObject('/Font'): DictionaryObject({NameObject('/F1'): font})})
            stream = DecodedStreamObject()
            stream.set_data(f'BT /F1 12 Tf 10 170 Td (Title {n+1}) Tj ET'.encode())
            page[NameObject('/Contents')] = writer._add_object(stream)
        if kind in ('image', 'mixed'):
            img = Image.new('RGB', (205, 120), 'white')
            ImageDraw.Draw(img).text((10, 10), f'Scan {n+1}', fill='black')
            buf = BytesIO()
            img.save(buf, 'PDF')
            page.merge_page(PdfReader(buf).pages[0])
    buf = BytesIO()
    writer.write(buf)
    return buf.getvalue()


def test_scans_and_mixed_pages_preserve_order(monkeypatch):
    scans = iter(['第一张', '第二张', '同页奖项', '第四张', '第五张'])
    monkeypatch.setattr(knowledge, '_image', lambda *_: next(scans))
    result = knowledge.parse_file('合集.pdf', sample('image', 'image', 'mixed', 'image', 'image'))
    assert result['status'] == 'ready'
    text = result['text']
    assert '【第 5 页】' in text
    values = [text.index(t) for t in ('第一张', '第二张', 'Title 3', '同页奖项', '第四张', '第五张')]
    assert values == sorted(values)


def test_short_evidence_no_gap_and_no_sensitive_lines():
    import sqlite3
    with sqlite3.connect(':memory:') as db:
        db.row_factory = sqlite3.Row
        db.executescript(knowledge.SCHEMA)
        content = '创新实践成果登记表\n活动地点：实验楼\n星河杯编程竞赛\n校级一等奖\n2026年12月12日\n学号：ABC123'.encode()
        knowledge.save_file(db, 'user', 'life', 'doc', '奖状.txt', '同页图文证书', 'award', content,
                            knowledge.parse_file('奖状.txt', content), 1)
        source, = knowledge.evidence(db, 'user', 'life', '同页图文证书是什么奖？', lambda _: True)
        assert '实验楼' in source['quote'] and '校级一等奖' in source['quote']
        assert 'ABC123' not in source['quote']


def test_legacy_ocr_dates_keep_source_verbatim():
    raw = '报名截止 ： 2 0 2 7 年 4 月 2 2 日 1 6 ： 0 0 。'
    source = {'kind': 'notice', 'title': '石竹杯', 'filename': '石竹杯.png', 'quote': raw}
    answer = knowledge.deadline_answer('石竹杯还有几天截止？', [source], date(2026, 12, 12))
    assert '2027年04月22日 16:00' in answer['text']
    assert answer['knowledgeSources'][0]['quote'] == raw


def test_page_limit_and_long_text_are_explicit(monkeypatch):
    monkeypatch.setattr(pdf_extract, 'MAX_PAGES', 2)
    result = knowledge.parse_file('长文.pdf', sample('text', 'text', 'text'))
    assert result['status'] == 'partial' and '共 3 页' in result['warning']
    assert 'Title 2' in result['text'] and 'Title 3' not in result['text']
    result = knowledge.parse_file('资料.txt', b'a' * 60001)
    assert result['status'] == 'partial' and len(result['text']) == 60000


def test_unread_image_blocks_quote_until_verified(client, monkeypatch):
    monkeypatch.setattr(knowledge, '_image', lambda *_: '')
    data = sample('text', 'image')
    path = '/api/knowledge/life/files'
    result = client.post(path, json={'filename': '图文混合.pdf', 'kind': 'notice',
                                     'content': base64.b64encode(data).decode()})
    assert result.status_code == 201
    item = result.json()
    url = path + '/' + item['id']
    assert item['status'] == 'partial' and '第 2 页' in item['warning']
    assert client.get(url).json()['warning'] == item['warning']
    assert client.get('/api/knowledge/life').json()['files'][0]['warning'] == item['warning']
    monkeypatch.setattr(knowledge, '_image', lambda *_: '报名截止：2027年4月22日')
    preview = client.post(url + '/extract?version=1').json()
    assert preview['status'] == 'ready' and '报名截止' in preview['text']
    assert '报名截止' not in client.get(url).json()['text']
    assert client.post(url.replace('/life/', '/study/') + '/extract?version=1').status_code == 404
    edit = dict(title='图文混合', kind='notice', text=preview['text'], version=1)
    assert client.put(url, json=edit).status_code == 422
    updated = client.put(url, json={**edit, 'confirmed': True}).json()
    assert updated['status'] == 'ready' and updated['version'] == 2 and 'warning' not in updated
    assert client.post(url + '/extract?version=1').status_code == 409
    assert client.get(url + '/download').content == data
