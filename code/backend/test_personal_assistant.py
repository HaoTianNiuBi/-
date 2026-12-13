import main
import pytest
from test_knowledge_workspace import upload
from test_memory import action, client, rows, send


LIFE_SCHOOL = {'name': '青原大学', 'url': 'https://www.qingyuan.edu.cn'}
STUDY_SCHOOL = {'name': '远岭学院', 'url': 'https://www.yuanling.edu.cn'}


def set_school(client, school, bid='life'):
    client.put(f'/api/knowledge/{bid}/school', json=school).raise_for_status()


def exported_messages(client, bid='life'):
    response = client.get('/api/data/export', params={'library_id': bid})
    response.raise_for_status()
    return {message['id']: message for message in response.json()['messages']}


def test_school_identity_uses_only_the_selected_library(client, monkeypatch):
    def unexpected(*args, **kwargs):
        raise AssertionError('School identity can be answered without network access')

    monkeypatch.setattr(main.web_search, 'search', unexpected)
    monkeypatch.setattr(main.deepseek, 'generate', unexpected)
    monkeypatch.setattr(main, 'judge_memories', unexpected)
    set_school(client, LIFE_SCHOOL)
    set_school(client, STUDY_SCHOOL, 'study')

    question = '我是什么学校的'
    for bid, school, other in [('life', LIFE_SCHOOL, STUDY_SCHOOL), ('study', STUDY_SCHOOL, LIFE_SCHOOL)]:
        response, payload = send(client, question, bid)
        response.raise_for_status()
        result = response.json()
        assert result['schoolSource'] == school
        assert school['name'] in result['text'] and other['name'] not in result['text']
        assert not result['created'] and not result.get('webSources')
        assert exported_messages(client, bid)[payload['id']]['reply']['schoolSource'] == school

    response, _ = send(client, question, None)
    response.raise_for_status()
    assert not response.json().get('schoolSource')
    assert all(school['name'] not in response.json()['text'] for school in (LIFE_SCHOOL, STUDY_SCHOOL))


def test_school_identity_can_use_and_update_a_chat_memory(client, monkeypatch):
    remembered, _ = send(client, '我在青原大学读书。')
    remembered.raise_for_status()
    memory_id, = remembered.json()['created']

    def unexpected(*args, **kwargs):
        raise AssertionError('Look up the saved school without a model call or web search')

    monkeypatch.setattr(main.deepseek, 'generate', unexpected)
    monkeypatch.setattr(main.web_search, 'search', unexpected)
    answer, payload = send(client, '我在哪所学校就读？', webSearch=True)
    answer.raise_for_status()
    assert answer.json()['citations'] == [memory_id]
    assert '青原大学' in answer.json()['text']
    assert not answer.json().get('schoolSource')

    client.patch(f'/api/memories/{memory_id}', json={
        'action': 'edit', 'version': 1, 'content': '我在远岭学院读书。'
    }).raise_for_status()
    assert client.post('/api/turn', json=payload).status_code == 410
    updated, _ = send(client, '我在哪所学校就读？')
    updated.raise_for_status()
    assert '远岭学院' in updated.json()['text']
    assert '青原大学' not in updated.json()['text']


