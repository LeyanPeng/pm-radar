# -*- coding: utf-8 -*-
"""PM Radar — 实体种子词典（docs/PIPELINE-V2.md §7 层 1）。

这里的每一条都不是凭记忆写的，是从库里 30 天 2737 篇的标题挖出候选、再人工归类的。
挖掘命令见 PROGRESS.md 第三轮。所以像 `MiniMax H3`、`GPT-5.6 Sol`、`Qwen3.8-Max`
这种当期才出现的型号才会在册——靠训练记忆写词典，写出来的是去年的世界。

三件事这个文件说了算：

  SEED    正式实体。id 是归一键，聚类拿它当强键的一部分，改 id 等于改历史。
  BLOCK   永远不许转正的表面串。`AI` 在标题里出现 447 次，`API` 118 次，
          它们真要当实体，等于所有文章共享一条边，聚类会糊成一坨。
  PARENT  子公司/产品归属。`阿里云` 不是 `阿里巴巴` 的别名（那是两个主体），
          但聚合佐证时要能顺着 parent 往上找。

别名写法：只写"人会怎么打出来"的形态。大小写、空格、连字符都不用操心——
拉丁别名两边都过 `norm_key()` 抹平，`Qwen3.8-Max`／`Qwen3.8 Max`／`Qwen 3.8 Max`
自动等价，不要手写三遍。
"""
from __future__ import annotations

import re

# ===========================================================================
# 0. 永不转正的表面串
#    分三类：通用技术词、英文虚词/标题词、单位与角色词。
#    模式层（§7 层 2）挖出来的候选先过这张表，命中即丢。
# ===========================================================================

BLOCK = frozenset(x.lower() for x in [
    # 通用技术词——出现频次高到没有区分度
    "ai", "api", "llm", "llms", "agi", "asi", "ml", "nlp", "cv", "rl", "rlhf",
    "sft", "moe", "gpu", "cpu", "tpu", "npu", "ram", "ssd", "sota", "mcp",
    "rag", "sdk", "cli", "ui", "ux", "os", "ide", "app", "apps", "saas",
    "paas", "iaas", "b2b", "b2c", "arr", "mrr", "kpi", "okr", "roi", "gmv",
    "token", "tokens", "prompt", "prompts", "agent", "agents", "model",
    "models", "chatbot", "benchmark", "evals", "eval", "dataset", "context",
    "inference", "training", "fine-tuning", "embedding", "transformer",
    "diffusion", "multimodal", "reasoning", "intelligence", "coding",
    "robotics", "autonomous", "opensource", "open source",
    # 英文虚词 / 标题里的常见首词
    "the", "a", "an", "i", "we", "you", "it", "this", "that", "these",
    "how", "why", "what", "when", "where", "who", "which", "is", "are",
    "and", "or", "but", "for", "with", "from", "into", "your", "my", "our",
    "new", "top", "best", "first", "next", "last", "more", "most", "all",
    "guide", "tips", "part", "day", "days", "week", "year", "today",
    "show hn", "ask hn", "product", "products", "startup", "startups",
    "company", "team", "teams", "report", "study", "research", "paper",
    "update", "updates", "release", "launch", "review", "vs", "beta",
    "alpha", "preview", "demo", "live", "free", "pro", "plus", "max",
    "mini", "lite", "flash", "fast", "turbo", "ultra", "nano", "base",
    "small", "medium", "large", "xl", "studio", "labs", "lab", "cloud",
    "platform", "engine", "arena", "hub", "space", "world", "future",
    "harness", "skill", "skills", "design", "framework", "encoder", "decoder",
    "workspace", "assistant", "copilot", "search", "chat", "voice", "vision",
    # 角色 / 单位 / 财经词
    "ceo", "cto", "coo", "cfo", "cpo", "pm", "pms", "vp", "hr", "ipo",
    "vc", "pr", "faq", "q1", "q2", "q3", "q4", "usd", "rmb", "cny",
    "pc", "iot", "ar", "vr", "xr", "mr", "5g", "6g", "fsd", "adas",
    # 中文标题里夹的技术缩写。不拦的话它们会被"中文文档里的拉丁串多半是专名"
    # 这条候选规则整批放进来，实测一轮就掉了 6 个点的准确率。
    "ppt", "pdf", "html", "css", "js", "ts", "sql", "json", "yaml", "csv",
    "http", "https", "url", "uri", "dns", "cdn", "ssl", "tls", "ssh", "cpu",
    "dpo", "ppo", "grpo", "kl", "glsl", "cve", "vla", "vlm", "tts", "asr",
    "ocr", "cot", "mvp", "crud", "orm", "gan", "cnn", "rnn", "bert", "vit",
    "fp8", "fp16", "bf16", "tf32", "int4", "int8", "hz", "khz", "ghz", "tb", "gb", "mb",
    "kb", "ms", "fps", "dpi", "ppi", "usb", "hdmi", "wifi", "gps",
])

# 中文侧的黑名单：挖掘实测里 `消息`/`亿美元`/`正式`/`下周` 这类高频噪声。
BLOCK_CJK = frozenset([
    "消息", "亿美元", "万美元", "亿元", "万元", "正式", "正式版", "参数",
    "下周", "本周", "昨日", "今日", "明年", "去年", "即将", "更新", "发布",
    "公测", "内测", "报道", "网友", "用户", "公司", "行业", "市场", "全球",
    "国内", "海外", "业内", "记者", "作者", "编辑", "文章", "内容", "产品",
    "技术", "模型", "系统", "平台", "功能", "版本", "团队", "项目", "研究",
    "数据", "能力", "价格", "成本", "效率", "体验", "股暴", "能力暴",
    "恒生科技指数", "创业板指", "上证指数", "深证成指",
])

# ===========================================================================
# 1. 机构 org
# ===========================================================================

