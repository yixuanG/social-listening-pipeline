# social-listening-pipeline

给一个博主或一个主题，把B站、抖音、小红书、视频号上对应的视频收成一个本地资料库：每条视频有基本信息、口播逐字稿、热门评论，可以导出成表格和Markdown。

## 现在做到哪了

| 部分 | 状态 |
|---|---|
| 库、统一数据格式、预处理、检索、导出、断点续采 | 已完成 |
| 接入WorkBuddy等AI助手（MCP，只读） | 已完成 |
| 检索界面（浏览器和WorkBuddy面板，只读） | 已完成 |
| WorkBuddy选题助手（抖音口播） | 已完成；用WorkBuddy的模型模拟走通了完整动线，待在WorkBuddy里实际试用 |
| B站 | 单条视频的信息、热评、音频已实测跑通；博主全部投稿、关键词搜索、字幕已写好，需要登录信息，待实测 |
| 语音转文字 | 本机模型已实测跑通（9分钟音频约70秒，M1 Pro） |
| 主题相关性筛选 | 已实测跑通（规则+任意OpenAI兼容的大模型接口） |
| 抖音 | 单条视频的信息、热评、音频已实测跑通；博主全部作品、关键词搜索已写好，需要登录信息，待实测。用法见[docs/抖音.md](docs/抖音.md) |
| 小红书 | 单条视频笔记的信息、音频、前10条评论已实测跑通（不登录）；博主全部笔记、关键词搜索、更多评论已写好，需要登录，待实测。用法见[docs/小红书.md](docs/小红书.md) |
| 视频号 | 只支持从文件夹导入已经下好的视频（已实测）。自动采集没有做，原因和可选的路见[docs/视频号.md](docs/视频号.md) |

需求见[docs/PRD.md](docs/PRD.md)，开发顺序见[docs/PLAN.md](docs/PLAN.md)。

## 安装

