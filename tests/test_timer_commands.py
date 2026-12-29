"""Fixed local timer grammar. No databases, speakers or voice service required."""
import datetime as dt
import unittest

from home_agent.timer_commands import (
    TimerCommand, clock_question, format_duration_zh, next_alarm, parse_cn_number,
    parse_duration_seconds, parse_timer_command, spoken_time,
)


class TimerCommandTests(unittest.TestCase):
    now = dt.datetime(2026, 12, 31, 12, 34, 56, tzinfo=dt.timezone(dt.timedelta(hours=8)))

    def test_clock_and_number_helpers(self):
        self.assertTrue(clock_question("请问现在几点了？"))
        self.assertFalse(clock_question("明天几点上学？"))
        self.assertEqual(spoken_time(self.now), "现在是中午十二点三十四分。")
        self.assertEqual(format_duration_zh(3723), "1小时2分钟3秒")
        for token, result in [("半", .5), ("两百零五", 205), ("十", 10), ("六十", 60), ("零五", 5),
                              ("一百", 100), ("2.5", 2.5), ("十十", None), ("nan", None), ("", None)]:
            self.assertEqual(parse_cn_number(token), result, token)

    def test_parse_durations_preserves_decimal_points(self):
        for token, seconds in [
            ("一分半", 90), ("半个小时", 1800), ("一个半小时", 5400), ("两小时半", 9000),
            ("1.5 分钟", 90), ("０．５小时", 1800), ("两小时零五分三十秒", 7530),
            ("一刻钟", 900), ("三刻钟", 2700), ("一秒钟", 1), ("24小时", 86400),
        ]:
            self.assertEqual(parse_duration_seconds(token), (seconds, ""), token)
        self.assertEqual(parse_duration_seconds("十分钟的倒计时关火"), (600, "关火"))
        for token in ("-3秒", "0秒", "24小时1秒", ".5分钟", "3,5分钟", "1.5.3分钟"):
            self.assertIsNone(parse_duration_seconds(token), token)

    def test_create_countdowns(self):
        for phrase, seconds, label in (
            ("倒计时8分钟。", 480, ""), ("定个1.5分钟的倒计时", 90, ""),
            ("半小时后提醒我", 1800, ""), ("帮我设一个五分钟的计时器", 300, ""),
            ("5分钟后提醒我关火", 300, "关火"), ("一刻钟以后叫我取衣服", 900, "取衣服"),
            ("炖汤 20 分钟倒计时", 1200, "炖汤"), ("煮蛋倒计时六分钟", 360, "煮蛋"),
            ("倒计时 6 分钟，煮蛋", 360, "煮蛋"), ("倒计时五分钟后提醒我关火", 300, "关火"),
            ("开始倒计时十分钟", 600, ""), ("设一个十分钟倒计时煮蛋", 600, "煮蛋"),
            ("煮鸡蛋的六分钟倒计时", 360, "煮鸡蛋"), ("倒计时5分钟，提醒我收衣服", 300, "收衣服"),
            ("设一个小时的倒计时", 3600, ""), ("设一个半小时的倒计时", 5400, ""),
            ("设个半小时的倒计时", 1800, ""),
        ):
            self.assertEqual(parse_timer_command(phrase), TimerCommand("create", "timer", label, seconds), phrase)

    def test_alarm_requires_valid_specific_day_within_24_hours(self):
        for phrase, hour, minute, label in (
            ("明早六点半叫我", 6, 30, ""), ("明天早上6点零五分叫醒我", 6, 5, ""),
            ("今天下午4点提醒我接娃", 16, 0, "接娃"), ("今晚八点一刻叫我看书", 20, 15, "看书"),
            ("明天上午十点三刻叫我", 10, 45, ""), ("请帮我设置一个明天十二点的闹钟", 12, 0, ""),
            ("设个07:30的闹钟", 7, 30, ""), ("给我设个闹钟，下午两点半", 14, 30, ""),
            ("闹钟设在 00：01", 0, 1, ""), ("设定一个二十三点三十分的闹钟", 23, 30, ""),
            ("设个6点半起床的闹钟", 6, 30, "起床"), ("闹钟明天中午十一点叫我", 11, 0, ""),
        ):
            with self.subTest(phrase=phrase):
                result = parse_timer_command(phrase, now=self.now)
                when = self.now.replace(hour=hour, minute=minute, second=0)
                if when <= self.now:
                    when += dt.timedelta(days=1)
                self.assertEqual(result, TimerCommand("create", "alarm", label=label, fire_at=when))
        for phrase in ("今天早上八点叫我", "明天下午两点提醒我开会", "设个25:00的闹钟", "今天六点八十分叫我",
                       "明早16点半叫我", "倒计时0秒", "倒计时25小时", "五分钟后提醒我" + "字" * 33):
            with self.subTest(phrase=phrase):
                result = parse_timer_command(phrase, now=self.now)
                self.assertEqual(result.action, "error")
                self.assertTrue(result.error)
                self.assertIsNone(result.fire_at)

    def test_admin_alarm_clock_rollover_is_strict(self):
        self.assertEqual(next_alarm("12:35", self.now), self.now.replace(minute=35, second=0))
        self.assertEqual(next_alarm("12:34", self.now), self.now.replace(second=0) + dt.timedelta(days=1))
        self.assertEqual(next_alarm("00:00", self.now).date(), dt.date(2027, 1, 1))
        for bad in ("", None, "1:30", "01:5", "23:60", "24:00", " 07:30", "07:30:30", "07:00\n", 730):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                next_alarm(bad, self.now)

    def test_actions_keep_the_target_and_require_explicit_all(self):
        for phrase, expected in (
            ("取消倒计时", TimerCommand("cancel", "timer")),
            ("取消刚才的倒计时", TimerCommand("cancel", "timer")),
            ("把煮蛋的倒计时取消", TimerCommand("cancel", "timer", "煮蛋")),
            ("取消煮鸡蛋的倒计时", TimerCommand("cancel", "timer", "煮鸡蛋")),
            ("取消全部倒计时", TimerCommand("cancel", "timer", all=True)),
            ("关闭所有的闹钟", TimerCommand("cancel", "alarm", all=True)),
            ("把闹钟全部取消", TimerCommand("cancel", "alarm", all=True)),
            ("炖汤还剩多久", TimerCommand("query", label="炖汤")),
            ("煮蛋的倒计时还有多久", TimerCommand("query", "timer", "煮蛋")),
            ("闹钟是几点", TimerCommand("query", "alarm")),
            ("再加五分钟", TimerCommand("adjust", seconds=300)),
            ("提前两分钟", TimerCommand("adjust", seconds=-120)),
            ("给炖汤加五分钟", TimerCommand("adjust", label="炖汤", seconds=300)),
            ("再给煮鸡蛋加五分钟", TimerCommand("adjust", label="煮鸡蛋", seconds=300)),
            ("把煮蛋的倒计时延长一分半", TimerCommand("adjust", "timer", "煮蛋", 90)),
            ("闹钟提前半小时", TimerCommand("adjust", "alarm", seconds=-1800)),
        ):
            self.assertEqual(parse_timer_command(phrase), expected, phrase)
        self.assertIsNone(parse_timer_command("取消炖汤"))
        self.assertEqual(parse_timer_command("取消炖汤", context=True), TimerCommand("cancel", label="炖汤"))

    def test_snooze_and_stop_only_when_ringing(self):
        for phrase in ("知道了", "停", "关掉闹钟", "别响了"):
            self.assertEqual(parse_timer_command(phrase, ringing=True), TimerCommand("stop"), phrase)
            self.assertNotEqual(parse_timer_command(phrase), TimerCommand("stop"), phrase)
        for phrase, seconds in (
            ("再睡五分钟", 300), ("十分钟后再提醒我", 600), ("稍后提醒", 300), ("再响一次", 300),
            ("再过半小时叫我", 1800), ("再等1.5分钟", 90),
            ("5分钟后再叫我起床", 300), ("10分钟后再响一次", 600),
        ):
            self.assertEqual(parse_timer_command(phrase, ringing=True), TimerCommand("snooze", seconds=seconds), phrase)
            self.assertIsNone(parse_timer_command(phrase), phrase)

    def test_leave_family_actions_and_conversation_to_the_agent(self):
        for phrase in (
            "每周三晚上6点提醒我上课", "每天早上七点的闹钟", "明天九点提醒爸爸取快递",
            "十分钟后提醒妈妈关火", "明早七点在微信提醒我起床", "告诉妈妈倒计时五分钟",
            "帮我把明天的会议提前五分钟", "把日程提前两分钟", "倒计时五分钟然后发微信",
            "明天早上七点的闹钟怎么没响", "明早六点叫我七点再提醒我上学",
            "倒计时五分钟倒计时七分钟", "不要倒计时五分钟", "什么时候开始倒计时",
            "如何倒计时10分钟", "给爸爸发消息倒计时10分钟", "告诉妈妈闹钟提前三分钟",
            "倒计时六分钟和十分钟", "倒计时五分钟是不是更合适",
            "我不想要10分钟倒计时", "不到十分钟倒计时", "我想知道什么是倒计时10分钟",
            "倒计时八分钟，顺便告诉我今天天气", "小舟说倒计时十分钟", "十分钟倒计时怎么用",
            "今天几点了", "取消传话", "加三勺糖", "再睡一会儿好吗", "什么时候吃饭", "",
        ):
            self.assertIsNone(parse_timer_command(phrase, now=self.now), phrase)
