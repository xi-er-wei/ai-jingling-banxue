# -*- coding: utf-8 -*-
"""小老师学习会话状态机（第 2 步）

与 `session.py` 里的纸笔听写（DictationSession）并存，两者不是一回事：
    - 听写：桌宠报词，孩子在纸上写，**不判对错**，正确率交给小程序拍照改错；
    - 小老师（本文件）：孩子口头教桌宠，服务端判分并下发 study.feedback。

协议（《硬件端需求文档 V1.5》2.4 / 2.4.2）：
    上行 study.start  {session_id, mode}
    上行 study.answer {session_id, word_id, answer_text, hint_level, latency_ms}
    上行 study.end    {session_id, reason}
    下行 ui(scene=study|reward) + tts 字幕/音频 + study.feedback
        study.feedback{result, next_action, hint_level, score, tts_text, ui{scene,...}}

状态机：waiting → judging → feedback →（下一词 waiting | 结束）
判定交给 judge.py；本文件只负责「出题 → 收答案 → 记结果 → 结算落盘」。
"""
import random
import re
import time
import uuid
from datetime import datetime

from src.study import judge, store

# 开场示弱 / 鼓励 / 确认话术，全部是固定短语池：零 token、响应快、行为确定
_OPENINGS = [
    "小布今天又忘词了，你当老师教教我好不好？",
    "我又有几个词记不住了，你来教教我吧。",
    "小老师上线啦，今天我们一起来背单词好不好？",
]
_PRAISE = [
    "你真厉害！",
    "你教得比小布清楚多了！",
    "这下我记住啦！",
    "原来是这样，谢谢你！",
]
_WRONG_SOFT = [
    "哦，原来不是这个呀。",
    "嗯……我好像又记错了。",
    "没关系，你再教我一次好不好？",
]
_FINISH_PRAISE = [
    "今天你教了我{n}个词，我记住了{k}个，你真棒！",
    "辛苦小老师啦，今天学会{k}个词，我们明天继续！",
    "我记住了{k}个词，都是你教我的，谢谢小老师！",
]

# 口令：结束 / 重播 / 跳过 / 求助
_RE_END = re.compile(
    r"不想学|不学了|不玩|不听了|不讲了|别讲了|退出|关闭学习|结束学习|结束|就到这|到此为止|quit|stop|exit",
    re.IGNORECASE,
)
_RE_REPLAY = re.compile(r"再听一遍|再说一遍|再来一遍|没听清|听不清|重复|再说一次")
_RE_SKIP = re.compile(r"下一个|下一题|跳过|next", re.IGNORECASE)
_RE_HELP = re.compile(r"不会|不知道|不懂|提示|帮我|教教我|想不起来")