@pytest.mark.parametrize('changed_source', ['school', 'memory'])
def test_personal_campus_search_composes_scoped_sources_without_sending_them_to_search(
        client, monkeypatch, changed_source):
    set_school(client, LIFE_SCHOOL)
    set_school(client, STUDY_SCHOOL, 'study')
    award = upload(client, '云桥杯获奖证书', '云桥杯编程竞赛一等奖。\n证书编号：AWARD-8899', kind='award')
    upload(client, '远岭编程竞赛证书', '远岭学院编程竞赛二等奖。', kind='award', bid='study')
    life_memory, _ = send(client, '我只看线上比赛。')
    study_memory, _ = send(client, '我只看线下比赛。', 'study')
    life_memory.raise_for_status()
    study_memory.raise_for_status()
    life_id, = life_memory.json()['created']
    assert study_memory.json()['created']

    queries = []
    campus_result = {'number': 1, 'title': '校内线上编程赛',
                     'url': 'https://jwc.qingyuan.edu.cn/competition', 'content': '校内线上编程赛开始报名。'}
    campus_citation = {key: campus_result[key] for key in ('number', 'title', 'url')}

    def search(query):
        queries.append(query)
        return [campus_result]

    def generate(text, mode, memories, history, **kwargs):
        assert {memory['id'] for memory in memories} == {life_id}
        assert kwargs['school'] == LIFE_SCHOOL
        files = kwargs['knowledge_files']
        assert {item['id'] for item in files} == {award['id']}
        assert 'AWARD-8899' not in files[0]['quote']
        assert kwargs['web_results'] == [campus_result]
        return {'text': '可对照证书、个人偏好和学校公告。', 'behavior': mode, 'provider': 'test-double',
                'citations': [life_id], 'knowledgeSources': files, 'schoolSource': kwargs['school'],
                'webSources': [campus_citation], 'webSourcesCited': True}

    monkeypatch.setattr(main.web_search, 'search', search)
    monkeypatch.setattr(main.deepseek, 'generate', generate)
    response, payload = send(client, '结合我上传的证书和参赛偏好，帮我查一下学校最近有哪些比赛适合我', webSearch=True)
    response.raise_for_status()
    result = response.json()
    assert result['extraction'] == 'search_only' and not result['created']
    assert result['citations'] == [life_id]
    assert result['knowledgeSources'][0]['id'] == award['id']
    assert result['schoolSource'] == LIFE_SCHOOL
    assert result['webSources'][0]['url'] == campus_result['url']
    exported = exported_messages(client)[payload['id']]['reply']
    for key in ('citations', 'knowledgeSources', 'schoolSource', 'webSources'):
        assert exported[key] == result[key]

    assert queries
    for query in queries:
        assert 'site:qingyuan.edu.cn' in query
        assert all(private not in query for private in ('证书', '参赛偏好', '云桥杯', '我只看线上', 'AWARD-8899', '远岭学院'))

    if changed_source == 'school':
        set_school(client, {'name': '', 'url': ''})
    else:
        memory = next(row for row in rows(client) if row['id'] == life_id)
        action(client, memory, 'edit', '我现在优先参加线下比赛。').raise_for_status()
    assert payload['id'] in client.get('/api/data/state').json()['replies']
    assert client.post('/api/turn', json=payload).status_code == 410
    assert 'reply' not in exported_messages(client)[payload['id']]


def test_rejected_venue_preference_does_not_filter_and_expired_registration_stays_closed(client, monkeypatch):
    set_school(client, LIFE_SCHOOL)
    response, original = send(client, '我只看线上比赛。我喜欢喝茶。')
    response.raise_for_status()
    recorded = {memory['content'].rstrip('。'): memory for memory in rows(client)}
    assert set(recorded) == {'我只看线上比赛', '我喜欢喝茶'}
    venue, tea = recorded['我只看线上比赛'], recorded['我喜欢喝茶']
    assert {memory['source'] for memory in (venue, tea)} == {original['id']}

    onsite = 'https://jwc.qingyuan.edu.cn/onsite'
    online = 'https://jwc.qingyuan.edu.cn/online'
    expired = 'https://jwc.qingyuan.edu.cn/closed'
    campus = [
        {'url': onsite, 'title': '现场编程赛', 'content': '比赛形式：现场开展。报名截止：2099年1月19日。'},
        {'url': online, 'title': '网络编程赛', 'content': '比赛形式：线上开展。报名截止：2099年1月20日。'},
        {'url': expired, 'title': '往届网络编程赛', 'content': '比赛形式：线上开展。报名截止：2001年1月19日17:00。'},
    ]
    candidates = []

    def generate(text, mode, memories, history, **kwargs):
        candidates.append({item['url'] for item in kwargs['web_results']})
        return {'text': '请核对这些竞赛的公告。', 'behavior': mode, 'provider': 'test-double', 'citations': []}

    monkeypatch.setattr(main.web_search, 'search', lambda query: campus)
    monkeypatch.setattr(main.deepseek, 'generate', generate)
    question = '帮我查一下学校最近有哪些编程比赛适合我'
    response, _ = send(client, question, webSearch=True)
    response.raise_for_status()
    impact, = response.json()['memoryImpact']
    assert impact['id'] == venue['id'] and impact['webSource']['url'] == onsite
    assert candidates[-1] == {online}

    action(client, venue, 'reject').raise_for_status()
    assert next(memory for memory in rows(client) if memory['id'] == tea['id'])['status'] == 'active'
    response, _ = send(client, question, webSearch=True)
    response.raise_for_status()
    assert not response.json().get('memoryImpact')
    assert candidates[-1] == {onsite, online}


