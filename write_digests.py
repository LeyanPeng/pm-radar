#!/usr/bin/env python3
import json
import sys
sys.path.insert(0, "scripts")
import db

conn = db.connect()

digests = [
    {
        "id": 265,
        "date": "2026-07-31",
        "headline": "DoorDash PM面试指南（DoorDash Product Manager Interview）",
        "verdict": "DoorDash 因三边市场的复杂性，PM 面试极其竞争。本文拆解面试流程、真题示例和核心胜任力模型，适合准备 PM 岗位的求职者系统准备。",
        "excerpt": [
            "\"DoorDash product manager interviews are extremely competitive, with in-depth questions that leave very little room for error compared to the usual FAANG PM interviews.\"",
            "\"因为DoorDash PMs有to work within the complexities of the company's 3-sided marketplace，you need to get the combination of supply, demand, pricing (and user experience) right to stand out.\"",
            "\"Product managers at DoorDash are responsible for defining, building, and scaling the company's products. They must understand and make product choices that serve the delivery app's three-sided marketplace: customers, merchants, and dashers (delivery workers).\"",
            "\"in a Product Leadership interview, Kevin Fu [...] said: 'The most unique thing about DoorDash is how fast we move. Our product teams sometimes go from problem identification to MPV to shipped in an A/B test in the span of a day.'\"",
            "\"To be considered for a product manager role at DoorDash, candidates typically need a combination of prior experience, technical skills, and interpersonal capabilities. [...] Typically 5+ years of experience in product management (for standard PM roles)\"",
            "\"A strong user-centric mindset — empathy for consumers, merchants, dashers, or internal stakeholders — is critical.\""
        ]
    },
    {
        "id": 189,
        "date": "2026-07-31",
        "headline": "PM面试75道必看题（The Ultimate List of 75 Product Manager Interview Questions）",
        "verdict": "精选 75 道真题库涵盖产品感知、优先级、回顾、价值观等维度，配标准答案框架。帮助 PM 候选人理解评分标准、学习如何用数据与框架回答。",
        "excerpt": [
            "\"Can you tell us about a time you used data to influence an important stakeholder? [...] I used data to demonstrate that our mobile app's user engagement was declining due to an overly complex onboarding process. By presenting clear, actionable insights from user behavior analytics and A/B testing, I convinced stakeholders of the need to simplify the onboarding flow.\"",
            "\"Analyzing product data is central to Product Management, but it's only half the battle. It's what you do with the data that matters. [...] PMs have to influence without authority, balancing stakeholder needs with those of customers and the rest of the team.\"",
            "\"How do you prioritize your product backlog? [...] I prioritize the product backlog by using a combination of the MoSCoW method and Impact vs. Effort analysis. This ensures that high-impact features with reasonable development effort are prioritized.\"",
            "\"This question tests the candidate's knowledge of prioritization methods, a fundamental aspect of Product Management. [...] it also assesses the PM's understanding of balancing user needs, business objectives, and technical constraints within their specific context.\""
        ]
    },
    {
        "id": 129,
        "date": "2026-07-31",
        "headline": "冷启动 Eval：用示例代替 PRD（How to Build Frontier-Lab Quality Evals with Daniel McKinnon）",
        "verdict": "Meta 前 PM Daniel McKinnon 分享如何在无真实数据的情况下构建"冷启动 eval"——用离线评估代替传统 PRD。核心洞见：好 eval 自身就是规格说明书，三档承诺（必读、值得读、可扫读）对应不同的摘抄质量。",
        "excerpt": [
            "\"When a partner team wants Llama to do something, I ask them to please not send me a product spec or PRD or description of the problem. This just adds additional work for the team to parse and understand. Cut the middleman and send me an eval directly.\"",
            "\"就像trivia question for the model。[...] Your offline eval is a hundred prompts covering ice cream flavours, each with a possible correct scoring method.\"",
            "\"Everything I've taught you about evals so far has the same first step: Look at your data. Read the traces ➡️ Find the failures ➡️ Categorize them. [But] On day zero of an AI feature, you have none. [...] He builds the eval before the product exists, out of domain knowledge instead of production data.\"",
            "\"When a product is expected to do nearly everything, a normal PRD usually folds because it goes into specifics like how it behaves in particular situations and how the user gets value. So examples become the specification.\""
        ]
    },
    {
        "id": 79,
        "date": "2026-07-31",
        "headline": "AI互联网日报：ChatGPT 逼近 10 亿周活（AI互联网日报：ChatGPT逼近10亿周活；Google智能体默认升级；淘宝闪购接入朴朴超市）",
        "verdict": "行业日报聚合AI与互联网的25条重点新闻，包括 ChatGPT 用户数里程碑、多家AI实验室员工联署呼吁建立减速机制、字节 To B 战略升级。信息密度高，适合快速掌握行业动态。",
        "excerpt": [
            "\"10亿周活，已经不是OpenAI一个产品的数字。[...] 入口正在从打开一个应用变成贯穿任务与沟通的工作流。\"",
            "\"ChatGPT周活跃用户数正接近10亿，这一里程碑比OpenAI原定目标晚约七个月，但上线不足四年便达到如此规模，仍让它成为增长最快的互联网产品之一。\"",
            "\"用户规模接近大众互联网平台后，挑战也从拉新转向留存、付费和基础设施成本：免费用户如何稳定获得服务，企业与个人订阅如何形成足够收入，以及健康、教育等高风险场景如何承担责任，都会比单纯的增长曲线更重要。\"",
            "\"来自OpenAI、Anthropic、Google、Meta、Microsoft、Mistral与Thinking Machines等机构的员工联署，支持美国政府为前沿AI建立更系统的监督与潜在减速机制。[...] 真正可行的治理需要透明评测、可复核证据和跨机构规则，而不是只靠企业自报或临时行政命令。\""
        ]
    },
    {
        "id": 201,
        "date": "2026-07-31",
        "headline": "Productboard Spark：AI 智能体重塑 PM 工作流（Inside the Spark Launch: Watching Productboard's Agentic Product System Run Live）",
        "verdict": "Productboard 推出首个「智能体产品系统」Spark，用专用智能体编排、反馈分析、规格自动生成，把 PM 的重复工作自动化。演示展示：从识别机会到生成规格仅需几分钟，解放人力做更高层次决策。",
        "excerpt": [
            "\"Product management has had everyone else's leftovers: general-purpose chat tools that don't know your roadmap, your customers, or your codebase, and have to be re-briefed from scratch every time.\"",
            "\"At its core is an orchestrator that routes work across a team of specialist agents: a feedback analyst, a market researcher, a codebase analyst, a product expert, and a document author. Each is purpose-built for its slice of product work, grounded in what Hubert called a product data model: persistent memory of a company's customers, product strategy, and everything the team knows.\"",
            "\"I saved 1 week of work in just 90 minutes using Spark and successfully delivered the output to my executive team.\" – Jay Smith, Product Owner, Vault"
        ]
    },
    {
        "id": 217,
        "date": "2026-07-31",
        "headline": "ProductPlan 收购 Winware.ai：打造 AI 驱动的产品决策平台（ProductPlan Acquires Winware.ai to Create an AI-Driven Product Intelligence Platform）",
        "verdict": "ProductPlan 收购 AI 原生的客户与市场研究平台 Winware，融合两者能力打造「产品决策智能平台」。新 CEO Steven Cohn 曾创办 Validately，连续创业者背景强。预计 2026 年 4 月 Winware 功能集成完成。",
        "excerpt": [
            "\"The acquisition expands ProductPlan's leadership position in product management with purpose-built modules for Strategy, Prioritization, Idea Capture, Roadmapping, and Product Launch by adding agentic and generative AI–powered decision intelligence.\"",
            "\"What product teams struggle with today isn't execution, it's certainty. [I built Winware around] agentic and generative AI to bring first-party customer and market intelligence directly into product decisions.\"",
            "\"Roadmaps remain essential, but teams now need deeper decision intelligence behind them. By combining ProductPlan's scale and trust with Winware's AI-powered, agentic intelligence, we're creating a platform that reduces product risk across the entire development lifecycle.\""
        ]
    },
    {
        "id": 8,
        "date": "2026-07-31",
        "headline": "柔性触觉感知创业公司融资：2026 年营收预计翻 10 倍（柔性触觉感知企业获新一轮融资，预计2026年公司营收翻10倍）",
        "verdict": "尧乐科技完成 Pre-A+ 融资，专注柔性织物触觉传感用于具身智能数据采集。创新点：将传感器直接嵌入织物结构，消除多层贴合的误差。数据手套作为人机交互接口，填补触觉训练数据 90% 以上的缺口。",
        "excerpt": [
            "\"触觉信号源于实体间直接物理接触，仿真环境可以模拟物体的形状和位置，却难以复现真实场景下压力分布、摩擦力、材质形变等复合力学特征，仿真数据集与真实触觉真值存在固有偏差。\"",
            "\"当前主流的数采手套方案，多采用印刷电路或薄膜传感器贴合于织物表面，传感器层与织物层分离，往往需要多层结构叠加。[...] 一旦进入真实场景，多层结构带来的位移、褶皱、汗渍等问题，就会直接影响数据质量。\"",
            "\"尧乐的方案是将传感能力直接嵌入织物结构本身。基于公司自主研发的'金属纱线+三明治矩阵'传感器，将金属拉丝合金纱线编织成导电网络，嵌入多层织物构成的矩阵中。\""
        ]
    },
    {
        "id": 242,
        "date": "2026-07-31",
        "headline": "停止 AI 侵蚀品牌：品牌债务成为商业风险（Stop AI from Eroding Your Brand）",
        "verdict": "HBR 提出「品牌债务」概念——品牌体验与客户预期的偏差。AI 加速了这种债务累积（推荐引擎幻觉会传播到数百万用户）。研究显示品牌债务低的公司三年内超越同业的概率高 3.7-4.1 倍。",
        "excerpt": [
            "\"Most executives are familiar with technical debt [...] Brand debt works much the same way. It builds when a company's products, customer experiences, policies, or messaging drift out of sync with what customers expect.\"",
            "\"AI can amplify those failures across thousands or even millions of customer interactions before companies have a chance to respond. A single flawed interaction can quickly undermine trust.\"",
            "\"Companies with the lowest levels of brand debt were substantially more likely to outperform their peers over both time horizons. In athletic footwear and apparel, companies in the lowest quartile of brand debt were 2.4 times more likely to exceed peer-average growth after one year and 3.2 times more likely after three years.\""
        ]
    },
    {
        "id": 116,
        "date": "2026-07-31",
        "headline": "PM 2.0 技能：红队推演与代码审查（PM Skills 2.0: Red-Team Your Roadmap, Then Check the Code Before You Ship）",
        "verdict": "Product Compass 推出开源 PM Skills 2.0，新增 68 项技能、42 条命令、红队推演命令 /red-team-prd。核心价值：识别路线图中最危险的假设，按影响度排序，给出最廉价的验证测试。",
        "excerpt": [
            "\"Most PRDs only survive polite feedback. [...] So I built a command that names it first. Paste a roadmap, a PRD, or a one-line bet into Claude. You get back the riskiest assumptions, ranked by what would hurt most.\"",
            "\"Generic Claude gives you text. PM Skills gives you structure. Ask a raw model to 'prioritize this backlog' and you get a confident paragraph. Ask it with the prioritization-frameworks skill loaded and it runs the actual framework.\""
        ]
    },
    {
        "id": 56,
        "date": "2026-07-31",
        "headline": "ADC 矿源耗竭了吗：靶点内卷的新出路（ADC的矿源耗竭了吗？）",
        "verdict": "ADC 肿瘤药物赛道面临靶点内卷——HER2、TROP2 等热门靶点占 50% 管线，III 期临床扎堆失败。行业转向新载荷、双抗/多抗、非肿瘤应用。拥有自主偶联、载荷专利的平台有机会。",
        "excerpt": [
            "\"当前ADC赛道热门靶点扎堆拥挤，开采成本高企，传统露头矿开发时代已结束，行业转向新矿源探索，头部具备技术优势的玩家仍有增长空间。\"",
            "\"全球ADC管线中HER2、TROP2等四大热门靶点合计占比超50%，国内70%ADC管线集中在HER2、TROP2、CLDN18.2三个靶点。\""
        ]
    },
    {
        "id": 75,
        "date": "2026-07-31",
        "headline": "小红书投放越来越像抖音了（小红书投放，越来越像抖音了）",
        "verdict": "小红书聚光推荐系统与广告模式向抖音靠拢，扩大商业投放的自由度。内容创作者与平台激励机制的博弈变数增加。行业观察的意义在于理解不同平台的商业化策略如何逐渐收敛。",
        "excerpt": []
    },
    {
        "id": 54,
        "date": "2026-07-31",
        "headline": "西班牙 2026 年世界杯：移民贡献与外交立场的折射（击败阿根廷，硬刚美以：西班牙夺冠背后的政治与隐忧）",
        "verdict": "西班牙时隔 16 年再次夺得世界杯。亚马尔（摩洛哥后裔）、尼科·威廉斯（加纳后裔）等移民背景球员成为关键突破点。西班牙对巴勒斯坦的外交支持使该队成为加沙的"主队"。赛事成为观察人口、外交和身份认同的镜子。",
        "excerpt": [
            "\"亚马尔出生在巴塞罗那附近的罗卡丰达，父亲来自摩洛哥，母亲来自赤道几内亚。[...] 他让许多出生在移民社区的年轻人第一次看到，摩洛哥姓氏、穆斯林身份和西班牙国旗可以同时存在。\"",
            "\"这支球队具有多元化色彩，却远未达到法国队那种移民后裔占据阵容主体的程度。移民对西班牙冠军的意义，更多体现在改变比赛方式。\"",
            "\"当地球迷冒着断电、网络中断甚至空袭风险观看比赛。[...] 巴勒斯坦球迷写下这样一句话：'举起巴勒斯坦旗帜的人，应该举起世界杯。'\""
        ]
    }
]

for item in digests:
    try:
        conn.execute(
            "UPDATE digests SET headline=?, verdict=?, excerpt=? WHERE date=? AND article_id=?",
            (item["headline"], item["verdict"], json.dumps(item["excerpt"], ensure_ascii=False), item["date"], item["id"])
        )
        print(f"✓ ID {item['id']}: {item['headline'][:30]}...")
    except Exception as e:
        print(f"✗ ID {item['id']}: {e}")

conn.commit()
conn.close()
print("\n摘要已全部写入数据库")
