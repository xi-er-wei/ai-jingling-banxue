# -*- coding: utf-8 -*-
"""遗忘曲线调度（SRS）：从作答记录推算每个词的熟练度等级、下次复习日与到期词表。

规则（与 PRD「掌握度 / 复习完成率」口径对齐）：
- 等级 0~5，复习间隔依次 0 / 1 / 2 / 4 / 7 / 15 天；
- 答对（含 near）升 1 级，答错清零重学，超时降 1 级、当天再练；
- 等级 >= MASTER_LEVEL 视为「已掌握」；
- 到期 = 上次作答日 + 当前等级间隔 <= 今天；等级 0 当天即到期。
"""
from __future__ import annotations

from datetime import datetime, timedelta

from src.study import store

INTERVALS = {0: 0, 1: 1, 2: 2, 3: 4, 4: 7, 5: 15}
MAX_LEVEL = 5
MASTER_LEVEL = 4

LEVEL_LABELS = {0: "待复习", 1: "刚学过", 2: "有印象", 3: "较熟练", 4: "已掌握", 5: "已掌握"}


def _parse_day(s: str) -> datetime.date | None:
    try:
        return datetime.strptime((s or "")[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def _iter_results(speaker: str):
    """按日期升序回放全部作答记录，产出 (date, result_dict)。"""
    for day in sorted(store.list_record_dates(speaker)):
        record = store.load_record(speaker, day)
        for session in record.get("sessions") or []:
            finished = (session.get("finished_at") or f"{day} 00:00:00")[:19]
            for r in session.get("results") or []:
                if not isinstance(r, dict):
                    continue
                if r.get("result") not in ("correct", "near", "wrong", "timeout"):
                    continue
                yield day, finished, r


def word_states(speaker: str) -> dict[str, dict]:
    """逐词状态：key 优先用 word_id，缺失时退回小写单词。"""
    states: dict[str, dict] = {}
    for day, finished, r in _iter_results(speaker):
        key = r.get("word_id") or (r.get("word") or "").strip().lower()
        if not key:
            continue
        st = states.setdefault(key, {
            "word_id": key,
            "word": (r.get("word") or "").strip(),
            "meaning": (r.get("meaning") or "").strip(),
            "level": 0,
            "attempts": 0,
            "correct": 0,
            "wrong": 0,
            "timeout": 0,
            "last_result": "",
            "last_at": "",
            "last_day": "",
        })
        st["attempts"] += 1
        result = r["result"]
        st["last_result"] = result
        st["last_at"] = finished
        st["last_day"] = day
        if result in ("correct", "near"):
            st["correct"] += 1
            st["level"] = min(MAX_LEVEL, st["level"] + 1)
        elif result == "wrong":
            st["wrong"] += 1
            st["level"] = 0
        else:
            st["timeout"] += 1
            st["level"] = max(0, st["level"] - 1)

    for st in states.values():
        last = _parse_day(st["last_day"])
        st["next_review"] = (last + timedelta(days=INTERVALS[st["level"]])).strftime("%Y-%m-%d") if last else None
    return states


def _classify(st: dict, as_of: datetime.date, extra_mastered: set[str]) -> str:
    key = st["word_id"]
    if key in extra_mastered or st["level"] >= MASTER_LEVEL:
        return "mastered"
    nxt = _parse_day(st.get("next_review") or "")
    if not nxt or nxt <= as_of:
        return "due"
    return "learning"


def counts(speaker: str, as_of: datetime.date | None = None, extra_mastered: set[str] | None = None) -> dict:
    """已掌握 / 学习中 / 待复习 三个互斥数量。"""
    as_of = as_of or datetime.now().date()
    extra_mastered = extra_mastered or set()
    out = {"mastered": 0, "learning": 0, "due": 0}
    for st in word_states(speaker).values():
        out[_classify(st, as_of, extra_mastered)] += 1
    out["total"] = out["mastered"] + out["learning"] + out["due"]
    return out


def answered_on(speaker: str, day: str) -> set[str]:
    """某天已作答过的词（用于判断当天复习是否已完成）。"""
    out: set[str] = set()
    for d, _finished, r in _iter_results(speaker):
        if d != day:
            continue
        key = r.get("word_id") or (r.get("word") or "").strip().lower()
        if key:
            out.add(key)
    return out


def due_words(speaker: str, as_of: datetime.date | None = None, extra_mastered: set[str] | None = None) -> list[dict]:
    """今天应复习的词，逾期越久越靠前。"""
    as_of = as_of or datetime.now().date()
    extra_mastered = extra_mastered or set()
    out = []
    for st in word_states(speaker).values():
        if _classify(st, as_of, extra_mastered) != "due":
            continue
        nxt = _parse_day(st.get("next_review") or "")
        overdue = (as_of - nxt).days if nxt else 0
        out.append({**st, "overdue_days": max(0, overdue)})
    out.sort(key=lambda x: (-x["overdue_days"], x["last_at"]))
    return out


def learn_word_ids(speaker: str) -> set[str]:
    """学过的全部词（含已掌握），用于今日任务标注 new / review。"""
    return set(word_states(speaker).keys())


def learned_words(speaker: str) -> set[str]:
    """学过的单词文本（小写），用于从新词池里剔除已学词。"""
    return {(st.get("word") or "").strip().lower() for st in word_states(speaker).values() if st.get("word")}


def word_states_before(speaker: str, day: str) -> dict[str, dict]:
    """截至某天开始前的状态（不含当天作答），用来算「今天进来时有多少词到期」。"""
    states: dict[str, dict] = {}
    for d, finished, r in _iter_results(speaker):
        if d >= day:
            break
        key = r.get("word_id") or (r.get("word") or "").strip().lower()
        if not key:
            continue
        st = states.setdefault(key, {
            "word_id": key, "word": (r.get("word") or "").strip(),
            "meaning": (r.get("meaning") or "").strip(),
            "level": 0, "attempts": 0, "correct": 0, "wrong": 0, "timeout": 0,
            "last_result": "", "last_at": "", "last_day": "",
        })
        st["attempts"] += 1
        result = r["result"]
        st["last_result"] = result
        st["last_at"] = finished
        st["last_day"] = d
        if result in ("correct", "near"):
            st["correct"] += 1
            st["level"] = min(MAX_LEVEL, st["level"] + 1)
        elif result == "wrong":
            st["wrong"] += 1
            st["level"] = 0
        else:
            st["timeout"] += 1
            st["level"] = max(0, st["level"] - 1)
    for st in states.values():
        last = _parse_day(st["last_day"])
        st["next_review"] = (last + timedelta(days=INTERVALS[st["level"]])).strftime("%Y-%m-%d") if last else None
    return states


def review_rate(speaker: str, as_of: datetime.date | None = None, extra_mastered: set[str] | None = None) -> float | None:
    """今天到期词中已完成的比例；没有到期词时返回 None（前端显示统计中）。

    分母取「今天进来时」的到期词（不含当天作答造成的影响），分子为其中当天已作答的。
    """
    as_of = as_of or datetime.now().date()
    day = as_of.strftime("%Y-%m-%d")
    extra_mastered = extra_mastered or set()
    due = {k for k, st in word_states_before(speaker, day).items()
           if _classify(st, as_of, extra_mastered) == "due"}
    if not due:
        return None
    done = due & answered_on(speaker, day)
    return round(len(done) / len(due), 2)


def review_rate_in_range(speaker: str, start: datetime.date, end: datetime.date,
                         extra_mastered: set[str] | None = None) -> float | None:
    """区间内复习完成率：逐日「进来时到期词」并集与实际完成数之比。"""
    extra_mastered = extra_mastered or set()
    need: set[str] = set()
    done: set[str] = set()
    cursor = start
    while cursor <= end:
        day = cursor.strftime("%Y-%m-%d")
        due = {k for k, st in word_states_before(speaker, day).items()
               if _classify(st, cursor, extra_mastered) == "due"}
        need |= due
        done |= due & answered_on(speaker, day)
        cursor += timedelta(days=1)
    if not need:
        return None
    return round(len(done) / len(need), 2)
