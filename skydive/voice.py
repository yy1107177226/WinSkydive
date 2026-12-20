VOICE_COMMANDS = {
    "暂停": "pause",
    "暂停任务": "pause",
    "暂停一下": "pause",
    "停一下": "pause",
    "继续": "resume",
    "继续任务": "resume",
    "继续吧": "resume",
    "恢复": "resume",
    "恢复任务": "resume",
    "停止": "stop",
    "停止任务": "stop",
    "停止吧": "stop",
    "结束任务": "stop",
    "结束": "stop",
    "取消任务": "stop",
}

_PUNCTUATION = "，。！？!?,. \t\r\n"


def map_command(text):
    normalized = "".join(str(text or "").split()).strip(_PUNCTUATION)
    return VOICE_COMMANDS.get(normalized)
