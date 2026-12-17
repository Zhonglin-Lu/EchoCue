"""Turn a transcript into structured memory items and store them."""

import argparse
import hashlib
import json
import os
import re
import time
import urllib.request
from pathlib import Path

import store
import tasks
import timeparse
from retention import mark_extracted, release_wav

CUE = {
    "todo": r"(提交|上交|交|截止|ddl|作业|报告|论文|实验|准备|复习|考试|答辩|汇报)",
    "key_point": r"(重点|必考|考点|记住|注意|划重点)",
    "idea": r"(想法|灵感|点子|可以试试|不如|要不|我在想|能不能|或许可以)",
    "commitment": r"(我会|我答应|我说过|你帮我|说好|约定|我来"
                  r"|我.{0,8}(?:发|给|交|带|写|做)你|你.{0,8}(?:发|给|帮|带)我)",
}
# 指派句式：把事情分给某个人。「交给李明」→ owner 为李明，缺省是 self。
ASSIGN = re.compile(r"(?:交给|交由|分给|指派给|安排给|分配给|托付给|麻烦|让|请|由|叫)\s*"
                    r"([\u4e00-\u9fa5]{2,3}?)"
                    r"(?=(?:来|去|做|负责|处理|跟进|完成|把|在|的|了|帮|带|发|写|交|买|送|弄|搞|看|学|问|找|"
                    r"改|定|排|记|想|要|会|能|可|别|不|先|再|后|前|时|今|明|周|下|上|号|日|点|分|"
                    r"[，。,.！!？?；;、]|$))")
NOT_A_NAME = ("我", "你", "他", "她", "它", "咱", "俺", "自己", "大家", "同学",
              "我们", "你们", "他们", "咱们", "注意", "放心", "记得", "别", "帮", "稍", "等")
# 改期句式：必须同时给出指代对象与新时间，否则不当作改期意图。
RESCHEDULE = re.compile(r"(改到|改成|改期到|改期|改在|改为|推迟到|推迟|延期到|延期|顺延到|"
                        r"提前到|提前|挪到|移到|换到|调整到|延后到|延后)")
REFERENT_TAIL = re.compile(r"(的时间点?|的日期|的截止日期|的截止时间|的ddl|时间点?|日期|截止日期|截止时间|ddl)$",
                           re.IGNORECASE)
REFERENT_HEAD = re.compile(r"^(?:把|将|那个|这个|那件|这件|那条|这条|它|他|她|咱们|我们|我|你|请|麻烦)+")
RESCHEDULE_KIND = "reschedule"

# 连续录音抽取窗口：ASR 段间静音超过 30 秒切窗；单窗文本上限 3000 字符。
# 这两个值是工程默认，不是产品验收参数；超长段优先拆窗，避免整段被丢掉。
WINDOW_GAP_SECONDS = 30.0
WINDOW_MAX_CHARS = 3000

SYSTEM_PROMPT = """你是学生随身助理的记忆抽取器。输入是一段学生日常对话的转写文本。
只抽取这四类信息：
- todo：待办，有明确动作或截止时间
- key_point：老师强调的重点或考点
- idea：想法或灵感
- commitment：承诺，包括我答应别人的和别人答应我的

规则：
1. 每条必须给出 quote，即转写文本中支持该结论的原句，逐字摘录，不要改写。
2. due 只在文本里明确出现时间时填写，否则为 null，不要推测。
3. people 只填文本中明确提到的人名或称呼。
4. owner 是这件事由谁做：自己做填 self，明确指派给别人时填那个人名。
5. confidence 用 0 到 1 的小数；不确定就不要抽。
6. 如果这句话是在改期（把某件事改到另一个时间），不要输出 todo，
   而是输出一条 type 为 reschedule 的条目，字段为：type, referent（被改期的是哪件事）,
   new_due（新的时间表述）, quote, confidence。
7. 只输出 JSON 数组，不要任何解释。数组元素字段：type, content, due, people, owner, quote, confidence。"""


