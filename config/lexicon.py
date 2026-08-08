# -*- coding: utf-8 -*-
"""PM Radar — 词典。

所有词表中英混排，因为信源本身中英混杂。匹配统一在小写化后的文本上做，
中文不做分词（用子串命中 + 字符 n-gram），英文用词边界正则。
"""
from __future__ import annotations

# ===========================================================================
# 1. PM 相关性词典（pm_relevance 维度）
#    分组赋权：core 权重最高，因为这些词出现基本等同于"这篇是给 PM 看的"
# ===========================================================================

PM_LEXICON: dict[str, tuple[float, list[str]]] = {
    # 组名: (组权重, 词表)
    "core_pm": (1.0, [
        "产品经理", "产品负责人", "product manager", "产品设计", "产品策略",
        "product strategy", "product management", "需求文档", "prd", "产品规划",
        "roadmap", "路线图", "产品定义", "产品思维", "产品方法论",
    ]),
    "discovery": (0.9, [
        "用户研究", "用户访谈", "user research", "user interview", "需求挖掘",
        "jobs to be done", "jtbd", "用户画像", "persona", "痛点", "pain point",
        "可用性测试", "usability", "问题定义", "discovery",
    ]),
    "growth": (0.9, [
        "增长", "growth", "留存", "retention", "转化率", "conversion",
        "获客", "acquisition", "激活", "activation", "拉新", "裂变",
        "north star", "北极星指标", "aarrr", "漏斗", "funnel", "churn", "流失",
        "ltv", "cac", "回流", "复购",
    ]),
    "pmf_strategy": (1.0, [
        "pmf", "product market fit", "产品市场匹配", "商业模式", "business model",
        "护城河", "moat", "竞争壁垒", "差异化", "differentiation", "定位",
        "positioning", "go to market", "gtm", "市场进入", "第二曲线",
    ]),
    "pricing": (0.95, [
        "定价", "pricing", "付费墙", "订阅", "subscription", "免费增值",
        "freemium", "客单价", "arpu", "变现", "monetization", "计费", "billing",
        "seat based", "usage based", "按量计费", "价格锚定",
    ]),
    "metrics": (0.85, [
        "指标体系", "metrics", "数据驱动", "data driven", "ab 测试", "a/b test",
        "abtest", "实验平台", "experimentation", "北极星", "okr", "kpi",
        "dau", "mau", "留存曲线", "cohort", "同期群", "统计显著",
    ]),
    "ai_product": (1.0, [
        "ai 产品", "ai product", "agent", "智能体", "copilot", "工作流",
        "workflow", "prompt", "提示词", "上下文工程", "context engineering",
        "rag", "检索增强", "微调", "fine-tune", "评测", "eval", "benchmark",
        "幻觉", "hallucination", "多模态", "multimodal", "推理模型", "reasoning",
        "tool use", "工具调用", "mcp", "function calling", "token 成本",
        "推理成本", "模型选型", "护栏", "guardrail", "人机协同", "human in the loop",
    ]),
    "design_delivery": (0.7, [
        "交互设计", "用户体验", "ux", "ui", "原型", "prototype", "设计系统",
        "design system", "灰度发布", "feature flag", "迭代", "敏捷", "agile",
        "scrum", "冲刺", "sprint", "技术债", "上线", "发布策略",
    ]),
    "org_career": (0.6, [
        "跨部门", "stakeholder", "利益相关", "向上管理", "团队协作",
        "产品团队", "汇报", "职级", "面试", "career", "晋升", "组织架构",
    ]),
}

# 标题命中的加成倍数（标题里出现 = 这篇就是讲这个的）
PM_TITLE_BOOST = 2.0


# ===========================================================================
# 2. AI / 非AI 分道（lane 分类）
# ===========================================================================

AI_TERMS = [
    "ai", "人工智能", "大模型", "llm", "gpt", "claude", "gemini", "deepseek",
    "qwen", "通义", "文心", "kimi", "豆包", "llama", "mistral", "grok",
    "openai", "anthropic", "deepmind", "hugging face", "huggingface",
    "机器学习", "machine learning", "深度学习", "deep learning", "神经网络",
    "transformer", "扩散模型", "diffusion", "agent", "智能体", "copilot",
    "prompt", "提示词", "rag", "微调", "fine-tun", "推理模型", "多模态",
    "生成式", "generative", "aigc", "gpu", "算力", "英伟达", "nvidia",
    "sora", "midjourney", "stable diffusion", "语音合成", "tts", "asr",
    "具身智能", "机器人", "robotics", "自动驾驶", "agi", "对齐", "alignment",
]