class StudySession:
    """一轮小老师学习。由 AudioServer 持有，结算后置 None。"""

    def __init__(self, speaker, plan, words, pool=None, session_id=None):
        self.speaker = speaker
        self.plan = dict(plan or {})
        self.words = list(words or [])
        self.pool = list(pool or self.words)
        try:
            self.grade = int(self.plan.get("grade") or 3)
        except (TypeError, ValueError):
            self.grade = 3
        self.style = judge.grade_style(self.grade)
        self.session_id = session_id or (
            "s_" + datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:4]
        )
        self.index = 0
        self.hint_level = 0
        # 每发生一次作答/提示/推进就 +1；超时任务靠它判断自己是否已经过期
        self.generation = 0
        self.results = []
        self.attempts = []           # 当前词的作答记录
        self.stars = 0
        self.correct = 0
        self.near = 0
        self.wrong = 0
        self.timeout = 0
        self.started_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.finished = False
        self._saved = False
        self._word_finalized = False
        self._last_answer = ("", 0.0)
        self._options_cache = (None, [])

    # ------------------------------------------------------------------
    # 状态
    # ------------------------------------------------------------------
    @property
    def active(self):
        """还能继续答题（未结束且还有词）。"""
        return not self.finished and 0 <= self.index < len(self.words)

    @property
    def total(self):
        return len(self.words)

    def current_word(self):
        if not self.active:
            return None
        return self.words[self.index]

    def word_id(self):
        w = self.current_word()
        if not w:
            return ""
        return f"{self.plan.get('textbook') or 'textbook'}_{self.grade}_{(w.get('en') or '').lower()}"

    # ------------------------------------------------------------------
    # 出题
    # ------------------------------------------------------------------
    def question(self):
        """当前词的 (界面字段, 播报文本)。"""
        return {"ui": self.ui_fields(), "text": self._question_text()}

    def opening(self):
        """开场语 + 第一题（示弱请孩子当小老师）。"""
        q = self.question()
        return {"ui": q["ui"], "text": random.choice(_OPENINGS) + q["text"]}

    def ui_fields(self):
        w = self.current_word() or {}
        en = (w.get("en") or "").strip()
        fields = {
            "session_id": self.session_id,
            "word_id": self.word_id(),
            "meaning": (w.get("zh") or "").strip(),
            "index": self.index + 1,
            "total": self.total,
            "hint_level": self.hint_level,
        }
        if self.style == "en_to_zh":
            # 英→中：屏上可以出现英文单词
            fields["word"] = en
            fields["options"] = self.options()
        elif judge.spelling_required(self.grade):
            # 中→英 + 拼写：给字母位，H2 前不露字母
            fields["letters"] = judge.mask_letters(en, self.hint_level)
        return fields

    def options(self):
        """1–2 年级的三个中文选项（正确项 + 两个干扰项），同一题保持稳定。"""
        if self.style != "en_to_zh":
            return []
        if self._options_cache[0] == self.index:
            return list(self._options_cache[1])

        w = self.current_word() or {}
        correct = (w.get("zh") or "").strip()
        distractors = []
        for item in self.pool:
            zh = (item.get("zh") or "").strip()
            if zh and zh != correct and zh not in distractors:
                distractors.append(zh)
        random.shuffle(distractors)
        options = [correct] + distractors[:2]
        random.shuffle(options)
        self._options_cache = (self.index, options)
        return list(options)

    def _question_text(self):
        w = self.current_word() or {}
        en = (w.get("en") or "").strip()
        zh = (w.get("zh") or "").strip()
        if self.style == "en_to_zh":
            return f"这个词是 {en}。它是什么意思呀？"
        if judge.spelling_required(self.grade):
            return f"“{zh}”用英语怎么说？还要一个字母一个字母说给我听哦。"
        return f"“{zh}”用英语怎么说？我总记不住。"

    # ------------------------------------------------------------------
    # 作答 / 口令
    # ------------------------------------------------------------------
    @staticmethod
    def _is_target(text, word):
        """「下一个 / stop / next」这类口令本身可能就是词表里的词，先判是否原样作答。"""
        t = judge.normalize_word(text)
        if not t:
            return False
        if t == judge.normalize_word(word.get("en") or ""):
            return True
        return judge.zh_match(text, word.get("zh") or "")

    def classify(self, text):
        """把一句话分成 结束 / 重播 / 跳过 / 求助 / 作答。"""
        t = (text or "").strip()
        if not t:
            return "answer"
        if self._is_target(t, self.current_word() or {}):
            return "answer"
        if _RE_END.search(t):
            return "end"
        if _RE_REPLAY.search(t):
            return "replay"
        if _RE_SKIP.search(t):
            return "skip"
        if _RE_HELP.search(t) and len(t) <= 16:
            return "help"
        return "answer"

    def answer(self, text, latency_ms=None, device_hint=0):
        """收一次作答，返回 feedback；重复上报（设备与云端 ASR 都送同句）返回 None。"""
        if not self.active or self._word_finalized:
            # 已判完的词在推进前不再接第二次作答，挡住延迟到达的重复上报
            return None
        t = (text or "").strip()
        if not t:
            return None
        now = time.time()
        if t == self._last_answer[0] and now - self._last_answer[1] < 2.5:
            return None
        self._last_answer = (t, now)
        self.generation += 1

        w = self.current_word() or {}
        hint = max(self.hint_level, int(device_hint or 0))
        verdict = judge.judge(
            t,
            w,
            grade=self.grade,
            hint_level=hint,
            options=self.options() if self.style == "en_to_zh" else None,
        )
        self.attempts.append({
            "answer": t,
            "result": verdict["result"],
            "score": verdict["score"],
            "hint_level": hint,
            "latency_ms": int(latency_ms) if latency_ms is not None else None,
        })
        self.hint_level = min(3, hint)

        if verdict["result"] in ("correct", "near"):
            self._finalize(verdict["result"], verdict["score"])
            # 答对先 confirm（设备进奖励态），服务端停留几秒后再推下一题
            action = "end" if self.index + 1 >= self.total else "confirm"
            return self._feedback(
                verdict["result"], action,
                self._confirm_text(w, verdict["result"]),
                "reward", {"stars": 1, "taught_ok": self.correct},
                verdict["score"],
            )

        # 答错：先认同再核对，给一级提示；提示用尽就直给并推进
        if hint >= 3:
            self._finalize("wrong", verdict["score"])
            action = "end" if self.index + 1 >= self.total else "next"
            return self._feedback(
                "wrong", action,
                self._give_answer_text(w),
                "study", self.ui_fields(),
                verdict["score"],
            )
        self.hint_level = hint + 1
        return self._feedback(
            "wrong", "hint",
            f"{random.choice(_WRONG_SOFT)}{self._hint_text(self.hint_level)}",
            "study", self.ui_fields(),
            verdict["score"],
        )

    def hint(self):
        """超时或孩子说「不会」：升一级提示；H3 用完后直给答案并推进。"""
        if not self.active or self._word_finalized:
            return None
        self.generation += 1
        w = self.current_word() or {}
        action = "end" if self.index + 1 >= self.total else "next"

        if self.hint_level >= 3:
            # 提示阶梯已经走完：自答 + 请孩子一起记住，然后推进
            self._finalize("timeout", 0)
            return self._feedback(
                "timeout", action,
                self._give_answer_text(w),
                "study", self.ui_fields(),
                0,
            )

        self.hint_level += 1
        return self._feedback(
            "timeout", "hint",
            self._hint_text(self.hint_level),
            "study", self.ui_fields(),
            0,
        )

    def repeat(self):
        """「再听一遍」：不升提示，只重播当前题。"""
        if not self.active or self._word_finalized:
            return None
        self.generation += 1
        return self._feedback(
            "timeout", "hint",
            self._question_text(),
            "study", self.ui_fields(),
            0,
        )

    def skip(self):
        """「下一个」：当前词按 timeout/wrong 记账，推进。"""
        if not self.active:
            return None
        self.generation += 1
        result = "wrong" if self.attempts else "timeout"
        self._finalize(result, 0)
        action = "end" if self.index + 1 >= self.total else "next"
        return self._feedback(
            result, action,
            "好，那我们看下一个。",
            "study", self.ui_fields(),
            0,
        )

    def advance(self):
        """推进到下一个词；返回下一题，词表走完返回 None。"""
        if self.finished:
            return None
        if not self._word_finalized:
            # 没作答就推进（设备侧强制结束等），按 timeout 记账
            self._finalize("wrong" if self.attempts else "timeout", 0)
        self.index += 1
        self.hint_level = 0
        self.attempts = []
        self._word_finalized = False
        self._options_cache = (None, [])
        if self.index >= len(self.words):
            self.finished = True
            return None
        return self.question()

    # ------------------------------------------------------------------
    # 结算
    # ------------------------------------------------------------------
    def finish(self, reason="completed"):
        """结算落盘：本次教了哪些词、每词结果、星星数；并推进计划游标。"""
        if self._saved:
            return self.summary()
        if self.active and not self._word_finalized:
            # 中途结束：答过但没定档的按 wrong；只提示过没作答的按 timeout；
            # 一个字都没说就退出（没提示也没作答）则不记，免得日报里多出一个超时。
            if self.attempts:
                self._finalize("wrong", self.attempts[-1]["score"])
            elif self.hint_level > 0:
                self._finalize("timeout", 0)
        self.finished = True

        results = self.results
        record = {
            "date": datetime.now().strftime("%Y-%m-%d"),
            "started_at": self.started_at,
            "finished_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "speaker": self.speaker,
            "mode": "teacher",
            "session_id": self.session_id,
            "end_reason": reason,
            "textbook": self.plan.get("textbook"),
            "grade": self.plan.get("grade"),
            # words[] 保持既有口径（小程序按它做拍照比对/日报）
            "words": [r["word"] for r in results],
            "planned_total": self.total,
            "results": results,
            "summary": {
                "correct": self.correct,
                "near": self.near,
                "wrong": self.wrong,
                "timeout": self.timeout,
                "stars": self.stars,
                "taught_ok": self.correct,
            },
        }
        try:
            path = store.append_record(self.speaker, record)
            print(f"[学习] 会话已落盘: {path}（答对 {self.correct} / 近对 {self.near} / "
                  f"错 {self.wrong} / 超时 {self.timeout}，星星 {self.stars}）")
        except Exception as e:
            print(f"[学习] 会话落盘失败: {e}")
        try:
            # 只有新词推进计划游标，到期复习词不占新词额度
            new_served = sum(1 for r in results if r.get("source") != "review")
            store.advance_cursor(self.speaker, new_served)
        except Exception as e:
            print(f"[学习] 计划游标推进失败: {e}")
        self._saved = True
        return self.summary(reason)

    def summary(self, reason=None):
        """结算话术 + 奖励态字段（奖励态停留几秒后由服务端切回待机）。"""
        done = self.correct + self.near
        text = random.choice(_FINISH_PRAISE).format(n=self.total, k=done)
        return {
            "text": text,
            "stars": self.stars,
            "taught_ok": self.correct,
            "answered": len(self.results),
            "correct": self.correct,
            "near": self.near,
            "wrong": self.wrong,
            "timeout": self.timeout,
            "end_reason": reason or "completed",
            "ui": {"scene": "reward", "stars": self.stars, "taught_ok": self.correct, "text": text},
        }

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------
    def _finalize(self, result, score):
        if self._word_finalized:
            return
        w = self.current_word() or {}
        last = self.attempts[-1] if self.attempts else {}
        self.results.append({
            "word_id": self.word_id(),
            "word": (w.get("en") or "").strip(),
            "meaning": (w.get("zh") or "").strip(),
            "answer": last.get("answer", ""),
            "result": result,
            "score": int(score or 0),
            "hint_level": self.hint_level,
            "latency_ms": last.get("latency_ms"),
            "attempts": len(self.attempts),
            # review/new：到期复习词不占计划游标
            "source": w.get("source") or "new",
        })
        self._word_finalized = True
        if result == "correct":
            self.correct += 1
        elif result == "near":
            self.near += 1
        elif result == "wrong":
            self.wrong += 1
        else:
            self.timeout += 1
        if result in ("correct", "near"):
            self.stars += 1

    def _feedback(self, result, action, tts_text, scene, fields, score):
        ui = {"scene": scene}
        ui.update({k: v for k, v in (fields or {}).items() if v is not None})
        return {
            "result": result,
            "next_action": action,
            "hint_level": self.hint_level,
            "score": score,
            "tts_text": tts_text,
            "ui": ui,
        }

    def _confirm_text(self, w, result):
        en = (w.get("en") or "").strip()
        praise = random.choice(_PRAISE)
        if result == "correct":
            return f"是 {en} 吗？我记住啦！{praise}"
        return f"嗯，差不多，是 {en}。我记住啦！{praise}"

    def _give_answer_text(self, w):
        en = (w.get("en") or "").strip()
        zh = (w.get("zh") or "").strip()
        if self.style == "en_to_zh":
            return f"没关系，这个呀，是 {zh}。我们一起记住它。"
        return f"没关系，我们一起记住它：{en}，{zh}。"

    def _hint_text(self, level):
        w = self.current_word() or {}
        en = (w.get("en") or "").strip()
        zh = (w.get("zh") or "").strip()
        sentence = (w.get("sentence") or "").strip()
        letters = [c for c in en.lower() if c.isalpha()]

        if level <= 1:
            if self.style == "en_to_zh":
                return f"再听一遍，{en}。它是什么意思呀？"
            if sentence:
                return f"再想想，“{zh}”，句子是这样的：{sentence}"
            return f"再想想，“{zh}”用英语怎么说？"
        if level == 2:
            if self.style == "en_to_zh":
                return f"提示你一下，答案就在屏幕上的三个选项里。"
            if judge.spelling_required(self.grade) and letters:
                return f"提示你一下，它是以 {letters[0]} 开头的，一共 {len(letters)} 个字母。"
            if letters:
                return f"提示你一下，它是以 {letters[0]} 开头的，一共 {len(letters)} 个字母。"
            return f"提示你一下，它和“{zh}”有关。"
        # H3：慢速读一遍（3–6 请孩子跟读；7–9 逐字母拼）
        if judge.spelling_required(self.grade):
            spelled = "，".join(letters)
            return f"我慢一点读：{spelled}。你跟着念一遍。"
        return f"我慢一点读一遍，你跟着说：{en}。"
