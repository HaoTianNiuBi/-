import sqlite3
from datetime import date
from io import BytesIO
from zipfile import ZipFile

import pytest
from fastapi import HTTPException
from pypdf import PdfWriter

import knowledge


@pytest.fixture
def db():
    with sqlite3.connect(':memory:') as connection:
        connection.row_factory = sqlite3.Row
        connection.executescript(knowledge.SCHEMA)
        yield connection


def upload(db, identifier, title, kind, text, owner='owner', library='study'):
    filename = f'{title}.txt'
    content = text.encode()
    parsed = knowledge.parse_file(filename, content)
    return knowledge.save_file(db, owner, library, identifier, filename, title, kind, content, parsed, 100)


def test_file_crud_and_school_are_scoped_and_versioned(db):
    source = upload(db, 'one', '工程赛通知', 'notice', '2026年工程赛报名通知。')
    assert source['version'] == 1
    assert source['created'] == source['updated'] == 100
    assert 'content' not in source and 'text' not in source
    knowledge.save_school(db, 'owner', 'study', '示例大学', ' www.example.edu.cn/xxgk#title ')
    assert knowledge.school(db, 'owner', 'study') == {'name': '示例大学', 'url': 'https://www.example.edu.cn/xxgk'}
    assert knowledge.school(db, 'owner', 'life') == {'name': '', 'url': ''}
    assert not knowledge.list_files(db, 'owner', 'life')
    assert not knowledge.list_files(db, 'other', 'study')
    assert not knowledge.delete_file(db, 'other', 'study', 'one')
    with pytest.raises(HTTPException) as missing:
        knowledge.get_file(db, 'owner', 'life', 'one')
    assert missing.value.status_code == 404

    edited = knowledge.edit_file(db, 'owner', 'study', 'one', '修订标题', 'other', '复核过的正文', 200, version=1)
    assert edited['version'] == 2 and edited['updated'] == 200
    with pytest.raises(HTTPException) as stale:
        knowledge.edit_file(db, 'owner', 'study', 'one', '非最新修改', 'other', '不应用', 210, version=1)
    assert stale.value.status_code == 409
    detail = knowledge.get_file(db, 'owner', 'study', 'one')
    assert detail['text'] == '复核过的正文' and detail['content'] == '2026年工程赛报名通知。'.encode()
    assert knowledge.export_library(db, 'owner', 'study')['files'][0]['base64']
    assert knowledge.delete_file(db, 'owner', 'study', 'one')
    assert not knowledge.export_library(db, 'owner', 'study')['files']


@pytest.mark.parametrize('url', ('ftp://www.example.edu.cn', 'http://localhost/test', 'https://user@example.edu.cn',
                                 'https://example.edu.cn:42', 'https://127.0.0.1', 'example.edu.cn\\unsafe'))
def test_school_values_reject_nonpublic_or_nongeneric_web_addresses(db, url):
    with pytest.raises(HTTPException) as rejected:
        knowledge.save_school(db, 'owner', 'study', '', url)
    assert rejected.value.status_code == 422


def test_reads_docx_and_falls_back_for_a_pdf_without_text(monkeypatch):
    stream = BytesIO()
    namespace = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'
    with ZipFile(stream, 'w') as docx:
        docx.writestr('word/document.xml', f'<w:document xmlns:w="{namespace}"><w:body>'
                      '<w:p><w:r><w:t>竞赛通知</w:t></w:r></w:p>'
                      '<w:p><w:r><w:t>报名截止</w:t></w:r><w:r><w:t>2026年12月9日</w:t></w:r></w:p>'
                      '</w:body></w:document>')
    assert knowledge.parse_file('通知.docx', stream.getvalue())['text'] == '竞赛通知\n报名截止2026年12月9日'

    writer = PdfWriter()
    writer.add_blank_page(width=500, height=300)
    stream = BytesIO()
    writer.write(stream)
    monkeypatch.setattr(knowledge, '_image', lambda content, extension: '')
    assert knowledge.parse_file('证书.pdf', stream.getvalue()) == {
        'mime': 'application/pdf', 'text': '', 'status': 'needs_text',
    }
    with pytest.raises(HTTPException) as bad_file:
        knowledge.parse_file('冒充PNG.png', b'not an image')
    assert bad_file.value.status_code == 422


