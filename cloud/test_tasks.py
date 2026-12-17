"""任务模型单元测试：稳定 ID、判重、改期匹配、改期语义与到点提醒。"""

import json
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import extract
import store
import tasks
import timeparse

DEVICE = "0123456789ab"
NOW = datetime(2026, 12, 8, 9, 0, 0)  # 周二上午 9 点
OLD_DUE = datetime(2026, 12, 9, 9, 0, 0)   # 周三
NEW_DUE = datetime(2026, 12, 11, 20, 0, 0)  # 周五晚八点


def transcript(text, session):
    return {"device": DEVICE, "session": session, "text": text,
            "segments": [{"start": 0.0, "end": 3.0, "text": text}]}


class TaskTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data = Path(self.temp.name)

    def record(self, text, session, now=NOW):
        """跑一遍抽取再入库，返回 (抽取结果, 实际新增的条目)。"""
        result = extract.extract_rules(transcript(text, session), now=now)
        return result, store.append(self.data, DEVICE, result["items"])

    def reschedule(self, text, session, now=NOW):
        """录一句改期的话，返回 handle_intent 的结果。"""
        result = extract.extract_rules(transcript(text, session), now=now)
        self.assertEqual(result["items"], [], "改期句不应再抽出新条目")
        self.assertEqual(len(result["intents"]), 1)
        return tasks.handle_intent(self.data, DEVICE, result["intents"][0])

    def todos(self):
        return tasks.list_tasks(self.data, DEVICE)

    def make_draft(self):
        """建一条「我周三交初稿」的待办，返回它。"""
        _, added = self.record("我周三交初稿", "a" * 24)
        self.assertEqual(len(added), 1)
        return added[0]