ORGS = [
    # --- 前沿 AI 实验室 ---
    ("openai", "OpenAI", None, "Open AI|OpenAI Inc|欧本AI"),
    ("anthropic", "Anthropic", None, "Anthropic PBC"),
    ("google", "Google", None, "谷歌|Google Inc|Alphabet|Alphabet Inc"),
    ("google_deepmind", "Google DeepMind", "google", "DeepMind|谷歌DeepMind|深度思维"),
    ("google_research", "Google Research", "google", "谷歌研究院"),
    ("meta", "Meta", None, "Meta Platforms|脸书|Facebook|FAIR|Meta AI"),
    ("microsoft", "Microsoft", None, "微软|MSFT|Microsoft Research|MSRA|微软亚洲研究院"),
    ("xai", "xAI", None, "x.ai|X AI"),
    ("mistral", "Mistral AI", None, "Mistral|米斯特拉尔"),
    ("cohere", "Cohere", None, ""),
    ("ai21", "AI21 Labs", None, "AI21"),
    ("stability", "Stability AI", None, "Stability|StabilityAI"),
    ("ssi", "Safe Superintelligence", None, "SSI|安全超级智能"),
    ("thinking_machines", "Thinking Machines Lab", None, "Thinking Machines|TML"),
    ("inflection", "Inflection AI", None, "Inflection"),
    ("character_ai", "Character.AI", None, "Character AI|CharacterAI|c.ai"),
    ("perplexity", "Perplexity", None, "Perplexity AI|Perplexity.ai"),
    ("huggingface", "Hugging Face", None, "HuggingFace|抱抱脸|HF"),
    ("scale_ai", "Scale AI", None, "Scale"),
    ("allen_ai", "Allen Institute for AI", None, "AI2|Ai2|AllenAI|Allen AI"),
    ("eleuther", "EleutherAI", None, "Eleuther"),
    ("laion", "LAION", None, ""),
    ("midjourney", "Midjourney", None, "MJ|midjourney"),
    ("runway", "Runway", None, "RunwayML|Runway ML"),
    ("luma", "Luma AI", None, "Luma|LumaLabs|Luma Labs"),
    ("pika", "Pika Labs", None, "Pika"),
    ("elevenlabs", "ElevenLabs", None, "Eleven Labs|11Labs"),
    ("suno", "Suno", None, "Suno AI"),
    ("udio", "Udio", None, ""),
    ("fish_audio", "Fish Audio", None, "FishAudio"),
    ("black_forest", "Black Forest Labs", None, "BFL|BlackForestLabs"),
    ("figure_ai", "Figure AI", None, "Figure"),
    ("physical_intelligence", "Physical Intelligence", None, "Pi robotics"),
    ("skild", "Skild AI", None, "Skild"),
    ("world_labs", "World Labs", None, ""),
    ("1x", "1X Technologies", None, "1X"),
    ("sakana", "Sakana AI", None, "Sakana"),
    ("liquid_ai", "Liquid AI", None, "LiquidAI"),
    ("reka", "Reka AI", None, "Reka"),
    ("together_ai", "Together AI", None, "TogetherAI|Together Compute"),
    ("fireworks", "Fireworks AI", None, "Fireworks"),
    ("groq", "Groq", None, ""),
    ("openrouter", "OpenRouter", None, "Open Router"),
    ("artificial_analysis", "Artificial Analysis", None, "ArtificialAnalysis"),
    ("semianalysis", "SemiAnalysis", None, "Semi Analysis"),
    ("epoch_ai", "Epoch AI", None, "EpochAI"),
    ("arc_prize", "ARC Prize", None, "ARC Prize Foundation"),
    ("lmsys", "LMSYS", None, "LMArena|Chatbot Arena|大模型竞技场"),

    # --- 开发者工具 / 基础设施 ---
    ("github", "GitHub", None, "Github"),
    ("gitlab", "GitLab", None, ""),
    ("anysphere", "Anysphere", None, ""),
    ("replit", "Replit", None, ""),
    ("vercel", "Vercel", None, ""),
    ("netlify", "Netlify", None, ""),
    ("cloudflare", "Cloudflare", None, "CF"),
    ("supabase", "Supabase", None, ""),
    ("databricks", "Databricks", None, "数据砖"),
    ("snowflake", "Snowflake", None, ""),
    ("mongodb", "MongoDB", None, ""),
    ("elastic", "Elastic", None, "Elasticsearch"),
    ("docker", "Docker", None, ""),
    ("hashicorp", "HashiCorp", None, ""),
    ("jetbrains", "JetBrains", None, ""),
    ("sourcegraph", "Sourcegraph", None, ""),
    ("langchain", "LangChain", None, "LangChain Inc|LangSmith"),
    ("llamaindex", "LlamaIndex", None, "Llama Index"),
    ("weights_biases", "Weights & Biases", None, "W&B|WandB"),
    ("pinecone", "Pinecone", None, ""),
    ("modal", "Modal Labs", None, "Modal"),
    ("baseten", "Baseten", None, ""),
    ("lambda_labs", "Lambda Labs", None, "Lambda"),
    ("coreweave", "CoreWeave", None, ""),
    ("crusoe", "Crusoe Energy", None, "Crusoe"),
    ("panther", "Panther Labs", None, "Panther"),

    # --- 大型科技 / 平台 ---
    ("apple", "Apple", None, "苹果|苹果公司|AAPL"),
    ("amazon", "Amazon", None, "亚马逊|AWS|Amazon Web Services|亚马逊云"),
    ("nvidia", "NVIDIA", None, "Nvidia|英伟达|NVDA"),
    ("amd", "AMD", None, "超微|Advanced Micro Devices"),
    ("intel", "Intel", None, "英特尔"),
    ("qualcomm", "Qualcomm", None, "高通"),
    ("broadcom", "Broadcom", None, "博通"),
    ("arm", "Arm Holdings", None, "ARM 公司|安谋"),
    ("tsmc", "TSMC", None, "台积电|台湾积体电路"),
    ("samsung", "Samsung", None, "三星|三星电子"),
    ("sk_hynix", "SK Hynix", None, "SK海力士|海力士"),
    ("lg", "LG", None, "LG电子|LG AI研究院|LG AI Research"),
    ("asml", "ASML", None, "阿斯麦"),
    ("micron", "Micron", None, "美光"),
    ("cerebras", "Cerebras", None, "Cerebras Systems"),
    ("graphcore", "Graphcore", None, ""),
    ("sambanova", "SambaNova", None, ""),
    ("deepx", "DeepX", None, ""),
    ("ibm", "IBM", None, "国际商业机器"),
    ("oracle", "Oracle", None, "甲骨文"),
    ("salesforce", "Salesforce", None, "赛富时"),
    ("sap", "SAP", None, ""),
    ("servicenow", "ServiceNow", None, ""),
    ("adobe", "Adobe", None, "奥多比"),
    ("autodesk", "Autodesk", None, "欧特克"),
    ("unity", "Unity", None, "Unity Technologies"),
    ("epic_games", "Epic Games", None, "Epic"),
    ("roblox", "Roblox", None, ""),
    ("shopify", "Shopify", None, ""),
    ("stripe", "Stripe", None, ""),
    ("block_inc", "Block", None, "Square"),
    ("paypal", "PayPal", None, "贝宝"),
    ("coinbase", "Coinbase", None, ""),
    ("palantir", "Palantir", None, ""),
    
    ("uber", "Uber", None, "优步"),
    ("lyft", "Lyft", None, ""),
    ("doordash", "DoorDash", None, ""),
    ("airbnb", "Airbnb", None, "爱彼迎"),
    ("booking", "Booking.com", None, "Booking Holdings"),
    ("netflix", "Netflix", None, "奈飞|网飞"),
    ("disney", "Disney", None, "迪士尼"),
    ("spotify", "Spotify", None, "声破天"),
    ("tesla", "Tesla", None, "特斯拉|TSLA"),
    ("spacex", "SpaceX", None, "太空探索技术公司"),
    ("waymo", "Waymo", None, ""),
    ("cruise", "Cruise", None, "通用Cruise"),
    ("rivian", "Rivian", None, ""),
    ("lucid", "Lucid Motors", None, "Lucid"),
    ("boston_dynamics", "Boston Dynamics", None, "波士顿动力"),
    ("linkedin", "LinkedIn", None, "领英"),
    ("x_corp", "X", None, "X 平台|推特|Twitter|X Corp"),
    ("reddit", "Reddit", None, ""),
    ("discord", "Discord", None, ""),
    ("telegram", "Telegram", None, "电报"),
    ("whatsapp", "WhatsApp", None, ""),
    ("tiktok", "TikTok", None, ""),
    ("snap", "Snap", None, "Snapchat"),
    ("pinterest", "Pinterest", None, ""),
    ("zoom", "Zoom", None, ""),
    ("slack", "Slack", None, ""),
    ("notion", "Notion", None, ""),
    ("figma", "Figma", None, ""),
    ("canva", "Canva", None, ""),
    ("miro", "Miro", None, ""),
    ("airtable", "Airtable", None, ""),
    ("asana", "Asana", None, ""),
    ("linear_app", "Linear", None, "Linear App"),
    ("atlassian", "Atlassian", None, "Jira|Confluence"),
    ("dropbox", "Dropbox", None, ""),
    ("box_inc", "Box", None, ""),
    ("intercom", "Intercom", None, ""),
    ("hubspot", "HubSpot", None, ""),
    ("amplitude", "Amplitude", None, ""),
    ("mixpanel", "Mixpanel", None, ""),
    ("segment", "Segment", None, ""),
    ("productboard", "Productboard", None, ""),
    ("duolingo", "Duolingo", None, "多邻国"),
    ("coursera", "Coursera", None, ""),
    ("khan_academy", "Khan Academy", None, "可汗学院"),

    # --- 中国 AI ---
    ("zhipu", "智谱AI", None, "智谱|Zhipu|Zhipu AI|智谱清言|Z.ai"),
    ("moonshot", "月之暗面", None, "Moonshot|Moonshot AI|月暗"),
    ("minimax", "MiniMax", None, "稀宇科技|稀宇|Minimax"),
    ("deepseek_org", "深度求索", None, "DeepSeek|幻方量化|幻方"),
    ("baichuan", "百川智能", None, "Baichuan|百川"),
    ("zero_one", "零一万物", None, "01.AI|零一"),
    ("stepfun", "阶跃星辰", None, "StepFun|阶跃"),
    ("modelbest", "面壁智能", None, "ModelBest|面壁"),
    ("shengshu", "生数科技", None, "Shengshu|生数"),
    ("aishi", "爱诗科技", None, "爱诗"),
    ("sensetime", "商汤科技", None, "商汤|SenseTime"),
    ("megvii", "旷视科技", None, "旷视|Megvii"),
    ("yitu", "依图科技", None, "依图"),
    ("cloudwalk", "云从科技", None, "云从"),
    ("iflytek", "科大讯飞", None, "讯飞|iFlytek"),
    ("cambricon", "寒武纪", None, "Cambricon"),
    ("horizon_robotics", "地平线", None, "Horizon Robotics"),
    ("biren", "壁仞科技", None, "壁仞|Biren"),
    ("moore_threads", "摩尔线程", None, "Moore Threads"),
    ("enflame", "燧原科技", None, "燧原"),
    ("black_sesame", "黑芝麻智能", None, "黑芝麻"),
    ("smic", "中芯国际", None, "SMIC"),
    ("yangtze_memory", "长江存储", None, "YMTC"),
    ("unitree", "宇树科技", None, "宇树|Unitree"),
    ("agibot", "智元机器人", None, "智元|AgiBot"),
    ("galbot", "银河通用", None, "Galbot"),

    # --- 中国互联网 / 硬件 ---
    ("alibaba", "阿里巴巴", None, "阿里|Alibaba|BABA|阿里集团"),
    ("aliyun", "阿里云", "alibaba", "Alibaba Cloud|阿里云智能"),
    ("ant_group", "蚂蚁集团", "alibaba", "蚂蚁金服|Ant Group"),
    ("tencent", "腾讯", None, "Tencent|腾讯控股"),
    ("bytedance", "字节跳动", None, "ByteDance|字节"),
    ("volcengine", "火山引擎", "bytedance", "Volcengine"),
    ("baidu", "百度", None, "Baidu|百度智能云"),
    ("jd", "京东", None, "JD.com|京东集团"),
    ("meituan", "美团", None, "Meituan"),
    ("pinduoduo", "拼多多", None, "PDD|Temu|拼多多集团"),
    ("xiaomi", "小米", None, "Xiaomi|小米集团"),
    ("huawei", "华为", None, "Huawei|华为技术"),
    ("netease", "网易", None, "NetEase"),
    ("kuaishou", "快手", None, "Kuaishou"),
    ("didi", "滴滴", None, "滴滴出行|DiDi"),
    ("bilibili", "哔哩哔哩", None, "B站|Bilibili"),
    ("weibo", "微博", None, "新浪微博|Weibo"),
    ("zhihu", "知乎", None, "Zhihu"),
    ("xiaohongshu", "小红书", None, "RED|Rednote"),
    ("ctrip", "携程", None, "Trip.com|Ctrip"),
    ("ke_holdings", "贝壳找房", None, "贝壳|KE Holdings"),
    ("lenovo", "联想", None, "Lenovo"),
    ("zte", "中兴通讯", None, "中兴|ZTE"),
    ("dji", "大疆", None, "DJI|大疆创新"),
    ("hikvision", "海康威视", None, "Hikvision"),
    ("byd", "比亚迪", None, "BYD"),
    ("nio", "蔚来", None, "NIO"),
    ("xpeng", "小鹏汽车", None, "小鹏|XPeng"),
    ("li_auto", "理想汽车", None, "理想|Li Auto"),
    ("mihoyo", "米哈游", None, "miHoYo|HoYoverse"),
    ("china_mobile", "中国移动", None, "China Mobile"),
    ("china_telecom", "中国电信", None, "China Telecom"),
    ("china_unicom", "中国联通", None, "China Unicom"),
    ("ele_me", "饿了么", "alibaba", "Ele.me"),
    ("qunar", "去哪儿", "ctrip", "Qunar"),
    ("sf_express", "顺丰", None, "顺丰控股|SF Express"),
    ("cainiao", "菜鸟", "alibaba", "菜鸟网络"),
    ("chinajoy", "ChinaJoy", None, "中国国际数码互动娱乐展览会"),

    # --- 媒体 / 机构 / 监管 ---
    ("ithome", "IT之家", None, "ithome"),
    ("36kr", "36氪", None, "36Kr|三十六氪"),
    ("huxiu", "虎嗅", None, "虎嗅网"),
    ("techcrunch", "TechCrunch", None, ""),
    ("the_verge", "The Verge", None, "Verge"),
    ("the_information", "The Information", None, ""),
    ("wired", "Wired", None, "连线"),
    ("ars_technica", "Ars Technica", None, ""),
    ("bloomberg", "Bloomberg", None, "彭博"),
    ("reuters", "Reuters", None, "路透社|路透"),
    ("wsj", "华尔街日报", None, "Wall Street Journal|WSJ"),
    ("nyt", "纽约时报", None, "New York Times|NYT"),
    ("ft", "金融时报", None, "Financial Times"),
    ("the_decoder", "The Decoder", None, "THE DECODER"),
    ("marktechpost", "MarkTechPost", None, ""),
    ("hbr", "哈佛商业评论", None, "Harvard Business Review|HBR"),
    ("stratechery", "Stratechery", None, ""),
    ("latent_space", "Latent Space", None, ""),
    ("import_ai", "Import AI", None, "ImportAI"),
    ("arxiv", "arXiv", None, "Arxiv"),
    ("nature", "《Nature》杂志", None, "自然杂志"),
    ("science_mag", "《Science》杂志", None, "科学杂志"),
    ("neurips", "NeurIPS", None, "NIPS"),
    ("icml", "ICML", None, ""),
    ("iclr", "ICLR", None, ""),
    ("cvpr", "CVPR", None, ""),
    ("mit", "MIT", None, "麻省理工|麻省理工学院"),
    ("stanford", "斯坦福大学", None, "Stanford|斯坦福"),
    ("berkeley", "加州大学伯克利分校", None, "UC Berkeley|Berkeley|伯克利"),
    ("cmu", "卡内基梅隆大学", None, "CMU|卡耐基梅隆"),
    ("tsinghua", "清华大学", None, "清华|Tsinghua"),
    ("peking_univ", "北京大学", None, "北大|Peking University"),
    ("eu_commission", "欧盟", None, "欧盟委员会|European Commission|欧委会|EU"),
    ("ftc", "美国联邦贸易委员会", None, "FTC"),
    ("fcc", "美国联邦通信委员会", None, "FCC"),
    ("sec_us", "美国证券交易委员会", None, "SEC"),
    ("cac", "国家网信办", None, "网信办|中央网信办"),
    ("miit", "工信部", None, "工业和信息化部"),
    ("ndrc", "国家发改委", None, "发改委"),
    ("bis_us", "美国商务部工业与安全局", None, "BIS"),
    ("delhi_hc", "德里高等法院", None, "Delhi High Court"),
    ("ani_india", "ANI", None, "Asian News International"),
]

