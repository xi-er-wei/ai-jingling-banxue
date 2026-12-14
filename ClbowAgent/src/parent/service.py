# -*- coding: utf-8 -*-
"""家长端业务层：把学习域原始数据拼成小程序要的视图（档案 / 今日任务 / 日报 / 周报 / 错词本）。

只读 src.study.store 的既有文件结构，不改学习引擎的落库口径：
  plan/{child_id}.json
  records/{child_id}/{YYYY-MM-DD}.json  ->  sessions[].results[] + summary
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

from src.core.config import get_settings
from src.parent import runtime, store
from src.study import judge, srs
from src.study import store as study_store

# 音色目录：均为豆包 Seed-TTS 2.0 已验证可用的 uranus 音色
VOICE_CATALOG = [
    {"voice_id": "zh_female_yingyujiaoxue_uranus_bigtts", "name": "英语老师", "gender": "female"},
    {"voice_id": "zh_female_vv_uranus_bigtts", "name": "活泼女声", "gender": "female"},
    {"voice_id": "zh_female_gaolengyujie_uranus_bigtts", "name": "清冷御姐", "gender": "female"},
]

_TEXTBOOK_NAMES = {
    "renjiao": "人教版",
    "waiyan": "外研版",
    "yiqi": "译林版",
    "beishi": "北师大版",
    "sujiao": "苏教版",
}


def voices(selected: str = "") -> list[dict]:
    """音色列表：配置里的音色不在目录内时补到最前面，避免小程序选不到当前值。"""
    current = selected or get_settings().doubao_tts_voice
    items = [dict(v) for v in VOICE_CATALOG]
    if current and all(v["voice_id"] != current for v in items):
        items.insert(0, {"voice_id": current, "name": "当前默认", "gender": "female"})
    for v in items:
        v["selected"] = v["voice_id"] == current
    return items


def textbooks() -> list[dict]:
    root = study_store.STUDY_DIR / "wordlists"
    out = []
    if not root.exists():
        return out
    for d in sorted(p for p in root.iterdir() if p.is_dir()):
        grades = sorted(int(p.stem) for p in d.glob("*.json") if p.stem.isdigit())
        out.append({
            "textbook_id": d.name,
            "name": _TEXTBOOK_NAMES.get(d.name, d.name),
            "grades": grades,
        })
    return out


# --------------------------------------------------------------------------
# 设备视图
# --------------------------------------------------------------------------
def device_view(child_id: str) -> dict | None:
    bind = store.device_of_child(child_id)
    if not bind:
        return None
    return _bound_device(bind)


def devices_of_family(family_id: str) -> list[dict]:
    """家庭全部设备（设备页列表 / 下拉选择用），每台都带实时在线状态。"""
    return [_bound_device(b) for b in store.devices_of_family(family_id)]


def _bound_device(bind: dict) -> dict:
    code = bind["device_code"]
    online = runtime.is_online(code)
    default_child = store.default_child_of_family(bind.get("family_id", ""))
    return {
        "device_id": code,
        "device_code": code,
        "family_id": bind.get("family_id"),
        # 设备绑的是家庭，child_id/default_child_id 表示「默认记到哪个孩子名下」
        "child_id": default_child,
        "default_child_id": default_child,
        "online": online,
        "last_seen": bind.get("last_seen") or None,
        "scene": runtime.scene_of(code) if online else "offline",
        "bound_at": bind.get("bound_at"),
    }


# --------------------------------------------------------------------------
# 档案 / 家庭
# --------------------------------------------------------------------------
def question_style(child: dict) -> str:
    try:
        g = int(child.get("grade") or 3)
    except (TypeError, ValueError):
        g = 3
    if 1 <= g <= 2:
        return "en_to_zh"
    if g >= 7:
        return "spelling"
    return "zh_to_en"


def child_profile(child: dict) -> dict:
    plan = study_store.load_plan(child["id"])
    voice = store.voice_settings(child["id"])
    return {
        "child_id": child["id"],
        "nickname": child.get("nickname", ""),
        "avatar": child.get("avatar", ""),
        "grade": int(child.get("grade") or 3),
        "textbook_id": plan.get("textbook") or child.get("textbook_id") or "renjiao",
        "textbook_name": _TEXTBOOK_NAMES.get(plan.get("textbook") or "", plan.get("textbook") or ""),
        "term": child.get("term", "上"),
        "daily_words": int(plan.get("daily_words") or 5),
        "recommended_daily_words": store.default_daily_words(child.get("grade")),
        "order": plan.get("order", "sequence"),
        "unit": plan.get("unit"),
        "question_style": question_style(child),
        "spelling_required": bool(judge.spelling_required(child.get("grade"))),
        "new_review_ratio": float(child.get("new_review_ratio", 0.3)),
        "config_version": int(child.get("config_version") or 1),
        "push": child.get("push") or {},
        "voice": {
            "voice_id": voice.get("voice_id"),
            "speed": float(voice.get("speed", 1.0)),
            "volume": int(voice.get("volume", 70)),
        },
        "device": device_view(child["id"]),
    }


def family_view(account: dict) -> dict:
    family = store.get_family(account["family_id"]) or {}
    children = [child_profile(c) for c in store.children_of(account["family_id"])]
    first_voice = (children[0]["voice"]["voice_id"] if children else "")
    return {
        "family": {
            "family_id": family.get("id", ""),
            "name": family.get("name", "我的家庭"),
            "created_at": family.get("created_at"),
        },
        "children": children,
        "textbooks": textbooks(),
        "voices": voices(first_voice),
    }


# --------------------------------------------------------------------------
# 学习记录读取
# --------------------------------------------------------------------------
def _parse_dt(value: str):
    try:
        return datetime.strptime(value or "", "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def _session_stats(record: dict) -> dict:
    """把某天文件里所有 session 摊平成一份统计。"""
    results = []
    legacy_words = []
    duration = 0.0
    stars = 0
    for s in record.get("sessions") or []:
        for r in s.get("results") or []:
            results.append(r)
        if not s.get("results"):
            legacy_words.extend(s.get("words") or [])
        stars += int((s.get("summary") or {}).get("stars") or 0)
        start, end = _parse_dt(s.get("started_at")), _parse_dt(s.get("finished_at"))
        if start and end and end > start:
            duration += (end - start).total_seconds()

    counts = {"correct": 0, "near": 0, "wrong": 0, "timeout": 0}
    for r in results:
        key = r.get("result")
        if key in counts:
            counts[key] += 1

    answered = len(results)
    learned = len({r.get("word_id") or (r.get("word") or "").lower() for r in results})
    if not results:
        learned = len({(w or "").lower() for w in legacy_words if w})

    return {
        "results": results,
        "learned_words": learned,
        "total_answers": answered,
        "correct": counts["correct"],
        "near": counts["near"],
        "wrong": counts["wrong"],
        "timeout": counts["timeout"],
        "correct_rate": round((counts["correct"] + counts["near"]) * 100 / answered) if answered else 0,
        "duration_seconds": int(min(3600, duration)),
        "stars": stars,
        "sessions": len(record.get("sessions") or []),
    }


def _iter_records(child_id: str, start: date, end: date):
    for d in study_store.list_record_dates(child_id):
        try:
            day = datetime.strptime(d, "%Y-%m-%d").date()
        except ValueError:
            continue
        if start <= day <= end:
            yield d, day, study_store.load_record(child_id, d)


def _weak_words(results: list[dict], limit: int = 3) -> list[dict]:
    agg: dict[str, dict] = {}
    for r in results:
        if r.get("result") not in ("wrong", "timeout"):
            continue
        key = r.get("word_id") or (r.get("word") or "").lower()
        item = agg.setdefault(key, {
            "word_id": key,
            "word": r.get("word", ""),
            "meaning": r.get("meaning", ""),
            "wrong_count": 0,
        })
        item["wrong_count"] += 1
    return sorted(agg.values(), key=lambda x: -x["wrong_count"])[:limit]


def daily_report(child_id: str, day_str: str | None = None) -> dict:
    day = day_str or datetime.now().strftime("%Y-%m-%d")
    try:
        day_date = datetime.strptime(day, "%Y-%m-%d").date()
    except ValueError:
        raise ValueError("bad_date")
    record = study_store.load_record(child_id, day)
    stats = _session_stats(record)
    mastered_extra = set(store.mastered_words(child_id))
    today_counts = srs.counts(child_id, day_date, mastered_extra)
    yesterday_counts = srs.counts(child_id, day_date - timedelta(days=1), mastered_extra)
    return {
        "child_id": child_id,
        "date": day,
        "learned_words": stats["learned_words"],
        "total_answers": stats["total_answers"],
        "correct": stats["correct"],
        "near": stats["near"],
        "wrong": stats["wrong"],
        "timeout": stats["timeout"],
        "correct_rate": stats["correct_rate"],
        "duration_seconds": stats["duration_seconds"],
        "duration_minutes": round(stats["duration_seconds"] / 60, 1),
        "stars": stats["stars"],
        "sessions": stats["sessions"],
        "mastery": today_counts,
        # 已掌握词数相较前一天的变化（+/-），供报告页展示涨跌
        "mastery_change": today_counts["mastered"] - yesterday_counts["mastered"],
        "review_completion_rate": srs.review_rate(child_id, day_date, mastered_extra),
        "weak_words": _weak_words(stats["results"]),
    }


def _weak_units(child_id: str, results: list[dict], limit: int = 3) -> list[dict]:
    plan = study_store.load_plan(child_id)
    unit_of = {}
    for u in study_store.load_wordlist(plan.get("textbook"), plan.get("grade")):
        for w in u.get("words") or []:
            en = (w.get("en") or "").strip().lower()
            if en:
                unit_of[en] = u.get("unit")

    agg: dict = {}
    for r in results:
        if r.get("result") not in ("wrong", "timeout"):
            continue
        unit = unit_of.get((r.get("word") or "").strip().lower())
        if unit is None:
            continue
        agg[unit] = agg.get(unit, 0) + 1
    items = [{"unit": u, "wrong_count": n} for u, n in agg.items()]
    return sorted(items, key=lambda x: -x["wrong_count"])[:limit]


def _advice(active_days: int, avg_rate: int) -> str:
    if active_days == 0:
        return "本周还没有学习记录，建议每天固定一个时间陪孩子学 10 分钟。"
    if active_days <= 2:
        return "本周学习天数偏少，先把「每天开机一次」的习惯建立起来，再考虑加词量。"
    if avg_rate and avg_rate < 60:
        return "正确率偏低，建议把每日词量调小一点，先保证能答对再逐步加量。"
    if avg_rate >= 85:
        return "正确率很稳，可以适当增加每日词量或尝试更高年级的题型。"
    return "节奏正常，继续保持每天学一轮；错词本里的词优先复习。"


def weekly_report(child_id: str, end_str: str | None = None) -> dict:
    end_day = datetime.strptime(end_str, "%Y-%m-%d").date() if end_str else datetime.now().date()
    start_day = end_day - timedelta(days=6)

    trend = []
    all_results = []
    total_duration = 0
    total_learned = 0
    active_days = 0
    rate_sum = 0
    rate_days = 0

    by_date: dict[str, dict] = {}
    for d, _day, record in _iter_records(child_id, start_day, end_day):
        by_date[d] = record

    for i in range(7):
        day = start_day + timedelta(days=i)
        d = day.strftime("%Y-%m-%d")
        record = by_date.get(d)
        if record:
            stats = _session_stats(record)
            active_days += 1
            total_duration += stats["duration_seconds"]
            total_learned += stats["learned_words"]
            all_results.extend(stats["results"])
            if stats["total_answers"]:
                rate_sum += stats["correct_rate"]
                rate_days += 1
            trend.append({
                "date": d,
                "learned_words": stats["learned_words"],
                "duration_seconds": stats["duration_seconds"],
                "correct_rate": stats["correct_rate"],
            })
        else:
            trend.append({"date": d, "learned_words": 0, "duration_seconds": 0, "correct_rate": 0})

    # 连续天数：从结束日往前数有记录的天数（当天没学但昨天学了也会断）
    streak = 0
    cursor = end_day
    while cursor >= start_day and cursor.strftime("%Y-%m-%d") in by_date:
        streak += 1
        cursor -= timedelta(days=1)

    avg_rate = round(rate_sum / rate_days) if rate_days else 0
    mastered_extra = set(store.mastered_words(child_id))
    end_counts = srs.counts(child_id, end_day, mastered_extra)
    prev_counts = srs.counts(child_id, end_day - timedelta(days=1), mastered_extra)
    return {
        "child_id": child_id,
        "start_date": start_day.strftime("%Y-%m-%d"),
        "end_date": end_day.strftime("%Y-%m-%d"),
        "active_days": active_days,
        "total_learned": total_learned,
        "total_duration_seconds": total_duration,
        "total_duration_minutes": round(total_duration / 60, 1),
        "avg_correct_rate": avg_rate,
        "streak_days": streak,
        "trend": trend,
        "weak_units": _weak_units(child_id, all_results),
        "mastery": end_counts,
        "mastery_change": end_counts["mastered"] - prev_counts["mastered"],
        "review_completion_rate": srs.review_rate_in_range(child_id, start_day, end_day, mastered_extra),
        "advice": _advice(active_days, avg_rate),
    }


# --------------------------------------------------------------------------
# 今日任务
# --------------------------------------------------------------------------
def _today_progress(child_id: str, day: str) -> dict:
    record = study_store.load_record(child_id, day)
    stats = _session_stats(record)
    done = {r.get("word_id") for r in stats["results"] if r.get("word_id")}
    return {
        "done": len(done),
        "answered": stats["total_answers"],
        "correct": stats["correct"] + stats["near"],
        "wrong": stats["wrong"],
        "timeout": stats["timeout"],
        "stars": stats["stars"],
    }


def today_plan(child_id: str) -> dict:
    plan, words = study_store.build_daily_words(child_id)
    today = datetime.now().strftime("%Y-%m-%d")

    # 之前学过的词 -> today 里标成 review；没学过的标 new
    seen: set[str] = set()
    start = datetime.now().date() - timedelta(days=89)
    for _d, _day, record in _iter_records(child_id, start, datetime.now().date()):
        for s in record.get("sessions") or []:
            for r in s.get("results") or []:
                en = (r.get("word") or "").strip().lower()
                if en:
                    seen.add(en)
            for w in s.get("words") or []:
                if isinstance(w, str) and w:
                    seen.add(w.strip().lower())

    textbook = plan.get("textbook") or "textbook"
    grade = plan.get("grade") or 3
    out = []
    for i, w in enumerate(words):
        en = (w.get("en") or "").strip()
        out.append({
            "word_id": f"{textbook}_{grade}_{en.lower()}",
            "word": en,
            "meaning": (w.get("zh") or "").strip(),
            "sentence": (w.get("sentence") or "").strip(),
            "unit": w.get("unit"),
            "order": i + 1,
            # 调度已给出 source（到期复习 / 新词）；兜底按是否学过判断
            "source": w.get("source") or ("review" if en.lower() in seen else "new"),
        })

    child = store.get_child(child_id) or {}
    return {
        "child_id": child_id,
        "date": today,
        "plan": plan,
        "words": out,
        "count": len(out),
        "progress": _today_progress(child_id, today),
        "config_version": int(child.get("config_version") or 1),
    }


# --------------------------------------------------------------------------
# 错词本
# --------------------------------------------------------------------------
def mistakes(child_id: str, days: int = 30, include_mastered: bool = False) -> list[dict]:
    end_day = datetime.now().date()
    start_day = end_day - timedelta(days=max(1, days) - 1)
    mastered = set(store.mastered_words(child_id))

    agg: dict[str, dict] = {}
    # 按日期升序回放，保证 last_at / last_result 是最新一次
    records = sorted(_iter_records(child_id, start_day, end_day), key=lambda x: x[1])
    for d, _day, record in records:
        for s in record.get("sessions") or []:
            finished = s.get("finished_at") or f"{d} 00:00:00"
            for r in s.get("results") or []:
                if r.get("result") not in ("wrong", "timeout"):
                    continue
                key = r.get("word_id") or (r.get("word") or "").lower()
                item = agg.setdefault(key, {
                    "word_id": key,
                    "word": r.get("word", ""),
                    "meaning": r.get("meaning", ""),
                    "wrong_count": 0,
                    "last_result": "",
                    "last_at": "",
                    "mastered": key in mastered,
                })
                item["wrong_count"] += 1
                item["last_result"] = r.get("result")
                item["last_at"] = finished

    items = list(agg.values())
    if not include_mastered:
        items = [i for i in items if not i["mastered"]]
    # 先按最近时间倒序，再按错次稳定排序 => 错得多优先，同错次新近优先
    items.sort(key=lambda x: x["last_at"], reverse=True)
    items.sort(key=lambda x: -x["wrong_count"])
    return items


# --------------------------------------------------------------------------
# 单词本（按遗忘曲线：已掌握 / 学习中 / 待复习）
# --------------------------------------------------------------------------
_WORDBOOK_STATUS = {"all", "mastered", "learning", "due"}


def wordbook(child_id: str, status: str = "all", keyword: str = "") -> dict:
    """单词本全量词状态，供 P1「单词本与掌握度详情」页筛选与分页。"""
    status = (status or "all").strip().lower()
    if status not in _WORDBOOK_STATUS:
        raise ValueError("bad_status")

    mastered_extra = set(store.mastered_words(child_id))
    today = datetime.now().date()
    states = srs.word_states(child_id)
    items = []
    for st in states.values():
        classified = srs._classify(st, today, mastered_extra)
        items.append({
            "word_id": st["word_id"],
            "word": st["word"],
            "meaning": st["meaning"],
            "status": classified,
            "level": st["level"],
            "level_label": srs.LEVEL_LABELS.get(st["level"], ""),
            "attempts": st["attempts"],
            "correct": st["correct"],
            "wrong": st["wrong"],
            "timeout": st["timeout"],
            "last_result": st["last_result"],
            "last_at": st["last_at"],
            "next_review": st["next_review"],
        })

    counts = {"mastered": 0, "learning": 0, "due": 0}
    for item in items:
        counts[item["status"]] += 1
    counts["total"] = len(items)

    kw = (keyword or "").strip().lower()
    if kw:
        items = [i for i in items if kw in i["word"].lower() or kw in i["meaning"]]
    if status != "all":
        items = [i for i in items if i["status"] == status]

    # 待复习按临期优先，其余按最近学习时间倒序
    if status == "due":
        items.sort(key=lambda x: (x["next_review"] or "", x["last_at"]))
    else:
        items.sort(key=lambda x: x["last_at"], reverse=True)

    return {"counts": counts, "items": items}

