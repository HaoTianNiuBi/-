"""Rank eligible memories without reading from another scope or calling a provider."""

import re
import unicodedata


_WORD = re.compile(r'[a-z0-9]+|[\u3400-\u9fff]+')
_FILLER = re.compile(
    r'你还记得|你记得|记得吗|帮我|告诉我|请问|我想知道|我的|我以前|我之前|'
    r'我现在|我今天|我觉得|你觉得|一下|什么|哪些|哪个|哪所|怎么样|怎么|如何|吗|呢'
)

_PROFILE_QUERY = re.compile(
    r'自我介绍|个人简介|个人陈述|简历|履历|面试介绍|了解我多少|对我了解多少|'
    r'介绍一下我|介绍我自己|(?:我有|我的|关于我).{0,8}(?:经历|特长|技能|背景)|我是谁'
)
_SCHOOL_QUERY = re.compile(
    r'(?:我|本人).{0,12}(?:哪[个所家]|什么|哪儿|哪里).{0,6}(?:学校|大学|学院|院校|上学|就读|读书|毕业|读的)|'
    r'(?:我|本人).{0,8}(?:就读|上学|读书|毕业).{0,6}(?:哪[个所家儿里]?|什么|啥)|'
    r'我的(?:学校|院校)|(?:我|本人).{0,8}(?:学校|院校).{0,6}(?:叫啥|叫什么|哪[个所家]|名字|名称)'
)
_EDUCATION_QUERY = re.compile(r'(?:我|本人).{0,8}(?:哪[个级]|什么|啥|几).{0,5}(?:专业|年级)|我的(?:专业|年级|教育背景)')
_AWARD_QUERY = re.compile(
    r'(?:我的|我有|根据我).{0,12}(?:证书|获奖|奖项|比赛成绩)|'
    r'我.{0,8}(?:得过|获过|拿过|拿到过|获得过|取得过).{0,8}(?:奖|证书|名次)|'
    r'我.{0,8}(?:哪[些个]|什么|啥).{0,5}(?:奖|证书|名次)|我的(?:奖学金|荣誉)'
)
_RECOMMENDATION = re.compile(r'推荐|挑选|帮我选|适合我|我能|我可以|我想|值得|有(?:哪些|什么|啥).{0,10}(?:可以|能|适合)')
_OPPORTUNITY = re.compile(r'竞赛|比赛|赛事|参赛|报名|项目|活动|机会|招募')

_SCHOOL_FACT = re.compile(
    r'就读(?:于|在)|毕业于|我的(?:学校|院校)(?:是|叫)|'
    r'我(?:在|是|现在是|目前是).{1,35}(?:大学|学院|中学|职校|学校|中专|高职).{0,12}(?:学生|在读|上学|读书|毕业|的|$)'
)
_EDUCATION_FACT = re.compile(
    r'(?:我在读|我是|我读|我现在是|我目前是).{0,8}(?:大[一二三四五]|研[一二三]|本科|硕士|博士|高中|初中)|'
    r'我的专业|我(?:学的|主修|就读).{0,8}(?:专业|工程|科学|技术)|在读(?:本科|硕士|博士|研究生)|'
    r'我(?:今年|现在)?读(?:大[一二三四五]|研[一二三]|本科|硕士|博士|高中|初中)'
)
_AWARD_FACT = re.compile(
    r'(?:获得|拿到|拿了|获评|获颁|荣获|通过|考过|考取|取得|获).{0,24}(?:奖|证书|称号|名次|省[一二三]|前\d)|'
    r'获奖|一等奖|二等奖|三等奖|优秀奖|金奖|银奖|铜奖|获奖证书|资格证书'
)
_EXPERIENCE = re.compile(
    r'我.{0,10}(?:负责|担任|主导|参与|完成|开发|做过|做了|写过|实习|学过|掌握|擅长|熟悉|会用|会写)|'
    r'我.{0,5}(?:专业|技能|经历)|项目分工|团队成员|志愿服务|课程设计'
)
_PARTICIPATION = re.compile(r'线上|线下|现场|远程|周末|工作日|周[一二三四五六日天]|异地|出省|出市|过夜')
_PARTICIPATION_CONDITION = re.compile(
    r'只能|只看|只考虑|只(?:能)?参加|只报名|仅(?:限|能|看|考虑|参加)|偏好|更喜欢|接受|都可以|都能|'
    r'不(?:能|想|再只|限|去)|有空|没空|上课|课表|时间冲突|方便|需要|得去'
)


def _normalize(text):
    return unicodedata.normalize('NFKC', text).casefold()


def _terms(text):
    terms = set()
    for group in _WORD.findall(text):
        if group.isascii():
            if len(group) > 1:
                terms.add(group)
        else:
            terms.update(group[index:index + width]
                         for width in (2, 3) for index in range(len(group) - width + 1))
    return terms


def _overlap(query_terms, content):
    shared = query_terms & _terms(content)
    strong = sum(term.isascii() or len(term) == 3 for term in shared)
    weak = len(shared) - strong
    return 2 * min(strong, 4) + min(weak, 4) if strong or weak >= 2 else 0


def select_memories(query, memories, *, limit=12):
    """Select active, authorized rows supplied in newest-first order by the caller."""
    query = _normalize(query)
    query_terms = _terms(_FILLER.sub(' ', query))
    profile = _PROFILE_QUERY.search(query)
    school = _SCHOOL_QUERY.search(query)
    education = _EDUCATION_QUERY.search(query)
    award = _AWARD_QUERY.search(query)
    recommendation = _RECOMMENDATION.search(query) and _OPPORTUNITY.search(query)
    ranked = []
    for memory in memories:
        # The saved clause is the current value, including any user correction.
        content = _normalize(memory['content'])
        kind = memory['kind']
        score = _overlap(query_terms, content)
        if kind == 'fact':
            if (profile or school) and _SCHOOL_FACT.search(content):
                score += 14 if school else 8
            if (profile or education) and _EDUCATION_FACT.search(content):
                score += 14 if education else 8
            if (profile or award) and _AWARD_FACT.search(content):
                score += 14 if award else 8
            if profile and _EXPERIENCE.search(content):
                score += 8
        if recommendation:
            if _PARTICIPATION.search(content) and _PARTICIPATION_CONDITION.search(content):
                score += 16
            elif _OPPORTUNITY.search(content):
                score += 5
            if kind == 'fact' and (_SCHOOL_FACT.search(content) or _EDUCATION_FACT.search(content) or _EXPERIENCE.search(content)):
                score += 5
        ranked.append((score, memory))
    # Python's stable sort preserves recency for equal scores and the ordinary chat fallback.
    ranked.sort(key=lambda item: item[0], reverse=True)
    return [memory for _, memory in ranked[:limit]]
