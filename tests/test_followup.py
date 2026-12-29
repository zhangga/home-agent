"""Turn-taking checks are offline unless both local Ollama models are requested."""

import json
import os
import unittest
from unittest.mock import patch

import numpy as np

from home_agent import followup


class FollowupTest(unittest.TestCase):
    def test_only_synthetic_examples_are_cached(self):
        self.addCleanup(followup._weights.cache_clear)
        followup._weights.cache_clear()
        with patch.object(followup, "_embed") as embed:
            embed.side_effect = lambda texts: np.eye(len(texts), 1024)
            for text in ["第一条语音", "第二条语音"]:
                followup.judge_followup("原问题", "原回答", text)
            self.assertEqual(embed.call_count, 3)
            self.assertNotIn("原问题", embed.call_args_list[0].args[0])
            self.assertEqual(embed.call_args_list[1].args[0], ["第一条语音", "原问题", "原回答"])
            self.assertEqual(embed.call_args_list[2].args[0], ["第二条语音", "原问题", "原回答"])

    @patch("home_agent.followup.http.client.HTTPConnection")
    def test_fixed_local_endpoint_no_redirects_or_invalid_vectors(self, connection):
        response = connection.return_value.getresponse.return_value
        response.status = 307
        with self.assertRaises(ValueError):
            followup._embed(["测试"])
        connection.assert_called_once_with("127.0.0.1", 11434, timeout=3)
        connection.return_value.close.assert_called_once()
        response.status = 200
        for vectors in ([], [[0] * 1024], [[1, 2]], [[float("nan")] * 1024]):
            response.read.return_value = json.dumps({"embeddings": vectors}).encode()
            with self.assertRaises(ValueError):
                followup._embed(["测试"])

    @patch("home_agent.followup._ollama")
    def test_only_complete_enum_result_can_classify_followup(self, model):
        for content, done, expected in [
            ("1", False, "ignore"),
            ("1。", True, "ignore"),
            ("0", True, "ignore"),
            ("1", True, "follow"),
            ("2", True, "correct"),
            ("3", True, "ignore"),
        ]:
            model.return_value = {"done": done, "message": {"content": content}}
            self.assertEqual(followup._classify_followup("原问题", "原回答", "测试"), expected)
        path, body = model.call_args.args
        self.assertEqual(path, "/api/chat")
        self.assertFalse(body["think"])
        self.assertNotIn("tools", body)
        self.assertEqual(body["format"], {"type": "integer", "enum": [0, 1, 2]})

    @patch("home_agent.followup._classify_followup", return_value="follow")
    @patch("home_agent.followup._embed")
    @patch("home_agent.followup._weights")
    def test_topic_and_speech_act_are_both_required(self, weights, embed, check):
        # Hold the speech act constant and vary only the answer's similarity.
        embed.return_value = np.eye(3)
        weights.return_value = np.array([[0, 0.55, 0, 0.20], [0] * 4, [0] * 4])
        self.assertEqual(followup.judge_followup("问题", "回答", "新话"), "ignore")
        check.assert_not_called()
        embed.return_value[2, 0] = 0.7
        self.assertEqual(followup.judge_followup("问题", "回答", "新话"), "follow")
        check.assert_called_once_with("问题", "回答", "新话")
        check.reset_mock()
        weights.return_value[0] = [0, 0.1, 0, 0.8]
        self.assertEqual(followup.judge_followup("问题", "回答", "新话"), "ignore")
        check.assert_not_called()
        check.return_value = "correct"
        weights.return_value[0] = [0, 0.3, 0.3, 0.25]
        self.assertEqual(followup.judge_followup("问题", "回答", "新话"), "correct")
        check.assert_called_once_with("问题", "回答", "新话")
        check.reset_mock()
        # A low-correction embedding cannot escalate to "correct" and interrupt playback.
        weights.return_value[0] = [0.5, 0.2, 0.05, 0.1]
        self.assertEqual(followup.judge_followup("问题", "回答", "新话"), "follow")

    @unittest.skipUnless(os.getenv("HOME_AGENT_TEST_OLLAMA") == "1", "requires local Ollama models")
    def test_local_models(self):
        for question, answer, text, expected in [
            ("明天天气怎么样？", "", "你把桌上的杯子递给我。", "ignore"),
            ("妈妈几点来接我？", "妈妈下午三点半过来接你。", "妈妈你快点", "ignore"),
            ("明天天气怎么样？", "明天有雨，出门带伞。", "你明天记得锁门", "ignore"),
            ("今天天气怎么样？", "今天晴，最低零下六度，最高三度。", "呃，现在接着PPT。", "ignore"),
            ("今天天气怎么样？", "今天晴，最低零下六度，最高三度。", "给他用的六点二的，是哦。", "ignore"),
            ("这周五有课吗？", "下午五点还有英语课。", "我只有上过那节英语。", "ignore"),
            ("现在几点了？", "现在九点整。", "哇，九点。", "ignore"),
            ("今天有什么安排？", "上午开会，下午接孩子。", "哇，感觉现在这个体验确实有点儿棒呀！它主要。", "ignore"),
            ("今天天气怎么样？", "今天晴，微风。", "要吗？没啊。没事儿是吗？", "ignore"),
            ("明天天气怎么样？", "明天有雨，出门带伞。", "那后天呢？", "follow"),
            ("明天天气怎么样？", "明天有雨，出门带伞。", "那适合带孩子去公园吗", "follow"),
            ("三百四十七乘以二十九是多少？", "等于一万零六十三。", "再减去六十三呢？", "follow"),
            ("今天有什么课？", "下午五点有英语课。", "发我微信吧", "follow"),
            ("明天天气怎么样？", "", "不对，我问的是后天", "correct"),
            ("明天天气怎么样？", "明天有雨，出门带伞。", "不对，我问的是明天几点下雨", "correct"),
        ]:
            with self.subTest(text=text):
                self.assertEqual(followup.judge_followup(question, answer, text), expected)
