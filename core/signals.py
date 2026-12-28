"""core.signals：题干形态信号（纯规则、无实体、全层共享，只用标准库）。

agent / web_fetch / web_search / search_impl / index 对「题干在问什么」的判断必须一致：
同一句「共多少条」如果在 agent 层算列表统计、在抓取层不算，钩子与提示就会错位；
过去各层各存一份同样的正则，改一处漏一处。这里统一收口，调用方只做别名引用。

两类形态分开处理：
- 结构化优先：能从工具返回的结构化块直接读到的（主页字段、页面日期、列表条目、
  页面分类、focus 命中行…），由 plugins/fetch_impl 抽成【…】块交给模型，不靠这里的正则；
- 正则兜底：这里只保留「决定策略与钩子是否触发」的问句形状判断（是否列表题、
  是否快照题、是否领域题、是否财报题…），不用于从正文里抠答案。

约束：只放与具体题目、站点、人名、机构无关的「问句形状」判断。
core 不依赖 plugins，plugins 可以 import 本模块。
"""

from __future__ import annotations

import re

# ---------------------------------------------------------------- 任务形态
# 图内数据题：结论来自页面配图上的数字/标注，正文抓取不能替代看图。
IMAGE_DEPENDENT_RE = re.compile(
    r"示意图|折线图|曲线图|柱状图|图表|图中|图上|图片中|截图|插图|图像", re.I
)
# 列表/统计题：答案来自列表页逐条计数或榜单条目，不是某一条新闻摘要。
LIST_DEPENDENT_RE = re.compile(
    r"统计|共\s*\d*\s*多少条|多少条|哪些.*通知|目录下|发布.*期间|"
    r"互动榜|榜单|排行榜|排名第一|粉丝榜|列表页|归档页|完整清单|逐条列出",
    re.I,
)
# 极值定位题：答案来自「最高赞/最高播放」那一条具体条目的内容。
EXTREME_ITEM_RE = re.compile(
    r"获赞最高|点赞最多|播放量最高|播放最多|观看最多|热度最高|最受欢迎|"
    r"最高赞|最多赞|赞最多|排名第一的(?:回答|视频|作品|帖子)",
    re.I,
)
# 领域题：答案要落到一个上位学科/行业大类，输出时需要收敛成单个领域词。
DOMAIN_QUERY_RE = re.compile(
    r"(?:什么|哪个|哪一|哪些|何种)领域|涉及.{0,8}领域|属于.{0,8}领域|领域(?:是|为)?(?:什么|哪)"
)
# 多线索/条件排除题：题干用编号或条件句列出若干线索，需要先定位候选再逐条排除。
RIDDLE_RE = re.compile(
    r"satisf(?:y|ies)\s+the\s+following\s+conditions?|"
    r"meets?\s+(?:all\s+)?(?:of\s+)?(?:the\s+)?(?:following\s+)?conditions?|"
    r"following\s+(?:conditions?|clues?)|"
    r"满足(?:以下|下列|上述)条件|符合(?:以下|下列|上述)条件|根据(?:以下|下列)线索|"
    r"线索[:：]",
    re.I,
)
# 题干用编号逐条给线索（1. ... 2. ... / 1、... 2、...）也算多线索题
NUMBERED_CLUES_RE = re.compile(
    r"(?:^|\n)\s*(?:1|一)[.、)）]\s*[^\n]{8,}\n\s*(?:2|二)[.、)）]\s*[^\n]{4,}"
)

# 时点快照型问题：题干带「截至某日」，问的是会随时间变化的累计数/排名/占比。
ASOF_Q_RE = re.compile(r"(?:截至|截止到|截止至|截止|截至到)\s*(20\d{2})\s*[年\-/]")
SNAPSHOT_FIELD_RE = re.compile(
    r"回答数|回答了|回答过|共计回答|回答问题|粉丝|关注者|关注数|获赞|赞同|点赞|"
    r"收藏|关注量|阅读量|播放量|下载量|引用量|被引|排名|名次|上榜|榜单|"
    r"第几|多少[个人条项部家]|总数|累计|总共|一共|共有|现有|已有|达到|"
    r"用户数|会员数|注册数|发行量|销量|人口|人数|数量"
)

