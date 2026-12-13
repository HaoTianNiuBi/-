from datetime import datetime

import pytest
from fastapi.testclient import TestClient

import main
import opportunity_records


@pytest.fixture
def space(monkeypatch, tmp_path):
    monkeypatch.setattr(main, 'DB', tmp_path / 'opportunities.sqlite3')
    stamp = datetime(2026, 11, 25, 18, tzinfo=opportunity_records.CHINA_TIME)

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return stamp.astimezone(tz) if tz else stamp.replace(tzinfo=None)

    monkeypatch.setattr(main, 'datetime', FixedDatetime)
    monkeypatch.setattr(main, 'now', lambda: int(stamp.timestamp() * 1000))
    client = TestClient(main.app)
    owner = client.post('/api/bootstrap').json()['workspace']
    for library in ('life', 'study'):
        client.put('/api/libraries', json={'id': library, 'name': library}).raise_for_status()
    return client, owner


def add_source(owner, identifier, message, library='life'):
    stamp = int(datetime(2026, 11, 25, 12, tzinfo=opportunity_records.CHINA_TIME).timestamp() * 1000)
    with main.db() as db:
        db.execute('INSERT INTO messages VALUES(?,?,?,?,?,?,?)',
                   (owner, identifier, f'chat-{identifier}', 'segment', library, message, stamp))


def catalog(client, library='life', **params):
    result = client.get('/api/opportunities/catalog', params={'library_id': library, **params})
    result.raise_for_status()
    return result.json()


def manual(client, identifier, kind='venue', value='online_only', library='life', **params):
    return client.post('/api/opportunities/conditions', json={
        'libraryId': library, 'sourceId': identifier, 'kind': kind, 'value': value, **params,
    })


def test_library_and_workspace_isolation_and_withdrawal(space):
    client, owner = space
    add_source(owner, 'personal', '我这周只看线上项目。')
    add_source(owner, 'schedule', '我这周只能参加周末活动。')
    add_source(owner, 'other', '工作日我只能参加线下活动。', 'study')
    add_source(owner, 'sensitive', '我手机号是13812345678，本周只看线上项目。')
    result = client.get('/api/opportunities/sources', params={'library_id': 'life'}).json()
    assert {item['id'] for item in result['sources']} == {'personal', 'schedule'}
    assert manual(client, 'other').status_code == 404
    assert manual(client, 'sensitive').status_code == 404
    added = manual(client, 'personal')
    added.raise_for_status()
    identifier = added.json()['id']
    manual(client, 'schedule', 'timing', 'weekend_only').raise_for_status()
    review = catalog(client, day='2026-11-25', year=2)
    assert {item['kind'] for item in review['preferences']} == {'venue', 'timing'}
    assert not catalog(client, 'study', day='2026-11-25')['preferences']
    other = TestClient(main.app)
    other.post('/api/bootstrap').raise_for_status()
    other.put('/api/libraries', json={'id': 'life', 'name': 'other store'}).raise_for_status()
    assert not catalog(other, day='2026-11-25')['preferences']
    assert manual(other, 'personal').status_code == 404
    client.delete(f'/api/opportunities/conditions/{identifier}', params={'library_id': 'study'}).raise_for_status()
    assert len(catalog(client, day='2026-11-25')['preferences']) == 2
    client.delete(f'/api/opportunities/conditions/{identifier}', params={'library_id': 'life'}).raise_for_status()
    assert [item['kind'] for item in catalog(client, day='2026-11-25')['preferences']] == ['timing']


def test_model_candidates_are_explicit_scoped_and_non_replayable(space, monkeypatch):
    client, owner = space
    message = '我这周只看线上项目。'
    add_source(owner, 'origin', message)
    calls = []

    def extract(text, *, source_date):
        calls.append((text, source_date.isoformat()))
        return {'method': 'model', 'model': 'test-double', 'candidates': [{
            'kind': 'venue', 'value': 'online_only', 'quote': '我这周只看线上项目',
            'effectiveFrom': '2026-11-25', 'effectiveUntil': '2026-11-29',
        }]}

    monkeypatch.setattr(main.opportunity_live, 'extract_conditions', extract)
    body = {'libraryId': 'life', 'sourceId': 'origin'}
    preview = client.post('/api/opportunities/conditions/extract', json=body)
    preview.raise_for_status()
    candidate, = preview.json()['candidates']
    assert calls == [(message, '2026-11-25')]
    assert not catalog(client, day='2026-11-25')['preferences']
    assert client.post('/api/opportunities/conditions', json={**body, **candidate, 'quote': '改了'}).status_code == 409
    assert client.post('/api/opportunities/conditions', json={**body, **candidate, 'limitUntil': '2026-12-01'}).status_code == 422
    saved = client.post('/api/opportunities/conditions', json={**body, **candidate, 'limitUntil': '2026-11-27'})
    saved.raise_for_status()
    result, = catalog(client, day='2026-11-25')['preferences']
    assert result['sourceId'] == 'origin' and result['effectiveUntil'] == '2026-11-27'
    client.delete(f"/api/opportunities/conditions/{saved.json()['id']}", params={'library_id': 'life'}).raise_for_status()
    assert client.post('/api/opportunities/conditions', json={**body, **candidate}).status_code == 409


def test_trash_and_permanent_deletion_remove_derived_use(space):
    client, owner = space
    add_source(owner, 'erase', '我这周只看线上项目。')
    manual(client, 'erase').raise_for_status()
    exported = client.get('/api/data/export', params={'library_id': 'life'}).json()
    assert exported['opportunityConditions'][0]['sourceId'] == 'erase'
    client.post('/api/conversations/chat-erase/trash').raise_for_status()
    assert not catalog(client, day='2026-11-25')['preferences']
    assert not client.get('/api/data/export', params={'library_id': 'life'}).json()['opportunityConditions']
    assert manual(client, 'erase').status_code == 404
    client.delete('/api/data/conversations/chat-erase').raise_for_status()
    assert client.post('/api/conversations/chat-erase/restore').status_code == 410
    assert not client.get('/api/data/export', params={'library_id': 'life'}).json()['opportunityConditions']


def test_new_condition_preserves_history_and_waits_until_its_start(space, monkeypatch):
    client, owner = space
    add_source(owner, 'regular', '我只看线上项目。')
    add_source(owner, 'future', '下周我只看线下项目。')
    manual(client, 'regular').raise_for_status()
    manual(client, 'future', value='onsite_only').raise_for_status()
    assert [item['value'] for item in catalog(client, day='2026-11-25')['preferences']] == ['online_only']

    end = datetime(2026, 12, 2, tzinfo=opportunity_records.CHINA_TIME)
    class LaterDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return end.astimezone(tz) if tz else end.replace(tzinfo=None)

    monkeypatch.setattr(main, 'datetime', LaterDateTime)
    assert [item['value'] for item in catalog(client, day='2026-11-30')['preferences']] == ['onsite_only']
    assert [item['value'] for item in catalog(client, day='2026-11-25')['preferences']] == ['online_only']


def test_example_replays_public_source_without_personal_workspace():
    client = TestClient(main.app)
    before = client.get('/api/opportunities/catalog', params={'example': True}).json()
    assert before['school'] == '四川大学' and before['isExample'] and before['year'] == 2
    assert before['suggested'] == 'example-online'
    result = client.get('/api/opportunities/catalog', params={'example': True, 'relax': before['suggested']}).json()
    restored = {item['id'] for item in result['opportunities'] if item['restored']}
    assert 'scu-math-contest-2026' in restored
    assert not any(item['restored'] and item['status'] != 'recommended' for item in result['opportunities'])
