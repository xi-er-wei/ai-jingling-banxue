# -*- coding: utf-8 -*-
"""判分规则（第 2 步）

一期没有发音评测接口（豆包只提供流式 ASR，不打分），所以先用「文本归一化 + 相似度」
做四档判分，字段与《硬件端需求文档 V1.5》2.5.1 保持一致：

    correct  完全匹配（没用提示）           score 95
    near     用过提示后答对 / 首尾字母对 / 相似度 ≥ 0.6   score 80 / 65
    wrong    不匹配                         score 30
    timeout  没有作答                       score 0

问法按年级分层（云端文档 T25）：
    1–2 年级   英→中，孩子说中文释义，也可以说「第几个」选项
    3–6 年级   中→英，孩子说英文单词
    7–9 年级   中→英 + 拼写，说单词或逐个字母拼出来都算

归一化只做大小写、空格、连字符、标点的处理，不改写词形；
中→英另对少量已知 ASR 音译做整句精确兜底，仅接受当前目标词的别名。
这不代表发音评测；真正的音近/发音打分等二期接评测接口后再叠加，接口字段不变。
"""
import re
from difflib import SequenceMatcher

# 归一化时直接丢弃的字符：空白、连字符、中英文标点
_PUNCT_RE = re.compile(r"[\s\-_'\",，。．、；;：:！!？?（）()\[\]【】“”‘’…·/\\]+")
# a-p-p-l-e / a p p l e / a.p.p.l.e
_SPELLED_RE = re.compile(r"^[a-z](?:[\s\-\.·]+[a-z])+$")
# 「第二个」「第 2 个」「2」「二」
_ORDINAL_RE = re.compile(r"^第?\s*([一二三1-3])\s*个?$")
_CN_NUM = {"一": 1, "二": 2, "三": 3}

# 仅修正常见的 ASR 音译输出，按目标词收窄，禁止子串替换或整句推断。
# 保持原始作答不变，note=translit 可用于区分兜底命中与英文识别命中。
_ASR_TRANSLIT_ALIASES = {
    "hello": frozenset({"哈喽", "哈罗"}),
    "hi": frozenset({"嗨"}),
    "good": frozenset({"古德"}),
    "morning": frozenset({"莫宁"}),
    "apple": frozenset({"阿普尔"}),
    "school": frozenset({"斯古尔"}),
    "happy": frozenset({"哈皮"}),
}

# 判分权重：用过提示后答对只能算 near（对应文档「用了提示」一档）
SCORE_CORRECT = 95
SCORE_NEAR_HINT = 80
SCORE_NEAR_PARTIAL = 65
SCORE_WRONG = 30
SCORE_TIMEOUT = 0


def normalize(text):
    """小写 + 去标点/空格/连字符，保留英文与中文正文。"""
    return _PUNCT_RE.sub("", (text or "").strip().lower())


def normalize_word(text):
    """把单词归一化；逐个字母拼写的形式（a-p-p-l-e）先还原成整词。"""
    raw = (text or "").strip().lower()
    if _SPELLED_RE.match(raw):
        return re.sub(r"[^a-z]", "", raw)
    return normalize(raw)


def grade_style(grade):
    """按年级返回问法：1–2 英→中，其余中→英。"""
    try:
        g = int(grade)
    except (TypeError, ValueError):
        g = 3
    return "en_to_zh" if 1 <= g <= 2 else "zh_to_en"


def spelling_required(grade):
    """7–9 年级要求能拼写（设备上显示字母位）。"""
    try:
        return int(grade) >= 7
    except (TypeError, ValueError):
        return False


def mask_letters(word, hint_level=0):
    """7–9 年级的字母位：提示到 H2 才露首尾字母，之前只给长度。"""
    letters = [c for c in (word or "").lower() if c.isalpha()]
    n = len(letters)
    if n == 0:
        return ""
    if hint_level >= 2 and n >= 3:
        middle = " ".join("_" for _ in range(n - 2))
        return f"{letters[0]} {middle} {letters[-1]}"
    return " ".join("_" for _ in range(n))


