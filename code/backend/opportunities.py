"""Read-only opportunity matching for the fictional v0.7 demo."""

from dataclasses import dataclass
from datetime import date
from typing import Literal


DEMO_DATE = date(2026, 11, 24)
Status = Literal['recommended', 'excluded', 'ineligible', 'closed', 'unknown']


@dataclass(frozen=True)
class Preference:
    id: str
    label: str
    quote: str
    confirmed: date
    field: Literal['venue', 'timing']
    accepts: tuple[str, ...]


@dataclass(frozen=True)
class Opportunity:
    id: str
    title: str
    organizer: str
    deadline: date
    venue: Literal['online', 'onsite']
    timing: Literal['weekday', 'weekend', 'flexible']
    years: tuple[int, ...] | None
    quote: str


@dataclass(frozen=True)
class Scenario:
    label: str
    student_year: int
    preferences: tuple[Preference, ...]
    opportunities: tuple[Opportunity, ...]


@dataclass(frozen=True)
class Match:
    status: Status
    reason: str
    blockers: tuple[Preference, ...] = ()


ONLINE = Preference('online', '只看线上', '我最近在外地实习，先只看线上项目',
                    date(2026, 11, 7), 'venue', ('online',))
WEEKEND = Preference('weekend', '只看周末', '这段时间我先只看周末能参加的机会。',
                     date(2026, 11, 11), 'timing', ('weekend', 'flexible'))
PREFERENCES = (ONLINE, WEEKEND)
STUDENTS = (1, 2, 3, 4)
SENIORS = (4,)

DATA = Opportunity('data', '数据标注实践营', '青禾教学实验室', date(2026, 11, 29),
                   'online', 'weekend', STUDENTS, '面向在校本科生，周末线上参与。')
DESIGN = Opportunity('design', '无障碍体验设计实习', '方屿体验研究室', date(2026, 12, 3),
                     'onsite', 'weekend', STUDENTS, '在校本科生均可申请，周末到场完成体验测试。')
COMMUNITY = Opportunity('community', '社区调研助理', '松径城市研究社', date(2026, 12, 2),
                        'onsite', 'weekend', STUDENTS, '招募在校本科生，周末参加实地访谈。')
WRITING = Opportunity('writing', '科技稿件编辑助理', '禾页科学工作室', date(2026, 12, 4),
                      'online', 'weekday', STUDENTS, '面向在校本科生，工作日线上协作。')
ANALYSIS = Opportunity('analysis', '开放数据分析实习', '杉迹数据工作室', date(2026, 12, 5),
                       'online', 'weekday', STUDENTS, '在校本科生可报，须在工作日线上参加分析例会。')
EXHIBIT = Opportunity('exhibit', '展览内容策划助理', '映竹文化工作室', date(2026, 11, 30),
                      'onsite', 'weekday', STUDENTS, '面向在校本科生，工作日到馆参加内容策划。')
FLEX = Opportunity('flex', '无障碍资料整理实习', '榆灯开放资料室', date(2026, 12, 4),
                   'online', 'flexible', STUDENTS, '在校本科生均可申请，线上参与，工作日或周末可选。')
WORKSHOP = Opportunity('workshop', '交互原型制作助理', '星芒教学工作室', date(2026, 12, 6),
                       'onsite', 'weekday', STUDENTS, '在校本科生可报，须于工作日在现场完成原型制作。')

RESEARCH = Opportunity('research', '自然语言处理研究实习', '白榆语言实验室', date(2026, 12, 7),
                       'onsite', 'weekend', SENIORS, '本批次仅限大四学生申请，周末线下参加。')
STORY = Opportunity('story', '城市故事采编实践', '明屿口述史工作室', date(2026, 12, 1),
                    'onsite', 'weekend', None, '周末线下参加，面向学生招募。年级要求有待主办方补充。')
CLOSED = Opportunity('closed', '可用性测试观察员', '雪杉可用性实验室', date(2026, 11, 22),
                     'onsite', 'weekend', STUDENTS, '在校本科生均可报名，周末到场。报名于 11 月 22 日截止。')

