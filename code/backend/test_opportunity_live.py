import json
from datetime import date, datetime

import pytest
from fastapi import HTTPException

import opportunity_live as live


REFERENCE = date(2026, 11, 25)


def condition(kind, value, **overrides):
    return {'id': kind, 'kind': kind, 'value': value, 'quote': '这是测试中的原话', 'date': '2026-11-20',
            'confirmedAt': '2026-11-24T10:20:00+08:00', 'effectiveFrom': '2026-11-20',
            'effectiveUntil': None, **overrides}


def announcement(identifier, **overrides):
    return {'id': identifier, 'title': identifier, 'publisher': '测试学校', 'sourceUrl': 'https://example.org/test',
            'publishedAt': '2026-11-20', 'applicationDeadline': '2026-12-01', 'undergradYears': [1, 2, 3, 4],
            'participationMode': 'onsite', 'participationSchedule': 'weekend',
            'evidence': {'participationMode': '线下签到', 'undergradYears': '面向在校本科生'}, **overrides}


def by_id(view):
    return {item['id']: item for item in view['opportunities']}


def test_release_only_restores_cleared_exclusions_with_original_public_and_personal_evidence():
    conditions = [condition('venue', 'online_only'), condition('timing', 'weekend_only')]
    catalog = [announcement('ready'), announcement('overlap', participationSchedule='weekday'),
               announcement('year', undergradYears=[4], extraEligibility='需此前获奖'),
               announcement('unverified', participationMode=None), announcement('subgroup', extraEligibility='限若干专业'),
               announcement('closed', applicationDeadline='2026-11-24')]
    baseline = live.evaluate(catalog, conditions, as_of=REFERENCE, student_year=2)
    result = live.evaluate(catalog, conditions, as_of=REFERENCE, student_year=2, relax='venue')
    items = by_id(result)

    assert baseline['suggested'] == 'venue'
    assert {item['id']: item['gain'] for item in baseline['preferences']} == {'venue': 1, 'timing': 0}
    assert baseline['preferences'][0]['date'] == '2026-11-20'
    assert set(item['id'] for item in items.values() if item['restored']) == {'ready'}
    assert items['ready']['quote'] == '线下签到'
    assert items['overlap']['blockedBy'] == ['timing']
    assert {key: items[key]['status'] for key in ('year', 'unverified', 'subgroup', 'closed')} == {
        'year': 'ineligible', 'unverified': 'unknown', 'subgroup': 'unknown', 'closed': 'closed',
    }
    assert not by_id(live.evaluate(catalog, conditions, as_of=REFERENCE, student_year=None))['ready']['restored']
    assert by_id(live.evaluate(catalog, conditions, as_of=REFERENCE, student_year=None))['ready']['status'] == 'unknown'


def test_reference_timestamp_hides_future_announcements_and_handles_exact_and_day_only_deadlines():
    exam = announcement('exact', applicationDeadline='2026-11-25T15:00:00+08:00')
    all_day = announcement('day', applicationDeadline='2026-11-25')
    releases_later = announcement('later', publishedAt='2026-11-25T23:00:00+08:00')
    starts_later = announcement('starts', applicationStart='2026-11-25T22:00:00+08:00')
    catalog = [exam, all_day, releases_later, starts_later]

    morning = by_id(live.evaluate(catalog, [], as_of=REFERENCE, student_year=2,
                                   now=datetime.fromisoformat('2026-11-25T03:00:00+00:00')))
    evening = by_id(live.evaluate(catalog, [], as_of=REFERENCE, student_year=2, include_closed=False,
                                   now=datetime.fromisoformat('2026-11-25T08:00:00+00:00')))
    replay = by_id(live.evaluate(catalog, [], as_of=REFERENCE, student_year=2))
    assert set(morning) == {'exact', 'day'}
    assert morning['exact']['status'] == 'recommended'
    assert set(evening) == {'day'}
    assert replay['exact']['status'] == 'closed'
    assert replay['day']['status'] == 'recommended'


def test_future_and_expired_preferences_have_no_effect_and_cannot_be_relaxed():
    conditions = [condition('venue', 'online_only', effectiveUntil='2026-11-24'),
                  condition('timing', 'weekday_only', effectiveFrom='2026-11-26'),
                  condition('venue', 'online_only', confirmedAt='2026-11-26T10:00:00+08:00')]
    result = live.evaluate([announcement('ready')], conditions, as_of=REFERENCE, student_year=2)
    assert result['preferences'] == []
    assert by_id(result)['ready']['status'] == 'recommended'
    with pytest.raises(ValueError, match='偏好已失效'):
        live.evaluate([announcement('ready')], conditions, as_of=REFERENCE, student_year=2, relax='venue')


