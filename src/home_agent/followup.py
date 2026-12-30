"""Local addressee and relevance check for speech without a wake word.

Only fixed, synthetic examples are cached. Neither the question nor the new
utterance goes to the conversation agent to decide whether it was addressed.
"""

from __future__ import annotations

import http.client
import json
import threading
from functools import cache
from typing import Callable

import numpy as np


# Independent of the household and its tools. The four groups model speech
# acts, including elliptical continuations that share few words with an answer.
_EXAMPLES = (
    ("你能重复一下吗", "为什么呢", "然后发生了什么", "再详细解释一下", "请继续说",
     "怎么计算出来的", "刚才那段太快了", "我没听清，可以再说一次吗", "你是怎么知道的",
     "这是什么意思呀", "你刚才说的内容发给我", "他后来怎么样了", "接下来呢",
     "发我微信吧", "发到我微信上", "再说一遍"),
    ("那下周呢", "那另一件呢", "那他呢", "那我的那个呢", "再加五是多少", "换成他会怎么样",
     "如果换一个地方呢", "那我们能出去玩吗", "几点开始", "那还有多长时间", "有多少个",
     "再帮我查一下上周的", "那要穿什么", "会不会太热", "可以换个时间吗", "下一步要怎么办",
     "那深圳呢", "具体在哪儿", "那上午呢", "另外一把呢", "再乘三", "那有几个呢",
     "那什么时候回来", "哪一个位置"),
    ("不对，我问的是今天", "我刚才说错了", "我说的是广州", "我不是问这个", "更正一下，改成下周四",
     "不是他，是我", "错了，刚才那个数字不对", "我指的是上一次", "不是上午，是下午", "不对，是两点",
     "我想问的是另一个", "我问的是上个星期", "不是这个，我说的是另一把", "你刚才听错了",
     "不是，我要查的是另一种", "我刚才问的是下个星期的价格", "不是三十，是二十"),
    ("妈妈你先走吧", "过来吃饭啦", "帮我递一下纸巾", "去刷牙", "你怎么还没准备好",
     "晚点我有事，自己去吧", "你别捣乱", "你写完作业了吗", "我知道了", "我没在叫你",
     "你吃了吗", "你帮我开一下门", "明天记得带东西", "爸爸你快过来", "等我一下",
     "你到底在干嘛", "快点收拾书包", "我在跟别人讲话", "好的，谢谢", "外面天气真好",
     "今天星期几了", "把那个给我", "我在找我自己的东西", "桌上有个东西", "我去上班",
     "现在几点了", "这个真不错啊", "快点走了", "我说的不是你", "这个我知道", "是你的还是我的",
     "我问的是他，跟你没关系", "你找谁", "走吧", "真是个好天气啊"),
)


def _ollama(path: str, payload: dict, *, timeout: float = 3) -> dict:
    # Fixed loopback socket. Never use a system proxy or follow redirects.
    conn = http.client.HTTPConnection("127.0.0.1", 11434, timeout=timeout)
    try:
        conn.request("POST", path, json.dumps(payload).encode(), {"Content-Type": "application/json"})
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError("local model unavailable")
        return json.loads(response.read(2_000_000))
    finally:
        conn.close()


def _embed(texts: list[str]) -> np.ndarray:
    # The longest input is 320 characters, up to 1,281 tokens with byte fallback.
    result = _ollama("/api/embed", {
        "model": "qwen3-embedding:0.6b", "input": texts, "truncate": False,
        "options": {"num_ctx": 1536},
    })
    vectors = np.asarray(result["embeddings"], dtype=float)
    if vectors.shape != (len(texts), 1024) or not np.isfinite(vectors).all():
        raise ValueError("invalid embedding batch")
    norms = np.linalg.norm(vectors, axis=1, keepdims=True)
    if np.any(norms == 0):
        raise ValueError("empty embedding")
    return vectors / norms


