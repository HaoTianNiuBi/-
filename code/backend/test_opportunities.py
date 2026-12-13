from collections import Counter
from dataclasses import replace

from fastapi.testclient import TestClient

import main
import opportunities


def by_id(view):
    return {item['id']: item for item in view['opportunities']}


def test_relaxing_online_recovers_only_eligible_opportunities():
    baseline = opportunities.evaluate('internship')
    assert baseline['suggested'] == 'online'
    assert baseline['scenarios'][0]['label'] == '异地实习时'
    assert baseline['preferences'][0]['quote'] == '我最近在外地实习，先只看线上项目'
    assert {item['id']: item['gain'] for item in baseline['preferences']} == {'online': 2, 'weekend': 1}
    assert by_id(baseline)['exhibit']['blockedBy'] == ['online', 'weekend']

    reviewed = opportunities.evaluate('internship', 'online')
    items = by_id(reviewed)
    assert reviewed['relaxed'] == 'online'
    assert {item['id'] for item in items.values() if item['restored']} == {'design', 'community'}
    assert all(items[identifier]['status'] == 'recommended' for identifier in ('data', 'design', 'community'))
    assert not items['data']['restored']
    assert items['exhibit']['status'] == 'excluded'
    assert items['exhibit']['blockedBy'] == ['weekend']
    for identifier, status in (('research', 'ineligible'), ('story', 'unknown'), ('closed', 'closed')):
        assert items[identifier] == by_id(baseline)[identifier]
        assert items[identifier]['status'] == status
    assert items['research']['eligibility'] == '仅限大四'
    assert items['research']['reason'] == '公告仅限大四，示例学生为大二。'
    assert opportunities.evaluate('internship') == baseline


def test_hard_year_requirement_checks_the_demo_student_year(monkeypatch):
    scenario = opportunities.SCENARIOS['internship']
    assert scenario.student_year == 2
    monkeypatch.setitem(opportunities.SCENARIOS, 'internship', replace(scenario, student_year=4))

    baseline = opportunities.evaluate('internship')
    assert by_id(baseline)['research']['status'] == 'excluded'
    assert baseline['preferences'][0]['gain'] == 3
    assert by_id(opportunities.evaluate('internship', 'online'))['research']['restored']


def test_evaluates_each_preference_counterfactual_and_reuses_selected_results(monkeypatch):
    original_match = opportunities.match
    calls = Counter()

    def observe_match(opportunity, student_year, preferences):
        calls[tuple(preference.id for preference in preferences)] += 1
        return original_match(opportunity, student_year, preferences)

    monkeypatch.setattr(opportunities, 'match', observe_match)
    view = opportunities.evaluate('internship', 'online')

    count = len(view['opportunities'])
    assert calls == {('online', 'weekend'): count, ('weekend',): count, ('online',): count}


def test_scenario_changes_highest_gain_and_can_have_no_single_recovery():
    schedule = opportunities.evaluate('schedule')
    assert schedule['suggested'] == 'weekend'
    assert {item['id']: item['gain'] for item in schedule['preferences']} == {'online': 1, 'weekend': 2}
    assert {item['id'] for item in opportunities.evaluate('schedule', 'weekend')['opportunities']
            if item['restored']} == {'writing', 'analysis'}

    current = opportunities.evaluate('current')
    assert current['suggested'] is None
    assert by_id(current)['exhibit']['blockedBy'] == ['online', 'weekend']
    for preference in current['preferences']:
        assert preference['gain'] == 0
        assert not any(item['restored'] for item in opportunities.evaluate('current', preference['id'])['opportunities'])


def test_equal_recoveries_prefers_the_earlier_confirmed_preference(monkeypatch):
    scenario = opportunities.SCENARIOS['internship']
    tied = replace(scenario, preferences=(opportunities.WEEKEND, opportunities.ONLINE),
                   opportunities=(opportunities.WRITING, opportunities.DESIGN))
    monkeypatch.setitem(opportunities.SCENARIOS, 'internship', tied)

    result = opportunities.evaluate('internship')
    assert [item['gain'] for item in result['preferences']] == [1, 1]
    assert result['suggested'] == 'online'


def test_demo_http_contract_is_independent_of_workspace_database(monkeypatch):
    def database_access():
        raise AssertionError('机会复核示例不应访问用户数据库')

    monkeypatch.setattr(main, 'db', database_access)
    client = TestClient(main.app)
    response = client.get('/api/opportunities/demo', headers={'X-Qiyu-Workspace': 'unused'})
    assert response.status_code == 200
    assert response.json() == opportunities.evaluate('internship')

    reviewed = client.get('/api/opportunities/demo', params={'scenario': 'schedule', 'relax': 'weekend'})
    assert reviewed.status_code == 200
    assert reviewed.json() == opportunities.evaluate('schedule', 'weekend')
    assert client.get('/api/opportunities/demo', params={'scenario': 'missing'}).status_code == 422
    assert client.get('/api/opportunities/demo', params={'relax': 'missing'}).status_code == 422