# ===========================================================================
# 2. 模型 model —— 变动最快的一类，务必按语料补，不要凭记忆
# ===========================================================================

MODELS = [
    # OpenAI
    ("gpt-4", "GPT-4", "openai", "GPT4"),
    ("gpt-4o", "GPT-4o", "openai", "GPT4o|GPT-4 o"),
    ("gpt-4.5", "GPT-4.5", "openai", ""),
    ("gpt-5", "GPT-5", "openai", "GPT5"),
    ("gpt-5.6", "GPT-5.6", "openai", "GPT5.6"),
    ("gpt-5.6-sol", "GPT-5.6 Sol", "openai", "GPT-5.6-Sol|GPT5.6 Sol"),
    ("gpt-5.6-luna", "GPT-5.6 Luna", "openai", "GPT-5.6-Luna|GPT5.6 Luna"),
    ("gpt-red", "GPT-Red", "openai", "GPT Red"),
    ("gpt-live", "GPT-Live", "openai", "GPT Live"),
    ("openai-o1", "OpenAI o1", "openai", "o1-preview|o1 preview"),
    ("openai-o3", "OpenAI o3", "openai", "o3-mini|o3 mini"),
    ("openai-astra", "OpenAI Astra", "openai", "Astra"),
    ("sora", "Sora", "openai", "Sora 2|Sora2"),
    ("whisper", "Whisper", "openai", ""),
    ("dalle", "DALL·E", "openai", "DALL-E|DALLE|DALL E"),
    # Anthropic
    ("claude", "Claude", "anthropic", ""),
    ("claude-3", "Claude 3", "anthropic", "Claude3"),
    ("claude-3.5-sonnet", "Claude 3.5 Sonnet", "anthropic", "Claude3.5 Sonnet"),
    ("claude-opus", "Claude Opus", "anthropic", "Opus 5|Claude Opus 5|Opus5"),
    ("claude-sonnet", "Claude Sonnet", "anthropic", "Sonnet 5|Claude Sonnet 5"),
    ("claude-haiku", "Claude Haiku", "anthropic", "Haiku 4.5|Claude Haiku 4.5"),
    ("claude-fable", "Claude Fable", "anthropic", "Fable 5|Claude Fable 5|Fable5"),
    ("claude-mythos", "Claude Mythos", "anthropic", "Mythos"),
    # Google
    ("gemini", "Gemini", "google", "Google Gemini"),
    ("gemini-1.5", "Gemini 1.5", "google", "Gemini1.5"),
    ("gemini-2", "Gemini 2", "google", "Gemini 2.0"),
    ("gemini-2.5", "Gemini 2.5", "google", "Gemini2.5"),
    ("gemini-3", "Gemini 3", "google", "Gemini3"),
    ("gemini-robotics", "Gemini Robotics", "google", "Gemini Robotics ER"),
    ("gemini-omni", "Gemini Omni", "google", ""),
    ("gemini-spark", "Gemini Spark", "google", ""),
    ("gemma", "Gemma", "google", "Gemma 2|Gemma 3"),
    ("veo", "Veo", "google", "Veo 2|Veo 3"),
    ("imagen", "Imagen", "google", "Imagen 3"),
    ("lyria", "Lyria", "google", ""),
    ("nano-banana", "Nano Banana", "google", "Nano Banana 2|Nano Banana 2 Lite"),
    ("alphafold", "AlphaFold", "google_deepmind", "AlphaFold 3"),
    ("alphago", "AlphaGo", "google_deepmind", ""),
    ("genie", "Genie", "google_deepmind", "Genie 3"),
    # Meta / 开源
    ("llama", "Llama", "meta", "LLaMA"),
    ("llama-3", "Llama 3", "meta", "Llama3|Llama 3.1|Llama 3.3"),
    ("llama-4", "Llama 4", "meta", "Llama4"),
    ("segment-anything", "Segment Anything", "meta", "SAM 2"),
    # xAI
    ("grok", "Grok", "xai", ""),
    ("grok-3", "Grok 3", "xai", "Grok3"),
    ("grok-4", "Grok 4", "xai", "Grok4"),
    ("grok-build", "Grok Build", "xai", ""),
    ("grok-voice", "Grok Voice", "xai", "Grok Voice Think|Grok Voice Think Fast"),
    ("grok-imagine", "Grok Imagine", "xai", ""),
    ("grok-cli", "Grok CLI", "xai", ""),
    # 中国模型
    ("qwen", "通义千问", "alibaba", "Qwen|千问|通义"),
    ("qwen2", "Qwen2", "alibaba", "Qwen 2|Qwen2.5"),
    ("qwen3", "Qwen3", "alibaba", "Qwen 3"),
    ("qwen3.8-max", "Qwen3.8-Max", "alibaba", "Qwen3.8 Max|Qwen 3.8 Max|Qwen3.8Max"),
    ("qwen-max", "Qwen-Max", "alibaba", "Qwen Max"),
    ("wanx", "通义万相", "alibaba", "Wanx|万相"),
    ("deepseek-v3", "DeepSeek-V3", "deepseek_org", "DeepSeek V3"),
    ("deepseek-v4", "DeepSeek-V4", "deepseek_org", "DeepSeek V4"),
    ("deepseek-v4-flash", "DeepSeek-V4-Flash", "deepseek_org",
     "DeepSeek V4 Flash|DeepSeek V4-Flash|DeepSeek-V4-Flash-0731"),
    ("deepseek-r1", "DeepSeek-R1", "deepseek_org", "DeepSeek R1"),
    ("kimi", "Kimi", "moonshot", ""),
    ("kimi-k2", "Kimi K2", "moonshot", "Kimi-K2"),
    ("kimi-k3", "Kimi K3", "moonshot", "Kimi-K3"),
    ("glm", "GLM", "zhipu", "GLM-4|ChatGLM|GLM4"),
    ("minimax-h3", "MiniMax H3", "minimax", "MiniMax-H3"),
    ("abab", "abab", "minimax", ""),
    ("hailuo", "海螺AI", "minimax", "Hailuo|海螺"),
    ("doubao", "豆包", "bytedance", "Doubao"),
    ("seed_model", "Seed", "bytedance", "Doubao Seed"),
    ("seedance", "Seedance", "bytedance", "即梦Seedance"),
    ("seedream", "Seedream", "bytedance", ""),
    ("jimeng", "即梦", "bytedance", "Dreamina"),
    ("ernie", "文心一言", "baidu", "ERNIE|文心|文心大模型"),
    ("hunyuan", "混元", "tencent", "腾讯混元|Hunyuan"),
    ("yuanbao", "腾讯元宝", "tencent", "元宝"),
    ("yi_model", "Yi", "zero_one", "Yi-Large|零一Yi"),
    ("step_model", "Step", "stepfun", "Step-1|Step-2"),
    ("baichuan_model", "Baichuan-4", "baichuan", "百川4"),
    ("minicpm", "MiniCPM", "modelbest", ""),
    ("vidu", "Vidu", "shengshu", ""),
    ("kling", "可灵", "kuaishou", "Kling|可灵AI"),
    ("pixverse", "PixVerse", "aishi", ""),
    ("spark_desk", "讯飞星火", "iflytek", "星火大模型|SparkDesk"),
    # 其它
    ("mistral-large", "Mistral Large", "mistral", "Mixtral"),
    ("command_r", "Command R", "cohere", "Command R+|Command Code Go"),
    ("flux_model", "FLUX", "black_forest", "Flux.1|Flux 1"),
    ("stable-diffusion", "Stable Diffusion", "stability", "SD3|SDXL"),
]

