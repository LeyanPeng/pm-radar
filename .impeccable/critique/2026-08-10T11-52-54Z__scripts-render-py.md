---
target: scripts/render.py
total_score: 20
max_score: 40
na_heuristics: 
p0_count: 1
p1_count: 3
timestamp: 2026-08-10T11-52-54Z
slug: scripts-render-py
---
Method: dual-agent (A: design review · B: detector + browser evidence)

## Design Health Score

| # | Heuristic | Score | Key Issue |
|---|-----------|-------|-----------|
| 1 | Visibility of System Status | 2 | 18,932px 桌面 / 31,053px 手机，无进度、无已读、无续读；.missing 逐条报错但无页面级汇总 |
| 2 | Match System / Real World | 3 | 长青 / 探索位 / aihot 精选 是流水线词汇泄漏到阅读面；「昨日新增 0 篇」与读者理解的「新」矛盾 |
| 3 | User Control and Freedom | 1 | ✕没用 永久写库、无确认、无撤销，catch(e){} 吞掉失败；条目降到 1.93:1 |
| 4 | Consistency and Standards | 2 | .perm 选择器重复（render.py:201 与 :393），后者胜出，角标撑出顶栏（实测 top=-13px / 56px 栏） |
| 5 | Error Prevention | 2 | 唯一破坏性操作无确认；form.search input:focus{outline:none}，全表 0 处 :focus-visible |
| 6 | Recognition Rather Than Recall | 2 | 序号全局 01-24 而档位每桶重排；目录不含档位；a{color:inherit} 抹掉 :visited |
| 7 | Flexibility and Efficiency | 1 | 无跳转链接、无键盘导航、无全展开/收起、无档位筛选。每日重复读者每天同样 35 屏 |
| 8 | Aesthetic and Minimalist | 2 | 手机首屏 96% 是导航：第一条标题在 y=809 / 844；AI/商业 标签出现在 60/60 条，零信息量 |
| 9 | Error Recovery | 2 | .missing 文案优秀（点名缺口 + 打印修复命令）但无聚合、无页面级横幅 |
| 10 | Help and Documentation | 3 | TIER_HINT 是真正的就地帮助，但在 6 处 .tierhead 逐字重复 |
| **Total** | | **20/40** | **Acceptable —— 骨架体面，判断层不可见** |

无一项 n/a：这是单人每日重复使用的工具，第 7、10 条同样适用。

## Design Specificity Verdict

**独到的细节，装在一副通用骨架上，而骨架与产品主张相矛盾。**

真正为本产品所写：手绘雷达标志；朱砂/黛青双色 + e/w 变体；size-adjust 按 unicode-range 只放大拉丁；oldstyle→lining 数字诊断；拒绝卡片并写下理由。

但外壳（56px 顶栏 + 242px 左栏 + 730px 正文 + 发丝线列表 + 药丸 details）是 Notion/Stripe 文档站的标准骨架。

要害：**视觉权重给了抓取到的东西，没给产品自己生产的东西。** .item h3（原文标题）20.5px / 16.56:1；.verdict（「值不值得看」，产品存在的全部理由）16px 常规、200-278 字、5 行、无内部强调；.tierhead b（必读/值得读/可扫读）11.5px，全页最小，且不在目录里。

`.verdict b{box-shadow:...}` 这条高亮规则**从未触发过** —— render.py:663 `verdict = esc(verdict)` 会把 `<b>` 转义掉，结构上不可能生效。

## Deterministic scan

detect.mjs 静态模式 exit 2 / 7 findings（side-tab ×5、layout-transition ×1、em-dash-overuse 咨询级）。
浏览器引擎模式 240 findings / 237 元素：line-length 135、undersized-ui-text 71、low-contrast 24、side-tab 6、flat-type-hierarchy 1、cream-palette 1。