# 命中这些说明是纯商业/消费/电商，即使句子里捎带提了 AI
BIZ_TERMS = [
    "电商", "零售", "消费", "供应链", "物流", "品牌", "营销", "广告投放",
    "私域", "直播带货", "门店", "餐饮", "新茶饮", "地产", "汽车销量",
    "ipo", "财报", "融资", "并购", "上市", "股价", "estate", "retail",
    "e-commerce", "supply chain", "consumer", "advertising", "brand",
]


# ===========================================================================
# 3. 论证连接词 —— 6 个语义桶（argument_structure 维度）
#    计"桶覆盖率"而非词频：一篇文章把 6 类逻辑关系都用上了，说明论证是立体的；
#    只会堆"然后、然后、然后"的，桶覆盖率就低。
# ===========================================================================

CONNECTIVE_BUCKETS: dict[str, list[str]] = {
    "causal": [  # 因果
        "因此", "所以", "因为", "由于", "其原因在于", "根源在于", "导致",
        "造成", "使得", "之所以", "therefore", "thus", "hence", "because",
        "consequently", "as a result", "due to", "leads to",
    ],
    "contrast": [  # 转折 / 对立
        "然而", "但是", "不过", "相反", "与此相反", "反而", "尽管", "虽然",
        "另一方面", "problem is", "however", "but", "yet", "nevertheless",
        "on the contrary", "whereas", "although", "in contrast",
    ],
    "concession_condition": [  # 让步 / 条件 / 边界
        "前提是", "除非", "只有当", "如果", "假如", "一旦", "在…情况下",
        "取决于", "视…而定", "诚然", "固然", "unless", "provided that",
        "if and only if", "depends on", "granted that", "admittedly",
    ],
    "elaboration": [  # 递进 / 展开
        "更进一步", "进一步说", "不仅如此", "更重要的是", "换言之", "也就是说",
        "具体来说", "举例来说", "例如", "比如", "furthermore", "moreover",
        "in other words", "specifically", "for instance", "that is to say",
    ],
    "comparison": [  # 类比 / 比较
        "相比之下", "类似地", "与之相似", "如同", "好比", "对标", "参照",
        "similarly", "likewise", "compared to", "by comparison", "just as",
        "analogous to",
    ],
    "conclusion": [  # 归纳 / 结论
        "综上", "总的来说", "归根结底", "本质上", "由此可见", "这意味着",
        "结论是", "简言之", "in sum", "to summarize", "ultimately",
        "this means", "the takeaway", "in conclusion", "bottom line",
    ],
}

# 论断句的标志（用于"主张-证据共现率"：论断附近有没有硬证据）
CLAIM_MARKERS = [
    "我认为", "我们认为", "本质上", "关键在于", "核心是", "问题在于",
    "真正的", "最重要的", "必须", "应该", "不可能", "一定会", "预计",
    "i think", "i believe", "the key is", "the point is", "matters most",
    "must", "should", "will likely", "argue that", "claim that",
]

# 硬证据的标志（数字、来源、具名案例）
EVIDENCE_PATTERNS = [
    r"\d+(?:\.\d+)?\s*%",                 # 百分比
    r"\d+(?:\.\d+)?\s*(?:亿|万|千万|百万|billion|million|bn|mn|k\b)",
    r"\$\s?\d", r"¥\s?\d", r"\d+\s*(?:美元|元|美金)",
    r"20[0-2]\d\s*年", r"\bQ[1-4]\b", r"\b20[0-2]\d\b",
    r"(?:根据|据|援引|引用|来源|数据显示|报告显示)",
    r"(?:according to|per |cited|source:|data shows|study found|research)",
    r"(?:同比|环比|yoy|mom)\s*(?:增长|下降|上升|减少)?",
]


# ===========================================================================
# 4. 抽象 / 机制词（thinking_depth 维度）
#    这些词是"在解释为什么"而不是"在描述发生了什么"的标志
# ===========================================================================

