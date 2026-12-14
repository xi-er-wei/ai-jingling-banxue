"""一次听写的会话状态机（【第 54 条】）

设计前提：**桌宠不判对错**（用户决策）。正确率由后续小程序"拍照改错"与本次记录比对得出，
所以这里只做四件事：出词 → TTS 播报 → 等孩子说「下一个」 → 推进 / 结算落盘。

因为不判对错，整条链路完全不碰 LLM —— 推进语、鼓励语都用固定短语池，
响应快、零 token 成本。LLM 仍留给闲聊与讲评。

对外接口：
    session = DictationSession(speaker, plan, words)
    session.start()           -> 开场语（含第一个词）
    session.handle(text)      -> (要播的文本, 是否已结束)
    session.finish()          -> 外部强制结算（设备侧退出词打断时用）

控制口令：
    推进  下一个 / 写好了 / 好了 / 下一题 / 继续 / next
    重播  再听一遍 / 再说一遍 / 没听清 / 听不清 / 重复 / 再来一遍
    结算  不玩了 / 不听了 / 不写了 / 结束 / 就到这 / 到此为止
"""
import random
import re
from datetime import datetime

from src.study import store

# 固定短语池：分散在多条里，避免每次都是同一句话显得机械
_NEXT_HINTS = ["好的，下一个。", "嗯，继续。", "来吧，下一个。", "好的，听下一个。"]
_REPLAY_HINTS = ["好，再听一遍。", "好，仔细听。", "嗯，再说一次。"]
_FINISH_HINTS = ["今天就到这里吧，你真棒！", "听写完啦，辛苦你啦！", "好啦，我们下次再练。"]

_RE_REPLAY = re.compile(r"再听一遍|再说一遍|再来一遍|没听清|听不清|重复")
_RE_STOP = re.compile(r"不玩了|不听了|不写了|结束|就到这|到此为止|结束吧")
_RE_NEXT = re.compile(r"下一个|下一题|写好了|好了|继续|next", re.IGNORECASE)


class DictationSession:
    """一场听写。生命周期内由 AudioServer 持有，结算后置 None。"""

    def __init__(self, speaker, plan, words):
        self.speaker = speaker
        self.plan = dict(plan or {})
        self.words = list(words or [])
        self.index = 0      # 当前报的是第几个词（0 基）
        self.served = 0     # 已经报出去的词数（含正在写的这个）
        self.started_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.finished = False

    # ------------------------------------------------------------------
    # 对外
    # ------------------------------------------------------------------
    def start(self):
        """开场语 + 第一个词"""
        if not self.words:
            self.finished = True
            book = f"{self.plan.get('textbook', '默认')} {self.plan.get('grade', '')} "
            return f"我还没拿到{book}年级的单词表，先让老师帮我加几个词吧。"
        self.served = 1
        return f"好，我们开始今天的听写，一共{len(self.words)}个单词。请拿出纸和笔。{self._announce()}"

    def handle(self, text):
        """处理孩子的一句话，返回 (要播的文本, 是否已结束)"""
        if self.finished:
            return "", True

        t = (text or "").strip()

        # 顺序有讲究：先重播、再结算、最后推进。
        # 因为"好了"太泛（"写好了"里也有"好了"），放最后才不会被别的口令抢走。
        if _RE_REPLAY.search(t):
            return f"{random.choice(_REPLAY_HINTS)}{self._announce()}", False

        if _RE_STOP.search(t):
            return self._finish(), True

        if _RE_NEXT.search(t):
            return self._advance()

        # 没听出指令：把当前词再报一次，顺便提醒怎么往下走（孩子说话含糊时很常见）
        return f"我没听清。{self._announce()}写好了就说「下一个」。", False

    def finish(self):
        """外部强制结算（设备本地命中退出词时调用），已结束则不重复落盘"""
        if self.finished:
            return ""
        return self._finish()

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------
    def _cur(self):
        return self.words[self.index]["en"]

    def _announce(self):
        return f"第{self.index + 1}个，{self._cur()}。"

    def _advance(self):
        nxt = self.index + 1
        if nxt >= len(self.words):
            # 词表走完，等同于结算
            return self._finish(), True
        self.index = nxt
        self.served += 1
        return f"{random.choice(_NEXT_HINTS)}{self._announce()}", False

    def _finish(self):
        """结算：落盘本次听写清单 → 推进计划游标 → 返回成绩话术"""
        self.finished = True
        total = len(self.words)
        done = self.served
        # 只记录"实际报出去"的词 —— 没报的词孩子根本没写过，
        # 记进去会让小程序拍照批改把它们误判成"漏写"。
        announced = [w["en"] for w in self.words[:done]]

        record = {
            "date": datetime.now().strftime("%Y-%m-%d"),
            "started_at": self.started_at,
            "finished_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "speaker": self.speaker,
            # 记下本次用的教材/年级，方便小程序拍照改错时对齐
            "textbook": self.plan.get("textbook"),
            "grade": self.plan.get("grade"),
            # words[] 的顺序 = 桌宠播报顺序 = 小程序拍照批改的比对基准（不存对错）
            "words": announced,
            "planned_total": total,
        }

        try:
            path = store.append_record(self.speaker, record)
            print(f"[听写] 记录已落盘: {path}（本次报出 {done}/{total} 词，不判对错）")
        except Exception as e:
            print(f"[听写] 记录落盘失败: {e}")

        try:
            # 只有新词推进计划游标，到期复习词不占新词额度
            new_served = sum(1 for w in self.words[:done] if w.get("source") != "review")
            store.advance_cursor(self.speaker, new_served)
        except Exception as e:
            print(f"[听写] 计划游标推进失败: {e}")

        return f"{random.choice(_FINISH_HINTS)}今天一共听了{done}个单词。"