def test_real_announcement_fixture_replays_a_recoverable_and_a_hard_constraint():
    catalog = live.load_catalog()
    active = condition('venue', 'online_only', confirmedAt='2026-09-30', effectiveFrom='2026-10-01',
                       effectiveUntil='2026-10-31')
    baseline = live.evaluate(catalog, [active], as_of=date(2026, 10, 1), student_year=2)
    assert baseline['school'] == '四川大学'
    before = by_id(baseline)['scu-math-contest-2026']
    assert before['status'] == 'excluded'
    assert before['quote'] == before['clauses']['participationMode']
    reviewed = live.evaluate(catalog, [active], as_of=date(2026, 10, 1), student_year=2, relax='venue')
    assert by_id(reviewed)['scu-math-contest-2026']['restored']
    assert by_id(reviewed)['scu-mechanics-contest-2026']['status'] == 'closed'


def test_model_receives_only_selected_source_and_dates_are_computed_from_its_words(monkeypatch):
    source = '下个月我只看线上活动；这周我只看周末能参加的比赛。'

    def provide(messages, *, memory):
        assert memory
        assert [message['role'] for message in messages] == ['system', 'user']
        assert messages[1]['content'] == source
        return json.dumps({'candidates': [
            {'kind': 'venue', 'value': 'online_only', 'quote': '我只看线上活动', 'effectiveUntil': '2099-01-01'},
            {'kind': 'timing', 'value': 'weekday_only', 'quote': '这周我只看周末能参加的比赛'},
            {'kind': 'timing', 'value': 'weekend_only', 'quote': '这周我只看周末能参加的比赛'},
            {'kind': 'unsupported', 'value': 'remote', 'quote': '我只看线上活动'},
            {'kind': 'venue', 'value': 'onsite_only', 'quote': '我只看线下活动'},
        ]}), 'test-model'

    monkeypatch.setattr(live.deepseek, 'completion', provide)
    result = live.extract_conditions(source, source_date=REFERENCE)
    assert result == {'method': 'model', 'model': 'test-model', 'candidates': [
        {'kind': 'venue', 'value': 'online_only', 'quote': '下个月我只看线上活动',
         'effectiveFrom': '2026-12-01', 'effectiveUntil': '2026-12-31'},
        {'kind': 'timing', 'value': 'weekend_only', 'quote': '这周我只看周末能参加的比赛',
         'effectiveFrom': '2026-11-25', 'effectiveUntil': '2026-11-29'},
    ]}


@pytest.mark.parametrize('source', [
    '假如我只看线上活动', '我并非只看线上活动', '我不能只参加线上活动', '老师只看线上活动',
    '我朋友说只看线上活动', '我只看线上活动？', '上个月我只看线上活动', '我只看线上或线下都可以',
    '我只看线上活动，其实不是这个意思', '我只看线上活动。其实不，我不限参与方式。',
    '我只看线上活动。明天我只看线下活动。', '我只看线上活动。不要只看线上活动。',
])
def test_manual_confirmation_rejects_negative_hypothetical_other_people_and_incomplete_scope(source):
    with pytest.raises(ValueError):
        live.manual_candidate(source, 'venue', 'online_only', source_date=REFERENCE)


def test_model_unavailable_requires_user_to_confirm_and_manual_end_can_only_shorten_source(monkeypatch):
    source = '到12月10日为止，我只考虑线上项目。'

    def unavailable(*args, **kwargs):
        raise HTTPException(503, '测试模型不可用')

    monkeypatch.setattr(live.deepseek, 'completion', unavailable)
    fallback = live.extract_conditions(source, source_date=REFERENCE)
    assert fallback['method'] == 'manual'
    assert fallback['candidates'] == []
    default = live.manual_candidate(source, 'venue', 'online_only', source_date=REFERENCE)
    assert default['effectiveUntil'] == '2026-12-10'
    shortened = live.manual_candidate(source, 'venue', 'online_only', source_date=REFERENCE, effective_until='2026-12-01')
    assert shortened['effectiveUntil'] == '2026-12-01'
    with pytest.raises(ValueError, match='超出'):
        live.manual_candidate(source, 'venue', 'online_only', source_date=REFERENCE, effective_until='2026-12-11')


def test_next_weekend_is_narrow_and_a_vague_period_requires_confirmed_end_date():
    weekend = live.manual_candidate('下周末我只看线上项目。', 'venue', 'online_only', source_date=REFERENCE)
    assert (weekend['effectiveFrom'], weekend['effectiveUntil']) == ('2026-12-05', '2026-12-06')
    source = '我最近在外地实习，先只看线上项目。'
    with pytest.raises(ValueError, match='手动确认截止日期'):
        live.manual_candidate(source, 'venue', 'online_only', source_date=REFERENCE)
    confirmed = live.manual_candidate(source, 'venue', 'online_only', source_date=REFERENCE,
                                      effective_until='2026-12-10')
    assert confirmed['effectiveUntil'] == '2026-12-10'