def detect_owner(text):
    """区分「我做」与「分给别人」：返回 (owner, people)。默认 self。"""
    for match in ASSIGN.finditer(text):
        name = match.group(1)
        if any(word in name for word in NOT_A_NAME):
            continue
        return name, [name]
    return "self", []


def _referent(head):
    """从改期线索词之前的文本里取出被改期的对象。"""
    text = head.strip()
    take = re.search(r"(?:把|将)([^，。,.！!？?；;]+)$", text)
    if take:
        text = take.group(1)
    text = REFERENT_HEAD.sub("", text)
    text = REFERENT_TAIL.sub("", text)
    return text.strip("的 ，,。.！!？?；;、")


def detect_reschedule(text, now=None):
    """识别改期意图；指代对象或新时间缺一个都返回 None。

    新时间的绝对值由 timeparse 解析，模型只负责给出表述。
    """
    cue = RESCHEDULE.search(text)
    if not cue:
        return None
    referent = _referent(text[:cue.start()])
    if not referent:
        return None
    found = timeparse.find_time(text[cue.end():])
    if not found:
        return None
    new_due = found[0]
    return {"kind": RESCHEDULE_KIND, "referent": referent, "new_due": new_due,
            "new_due_at": timeparse.parse_time(new_due, now), "quote": text}


def build_item(session, kind, content, due, people, quote, start, end, confidence,
               owner="self", now=None):
    item = {
        "id": f"m_{hashlib.sha1(f'{session}|{kind}|{quote}'.encode('utf-8')).hexdigest()[:12]}",
        "type": kind,
        "content": content,
        "due": due,
        "people": people,
        "owner": owner,
        "source": {"session": session, "quote": quote, "start": start, "end": end},
        "confidence": round(float(confidence), 2),
        "status": "pending",
        "created": time.time(),
    }
    if kind == tasks.TASK_TYPE:
        # 待办用稳定 ID：创建时生成，之后改期、改内容都不再变化
        item["id"] = tasks.new_task_id()
        due_at = timeparse.parse_time(due, now) if due else None
        item["due_at"] = due_at
        item["due_version"] = 1 if due_at else 0
        item["reminder"] = tasks.reminder_record(item["due_version"], "armed" if due_at else "none")
    return item



def locate(segments, quote):
    for segment in segments:
        if quote and quote in (segment.get("text") or ""):
            return segment.get("start"), segment.get("end")
    return None, None


def _segment_start(segment):
    value = segment.get("start")
    return float(value) if isinstance(value, (int, float)) else 0.0


def _segment_end(segment, start):
    value = segment.get("end")
    return float(value) if isinstance(value, (int, float)) else start


def _split_segment(segment, max_chars):
    """把超长单段按字符拆开，并按字符比例分配绝对起止时间。"""
    text = segment["text"]
    if len(text) <= max_chars:
        return [segment]
    start = _segment_start(segment)
    end = _segment_end(segment, start)
    chunks = [text[index:index + max_chars] for index in range(0, len(text), max_chars)]
    pieces = []
    total = len(text)
    cursor = 0
    for chunk in chunks:
        chunk_start = start + (end - start) * cursor / total
        cursor += len(chunk)
        chunk_end = start + (end - start) * cursor / total
        piece = dict(segment)
        piece.update({"text": chunk, "start": round(chunk_start, 3),
                      "end": round(chunk_end, 3)})
        pieces.append(piece)
    return pieces


