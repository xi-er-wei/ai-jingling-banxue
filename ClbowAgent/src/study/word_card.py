# -*- coding: utf-8 -*-
"""单词卡数据与解析。

用途：从 AI 的逐词听写播报句子里解析出"第 N 个单词是 xxx"，查表得到
中文与例句，供服务端下发 {"type":"ui","scene":"word",...} 到设备屏幕。

屏幕卡片字段（240×320，20px 字体）只有四项：表情 + 单词 + 中文 + 例句，
所以这里不再维护音标/词根，例句控制在 34 个字符以内，保证 2 行内放得下。
查不到的单词也出卡片：只填 word（其余留空，固件自动隐藏空行）。
"""

import re

# 中文数字 -> 整数（听写播报常用"第一个单词"）
_CN_NUM = {
    "一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
}

# 演示/常用词卡（中文、例句）
WORD_CARDS = {
    "apple": {"trans": "苹果", "sentence": "I eat an apple every day."},
    "banana": {"trans": "香蕉", "sentence": "The banana is yellow."},
    "orange": {"trans": "橙子", "sentence": "Would you like an orange?"},
    "guitar": {"trans": "吉他", "sentence": "He plays the guitar well."},
    "piano": {"trans": "钢琴", "sentence": "She plays the piano."},
    "drum": {"trans": "鼓", "sentence": "He can play the drums."},
    "violin": {"trans": "小提琴", "sentence": "I learn the violin."},
    "teacher": {"trans": "老师", "sentence": "My teacher is very kind."},
    "worker": {"trans": "工人", "sentence": "The worker is very busy."},
    "singer": {"trans": "歌手", "sentence": "She is a famous singer."},
    "player": {"trans": "运动员", "sentence": "He is a basketball player."},
    "unhappy": {"trans": "不高兴的", "sentence": "She looks unhappy today."},
    "impossible": {"trans": "不可能的", "sentence": "It is impossible to finish."},
    "replay": {"trans": "重播", "sentence": "Let's replay the video."},
    "bicycle": {"trans": "自行车", "sentence": "I ride my bicycle to school."},
    "telephone": {"trans": "电话", "sentence": "Answer the telephone, please."},
    "homework": {"trans": "家庭作业", "sentence": "I do my homework after school."},
    "weekend": {"trans": "周末", "sentence": "What do you do on the weekend?"},
    "birthday": {"trans": "生日", "sentence": "Happy birthday to you!"},
    "sunny": {"trans": "晴朗的", "sentence": "It is a sunny day today."},
    "rainy": {"trans": "下雨的", "sentence": "It is rainy outside."},
    "healthy": {"trans": "健康的", "sentence": "Fruit keeps us healthy."},
    "delicious": {"trans": "美味的", "sentence": "The cake is delicious."},
    "favorite": {"trans": "最喜爱的", "sentence": "Blue is my favorite color."},
    "interesting": {"trans": "有趣的", "sentence": "The book is interesting."},
    "difficult": {"trans": "困难的", "sentence": "Math is difficult for me."},
    "important": {"trans": "重要的", "sentence": "It is important to be on time."},
    "different": {"trans": "不同的", "sentence": "We have different hobbies."},
    "friendly": {"trans": "友好的", "sentence": "Our teacher is friendly."},
    "library": {"trans": "图书馆", "sentence": "I read books in the library."},
    "hospital": {"trans": "医院", "sentence": "My mother works in a hospital."},
    "restaurant": {"trans": "餐馆", "sentence": "We had dinner at a restaurant."},
    "supermarket": {"trans": "超市", "sentence": "I buy milk at the supermarket."},
    "music": {"trans": "音乐", "sentence": "I like pop music very much."},
    "english": {"trans": "英语", "sentence": "We learn English at school."},
    "student": {"trans": "学生", "sentence": "I am a student here."},
}

