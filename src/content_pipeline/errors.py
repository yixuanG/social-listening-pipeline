"""采集过程中两类必须分清的失败。"""


class RiskControl(Exception):
    """平台风控：限流、要求验证码、账号异常。整批立刻停下，不重试。"""


class ItemUnavailable(Exception):
    """这一条视频本身不可用：已删除、仅会员、地区限制。标记跳过，继续下一条。"""


class ToolMissing(Exception):
    """外部工具没装。"""


class LoginRequired(Exception):
    """这个操作需要登录信息，但没有提供，或已经失效。整批立刻停下。"""
