"""听写数据层（【第 54 条】）—— 每日计划 / 教材词表 / 听写记录

目录约定（根目录 = ClbowAgent4.0/data/study/）：
  plan/{speaker}.json                          每日学习计划：教材 / 年级 / 每日词数 / 顺序 / 进度游标
  wordlists/{textbook}/{grade}.json            教材词表（按单元分组，词条含 en / zh）
  wordlists/{textbook}/custom_{speaker}.json   自学单词（本轮只留读取逻辑，不做写入）
  records/{speaker}/{YYYY-MM-DD}.json          每次听写的单词清单（只记词和顺序，不判对错）

对外接口（HTTP 接口层见 src/api/app.py，【P0-1】已开）：
  load_plan(speaker) / save_plan(speaker, plan)   —— 读/改每日学习计划
  load_wordlist(textbook, grade)                  —— 切教材版本 = 换 textbook 目录
  append_record(speaker, record)                  —— 读听写清单，供拍照改错比对
  load_record(speaker, date)                      —— 读某人某天的听写记录
  list_record_dates(speaker)                      —— 列出某人已有记录的日期（倒序）

存储后端（T2）：
  - 由环境变量 STORAGE_BACKEND 控制：json（默认，走本文件原子写）/ mysql（华为云 RDS for MySQL）。
  - mysql 模式把「每日计划」落 word_plan、「听写记录」落 dictation_record；教材词表仍读静态文件。
  - mysql 连接失败或任一操作异常时自动降级回 JSON 并打日志，保证演示现场不被数据库拖垮。
  - 8 个公开函数的签名与返回值结构在两种后端下完全一致，调用方零改动。

所有写操作都走"临时文件 + os.replace"的原子写，避免小程序读到半截 JSON。
"""
import json
import os
import random
import threading
from datetime import datetime
from pathlib import Path

from src.core.config import BASE_DIR, get_settings

# 数据根目录：ClbowAgent4.0/data/study/
STUDY_DIR = Path(BASE_DIR) / "data" / "study"

# 默认每日计划：人教版三年级，每天 5 个词，按词表顺序出词
DEFAULT_PLAN = {
    "textbook": "renjiao",   # 教材版本：决定读 wordlists/ 下哪个目录
    "grade": 3,              # 年级
    "daily_words": 5,        # 每天听写几个词
    "order": "sequence",     # sequence=按词表顺序（默认）；random=随机抽
    "unit": None,            # None=跨单元连续出词；填单元号则只出该单元
    "cursor": 0,             # 进度游标：已经听过多少个词，下次从这里接着出
}

_PLAN_KEYS = tuple(DEFAULT_PLAN.keys())


# --------------------------------------------------------------------------
# 存储后端选择与 MySQL 连接（T2）
# --------------------------------------------------------------------------
_mysql_lock = threading.Lock()
_mysql_conn = None