def test_personal_intro_honors_no_web_request_and_renders_school_citation(client, monkeypatch):
    set_school(client, LIFE_SCHOOL)
    award = upload(client, '云桥杯获奖证书', '获得云桥杯编程竞赛一等奖。', kind='award')
    question = '不用联网，结合我上传的证书和学校信息，帮我写一段自我介绍。'

    def unexpected(query):
        raise AssertionError(f'External search received an offline request: {query}')

    def completion(messages, *, structured):
        assert not structured
        assert messages[-1]['content'] == question
        school_data, = (item['content'] for item in messages if item['content'].startswith('学校设置（JSON 数据）：'))
        assert LIFE_SCHOOL['name'] in school_data and LIFE_SCHOOL['url'] not in school_data
        return f"我在青原大学学习[学校]，曾获云桥杯编程竞赛一等奖[资料:{award['id']}]。", 'test-model'

    monkeypatch.setattr(main.web_search, 'search', unexpected)
    monkeypatch.setattr(main.deepseek, 'completion', completion)
    response, _ = send(client, question, webSearch=True)
    response.raise_for_status()
    result = response.json()
    assert result['text'] == '我在青原大学学习，曾获云桥杯编程竞赛一等奖。'
    assert result['schoolSource'] == LIFE_SCHOOL
    assert result['knowledgeSources'][0]['id'] == award['id']
    assert not result.get('webSources')


def test_public_web_keeps_existing_conversation_context_out(client, monkeypatch):
    set_school(client, LIFE_SCHOOL)
    _, personal_turn = send(client, '我只看线上比赛。')
    upload(client, '青原校内编程赛通知', '校内线上编程赛报名说明。')
    query = '查一下国家图书馆的开放时间'
    public_result = {'number': 1, 'title': '开放时间', 'url': 'https://www.nlc.cn/info', 'content': '开放时间说明。'}

    def search(text):
        assert text == query
        return [public_result]

    def generate(text, mode, memories, history, **kwargs):
        assert not memories and not history
        assert not kwargs.get('knowledge_files') and not kwargs.get('school')
        assert kwargs['web_results'] == [public_result]
        return {'text': '公开资料。', 'behavior': mode, 'provider': 'test-double', 'citations': []}

    monkeypatch.setattr(main.web_search, 'search', search)
    monkeypatch.setattr(main.deepseek, 'generate', generate)
    response, _ = send(client, query, conversation=personal_turn['conversation'], webSearch=True)
    response.raise_for_status()
    assert response.json()['extraction'] == 'search_only'
    assert not response.json().get('schoolSource')


def test_public_question_honors_no_web_request_with_web_toggle_enabled(client, monkeypatch):
    set_school(client, LIFE_SCHOOL)

    def unexpected(query):
        raise AssertionError(f'External search received an offline request: {query}')

    monkeypatch.setattr(main.web_search, 'search', unexpected)
    response, _ = send(client, '不用联网，介绍一下校内竞赛通常需要哪些报名材料。', webSearch=True)
    response.raise_for_status()
    assert not response.json().get('webSources')


def test_school_change_invalidates_only_dependent_replies(client):
    set_school(client, LIFE_SCHOOL)
    set_school(client, STUDY_SCHOOL, 'study')
    direct, scoped = send(client, '我是什么学校的')
    other, independent = send(client, '我是什么学校的', 'study')
    ordinary, unrelated = send(client, '我喜欢喝绿茶。')
    for response in (direct, other, ordinary):
        response.raise_for_status()

    set_school(client, LIFE_SCHOOL)
    assert client.post('/api/turn', json=scoped).status_code == 200

    replacement = {'name': '澄江学院', 'url': 'https://chengjiang.edu.cn'}
    set_school(client, replacement)
    cleared = client.get('/api/data/state').json()['replies']
    assert scoped['id'] in cleared
    assert independent['id'] not in cleared and unrelated['id'] not in cleared
    assert client.post('/api/turn', json=scoped).status_code == 410
    assert client.post('/api/turn', json=independent).json()['schoolSource'] == STUDY_SCHOOL
    assert client.post('/api/turn', json=unrelated).status_code == 200
    assert 'reply' not in exported_messages(client)[scoped['id']]
    assert send(client, '我是什么学校的')[0].json()['schoolSource'] == replacement
