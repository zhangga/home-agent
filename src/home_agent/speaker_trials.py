"""In-memory, operator-scored reading trials from week-0-validation §3.2."""

from __future__ import annotations

import sys
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass


CARDS = {
    "S1": "小舟周三下午三点去东门取件。",
    "S2": "阿禾明天上午九点不去西门取书。",
    "S3": "小岚周六下午两点，不对，改成四点去南门取票。",
}
CONDITIONS = ("近静", "远静", "近开电视", "远开电视")
Segment = tuple[str | None, str]


@dataclass(frozen=True)
class Score:
    reader: str
    condition: str
    card: str
    fields: str
    correct_speaker: bool
    cuts: int
    missed: bool


def _summary(label: str, scores: list[Score]) -> str:
    count = len(scores)
    fields = sum(s.fields.count("1") for s in scores)
    speakers = sum(s.correct_speaker for s in scores)
    both = sum(s.fields == "1111" and s.correct_speaker for s in scores)
    return f"{label}  字段 {fields}/{4 * count}  认人 {speakers}/{count}  两项全对 {both}/{count}"


def _schedule() -> Iterator[tuple[str, str, str]]:
    for reader in "ABCD":
        order = CONDITIONS if reader in "AC" else ("远静", "近静", "远开电视", "近开电视")
        for condition in order:
            for card in CARDS:
                yield reader, condition, card


def _grade(input_fn, output) -> str:
    while True:
        grade = input_fn(
            "按人物、最终时间、地点、动作语义输入四位 0/1。"
            "m 漏听，r 读错，i 有人闯入，q 结束。"
        ).strip().lower()
        if grade in ("q", "r", "i", "m") or (len(grade) == 4 and set(grade) <= {"0", "1"}):
            return grade
        output("请输入四位评分，如 1101，或输入提示中的字母。")


def run_trials(
    capture: Callable[[], Segment | list[Segment]],
    *,
    input_fn=input,
    output=print,
) -> list[Score]:
    """Score a split reading as correct only if every segment matches the reader.

    Timeouts count as misses, never retries. No transcripts enter the results.
    """
    scores: list[Score] = []
    invalid = Counter()
    terminal = output is print and sys.stdout.isatty()
    if terminal:
        # Restore the caller's screen afterwards, including on cancellation.
        print("\033[?1049h", end="", flush=True)
    try:
        for reader, condition, card in _schedule():
            while True:
                if terminal:
                    print("\033[H\033[2J", end="")
                    if scores and scores[-1].missed:
                        output("上一句漏听或超时，已计零。")
                output(f"第 {len(scores) + 1}/48 句  {reader} · {condition} · {card}")
                output(CARDS[card])
                start = input_fn("先报卡号并停 2 秒。按回车后只读正文，q 结束。")
                if start.strip().lower() == "q":
                    return scores
                try:
                    result = capture()
                except TimeoutError:
                    result = []
                parts = result if isinstance(result, list) else [result]
                text = "".join(t.strip() for _, t in parts)
                cuts = max(0, len(parts) - 1)
                correct = all(who == reader for who, _ in parts)
                if not text:
                    grade = "m"
                else:
                    names = "、".join(who or "未知" for who, _ in parts)
                    output(f"认人 {names}，切断 {cuts} 次")
                    if output is not print or terminal:
                        output("整句原文  " + "".join(c for c in text if c.isprintable()))
                    if card == "S3":
                        output("若两个时间的改口关系不清，时间和语义均记 0。")
                    grade = _grade(input_fn, output)
                del text, parts, result
                if grade == "q":
                    return scores
                if grade in ("r", "i"):
                    invalid[grade] += 1
                    continue
                missed = grade == "m"
                fields = "0000" if missed else grade
                scores.append(Score(reader, condition, card, fields, correct and not missed, cuts, missed))
                break
    finally:
        if terminal:
            print("\033[?1049l", end="", flush=True)
        if len(scores) != 48:
            output(f"已结束，完成 {len(scores)}/48 句。未完成整轮，不作达标判定。")

    output(
        f"漏听 {sum(s.missed for s in scores)} 次，切断 {sum(s.cuts for s in scores)} 次，"
        f"读错作废 {invalid['r']} 次，闯入作废 {invalid['i']} 次。"
    )
    _report(scores, output)
    return scores


def _report(scores: list[Score], output) -> None:
    output(_summary("合计", scores))
    for reader in "ABCD":
        output(_summary(reader, [s for s in scores if s.reader == reader]))
    for condition in CONDITIONS:
        output(_summary(condition, [s for s in scores if s.condition == condition]))
    field_ok = sum(s.fields.count("1") for s in scores) >= 173
    speaker_ok = sum(s.correct_speaker for s in scores) >= 44
    output(
        f"字段 ≥ 173/192 {'达标' if field_ok else '未达标'}，"
        f"认人 ≥ 44/48 {'达标' if speaker_ok else '未达标'}。收录权限未测。"
    )
