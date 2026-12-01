# 参与开发

## 第一次上手

```bash
uv sync
git config core.hooksPath scripts/hooks   # 拦住误推main
uv run pytest                          # 不需要任何账号，也不发网络请求
uv run ruff check .
uv run python scripts/check_no_data.py
```

三条都过，环境就没问题。

## 改动怎么进主分支

1. 先开一张任务单（或认领已有的），写清要做什么。避免两个人做同一块。
2. 从`main`拉分支，名字写成`平台或模块/做什么`，例如`douyin/creator-videos`。
3. 提合并请求，按模板填写。
4. 自动检查全部通过，并且至少一位其他人同意后，压成一条记录合并。

`main`不接受直接推送，包括仓库所有者。仓库私有期间GitHub不提供强制保护，靠上面那条`git config`启用的本机拦截和大家自觉；公开或升级后改为GitHub强制。

## 三条硬规则

**数据和登录信息不进仓库。** 采到的内容、音频、cookie、配置文件都放在配置里的`data_dir`。提交前跑一遍`scripts/check_no_data.py`。测试用的样例数据要脱敏：去掉真实的用户名、头像地址、cookie、令牌。

**统一数据格式和库结构是所有人共用的。** 改`models.py`或`db.py`里的表结构时，合并请求里要单独写明，把`SCHEMA_VERSION`加一，并说明旧库怎么迁移。

**不提交绕过平台验证的代码。** 遇到验证码、滑块、账号异常，程序应该停下并提示人来处理。

## 认领一个平台要交付什么

每个平台在`src/social_listening_pipeline/platforms/`下有自己的目录，互不依赖。

| 交付物 | 说明 |
|---|---|
| 数据转换 | `normalize_video`、`normalize_creator`、`normalize_comments`：平台原始数据转成`models.py`里的格式 |
| 样例数据和测试 | `tests/fixtures/<平台>/`下放脱敏的真实返回，测试只测转换，不发请求 |
| 采集 | 按博主、按关键词；请求间隔读配置；每条视频做完一步就调用`db.mark`，开始前先查`db.is_done` |

B站目录是可以照着写的例子。

## 不要写死个人环境

大模型地址、转写方式、数据目录都从配置读。代码里不要出现某个人电脑上的地址或路径。

## 代码风格

`ruff`管格式和常见错误，配置在`pyproject.toml`。注释和文档用中文，写给不了解背景的同事看。
