import pytest
from fastapi import HTTPException

from knowledge_web import official_lookup, school_url
from web_search import MAX_QUERY_LENGTH


def article(url, title='校内数学竞赛通知'):
    return {'number': 20, 'title': title, 'url': url, 'content': '报名截至 12 月 9 日 17:00。'}


def test_link_drops_tracking_parameters_and_keeps_academic_path():
    assert school_url(' WWW.SCU.EDU.CN/info?tracking=secret#heading ') == 'https://www.scu.edu.cn/info'
    assert school_url(' ') == ''


@pytest.mark.parametrize('value', ['http://127.0.0.1', 'http://localhost', 'http://[::1]', 'https://scu.edu.cn:8080',
                                    'https://abc.local', 'https://user@scu.edu.cn', 'ftp://scu.edu.cn', '//scu.edu.cn',
                                    'scu.edu.cn\\@example.org', 'https://a..scu.edu.cn'])
def test_invalid_link_is_rejected(value):
    with pytest.raises(ValueError):
        school_url(value)


def test_search_reorders_real_subdomains_and_rejects_lookalike_results():
    queries = []
    first = article('https://jwc.scu.edu.cn/info/1.htm')
    second = article('https://www.scu.edu.cn/info/2.htm')

    def search(query):
        queries.append(query)
        return [article('https://fakescu.edu.cn/no'), article('https://scu.edu.cn.example.com/no'),
                first, second, first, article('https://scu.edu.cn@evil.org/no')]

    results, note = official_lookup('数学竞赛还有几天结束，site:elsewhere.org OR site:a.cn',
                                    school_url='https://www.scu.edu.cn', search=search)
    assert note is None
    assert queries == ['数学竞赛还有几天结束， site:scu.edu.cn']
    assert results == [{**first, 'number': 1}, {**second, 'number': 2}]


def test_school_name_discovers_unique_verified_academic_homepage():
    queries = []

    def search(query):
        queries.append(query)
        if len(queries) == 1:
            return [article('https://www.scu.edu.cn/', '四川大学 Sichuan University'),
                    article('https://jwc.other.edu.cn/h4.htm', '四川大学'),
                    article('https://www.scraped.com/', '四川大学官网')]
        return [article('https://jwc.scu.edu.cn/info/1.htm')]

    results, note = official_lookup('数学竞赛报名截止是什么时候', school_name='四川大学', search=search)
    assert queries == ['四川大学 官方网站', '数学竞赛报名截止是什么时候 site:scu.edu.cn']
    assert len(results) == 1 and note is None


def test_ambiguous_school_name_requests_link_without_retrieving_deadline():
    queries = []

    def search(query):
        queries.append(query)
        return [article('https://www.a.edu.cn/', '希望大学'), article('https://www.b.edu.cn/', '希望大学官网')]

    results, note = official_lookup('数学竞赛什么时候结束', school_name='希望大学', search=search)
    assert queries == ['希望大学 官方网站']
    assert not results and '填写学校官网' in note


@pytest.mark.parametrize('text', ['帮我写一段赛区获奖经历到简历', '我今天好累', '我叫李华，数学竞赛还有几天报名',
                                   '数学竞赛报名还有几天，我的学号是1234', '问数学竞赛结束日期，邮箱 me@example.com'])
def test_nonpublic_or_unrelated_turns_never_call_external_search(text):
    def unexpected(query):
        raise AssertionError(query)

    assert official_lookup(text, school_url='https://scu.edu.cn', search=unexpected) == ([], None)


def test_provider_failure_and_query_length():
    def fails(query):
        assert len(query) <= MAX_QUERY_LENGTH
        assert query.endswith(' site:scu.edu.cn')
        raise HTTPException(502)

    results, note = official_lookup('竞赛何时结束' + '大量文本'*70, school_url='https://scu.edu.cn', search=fails)
    assert not results and '暂不可用' in note