# ===========================================================================
# 3. 产品 product
# ===========================================================================

PRODUCTS = [
    ("chatgpt", "ChatGPT", "openai", "Chat GPT"),
    ("chatgpt-work", "ChatGPT Work", "openai", ""),
    ("codex", "Codex", "openai", "OpenAI Codex|Codex CLI|Codex Security CLI"),
    ("openai-api", "OpenAI API", "openai", ""),
    ("claude-code", "Claude Code", "anthropic", "ClaudeCode"),
    ("claude-desktop", "Claude Desktop", "anthropic", ""),
    ("copilot", "GitHub Copilot", "github", "Copilot|Copilot Workspace"),
    ("microsoft-copilot", "Microsoft Copilot", "microsoft", "M365 Copilot"),
    ("cursor", "Cursor", "anysphere", "Cursor IDE"),
    ("windsurf", "Windsurf", None, "Codeium"),
    ("devin", "Devin", None, "Cognition Devin"),
    ("cline", "Cline", None, ""),
    ("aider", "Aider", None, ""),
    ("opencode", "OpenCode", None, "OpenCode Go"),
    ("openclaw", "OpenClaw", None, ""),
    ("qoder", "Qoder", "alibaba", ""),
    ("bolt_new", "Bolt.new", None, "Bolt new"),
    ("lovable", "Lovable", None, ""),
    ("v0", "v0", "vercel", "v0.dev"),
    ("perplexity_app", "Perplexity Comet", "perplexity", "Comet 浏览器"),
    ("notebooklm", "NotebookLM", "google", "Notebook LM"),
    ("google_search", "Google 搜索", "google", "Google Search|AI Overviews|Google AI Overviews"),
    ("google_earth", "Google Earth", "google", ""),
    ("chrome", "Chrome", "google", "Google Chrome"),
    ("android", "Android", "google", "安卓"),
    ("workspace", "Google Workspace", "google", ""),
    ("azure", "Azure", "microsoft", "Microsoft Azure|Azure AI"),
    ("windows", "Windows", "microsoft", "Windows 11|Win11"),
    ("office365", "Microsoft 365", "microsoft", "Office 365|Office"),
    ("teams", "Microsoft Teams", "microsoft", ""),
    ("bedrock", "Amazon Bedrock", "amazon", "Bedrock"),
    ("sagemaker", "SageMaker", "amazon", ""),
    ("alexa", "Alexa", "amazon", ""),
    ("siri", "Siri", "apple", "Siri AI"),
    ("apple_intelligence", "Apple Intelligence", "apple", ""),
    ("ios", "iOS", "apple", "iOS 18|iOS 19"),
    ("macos", "macOS", "apple", "Mac OS"),
    ("iphone", "iPhone", "apple", ""),
    ("vision_pro", "Vision Pro", "apple", "Apple Vision Pro"),
    ("wechat", "微信", "tencent", "WeChat"),
    ("weixin_mp", "微信公众号", "tencent", "公众号"),
    ("mini_program", "微信小程序", "tencent", "小程序"),
    ("qq", "QQ", "tencent", ""),
    ("wechat_pay", "微信支付", "tencent", "WeChat Pay"),
    ("alipay", "支付宝", "ant_group", "Alipay"),
    ("taobao", "淘宝", "alibaba", "Taobao"),
    ("tmall", "天猫", "alibaba", "Tmall"),
    ("xianyu", "闲鱼", "alibaba", ""),
    ("hema", "盒马", "alibaba", "Freshippo"),
    ("amap", "高德地图", "alibaba", "高德"),
    ("dingtalk", "钉钉", "alibaba", "DingTalk"),
    ("feishu", "飞书", "bytedance", "Lark"),
    ("douyin", "抖音", "bytedance", "Douyin"),
    ("toutiao", "今日头条", "bytedance", "头条"),
    ("xigua", "西瓜视频", "bytedance", ""),
    ("jianying", "剪映", "bytedance", "CapCut"),
    ("baidu_search", "百度搜索", "baidu", ""),
    ("apollo", "Apollo", "baidu", "百度Apollo"),
    ("kunlun_chip", "昆仑芯", "baidu", ""),
    ("harmonyos", "鸿蒙", "huawei", "HarmonyOS|鸿蒙系统"),
    ("ascend", "昇腾", "huawei", "Ascend|昇腾910"),
    ("kirin", "麒麟芯片", "huawei", "Kirin|麒麟"),
    ("mate_series", "华为Mate", "huawei", "Mate 70|Mate60"),
    ("hongmeng_pc", "鸿蒙PC", "huawei", ""),
    ("h100", "H100", "nvidia", "NVIDIA H100"),
    ("h200", "H200", "nvidia", ""),
    ("b200", "B200", "nvidia", "Blackwell"),
    ("gb200", "GB200", "nvidia", "GB300"),
    ("rtx", "GeForce RTX", "nvidia", "RTX|RTX 5090|RTX5090"),
    ("cuda", "CUDA", "nvidia", ""),
    ("nvlink", "NVLink", "nvidia", ""),
    ("robotaxi", "Robotaxi", "tesla", "无人出租车"),
    ("fsd_tesla", "FSD", "tesla", "完全自动驾驶"),
    ("optimus", "Optimus", "tesla", "擎天柱机器人"),
    ("starlink", "Starlink", "spacex", "星链"),
    ("starship", "Starship", "spacex", "星舰"),
    ("instagram", "Instagram", "meta", "IG"),
    ("threads_app", "Threads", "meta", ""),
    ("quest", "Meta Quest", "meta", "Quest 3"),
    ("ray_ban_meta", "Ray-Ban Meta", "meta", "雷朋Meta"),
    ("wanjia", "王者荣耀", "tencent", "Honor of Kings"),
    ("genshin", "原神", "mihoyo", "Genshin Impact"),
    ("honkai", "崩坏：星穹铁道", "mihoyo", "崩铁|Honkai Star Rail"),
    ("arc-agi", "ARC-AGI", "arc_prize", "ARC-AGI-2|ARC-AGI-3|ARC AGI"),
    ("swe-bench", "SWE-bench", None, "SWE bench|SWEBench"),
    ("mmlu", "MMLU", None, ""),
    ("humaneval", "HumanEval", None, ""),
    ("gpqa", "GPQA", None, ""),
    ("slopcodebench", "SlopCodeBench", None, ""),
    ("sglang", "SGLang", None, ""),
    ("vllm", "vLLM", None, ""),
    ("pytorch", "PyTorch", "meta", ""),
    ("tensorflow", "TensorFlow", "google", ""),
    ("jax", "JAX", "google", ""),
    ("triton_lang", "Triton", "openai", ""),
    ("ollama", "Ollama", None, ""),
    ("llama_cpp", "llama.cpp", None, "llama cpp"),
    ("comfyui", "ComfyUI", None, "Comfy UI"),
    ("bestblogs", "BestBlogs", None, "BestBlogs.dev"),
    ("ainews", "AINews", None, "AI News 简报"),
]