class TestTaskIdentity(TaskTestCase):
    def test_todo_gets_stable_id_and_absolute_due(self):
        task = self.make_draft()
        self.assertTrue(task["id"].startswith("t_"))
        self.assertEqual(task["due"], "周三")
        self.assertEqual(task["due_at"], "2026-12-09T09:00:00")
        self.assertEqual(task["due_version"], 1)
        self.assertEqual(task["reminder"], {"state": "armed", "version": 1, "fired_at": None})
        self.assertEqual(task["owner"], "self")

    def test_stable_id_survives_content_edit(self):
        task = self.make_draft()
        updated = store.update_fields(self.data, DEVICE, task["id"], {"content": "我周三交初稿（终版）"})
        self.assertEqual(updated["id"], task["id"])
        self.assertEqual(store.get(self.data, DEVICE, task["id"])["content"], "我周三交初稿（终版）")
        self.assertEqual(len(self.todos()), 1)

    def test_other_types_keep_quote_based_id(self):
        result, added = self.record("同学们注意一下，期末必考动态规划。", "b" * 24)
        self.assertEqual(len(added), 1)
        self.assertEqual(added[0]["type"], "key_point")
        self.assertTrue(added[0]["id"].startswith("m_"))
        self.assertNotIn("reminder", added[0])
        _, again = self.record("同学们注意一下，期末必考动态规划。", "b" * 24)
        self.assertEqual(again, [])

    def test_same_sentence_recorded_twice_adds_nothing(self):
        self.make_draft()
        _, added = self.record("我周三交初稿", "c" * 24)  # 换了一个 session
        self.assertEqual(added, [])
        self.assertEqual(len(self.todos()), 1)

    def test_unfinished_task_still_blocks_duplicates(self):
        task = self.make_draft()
        store.update_status(self.data, DEVICE, task["id"], "confirmed")
        _, added = self.record("我周三交初稿", "m" * 24)
        self.assertEqual(added, [])
        self.assertEqual(len(self.todos()), 1)

    def test_done_task_does_not_block_a_new_task(self):
        task = self.make_draft()
        store.update_status(self.data, DEVICE, task["id"], "done")
        _, added = self.record("我周三交初稿", "n" * 24)  # 做完之后隔一段时间又说同一句
        self.assertEqual(len(added), 1)
        self.assertNotEqual(added[0]["id"], task["id"])
        self.assertEqual(added[0]["status"], "pending")
        self.assertEqual(len(store.load(self.data, DEVICE)["memories"]), 2)
        _, repeat = self.record("我周三交初稿", "o" * 24)  # 新建的这条未完成，仍然挡重复
        self.assertEqual(repeat, [])
        self.assertEqual(len(store.load(self.data, DEVICE)["memories"]), 2)

    def test_dismissed_task_does_not_block_a_new_task(self):
        task = self.make_draft()
        store.update_status(self.data, DEVICE, task["id"], "dismissed")
        _, added = self.record("我周三交初稿", "p" * 24)
        self.assertEqual(len(added), 1)
        self.assertNotEqual(added[0]["id"], task["id"])
        self.assertEqual(len(store.load(self.data, DEVICE)["memories"]), 2)

    def test_owner_is_the_assignee(self):
        result, _ = self.record("这个交给李明", "d" * 24)
        todo = [item for item in result["items"] if item["type"] == "todo"][0]
        self.assertEqual(todo["owner"], "李明")
        self.assertEqual(todo["people"], ["李明"])
        result, _ = self.record("我来交实验报告", "e" * 24)
        self.assertEqual({item["owner"] for item in result["items"]}, {"self"})

    def test_dedupe_key_separates_owners(self):
        base = {"content": "交初稿", "due": "周三", "due_at": "2026-12-09T09:00:00", "owner": "self"}
        self.assertNotEqual(store.dedupe_key(DEVICE, base),
                            store.dedupe_key(DEVICE, dict(base, owner="李明")))
        self.assertEqual(store.dedupe_key(DEVICE, base),
                         store.dedupe_key(DEVICE, dict(base, owner="SELF")))
        legacy = {key: value for key, value in base.items() if key != "owner"}
        self.assertEqual(store.dedupe_key(DEVICE, legacy), store.dedupe_key(DEVICE, base))

    def test_same_content_and_due_for_different_owners_keeps_both(self):
        task = self.make_draft()
        # 同一件事改由别人做：内容与截止时间都一样，只有 owner 不同，必须两条都留下
        handed = dict(task, id=tasks.new_task_id(), owner="李明", people=["李明"])
        added = store.append(self.data, DEVICE, [handed])
        self.assertEqual(len(added), 1)
        self.assertEqual({item["owner"] for item in self.todos()}, {"self", "李明"})

    def test_same_owner_same_content_still_blocks_duplicates(self):
        task = self.make_draft()
        repeat = dict(task, id=tasks.new_task_id())  # 同一 owner 的同一句再来一遍
        self.assertEqual(store.append(self.data, DEVICE, [repeat]), [])
        self.assertEqual(len(self.todos()), 1)