# ---------------------------------------------------------------- 题型口径
# 指定文档原文题：点名了「某机构发布的博客/报告/公告里某个比例/数字」。
PRIMARY_DOC_RE = re.compile(
    r"博客|报告中|报告里|公告中|公告里|白皮书中|论文中|官方.*(?:发布|公布)|"
    r"发布的.*(?:博客|文章|报告|声明)",
    re.I,
)
# 日期角色区分：题干点名要「实际举行/举办日期」并提醒区别于「通知/发布日期」。
EVENT_DATE_RE = re.compile(
    r"实际举行|实际举办|举行日期|举办日期|召开日期|区别于.*日期|区分.*(?:发布|通知).*日期|"
    r"不是.*发布日期|通知发布日期和报告日期",
    re.I,
)
# 溯源/首创类问题：「最早提出者/首创者/原始出处」。
ATTRIBUTION_Q_RE = re.compile(
    r"最早提出|首次提出|最早由谁|最早是谁|首创者|原创者|原始出处|出处是谁|是谁提出"
)
# 公司财报科目与披露文档：两个都命中才算财报题（触发公告预取/口径提示）。
FIN_ITEM_RE = re.compile(
    r"开支|開支|费用|費用|支出|成本|营收|營收|营业收入|營業收入|收入|净利润|淨利潤"
    r"|利润|利潤|毛利|亏损|虧損|研发|研發|销售|銷售|现金流|現金流|资产|資產|负债|負債"
)
FIN_DOC_RE = re.compile(
    r"业绩|業績|年报|年報|中报|中報|季报|季報|公告|财报|財報|上市|招股|港股|港交所|股份代号|股票代码"
)

# ---------------------------------------------------------------- 字段与入口
# 题干在问「数值」的通用信号：出现这些词就要求答案里必须有数字。
WANTS_NUMBER_RE = re.compile(
    r"多少|几[个项条位次种家所张名]|金额|数量|总数|总额|占比|百分比|排名|第几|多大|多长|多高|多重|几年|几月"
)
# 题目在问「学历/学校/身份/年级」这类要落到具体值的字段。
WANTS_IDENTITY_RE = re.compile(r"学历|就读|毕业|学校|大学|几年级|什么专业|身份|出生|籍贯")
# 题干问主页字段/年龄/所在地 → 自动跟读账号主页入口。
# 「报考年龄/年龄要求」是表格列名或招考条件，不是在问某个人的年龄，必须排除，
# 否则表格题会被误注入主页口径、还可能触发无用的主页跟读。
HOME_QUERY_RE = re.compile(
    r"主页|个人主页|账号主页|主页公开|主页显示|所在地|籍贯|"
    r"(?<!公司)(?<!项目)(?<!产品)简介|签名|IP属地|"
    r"(?<!报考)(?<!报名)(?<!招聘)年龄(?!要求|限制|范围|条件|在|至|[:：\d])"
)
# 题干问更新/历史/日期/来源 → 自动跟读更新日志/历史记录入口。
UPDATE_QUERY_RE = re.compile(r"更新|修改|修订|变更|历史|日志|记录|来源|日期|版本|何时|什么时候")
# 指定来源题：题干点名了要去某官网/主页/频道/账号查（含 @handle）。
SPECIFIED_SOURCE_RE = re.compile(
    r"官网|官方网站|官方博客|官方账号|个人主页|主页|视频页|频道|博客|博主|大\s*V|"
    r"账号|简介页|资料页",
    re.I,
)
HANDLE_RE = re.compile(r"@([A-Za-z0-9_.]{3,})")
# 指定数据源题：题干点名某个网站/数据库/官方统计表（含 "Using https://..."、"Use xxx.org data"）。
DATA_SOURCE_RE = re.compile(
    r"using\s+(?:the\s+)?https?://|use\s+[\w.-]+\.(?:org|com|gov|net|edu|io)\b|"
    r"according to .{0,60}(?:bureau|census|agency|website|database|tables?|statistics)|"
    r"使用.{0,14}(?:网站|平台|数据库|官网|官网数据)|根据.{0,14}(?:网站|平台|数据库|官网)",
    re.I,
)

# ---------------------------------------------------------------- 长答案形态
# 输出整张表格 / 完整清单的题型：答案本身是一张 Markdown 表或多行枚举，
# 不能压成一句 80 字结论，也不能按分号/换行重排（那样会把表格挤成一行）。
TABLE_OUTPUT_RE = re.compile(
    r"表格|表格式|列成表|markdown\s*table|table\s*(?:format|with\s+columns)|"
    r"one\s+markdown\s+table|columns?,?\s*in\s+order|列名|一整个\s*markdown|"
    r"markdown\s*表格|以.{0,20}表格",
    re.I,
)
# 「正文第 6 项列出的日期」这类句中出现的「列出」只是在指代某个条目，
# 不是要求把结果列成清单；只有明确的穷尽/逐条/列表输出措辞才算清单题。
LIST_OUTPUT_RE = re.compile(
    r"逐一列出|全量列出|全部列出|完整列出|逐条列出|分别列出|罗列|"
    r"列出(?:所有|全部|以下|这[些个]|这\s*\d+\s*[个家项条所]|各[个项条]|每一?[个项条家])|"
    r"(?:所有|全部|完整|全量|逐一|逐条).{0,8}(?:名单|列表|清单|条目)|"
    r"(?:输出|整理成|生成|给出).{0,6}(?:清单|列表)|完整清单|"
    r"\blist\s+(?:these|those|the|all|every)\b|\blist\s+all\b|\bfor each\b|"
    r"\bin descending order\b|\balphabetically\b",
    re.I,
)
# 明确要求「穷尽/逐条」的清单强度词：命中才把清单题判为长答案（多行输出）。
LIST_COMPLETE_RE = re.compile(
    r"逐一|全量|全部|所有|完整|逐条|分别|每一?[个项条家]|各[个项条家]|"
    r"\bfor each\b|\ball\b|\bevery\b|\balphabetically\b|\bdescending\b|\beach\b",
    re.I,
)
# 题干带了明确的结构化输出要求（表头/列名/代码块/一整个表格）。
STRUCTURED_OUTPUT_RE = re.compile(
    r"表格|一整个\s*markdown|output\s+format\s+is|输出格式为|```|"
    r"columns?,?\s*in\s+order|列名",
    re.I,
)