@cache
def _weights() -> np.ndarray:
    """Small ridge classifier fitted once to example embeddings, never to family speech."""
    x = _embed([text for group in _EXAMPLES for text in group])
    y = np.repeat(np.eye(len(_EXAMPLES)), [len(group) for group in _EXAMPLES], axis=0)
    return x.T @ np.linalg.solve(x @ x.T + 0.45 * np.eye(len(x)), y)


_weights_lock = threading.Lock()


def prepare_followup_weights() -> np.ndarray:
    # functools.cache alone can run two first calls concurrently. Only share
    # the required fit, never make a live check wait for optional warmup I/O.
    with _weights_lock:
        return _weights()


_FOLLOWUP_PROMPT = """你是客厅语音助手的追问判断器。根据上一轮问答，判断刚听到的新话语是不是对助手说的。只输出数字：
0 = 无关：家人互相聊天、自言自语、感叹（如“哇九点”“真不错”）、工作生活旁白、个人经历陈述（如“我也去过那儿”）、未说完的碎句，或只是复述助手刚才的话，没有向助手提问、发指令或回答助手的问题。
1 = 继续追问或回应助手：明确接着上一轮向助手提问、发指令（如“再说一遍”“发给我”“发我微信吧”“换一个”“那明天呢”“风大吗”），或直接回答助手上一轮提出的问题或确认请求（如助手刚问“确认要……吗？”或“需要……吗？”，新话语说“确认”“好的”“好”“开吧”“关吧”“取消”“算了”“不用了”）。
2 = 纠正改口：必须明确指出助手听错/答错，或带明确否定改口说明自己原本想问什么（如“不对，我问的是X”“不是X，是Y”“我说错了”）。没有明确否定改口的陈述句不要输出2。
不确定一律输出0。"""
_FOLLOWUP_EXAMPLES = (
    ("明天天气怎么样？", "明天有雨，出门带伞。", "你把桌上的杯子递给我。", 0),
    ("明天天气怎么样？", "明天有雨，出门带伞。", "那后天呢？", 1),
    ("明天天气怎么样？", "明天有雨，出门带伞。", "不对，我问的是后天。", 2),
    ("今天天气怎么样？", "今天晴，最低零下五度，最高三度。", "先接着改文档吧。", 0),
    ("今天天气怎么样？", "今天晴，最低零下五度，最高三度。", "哇，零下五度。", 0),
    ("这周有什么安排？", "周五下午有游泳课。", "我只有上过那节游泳。", 0),
    ("今天有什么课？", "下午五点有美术课。", "发我手机上吧。", 1),
    ("今天天气怎么样？", "今天晴，微风。", "我没听清，再说一遍。", 1),
    ("三百四十七乘以二十九是多少？", "等于一万零六十三。", "再减去六十三呢？", 1),
    ("明天天气怎么样？", "明天有雨，出门带伞。", "你明天记得锁门。", 0),
    ("妈妈几点来接我？", "妈妈下午三点半过来接你。", "妈妈你快点。", 0),
    ("明天天气怎么样？", "明天有雨，出门带伞。", "那适合带孩子去公园吗？", 1),
    ("明天天气怎么样？", "明天有雨，出门带伞。", "不是明天，我说的是周六。", 2),
    ("今天有什么安排？", "上午开会，下午接孩子。", "感觉现在这个反应挺快的，它主要。", 0),
    ("帮我把车里空调打开。", "确认要按当前设定温度打开前排空调吗？确认请回复确认，取消请说取消。", "确认。", 1),
    ("帮我把车里空调打开。", "确认要按当前设定温度打开前排空调吗？确认请回复确认，取消请说取消。", "好的，开吧。", 1),
    ("帮我把车里空调打开。", "确认要按当前设定温度打开前排空调吗？确认请回复确认，取消请说取消。", "算了，不用了。", 1),
    ("帮我把车里空调打开。", "确认要按当前设定温度打开前排空调吗？确认请回复确认，取消请说取消。", "妈妈你过来吃饭吧。", 0),
)
_CLASS_LABELS = {"0": "ignore", "1": "follow", "2": "correct"}