# ===========================================================================
# 4. 人物 person
# ===========================================================================

PEOPLE = [
    ("sam_altman", "Sam Altman", "openai", "奥特曼|山姆·奥特曼|阿尔特曼"),
    ("greg_brockman", "Greg Brockman", "openai", "布罗克曼|Brockman"),
    ("ilya_sutskever", "Ilya Sutskever", "ssi", "伊利亚"),
    ("mira_murati", "Mira Murati", "thinking_machines", ""),
    ("jakub_pachocki", "Jakub Pachocki", "openai", ""),
    ("dario_amodei", "Dario Amodei", "anthropic", "达里奥·阿莫代伊"),
    ("daniela_amodei", "Daniela Amodei", "anthropic", ""),
    ("jared_kaplan", "Jared Kaplan", "anthropic", ""),
    ("demis_hassabis", "Demis Hassabis", "google_deepmind", "哈萨比斯"),
    ("sundar_pichai", "Sundar Pichai", "google", "皮查伊"),
    ("satya_nadella", "Satya Nadella", "microsoft", "纳德拉"),
    ("mustafa_suleyman", "Mustafa Suleyman", "microsoft", ""),
    ("mark_zuckerberg", "Mark Zuckerberg", "meta", "扎克伯格|小扎"),
    ("yann_lecun", "Yann LeCun", "meta", "杨立昆"),
    ("elon_musk", "Elon Musk", "tesla", "马斯克|埃隆·马斯克"),
    ("jensen_huang", "Jensen Huang", "nvidia", "黄仁勋|老黄"),
    ("lisa_su", "Lisa Su", "amd", "苏姿丰"),
    ("tim_cook", "Tim Cook", "apple", "库克"),
    ("andy_jassy", "Andy Jassy", "amazon", ""),
    ("andrej_karpathy", "Andrej Karpathy", None, "Karpathy|卡帕西"),
    ("geoffrey_hinton", "Geoffrey Hinton", None, "辛顿|Hinton"),
    ("yoshua_bengio", "Yoshua Bengio", None, "本吉奥|Bengio"),
    ("andrew_ng", "Andrew Ng", None, "吴恩达"),
    ("fei_fei_li", "Fei-Fei Li", "world_labs", "李飞飞"),
    ("lilian_weng", "Lilian Weng", "thinking_machines", "翁荔"),
    ("noam_brown", "Noam Brown", "openai", ""),
    ("emad_mostaque", "Emad Mostaque", None, ""),
    ("aravind_srinivas", "Aravind Srinivas", "perplexity", ""),
    ("alexandr_wang", "Alexandr Wang", "meta", ""),
    ("clement_delangue", "Clement Delangue", "huggingface", ""),
    ("nathan_lambert", "Nathan Lambert", "allen_ai", ""),
    ("simon_willison", "Simon Willison", None, ""),
    ("swyx", "swyx", "latent_space", "Shawn Wang"),
    ("dex_horthy", "Dex Horthy", None, ""),
    ("charlie_holtz", "Charlie Holtz", None, ""),
    ("ben_thompson", "Ben Thompson", "stratechery", ""),
    ("chamath", "Chamath Palihapitiya", None, "Chamath"),
    ("marc_andreessen", "Marc Andreessen", None, "安德森"),
    ("paul_graham", "Paul Graham", None, "PG"),
    ("lenny_rachitsky", "Lenny Rachitsky", None, "Lenny"),
    ("robin_li", "李彦宏", "baidu", "Robin Li"),
    ("pony_ma", "马化腾", "tencent", "Pony Ma|小马哥"),
    ("jack_ma", "马云", "alibaba", "Jack Ma"),
    ("eddie_wu", "吴泳铭", "alibaba", ""),
    ("daniel_zhang", "张勇", "alibaba", ""),
    ("joe_tsai", "蔡崇信", "alibaba", ""),
    ("zhang_yiming", "张一鸣", "bytedance", ""),
    ("liang_rubo", "梁汝波", "bytedance", ""),
    ("liang_wenfeng", "梁文锋", "deepseek_org", ""),
    ("yang_zhilin", "杨植麟", "moonshot", ""),
    ("wang_xiaochuan", "王小川", "baichuan", ""),
    ("kaifu_lee", "李开复", "zero_one", "Kai-Fu Lee"),
    ("zhou_hongyi", "周鸿祎", None, "老周"),
    ("lei_jun", "雷军", "xiaomi", ""),
    ("wang_xing", "王兴", "meituan", ""),
    ("liu_qiangdong", "刘强东", "jd", "东哥"),
    ("colin_huang", "黄峥", "pinduoduo", ""),
    ("ren_zhengfei", "任正非", "huawei", ""),
    ("yu_chengdong", "余承东", "huawei", "余大嘴"),
    ("he_xiaopeng", "何小鹏", "xpeng", ""),
    ("li_xiang", "李想", "li_auto", ""),
    ("william_li", "李斌", "nio", ""),
    ("wang_chuanfu", "王传福", "byd", ""),
    ("tang_xiaoou", "汤晓鸥", "sensetime", ""),
    ("liu_qingfeng", "刘庆峰", "iflytek", ""),
    ("zhang_peng", "张鹏", "zhipu", ""),
    ("li_tong", "李通", "keenon", ""),
    ("keenon", "擎朗智能", None, "Keenon"),
]