class TestCrossSessionDedupe(TaskTestCase):
    def test_same_content_across_sessions_is_stored_once_for_all_types(self):
        cases = [
            ("todo", "我周三交初稿"),
            ("key_point", "同学们注意一下，期末必考动态规划。"),
            ("idea", "我有个想法，可以试试用缓存。"),
            ("commitment", "我答应帮你带书。"),
        ]
        for kind, text in cases:
            with self.subTest(kind=kind):
                _, first = self.record(text, "a" * 24)
                self.assertEqual(len(first), 1)
                self.assertEqual(first[0]["type"], kind)
                _, again = self.record(text, "b" * 24)
                self.assertEqual(again, [])
                self.assertEqual(
                    len([m for m in store.load(self.data, DEVICE)["memories"]
                         if m["content"] == text]), 1)

    def test_different_content_is_not_merged(self):
        _, first = self.record("同学们注意一下，期末必考动态规划。", "a" * 24)
        _, second = self.record("同学们注意一下，期末必考贪心算法。", "b" * 24)
        self.assertEqual(len(first), 1)
        self.assertEqual(len(second), 1)
        self.assertEqual(len(store.load(self.data, DEVICE)["memories"]), 2)

    def test_duplicate_outside_time_window_is_allowed(self):
        _, first = self.record("我有个想法，可以试试用缓存。", "a" * 24)
        item = first[0]
        repeat = dict(item, id="m_outside_window")
        future = item["created"] + store.DEDUPE_WINDOW_SECONDS + 1
        added = store.append(self.data, DEVICE, [repeat], now=future)
        self.assertEqual(len(added), 1)
        self.assertEqual(len(store.load(self.data, DEVICE)["memories"]), 2)

    def test_rescheduled_task_is_not_misjudged_as_duplicate(self):
        self.make_draft()
        self.reschedule("初稿改到周五晚八点", "f" * 24)
        current = self.todos()[0]
        same_new_due = dict(current, id=tasks.new_task_id())
        self.assertEqual(store.append(self.data, DEVICE, [same_new_due]), [])
        # 旧 due 不再匹配改期后的任务；按“任务类加 due”的键，它是一条独立记录。
        old_due = dict(current, id=tasks.new_task_id(), due="周三",
                       due_at="2026-12-09T09:00:00")
        self.assertEqual(len(store.append(self.data, DEVICE, [old_due])), 1)


class TestRescheduleSemantics(TaskTestCase):
    def test_reschedule_updates_the_same_task(self):
        task = self.make_draft()
        outcome = self.reschedule("初稿改到周五晚八点", "f" * 24)
        self.assertEqual(outcome["state"], "applied")
        self.assertEqual(len(self.todos()), 1)
        current = self.todos()[0]
        self.assertEqual(current["id"], task["id"])
        self.assertEqual(current["due"], "周五晚八点")
        self.assertEqual(current["due_at"], "2026-12-11T20:00:00")
        self.assertEqual(current["due_version"], 2)
        self.assertEqual(current["reminder"], {"state": "armed", "version": 2, "fired_at": None})

    def test_old_due_reminder_is_void(self):
        self.make_draft()
        self.reschedule("初稿改到周五晚八点", "f" * 24)
        self.assertEqual(tasks.due_reminders(self.data, DEVICE, now=OLD_DUE), [])
        self.assertEqual(tasks.due_reminders(self.data, DEVICE, now=datetime(2026, 12, 10, 9, 0)), [])

    def test_stale_reminder_version_is_never_delivered(self):
        task = self.make_draft()
        store.update_fields(self.data, DEVICE, task["id"], {"due_version": 2})  # 提醒记录还停在版本 1
        self.assertEqual(tasks.due_reminders(self.data, DEVICE, now=OLD_DUE), [])

    def test_new_due_is_delivered_once(self):
        task = self.make_draft()
        self.reschedule("初稿改到周五晚八点", "f" * 24)
        first = tasks.due_reminders(self.data, DEVICE, now=NEW_DUE)
        self.assertEqual([item["id"] for item in first], [task["id"]])
        self.assertEqual(tasks.due_reminders(self.data, DEVICE, now=NEW_DUE), [])
        self.assertEqual(tasks.due_reminders(self.data, DEVICE, now=datetime(2026, 12, 12, 9, 0)), [])

    def test_due_change_after_fired_allows_one_more_reminder(self):
        task = self.make_draft()
        self.assertEqual(len(tasks.due_reminders(self.data, DEVICE, now=OLD_DUE)), 1)
        self.assertEqual(tasks.due_reminders(self.data, DEVICE, now=OLD_DUE), [])
        self.reschedule("初稿改到周五晚八点", "f" * 24)
        self.assertEqual([item["id"] for item in tasks.due_reminders(self.data, DEVICE, now=NEW_DUE)],
                         [task["id"]])
        self.assertEqual(tasks.due_reminders(self.data, DEVICE, now=NEW_DUE), [])

    def test_reschedule_to_the_same_due_does_not_rearm(self):
        task = self.make_draft()
        self.assertEqual(len(tasks.due_reminders(self.data, DEVICE, now=OLD_DUE)), 1)
        same = tasks.apply_reschedule(self.data, DEVICE, task["id"], "周三", "2026-12-09T09:00:00")
        self.assertEqual(same["due_version"], 1)
        self.assertEqual(same["reminder"]["state"], "fired")
        self.assertEqual(tasks.due_reminders(self.data, DEVICE, now=OLD_DUE), [])

    def test_done_task_gets_no_reminder(self):
        task = self.make_draft()
        store.update_status(self.data, DEVICE, task["id"], "done")
        self.assertEqual(tasks.due_reminders(self.data, DEVICE, now=OLD_DUE), [])


