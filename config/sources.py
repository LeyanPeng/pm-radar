# -*- coding: utf-8 -*-
"""PM Radar — 信源注册表。

分层（决定 source_authority 基线，见 settings.json:source_tier_scores）：
  S 1.00  微信公众号白名单（数字生命卡兹克 / 36氪 / 虎嗅 / 鸟哥笔记）—— auto_pass
  A 0.75  用户指定的全部链接
  B 0.45  补充的优质信源
  C 0.20  其余偶然抓到的源（兜底）

adapter 取值：
  rss        标准 RSS/Atom（xml.etree 解析）
  jsonfeed   JSON Feed
  aihot_v1   aihot /api/v1 专用适配器
  html       站点专属 HTML 抓取器（见 adapters/html_site.py）
  cdp        需要 web-access CDP 浏览器（知乎 / 公众号真实推文）

lane_hint 只是先验；真实 lane 由 collect 阶段按 AI 关键词分类决定。
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Source:
    key: str
    name: str
    tier: str                 # S | A | B | C
    adapter: str              # rss | jsonfeed | aihot_v1 | html | cdp
    url: str
    lane_hint: str = "mixed"  # ai | biz | mixed
    homepage: str = ""
    site: str = ""            # html adapter 用的站点解析器名
    enabled: bool = True
    needs_permission: str = ""   # 非空 = 该源依赖某项权限，受阻时进 permission_issues
    notes: str = ""
    extra: dict = field(default_factory=dict)


# ---------------------------------------------------------------------------
# S 层：微信公众号白名单（最高权威，auto_pass）
# ---------------------------------------------------------------------------
# 公众号内容有三条获取路径，按可得性依次尝试：
#   1) aihot 池子里 source.name 含「公众号：<名字>」的条目（已实测存在）
#   2) 对应站点的官网 RSS / 抓取（36氪 / 虎嗅 / 鸟哥笔记）—— 见 A 层
#   3) web-access CDP 抓真实推文列表（settings.wechat.cdp_enabled 控制）
WECHAT_WHITELIST = ["数字生命卡兹克", "36氪", "虎嗅", "鸟哥笔记"]

# aihot 的 source.name 形如「公众号：数字生命卡兹克」；也容忍冒号变体
WECHAT_SOURCE_PREFIXES = ["公众号：", "公众号:", "微信公众号：", "微信公众号:"]

SOURCES: list[Source] = [
    # -- S: 公众号 CDP 路径（默认关闭，需用户开启）------------------------------
    Source(
        key="mp_khazix", name="公众号·数字生命卡兹克", tier="S", adapter="cdp",
        url="https://mp.weixin.qq.com/", lane_hint="ai", enabled=False,
        needs_permission="wechat_cdp",
        notes="需 settings.wechat.cdp_enabled=true + Chrome 登录态；关闭时由 aihot 路径兜底",
        extra={"account": "数字生命卡兹克"},
    ),
    Source(
        key="mp_36kr", name="公众号·36氪", tier="S", adapter="cdp",
        url="https://mp.weixin.qq.com/", lane_hint="biz", enabled=False,
        needs_permission="wechat_cdp", extra={"account": "36氪"},
    ),
    Source(
        key="mp_huxiu", name="公众号·虎嗅", tier="S", adapter="cdp",
        url="https://mp.weixin.qq.com/", lane_hint="biz", enabled=False,
        needs_permission="wechat_cdp", extra={"account": "虎嗅"},
    ),
    Source(
        key="mp_niaogebiji", name="公众号·鸟哥笔记", tier="S", adapter="cdp",
        url="https://mp.weixin.qq.com/", lane_hint="biz", enabled=False,
        needs_permission="wechat_cdp", extra={"account": "鸟哥笔记"},
    ),

    # -- S: 公众号镜像路径（默认开启，优先于 CDP）-------------------------------
    # 双路的第一路。RSSHub 镜像把 36氪/虎嗅 的推荐位内容以 RSS 交付，正文完整，
    # 不需要浏览器、不需要登录态、没有封号风险，所以永远先走这里，CDP 只是兜底。
    # 实测 2026-08-01：
    #   rsshub.rssforever.com/36kr/hot-list  → 200，134KB
    #   rsshub.rssforever.com/huxiu/article  → 200，343KB
    #   rsshub.app/*                          → 403（Cloudflare）
    #   */wechat/ce/*                         → 503（公众号通道整体不可用）
    # 镜像挂了不静默跳过：collect.py 会把它记进权限清单并提示可开 CDP 兜底。
    Source(
        key="36kr_hot", name="36氪·热榜（RSSHub 镜像）", tier="S",
        adapter="rss", url="https://rsshub.rssforever.com/36kr/hot-list",
        lane_hint="biz", homepage="https://www.36kr.com/hot-list/catalog",
        needs_permission="rsshub_mirror",
        extra={"account": "36氪", "mirror_of": "wechat", "fallback_cdp": "mp_36kr"},
        notes="公众号双路第一路。失败时降级到 36kr RSS + aihot，并写入权限清单",
    ),
    Source(
        key="huxiu_mirror", name="虎嗅·文章流（RSSHub 镜像）", tier="S",
        adapter="rss", url="https://rsshub.rssforever.com/huxiu/article",
        lane_hint="biz", homepage="https://www.huxiu.com/article/",
        needs_permission="rsshub_mirror",
        extra={"account": "虎嗅", "mirror_of": "wechat", "fallback_cdp": "mp_huxiu"},
        notes="补上 huxiu RSS 仅 8 条的窗口，且不受 /article/ 的阿里云 WAF 影响",
    ),

    # -- A: 用户指定信源 · 中文 -------------------------------------------------
    Source(
        key="36kr", name="36氪", tier="A", adapter="rss",
        url="https://www.36kr.com/feed", lane_hint="biz",
        homepage="https://www.36kr.com/", notes="实测 30 条/次，description 含较完整正文",
    ),
    Source(
        key="huxiu", name="虎嗅", tier="A", adapter="rss",
        url="https://rss.huxiu.com/", lane_hint="biz",
        homepage="https://www.huxiu.com/",
        notes="item 自带 viewCount（浏览量维度真实数据源）；窗口仅 8 条，靠 huxiu_home 补",
    ),
    Source(
        key="huxiu_home", name="虎嗅·版面位", tier="A", adapter="cdp",
        url="https://www.huxiu.com/article/", site="huxiu", lane_hint="biz",
        enabled=True, needs_permission="chrome_cdp",
        notes="实测 2026-07-30：/article/ 对 urllib 返回阿里云 WAF JS 挑战页"
              "（aliyun_waf_aa/bb meta + 指纹脚本），静态层不可达。我们不绕过 WAF。"
              "真实浏览器可自然通过 → 归为 CDP 源。"
              "2026-08-07 起真的接上了：scripts/cdp.py（零依赖 CDP 客户端）+ "
              "常驻 Chrome，实测取回 242KB 渲染后 DOM、12 条版面位，"
              "WAF 挑战页由浏览器自然执行通过——这是它设计上期望的路径，"
              "我们不解密不伪造不猜指纹。首页金刚位次现在会喂给 虎嗅 的当日主文排序。",
    ),
    Source(
        key="woshipm", name="人人都是产品经理", tier="A", adapter="rss",
        url="https://www.woshipm.com/feed", lane_hint="mixed",
        homepage="https://www.woshipm.com/",
    ),
    Source(
        key="niaogebiji", name="鸟哥笔记", tier="A", adapter="html",
        url="https://www.niaogebiji.com/", site="niaogebiji", lane_hint="biz",
        notes="无可用 RSS（rss.xml / feed 均返回 SPA 外壳）。实测 2026-07-30："
              "长文为 /article-{id}-1.html，首页 58 篇",
    ),
    Source(
        key="niaogebiji_bulletin", name="鸟哥笔记·快讯", tier="A", adapter="html",
        url="https://www.niaogebiji.com/", site="niaogebiji_bulletin",
        lane_hint="biz", notes="/bulletindetail/{id} 一句话快讯，只供新闻模块",
    ),
    Source(
        key="zhihu_khazix", name="知乎·Khazix", tier="A", adapter="cdp",
        url="https://www.zhihu.com/people/Khazix", lane_hint="ai",
        enabled=False, needs_permission="zhihu_login",
        notes="2026-08-07 用常驻 Chrome 实测：页面能开，但只回 27KB 且一条回答/文章"
              "都没有——个人主页要登录态才出内容。另外知乎没有 SiteRule，"
              "就算登录了也还得先写解析规则。两件事都没做，所以保持关闭，"
              "并在权限清单里如实写明缺的是登录而不是浏览器。",
    ),

    # -- A: 用户指定信源 · 英文 -------------------------------------------------
    Source(
        key="stratechery", name="Stratechery", tier="A", adapter="rss",
        url="https://stratechery.com/feed/", lane_hint="biz",
        notes="RSS 仅 ~365 字摘要，正文付费墙 → 交给 paywall.py 走开放渠道替代",
    ),
    Source(
        key="intercom", name="Intercom Blog", tier="A", adapter="rss",
        url="https://www.intercom.com/blog/feed/", lane_hint="mixed",
    ),
    Source(
        key="productcompass", name="Product Compass", tier="A", adapter="rss",
        url="https://www.productcompass.pm/feed", lane_hint="mixed",
    ),
    Source(
        key="aakashg", name="Aakash Gupta · Product Growth", tier="A", adapter="rss",
        url="https://www.news.aakashg.com/feed", lane_hint="mixed",
    ),
    Source(
        key="productcoalition", name="Product Coalition", tier="A", adapter="rss",
        url="https://productcoalition.com/feed", lane_hint="mixed",
    ),
    Source(
        key="mindtheproduct", name="Mind the Product", tier="A", adapter="html",
        url="https://www.mindtheproduct.com/", site="mindtheproduct", lane_hint="mixed",
        notes="/feed 返回 JSON（非 RSS），走站点抓取器",
    ),
    Source(
        key="productschool", name="Product School Blog", tier="A", adapter="html",
        url="https://productschool.com/blog", site="productschool", lane_hint="mixed",
    ),
    Source(
        key="productboard", name="Productboard Blog", tier="A", adapter="html",
        url="https://www.productboard.com/blog/", site="productboard", lane_hint="mixed",
    ),
    Source(
        key="productplan", name="ProductPlan Blog", tier="A", adapter="html",
        url="https://www.productplan.com/blog/", site="productplan", lane_hint="mixed",
    ),
    Source(
        key="hbr_ideacast", name="HBR IdeaCast", tier="A", adapter="html",
        url="https://hbr.org/podcasts/ideacast", site="hbr", lane_hint="biz",
        notes="hbr.org/feed 404；正文多为付费墙 → paywall.py 处理",
    ),
    Source(
        key="datacamp_podcast", name="DataCamp DataFramed Podcast", tier="A", adapter="cdp",
        url="https://www.datacamp.com/podcast", site="datacamp", lane_hint="ai",
        enabled=True, needs_permission="chrome_cdp",
        notes="实测 2026-07-30：/podcast 与 /blog 均返回 403（首次请求偶尔放行，"
              "连续请求后稳定拦截 → 边缘反爬）。归为 CDP 源，由真实浏览器获取。"
              "2026-08-07 接上常驻 Chrome 后实测取回 12 条，标题正常。",
    ),
    Source(
        key="airtable_articles", name="Airtable · PM Trends", tier="A", adapter="html",
        url="https://www.airtable.com/articles/product-management-trends",
        site="airtable", lane_hint="mixed",
        notes="单页长文，主要作为长青 lane 素材",
    ),
    Source(
        key="igotanoffer", name="IGotAnOffer Blog", tier="A", adapter="html",
        url="https://igotanoffer.com/blogs/product-manager", site="igotanoffer",
        lane_hint="mixed",
    ),

    # -- AI HOT 聚合（纳入其全部资讯，走 v1 全量接口而非旧 skill）----------------
    Source(
        key="aihot_selected", name="AI HOT · 精选", tier="A", adapter="aihot_v1",
        url="https://aihot.virxact.com/api/v1/items", lane_hint="ai",
        extra={"endpoint": "items", "mode": "selected"},
    ),
    Source(
        key="aihot_all", name="AI HOT · 全部", tier="A", adapter="aihot_v1",
        url="https://aihot.virxact.com/api/v1/items", lane_hint="ai",
        extra={"endpoint": "items", "mode": "all"},
    ),
    Source(
        key="aihot_hot_topics", name="AI HOT · 多源热点", tier="B", adapter="aihot_v1",
        url="https://aihot.virxact.com/api/v1/hot-topics", lane_hint="ai",
        extra={"endpoint": "hot-topics"},
        notes="提供 sourceCount/signalCount → corroboration 维度的主数据源",
    ),
    Source(
        key="aihot_daily", name="AI HOT · 日报", tier="B", adapter="aihot_v1",
        url="https://aihot.virxact.com/api/v1/dailies/latest", lane_hint="ai",
        extra={"endpoint": "dailies"},
    ),

    # -- B: 补充优质信源（AI）---------------------------------------------------
    Source(key="simonwillison", name="Simon Willison's Weblog", tier="B", adapter="rss",
           url="https://simonwillison.net/atom/everything/", lane_hint="ai"),
    Source(key="oneusefulthing", name="One Useful Thing (Ethan Mollick)", tier="B",
           adapter="rss", url="https://www.oneusefulthing.org/feed", lane_hint="ai"),
    Source(key="latentspace", name="Latent Space", tier="B", adapter="rss",
           url="https://www.latent.space/feed", lane_hint="ai"),
    Source(key="interconnects", name="Interconnects (Nathan Lambert)", tier="B",
           adapter="rss", url="https://www.interconnects.ai/feed", lane_hint="ai"),
    Source(key="importai", name="Import AI (Jack Clark)", tier="B", adapter="rss",
           url="https://importai.substack.com/feed", lane_hint="ai"),
    Source(key="openai_blog", name="OpenAI Blog", tier="B", adapter="rss",
           url="https://openai.com/news/rss.xml", lane_hint="ai"),
    Source(key="googledeepmind", name="Google DeepMind Blog", tier="B", adapter="rss",
           url="https://deepmind.google/blog/rss.xml", lane_hint="ai"),
    Source(key="google_ai_blog", name="Google Blog · AI", tier="B", adapter="rss",
           url="https://blog.google/technology/ai/rss/", lane_hint="ai"),
    Source(key="thedecoder", name="The Decoder", tier="B", adapter="rss",
           url="https://the-decoder.com/feed/", lane_hint="ai"),
    # 注：Anthropic 与 a16z 官网均无可用 RSS（rss.xml / feed / rss 全部 404，实测
    # 2026-07-30）。二者内容由 aihot 池子覆盖（"Claude：Blog"、"X：Anthropic"），
    # 不另开抓取器，避免为一个信源引入不稳定的 HTML 解析。

    # -- B: 补充优质信源（产品 / 商业）------------------------------------------
    Source(key="lennys", name="Lenny's Newsletter", tier="B", adapter="rss",
           url="https://www.lennysnewsletter.com/feed", lane_hint="mixed"),
    Source(key="techcrunch_ai", name="TechCrunch AI", tier="B", adapter="rss",
           url="https://techcrunch.com/category/artificial-intelligence/feed/",
           lane_hint="ai"),
]


# ---------------------------------------------------------------------------
# 查询辅助
# ---------------------------------------------------------------------------

BY_KEY = {s.key: s for s in SOURCES}


def enabled_sources(include_cdp: bool = True) -> list[Source]:
    """默认包含 CDP 源。

    这个开关原先默认 False，是因为当时 CDP 适配器是个空壳——开了也不干活，
    默认关掉反而少骗人。2026-08-07 起它真的会去取（scripts/cdp.py + 常驻 Chrome），
    所以该由每个源自己的 `enabled` 决定开不开，而不是被一个全局闸门一刀切。
    公众号那几个 CDP 源本身就是 enabled=False，不受这次改动影响——
    它们有账号风险，要开得用户明确点头。
    """
    out = []
    for s in SOURCES:
        if not s.enabled:
            continue
        if s.adapter == "cdp" and not include_cdp:
            continue
        out.append(s)
    return out


def tier_of(source_key: str, source_name: str = "") -> str:
    """决定 source_tier。公众号白名单命中优先返回 S。"""
    if is_wechat_whitelist(source_name):
        return "S"
    s = BY_KEY.get(source_key)
    return s.tier if s else "C"


def is_wechat_whitelist(source_name: str) -> bool:
    """判断一个 source 名称是否属于白名单公众号推文。

    只有真正带「公众号」前缀的才算 S 层——36氪官网的文章走 A 层，
    否则官网海量普通稿会全部 auto_pass，白名单就失去意义了。
    """
    if not source_name:
        return False
    for pref in WECHAT_SOURCE_PREFIXES:
        if pref in source_name:
            tail = source_name.split(pref, 1)[1]
            for acct in WECHAT_WHITELIST:
                if acct in tail:
                    return True
    return False


def wechat_account_of(source_name: str) -> str:
    if not source_name:
        return ""
    for pref in WECHAT_SOURCE_PREFIXES:
        if pref in source_name:
            tail = source_name.split(pref, 1)[1]
            for acct in WECHAT_WHITELIST:
                if acct in tail:
                    return acct
    return ""