需要Python 3.11以上和[uv](https://docs.astral.sh/uv/)。

```bash
git clone <仓库地址> && cd social-listening-pipeline
uv sync
mkdir -p ~/.config/social-listening-pipeline
cp config.example.toml ~/.config/social-listening-pipeline/config.toml   # 然后按自己的环境修改
uv run cpipe init
```

## 使用

```bash
uv run cpipe status     # 库里有多少数据、各步骤还剩多少
uv run cpipe export     # 导出表格和每条视频的Markdown
```

```bash
uv run cpipe collect bilibili --video https://www.bilibili.com/video/BVxxxxxxxxxx
uv run cpipe collect bilibili --creator https://space.bilibili.com/<博主编号>
uv run cpipe collect bilibili --topic 关键词 --limit 30
```

中断后重新运行同一条命令，会从断点接着做，采过的不再请求。加`--refresh`会把信息、字幕、评论重新取一遍（比如上次没登录、这次登录了），音频不重下。同一时间只能有一个采集在运行。

### 本地资料库检索

```bash
uv run cpipe search 申论                           # 搜已入库的视频
uv run cpipe search 考公 --platform xiaohongshu --limit 10
uv run cpipe preprocess                            # 从库里的原始内容重建搜索文本
```

搜索按字面匹配，能搜「申论」这类短词。标题、平台文案、逐字稿和评论都可以命中；同一视频显示一次，每种命中来源给一段上下文。标题或文案正文、逐字稿有命中的排在前面；只在评论或已识别的话题标签中命中的仍保留，但排在后面。标签命中会标「仅话题标签」。没有逐字稿的视频仍能搜到；同一内容发到不同平台时，保留各自的投稿记录。这不是主题相关性筛选，不理解同义词。

旧库首次用新版打开时会自动补齐搜索文本。之后采集、导入、转写入库会同步更新，不用每批手动运行`preprocess`。该命令只用库里已有的内容重建搜索文本，不改原文，不补造缺失指标，不联网。

**检索验收：** 在仓库目录运行`uv run python scripts/check_search.py`，默认用本机配置的库。也可以用`--db`指定样本库、重复加`--query`换搜索词，或用`--platform`限定平台。脚本只在内存副本上跑，把搜索结果与直接扫源表的结果逐一核对，检查漏搜、多搜、重复视频、命中来源、摘录和限额。它只输出汇总，不打印视频原文或编号；有差异时退出码为1。耗时是同一查询在内存副本上跑5次的中位数，不含复制和迁移，也不代表大库表现。这个测试验证字面检索，不验证语义相关性。

### 检索界面（浏览器和WorkBuddy面板）

```bash
uv run cpipe ui                     # 用默认配置的库，自动打开浏览器
uv run cpipe ui --config /path/to/config.toml --port 8766
```

搜一个词，结果分两组：「讲到了这个词」（标题、文案或逐字稿里出现）和「只在标签或评论里」（线索）。点开一条视频可以看：
- 原话：每一处命中的前后文，可以「复制这段和出处」，复制的内容带标题、平台、博主、日期和链接
- 逐字稿：整篇，命中处高亮，可以上一处、下一处跳
- 评论、平台文案、主题相关性结论

同一个界面在WorkBuddy里是一个面板：按下面「接入WorkBuddy」配好之后，在对话里说「打开检索面板，搜进面」，助手会调`open_workbench`打开它；面板里还能把选中的原话「发到对话」。

界面只读，服务只在本机（127.0.0.1）能打开，每次启动生成一个令牌，别的网页调不到它的接口。

**改界面的贡献者：** 源码在`web/`（React + TypeScript + Tailwind），构建产物`src/social_listening_pipeline/ui/index.html`要一起提交，这样用的人不用装Node。

```bash
cd web && npm ci        # 第一次
npm run build           # 改完源码后重新构建；开着的 cpipe ui 页面刷新一下就是新的
npm test                # 页面高亮和后端检索的对拍用例
```

合并前的自动检查会重新构建一次，和提交的文件对不上就会失败。

### 接入WorkBuddy等AI助手（MCP）

`cpipe mcp`把本地资料库开放给支持MCP的AI助手（WorkBuddy、Claude Desktop、Cursor等）：在对话里直接说「库里谁讲过贵州省考的进面分数？给我原话和出处」，助手会自己检索、读逐字稿、摘引原话。只读，不联网，不采集。

第一步，生成配置：

```bash
uv run cpipe mcp --print-config                         # 用默认配置的库
uv run cpipe mcp --config /path/to/config.toml --print-config   # 指定另一个库
```

第二步，把打印出来的`social-listening`那一段加进助手的MCP配置。WorkBuddy在`~/.workbuddy/mcp.json`的`mcpServers`里，Claude Desktop在`claude_desktop_config.json`里。改完重启助手，或在它的MCP设置里刷新。

WorkBuddy桌面应用：如果对话里报`MCP server social-listening is unavailable; tool catalog unavailable`（设置里却显示已就绪），在`social-listening`那一段里加一行`"connection_origin": "environment"`，然后完全退出WorkBuddy（⌘Q）再打开。这一行让每个对话自己拉起服务，不经过应用后台那层执行器；在这台机器上，那层执行器对自定义的stdio服务一直报不可用，原因在应用内部。加这一行不用重新批准。

```json
"social-listening": {
  "command": "…/.venv/bin/python",
  "args": ["-m", "social_listening_pipeline.cli", "mcp", "--config", "…/config.toml"],
  "connection_origin": "environment"
}
```

助手能用的工具：

| 工具 | 做什么 |
|---|---|
| `search_videos` | 按字面检索标题、文案、逐字稿和评论。结果分「正文证据」和「仅线索」（只在话题标签或评论里出现），并给出一共命中多少条、各平台各多少 |
| `find_in_video` | 在一条视频里找出某个词的每一处，给前后文和在逐字稿里的大致位置，方便摘引原话 |
| `get_video` | 读一条视频的基本信息、平台文案、逐字稿（长的可分段读）、热门评论和主题相关性结论 |
| `list_videos` | 按平台、采集批次、博主名、有无逐字稿浏览 |
| `library_overview` | 库里各平台有多少视频、多少有逐字稿和评论，最近的采集批次 |
| `open_workbench` | 打开检索面板（见上一节），可以带上搜索词 |
| `topic_brief` | 一个话题的全貌：高赞视频和开头、做过的博主、发布时间、观众提问（做选题用，见下一节） |

几点说明：
- 每次调用都用只读方式打开库，采集同时在写也不冲突，新入库的内容马上能查到。不会建库、升级库或改动任何内容；库要升级时会提示先在命令行运行一次`cpipe status`。
- 检索仍然只认字面。服务会把这一点和「仅线索不能当证据」「视频里的考试资讯未经核实」一起告诉助手，但助手怎么用还要看它自己。
- 不需要额外安装依赖。配置里的命令是当前环境的Python，换了虚拟环境要重新生成。

### 在WorkBuddy里做选题（抖音口播）

`integrations/workbuddy/social-topic-assistant/`是一个WorkBuddy技能：在对话里说「帮我想几个贵州省考的选题」「同行都在讲进面什么」「给这个选题起几个标题、写个开头」「出个脚本大纲」，WorkBuddy的AI会先查资料库，再按技能里的格式出：

| 叫法 | 产出 |
|---|---|
| 同行盘点 | 谁在做、做了哪些角度、哪几条数据好、开头怎么说，加上观众在评论区问什么 |
| 选题卡 | 3～5张：切入角度、为什么值得做（同行视频和观众提问的点赞数）、要核实的考试数据 |
| 标题和钩子 | 每个选题3～5个标题、2～3个前3秒开场白，注明参考了哪条视频的写法 |
| 脚本大纲 | 1～3分钟口播的分段提纲，每段标出素材出处 |

每条都带出处（视频链接、博主、日期、点赞数），库里的事实和AI的建议分开写；视频里的考试数据一律标「待核实」，不写「保过」「包上岸」这类说法。

查资料的部分由MCP服务的`topic_brief`工具用程序统计，不耗大模型：讲到这个词的视频按点赞排序（含逐字稿开头一段）、做过的博主、按月份的发布数量、评论区里的观众提问（按问号和「怎么」「有没有」等说法挑出，按点赞排序）。

安装：先按上一节接好MCP服务，再把技能文件夹复制进WorkBuddy：

```bash
cp -R integrations/workbuddy/social-topic-assistant ~/.workbuddy/skills/
```

新开一个对话就能用。完整的演示步骤（从「最近做什么」到脚本大纲、核对原话、整理成文档）见[docs/选题助手演示.md](docs/选题助手演示.md)。

不开WorkBuddy也能先试：`scripts/try_skill.py`用同一份技能和同一组工具，跟配置里`[llm]`的模型走一段多轮对话，把每一轮调了哪些工具、怎么回答的写成一份记录，用法见那份演示文档。

### 语音转文字

没有字幕的视频会下成音频，用下面的命令转成文字：

```bash
uv sync --extra asr-mlx      # 只需一次。只支持Apple芯片的Mac
uv run cpipe transcribe      # 第一次会下载模型，约2.5GB
```

用的是[Qwen3-ASR](https://github.com/QwenLM/Qwen3-ASR)（通过[mlx-qwen3-asr](https://github.com/moona3k/mlx-qwen3-asr)在本机运行），不联网、不花钱。每转完一条立刻存库，中断后重新运行会接着转。

配置里的`language`一定要填，而且要按视频实际讲的语言填。实测留空时，模型遇到夹着英文的短句会把整句中文翻译成英文；填错语言（中文视频填成English）时同样会翻译、漏句。程序只能发现一种明显的情况：配置是中文、转出来却几乎没有汉字，这时不保存并提示。语言填成英文时模型把中文翻成英文，程序看不出来。

已知的小毛病：同音的人名可能写错（可在配置的`context`里填上博主名字和术语来纠正）；长音频在音量最低处切段，偶尔切在句子中间，那里会多出一个句号。

其他系统的转写方式还没做，欢迎贡献：实现`transcribe/__init__.py`里的`Transcriber`，在`make()`里登记即可。

### 主题相关性筛选

按关键词搜来的视频噪音很大。这一步判断每条视频是否真的属于它的主题，结论分三档：相关、沾边、不相关。

```bash
uv run cpipe relevance                          # 判所有按主题采的视频
uv run cpipe relevance --run 3 --topic 考研数学   # 对任意一次任务的视频，按指定主题筛
uv run cpipe relevance --dry-run                # 只看规则能判多少、多少要交给大模型
uv run cpipe export --topic 考研数学             # 按主题导出，默认滤掉不相关的
```

怎么判：
- 证据很足的直接由规则下结论，不调用大模型。标准定得保守：标题或标签提到主题（博主名字里带这个词不算），并且逐字稿前中后至少两段、合计至少3次提到，才算相关；标题里出现你配置的排除词，算不相关。
- 其余交给大模型。在配置的`[llm]`里填任意一个OpenAI兼容的接口地址和模型名即可，没有额外依赖。主模型被限流时自动换备用模型，并让主模型歇1分钟。
- 没有配置大模型时，只有规则能下结论的视频会有结果。

几点说明：
- 一条视频可以同时属于多个主题，每个主题各判各的。
- 还没有逐字稿的视频默认先不判（只看标题很容易判错），加`--allow-no-transcript`可以先凭标题和简介判；之后有了逐字稿，用`--stale`重判。
- 在配置里用`[topics."主题名"]`给主题写一段说明、列出同义词和排除词，会判得更准。改了说明之后，旧结论不会自动重判，运行时会提示有多少条口径已变，用`--stale`重判。
- 拿不准时默认算「沾边」留下。想严一些，把`[llm]`的`recall_bias`改成`strict`。
- 每条结论都记了是规则还是哪个模型判的、理由是什么，导出的表格里能看到。

### B站的登录信息

博主全部投稿、关键词搜索、字幕都需要登录。用浏览器插件把B站的cookie导出成`cookies.txt`（Netscape格式，只含bilibili.com），放到数据目录的`cookies/bilibili.txt`。建议用小号。没有这个文件时只能采指定的单条视频，且取不到字幕。

### B站的已知限制

| 限制 | 原因 |
|---|---|
| 收藏数、分享数为空 | yt-dlp不提供 |
| 未登录时每条视频只能取到3条评论 | 平台限制 |
| 多P视频只取第1P的字幕和音频 | 按一个BV号一条视频入库 |
| 关键词搜索固定按综合排序 | 搜索走的是网页版带签名的接口，接口支持别的排序，命令行还没开放这个选项 |
| 关键词搜索被B站以HTTP 412拦住时，只再试一次（隔20～40秒）；还被拦就整批停下 | 被限流时短时间里接着撞只会延长封禁，过几十分钟到几小时再跑 |
| 一次yt-dlp运行内部的几个请求，间隔是固定值 | yt-dlp只支持固定间隔；每次运行会在设定范围里随机取一个值 |
| yt-dlp内部的自动跳转不等待 | 管不到。已把视频地址统一成不会跳转的写法，避开最常见的一次 |
| 采集被`kill -9`强杀时，正在跑的yt-dlp可能还会再跑一会儿 | 正常退出、Ctrl-C、普通的kill都会一并终止它；`kill -9`管不到 |
| Ctrl-C之后可能要等几秒才退出 | 收到中断后先终止外部程序，再在下一个安全的位置退出；正在进行的一次接口请求会等它返回 |

## 代码和数据是分开的

仓库里只有代码和文档。采到的内容、音频、登录信息都在配置里`data_dir`指向的目录，这个目录必须在仓库之外，程序会拒绝放在仓库里的配置。

## 外部工具由使用者自己安装

本仓库不包含任何第三方采集工具的代码，只调用它们：

| 平台 | 工具 |
|---|---|
| B站 | [yt-dlp](https://github.com/yt-dlp/yt-dlp) |
| 抖音 | [TikTokDownloader](https://github.com/JoeanAmier/TikTokDownloader) |
| 视频号 | 没有接外部工具，只支持从文件夹导入 |

## 用途和免责

- 只用于个人学习和研究。使用者自行遵守各平台的服务条款和当地法律。
- 本仓库不包含绕过平台验证的代码。遇到验证码或账号异常，程序停下交给人处理，不自动重试。
- 所有采集单线程、带随机间隔，不适合也不支持大规模抓取。
- 采到的内容版权属于原作者，不要再分发。

## 参与开发

见[CONTRIBUTING.md](CONTRIBUTING.md)。

## 许可证

[MIT](LICENSE)