ABSTRACTION_TERMS = [
    "本质", "根本", "底层逻辑", "第一性原理", "机制", "机理", "结构性",
    "权衡", "取舍", "trade-off", "tradeoff", "边界条件", "适用范围",
    "反直觉", "悖论", "误区", "前提假设", "隐含假设", "因果链", "杠杆点",
    "范式", "paradigm", "框架", "framework", "模型", "抽象", "泛化",
    "路径依赖", "网络效应", "规模效应", "飞轮", "flywheel", "正反馈",
    "负和", "零和", "博弈", "激励相容", "代理问题", "信息不对称",
    "mechanism", "first principle", "underlying", "structural",
    "counterintuitive", "assumption", "leverage", "second-order",
]


# ===========================================================================
# 5. 领域实体桶（conceptual_breadth 维度）
#    跨桶数越多 = 拓展宽度越大（只谈技术 vs 技术+商业+组织三线打通）
# ===========================================================================

ENTITY_BUCKETS: dict[str, list[str]] = {
    "tech": [
        "模型", "算法", "架构", "api", "sdk", "推理", "训练", "参数", "显存",
        "延迟", "吞吐", "上下文", "向量", "数据库", "编译", "部署", "开源",
        "model", "algorithm", "architecture", "inference", "training",
        "latency", "throughput", "embedding", "开发者", "工程",
    ],
    "business": [
        "营收", "利润", "毛利", "估值", "融资", "收入", "成本", "定价",
        "市场份额", "增长率", "商业模式", "渠道", "客户", "续费", "签约",
        "revenue", "margin", "valuation", "funding", "arr", "mrr", "churn",
    ],
    "org": [
        "团队", "组织", "招聘", "裁员", "文化", "管理", "协作", "流程",
        "决策", "汇报", "岗位", "工程师", "设计师", "创始人", "ceo", "cto",
        "team", "hiring", "layoff", "culture", "leadership", "founder",
    ],
    "people": [
        "奥特曼", "altman", "马斯克", "musk", "黄仁勋", "huang", "扎克伯格",
        "zuckerberg", "皮查伊", "pichai", "李彦宏", "张一鸣", "王兴", "雷军",
        "amodei", "hassabis", "karpathy", "lecun", "hinton",
    ],
    "geo_policy": [
        "中国", "美国", "欧盟", "硅谷", "北京", "深圳", "新加坡", "日本",
        "监管", "合规", "法案", "政策", "出口管制", "隐私", "gdpr",
        "regulation", "policy", "compliance", "antitrust", "eu ai act",
    ],
    "data": [
        "数据集", "基准", "评测", "榜单", "样本", "标注", "指标", "统计",
        "实验", "对照组", "置信", "分布", "benchmark", "dataset", "eval",
        "baseline", "metric", "sample", "significance",
    ],
}


# ===========================================================================
# 6. 广告 / 软文识别（addetect.py）
# ===========================================================================

AD_HARD_DISCLOSURE = [
    "本文由", "赞助", "推广", "商业合作", "品牌合作", "广告", "特约",
    "sponsored", "paid partnership", "in partnership with", "advertorial",
    "promoted by", "本内容为商业推广",
]

AD_HARD_CTA = [
    "扫码", "扫描二维码", "长按识别", "添加微信", "加微信", "私信领取",
    "立即报名", "限时优惠", "优惠码", "折扣码", "点击领取", "免费领取",
    "名额有限", "立即购买", "下单立减", "点击下方", "戳这里", "阅读原文购买",
    # 中文内容站最常见的漏斗形态是社群招募，不是直接卖货。漏掉这一类
    # 会让「运营达人火热招募中！免费进群」这种纯引流帖畅通无阻。
    "免费进群", "进群交流", "免费社群", "加入社群", "火热招募", "招募中",
    "扫码进群", "入群", "关注公众号回复", "回复关键词",
    "sign up now", "limited time", "promo code", "buy now", "claim your",
    "book a demo", "get started free", "join our community", "join the group",
]

AD_SOFT = [
    "行业领先", "首屈一指", "遥遥领先", "颠覆性", "革命性", "重磅发布",
    "强势登陆", "全面赋能", "一站式解决方案", "完美解决", "无缝",
    "game changer", "industry leading", "best in class", "revolutionary",
    "seamless", "one stop",
]


# ===========================================================================
# 7. 标题党（噪音惩罚）
# ===========================================================================

