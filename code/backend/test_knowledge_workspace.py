import base64
import main
from test_memory import client, rows, send


def upload(client, title, text, *, kind='notice', bid='life'):
    response = client.post(f'/api/knowledge/{bid}/files', json={
        'filename': title + '.txt', 'title': title, 'kind': kind,
        'content': base64.b64encode(text.encode()).decode(),
    })
    response.raise_for_status()
    return response.json()


def test_knowledge_deadline_file_scope_and_erasure(client):
    title = '云桥杯编程竞赛'
    notice = title + '\n报名截止：2027年1月19日17:00。\n作品提交截止：2027年1月24日18:00。'
    item = upload(client, title, notice)
    identifier = item['id']
    life = f'/api/knowledge/life/files/{identifier}'
    assert client.get(f'/api/knowledge/study/files/{identifier}').status_code == 404
    assert client.get(life).json()['text'] == notice
    assert client.get(life + '/download').content == notice.encode()
    assert client.get('/api/data/export?library_id=study').json()['knowledge']['files'] == []
    assert client.get('/api/data/export?library_id=life').json()['knowledge']['files'][0]['id'] == identifier

    question = '云桥杯编程竞赛还有几天截止？'
    turn, payload = send(client, question)
    turn.raise_for_status()
    result = turn.json()
    assert result['provider'] == 'local-knowledge'
    assert result['knowledgeSources'][0]['id'] == identifier
    assert '2027年01月19日' in result['text'] and '作品提交截止' in result['text']
    assert not send(client, question, 'study')[0].json().get('knowledgeSources')
    assert '暂时没有可核对的公告' in send(client, '松桥杯竞赛报名还有几天截止？', 'study')[0].json()['text']
    assert not send(client, question, None)[0].json().get('knowledgeSources')

    response = client.put(life, json={'title': title, 'kind': 'notice', 'version': item['version'],
                                      'text': notice.replace('1月19日', '1月20日')})
    response.raise_for_status()
    revision = client.get('/api/data/state').json()
    assert payload['id'] in revision['replies']
    assert client.post('/api/turn', json=payload).status_code == 410
    assert '2027年01月20日' in send(client, question)[0].json()['text']
    assert client.delete(life, params={'version': item['version']}).status_code == 409
    assert client.delete(life, params={'version': response.json()['version']}).is_success
    assert client.get(life).status_code == 404


def test_memory_impact_matches_actual_candidate_filter(client, monkeypatch):
    send(client, '我只看线上比赛。')[0].raise_for_status()
    memory = rows(client)[0]
    onsite = upload(client, '云桥杯现场赛', '云桥杯现场赛。比赛形式：现场开展。报名截止：2027年1月19日。')
    online = upload(client, '云桥杯线上赛', '云桥杯线上赛。比赛形式：线上开展。报名截止：2027年1月20日。')
    called = []

    def generate(text, mode, memories, history, **kwargs):
        sources = kwargs['knowledge_files']
        called.append({item['id'] for item in sources})
        return {'text': '推荐 ' + '、'.join(item['title'] for item in sources), 'behavior': mode,
                'citations': [], 'knowledgeSources': sources, 'provider': 'test-double'}

    monkeypatch.setattr(main.deepseek, 'generate', generate)
    response, payload = send(client, '推荐适合我的云桥杯竞赛')
    response.raise_for_status()
    impact, = response.json()['memoryImpact']
    assert impact['id'] == memory['id'] and impact['source']['id'] == onsite['id']
    assert called[-1] == {online['id']}
    response, _ = send(client, '推荐适合我的云桥杯竞赛，这次线上线下都可以')
    response.raise_for_status()
    assert 'memoryImpact' not in response.json()
    assert called[-1] == {online['id'], onsite['id']}
    client.patch(f"/api/memories/{memory['id']}", json={'action': 'reject', 'version': memory['version']}).raise_for_status()
    assert payload['id'] in client.get('/api/data/state').json()['replies']


def test_resume_grounding_and_school_deadline_disagreement(client, monkeypatch):
    award = upload(client, '云桥杯获奖证书', '云桥杯编程竞赛一等奖，2026年11月。', kind='award')
    monkeypatch.setattr(main, 'judge_memories', lambda text: [
        {'quote': '我负责为项目编写测试脚本', 'kind': 'fact'}])
    send(client, '我负责为项目编写测试脚本。')[0].raise_for_status()
    called = []

    def generate(text, mode, memories, history, **kwargs):
        sources = kwargs['knowledge_files']
        called.append([*memories])
        return {'text': '我获得了云桥杯一等奖，也负责编写测试脚本。', 'behavior': mode,
                'citations': [], 'knowledgeSources': sources, 'provider': 'test-double'}

    monkeypatch.setattr(main.deepseek, 'generate', generate)
    response, _ = send(client, '帮我写一段自我介绍，放进简历。')
    response.raise_for_status()
    assert response.json()['knowledgeSources'][0]['id'] == award['id']
    assert called[-1]

    upload(client, '云桥杯编程竞赛', '云桥杯编程竞赛\n报名截止：2027年1月19日17:00。')
    client.put('/api/knowledge/life/school', json={'url': 'https://campus.edu.cn'}).raise_for_status()
    calls = []

    def search(question, **kwargs):
        calls.append((question, kwargs))
        return [{'number': 1, 'title': '云桥杯编程竞赛报名通知', 'url': 'https://campus.edu.cn/notice',
                 'content': '云桥杯编程竞赛报名截止：2027年1月21日17:00。'}], None

    monkeypatch.setattr(main.knowledge_web, 'official_lookup', search)
    response, _ = send(client, '云桥杯编程竞赛报名还有几天截止？')
    response.raise_for_status()
    data = response.json()
    assert '2027年01月19日' in data['text'] and '2027年01月21日' in data['text']
    assert data['webSources'][0]['url'] == 'https://campus.edu.cn/notice'
    assert calls == [('云桥杯编程竞赛报名还有几天截止？', {'school_name': '', 'school_url': 'https://campus.edu.cn'})]


def test_clear_workspace_removes_knowledge_and_settings(client):
    upload(client, '奖项资料', '测试资料', kind='award')
    client.put('/api/knowledge/life/school', json={'name': '示例大学'}).raise_for_status()
    client.delete('/api/data/workspace').raise_for_status()
    client.put('/api/libraries', json={'id': 'life', 'name': '生活'}).raise_for_status()
    assert client.get('/api/knowledge/life').json() == {'school': {'name': '', 'url': ''}, 'files': []}


def test_explicit_web_search_keeps_private_context_out(client, monkeypatch):
    upload(client, '云桥杯竞赛', '云桥杯竞赛报名截止：2027年1月19日。')
    send(client, '我只看线上比赛。')[0].raise_for_status()
    generic = [{'number': 1, 'title': '竞赛公告', 'url': 'https://example.edu.cn/a', 'content': '公开材料'}]
    monkeypatch.setattr(main.web_search, 'search', lambda text: generic)

    def generate(text, mode, memories, history, **kwargs):
        assert not memories and not history and not kwargs.get('knowledge_files')
        assert kwargs['web_results'] == generic
        return {'text': '公开资料', 'behavior': mode, 'citations': [], 'provider': 'test-double'}

    monkeypatch.setattr(main.deepseek, 'generate', generate)
    response, _ = send(client, '云桥杯竞赛报名截止还有几天？', webSearch=True)
    response.raise_for_status()
    assert response.json()['extraction'] == 'search_only'
