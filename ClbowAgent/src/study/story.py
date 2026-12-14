# -*- coding: utf-8 -*-
"""故事剧本：把今天要学的新词编进一个连贯的小故事（学新词的主线）

与 `engine.py`（小老师判分）的分工：
    - 故事（本文件 + story_session.py）：**学新词**。小布讲到词就"卡壳"求助，
      孩子当小老师把词教给它，小布再揭晓词卡、把词接回故事复现一次。
      这里的判定只决定小布怎么回应，**不落盘、不进 SRS**；
    - 小老师（engine.py）：**考**。故事讲完立刻考这几个词，到期复习词也走这里。

剧本一次生成、整篇缓存：讲解过程中不再请求 LLM，避免讲到一半卡住。
LLM 不可用 / 超时 / 返回不合规时用 `_fallback_script()` 兜底，保证一定能开课。

每一幕两个台词：`line`（叙述 + 卡壳提问，不含答案）、`ack`（孩子答完后把词接回故事）。
"""
import json
import re

def get_llm():
    # 情境剧本不依赖模型；仅明确启用现场生成时才加载。
    from src.core.llm import get_llm as load_llm
    return load_llm()

# 一幕的台词上限：TTS 一句读太久孩子会走神，控制在一口气能读完
_MAX_LINE_CHARS = 60
_MAX_BEATS = 14

_STORY_SYSTEM = """你是一位给小学生写英语单词故事的中文作者，故事由桌宠小布朗读。
你只输出 JSON，不要解释、不要代码块标记。"""

_STORY_USER = """请把下面这些英语单词编进一个连贯的小故事。孩子不是听一遍就过，而是要在故事里当小老师，把词教给主角小布。

年级：{grade} 年级
目标单词：{word_list}

每一幕的结构是「叙述 + 卡壳求助」，然后孩子回答，小布接回故事：
1. 主角固定是桌宠「小布」，故事要有开头、发展、结尾，情节简单温暖。
2. 每个目标单词单独占一幕。这一幕的 line 先讲一小段情节，讲到那个东西时小布突然想不起来，
   用孩子听得懂的中文描述来提问，**line 里不要出现答案**：
   - {grade} 年级，{ask_style}
3. ack 是孩子答出来之后小布接回故事的台词，必须把这个英文原词自然放进句子里，
   让孩子看到"自己教的词真的用上了"。例：哦对，是 book！小布翻开 book，里面掉出一张地图。
4. 第一幕和最后一幕是纯叙述（word、ack 都留空），用来起头和收尾。
5. line 和 ack 各 15-40 个字，像聊天不像念课文：多用"咦、哎呀、哦、嗯、你看"这类语气词，
   可以用省略号表示停顿。不要出现引号、括号和特殊符号。
6. example 用该单词造一个 4-8 个词的简单句子，符合 {grade} 年级水平。
7. meaning 用词表给的中文释义，不要自己改。

只输出如下 JSON：
{{"title": "故事名（6 字以内）", "beats": [
  {{"line": "纯叙述台词", "word": "", "meaning": "", "example": "", "ack": ""}},
  {{"line": "叙述加卡壳求助", "word": "book", "meaning": "书", "example": "This is my book.", "ack": "答完接回故事的台词"}}
]}}"""

# 提问方式按年级分层（与 judge.py 的问法一致：低年级英→中，高年级中→英）
_ASK_STYLE_PRIMARY = (
    "line 里要出现这个英文原词，然后问它是什么意思，"
    "例如：小布看见一只 bird，bird 是什么意思呀，你还记得吗"
)
_ASK_STYLE_JUNIOR = (
    "line 里**不要出现**这个英文原词，只用中文描述那个东西，让小布问孩子英文怎么说，"
    "例如：小布翻开那本厚厚的、一页一页能读的东西……咦，那个词怎么说来着"
)


def _ask_style(grade):
    """1-2 年级问中文意思，3 年级以上问英文单词。"""
    try:
        return _ASK_STYLE_PRIMARY if int(grade) <= 2 else _ASK_STYLE_JUNIOR
    except (TypeError, ValueError):
        return _ASK_STYLE_JUNIOR


def _word_list_text(words):
    rows = []
    for w in words:
        en = (w.get("en") or "").strip()
        zh = (w.get("zh") or "").strip()
        if en:
            rows.append(f"{en}（{zh}）")
    return "、".join(rows)


