"""Local addressee and relevance check for speech without a wake word.

Only fixed, synthetic examples are cached. Neither the question nor the new
utterance goes to the conversation agent to decide whether it was addressed.
"""

from __future__ import annotations

import http.client
import json
from functools import cache

import numpy as np


# Independent of the household and its tools. The four groups model speech
# acts, including elliptical continuations that share few words with an answer.
_EXAMPLES = (
    ("你能重复一下吗", "为什么呢", "然后发生了什么", "再详细解释一下", "请继续说",
     "怎么计算出来的", "刚才那段太快了", "我没听清，可以再说一次吗", "你是怎么知道的",
     "这是什么意思呀", "你刚才说的内容发给我", "他后来怎么样了", "接下来呢"),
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


def _ollama(path: str, payload: dict) -> dict:
    # Fixed loopback socket. Never use a system proxy or follow redirects.
    conn = http.client.HTTPConnection("127.0.0.1", 11434, timeout=3)
    try:
        conn.request("POST", path, json.dumps(payload).encode(), {"Content-Type": "application/json"})
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError("local model unavailable")
        return json.loads(response.read(2_000_000))
    finally:
        conn.close()


def _embed(texts: list[str]) -> np.ndarray:
    result = _ollama("/api/embed", {"model": "qwen3-embedding:0.6b", "input": texts, "truncate": False})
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


_CORRECTION_PROMPT = """只判断用户这句话是否在纠正上一轮问答。只输出数字。
1 表示明确的改口或纠错，如否定之前的内容、说明自己原本问的是什么、指出听错算错、把一个条件换成另一个。包括“不是X，是Y”“我问的是X”“不对，我说的是Y”“我是指X”“更正为X”。
0 表示其他，包括继续提问、没有指出错误的补充、闲聊和指令。普通提问如“那广州呢”“再说一遍”“要多久”“可以换成下午吗”都输出0。拿不准也输出0。"""
_CORRECTION_EXAMPLES = (
    ("小心地滑", 0), ("不对，我想问的是晚上", 1), ("还有其他地方吗", 0), ("我说的不是这个", 1),
    ("那周六呢", 0), ("不是周六是星期日", 1), ("它是红色的吗", 0), ("我想知道下周天气", 0),
    ("我的意思是昨天那次", 1), ("你说什么", 0), ("刚才说错了，应该是三份", 1), ("再讲一次", 0),
)


def _is_correction(utterance: str) -> bool:
    """Only ask for a binary decision on ambiguous, already related speech."""
    def example(text: str) -> dict:
        return {"role": "user", "content": "话语：" + json.dumps(text, ensure_ascii=False)}

    messages = [{"role": "system", "content": _CORRECTION_PROMPT}]
    for text, label in _CORRECTION_EXAMPLES:
        messages.extend([example(text), {"role": "assistant", "content": str(label)}])
    messages.append(example(utterance))
    result = _ollama("/api/chat", {
        "model": "qwen3:1.7b", "messages": messages,
        "format": {"type": "integer", "enum": [0, 1]}, "think": False, "stream": False,
        "options": {"temperature": 0, "num_predict": 5, "num_ctx": 2048},
    })
    return result.get("done") is True and result["message"]["content"].strip() == "1"


def judge_followup(question: str, answer: str, utterance: str) -> str:
    if not question or not utterance or len(utterance) > 160:
        return "ignore"
    weights = _weights()
    spoken, *context = _embed([utterance, question[:240]] + ([answer[-320:]] if answer else []))
    topic = max(spoken @ part for part in context)
    continuation, follow, correction, aside = spoken @ weights
    related = continuation + follow

    # Scores are specific to this embedding model. A shared topic alone (e.g.
    # talking to another person about tomorrow) is insufficient to interrupt.
    if topic >= 0.94:
        return "ignore"
    if correction >= 0.45 and correction > max(related, aside) + 0.06 and topic >= 0.34:
        return "correct"
    # A change in place or time can have low topic similarity. In that case
    # require little evidence of a side conversation before a second opinion.
    if correction >= 0.18 and (topic >= 0.50 or (topic >= 0.33 and aside < 0.20)):
        if _is_correction(utterance):
            return "correct"
    if aside >= 0.60:
        return "ignore"
    # Short references ("why?", "what happened next?") rarely repeat the topic.
    if continuation >= 0.45 or related >= 0.72:
        return "follow"
    if topic >= 0.39 and related >= 0.40 and related > aside + 0.12:
        return "follow"
    if topic >= 0.64 and related >= 0.25:
        return "follow"
    return "ignore"