def build_windows(transcript, gap_seconds=WINDOW_GAP_SECONDS, max_chars=WINDOW_MAX_CHARS):
    """按 ASR 段间空隙切窗，并给每个窗口保留绝对时间偏移。

    - 空隙 >= gap_seconds 时切窗；
    - 单窗文本超过 max_chars 时切窗；
    - 单个超长段按字符拆成多段，时间按字符比例分配；
    - 整段静音返回空列表，不调用 LLM。
    """
    raw = [dict(segment) for segment in transcript.get("segments") or []]
    segments = []
    for segment in raw:
        text = segment.get("text") or ""
        if not text.strip():
            continue
        start = _segment_start(segment)
        segment["start"] = start
        segment["end"] = _segment_end(segment, start)
        segments.append(segment)
    if not segments and (transcript.get("text") or "").strip():
        segments = [{"text": transcript["text"], "start": 0.0, "end": 0.0}]

    chunks = []
    for segment in segments:
        chunks.extend(_split_segment(segment, max_chars))

    windows = []
    current = []
    for segment in chunks:
        if current and segment["start"] - current[-1]["end"] >= gap_seconds:
            windows.append(current)
            current = []
        # 换行分隔符也计入长度上限，保证 window["text"] 本身不超限。
        current_chars = sum(len(item["text"]) for item in current) + max(0, len(current) - 1)
        cost = len(segment["text"]) + (1 if current else 0)
        if current and current_chars + cost > max_chars:
            windows.append(current)
            current = []
        current.append(segment)
    if current:
        windows.append(current)

    result = []
    for index, items in enumerate(windows):
        text = "\n".join(item["text"] for item in items)
        start = items[0]["start"]
        end = items[-1]["end"]
        result.append({"index": index, "text": text, "start": start, "end": end,
                       "segments": items,
                       "prompt": f"[{start:.3f}-{end:.3f}] {text}"})
    return result


def extract_rules(transcript, now=None, **_):
    """Fallback used until an LLM backend is configured: cue words plus date patterns.

    返回 {"items": [...], "intents": [...]}；改期句只产出意图，不再当新任务抽取。
    """
    items = []
    intents = []
    for window in build_windows(transcript):
        for segment in window["segments"]:
            text = (segment.get("text") or "").strip()
            if not text:
                continue
            intent = detect_reschedule(text, now)
            if intent:
                intent.update({"session": transcript["session"],
                               "start": segment.get("start"), "end": segment.get("end")})
                intents.append(intent)
                continue
            found = timeparse.find_time(text)
            due = found[0] if found else None
            owner, people = detect_owner(text)
            for kind, pattern in CUE.items():
                cues = re.findall(pattern, text, re.IGNORECASE)
                if not cues:
                    continue
                confidence = min(0.9, 0.5 + 0.2 * bool(due) + 0.1 * (len(cues) > 1))
                items.append(build_item(transcript["session"], kind, text,
                                        due, people, text,
                                        segment.get("start"), segment.get("end"), confidence,
                                        owner=owner, now=now))
    return {"items": items, "intents": intents}