# ===========================================================================
# 5. 技术概念 tech —— 入册但**不参与聚类强键**
#    见 §9：强键只用 org/product/model/person。技术词人人都提，拿它连边会糊成一坨。
# ===========================================================================

TECH = [
    ("mcp_protocol", "MCP", None, "Model Context Protocol|模型上下文协议"),
    ("rag_tech", "RAG", None, "检索增强生成"),
    ("rlhf_tech", "RLHF", None, "人类反馈强化学习"),
    ("moe_tech", "MoE", None, "混合专家|专家混合"),
    ("cot_tech", "Chain-of-Thought", None, "思维链|CoT"),
    ("a2a_protocol", "A2A", None, "Agent2Agent"),
    ("lora_tech", "LoRA", None, ""),
    ("quantization", "量化", None, "Quantization|INT8|FP8"),
    ("distillation", "蒸馏", None, "Distillation|知识蒸馏"),
    ("world_model", "世界模型", None, "World Model"),
    ("embodied_ai", "具身智能", None, "Embodied AI"),
    ("vibe_coding", "Vibe Coding", None, "氛围编程"),
    ("context_engineering", "上下文工程", None, "Context Engineering"),
    ("agentic_workflow", "智能体工作流", None, "Agentic Workflow"),
    ("scaling_law", "Scaling Law", None, "缩放定律|规模定律"),
    ("lithography", "光刻机", None, "EUV|光刻"),
    ("hbm", "HBM", None, "高带宽内存"),
    ("evtol", "eVTOL", None, "电动垂直起降"),
]