CLICKBAIT_PATTERNS = [
    r"^\s*震惊", r"^\s*重磅", r"竟然", r"你绝对想不到", r"不看后悔",
    r"速看", r"火了[!！]?$", r"炸了[!！]?$", r"[!！]{2,}", r"^\s*突发",
    r"太.{0,4}了[!！]$", r"这.{0,6}才是",
    r"you won'?t believe", r"shocking", r"this one trick", r"\bmust see\b",
]


# ===========================================================================
# 8. 长青 / 方法论（evergreen 维度）
# ===========================================================================

EVERGREEN_TERMS = [
    "方法论", "框架", "体系", "指南", "完全指南", "手册", "清单", "checklist",
    "最佳实践", "best practice", "playbook", "原则", "principles", "心法",
    "复盘", "沉淀", "通用", "普适", "长期", "趋势", "演进", "发展规律",
    "入门", "进阶", "系统性", "全景", "综述", "how to", "guide", "framework",
    "lessons", "what i learned", "the complete", "deep dive",
]

# 强时效锚点：出现这些说明是即时新闻，长青价值低
TIMELINESS_ANCHORS = [
    "今天", "昨天", "今日", "昨日", "刚刚", "本周", "上周", "今晨", "凌晨",
    "最新消息", "刚发布", "现已上线", "今起", "即日起",
    "today", "yesterday", "this week", "just announced", "breaking",
    "moments ago", "now available",
]


# ===========================================================================
# 8b. 笼统页识别（score.py 硬剔除）
# ===========================================================================
# 用户原话："包含很多网站上的笼统文章（广告或介绍网页、基础概念），没有筛选
# 最新更新、最有价值的文章"。典型样本：
#   airtable.com/articles/what-is-product-management —— 常驻 SEO 落地页，
#   没有发布日期、没有具体数字、没有时间指代，却因为版面权重排到第一档第一位。
#
# 关键：URL 命中只是**嫌疑**，不是判决。语料里 38 篇 URL 含 guide/what-is，
# 其中 Simon Willison《An opinionated guide to using AI》、Aakash Gupta
# 《PM guide to AI design》、Product Compass《Claude Code guide》都是真干货。
# 所以 URL 必须叠加「标题是纯品类词」或「正文既无时间指代又无具体数字」
# 才构成剔除，见 score.py:generic_page。

# 强 URL：这些路径本身就是判决。没人把一篇当天的深度分析发在
# /what-is-xxx 或 /glossary 下面 —— 那是 SEO 常驻落地页的地址。
GENERIC_URL_STRONG = [
    r"/glossary\b", r"/wiki/", r"/definitions?/", r"/pricing/?$",
    r"/about(-us)?/?$", r"/academy/", r"/101/?$", r"/basics/?$",
]

# 中等 URL：/what-is-xxx 大多数时候是词条页，但也有例外 ——
# Product School《What Is an AI Builder? The New Role Reshaping How Products
# Get Built》住在 /what-is-an-ai-builder 下，却是一篇角色趋势文章。
# 判据：标题除了"定义"之外还带不带主张。带，就是文章；不带，就是词条。
GENERIC_URL_MEDIUM = [
    r"/what-is[-/]", r"/what-are[-/]", r"/product-fundamentals/",
]

# 弱 URL：只是嫌疑。Simon Willison《An opinionated guide to using AI》、
# Product Compass《Claude Code for Beginners: A Complete Guide》都住在这类路径下，
# 而它们是真干货。必须再叠加「标题是纯品类词」或「无时间指代且无具体数字」。
GENERIC_URL_WEAK = [
    r"ultimate-guide", r"complete-guide", r"definitive-guide",
    r"beginners?-guide", r"/templates?/?$", r"/resources?/?$",
]

# 标题整体就是一个品类名词（可带 what is / 是什么 之类的壳），
# 说明它讲的是概念本身，不是某件正在发生的事。
# 刻意不收「详解 / 概念」：《Codex超级应用七项核心能力详解》是真文章，
# 收了就是误杀 —— 那两个词修饰的是具体对象，不是品类。
GENERIC_TITLE_PATTERNS = [
    r"^what\s+(is|are)\s+[\w\s\-/&]{2,42}\?",
    r"^(the\s+)?(ultimate|complete|definitive|beginner'?s?|essential)\s+guide\s+to\s+[\w\s\-/&]{2,42}$",
    r"^[\w\s\-/&]{2,42}\s+(101|basics|fundamentals|definition)$",
    r"^[一-鿿]{2,14}(是什么|入门指南|扫盲|基础知识)$",
    r"^(什么是|一文读懂|一文看懂|带你了解)[一-鿿\w]{2,24}$",
]