def _entries(content):
    """从模型回复里取出 JSON 数组。"""
    text = content.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\n|\n```$", "", text)
    start, end = text.find("["), text.rfind("]")
    if start < 0 or end < start:
        raise ValueError("Model response contains no JSON array")
    return json.loads(text[start:end + 1])


def parse_items(transcript, content, now=None):
    items = []
    for entry in _entries(content):
        kind = entry.get("type")
        content_text = (entry.get("content") or "").strip()
        quote = (entry.get("quote") or "").strip()
        if kind not in store.TYPES or not content_text or not quote:
            continue
        begin, finish = locate(transcript.get("segments", []), quote)
        items.append(build_item(transcript["session"], kind, content_text, entry.get("due"),
                                [person for person in entry.get("people", []) if person],
                                quote, begin, finish, entry.get("confidence", 0.5),
                                owner=entry.get("owner") or "self", now=now))
    return items


def parse_intents(transcript, content, now=None):
    """从模型回复里解析改期意图：type 为 reschedule，必须同时给出 referent 与 new_due。"""
    intents = []
    for entry in _entries(content):
        if entry.get("type") != RESCHEDULE_KIND:
            continue
        referent = (entry.get("referent") or "").strip()
        new_due = (entry.get("new_due") or "").strip()
        quote = (entry.get("quote") or "").strip()
        if not referent or not new_due:
            continue
        begin, finish = locate(transcript.get("segments", []), quote)
        intents.append({"kind": RESCHEDULE_KIND, "referent": referent, "new_due": new_due,
                        "new_due_at": timeparse.parse_time(new_due, now), "quote": quote,
                        "session": transcript["session"], "start": begin, "end": finish})
    return intents


def _chat_completion(prompt, model, base_url, key, timeout):
    body = json.dumps({
        "model": model,
        "temperature": 0,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
    }).encode("utf-8")
    request = urllib.request.Request(
        f"{base_url.rstrip('/')}/chat/completions",
        data=body,
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = json.loads(response.read().decode("utf-8"))
    return payload["choices"][0]["message"]["content"]


def extract_llm(transcript, model="Qwen/Qwen2.5-72B-Instruct",
                base_url="https://api-inference.modelscope.cn/v1", api_key=None, timeout=60,
                now=None, _chat=None, **_):
    """OpenAI-compatible chat completion, one call per window.

    window["prompt"] 带绝对时间偏移；窗口切分与长度上限见 build_windows()。
    _chat 仅供无 API key 的 stub 测试注入。
    """
    key = api_key or os.environ.get("MODELSCOPE_API_KEY")
    if _chat is None and not key:
        raise ValueError("Set MODELSCOPE_API_KEY or pass --api-key")
    chat = _chat or (lambda prompt: _chat_completion(prompt, model, base_url, key, timeout))
    items, intents = [], []
    for window in build_windows(transcript):
        content = chat(window["prompt"])
        items.extend(parse_items(transcript, content, now=now))
        intents.extend(parse_intents(transcript, content, now=now))
    return {"items": items, "intents": intents}


def extract_stub(transcript, now=None, **_):
    """无 API key 的确定性 stub：仍走同一套窗口切分/合并，便于验证边界。"""
    return extract_rules(transcript, now=now)


BACKENDS = {"rules": extract_rules, "stub": extract_stub, "llm": extract_llm}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--transcript", type=Path, required=True, help="transcript.json from asr_worker")
    parser.add_argument("--data", type=Path, required=True, help="receiver data directory")
    parser.add_argument("--backend", choices=sorted(BACKENDS), default="rules")
    parser.add_argument("--model", default="Qwen/Qwen2.5-72B-Instruct")
    parser.add_argument("--base-url", default="https://api-inference.modelscope.cn/v1")
    parser.add_argument("--api-key", default=None, help="prefer the MODELSCOPE_API_KEY environment variable")
    parser.add_argument("--dry-run", action="store_true", help="print items without storing them")
    args = parser.parse_args()

    transcript = json.loads(args.transcript.read_text(encoding="utf-8-sig"))
    options = {"model": args.model, "base_url": args.base_url, "api_key": args.api_key}
    result = BACKENDS[args.backend](transcript, **options)
    items, intents = result["items"], result["intents"]

    if args.dry_run:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    added = store.append(args.data, transcript["device"], items)
    print(f"extracted={len(items)} added={len(added)}", flush=True)
    for item in added:
        print(json.dumps({key: item[key] for key in ("id", "type", "content", "due", "confidence")},
                         ensure_ascii=False), flush=True)
    for intent in intents:
        outcome = tasks.handle_intent(args.data, transcript["device"], intent)
        print(json.dumps({"intent": intent["kind"], "referent": intent["referent"],
                          "new_due": intent["new_due"], "state": outcome["state"],
                          "task_id": outcome["task"]["id"] if outcome["task"] else None,
                          "request_id": outcome["request"]["id"],
                          "time_unrecognized": outcome["request"].get("time_unrecognized"),
                          "candidates": [item["task_id"] for item in outcome["request"]["candidates"]]},
                         ensure_ascii=False), flush=True)

    # 抽取成功：写标记后立即释放 WAV（默认「抽取成功后即删」，待产品确认）。
    # 标记写失败时保留音频，交给 retention.py 的 7 天失败保留策略。
    device, session = transcript.get("device"), transcript.get("session")
    if device and session:
        session_dir = args.data / device / session
        marker = {"at": time.time(), "backend": args.backend, "items": len(items),
                  "added": len(added), "intents": len(intents)}
        try:
            mark_extracted(session_dir, marker)
        except OSError as error:
            print(f"EXTRACT_MARK_FAILED {type(error).__name__}: {error}", flush=True)
        else:
            wav = args.data / device / (transcript.get("wav") or f"{session}.wav")
            if release_wav(wav):
                print(f"WAV_RELEASED {wav}", flush=True)


if __name__ == "__main__":
    main()