def _strip_code_fence(text):
    """模型偶尔会套一层 ```json，剥掉再解析。"""
    t = (text or "").strip()
    if t.startswith("```"):
        t = re.sub(r"^```[a-zA-Z]*\s*", "", t)
        t = re.sub(r"\s*```$", "", t)
    return t.strip()


def _loads(text):
    """从模型输出里取出第一个 JSON 对象；失败返回 None。"""
    t = _strip_code_fence(text)
    try:
        return json.loads(t)
    except Exception:
        pass
    start = t.find("{")
    end = t.rfind("}")
    if start >= 0 and end > start:
        try:
            return json.loads(t[start:end + 1])
        except Exception:
            return None
    return None


def _short_zh(zh):
    """台词里只念第一个义项：「书；书籍」读成「书」，不然像在背词典。"""
    t = (zh or "").strip()
    for sep in ("；", ";", "，", ","):
        if sep in t:
            return t.split(sep)[0].strip() or t
    return t


def _default_ack(en, zh, grade=3):
    """兜底 ack：孩子答完后必须把这个词放回故事里再出现一次（复现比解释重要）。"""
    zh = _short_zh(zh)
    try:
        primary = int(grade) <= 2
    except (TypeError, ValueError):
        primary = False
    if primary:
        return f"对啦，就是{zh}！小布指着 {en} 笑了。"
    return f"哦对，是 {en}！小布把 {en} 悄悄记在了小本子上。"


def _clean_line(line):
    """去掉 TTS 读起来别扭的符号与多余空白。"""
    t = (line or "").strip()
    t = re.sub(r"[\"'“”‘’（）()【】\[\]]", "", t)
    t = re.sub(r"\s+", " ", t)
    return t[:_MAX_LINE_CHARS]


def normalize(script, words, grade=3):
    """把模型输出整理成可直接播的剧本。

    - 丢弃 word 不在目标词表里的标注（模型偶尔会自己加词）
    - 目标词没被覆盖时补一幕，保证"今天学的每个词都讲到"
    - 幕数超限时截断，但保留收尾幕
    """
    by_en = {}
    for w in words:
        en = (w.get("en") or "").strip()
        if en:
            by_en[en.lower()] = w

    title = (script.get("title") or "").strip() if isinstance(script, dict) else ""
    raw_beats = script.get("beats") if isinstance(script, dict) else None
    if not isinstance(raw_beats, list):
        raw_beats = []

    beats = []
    covered = set()
    for raw in raw_beats:
        if not isinstance(raw, dict):
            continue
        line = _clean_line(raw.get("line"))
        if not line:
            continue
        en = (raw.get("word") or "").strip()
        word = by_en.get(en.lower()) if en else None
        if word is None:
            # 纯叙述幕：没有词，自然也没有 ack
            beats.append({"line": line, "word": "", "meaning": "", "example": "", "ack": ""})
            continue
        word_en = (word.get("en") or "").strip()
        word_zh = (word.get("zh") or "").strip()
        beats.append({
            "line": line,
            "word": word_en,
            "meaning": word_zh,
            "example": (word.get("sentence") or raw.get("example") or "").strip(),
            # 模型没给 ack 也要有一条：揭晓后必须把词放回故事里复现一次
            "ack": _clean_line(raw.get("ack")) or _default_ack(word_en, word_zh, grade),
        })
        covered.add(word_en.lower())

    # 模型漏讲的词：各补一幕，宁可故事平一点，也不能少教词
    for key, w in by_en.items():
        if key in covered:
            continue
        en = (w.get("en") or "").strip()
        zh = (w.get("zh") or "").strip()
        beats.append({
            "line": f"小布停下脚步，挠挠头，这个词它又想不起来了：{_short_zh(zh)}的英文，你还记得吗？",
            "word": en,
            "meaning": zh,
            "example": (w.get("sentence") or "").strip(),
            "ack": _default_ack(en, zh, grade),
        })
        covered.add(key)

    if not beats:
        return {}

    # 幕数上限：留最后一幕收尾，中间按顺序截断
    if len(beats) > _MAX_BEATS:
        keep = beats[:_MAX_BEATS - 1] + [beats[-1]]
        # 截断后可能把某个词的唯一一幕切掉，补回来
        kept = {b["word"].lower() for b in keep if b["word"]}
        for key, w in by_en.items():
            if key in kept:
                continue
            en = (w.get("en") or "").strip()
            keep.insert(-1, {
                "line": f"小布又想起一个词，挠挠头问：这个的英文怎么说来着？",
                "word": en,
                "meaning": (w.get("zh") or "").strip(),
                "example": (w.get("sentence") or "").strip(),
                "ack": _default_ack(en, (w.get("zh") or "").strip(), grade),
            })
        beats = keep

    return {"title": title or "小布的一天", "beats": beats}