class TestRescheduleMatching(TaskTestCase):
    def setUp(self):
        super().setUp()
        self.first = self.make_draft()
        _, added = self.record("我周五交初稿", "g" * 24)
        self.second = added[0]

    def test_ambiguous_match_waits_for_choice(self):
        outcome = self.reschedule("初稿改到下周一", "h" * 24)
        self.assertEqual(outcome["state"], "needs_choice")
        request = outcome["request"]
        self.assertEqual(request["state"], "needs_choice")
        self.assertEqual({item["task_id"] for item in request["candidates"]},
                         {self.first["id"], self.second["id"]})
        self.assertEqual(request["referent"], "初稿")
        self.assertEqual(request["new_due"], "下周一")
        # 没有点选之前，两条任务都不能被改
        self.assertEqual([(item["due"], item["due_version"]) for item in self.todos()],
                         [("周三", 1), ("周五", 1)])

    def test_choice_applies_to_the_picked_task_only(self):
        outcome = self.reschedule("初稿改到下周一", "h" * 24)
        resolved = tasks.resolve_choice(self.data, DEVICE, outcome["request"]["id"], self.second["id"])
        self.assertEqual(resolved["state"], "applied")
        self.assertEqual(resolved["task"]["due"], "下周一")
        self.assertEqual(resolved["task"]["due_version"], 2)
        self.assertEqual(store.get(self.data, DEVICE, self.first["id"])["due"], "周三")
        self.assertEqual(tasks.list_requests(self.data, DEVICE, "needs_choice"), [])

    def test_choice_rejects_tasks_outside_candidates(self):
        outcome = self.reschedule("初稿改到下周一", "h" * 24)
        with self.assertRaises(ValueError):
            tasks.resolve_choice(self.data, DEVICE, outcome["request"]["id"], "t_deadbeefcafe")
        with self.assertRaises(ValueError):
            tasks.resolve_choice(self.data, DEVICE, "r_deadbeefcafe", self.first["id"])

    def test_no_candidate_waits_for_choice_with_empty_list(self):
        outcome = self.reschedule("读书笔记改到下周一", "i" * 24)
        self.assertEqual(outcome["state"], "needs_choice")
        self.assertEqual(outcome["request"]["candidates"], [])
        self.assertEqual([(item["due"], item["due_version"]) for item in self.todos()],
                         [("周三", 1), ("周五", 1)])

    def test_matching_is_deterministic_and_order_independent(self):
        candidates = self.todos()
        forward = tasks.match("初稿", "2026-12-14T09:00:00", candidates)
        backward = tasks.match("初稿", "2026-12-14T09:00:00", list(reversed(candidates)))
        self.assertEqual(forward, backward)
        scores = [item["score"] for item in forward["candidates"]]
        self.assertEqual(scores, sorted(scores, reverse=True))
        self.assertEqual(len(scores), 2)

    def test_unrelated_task_scores_below_threshold(self):
        self.assertEqual(tasks.score("初稿", {"content": "交读书笔记", "due_at": None}), 0.0)
        self.assertLess(tasks.score("初稿", {"content": "交读书笔记", "due_at": None}), tasks.THRESHOLD)

    def test_repeating_the_same_reschedule_reuses_one_request(self):
        first = self.reschedule("初稿改到下周一", "h" * 24)
        again = self.reschedule("初稿改到下周一", "v" * 24)  # 换个 session 把同一句又说一遍
        self.assertEqual(again["state"], "needs_choice")
        self.assertEqual(again["request"]["id"], first["request"]["id"])
        self.assertEqual(len(tasks.list_requests(self.data, DEVICE)), 1)
        self.assertEqual([(item["due"], item["due_version"]) for item in self.todos()],
                         [("周三", 1), ("周五", 1)])

    def test_different_new_time_creates_another_request(self):
        first = self.reschedule("初稿改到下周一", "h" * 24)
        other = self.reschedule("初稿改到周三", "v" * 24)
        self.assertEqual(other["state"], "needs_choice")
        self.assertNotEqual(other["request"]["id"], first["request"]["id"])
        self.assertEqual(len(tasks.list_requests(self.data, DEVICE, "needs_choice")), 2)

    def test_applied_request_does_not_block_a_new_request(self):
        outcome = self.reschedule("初稿改到下周一", "h" * 24)
        tasks.resolve_choice(self.data, DEVICE, outcome["request"]["id"], self.second["id"])
        again = self.reschedule("初稿改到下周一", "v" * 24)
        self.assertEqual(again["state"], "needs_choice")
        self.assertNotEqual(again["request"]["id"], outcome["request"]["id"])
        self.assertEqual(len(tasks.list_requests(self.data, DEVICE, "needs_choice")), 1)
        self.assertEqual(len(tasks.list_requests(self.data, DEVICE)), 2)