# 建表语句（随首次连接幂等执行，不引入迁移框架）
_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS word_plan (
        id INT AUTO_INCREMENT PRIMARY KEY,
        speaker VARCHAR(128) NOT NULL,
        plan_json JSON NOT NULL,
        updated_at DATETIME NOT NULL,
        UNIQUE KEY uk_word_plan_speaker (speaker)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS word_pool_cursor (
        id INT AUTO_INCREMENT PRIMARY KEY,
        speaker VARCHAR(128) NOT NULL,
        textbook VARCHAR(64) NOT NULL,
        grade INT NOT NULL,
        cursor INT NOT NULL,
        updated_at DATETIME NOT NULL,
        UNIQUE KEY uk_cursor_speaker (speaker)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS dictation_record (
        id INT AUTO_INCREMENT PRIMARY KEY,
        speaker VARCHAR(128) NOT NULL,
        record_date DATE NOT NULL,
        record_json JSON NOT NULL,
        created_at DATETIME NOT NULL,
        UNIQUE KEY uk_record_speaker_date (speaker, record_date)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
)


def _storage_backend():
    """当前存储后端：'json' 或 'mysql'；读取异常时安全回落到 json。"""
    try:
        return (get_settings().storage_backend or "json").strip().lower()
    except Exception:
        return "json"


def _mysql_enabled():
    return _storage_backend() == "mysql"


def _get_mysql():
    """返回可用的 MySQL 连接；连接/建表失败返回 None（调用方降级到 JSON）。"""
    global _mysql_conn
    if _mysql_conn is not None:
        try:
            _mysql_conn.ping(reconnect=True)
            return _mysql_conn
        except Exception:
            try:
                _mysql_conn.close()
            except Exception:
                pass
            _mysql_conn = None
    with _mysql_lock:
        if _mysql_conn is not None:
            return _mysql_conn
        try:
            import pymysql

            s = get_settings()
            conn = pymysql.connect(
                host=s.device_db_host,
                port=int(s.device_db_port),
                user=s.device_db_user,
                password=s.device_db_password,
                database=s.device_db_name or None,
                charset="utf8mb4",
                autocommit=True,
                connect_timeout=5,
            )
            with conn.cursor() as cur:
                for stmt in _SCHEMA:
                    cur.execute(stmt)
            _mysql_conn = conn
            return conn
        except Exception as e:
            print(f"[听写][store] MySQL 不可用，降级 JSON: {e}")
            return None


def _load_json_col(value):
    """把 MySQL JSON 列取回的值统一还原为 Python 对象（兼容 str/bytes/dict）。"""
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8")
    return json.loads(value)


# --------------------------------------------------------------------------
# 底层读写（JSON 后端）
# --------------------------------------------------------------------------
def _read_json(path, default):
    """读 JSON；文件不存在或损坏时返回 default（不让听写流程因坏文件崩掉）"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except Exception as e:
        print(f"[听写][store] 读取失败 {path}: {e}")
        return default


def _write_json(path, obj):
    """原子写：先写 .tmp 再 os.replace，避免并发读到半截文件"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _plan_path(speaker):
    return STUDY_DIR / "plan" / f"{speaker}.json"


def _wordlist_path(textbook, grade):
    return STUDY_DIR / "wordlists" / str(textbook) / f"{grade}.json"


def _record_path(speaker, date):
    return STUDY_DIR / "records" / speaker / f"{date}.json"


# --------------------------------------------------------------------------
# 每日计划
# --------------------------------------------------------------------------
def load_plan(speaker):
    """读某人的每日计划；没存过就用 DEFAULT_PLAN（人教版三年级 / 每天 5 词）"""
    plan = dict(DEFAULT_PLAN)
    saved = None
    if _mysql_enabled():
        conn = _get_mysql()
        if conn is not None:
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT plan_json FROM word_plan WHERE speaker=%s", (speaker,))
                    row = cur.fetchone()
                saved = _load_json_col(row[0]) if row else None
            except Exception as e:
                print(f"[听写][store] MySQL load_plan 失败，降级 JSON: {e}")
                saved = _read_json(_plan_path(speaker), None)
        else:
            saved = _read_json(_plan_path(speaker), None)
    else:
        saved = _read_json(_plan_path(speaker), None)
    if isinstance(saved, dict):
        plan.update({k: v for k, v in saved.items() if k in _PLAN_KEYS})
    return plan


def save_plan(speaker, plan):
    """写回每日计划（只认白名单字段，防止小程序塞进脏字段）"""
    merged = dict(DEFAULT_PLAN)
    merged.update({k: v for k, v in (plan or {}).items() if k in _PLAN_KEYS})
    if _mysql_enabled():
        conn = _get_mysql()
        if conn is not None:
            try:
                payload = json.dumps(merged, ensure_ascii=False)
                now = datetime.now()
                with conn.cursor() as cur:
                    cur.execute(
                        "INSERT INTO word_plan(speaker, plan_json, updated_at) VALUES(%s, %s, %s) "
                        "ON DUPLICATE KEY UPDATE plan_json=VALUES(plan_json), updated_at=VALUES(updated_at)",
                        (speaker, payload, now),
                    )
                    cur.execute(
                        "INSERT INTO word_pool_cursor(speaker, textbook, grade, cursor, updated_at) "
                        "VALUES(%s, %s, %s, %s, %s) "
                        "ON DUPLICATE KEY UPDATE textbook=VALUES(textbook), grade=VALUES(grade), "
                        "cursor=VALUES(cursor), updated_at=VALUES(updated_at)",
                        (speaker, str(merged.get("textbook")), int(merged.get("grade") or 0),
                         int(merged.get("cursor") or 0), now),
                    )
                return merged
            except Exception as e:
                print(f"[听写][store] MySQL save_plan 失败，降级 JSON: {e}")
    _write_json(_plan_path(speaker), merged)
    return merged


# --------------------------------------------------------------------------
# 教材词表
# --------------------------------------------------------------------------
def load_wordlist(textbook, grade):
    """按教材 + 年级取词表，返回单元列表 [{unit, name, words:[{en, zh}]}]；取不到返回 []"""
    data = _read_json(_wordlist_path(textbook, grade), None)
    if not isinstance(data, dict):
        return []
    units = data.get("units")
    return units if isinstance(units, list) else []


def _collect_pool(textbook, grade, unit=None):
    """把词表摊平成词条列表 [{en, zh, unit, sentence}]（跨单元或限定单元）。"""
    pool = []
    for u in load_wordlist(textbook, grade):
        if unit is not None and u.get("unit") != unit:
            continue
        for w in u.get("words", []):
            en = (w.get("en") or "").strip()
            if not en:
                continue
            pool.append({
                "en": en,
                "zh": (w.get("zh") or "").strip(),
                "unit": u.get("unit"),
                "sentence": (w.get("sentence") or "").strip(),
            })
    return pool


def _pick(pool, n, order, cursor):
    """从给定词池里取 n 个词（sequence 按游标环形取，random 随机抽）。"""
    if not pool or n <= 0:
        return []
    n = min(n, len(pool))
    if order == "random":
        return list(random.sample(pool, n))
    try:
        start = int(cursor) % len(pool)
    except (TypeError, ValueError):
        start = 0
    return [pool[(start + i) % len(pool)] for i in range(n)]


def pick_words(textbook, grade, daily_words=5, order="sequence", unit=None, cursor=0):
    """按计划挑出今天要听写的词。

    返回 [{en, zh, unit, sentence}]。sequence 时从 cursor 处连续取，取完自动回到开头（环形），
    这样每天听写的词不重复，也不会因为词表短而取空。
    """
    pool = _collect_pool(textbook, grade, unit)

    if not pool:
        return []

    try:
        n = max(1, int(daily_words))
    except (TypeError, ValueError):
        n = DEFAULT_PLAN["daily_words"]
    return _pick(pool, n, order, cursor)


def build_daily_words(speaker):
    """按某人的计划取今天的词：返回 (plan, words)。

    遗忘曲线调度：先排到期复习词（逾期越久越靠前），再用新词补足每日词量；
    每个词带 source（review / new），游标只按新词推进。
    """
    plan = load_plan(speaker)
    from src.study import srs  # 延迟导入：srs 依赖 store，避免循环

    today = datetime.now().strftime("%Y-%m-%d")
    try:
        n = max(1, int(plan["daily_words"]))
    except (TypeError, ValueError):
        n = DEFAULT_PLAN["daily_words"]

    pool = _collect_pool(plan["textbook"], plan["grade"], plan.get("unit"))
    by_en = {(w.get("en") or "").strip().lower(): w for w in pool if w.get("en")}
    answered = srs.answered_on(speaker, today)

    review = []
    review_en = set()
    for item in srs.due_words(speaker):
        en = (item.get("word") or "").strip().lower()
        # 只复习当前词池里存在的词，且今天还没答过
        if not en or en in answered or en not in by_en or en in review_en:
            continue
        review.append({**by_en[en], "source": "review"})
        review_en.add(en)
        if len(review) >= n:
            break

    new_words = []
    if len(review) < n:
        need = n - len(review)
        learned = srs.learned_words(speaker)
        rest = [w for w in pool if (w.get("en") or "").strip().lower() not in review_en]
        # 新词优先取完全没学过的；词池不够时再回落到学过但今天不到期的词，保证每天都有词可学
        fresh = [w for w in rest if (w.get("en") or "").strip().lower() not in learned]
        picked = _pick(fresh, need, plan.get("order", "sequence"), plan.get("cursor", 0))
        if len(picked) < need:
            picked_en = {(w.get("en") or "").strip().lower() for w in picked}
            recycled = [w for w in rest if (w.get("en") or "").strip().lower() not in picked_en]
            picked += _pick(recycled, need - len(picked), plan.get("order", "sequence"), plan.get("cursor", 0))
        new_words = [{**w, "source": "new"} for w in picked]
    return plan, review + new_words


def load_pool(speaker):
    """全量词池（学习会话的干扰项、例句都从这里取）：返回 (plan, pool)"""
    plan = load_plan(speaker)
    return plan, _collect_pool(plan["textbook"], plan["grade"], plan.get("unit"))


def advance_cursor(speaker, served):
    """听写结束后把进度游标往前推 served 个词，下次从新词接着出"""
    plan = load_plan(speaker)
    try:
        plan["cursor"] = int(plan.get("cursor", 0)) + max(0, int(served))
    except (TypeError, ValueError):
        plan["cursor"] = max(0, int(served))
    return save_plan(speaker, plan)


# --------------------------------------------------------------------------
# 听写记录
# --------------------------------------------------------------------------
def append_record(speaker, record):
    """把一次听写追加进当天文件（同一天听写多次 = sessions 数组里多条）"""
    date = record.get("date") or datetime.now().strftime("%Y-%m-%d")
    if _mysql_enabled():
        conn = _get_mysql()
        if conn is not None:
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT record_json FROM dictation_record WHERE speaker=%s AND record_date=%s",
                        (speaker, date),
                    )
                    row = cur.fetchone()
                data = _load_json_col(row[0]) if row else None
                if not isinstance(data, dict) or not isinstance(data.get("sessions"), list):
                    data = {"speaker": speaker, "date": date, "sessions": []}
                data["sessions"].append(record)
                payload = json.dumps(data, ensure_ascii=False)
                with conn.cursor() as cur:
                    cur.execute(
                        "INSERT INTO dictation_record(speaker, record_date, record_json, created_at) "
                        "VALUES(%s, %s, %s, %s) "
                        "ON DUPLICATE KEY UPDATE record_json=VALUES(record_json)",
                        (speaker, date, payload, datetime.now()),
                    )
                return _record_path(speaker, date)
            except Exception as e:
                print(f"[听写][store] MySQL append_record 失败，降级 JSON: {e}")
    path = _record_path(speaker, date)
    data = _read_json(path, None)
    if not isinstance(data, dict) or not isinstance(data.get("sessions"), list):
        data = {"speaker": speaker, "date": date, "sessions": []}
    data["sessions"].append(record)
    _write_json(path, data)
    return path


def load_record(speaker, date):
    """读某人某天的听写记录；没存过或文件损坏时返回空结构（供 HTTP 层查询用）"""
    if _mysql_enabled():
        conn = _get_mysql()
        if conn is not None:
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT record_json FROM dictation_record WHERE speaker=%s AND record_date=%s",
                        (speaker, date),
                    )
                    row = cur.fetchone()
                data = _load_json_col(row[0]) if row else None
                if isinstance(data, dict) and isinstance(data.get("sessions"), list):
                    return data
                return {"speaker": speaker, "date": date, "sessions": []}
            except Exception as e:
                print(f"[听写][store] MySQL load_record 失败，降级 JSON: {e}")
    data = _read_json(_record_path(speaker, date), None)
    if isinstance(data, dict) and isinstance(data.get("sessions"), list):
        return data
    return {"speaker": speaker, "date": date, "sessions": []}


def list_record_dates(speaker):
    """列出某人已有记录的日期，按日期倒序（最新在前）"""
    if _mysql_enabled():
        conn = _get_mysql()
        if conn is not None:
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT record_date FROM dictation_record WHERE speaker=%s ORDER BY record_date DESC",
                        (speaker,),
                    )
                    rows = cur.fetchall()
                return [r[0].strftime("%Y-%m-%d") if hasattr(r[0], "strftime") else str(r[0]) for r in rows]
            except Exception as e:
                print(f"[听写][store] MySQL list_record_dates 失败，降级 JSON: {e}")
    d = STUDY_DIR / "records" / speaker
    if not d.exists():
        return []
    return sorted((p.stem for p in d.glob("*.json")), reverse=True)