def _fallback_script(words, grade=3):
    """没有 LLM 也要能开课：用固定的三段式骨架把词串起来。

    语气刻意写得像"临时讲的"，比硬编一个假故事更诚实，也不会和生成的故事混淆。
    即使是兜底，也保留"小布卡壳 → 孩子教 → 小布复述"的互动结构。
    """
    try:
        primary = int(grade) <= 2
    except (TypeError, ValueError):
        primary = False

    beats = [{"line": "今天小布要去森林找朋友。你陪我一起去吧，路上我可能会忘词，要请你这个小老师帮忙哦。",
              "word": "", "meaning": "", "example": "", "ack": ""}]
    for w in words:
        en = (w.get("en") or "").strip()
        zh = (w.get("zh") or "").strip()
        if not en:
            continue
        if primary:
            line = f"小布指着一样东西，歪着头问你：{en}，这个词是什么意思呀？"
        else:
            situations = {
                "hello": "小布推开门，朝树上的小鸟挥挥手：Hello！小鸟也跟它打招呼。",
                "hi": "小松鼠从树后探出头：Hi！小布笑着也挥挥手。",
                "good": "小布把捡到的果子送给小鸟，小鸟竖起大拇指：Good，真棒！",
                "morning": "太阳刚升起来，小布伸了个懒腰：Morning，早上好！",
                "good morning": "太阳刚升起来，小布对小鸟说：Good morning，早上好！",
                "afternoon": "吃完午饭，小布又出发了。Afternoon，下午的森林真热闹。",
                "evening": "天慢慢暗下来，小布看见了第一颗星星。Evening，晚上到了。",
                "apple": "小布肚子咕噜一声，一颗红红的 apple 从树上掉下来，原来是苹果！",
                "tree": "风一吹，大大的 tree 沙沙响，小布跑到树底下乘凉。",
                "book": "小布打开自己的 book，书里面画着一张找朋友的地图。",
                "school": "路过 school 的时候，学校里的小朋友正在唱歌，小布也跟着哼起来。",
                "happy": "终于找到朋友了，小布开心得转了个圈：Happy，我好开心！",
                "name": "小鸟问小布：你的 name 是什么？小布挺起胸：我叫小布！",
            }
            setup = situations.get(en.lower(), f"走到森林的小屋前，小布翻开地图，发现一张写着 {en} 的小卡片，上面画的是{_short_zh(zh)}。")
            line = f"{setup}哎呀，我一转头又忘啦，{_short_zh(zh)}用英语怎么说来着？小老师，你提醒我一下？"
        beats.append({
            "line": line,
            "word": en,
            "meaning": zh,
            "example": (w.get("sentence") or "").strip(),
            "ack": _default_ack(en, zh, grade),
        })
    beats.append({"line": "朋友找到了，故事也走到这里啦。刚才多亏你提醒我！接下来小布会故意忘几个词，看看你还能不能教会我。",
                  "word": "", "meaning": "", "example": "", "ack": ""})
    return {"title": "今天的新词", "beats": beats}


def build_script(plan, words, grade=3, use_llm=True):
    """生成一篇剧本。任何失败都退回模板，不抛异常（开课流程不能因为 LLM 挂掉而中断）。"""
    words = [w for w in (words or []) if (w.get("en") or "").strip()]
    if not words:
        return {}

    if not use_llm:
        return _fallback_script(words, grade)

    prompt = _STORY_USER.format(
        grade=grade,
        word_list=_word_list_text(words),
        ask_style=_ask_style(grade),
    )
    try:
        result = get_llm().invoke([
            {"role": "system", "content": _STORY_SYSTEM},
            {"role": "user", "content": prompt},
        ])
        content = getattr(result, "content", "") or ""
        script = _loads(content)
        if not isinstance(script, dict):
            print("[故事] 剧本 JSON 解析失败，改用模板兜底")
            return _fallback_script(words, grade)
        normalized = normalize(script, words, grade)
        if not normalized.get("beats"):
            print("[故事] 剧本幕数为空，改用模板兜底")
            return _fallback_script(words, grade)
        print(f"[故事] 剧本生成完成：{normalized.get('title')} 共 {len(normalized['beats'])} 幕")
        return normalized
    except Exception as e:
        print(f"[故事] 剧本生成失败（{e}），改用模板兜底")
        return _fallback_script(words, grade)
