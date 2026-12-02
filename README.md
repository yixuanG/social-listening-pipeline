# social-listening-pipeline

给一个博主或一个主题，把B站、抖音、小红书、视频号上对应的视频收成一个本地资料库：每条视频有基本信息、口播逐字稿、热门评论，可以导出成表格和Markdown。

## 现在做到哪了

| 部分 | 状态 |
|---|---|
| 库、统一数据格式、导出、断点续采 | 已完成 |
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