# ---------------------------------------------------------------- 判断入口
def wants_table(query: str) -> bool:
    """题干是否要求输出 Markdown 表格。"""
    return bool(TABLE_OUTPUT_RE.search(query or ""))


def wants_long_answer(query: str) -> bool:
    """答案是否为整张表格 / 完整清单（需保留多行格式，不能压成一句短答）。"""
    text = query or ""
    if TABLE_OUTPUT_RE.search(text):
        return True
    if not LIST_OUTPUT_RE.search(text):
        return False
    # 结构化输出要求 + 列表措辞，或明确的穷尽/逐条清单要求，才是长清单；
    # 普通短问句里顺带出现的「列出」不再触发长答案预算。
    if STRUCTURED_OUTPUT_RE.search(text):
        return True
    return bool(LIST_COMPLETE_RE.search(text))


def wants_image(query: str) -> bool:
    """题干是否依赖图内信息（示意图/图表/截图…）。"""
    return bool(IMAGE_DEPENDENT_RE.search(query or ""))


def wants_list(query: str) -> bool:
    """题干是否要求列表/归档页逐条核对或榜单统计。"""
    return bool(LIST_DEPENDENT_RE.search(query or ""))


def wants_extreme(query: str) -> bool:
    """题干是否在问「最高赞/最高播放/排名第一」那一条具体条目。"""
    return bool(EXTREME_ITEM_RE.search(query or ""))


def wants_domain(query: str) -> bool:
    """题干是否在问「涉及什么领域」。"""
    return bool(DOMAIN_QUERY_RE.search(query or ""))


def wants_snapshot(query: str) -> bool:
    """题干是否「截止某日 + 时点快照字段」（回答数/粉丝/排名/累计…）。"""
    text = query or ""
    if not ASOF_Q_RE.search(text):
        return False
    rest = ASOF_Q_RE.sub(" ", text)
    return bool(SNAPSHOT_FIELD_RE.search(rest))


def wants_finance(query: str) -> bool:
    """题干是否在问某公司财报科目/披露公告。"""
    text = query or ""
    return bool(FIN_ITEM_RE.search(text) and FIN_DOC_RE.search(text))


def wants_attribution(query: str) -> bool:
    """题干是否在问最早提出者/首创者/原始出处。"""
    return bool(ATTRIBUTION_Q_RE.search(query or ""))


def wants_primary_doc(query: str) -> bool:
    """题干是否点名了某机构博客/报告/公告里的内容。"""
    return bool(PRIMARY_DOC_RE.search(query or ""))


def wants_event_date(query: str) -> bool:
    """题干是否要求区分通知发布日期与实际举行/举办日期。"""
    return bool(EVENT_DATE_RE.search(query or ""))


def wants_number(query: str) -> bool:
    """题干是否在问数量/金额/比例等数值。"""
    return bool(WANTS_NUMBER_RE.search(query or ""))


def wants_identity(query: str) -> bool:
    """题干是否在问学历/学校/身份类字段。"""
    return bool(WANTS_IDENTITY_RE.search(query or ""))


def wants_profile(query: str) -> bool:
    """题干是否在问主页/年龄/所在地等个人资料字段。"""
    return bool(HOME_QUERY_RE.search(query or ""))


def wants_update(query: str) -> bool:
    """题干是否在问更新/历史/日期/来源等需要跟读日志的字段。"""
    return bool(UPDATE_QUERY_RE.search(query or ""))


def wants_specified_source(query: str) -> bool:
    """题干是否点名了官网/主页/频道/账号等指定来源。"""
    text = query or ""
    return bool(SPECIFIED_SOURCE_RE.search(text) or HANDLE_RE.search(text))


def wants_data_source(query: str) -> bool:
    """题干是否点名了某个网站/数据库/统计表作为数据来源。"""
    return bool(DATA_SOURCE_RE.search(query or ""))


def wants_riddle(query: str) -> bool:
    """题干是否用多条线索/编号条件描述一个待定实体（多线索排除题）。"""
    text = query or ""
    if RIDDLE_RE.search(text):
        return True
    return bool(NUMBERED_CLUES_RE.search(text))