class TestDerivedCandidates(TaskTestCase):
    """候选是派生数据：按当前未完成任务重算，创建时的快照不再被信任。"""

    def setUp(self):
        super().setUp()
        self.first = self.make_draft()  # 我周三交初稿
        _, added = self.record("我周五交初稿", "g" * 24)
        self.second = added[0]

    def poll_candidates(self):
        """设备轮询会拿到的候选列表。"""
        listed = tasks.list_requests(self.data, DEVICE, "needs_choice")
        self.assertEqual(len(listed), 1)
        return listed[0]["candidates"]

    def test_done_candidate_is_dropped_from_poll(self):
        self.reschedule("初稿改到下周一", "h" * 24)
        self.assertEqual({item["task_id"] for item in self.poll_candidates()},
                         {self.first["id"], self.second["id"]})
        store.update_status(self.data, DEVICE, self.second["id"], "done")
        self.assertEqual([item["task_id"] for item in self.poll_candidates()], [self.first["id"]])

    def test_dismissed_candidate_is_dropped_from_poll(self):
        self.reschedule("初稿改到下周一", "h" * 24)
        store.update_status(self.data, DEVICE, self.second["id"], "dismissed")
        self.assertEqual([item["task_id"] for item in self.poll_candidates()], [self.first["id"]])

    def test_all_candidates_finished_leaves_an_empty_list(self):
        self.reschedule("初稿改到下周一", "h" * 24)
        store.update_status(self.data, DEVICE, self.first["id"], "done")
        store.update_status(self.data, DEVICE, self.second["id"], "dismissed")
        self.assertEqual(self.poll_candidates(), [])

    def test_choosing_a_finished_task_is_rejected(self):
        outcome = self.reschedule("初稿改到下周一", "h" * 24)
        for status in ("done", "dismissed"):
            with self.subTest(status=status):
                store.update_status(self.data, DEVICE, self.second["id"], status)
                before = store.get(self.data, DEVICE, self.second["id"])
                with self.assertRaises(ValueError):
                    tasks.resolve_choice(self.data, DEVICE, outcome["request"]["id"],
                                         self.second["id"])
                after = store.get(self.data, DEVICE, self.second["id"])
                self.assertEqual((after["due"], after["due_at"], after["due_version"]),
                                 (before["due"], before["due_at"], before["due_version"]))
                self.assertEqual(after["reminder"], before["reminder"])
                store.update_status(self.data, DEVICE, self.second["id"], "pending")
        # 被拒绝的点选不落定请求，另一条任务也没被顺手改掉
        self.assertEqual([item["id"] for item in tasks.list_requests(self.data, DEVICE,
                                                                     "needs_choice")],
                         [outcome["request"]["id"]])
        self.assertEqual(store.get(self.data, DEVICE, self.first["id"])["due"], "周三")

    def test_reused_request_follows_current_tasks(self):
        first = self.reschedule("初稿改到下周一", "h" * 24)
        self.assertEqual({item["task_id"] for item in first["request"]["candidates"]},
                         {self.first["id"], self.second["id"]})
        # 期间新建一条更匹配的未完成任务：它的截止时间正好就是改期要改到的时间
        _, added = self.record("我下周一交初稿", "x" * 24)
        self.assertEqual(len(added), 1)
        third = added[0]

        again = self.reschedule("初稿改到下周一", "v" * 24)  # 同一句又说一遍，复用同一条请求
        self.assertEqual(again["request"]["id"], first["request"]["id"])
        self.assertEqual(len(tasks.list_requests(self.data, DEVICE)), 1)

        live = self.poll_candidates()
        self.assertEqual({item["task_id"] for item in live},
                         {self.first["id"], self.second["id"], third["id"]})
        self.assertEqual(live[0]["task_id"], third["id"])  # 更匹配的排在最前
        self.assertEqual([item["score"] for item in live],
                         sorted((item["score"] for item in live), reverse=True))

    def test_poll_does_not_rewrite_the_stored_request(self):
        outcome = self.reschedule("初稿改到下周一", "h" * 24)
        store.update_status(self.data, DEVICE, self.second["id"], "done")
        self.poll_candidates()
        stored = store.load(self.data, DEVICE)["requests"][0]
        self.assertEqual(stored["id"], outcome["request"]["id"])
        self.assertEqual(stored["state"], "needs_choice")
        self.assertEqual({item["task_id"] for item in stored["candidates"]},
                         {self.first["id"], self.second["id"]})  # 落盘记录不被轮询改写


