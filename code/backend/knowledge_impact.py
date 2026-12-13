"""Record explicit preference filters applied to potential recommendations."""

import re
from datetime import date, datetime, timedelta, timezone

from opportunity_live import manual_candidate


CHINA_TIME = timezone(timedelta(hours=8))
RECOMMENDATION = re.compile(r'推荐|挑选|选(?:出|几个|哪)|适合我|我(?:能|可以)(?:参加|报名)|'
                            r'可以参加(?:什么|哪些)|有哪些.{0,8}(?:可选|适合|值得)')
OPPORTUNITY = re.compile(r'比赛|竞赛|项目|活动|机会|参赛|赛事')
OVERRIDE = re.compile(r'(?:先)?(?:忽略|不限|不限制|取消|放宽).{0,10}(?:偏好|形式|时间|条件|线上|线下|周末|工作日)|'
                      r'线上线下都|线上.{0,3}线下.{0,3}都|周末.{0,4}工作日.{0,3}都|(?:也|都)(?:可以|接受|考虑|推荐).{0,6}(?:线上|线下|周末|工作日)|'
                      r'(?:只看|仅看|只考虑|只推荐).{0,8}(?:线上|线下|周末|工作日)')

# Registration or material-submission methods alone cannot establish how an event takes place.
FORMAT_EVIDENCE = {
    'venue': {
        'online_only': (r'(?:比赛|竞赛|活动|参赛|答辩|培训|实践)(?:形式|方式|环节)?[：: ]*(?:为|采用|安排在)?\s*(?:线下|现场)|'
                        r'(?:线下|现场)(?:开展|进行|举行|参赛|参加|比赛|答辩)|须.{0,12}(?:到场|现场参加)', '公告要求到场'),
        'onsite_only': (r'(?:比赛|竞赛|活动|参赛|答辩|培训|实践)(?:形式|方式|环节)?[：: ]*(?:为|采用|安排在)?\s*(?:线上|远程)|'
                        r'(?:线上|远程)(?:开展|进行|举行|参赛|参加|比赛|答辩)', '公告安排线上参与'),
    },
    'timing': {
        'weekend_only': (r'(?:比赛|竞赛|活动|答辩|实践)(?:日期|时间)?[：: ]*(?:为|安排在)?\s*(?:工作日|周[一二三四五])|'
                         r'(?:工作日|周[一二三四五])(?:开展|进行|举行|参赛|参加|比赛|答辩)', '公告安排在工作日'),
        'weekday_only': (r'(?:比赛|竞赛|活动|答辩|实践)(?:日期|时间)?[：: ]*(?:为|安排在)?\s*(?:周末|周六|周日)|'
                         r'(?:周末|周六|周日)(?:开展|进行|举行|参赛|参加|比赛|答辩)', '公告安排在周末'),
    },
}
FLEXIBLE = re.compile(r'线上或线下|线上[、/／和与及]线下|线上.{0,4}线下.{0,4}(?:任选|均可)|'
                      r'工作日或周末|周末或工作日|工作日与周末|时间可(?:任选|自选)')
FIRST_PERSON_LIMIT = re.compile(r'^我.{0,14}(?:只(?:能|看|考虑|参加|报名)|仅(?:能|看|考虑|参加|报名))'
                                r'.{0,8}(?:线上|线下|周末|工作日)')
LIFT_LIMIT = re.compile(r'我.{0,14}(?:不再只|不只|不再限制|都可以|都能参加|都接受|都考虑|不限)')
UNCERTAIN_FORMAT = re.compile(r'无需|不用|不必|不在|不能|不采用|不安排|不要求|可选|自选|任选|暂定|拟定|待定|也可')


def explicit_preference(text):
    return bool(not re.search(r'[?？]|[吗呢]$', text) and (FIRST_PERSON_LIMIT.search(text) or LIFT_LIMIT.search(text))
                and re.search(r'线上|线下|周末|工作日', text))


def recommendation_question(question):
    return bool(RECOMMENDATION.search(question) and OPPORTUNITY.search(question))


def active_preferences(memories, today):
    selected = {}
    lifted = set()
    for memory in sorted(memories, key=lambda row: row['updated'], reverse=True):
        if memory['kind'] not in ('fact', 'preference', 'goal'):
            continue
        source = memory['content']
        stamp = memory['updated'] if memory['version'] > 1 else memory['created']
        source_date = datetime.fromtimestamp(stamp / 1000, CHINA_TIME).date()
        for kind, values in FORMAT_EVIDENCE.items():
            if kind in selected or kind in lifted:
                continue
            for value in values:
                try:
                    candidate = manual_candidate(source, kind, value, source_date=source_date)
                except ValueError:
                    continue
                if (date.fromisoformat(candidate['effectiveFrom']) <= today and
                        (not candidate['effectiveUntil'] or date.fromisoformat(candidate['effectiveUntil']) >= today)):
                    selected[kind] = (value, memory['id'], candidate['quote'])
                    break
        if LIFT_LIMIT.search(source):
            if re.search(r'线上|线下', source):
                lifted.add('venue')
            if re.search(r'周末|工作日', source):
                lifted.add('timing')
    return selected


def filter_recommendations(question, files, preferences):
    if not recommendation_question(question) or OVERRIDE.search(question):
        return files, []
    kept, omitted = [], []
    for item in files:
        blockers = []
        excerpt = item['quote']
        if item['kind'] == 'notice':
            clauses = re.split(r'[。；;！？\n]', excerpt)
            for kind, (value, identifier, quote) in preferences.items():
                pattern, reason = FORMAT_EVIDENCE[kind][value]
                opposite = next(other[0] for key, other in FORMAT_EVIDENCE[kind].items() if key != value)
                matching = [clause for clause in clauses if re.search(pattern, clause)]
                if (matching and not any(UNCERTAIN_FORMAT.search(clause) or FLEXIBLE.search(clause) for clause in matching)
                        and not re.search(opposite, excerpt)):
                    blockers.append({'id': identifier, 'quote': quote, 'omitted': item['title'],
                                     'reason': reason, 'source': item})
        if blockers:
            omitted.extend(blockers)
        else:
            kept.append(item)
    return kept, omitted