# 具体数字：出现「实打实的事实」的最低证据。百分比、金额、年份、版本号、
# 倍数、榜位。纯概念页几乎不会写这些。
CONCRETE_NUMBER_PATTERNS = [
    r"\d+(\.\d+)?\s?%", r"[$￥€£]\s?\d", r"\b(19|20)\d{2}\b",
    r"\d+(\.\d+)?\s?(亿|万|千万|百万|billion|million|bn|k\b)",
    r"\bv?\d+\.\d+\b", r"\d+(\.\d+)?\s?(倍|x\b)", r"第\s?\d+",
    r"\d+\s?(月|日|年)", r"\d+\s?(ms|s|分钟|小时|天|周|个月)",
]


# ===========================================================================
# 8c. 体裁判定（score.py）——看内容不看篇幅
# ===========================================================================
# 用户原话："新闻体裁的信源被纳入长文，而包含讨论的深度长文被纳入新闻，
# 不应该只从篇幅判断，要从内容区分"。实例：36氪《氪星晚报》2061 词被放进洞见
# 第二档，Product Coalition 的播客深访被放进新闻。
# 判据：作者在"讲道理"还是在"报事实"。

# 长文信号：论证связ接、第一人称判断、方法论、取舍对比
GENRE_ESSAY_SIGNALS = {
    "argument": [
        "因此", "所以", "然而", "但问题是", "问题在于", "关键在于", "本质上",
        "换句话说", "也就是说", "反过来说", "相比之下", "一方面", "另一方面",
        "更重要的是", "值得注意的是", "这意味着", "原因在于", "归根结底",
        "however", "therefore", "in other words", "the key is", "that means",
        "on the other hand", "more importantly", "which is why", "the reason",
    ],
    "stance": [
        "我认为", "我觉得", "在我看来", "我的判断", "我们发现", "我想说",
        "依我看", "个人认为", "笔者认为", "别误会", "说白了", "坦白说",
        "i think", "i believe", "in my view", "we found", "my take",
        "let me", "here's the thing", "to be clear",
    ],
    "method": [
        "框架", "方法论", "三步", "四个维度", "五个方面", "核心逻辑", "拆解",
        "复盘", "启示", "落地路径", "打法", "范式", "第一性", "底层逻辑",
        "framework", "playbook", "lessons", "principles", "how to think",
        "step by step", "mental model", "takeaways",
    ],
    "tradeoff": [
        "取舍", "权衡", "代价", "成本与收益", "优劣", "利弊", "两难", "边界",
        "误区", "陷阱", "反例", "但代价是", "trade-off", "tradeoff",
        "the cost of", "downside", "pitfall", "caveat",
    ],
}

# 新闻信号：只在陈述"发生了什么"
GENRE_NEWS_SIGNALS = [
    "宣布", "发布", "推出", "上线", "正式开源", "官宣", "获悉", "据悉", "日前",
    "近日", "今日", "完成融资", "融资", "收购", "并购", "任命", "离职", "加盟",
    "公告", "声明", "通报", "回应称", "消息人士",
    "announced", "unveiled", "launches", "launched", "releases", "released",
    "raises", "acquires", "acquired", "appoints", "steps down", "according to",
]

# 聚合稿：标题就写明是一堆条目的合集，永远不该进洞见
GENRE_ROUNDUP_TITLE = [
    "晚报", "早报", "日报", "快讯", "简讯", "早鸟报", "盘点",
    "汇总", "速递", "要闻", "十条", "条要点", "roundup", "weekly digest",
    "this week in", "daily digest", "news brief",
]