class TestUnrecognizedTime(TaskTestCase):
    """新时间解析不出绝对时间时不得自动改期，只能落成带标记的待点选请求。"""

    def test_unparsable_time_never_reschedules(self):
        task = self.make_draft()
        outcome = self.reschedule("初稿改到2月30日", "s" * 24)
        self.assertEqual(outcome["state"], "needs_choice")
        self.assertIsNone(outcome["task"])
        request = outcome["request"]
        self.assertTrue(request["time_unrecognized"])
        self.assertEqual(request["new_due"], "2月30日")
        self.assertIsNone(request["new_due_at"])
        self.assertEqual([item["task_id"] for item in request["candidates"]], [task["id"]])
        current = store.get(self.data, DEVICE, task["id"])
        self.assertEqual((current["due"], current["due_at"], current["due_version"]),
                         ("周三", "2026-12-09T09:00:00", 1))
        self.assertEqual(current["reminder"], {"state": "armed", "version": 1, "fired_at": None})

    def test_flagged_request_cannot_be_applied_and_reminder_survives(self):
        task = self.make_draft()
        outcome = self.reschedule("初稿改到2月30日", "t" * 24)
        with self.assertRaises(ValueError):
            tasks.resolve_choice(self.data, DEVICE, outcome["request"]["id"], task["id"])
        self.assertEqual([item["id"] for item in tasks.list_requests(self.data, DEVICE, "needs_choice")],
                         [outcome["request"]["id"]])
        self.assertEqual(store.get(self.data, DEVICE, task["id"])["reminder"]["state"], "armed")
        self.assertEqual([item["id"] for item in tasks.due_reminders(self.data, DEVICE, now=OLD_DUE)],
                         [task["id"]])

    def test_model_time_not_understood_becomes_a_flagged_request(self):
        task = self.make_draft()
        text = "初稿改到下学期开学那会儿"
        content = json.dumps([{"type": "reschedule", "referent": "初稿",
                               "new_due": "下学期开学那会儿", "quote": text}])
        intents = extract.parse_intents(transcript(text, "u" * 24), content, now=NOW)
        self.assertEqual(len(intents), 1)
        self.assertIsNone(intents[0]["new_due_at"])
        outcome = tasks.handle_intent(self.data, DEVICE, intents[0])
        self.assertEqual(outcome["state"], "needs_choice")
        self.assertTrue(outcome["request"]["time_unrecognized"])
        self.assertEqual([item["task_id"] for item in outcome["request"]["candidates"]], [task["id"]])
        current = store.get(self.data, DEVICE, task["id"])
        self.assertEqual((current["due"], current["due_at"]), ("周三", "2026-12-09T09:00:00"))
        self.assertEqual(current["reminder"]["state"], "armed")

    def test_apply_reschedule_rejects_missing_absolute_time(self):
        task = self.make_draft()
        for blank in (None, ""):  # 最后一道防线：函数自身不收空的绝对时间
            with self.assertRaises(ValueError):
                tasks.apply_reschedule(self.data, DEVICE, task["id"], "2月30日", blank)
        current = store.get(self.data, DEVICE, task["id"])
        self.assertEqual((current["due"], current["due_at"], current["due_version"]),
                         ("周三", "2026-12-09T09:00:00", 1))
        self.assertEqual(current["reminder"], {"state": "armed", "version": 1, "fired_at": None})

    def test_repeating_unrecognized_time_reuses_one_request(self):
        self.make_draft()
        first = self.reschedule("初稿改到2月30日", "s" * 24)
        again = self.reschedule("初稿改到2月30日", "w" * 24)
        self.assertEqual(again["request"]["id"], first["request"]["id"])
        self.assertTrue(again["request"]["time_unrecognized"])
        self.assertEqual(len(tasks.list_requests(self.data, DEVICE, "needs_choice")), 1)


