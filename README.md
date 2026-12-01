# content-pipeline

给一个博主或一个主题，把B站、抖音、小红书、视频号上对应的视频收成一个本地资料库：每条视频有基本信息、口播逐字稿、热门评论，可以导出成表格和Markdown。

## 现在做到哪了

| 部分 | 状态 |
|---|---|
| 库、统一数据格式、导出、断点续采 | 已完成 |
| B站 | 数据转换已完成，采集进行中 |
| 语音转文字 | 未开始 |
| 主题相关性筛选 | 未开始 |
| 抖音、小红书、视频号 | 未开始，可认领 |

需求见[docs/PRD.md](docs/PRD.md)，开发顺序见[docs/PLAN.md](docs/PLAN.md)。

## 安装

需要Python 3.11以上和[uv](https://docs.astral.sh/uv/)。

```bash
git clone <仓库地址> && cd content-pipeline
uv sync
mkdir -p ~/.config/content-pipeline
cp config.example.toml ~/.config/content-pipeline/config.toml   # 然后按自己的环境修改
uv run cpipe init
```

## 使用

```bash
uv run cpipe status     # 库里有多少数据、各步骤还剩多少
uv run cpipe export     # 导出表格和每条视频的Markdown
```

采集命令随各平台完成后补充。

## 代码和数据是分开的

仓库里只有代码和文档。采到的内容、音频、登录信息都在配置里`data_dir`指向的目录，这个目录必须在仓库之外，程序会拒绝放在仓库里的配置。

## 外部工具由使用者自己安装

本仓库不包含任何第三方采集工具的代码，只调用它们：

| 平台 | 工具 |
|---|---|
| B站 | [yt-dlp](https://github.com/yt-dlp/yt-dlp) |
| 抖音 | [TikTokDownloader](https://github.com/JoeanAmier/TikTokDownloader) |
| 视频号 | [wx_channels_download](https://github.com/ltaoo/wx_channels_download) |

## 用途和免责

- 只用于个人学习和研究。使用者自行遵守各平台的服务条款和当地法律。
- 本仓库不包含绕过平台验证的代码。遇到验证码或账号异常，程序停下交给人处理，不自动重试。
- 所有采集单线程、带随机间隔，不适合也不支持大规模抓取。
- 采到的内容版权属于原作者，不要再分发。

## 参与开发

见[CONTRIBUTING.md](CONTRIBUTING.md)。

## 许可证

[MIT](LICENSE)