SCENARIOS = {
    'internship': Scenario('异地实习时', 2, PREFERENCES,
                           (DATA, DESIGN, COMMUNITY, WRITING, EXHIBIT, RESEARCH, STORY, CLOSED)),
    'schedule': Scenario('调整参加时间', 2, PREFERENCES,
                         (FLEX, DESIGN, WRITING, ANALYSIS, EXHIBIT, RESEARCH, STORY, CLOSED)),
    'current': Scenario('两条偏好同时生效', 2, PREFERENCES,
                        (DATA, FLEX, EXHIBIT, WORKSHOP, RESEARCH, STORY, CLOSED)),
}

VENUE_LABELS = {'online': '线上', 'onsite': '线下'}
TIMING_LABELS = {'weekday': '工作日', 'weekend': '周末', 'flexible': '时间可选'}
YEAR_LABELS = {1: '大一', 2: '大二', 3: '大三', 4: '大四'}


def eligibility_label(years: tuple[int, ...] | None) -> str:
    if years is None:
        return '年级要求待确认'
    if years == STUDENTS:
        return '在校本科生'
    return '仅限' + '、'.join(YEAR_LABELS[year] for year in years)


def match(opportunity: Opportunity, student_year: int, preferences: tuple[Preference, ...]) -> Match:
    if opportunity.deadline < DEMO_DATE:
        return Match('closed', '公告报名截止，放宽偏好无法恢复。')
    if opportunity.years is None:
        return Match('unknown', '公告没有明确年级要求，需要向主办方核实。')
    if student_year not in opportunity.years:
        return Match('ineligible', f'公告{eligibility_label(opportunity.years)}，示例学生为{YEAR_LABELS[student_year]}。')

    blockers = tuple(preference for preference in preferences
                     if getattr(opportunity, preference.field) not in preference.accepts)
    if blockers:
        labels = '、'.join(preference.label for preference in blockers)
        return Match('excluded', f'报名条件符合，被「{labels}」偏好过滤。', blockers)
    return Match('recommended', '符合已核实的报名条件和当前偏好。')


def match_scenario(scenario: Scenario, relax: str | None = None) -> list[Match]:
    active = tuple(preference for preference in scenario.preferences if preference.id != relax)
    return [match(opportunity, scenario.student_year, active) for opportunity in scenario.opportunities]


def is_restored(previous: Match, current: Match) -> bool:
    return previous.status == 'excluded' and current.status == 'recommended'


def evaluate(scenario_id: str, relax: str | None = None) -> dict:
    if scenario_id not in SCENARIOS:
        raise ValueError('未知演示场景')
    scenario = SCENARIOS[scenario_id]
    preferences = scenario.preferences
    if relax is not None and all(preference.id != relax for preference in preferences):
        raise ValueError('当前场景没有该偏好')

    baseline = match_scenario(scenario)
    alternatives = {preference.id: match_scenario(scenario, preference.id) for preference in preferences}
    gains = {identifier: sum(is_restored(before, after) for before, after in zip(baseline, alternative))
             for identifier, alternative in alternatives.items()}
    suggested = min((preference for preference in preferences if gains[preference.id]),
                    key=lambda preference: (-gains[preference.id], preference.confirmed, preference.id),
                    default=None)

    selected = baseline if relax is None else alternatives[relax]
    opportunities = []
    for opportunity, previous, result in zip(scenario.opportunities, baseline, selected):
        restored = is_restored(previous, result)
        opportunities.append({
            'id': opportunity.id,
            'title': opportunity.title,
            'organizer': opportunity.organizer,
            'deadline': opportunity.deadline.isoformat(),
            'participation': f'{VENUE_LABELS[opportunity.venue]} · {TIMING_LABELS[opportunity.timing]}',
            'eligibility': eligibility_label(opportunity.years),
            'quote': opportunity.quote,
            'status': result.status,
            'reason': '放宽一条软偏好后符合条件，可查看公告。' if restored else result.reason,
            'blockedBy': [preference.id for preference in result.blockers],
            'restored': restored,
        })

    return {
        'scenario': scenario_id,
        'date': DEMO_DATE.isoformat(),
        'scenarios': [{'id': identifier, 'label': item.label} for identifier, item in SCENARIOS.items()],
        'preferences': [{'id': preference.id, 'label': preference.label, 'quote': preference.quote,
                         'date': preference.confirmed.isoformat(), 'gain': gains[preference.id]}
                        for preference in preferences],
        'suggested': suggested.id if suggested else None,
        'relaxed': relax,
        'opportunities': opportunities,
    }