# 参与聚类强键的实体类型。tech 不在内——理由见上。
CLUSTER_KINDS = frozenset({"org", "product", "model", "person"})

# ===========================================================================
# 6. 模式层用到的正则（§7 层 2）
# ===========================================================================

# 拉丁实体候选：首字母大写，允许内部数字、点、连字符，最多三个词
LATIN_CANDIDATE = re.compile(
    r"\b[A-Z][A-Za-z0-9]*(?:[-.][A-Za-z0-9]+)*"
    r"(?:\s+[A-Z][A-Za-z0-9]*(?:[-.][A-Za-z0-9]+)*){0,2}")

# 版本号型号：Qwen3.8-Max / GPT-5.6 / DeepSeek-V4-Flash
VERSIONED = re.compile(
    r"\b[A-Za-z][A-Za-z]*[-\s]?\d+(?:\.\d+)*(?:[-\s][A-Za-z][A-Za-z0-9]*){0,2}")

# 中文机构：实测「动作词反推」只挖出 20 个候选、一半是噪声，所以中文侧靠后缀
ORG_SUFFIX = re.compile(
    r"([一-鿿]{2,8})(公司|科技|智能|实验室|研究院|研究所|集团|资本|"
    r"控股|银行|证券|基金|传媒|网络|信息|数据|半导体|芯片|机器人|汽车)")

