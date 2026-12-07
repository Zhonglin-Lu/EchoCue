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

CUE = {
    "todo": r"(提交|上交|交|截止|ddl|作业|报告|论文|实验|准备|复习|考试|答辩|汇报)",
    "key_point": r"(重点|必考|考点|记住|注意|划重点)",
    "idea": r"(想法|灵感|点子|可以试试|不如|要不|我在想|能不能|或许可以)",
    "commitment": r"(我会|我答应|我说过|你帮我|说好|约定|我来"
                  r"|我.{0,8}(?:发|给|交|带|写|做)你|你.{0,8}(?:发|给|帮|带)我)",
}
DATE = re.compile(r"(下周[一二三四五六日天]|周[一二三四五六日天]|明天|后天|今天|今晚"
                  r"|\d{1,2}月\d{1,2}[日号]|\d{1,2}[日号]前)")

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
4. confidence 用 0 到 1 的小数；不确定就不要抽。
5. 只输出 JSON 数组，不要任何解释。数组元素字段：type, content, due, people, quote, confidence。"""


def build_item(session, kind, content, due, people, quote, start, end, confidence):
    digest = hashlib.sha1(f"{session}|{kind}|{quote}".encode("utf-8")).hexdigest()[:12]
    return {
        "id": f"m_{digest}",
        "type": kind,
        "content": content,
        "due": due,
        "people": people,
        "source": {"session": session, "quote": quote, "start": start, "end": end},
        "confidence": round(float(confidence), 2),
        "status": "pending",
        "created": time.time(),
    }


def locate(segments, quote):
    for segment in segments:
        if quote and quote in (segment.get("text") or ""):
            return segment.get("start"), segment.get("end")
    return None, None


def extract_rules(transcript, **_):
    """Fallback used until an LLM backend is configured: cue words plus date patterns."""
    items = []
    for segment in transcript.get("segments", []):
        text = (segment.get("text") or "").strip()
        if not text:
            continue
        for kind, pattern in CUE.items():
            cues = re.findall(pattern, text, re.IGNORECASE)
            if not cues:
                continue
            due = DATE.search(text)
            confidence = min(0.9, 0.5 + 0.2 * bool(due) + 0.1 * (len(cues) > 1))
            items.append(build_item(transcript["session"], kind, text,
                                    due.group(0) if due else None, [], text,
                                    segment.get("start"), segment.get("end"), confidence))
    return items


def parse_items(transcript, content):
    text = content.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\n|\n```$", "", text)
    start, end = text.find("["), text.rfind("]")
    if start < 0 or end < start:
        raise ValueError("Model response contains no JSON array")
    items = []
    for entry in json.loads(text[start:end + 1]):
        kind = entry.get("type")
        content_text = (entry.get("content") or "").strip()
        quote = (entry.get("quote") or "").strip()
        if kind not in store.TYPES or not content_text or not quote:
            continue
        begin, finish = locate(transcript.get("segments", []), quote)
        items.append(build_item(transcript["session"], kind, content_text, entry.get("due"),
                                [person for person in entry.get("people", []) if person],
                                quote, begin, finish, entry.get("confidence", 0.5)))
    return items


def extract_llm(transcript, model="Qwen/Qwen2.5-72B-Instruct",
                base_url="https://api-inference.modelscope.cn/v1", api_key=None, timeout=60, **_):
    """OpenAI-compatible chat completion; the API key is read from MODELSCOPE_API_KEY by default."""
    key = api_key or os.environ.get("MODELSCOPE_API_KEY")
    if not key:
        raise ValueError("Set MODELSCOPE_API_KEY or pass --api-key")
    body = json.dumps({
        "model": model,
        "temperature": 0,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": transcript.get("text", "")},
        ],
    }).encode("utf-8")
    request = urllib.request.Request(
        f"{base_url.rstrip('/')}/chat/completions",
        data=body,
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = json.loads(response.read().decode("utf-8"))
    return parse_items(transcript, payload["choices"][0]["message"]["content"])


BACKENDS = {"rules": extract_rules, "llm": extract_llm}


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
    items = BACKENDS[args.backend](transcript, **options)

    if args.dry_run:
        print(json.dumps(items, ensure_ascii=False, indent=2))
        return
    added = store.append(args.data, transcript["device"], items)
    print(f"extracted={len(items)} added={len(added)}", flush=True)
    for item in added:
        print(json.dumps({key: item[key] for key in ("id", "type", "content", "due", "confidence")},
                         ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