# "第一个单词是 apple" / "第 3 个单词：apple" / "第 1 个是：apple"（prompts.py 的实际播报格式）
_WORD_PATTERN = re.compile(
    r"第\s*([一二三四五六七八九十\d]+)\s*个\s*(?:单\s*词|词)?\s*(?:是|为)?\s*[:：,，、]?\s*[\"'“”‘’]?"
    r"([A-Za-z][A-Za-z\-']{1,24})",
)
# "一共 5 个单词" / "一共听写五个单词" / "共要 10 个单词"
_TOTAL_PATTERN = re.compile(
    r"(?:一共|总共|共计|共)\s*(?:有|要|听写|是|这)?\s*([一二三四五六七八九十\d]+)\s*个?\s*(?:单词|词)"
)


def _to_int(token):
    if token.isdigit():
        return int(token)
    if token in _CN_NUM:
        return _CN_NUM[token]
    if len(token) == 2 and token[0] == "十":  # 十一 ~ 十九
        return 10 + _CN_NUM.get(token[1], 0)
    return None


# "apple，意思是苹果" / "单词 apple 的中文是苹果" / "apple 表示苹果"
# 背单词讲解时 AI 按提示词会先说单词再说含义，用这条把中文也带到卡片上
_MEANING_PATTERN = re.compile(
    r"[\"'“”‘’]?([A-Za-z][A-Za-z\-']{1,24})[\"'“”‘’]?"
    r"[\s:：,，]*"
    r"(?:这个单词|这个词|单词)?"
    r"[\s:：,，]*"
    r"(?:的中文意思是|的中文是|的意思是|意思是|中文意思是|中文是|表示|意为|释义是)"
    r"[\s:：,，]*"
    r"([\u4e00-\u9fa5][\u4e00-\u9fa5、，。\s]{0,14})"
)
# 连字符拼写："A-P-P-L-E" / "p-e-s-t"
_SPELLED_PATTERN = re.compile(r"^([A-Za-z])(?:-([A-Za-z])){2,}$")


def _normalize_word(word):
    """把 "A-P-P-L-E" 还原成 "apple"；普通单词原样返回。"""
    token = (word or "").strip()
    if _SPELLED_PATTERN.match(token):
        return token.replace("-", "").lower()
    return token


def lookup(word):
    """查词卡；查不到时返回仅含 word 的卡片。"""
    key = (word or "").strip().lower()
    if not key:
        return None
    card = {
        "word": word.strip(),
        "trans": "",
        "sentence": "",
    }
    card.update(WORD_CARDS.get(key, {}))
    return card


# "apple 是什么意思 / 怎么拼 / 怎么读"
_QUERY_HINTS = ("什么意思", "意思", "怎么拼", "拼写", "怎么读", "读音", "翻译", "造句")
_QUERY_WORD = re.compile(r"([A-Za-z][A-Za-z\-']{2,24})")


def parse_word_query(text):
    """孩子问某个单词的释义/拼写/读音时，返回该词的词卡；否则 None。"""
    if not text or not any(h in text for h in _QUERY_HINTS):
        return None
    m = _QUERY_WORD.search(text)
    return lookup(m.group(1)) if m else None


def parse_sentence(text):
    """从一句话里解析单词卡与总数。

    Returns:
        (card, total)：card 为 None 表示这句不是在报单词；total 为 None 表示没提到总数。
    """
    if not text:
        return None, None

    total = None
    m_total = _TOTAL_PATTERN.search(text)
    if m_total:
        total = _to_int(m_total.group(1))
        if total is not None and not (0 < total <= 50):
            total = None

    m = _WORD_PATTERN.search(text)
    if not m:
        return None, total

    index = _to_int(m.group(1))
    card = lookup(_normalize_word(m.group(2)))
    if card is None:
        return None, total
    if index is not None and 0 < index <= 50:
        card["index"] = index
    return card, total


def parse_teaching(text):
    """从"apple，意思是苹果"这类背单词讲解句解析单词卡；否则 None。

    讲解场景没有"第 N 个单词"的格式，靠含义关键词识别；中文直接取句子里
    说出来的释义，这样词表里没有的生词也能显示中文。
    """
    if not text:
        return None
    m = _MEANING_PATTERN.search(text)
    if not m:
        return None
    word = _normalize_word(m.group(1))
    meaning = m.group(2).strip().strip("，。、, 　")
    if not meaning:
        return None
    card = lookup(word)
    if card is None:
        return None
    card["trans"] = meaning
    return card