# 中文人名靠述谓词反推，比人名词表准（人名词表永远缺当天冒出来的那个人）
PERSON_PREDICATE = re.compile(
    r"([一-鿿]{2,4})(表示|称|认为|说道|指出|回应|透露|坦言|强调|宣布|"
    r"发文|发推|撰文|预测|警告|谈|坦承|辟谣)")

# 书名号 / 直角引号里的产品名
QUOTED_NAME = re.compile(r"[《「【]([^》」】]{2,20})[》」】]")


def _rows():
    for group, kind in ((ORGS, "org"), (MODELS, "model"), (PRODUCTS, "product"),
                        (PEOPLE, "person"), (TECH, "tech")):
        for eid, display, parent, aliases in group:
            yield eid, display, kind, parent, aliases


_SEP = re.compile(r"[-\s._'’]+")
_HAS_CJK = re.compile(r"[一-鿿㐀-䶿]")


def norm_key(surface: str) -> str:
    """别名与文本片段共用的归一形式：小写 + 抹掉所有分隔符。

    实测语料里 `Qwen3.8-Max` / `Qwen3.8 Max` / `Qwen 3.8 Max` 三种写法同时存在。
    与其枚举变体（总会漏一种），不如两边都抹平：三种全部归到 `qwen3.8max`。

    抹分隔符只对**正则切出来的候选片段**做，不对整篇文本做——
    整篇抹平会把「Claude, Code」黏成 `claudecode`，凭空造出一个实体。
    """
    return _SEP.sub("", surface.strip().lower())


def is_cjk(s: str) -> bool:
    return bool(_HAS_CJK.search(s))


def seed_entities() -> list[dict]:
    """种子词典摊平成 entities 表能直接写入的形状。

    别名分两路存：含中文的走原样子串匹配（中文名里没有分隔符问题），
    纯拉丁的走 norm_key 匹配（大小写、空格、连字符全部等价）。
    """
    out = []
    for eid, display, kind, parent, aliases in _rows():
        latin, cjk = set(), set()
        for a in [display] + [x for x in aliases.split("|") if x.strip()]:
            a = a.strip()
            if not a:
                continue
            if is_cjk(a):
                low = a.lower()
                if len(low) >= 2 and low not in BLOCK_CJK:
                    cjk.add(low)
            else:
                k = norm_key(a)
                if len(k) >= 2 and k not in BLOCK and a.lower() not in BLOCK:
                    latin.add(k)
        out.append(dict(id=eid, display=display, kind=kind, parent=parent,
                        latin=sorted(latin), cjk=sorted(cjk)))
    return out


def seed_count() -> tuple[int, int]:
    ents = seed_entities()
    return len(ents), sum(len(e["latin"]) + len(e["cjk"]) for e in ents)