class TestExtraction(TaskTestCase):
    def test_reschedule_intent_carries_referent_and_new_time(self):
        result = extract.extract_rules(transcript("初稿改到周五晚八点", "j" * 24), now=NOW)
        self.assertEqual(result["items"], [])
        intent = result["intents"][0]
        self.assertEqual(intent["kind"], "reschedule")
        self.assertEqual(intent["referent"], "初稿")
        self.assertEqual(intent["new_due"], "周五晚八点")
        self.assertEqual(intent["new_due_at"], "2026-12-11T20:00:00")

    def test_referent_variants(self):
        for text, referent in (("把实验报告推迟到下周一", "实验报告"),
                               ("交初稿的时间改到周五", "交初稿"),
                               ("那个读书笔记挪到明天", "读书笔记")):
            result = extract.extract_rules(transcript(text, "k" * 24), now=NOW)
            self.assertEqual([intent["referent"] for intent in result["intents"]], [referent], text)

    def test_without_new_time_it_is_not_a_reschedule(self):
        result = extract.extract_rules(transcript("初稿改一下时间", "l" * 24), now=NOW)
        self.assertEqual(result["intents"], [])

    def test_time_parser(self):
        cases = [("周三", "2026-12-09T09:00:00"),
                 ("下周三", "2026-12-16T09:00:00"),
                 ("周五晚八点", "2026-12-11T20:00:00"),
                 ("明天上午十点", "2026-12-09T10:00:00"),
                 ("12月20号", "2026-12-20T09:00:00")]
        for text, expected in cases:
            self.assertEqual(timeparse.parse_time(text, NOW), expected, text)
        self.assertIsNone(timeparse.parse_time("我有一点想法", NOW))
        self.assertIsNone(timeparse.parse_time("2月30日", NOW))


if __name__ == "__main__":
    unittest.main()