# 「一周」「本周」单独拿出来：它们既是聚合稿标记（一周热点、本周盘点），
# 也是普通的时间状语。裸词匹配会误伤——实测
# 《一周以后，我想我终于可以来聊聊Seedance 2.5了。》被判成聚合稿，
# 于是一篇 3497 字的深度长文被塞进了新闻位。
# 只有跟在「汇总/盘点/热点」这类词旁边才算标记。
GENRE_ROUNDUP_WEEK = [
    "一周热点", "一周盘点", "一周汇总", "一周要闻", "一周速递", "一周精选",
    "一周综述", "一周回顾", "一周资讯", "一周大事",
    "本周热点", "本周盘点", "本周汇总", "本周要闻", "本周精选", "本周综述",
    "本周回顾", "本周资讯", "本周大事",
]

# URL 层面就能确定是快讯的
GENRE_NEWS_URL = [
    r"/newsflashes?/", r"/bulletindetail/", r"/flash/", r"/newsflash",
    r"/live/", r"/kuaixun",
]


# ===========================================================================
# 8d. 非 AI 题材白名单 / 黑名单（score.py，只作用于 lane='biz'）
# ===========================================================================
# 用户原话："非AI体裁选题有偏，应该聚焦互联网、科技、快消，不应该包含
# 金融、投资、生活、房价等内容（36氪、虎嗅等黄金信源也不行）"。
# 实测 2026-08-01：新闻的非 AI 那 10 条全是 A 股公告。
# DENY 优先于 ALLOW —— 命中黑名单直接出局，不管它同时命中多少白名单词。

# 只放具体到能定领域的词。刻意剔掉「管理」「组织」「增长」「团队」「平台」——
# 实测它们把《住房公积金缴存覆盖面扩大》《无锡上半年新签约产业项目78个》
# 都放了进来。拉丁词按词边界匹配，否则 "AR" 会在 Vacation 里命中。
BIZ_ALLOW = {
    # 刻意不收「公众号」：它是中文网页页脚的通用套话（"关注公众号"），
    # 实测让《无锡上半年新签约产业项目78个》和一条书名条目都过了闸。
    "互联网": ["互联网", "社交产品", "短视频", "直播平台", "小程序",
               "内容平台", "用户留存", "日活", "月活", "订阅制", "会员体系",
               "推荐算法", "信息流", "社区产品", "超级App",
               # 实测补：《彻底泛滥的骚扰电话》原本无处归类
               "骚扰电话", "电话营销", "短信", "隐私", "个人信息"],
    "科技": ["芯片", "半导体", "算力", "数据中心", "云计算", "操作系统", "开源",
             "机器人", "自动驾驶", "智能座舱", "开发者", "技术架构",
             "基础设施", "智能手机", "可穿戴", "服务器", "光刻",
             # 实测补：《卖水、做衣服的老板杀入动力电池产业链》原本无处归类
             "产业链", "动力电池", "新能源", "制造业", "代工", "封装",
             # 实测补：《彻底泛滥的骚扰电话》原本无处归类
             "运营商", "电信", "通信", "宽带", "基站"],
    "快消": ["快消", "消费品", "饮料", "食品", "餐饮", "茶饮", "咖啡", "美妆",
             "护肤", "服饰", "潮牌", "门店", "连锁", "加盟", "供应链", "渠道",
             "新消费", "线下零售", "白酒", "零食"],
    "电商": ["电商", "跨境", "出海", "直播带货", "履约", "仓储", "商家",
             "客单价", "复购", "拼多多", "淘宝", "京东", "抖音"],
    "内容娱乐": ["短剧", "影视", "游戏", "动画", "版权", "票房", "综艺",
                 "音乐", "播客", "创作者", "MCN", "网红",
                 # 实测补：《奈飞拟斥资2亿美元获得女足世界杯转播权》
                 "转播权", "流媒体", "奈飞", "Netflix", "赛事", "体育",
                 "订阅用户", "内容成本"],
    "商业方法论": ["商业模式", "护城河", "竞争格局", "产品经理", "领导力",
                   "定价策略", "增长飞轮", "组织架构", "绩效体系",
                   "business model", "leadership", "moat", "product-market fit"],
}

# 大小写不敏感、需要词边界的拉丁缩写
BIZ_ALLOW_TOKENS = ["dau", "mau", "gmv", "saas", "api", "ar", "vr", "xr", "ip",
                    "arr", "ltv", "cac", "b2b", "b2c", "dtc"]

