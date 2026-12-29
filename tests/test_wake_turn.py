"""Final-ASR and delayed reply events only. No input or output devices."""

import unittest

from home_agent.wake_turn import WakeTurn


class WakeTurnTests(unittest.TestCase):
    def setUp(self):
        self.now = 123.0
        self.turn = WakeTurn(clock=lambda: self.now, followup_s=5, reply_s=8)

    def test_prefix_only_and_one_question_per_wake(self):
        for utterance in ("车钥匙在哪里？", "我刚才叫了小维同学。", "小", "同学，几点了？"):
            self.assertIsNone(self.turn.hear(utterance, "A"))
        request = self.turn.hear(" 小维 同学，车钥匙在哪儿？ ", "A")
        self.assertEqual(request.question, "车钥匙在哪儿？")
        self.assertEqual(request.speaker, "A")
        self.assertNotIn("车钥匙", repr(request))
        self.assertIsNone(self.turn.hear("另一把呢？", "A"))
        self.assertTrue(self.turn.begin_reply(request))
        self.assertFalse(self.turn.begin_reply(request))
        self.turn.finish(request)
        self.assertIsNone(self.turn.hear("另一把呢？", "A"))
        self.assertFalse(self.turn.begin_reply(request))

    def test_armed_window_expires_and_does_not_transfer(self):
        self.assertIsNone(self.turn.hear("小维同学。", "A"))
        self.now += 5
        self.assertIsNone(self.turn.hear("车钥匙呢？", "A"))
        self.turn.hear("小维同学", "A")
        self.assertIsNone(self.turn.hear("车钥匙呢？", "B"))
        self.assertIsNone(self.turn.hear("车钥匙呢？", "A"))
        self.turn.hear("小维同学！", "A")
        self.now += 4.9
        request = self.turn.hear("车钥匙呢？", "A")
        self.assertEqual(request.question, "车钥匙呢？")
        self.assertTrue(self.turn.begin_reply(request))

    def test_wait_from_end_of_acknowledgement_to_start_of_question(self):
        turn = WakeTurn("小哈", clock=lambda: self.now)
        self.assertIsNone(turn.hear("小哈……"))
        self.now += 1.5
        turn.acknowledged()
        start = self.now + 5.9
        self.now += 11
        self.assertFalse(turn.waiting())
        question = "帮我看看明天早上几点出门才来得及？"
        request = turn.hear(question, speech_start_at=start)
        self.assertEqual(request.question, question)
        self.assertTrue(turn.begin_reply(request))
        turn.finish(request)
        turn.hear("小哈！")
        turn.acknowledged()
        self.now += 6
        self.assertIsNone(turn.hear("几点了？", speech_start_at=self.now))
        turn.hear("小哈。")
        turn.cancel()
        turn.acknowledged()
        self.assertFalse(turn.waiting())

    def test_wake_again_interrupts_pending_answer_and_playback(self):
        first = self.turn.hear("小维同学几点了？", "A")
        second = self.turn.hear("小维同学，今天周几？", "A")
        self.assertTrue(first.cancelled.is_set())
        self.assertFalse(self.turn.begin_reply(first))
        self.turn.finish(first)
        self.assertTrue(self.turn.begin_reply(second))
        self.turn.hear("小维同学", "A")
        self.assertTrue(second.cancelled.is_set())
        self.turn.finish(second)
        self.assertTrue(self.turn.begin_reply(self.turn.hear("车钥匙呢？", "A")))

    def test_visitor_cannot_inherit_a_family_turn(self):
        first = self.turn.hear("小维同学，车钥匙在哪儿？", "A")
        self.assertIsNone(self.turn.hear("你好"))
        self.assertTrue(first.cancelled.is_set())
        for speaker in (None, "家人", "未知", "AA"):
            self.assertIsNone(self.turn.hear("小维同学几点了？", speaker).speaker)
        self.turn.set_mode("guest")
        self.assertIsNone(self.turn.hear("小维同学几点了？", "A").speaker)

    def test_mode_change_or_disconnect_stops_playback_and_forgets_wake(self):
        for abort in (self.turn.cancel, lambda: self.turn.set_mode("guest"),
                      lambda: self.turn.set_mode("off")):
            self.turn.set_mode("normal")
            request = self.turn.hear("小维同学几点了？", "B")
            self.assertTrue(self.turn.begin_reply(request))
            abort()
            self.assertTrue(request.cancelled.is_set())
            self.turn.set_mode("normal")
            self.turn.hear("小维同学", "B")
            abort()
            self.turn.set_mode("normal")
            self.assertIsNone(self.turn.hear("几点了？", "B"))
        self.turn.set_mode("off")
        self.assertIsNone(self.turn.hear("小维同学几点了？", "B"))

    def test_echo_neither_asks_nor_interrupts(self):
        request = self.turn.hear("小维同学几点了？", "A")
        self.assertTrue(self.turn.begin_reply(request))
        self.assertIsNone(self.turn.hear("小维同学，几点了？", echo=True))
        self.assertFalse(request.cancelled.is_set())
        self.assertIsNone(self.turn.hear("打断一下", "B"))
        self.assertTrue(request.cancelled.is_set())

    def test_timeout_and_external_cancel_cannot_claim_playback(self):
        request = self.turn.hear("小维同学几点了？")
        self.now += 8
        self.assertFalse(self.turn.begin_reply(request))
        self.assertTrue(request.cancelled.is_set())
        request = self.turn.hear("小维同学几点了？")
        request.cancelled.set()
        self.assertFalse(self.turn.begin_reply(request))

    def test_configurable_literal_prefix_and_validation(self):
        turn = WakeTurn("小.鱼")
        self.assertIsNone(turn.hear("小飞鱼，几点了？"))
        self.assertEqual(turn.hear("小.鱼，几点了？").question, "几点了？")
        for kwargs in (dict(word=" "), dict(word=()), dict(word=("小鱼", " ")),
                       dict(word=("小鱼", None)), dict(followup_s=float("inf")), dict(reply_s=0)):
            with self.assertRaises(ValueError):
                WakeTurn(**kwargs)

    def test_multiple_names_match_longest_prefix_without_reordering(self):
        turn = WakeTurn(("小微", "小维同学", "小微同学你好"))
        self.assertEqual(turn.names, ("小微", "小维同学", "小微同学你好"))
        for name in ("小微", "小 微 同 学", "小微同学 你 好", "小V同学"):
            phrase = f" {name}，几点了？"
            self.assertTrue(turn.starts_with_wake(phrase))
            self.assertEqual(turn.hear(phrase, "A").question, "几点了？")
        self.assertIsNone(turn.hear("小微同学。", "A"))
        self.assertTrue(turn.waiting())
        self.assertEqual(turn.hear("车钥匙呢？", "A").question, "车钥匙呢？")

    def test_custom_names_replace_default_and_keep_punctuation_literal(self):
        turn = WakeTurn(word=("早 安", "小.鱼"))
        for phrase in ("小维同学", "小微同学", "小飞鱼", "刚才叫小.鱼", "他说早安"):
            self.assertFalse(turn.starts_with_wake(phrase))
            self.assertIsNone(turn.hear(phrase))
        first = turn.hear("早安几点了？")
        self.assertEqual(first.question, "几点了？")
        self.assertEqual(turn.hear("小 . 鱼，今天周几？").question, "今天周几？")
        self.assertTrue(first.cancelled.is_set())

    def test_homophones_match_the_longest_name_and_preserve_the_question(self):
        turn = WakeTurn(("麦克", "Mike"))
        for prefix in ("迈克", "麦可", "买 课", "麦克童雪", "迈 克 同 学", "MIKE同学", "mike童学"):
            with self.subTest(prefix=prefix):
                phrase = f" {prefix}，我的 Mike 麦克风在哪儿？"
                self.assertTrue(turn.starts_with_wake(phrase))
                self.assertEqual(turn.hear(phrase, "A").question, "我的 Mike 麦克风在哪儿？")
                self.assertFalse(turn.starts_with_wake("刚才叫了" + phrase))
        self.assertIsNone(turn.hear("迈克童学！", "B"))
        self.assertTrue(turn.waiting())
        self.assertEqual(turn.hear("几点了？", "B").question, "几点了？")

    def test_optional_suffix_with_either_saved_form(self):
        for name in ("麦克", "麦克同学", "麦 克 同 学"):
            turn = WakeTurn(name)
            for prefix in ("麦克", "麦克同学", "迈 克 同 学", "麦可童雪"):
                with self.subTest(name=name, prefix=prefix):
                    self.assertEqual(turn.hear(prefix + "几点了？").question, "几点了？")
                    self.assertIsNone(turn.hear(prefix + "！", "A"))
                    self.assertTrue(turn.waiting())
                    self.assertEqual(turn.hear("车钥匙呢？", "A").question, "车钥匙呢？")
            self.assertFalse(turn.starts_with_wake("同学，几点了？"))
            self.assertEqual(turn.hear("麦克，同学什么时候到？").question, "同学什么时候到？")
            self.assertEqual(turn.hear("麦克同学同学什么时候到？").question, "同学什么时候到？")

    def test_suffix_does_not_create_empty_or_punctuation_only_names(self):
        for name in ("同学", ".同学", "不要同学"):
            turn = WakeTurn(name)
            for text in ("几点了？", ".几点了？", "不要确认删除刚才那条"):
                self.assertFalse(turn.starts_with_wake(text))

    def test_syllable_boundaries_distinct_sounds_and_literal_letters(self):
        turn = WakeTurn(("西安", "小星", "小绿", "A", "小.鱼", "音乐"))
        for phrase in ("先，几点了？", "小新", "小路", "啊", "小飞鱼", "小雨", "音了", "小"):
            self.assertFalse(turn.starts_with_wake(phrase))
            self.assertIsNone(turn.hear(phrase))
        for name in ("惜安", "晓兴", "小驴", "a", "小.雨", "音月"):
            self.assertEqual(turn.hear(name + "几点了？").question, "几点了？")

    def test_negation_cannot_be_consumed_as_a_homophone_before_a_command(self):
        turn = WakeTurn(("布", "布耀", "贝贝"))
        for text in ("不要确认删除刚才那条", "不，确认发送"):
            self.assertFalse(turn.starts_with_wake(text))
            self.assertIsNone(turn.hear(text))

    def test_default_spelling_variants_only_at_start(self):
        for name in ("小维", "小薇", "小微", "小唯", "小威", "小伟", "小V"):
            self.assertEqual(self.turn.hear(name + "，几点了？").question, "几点了？")
            phrase = f"{name}同学，车钥匙在哪儿？"
            self.assertTrue(self.turn.starts_with_wake(phrase))
            self.assertEqual(self.turn.hear(phrase).question, "车钥匙在哪儿？")
            self.assertIsNone(self.turn.hear("他说" + phrase))
        self.assertEqual(WakeTurn("小唯同学").hear("小维同学几点了？").question, "几点了？")
        self.assertEqual(self.turn.hear("晓伟桐雪，几点了？").question, "几点了？")
        self.assertFalse(self.turn.starts_with_wake("小王同学，几点了？"))