def _format_case(question: str, answer: str, utterance: str) -> str:
    parts = [f"上一问：{question[:120]}"]
    if answer:
        parts.append(f"上一答：{answer[-160:]}")
    parts.append(f"新话语：{utterance[:160]}")
    return "\n".join(parts)


def _classify_followup(question: str, answer: str, utterance: str) -> str | None:
    """Keep an invalid response distinct from a valid '0' (ignore) for warmup."""
    messages = [{"role": "system", "content": _FOLLOWUP_PROMPT}]
    for eq, ea, eu, label in _FOLLOWUP_EXAMPLES:
        messages.extend([
            {"role": "user", "content": _format_case(eq, ea, eu)},
            {"role": "assistant", "content": str(label)},
        ])
    messages.append({"role": "user", "content": _format_case(question, answer, utterance)})
    result = _ollama("/api/chat", {
        "model": "qwen3:1.7b",
        "messages": messages,
        "format": {"type": "integer", "enum": [0, 1, 2]},
        "think": False,
        "stream": False,
        "options": {"temperature": 0, "num_predict": 5, "num_ctx": 2048},
    }, timeout=7)
    if not isinstance(result, dict) or result.get("done") is not True:
        return None
    message = result.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return _CLASS_LABELS.get(content.strip()) if isinstance(content, str) else None


def warm_followup_models(cancelled: Callable[[], bool]) -> bool:
    """Prime both runners with synthetic text, including the fixed chat prefix."""
    prepare_followup_weights()
    if cancelled():
        return False
    question, answer, utterance = "一加一等于几？", "二。", "那再加一呢？"
    # Cached classifier weights outlive Ollama's idle timeout.
    _embed([utterance, question, answer])
    if cancelled():
        return False
    return _classify_followup(question, answer, utterance) is not None


def expects_reply(answer: str) -> bool:
    """True when the assistant's recent reply asks a question or requests confirmation."""
    if not answer:
        return False
    recent = answer[-320:]
    return "？" in recent or "?" in recent or "请确认" in recent or "请回复" in recent


def judge_followup(question: str, answer: str, utterance: str) -> str:
    if not question or not utterance or len(utterance) > 160:
        return "ignore"
    weights = prepare_followup_weights()
    spoken, *context = _embed([utterance, question[:240]] + ([answer[-320:]] if answer else []))
    topic = max(spoken @ part for part in context)
    continuation, follow, correction, aside = spoken @ weights
    related = continuation + follow
    asking = expects_reply(answer)

    # Stage 1: fast local embedding screen rejects clear echoes and side speech.
    # When the assistant just asked a question or requested confirmation, short
    # replies like "确认"/"好的"/"取消" share few words with the prompt and need
    # Stage 2's full context rather than a static speech-act gate.
    if topic >= 0.94:
        return "ignore"
    maybe_correct = correction >= 0.18 and (topic >= 0.48 or (topic >= 0.30 and aside < 0.25))
    maybe_follow = (
        continuation >= 0.40
        or related >= 0.65
        or (topic >= 0.38 and related >= 0.38 and related > aside + 0.10)
        or (topic >= 0.62 and related >= 0.22)
    )
    if not asking:
        if aside >= 0.60 and aside > related + 0.15 and aside > correction + 0.15:
            return "ignore"
        if not (maybe_correct or maybe_follow):
            return "ignore"

    # Stage 2: contextual confirmation with local qwen3:1.7b prevents unrelated
    # remarks from hijacking the turn just because their embedding looks active.
    verdict = _classify_followup(question, answer, utterance) or "ignore"
    if verdict == "correct" and not maybe_correct and correction < 0.15:
        return "follow" if (maybe_follow or asking) else "ignore"
    return verdict