**确认为误报**：low-contrast ×24（读的是 background-size:0 的 hover 下划线渐变，真实 16.56:1）；line-length ×135（按 0.5em/字符估算，本文 78-84% 是中日韩字符，实测中位 42.4 字/行，在 30-45 舒适区内）；layout-transition（只是搜索框聚焦变宽）；cream-palette（是刻意的纸色主题）。
**确认为真**：undersized-ui-text 71 处 10.5px 标签；side-tab 6 处；flat-type-hierarchy（16 档字号挤在 10.5-20.5px，比值仅 2.0:1）。

无可用的浏览器覆盖层：环境不合成画面，截图超时；已改用注入检测引擎取得上述数据。

## What's Working

1. **失败策略与承载它的文案。** .missing 从不编造：「概括缺失 —— 下面是原文摘要，不是本产品的判断：」，摘抄缺失直接打印修复命令。esc() 保留整数 0 让空板块显示「0 篇」。
2. **排版是量出来的，不是眼估的。** 拉丁 size-adjust 实测 +8.8% 而汉字不变；深色主题对比度是重新推导而非反转（15.18 / 7.49 / 4.98）；行长 43.4 汉字/行。
3. **动画纪律。** @keyframes rise 刻意不从 opacity:0 起步，失败模式写进注释。

## Priority Issues

**[P0] .perm 选择器冲突，权限角标会撑破顶栏**
render.py:201 `.perm{position:relative}` 与 :393 `.perm{border/padding/margin-bottom}`（正文横幅时代的孤儿）同优先级，后者胜出。实测注入真实角标：116.4×55px、top=-13px、.tools 36.8→81px、overflowsTopbar=true。今天不可见只因 7 项权限全部 resolved。它恰恰在「有东西没拿到」的那天出现 —— 最需要页面可信的那天。
修：删掉 :393 整块（`_perm_chip` 是唯一发射者，横幅已无生产者），或改名 .permbanner。
命令：/impeccable polish

**[P1] 导出的 HTML 离线打开时 60 条原文链接全是死的**
实测 out/2026-08-08.html：`/go/{id}` 相对链接 60 条，外链 0 条。file:// 打开时解析成 file:///C:/go/6139 → 404。而模块文档明写「断网也要能从磁盘打开」。Markdown 导出写的是真实 url_canonical，HTML 从来没有。
修：export() 传 offline 标志到 page()/_insight()，把 /go/{aid} 换成 url_canonical（digest_body 的 SELECT 加一列即可），并像打印样式那样剥掉 .acts。
命令：/impeccable harden

**[P1] 手机首屏 96% 是导航，第一条标题在 y=809 / 844**
实测 390×844：顶栏 143 + 目录 270 + 行业洞见 444 + 昨日新增 535 + 「今日无新增」597 + 第一档 753 + 标题 809。桌面正常（y=466）。手机正是他的晨间扫读设备。
修：窄屏把 .rail 收成一行横向 chip（270→~46px）或整体隐藏；空板块不给完整标题排场，改成底部一行「昨日新增、长青：本次无」。
命令：/impeccable adapt

**[P1] 层级倒挂，产品自己的判断是页面上最弱的元素**
实测 h2.sec 18px(一级) / .bucket b 22px(二级) / .tierhead b 11.5px(三级) / .item h3 20.5px(四级)。字号顺序 22>20.5>18>11.5，与结构顺序 1>2>3>4 完全相反。间距 60/46/38px，三级层级只差 1.58 倍。
修：h2.sec→20-21px、.bucket b→17-18px（或直接删掉「行业洞见」这层）；间距拉成 72/40/28；.tierhead b→13px 并进目录。
命令：/impeccable typeset

**[P2] 学习闭环依赖的两个控件默认态低于可读阈值**
.acts{opacity:.55} → 按钮文字有效对比度 2.18:1（浅）/ 2.34:1（深），11.5px。边框 1.12:1，等于不可见。桌面指针用户静止时始终如此。源码注释写着「按钮看不见就没人点」，却停在一个看不清的值上。
修：默认 opacity .8；边框提到 3:1 以上；标签用 --ink2；min-height 32/44px。
命令：/impeccable polish

