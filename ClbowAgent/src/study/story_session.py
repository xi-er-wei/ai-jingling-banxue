# -*- coding: utf-8 -*-
"""故事学习会话：小布讲一段，讲到词就卡壳，孩子当小老师教它，再翻词卡

与 `engine.StudySession` 的关系：
    - 两者都挂在 `session.study_session` 上，对外接口保持兼容（active / words / grade /
      generation / classify / finish），所以 audio_server 里的超时任务、ASR 热词、
      结束逻辑不用分叉；
    - 本类判分**只用来决定小布怎么回应**（"对啦！" 还是 "没关系，我告诉你"），
      不落盘、不进 SRS：真正的学习结果由后面的小老师阶段写。

一幕（beat）的两个节拍：
    line    讲故事 → 讲到目标词时小布卡壳："那个词怎么说来着？" → 等孩子回答
    reveal  回应孩子的答案 + 揭晓词卡（英文 + 中文 + 例句），再留一个跟读窗口

`interactive=False` 时退化成旧节奏：line 播完直接揭晓，不提问、不判分。
"""

import re
import uuid
from datetime import datetime

from src.study import judge as judge_mod

# 故事阶段的口令（比小老师那套宽松：孩子在跟读，说什么都不该被当成答错）
_RE_END = re.compile(
    r"不听了|不学了|不讲了|别讲了|不想听|不想学|不玩了|退出|关闭学习|结束学习|"
    r"结束|就到这|到此为止|stop|quit|exit",
    re.IGNORECASE,
)
_RE_REPLAY = re.compile(r"再讲一遍|再说一遍|再来一遍|没听清|听不清|重复|再讲一次")
_RE_SKIP = re.compile(r"下一个|下一段|跳过|继续吧|next", re.IGNORECASE)
# 孩子说"我不知道/不会"：别当成答错，直接给答案（低龄孩子常说这句）
_RE_GIVEUP = re.compile(r"不知道|不会|忘了|不记得|猜不到|告诉我|直接说|是什么来着")
# 提问之后的语气词/追问：不算作答，继续等孩子说词（否则一句"然后呢"就被判错）
_RE_NOISE = re.compile(
    r"^(?:嗯+|啊+|哦+|呃+|唉+|咦|哈+|嘿+|然后呢|后来呢|接着呢|为什么呢|是什么|什么|"
    r"好的|好呀|行|对|是的|知道了|嗯嗯)[。！？.!?]*$"
)

PHASE_LINE = "line"
PHASE_REVEAL = "reveal"


def _short_zh(zh):
    """台词里只念第一个义项。

    词表里是「书；书籍」这种完整释义，屏幕上该显示全的，
    但 TTS 念出来像在背词典，所以台词只取「书」。
    """
    t = (zh or "").strip()
    for sep in ("；", ";", "，", ","):
        if sep in t:
            return t.split(sep)[0].strip() or t
    return t


def _loose_hit(text, word):
    """故事阶段只求"说对了"。

    孩子在故事里常整句说（"它是 book 啊"），按单词严格比对会误判成错，
    所以先做一次宽松命中：童声说的句子里只要出现目标词/中文释义就算对。
    """
    t = (text or "").lower()
    if not t:
        return False
    en = (word.get("en") or "").strip().lower()
    # 用「前后不是英文字母」代替 \b：中英混说时（"一棵tree"）\b 不成立，
    # 而 street 里的 tree 也不该算命中
    if en and re.search(r"(?<![a-z])" + re.escape(en) + r"(?![a-z])", t):
        return True
    zh = (word.get("zh") or "").strip()
    for part in re.split(r"[；;，,、/\s]+", zh):
        part = part.strip()
        if len(part) >= 2 and part in t:
            return True
    return False