def test_deadlines_from_relevant_notice_and_checkable_resume_sources(db):
    upload(db, 'robot', '机器人创意赛通知', 'notice',
           '数学交叉的机器人创意赛\n报名时间：2026年11月15日至2026年12月11日 17:20\n'
           '报名截止：2026 年 12 月 11 日 17:20\n作品提交截止：2026年12月19日 20:00\n获奖名单待定')
    upload(db, 'award', '机器人创意赛获奖证书', 'award',
           '机器人创意赛一等奖\n获奖年份：2026年\n获奖项目：虚构智能物流机器人')
    upload(db, 'english', '外语演讲通知', 'notice', '外语演讲\n报名截止：2026年12月1日')
    upload(db, 'private', '机器人实验室通知', 'notice', '手机号 13800000000\n报名截止：2026年12月30日',
           library='life')

    query = '机器人创意赛还有几天截止？'
    sources = knowledge.evidence(db, 'owner', 'study', query, lambda value: '13800000000' not in value)
    assert [source['id'] for source in sources] == ['robot']
    result = knowledge.deadline_answer(query, sources, date(2026, 12, 7))
    assert '报名截止：2026年12月11日 17:20，还有 4 天' in result['text']
    assert '作品提交截止：2026年12月19日 20:00，还有 12 天' in result['text']
    assert result['knowledgeSources'] == sources
    assert not knowledge.evidence(db, 'owner', 'study', '互联网创新项目还有几天截止？', lambda _: True)
    awards = knowledge.evidence(db, 'owner', 'study', '帮我写一段自我介绍', lambda _: True)
    assert [source['id'] for source in awards] == ['award']
    assert '一等奖' in awards[0]['quote']


def test_evidence_never_passes_a_private_detail_in_excerpt(db):
    upload(db, 'one', '建模竞赛', 'notice',
           '建模竞赛通知\n提交截止2026年12月12日\n手机号13800000000\n'
           '详细活动安排及其他要求\n报名截止2026年12月09日')
    evidence = knowledge.evidence(db, 'owner', 'study', '建模竞赛几号截止', lambda text: '手机号' not in text)
    assert evidence and '手机号' not in evidence[0]['quote']


def test_generic_deadline_question_can_refer_only_to_the_sole_notice(db):
    upload(db, 'only', '模拟竞赛通知', 'notice', '报名截止：2026-12-11 下午5点20分\n比赛日期：2026-12-13')
    query = '这个比赛还剩多少天'
    sources = knowledge.evidence(db, 'owner', 'study', query, lambda _: True)
    result = knowledge.deadline_answer(query, sources, date(2026, 12, 7))
    assert '17:20，还有 4 天' in result['text'] and '还有 6 天' not in result['text']
    upload(db, 'second', '英语声乐通知', 'notice', '报名截止：2026年12月10日')
    assert not knowledge.evidence(db, 'owner', 'study', query, lambda _: True)


def test_deadline_answer_selects_named_event_and_requested_phase(db):
    upload(db, 'cloud', '云桥杯编程竞赛报名通知', 'notice',
           '报名截止：2026-12-10 18:00\n作品提交截止：2026-12-15 18:00')
    upload(db, 'pine', '松桥杯编程竞赛报名通知', 'notice',
           '报名截止：2026-12-13 18:00\n作品提交截止：2026-12-18 18:00')
    today = date(2026, 12, 7)

    def answer(question):
        return knowledge.deadline_answer(question, knowledge.evidence(db, 'owner', 'study', question, lambda _: True), today)

    result = answer('云桥杯编程竞赛报名截止还有几天？')
    assert [item['id'] for item in result['knowledgeSources']] == ['cloud']
    assert '还有 3 天' in result['text'] and '作品提交' not in result['text']
    result = answer('云桥杯编程竞赛作品提交还有几天截止？')
    assert '还有 8 天' in result['text'] and '报名截止' not in result['text']
    assert answer('花桥杯编程竞赛报名还有几天截止？') is None
    assert answer('编程竞赛还有几天截止？') is None