**[P3] 「AI 味」的来源是均匀性，不是字体和配色**
实测 24 条目高 306-394px、均值 ~358、σ<25；24 条概括 200-278 字，无一例外；AI/商业 标签 60/60 条；每个层级都印计数；TIER_HINT 在 6 处逐字重复。**页面上没有任何东西曾经更大、更短、或被省略。**
修：给当天一个头条（第一档第一条放大、摘抄默认展开），其余缩小；计数只印在决策相关处；档位提示每节说一次。
命令：/impeccable bolder

## Persona Red Flags

**老花 / 中年远视**：.meta 12px、.nmeta 11.5px @5.06:1 承载信源与时间（判断可信度的两个事实）；.tierhead b 11.5px 是产品自己的结论；.chip 10.5px ×71 处。且缩放不是出路：1440px 屏 200% 缩放后有效宽 720px < 1000px 断点，缩放会把页面翻进手机布局并把 270px 目录塞回顶部 —— 越放大越难用。

**单手持机、通勤中断**（用户自述场景）：60×27px 的「✕没用」无确认无撤销，位于 31,053px 滚动路径的拇指区，地铁一颠就永久误训模型；App 切换回来无滚动恢复；去新闻的唯一入口是 15,033px 之外的目录链接。

**键盘 / 屏幕阅读器**：六条路由**全部 0 个 h1**；.bucket 与 .tierhead 是 div，整个「时间×档位」架构对标题导航不可见 —— 读屏听到 h2 行业洞见 之后是 24 个平铺 h3；无跳转到正文的链接；全表 0 处 :focus-visible，且 form.search input:focus{outline:none} 移除了唯一显式指示器；.pages a.on 无 aria-current；两个 nav 与 aside 均无标签。

## Minor Observations

- 桌面左栏 242×844px 只装了 206px 内容，594px 恒久空置，占掉 19% 视口宽而正文被压在 730px。
- 945px 档是最差且真实存在的状态（半屏窗口/iPad 横屏）：.read{max-width:none} 丢掉 730px 上限，实测 54.6 汉字/行。
- .tdate 12.5px @4.73:1 —— 日更产品最重要的定位事实，是屏幕上最小的字。
- 深色纸纹是浅色的 2.2 倍（.11 vs .05），OLED 低亮度下可能像传感器噪点。
- 打印丢掉全部 117 条引文（闭合的 details 仍按收起打印）。
- 序号两种颜色：.rank 用 --ink3 灰，ol.news 计数器用 --c2 青。
- 未声明 color-scheme，深色下 UA 滚动条与表单仍是浅色。
- /pool 页 375px 下 1209 个交互元素里 1059 个小于 44px，DOM 3,318 节点、54,357px 高。

## Questions to Consider

1. 为什么需要「行业洞见」这层章节标题？删掉它少一级层级、首屏回收 ~140px。
2. 时间是对的主轴吗？08-08 昨日新增 0 篇而本周 15 篇。产品的主张是「值不值得看」，不是「什么时候发的」。
3. 这个产品的**结尾**是什么？现在是 30,000px 之后一行 12px 页脚。日更仪式没有收尾帧，就没有「今天看完了」。
4. 每天采集 60 条的 impression/dwell/expand/click/fav/dismiss，一条都不回显给读者。读者看不到系统学到了什么，凭什么信任这个排序？
5. 摘抄是 feed 给不了的唯一东西，却锁在 112×29px、边框 1.24:1 的药丸后面，默认收起 24 次。第一档的提示明写「摘抄可代替读全文」—— 那它还该默认收起吗？
6. 「少 AI 味」可能不是 CSS 能修的。24 条概括 200-278 字是提示词约束，不是样式表约束。