def zh_match(answer, meaning):
    """中文释义比对：同一词条里「；」分隔的多个义项，命中任意一个即可。"""
    a = normalize(answer)
    if not a:
        return False
    for part in re.split(r"[；;、，,]", meaning or ""):
        p = normalize(part)
        if not p:
            continue
        if a == p:
            return True
        # 允许孩子多说一点（「苹果呀」）；太短的义项不做包含判断，避免「好」命中「好的」
        if len(p) >= 2 and (p in a or a in p):
            return True
    return False


def _pick_option(answer, options):
    """1–2 年级：孩子可能说「第二个 / 二 / 2」，换成选项文本。"""
    if not options:
        return None
    m = _ORDINAL_RE.match(normalize(answer))
    if not m:
        return None
    token = m.group(1)
    idx = _CN_NUM.get(token)
    if idx is None and token.isdigit():
        idx = int(token)
    if idx is None or not (1 <= idx <= len(options)):
        return None
    return options[idx - 1]


def _letter_edges_ok(a, b):
    """首尾字母一致且长度只差一位 —— 文档里「首尾字母正确」记 near。"""
    if not a or not b or a[0] != b[0] or a[-1] != b[-1]:
        return False
    return abs(len(a) - len(b)) <= 1


def judge(answer_text, word, grade=3, hint_level=0, options=None):
    """判定一次作答。

    Args:
        answer_text: 孩子这句话（ASR 文本）
        word: 词条 {"en": "apple", "zh": "苹果"}
        grade: 年级，决定问法与判分目标
        hint_level: 本题已经用掉的提示档位（0–3）
        options: 1–2 年级下发的三个中文选项

    Returns:
        dict(result, score, note)：result ∈ correct / near / wrong / timeout
    """
    text = (answer_text or "").strip()
    if not text:
        return {"result": "timeout", "score": SCORE_TIMEOUT, "note": "empty"}

    en = (word.get("en") or "").strip()
    zh = (word.get("zh") or "").strip()
    style = grade_style(grade)

    matched = False
    note = ""

    if style == "en_to_zh":
        # 孩子说英文单词也算会（英→中只是问法，不排斥直接说英文）
        if en and normalize_word(text) == normalize_word(en):
            matched, note = True, "en_word"
        else:
            chosen = _pick_option(text, options)
            if chosen is not None:
                matched = zh_match(chosen, zh)
                note = "option"
            else:
                matched = zh_match(text, zh)
                note = "zh_meaning"
    else:
        target = normalize_word(en)
        said = normalize_word(text)
        matched = bool(target) and said == target
        note = "spelled" if _SPELLED_RE.match(text.lower()) else "word"
        if not matched and said in _ASR_TRANSLIT_ALIASES.get(target, ()):
            matched, note = True, "translit"

    if matched:
        if hint_level > 0:
            return {"result": "near", "score": SCORE_NEAR_HINT, "note": "hint_used"}
        return {"result": "correct", "score": SCORE_CORRECT, "note": note}

    # 没命中：英文走「首尾字母 / 相似度」兜底，中文只比相似度
    if style == "en_to_zh":
        ratio = SequenceMatcher(None, normalize(text), normalize(zh)).ratio()
    else:
        said = normalize_word(text)
        target = normalize_word(en)
        ratio = SequenceMatcher(None, said, target).ratio()
        if _letter_edges_ok(said, target):
            return {"result": "near", "score": SCORE_NEAR_PARTIAL, "note": "edge_letters"}
    if ratio >= 0.6:
        return {"result": "near", "score": SCORE_NEAR_PARTIAL, "note": f"ratio={ratio:.2f}"}
    return {"result": "wrong", "score": SCORE_WRONG, "note": f"ratio={ratio:.2f}"}
