"""
向量数据库封装 (ChromaDB 嵌入式)

提供英语知识库文本的语义向量存储: 插入 / 删除 / 更新 / 条件查询 / 统计。
数据落地为本地文件夹 (类似 SQLite), 免费开源 (Apache 2.0), 无服务进程。

数据分两类 (均永久保留, 不做过期清理):
- 教材知识 (公共): account_id="shared"
- 历史记录 (账号): 按账号隔离存储

防重复机制: 文档 ID = sha256(账号+来源+文本) 前16位, 相同内容重复插入
自动覆盖 (upsert 替换), 不产生重复数据。

命令行管理:
    python -m src.agents.vector_store --stats                     # 统计
    python -m src.agents.vector_store --list [--source X]         # 列出文档
    python -m src.agents.vector_store --query "打招呼" --grade 7   # 语义查询
    python -m src.agents.vector_store --add f.txt --grade 7       # 插入文本文件
    python -m src.agents.vector_store --add-text "内容" --grade 7 # 插入单条
    python -m src.agents.vector_store --delete ID1 ID2            # 按ID删除
    python -m src.agents.vector_store --delete-source X.pdf       # 按来源删除
    python -m src.agents.vector_store --update ID --text "新内容" # 更新
"""
import os
import re
import json
import hashlib
import argparse
from datetime import datetime, timezone
from typing import List, Dict, Optional

import chromadb
from sentence_transformers import SentenceTransformer

KNOWLEDGE_DIR = os.path.join(os.path.dirname(__file__), "english_knowledge")
CHROMA_DIR = os.path.join(KNOWLEDGE_DIR, "chroma_db")
COLLECTION_NAME = "english_knowledge"
EMBEDDING_MODEL_NAME = "BAAI/bge-small-zh-v1.5"
BGE_QUERY_INSTRUCTION = "为这个句子生成表示以用于检索相关文章："

GRADE_KEYWORDS = {"7": "七年级", "8": "八年级", "9": "九年级"}
SHARED_ACCOUNT = "shared"



def parse_grade_from_source(source: str) -> Optional[str]:
    """从来源文件名解析年级 ('七年级'->'7')，解析失败返回 None"""
    for grade, keyword in GRADE_KEYWORDS.items():
        if keyword in source:
            return grade
    return None


def make_doc_id(account_id: str, source: str, text: str) -> str:
    """确定性文档 ID: 相同(账号+来源+文本)生成相同 ID, upsert 自动替换防重复"""
    digest = hashlib.sha256(f"{account_id}|{source}|{text}".encode("utf-8")).hexdigest()
    return digest[:16]


def utc_now_ts() -> float:
    """当前 UTC 时间戳 (秒)。ChromaDB 的 $lt/$gt 仅支持数字比较, 故存时间戳"""
    return datetime.now(timezone.utc).timestamp()


