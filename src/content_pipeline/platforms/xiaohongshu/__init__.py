"""小红书。计划用，还没实现。

认领这一块的人需要交付：
- normalize_video / normalize_creator / normalize_comments：平台原始数据转统一格式；
- tests/fixtures/xiaohongshu/下一份脱敏的真实返回样例，以及对应的测试；
- collect：按博主、按关键词采集，遵守配置里的请求间隔，遇到验证码立刻停。
"""

PLATFORM = "xiaohongshu"