class StorySession:
    """一轮故事学习。播完最后一拍后由 audio_server 切到小老师阶段。"""

    def __init__(self, speaker, plan, script, words, session_id=None, interactive=True):
        self.speaker = speaker
        self.plan = dict(plan or {})
        self.title = (script or {}).get("title") or "小布的一天"
        self.beats = list((script or {}).get("beats") or [])
        # words 保留原始词表（含 source），供 ASR 热词与后续小老师阶段复用
        self.words = list(words or [])
        try:
            self.grade = int(self.plan.get("grade") or 3)
        except (TypeError, ValueError):
            self.grade = 3
        self.session_id = session_id or (
            "st_" + datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:4]
        )

        # 1-2 年级问中文意思，3 年级以上问英文单词（与 judge.grade_style 一致）
        self.ask_zh = self.grade <= 2
        self.interactive = bool(interactive)

        self.index = 0
        self.phase = PHASE_LINE
        self.finished = False
        # 与 StudySession 对齐：每次推进 +1，超时任务靠它判断自己是否过期
        self.generation = 0
        self.hint_level = 0
        self.started_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        # 已揭晓过的词，用于结算话术
        self.revealed_words = []
        # 每一幕孩子的作答（用于结算"你教了它几个词"和线上排查）
        self.answers = []
        # 当前幕的作答结果：correct / near / wrong / timeout
        self.last_result = None
        self.last_answer = ""

    # ------------------------------------------------------------------
    # 状态
    # ------------------------------------------------------------------
    @property
    def active(self):
        return not self.finished and 0 <= self.index < len(self.beats)

    @property
    def total(self):
        return len(self.beats)

    def current(self):
        if not self.active:
            return None
        return self.beats[self.index]

    def current_word(self):
        """当前幕要讲的词；纯叙述幕返回 None。"""
        beat = self.current() or {}
        en = (beat.get("word") or "").strip()
        if not en:
            return None
        return beat

    # ------------------------------------------------------------------
    # 下发内容
    # ------------------------------------------------------------------
    def ui_fields(self):
        """屏幕字段：line 阶段不带 word（不能剧透答案），reveal 阶段才弹词卡。"""
        beat = self.current() or {}
        rev = self.phase == PHASE_REVEAL
        return {
            "scene": "story",
            "title": self.title,
            "line": (beat.get("line") or "").strip(),
            "word": (beat.get("word") or "").strip() if rev else "",
            "meaning": (beat.get("meaning") or "").strip() if rev else "",
            "example": (beat.get("example") or "").strip() if rev else "",
            "index": self.index + 1,
            "total": self.total,
        }

    def speak_text(self):
        """当前这一拍要 TTS 读的文本。"""
        if self.phase == PHASE_LINE:
            return ((self.current() or {}).get("line") or "").strip()
        return self.reveal_text()

    def reveal_text(self):
        """揭晓词卡这一拍的台词：先回应孩子刚才的回答，再给答案，最后接回故事。"""
        beat = self.current() or {}
        en = (beat.get("word") or "").strip()
        zh = _short_zh(beat.get("meaning"))
        ack = (beat.get("ack") or "").strip()
        if not en:
            return ""
        if not self.interactive:
            # 非互动节奏：只念"词 + 释义"，不假装在回应谁
            return f"{en}。{zh}。" if zh else f"{en}。"
        result = self.last_result or "timeout"

        if result == "correct":
            head = f"对啦，就是{zh}！" if self.ask_zh else f"对啦，就是 {en}！{zh}。"
        elif result == "near":
            head = f"差不多，是{zh}。" if self.ask_zh else f"差一点点，是 {en}。{zh}。"
        else:
            # 答错 / 超时 / 放弃：先给答案再带读一遍，语气不责备
            head = f"没关系，我告诉你，是{zh}。" if self.ask_zh else f"没关系，我告诉你，是 {en}，{zh}。"
            head += f"跟我读，{en}。"

        # 答对才接 ack（把词放回故事复现一次）；答错时台词已经够长，别再加
        if ack and result in ("correct", "near"):
            return f"{head}{ack}"
        return head

    def has_reveal(self):
        """当前幕是否还有"揭晓词卡"这一拍。"""
        return bool((self.current() or {}).get("word"))

    # ------------------------------------------------------------------
    # 作答
    # ------------------------------------------------------------------
    def judge_answer(self, text):
        """判定孩子在 line 阶段的回答（不落盘，只决定小布怎么接）。"""
        beat = self.current_word()
        if not beat:
            return None
        # beat 里是 word/meaning，判分接口要 en/zh，转一次别搞混
        word = {"en": (beat.get("word") or "").strip(), "zh": (beat.get("meaning") or "").strip()}
        t = (text or "").strip()
        if not t or _RE_GIVEUP.search(t):
            self.last_result = "timeout"
            self.last_answer = t
            return {"result": "timeout", "score": 0, "note": "giveup" if t else "empty"}
        if _loose_hit(t, word):
            self.last_result = "correct"
            self.last_answer = t
            return {"result": "correct", "score": 95, "note": "loose"}
        j = judge_mod.judge(t, word, self.grade, 0, None)
        self.last_result = j["result"]
        self.last_answer = t
        return j

    # ------------------------------------------------------------------
    # 推进
    # ------------------------------------------------------------------
    def reveal(self, result=None):
        """line → reveal。返回新的屏幕字段；纯叙述幕不进入 reveal。"""
        if not self.active or self.phase == PHASE_REVEAL:
            return None
        if not self.has_reveal():
            return None
        if result is not None:
            self.last_result = result
        self.phase = PHASE_REVEAL
        self.generation += 1
        beat = self.current() or {}
        en = (beat.get("word") or "").strip()
        if en:
            self.revealed_words.append(en)
            self.answers.append({
                "word": en,
                "result": self.last_result or "timeout",
                "answer": self.last_answer,
            })
        return self.ui_fields()

    def next_beat(self):
        """reveal → 下一拍的 line；走到头返回 None。"""
        if self.finished:
            return None
        self.index += 1
        self.phase = PHASE_LINE
        self.generation += 1
        self.last_result = None
        self.last_answer = ""
        if self.index >= len(self.beats):
            self.finished = True
            return None
        return self.ui_fields()

    def replay(self):
        """「再讲一遍」：重播当前这一拍，不改变进度，也不清掉已判结果。"""
        if not self.active:
            return None
        self.generation += 1
        return self.ui_fields()

    def skip(self):
        """「下一个」：直接跳到下一拍（词卡不再揭晓，也不记结果）。"""
        if not self.active:
            return None
        return self.next_beat()

    # ------------------------------------------------------------------
    # 文本分流
    # ------------------------------------------------------------------
    def classify(self, text):
        t = (text or "").strip()
        if not t:
            return "echo"
        if _RE_END.search(t):
            return "end"
        if _RE_REPLAY.search(t) and len(t) <= 16:
            return "replay"
        if _RE_SKIP.search(t) and len(t) <= 16:
            return "skip"
        # 提问之后的语气词/追问不算作答，否则一句"然后呢"就会被判成答错
        if _RE_NOISE.match(t):
            return "echo"
        # line 阶段的话都算孩子在回答；reveal 阶段的话算跟读
        return "answer" if self.phase == PHASE_LINE and self.has_reveal() else "echo"

    # ------------------------------------------------------------------
    # 结算
    # ------------------------------------------------------------------
    def finish(self, reason="completed"):
        """故事阶段收尾。**不落盘**：真正的学习记录由后面的小老师阶段写，
        没考过的词不该进 SRS（见 srs._iter_results 只认 correct/near/wrong/timeout）。"""
        self.finished = True
        return self.summary(reason)

    def summary(self, reason=None):
        learned = len(dict.fromkeys(self.revealed_words))
        taught = sum(1 for a in self.answers if a.get("result") in ("correct", "near"))
        if self.interactive and taught:
            text = f"故事讲完啦，{taught}个词是你教给小布的，真厉害。"
        elif self.interactive:
            text = f"故事讲完啦，我们一起认识了{learned}个新词。"
        else:
            text = f"故事讲完啦，我们认识了{learned}个新词。"
        return {
            "learned": learned,
            "taught": taught,
            "total": self.total,
            "end_reason": reason or "completed",
            "text": text,
        }