class VectorStore:
    """ChromaDB 向量库封装: 语义向量存储与检索, 支持账号隔离"""

    _model = None

    def __init__(self, persist_dir: str = CHROMA_DIR):
        self.persist_dir = persist_dir
        self.client = chromadb.PersistentClient(path=persist_dir)
        self.collection = self.client.get_or_create_collection(
            name=COLLECTION_NAME,
            metadata={"hnsw:space": "cosine"},
        )

    @classmethod
    def get_model(cls) -> SentenceTransformer:
        """懒加载并缓存 embedding 模型 (进程级单例)"""
        if cls._model is None:
            cls._model = SentenceTransformer(EMBEDDING_MODEL_NAME)
        return cls._model

    def _encode(self, texts: List[str], is_query: bool = False) -> List[List[float]]:
        model = self.get_model()
        if is_query:
            texts = [f"{BGE_QUERY_INSTRUCTION}{t}" for t in texts]
        embs = model.encode(texts, batch_size=32, normalize_embeddings=True)
        return embs.tolist()

    # ---------- 增 (重复内容自动替换) ----------
    def add(self, texts: List[str], sources: Optional[List[str]] = None,
            grades: Optional[List[str]] = None, ids: Optional[List[str]] = None,
            account_id: str = SHARED_ACCOUNT) -> List[str]:
        """插入文档 (自动 embedding)

        防重复: 默认 ID = sha256(账号+来源+文本), 相同内容重复插入时
        upsert 覆盖旧记录 (即"重复内容做替换"), 不会产生重复数据。

        Args:
            texts: 文本列表
            sources: 来源列表, 默认 "manual_input"
            grades: 年级列表 ('7'/'8'/'9'), 默认从 source 自动解析
            ids: 显式指定 ID (指定后该条不做内容去重)
            account_id: 归属账号, 公共教材用 "shared", 用户历史记录传账号ID
        Returns:
            插入/替换后的 ID 列表
        """
        if not texts:
            return []
        sources = sources or ["manual_input"] * len(texts)

        final_ids = []
        metadatas = []
        for i, text in enumerate(texts):
            source = sources[i] if i < len(sources) else "manual_input"
            grade = (grades[i] if grades and i < len(grades) else None) or parse_grade_from_source(source)
            if ids and i < len(ids) and ids[i]:
                doc_id = ids[i]
            else:
                doc_id = make_doc_id(account_id, source, text)
            final_ids.append(doc_id)
            metadatas.append({
                "source": source,
                "grade": grade or "general",
                "account_id": account_id,
                "created_at": utc_now_ts(),
            })

        self.collection.upsert(
            ids=final_ids,
            documents=texts,
            embeddings=self._encode(texts),
            metadatas=metadatas,
        )
        return final_ids

    # ---------- 删 ----------
    def delete(self, ids: List[str]) -> None:
        """按 ID 删除文档"""
        self.collection.delete(ids=ids)

    def delete_by_source(self, source: str) -> int:
        """按来源删除 (如整本教材), 返回删除数量"""
        got = self.collection.get(where={"source": source})
        if got["ids"]:
            self.collection.delete(ids=got["ids"])
        return len(got["ids"])


    # ---------- 改 ----------
    def update(self, doc_id: str, text: str) -> bool:
        """更新指定 ID 的文本内容 (重新 embedding, 时间戳刷新), 不存在返回 False"""
        got = self.collection.get(ids=[doc_id])
        if not got["ids"]:
            return False
        meta = dict(got["metadatas"][0])
        meta["created_at"] = utc_now_ts()
        self.collection.upsert(
            ids=[doc_id],
            documents=[text],
            embeddings=self._encode([text]),
            metadatas=[meta],
        )
        return True

    # ---------- 查 ----------
    def query(self, text: str, grade: Optional[str] = None, top_k: int = 3,
              min_score: float = 0.25, account_id: Optional[str] = None,
              include_shared: bool = True) -> List[Dict]:
        """语义查询

        Args:
            grade: 年级过滤 (7/8/9)
            account_id: 限定账号; 传入时默认同时包含公共教材 (include_shared)
        Returns:
            [{id, text, source, grade, account_id, score}]
        """
        conditions = []
        if grade:
            conditions.append({"grade": grade})
        if account_id:
            if include_shared:
                conditions.append({"$or": [
                    {"account_id": account_id},
                    {"account_id": SHARED_ACCOUNT},
                ]})
            else:
                conditions.append({"account_id": account_id})
        if len(conditions) == 1:
            where = conditions[0]
        elif conditions:
            where = {"$and": conditions}
        else:
            where = None

        res = self.collection.query(
            query_embeddings=self._encode([text], is_query=True),
            n_results=top_k,
            where=where,
            include=["documents", "metadatas", "distances"],
        )
        results = []
        for i, doc_id in enumerate(res["ids"][0]):
            score = 1.0 - res["distances"][0][i]  # cosine: distance = 1 - similarity
            if score < min_score:
                continue
            meta = res["metadatas"][0][i]
            results.append({
                "id": doc_id,
                "text": res["documents"][0][i],
                "source": meta.get("source", ""),
                "grade": meta.get("grade", ""),
                "account_id": meta.get("account_id", ""),
                "created_at": meta.get("created_at", ""),
                "score": round(score, 4),
            })
        return results

    def get_by_id(self, doc_id: str) -> Optional[Dict]:
        got = self.collection.get(ids=[doc_id])
        if not got["ids"]:
            return None
        return {"id": got["ids"][0], "text": got["documents"][0], **got["metadatas"][0]}

    def list_docs(self, source: Optional[str] = None, account_id: Optional[str] = None,
                  limit: int = 50) -> List[Dict]:
        """列出文档 (可按来源/账号过滤)"""
        conditions = []
        if source:
            conditions.append({"source": source})
        if account_id:
            conditions.append({"account_id": account_id})
        if len(conditions) == 1:
            where = conditions[0]
        elif conditions:
            where = {"$and": conditions}
        else:
            where = None
        got = self.collection.get(where=where, limit=limit)
        return [
            {"id": i, "text": d[:60] + ("..." if len(d) > 60 else ""), **m}
            for i, d, m in zip(got["ids"], got["documents"], got["metadatas"])
        ]

    # ---------- 统计 ----------
    def count(self) -> int:
        return self.collection.count()

    def stats(self) -> Dict:
        got = self.collection.get(include=["metadatas"])
        by_grade, by_source, by_account = {}, {}, {}
        for m in got["metadatas"]:
            by_grade[m.get("grade", "?")] = by_grade.get(m.get("grade", "?"), 0) + 1
            by_source[m.get("source", "?")] = by_source.get(m.get("source", "?"), 0) + 1
            by_account[m.get("account_id", "?")] = by_account.get(m.get("account_id", "?"), 0) + 1
        return {
            "total": len(got["ids"]),
            "by_grade": by_grade,
            "by_source": by_source,
            "by_account": by_account,
        }


