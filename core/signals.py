"""core.signals：题干形态信号（纯规则、无实体、全层共享，只用标准库）。

agent / web_fetch / web_search 对「题干在问什么」的判断必须一致：
同一句「共多少条」如果在 agent 层算列表统计、在抓取层不算，钩子与提示就会错位；
过去两层各存一份同样的正则，改一处漏一处。这里统一收口，调用方只做别名引用。

约束：只放与具体题目、站点、人名、机构无关的「问句形状」判断。
core 不依赖 plugins，plugins 可以 import 本模块。
"""

from __future__ import annotations

import re

# 图内数据题：结论来自页面配图上的数字/标注，正文抓取不能替代看图。
IMAGE_DEPENDENT_RE = re.compile(
    r"示意图|折线图|曲线图|柱状图|图表|图中|图上|图片中|截图|插图|图像", re.I
)
# 列表/统计题：答案来自列表页逐条计数或榜单条目，不是某一条新闻摘要。
LIST_DEPENDENT_RE = re.compile(
    r"统计|共\s*\d*\s*多少条|多少条|哪些.*通知|列表|目录下|发布.*期间|"
    r"互动榜|榜单|排行榜|排名第一|粉丝榜",
    re.I,
)
# 极值定位题：答案来自「最高赞/最高播放」那一条具体条目的内容。
EXTREME_ITEM_RE = re.compile(
    r"获赞最高|点赞最多|播放量最高|播放最多|观看最多|热度最高|最受欢迎|"
    r"最高赞|最多赞|赞最多|排名第一的(?:回答|视频|作品|帖子)",
    re.I,
)

# 时点快照型问题：题干带「截至某日」，问的是会随时间变化的累计数/排名/占比。
ASOF_Q_RE = re.compile(r"(?:截至|截止到|截止至|截止|截至到)\s*(20\d{2})\s*[年\-/]")
SNAPSHOT_FIELD_RE = re.compile(
    r"回答数|回答了|回答过|共计回答|回答问题|粉丝|关注者|关注数|获赞|赞同|点赞|"
    r"收藏|关注量|阅读量|播放量|下载量|引用量|被引|排名|名次|上榜|榜单|"
    r"第几|多少[个人条项部家]|总数|累计|总共|一共|共有|现有|已有|达到|"
    r"用户数|会员数|注册数|发行量|销量|人口|人数|数量"
)


def wants_image(query: str) -> bool:
    """题干是否依赖图内信息（示意图/图表/截图…）。"""
    return bool(IMAGE_DEPENDENT_RE.search(query or ""))


def wants_list(query: str) -> bool:
    """题干是否要求列表/归档页逐条核对或榜单统计。"""
    return bool(LIST_DEPENDENT_RE.search(query or ""))


def wants_extreme(query: str) -> bool:
    """题干是否在问「最高赞/最高播放/排名第一」那一条具体条目。"""
    return bool(EXTREME_ITEM_RE.search(query or ""))


def wants_snapshot(query: str) -> bool:
    """题干是否「截止某日 + 时点快照字段」（回答数/粉丝/排名/累计…）。"""
    text = query or ""
    if not ASOF_Q_RE.search(text):
        return False
    rest = ASOF_Q_RE.sub(" ", text)
    return bool(SNAPSHOT_FIELD_RE.search(rest))
