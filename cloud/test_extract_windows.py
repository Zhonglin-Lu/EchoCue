"""连续录音抽取窗口的单元测试：切窗边界、绝对时间偏移、长度上限与多窗合并去重。

不需要 API key：LLM 路径用注入的 _chat 假实现，跑的是同一套切窗/合并/解析代码。
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import extract
import store

DEVICE = "0123456789ab"


def segment(text, start, end):
    return {"start": start, "end": end, "text": text}


def transcript(segments, text=None, session="a" * 24):
    return {"device": DEVICE, "session": session,
            "text": text if text is not None else "".join(item["text"] for item in segments),
            "segments": segments}


class TestBuildWindows(unittest.TestCase):
    def test_gap_splits_windows_and_keeps_absolute_offsets(self):
        windows = extract.build_windows(transcript([
            segment("我周三交初稿", 0.0, 4.0),
            segment("期末必考动态规划", 40.0, 46.0),
        ]))
        self.assertEqual([item["text"] for item in windows], ["我周三交初稿", "期末必考动态规划"])
        self.assertEqual([(item["start"], item["end"]) for item in windows],
                         [(0.0, 4.0), (40.0, 46.0)])
        self.assertEqual([item["index"] for item in windows], [0, 1])
        # prompt 里带绝对时间偏移，模型看到的是整段录音里的真实位置
        self.assertTrue(windows[1]["prompt"].startswith("[40.000-46.000] "))

    def test_short_gap_keeps_one_window(self):
        windows = extract.build_windows(transcript([
            segment("我周三交初稿", 0.0, 4.0),
            segment("期末必考动态规划", 10.0, 16.0),
        ]))
        self.assertEqual(len(windows), 1)
        self.assertEqual((windows[0]["start"], windows[0]["end"]), (0.0, 16.0))
        self.assertIn("期末必考动态规划", windows[0]["text"])

    def test_gap_equal_to_threshold_splits(self):
        windows = extract.build_windows(transcript([
            segment("第一段", 0.0, 4.0),
            segment("第二段", 4.0 + extract.WINDOW_GAP_SECONDS, 40.0),
        ]))
        self.assertEqual(len(windows), 2)

    def test_long_continuous_audio_splits_by_char_budget(self):
        # 长时间没有空隙：只能按文本长度切，并且不能丢字
        segments = [segment("甲" * 10 + str(index), float(index * 10), float(index * 10 + 9))
                    for index in range(6)]
        windows = extract.build_windows(transcript(segments), gap_seconds=30, max_chars=25)
        self.assertGreaterEqual(len(windows), 3)
        self.assertTrue(all(len(item["text"]) <= 25 for item in windows))
        self.assertEqual("".join(item["text"] for window in windows for item in window["segments"]),
                         "".join(item["text"] for item in segments))

    def test_overlong_single_segment_is_split_with_proportional_time(self):
        text = "".join(str(index % 10) for index in range(100))
        windows = extract.build_windows(
            transcript([segment(text, 10.0, 70.0)]), gap_seconds=30, max_chars=30)
        self.assertEqual([len(item["text"]) for item in windows], [30, 30, 30, 10])
        self.assertEqual("".join(item["text"] for item in windows), text)
        # 绝对时间按字符比例分配，且前后窗口首尾相接、不重叠
        self.assertEqual((windows[0]["start"], windows[0]["end"]), (10.0, 28.0))
        self.assertEqual((windows[-1]["start"], windows[-1]["end"]), (64.0, 70.0))
        for earlier, later in zip(windows, windows[1:]):
            self.assertEqual(earlier["end"], later["start"])

    def test_all_silence_yields_no_window(self):
        # 整段静音：没有可送给模型的文本，也不应该产生一次空调用
        self.assertEqual(extract.build_windows(transcript([
            segment("", 0.0, 5.0), segment("   ", 5.0, 9.0)])), [])
        self.assertEqual(extract.build_windows({"session": "a" * 24, "text": "",
                                                "segments": []}), [])

    def test_text_without_segments_falls_back_to_one_window(self):
        windows = extract.build_windows({"session": "a" * 24, "text": "我周三交初稿"})
        self.assertEqual(len(windows), 1)
        self.assertEqual(windows[0]["text"], "我周三交初稿")

    def test_every_window_respects_default_char_limit(self):
        segments = [segment("甲" * 1000, float(index * 60), float(index * 60 + 55))
                    for index in range(4)]
        windows = extract.build_windows(transcript(segments))
        self.assertEqual(len(windows), 2)  # 每窗最多 3000 字
        self.assertTrue(all(len(item["text"]) <= extract.WINDOW_MAX_CHARS for item in windows))


class TestWindowExtraction(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_stub_backend_merges_windows_and_dedupes_on_store(self):
        # 同一句话在两个窗口里各说了一次：抽取阶段两条都在，落库按现有判重只留一条
        script = [segment("我周三交初稿", 0.0, 4.0),
                  segment("我周三交初稿", 120.0, 124.0)]
        result = extract.extract_stub(transcript(script))
        self.assertEqual(len(result["items"]), 2)
        self.assertEqual({item["source"]["start"] for item in result["items"]}, {0.0, 120.0})
        added = store.append(self.root, DEVICE, result["items"])
        self.assertEqual(len(added), 1)
        self.assertEqual(added[0]["source"]["start"], 0.0)
        self.assertEqual(len(store.load(self.root, DEVICE)["memories"]), 1)

    def test_llm_backend_calls_once_per_window_and_merges_items(self):
        script = [segment("我周三交初稿", 0.0, 4.0),
                  segment("期末必考动态规划", 60.0, 66.0)]
        prompts = []

        def fake_chat(prompt):
            prompts.append(prompt)
            quote = prompt.split("] ", 1)[1]
            kind = "todo" if "初稿" in quote else "key_point"
            return json.dumps([{"type": kind, "content": quote, "due": None,
                                "people": [], "owner": "self", "quote": quote,
                                "confidence": 0.8}], ensure_ascii=False)

        result = extract.extract_llm(transcript(script), _chat=fake_chat)
        self.assertEqual(len(prompts), 2)
        self.assertTrue(prompts[0].startswith("[0.000-4.000] "))
        self.assertTrue(prompts[1].startswith("[60.000-66.000] "))
        self.assertEqual(sorted(item["type"] for item in result["items"]),
                         ["key_point", "todo"])
        self.assertEqual({item["source"]["start"] for item in result["items"]}, {0.0, 60.0})

    def test_no_gap_means_one_llm_call_for_multiple_segments(self):
        script = [segment("我周三交初稿", 0.0, 4.0),
                  segment("期末必考动态规划", 8.0, 12.0)]
        prompts = []

        def fake_chat(prompt):
            prompts.append(prompt)
            return "[]"

        result = extract.extract_llm(transcript(script), _chat=fake_chat)
        self.assertEqual(len(prompts), 1)
        self.assertIn("期末必考动态规划", prompts[0])
        self.assertEqual(result["items"], [])


if __name__ == "__main__":
    unittest.main()