def main():
    parser = argparse.ArgumentParser(description="英语知识库向量数据库管理")
    parser.add_argument('--stats', action='store_true', help='统计信息')
    parser.add_argument('--list', action='store_true', help='列出文档')
    parser.add_argument('--source', help='来源过滤/指定来源')
    parser.add_argument('--query', help='语义查询文本')
    parser.add_argument('--grade', help='年级过滤 (7/8/9)')
    parser.add_argument('--top-k', type=int, default=3, help='查询返回条数')
    parser.add_argument('--add', help='插入文本文件路径')
    parser.add_argument('--add-text', help='插入单条文本')
    parser.add_argument('--account', help='归属账号 (默认 shared 公共教材库)')
    parser.add_argument('--delete', nargs='+', help='按 ID 删除')
    parser.add_argument('--delete-source', help='按来源删除')

    parser.add_argument('--update', help='更新文档 ID')
    parser.add_argument('--text', help='更新后的新文本 (配合 --update)')
    args = parser.parse_args()

    store = VectorStore()

    if args.stats:
        print(json.dumps(store.stats(), ensure_ascii=False, indent=2))
    elif args.list:
        docs = store.list_docs(source=args.source, account_id=args.account)
        print(f"共 {len(docs)} 条:")
        for d in docs:
            print(f"  [{d['id']}] ({d.get('grade', '?')}) [{d.get('account_id', '?')}] "
                  f"{d.get('source', '?')} | {d['text']}")
    elif args.query:
        results = store.query(args.query, grade=args.grade, top_k=args.top_k,
                              account_id=args.account)
        if not results:
            print("未命中 (阈值 0.25)")
        for r in results:
            print(f"  [{r['id']}] {r['score']:.1%} ({r['grade']}) "
                  f"[{r['account_id']}] {r['source']}")
            print(f"    {r['text'][:100]}")
    elif args.add:
        with open(args.add, 'r', encoding='utf-8') as f:
            text = f.read().strip()
        ids = store.add([text], sources=[args.source or os.path.basename(args.add)],
                        grades=[args.grade] if args.grade else None,
                        account_id=args.account or SHARED_ACCOUNT)
        print(f"已插入/替换 ID: {ids[0]}, 总数: {store.count()}")
    elif args.add_text:
        ids = store.add([args.add_text], sources=[args.source or "manual_input"],
                        grades=[args.grade] if args.grade else None,
                        account_id=args.account or SHARED_ACCOUNT)
        print(f"已插入/替换 ID: {ids[0]}, 总数: {store.count()}")
    elif args.delete:
        store.delete(args.delete)
        print(f"已删除 {len(args.delete)} 条, 总数: {store.count()}")
    elif args.delete_source:
        n = store.delete_by_source(args.delete_source)
        print(f"已删除来源 '{args.delete_source}' 共 {n} 条, 总数: {store.count()}")

    elif args.update and args.text:
        ok = store.update(args.update, args.text)
        print("更新成功" if ok else f"ID {args.update} 不存在")
    else:
        parser.print_help()


if __name__ == "__main__":
    main()