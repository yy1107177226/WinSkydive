"""Small, bounded browser plans. Never queue arbitrary model actions."""
import re
from types import SimpleNamespace

from .desktop import is_blocked_task, requires_confirmation, validate_action


def plain_query(text):
    return bool(re.fullmatch(r"[\u3400-\u9fffA-Za-z0-9 ]{2,120}", text)
                and text.strip() and not is_blocked_task(text))


def local_plan(instruction):
    repeat = re.fullmatch(r"(?:请)?(?:帮我)?(?:(放大|缩小)([两二三23])次|"
                          r"(?:向|往)(上|下)翻([两二三23])页)", instruction.strip(" 。！!"))
    if repeat:
        keys = {"放大": ["ctrl", "plus"], "缩小": ["ctrl", "minus"],
                "上": ["pageup"], "下": ["pagedown"]}[repeat[1] or repeat[3]]
        count = 2 if (repeat[2] or repeat[4]) in "两二2" else 3
        return checked_plan(instruction, [{"type": "key", "keys": keys} for _ in range(count)])
    match = re.fullmatch(
        r"(?:请)?(?:帮我)?(?:在网上|在浏览器[里中]?|用浏览器|全网|网页)?"
        r"(?:搜索一下|搜索|搜一下|搜一搜)[ ：:]*(.*)", instruction.strip(" 。！!"))
    if not match:
        return None
    query = match[1].strip()
    if not plain_query(query) or re.search(
            r"^结果|^框|然后|接着|再帮|之后|并且|并打开|并点击|并帮|再打开|再点击|第一[个条]|搜索结果|"
            r"总结|整理|不要|别提交|站内|页面内|当前页|\b(?:then|and open)\b", query, re.I):
        return None
    actions = [{"type": "key", "keys": ["ctrl", "l"]},
               {"type": "type", "text": query},
               {"type": "key", "keys": ["enter"]}]
    try:
        return checked_plan(instruction, actions)
    except ValueError:
        return None


def local_lead(instruction):
    """Only split explicit browser commands followed by a read-only question."""
    parts = re.fullmatch(r"(.+?)[，, ]*(?:然后|接着)[，, ]*(?:请)?(?:帮我)?"
                         r"(?:总结|概括|整理|读一下|告诉我|分析|比较|查找).{0,150}",
                         instruction.strip())
    if not parts or re.search(r"不要|别搜|不搜索|取消|不用|先别|等我|别提交", instruction):
        return None
    plan = local_plan(parts[1])
    if plan:
        try:
            return checked_plan(instruction, plan)
        except ValueError:
            return None
    return None


def checked_prefix(instruction, prefix):
    """Streaming may start only reversible browser navigation before final validation."""
    if len(prefix) == 1:
        first = validate_action(prefix[0])
        if first["type"] != "key" or first["keys"] not in (
                ["ctrl", "l"], ["pagedown"], ["pageup"], ["ctrl", "plus"], ["ctrl", "minus"]):
            raise ValueError("不支持的流式首步")
        review, _ = requires_confirmation(instruction, False,
            SimpleNamespace(action=first, risk="safe", risk_reason=""))
        if review:
            raise ValueError("当前任务不可提前执行")
        return [first]
    if len(prefix) != 2:
        raise ValueError("流式动作数量有误")
    return checked_plan(instruction, prefix)


def checked_plan(instruction, raw):
    """Validate the entire plan before dispatching even the first keystroke."""
    if not isinstance(raw, list) or not 2 <= len(raw) <= 3:
        raise ValueError("连续操作仅支持 2 至 3 步")
    actions = [validate_action(item) for item in raw]
    keys = [item.get("keys") for item in actions]
    search = (keys[0] == ["ctrl", "l"] and actions[1]["type"] == "type"
              and plain_query(actions[1]["text"])
              and (len(actions) == 2 or keys[2] in (["enter"], ["return"])))
    paging = (keys[0] in (["pagedown"], ["pageup"], ["ctrl", "plus"], ["ctrl", "minus"])
              and all(k == keys[0] for k in keys))
    if not (search or paging):
        raise ValueError("不支持此组合，请观察屏幕后改用单步操作")
    for index, action in enumerate(actions):
        # Enter is conditional on an exact native address-bar check at dispatch.
        decision = SimpleNamespace(action=action, risk="safe", risk_reason="")
        review, _ = requires_confirmation(instruction, False, decision,
                                          verified_search=search and index == 2)
        if review:
            raise ValueError("需确认的操作请分步执行")
    return actions