# 关键词白名单永远列不全：《Meta 为 WhatsApp 网页版推出通话功能》一个 ALLOW 词
# 都不命中，却是不折不扣的互联网新闻。所以信源本身就是科技/互联网媒体时，
# 视同命中白名单——出处已经把领域说清楚了，不必再让标题复述一遍。
# 只有「窄口径」科技/产品媒体才能靠出处直接放行 —— 它们不写别的。
# 36氪/虎嗅/鸟哥笔记是宽口径商业日报，什么都登（风电、公积金、机场进出口），
# 出处证明不了领域，仍然要命中一个具体的题材词。
BIZ_TECH_SOURCES = {
    "woshipm", "techcrunch_ai", "theverge_ai", "stratechery", "intercom",
    "productcompass", "aakashg", "productcoalition", "mindtheproduct",
    "productschool", "productboard", "productplan", "lennys", "hbr_ideacast",
    "latentspace", "simonwillison", "oneusefulthing", "interconnects",
    "importai", "the_decoder",
}

# 命中即出局。刻意用强标记而不是"金融""投资"这种泛词——
# 《AI 创业公司融资数千万》该留下，《贝肯能源控股股东变更》该走。
BIZ_DENY = [
    # 股票 / 证券
    "股价", "股票", "复牌", "停牌", "涨停", "跌停", "ST", "退市", "定增",
    "募资", "控股股东", "实际控制人变更", "减持", "增持", "回购股份",
    "异常波动", "风险警示", "证监会", "交易所", "深交所", "上交所", "港交所",
    "A股", "港股", "美股", "中概股", "科创板", "创业板", "新股", "IPO 定价",
    "券商", "基金", "私募", "债券", "期货", "期权", "外汇", "汇率",
    # 财报数字本身
    "净利润", "营收同比", "每股收益", "毛利率同比", "季度财报", "业绩预告",
    "盈利预警", "分红", "派息",
    # 宏观 / 房产
    "GDP", "CPI", "PPI", "央行", "加息", "降息", "降准", "货币政策", "财政政策",
    "楼市", "房价", "房地产", "楼盘", "土拍", "住宅成交", "二手房",
    # 生活方式
    "养生馆", "养生保健", "健身房", "减肥", "星座", "旅游攻略", "美食探店", "亲子", "育儿",
    "婚恋", "彩票", "钓鱼",
    # 政务 / 民生 / 传统工业 —— 36氪 每天登一堆，跟 AI 产品经理无关
    "公积金", "社保", "医保", "养老金", "落户", "户籍", "招商引资",
    "签约项目", "签约金额", "招商", "产业园", "进出口总额", "开工仪式",
    "揭牌", "座谈会", "调研组", "重点项目", "营商环境",
    "风电项目", "光伏电站", "核电", "石化", "钢铁", "水泥", "矿产",
]


# ===========================================================================
# 9. 付费墙提示（paywall.py）
# ===========================================================================

PAYWALL_MARKERS = [
    "subscribe to continue", "subscribers only", "this post is for paid",
    "become a paid subscriber", "members only", "sign in to read",
    "continue reading with a subscription", "unlock full access",
    "会员专享", "订阅后可阅读", "付费阅读", "开通会员", "登录后查看全文",
    "剩余内容需付费", "本文为付费内容",
]


# ===========================================================================
# 10. 停用词（MATTR / IDF 用；只需过滤高频功能词，不求完备）
# ===========================================================================

STOPWORDS_ZH = set("""
的 了 和 是 在 有 就 都 而 及 与 或 一个 我们 你们 他们 它 这 那 这个 那个
不 也 很 更 最 被 把 让 给 对 从 到 为 以 于 之 其 者 上 下 中 后 前 内 外
一 二 三 会 能 可以 可能 需要 应该 已经 还 又 再 就是 但是 因为 所以 如果
什么 怎么 为什么 怎样 如何 没有 不是 就会 这样 那样 时候 目前 现在 通过
进行 实现 提供 包括 相关 方面 问题 情况 方式 方法 内容 表示 认为 指出
""".split())

STOPWORDS_EN = set("""
the a an and or but if then than that this these those of in on at to for
from by with without as is are was were be been being have has had do does
did will would can could should may might must not no nor so such it its
they them their we our you your he she his her i me my one two also more
most very much many some any all each other into out up down over under
about after before while when where which who whom what how why
""".split())

STOPWORDS = STOPWORDS_ZH | STOPWORDS_EN
