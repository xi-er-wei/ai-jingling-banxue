"""
知识库索引构建脚本

构建 ChromaDB 语义向量索引 (english_knowledge/chroma_db/) —— 唯一检索方案。
教材 PDF 分块后写入向量库 (account_id="shared", 永久保留)。
文档 ID = sha256(账号+来源+文本) 确定性生成, 重复构建自动替换不产生重复数据。

用法:
    python -m src.agents.english_knowledge.build_index    # 全量重建语义索引
"""
import os
import sys
import argparse
from pypdf import PdfReader

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..")))

CHUNK_SIZE = 1000


def extract_documents():
    """从 PDF 文件提取分块文档"""
    knowledge_dir = os.path.dirname(__file__)
    pdf_files = [f for f in os.listdir(knowledge_dir) if f.endswith('.pdf')]
    pdf_files.sort()

    print(f"Found {len(pdf_files)} PDF files in {knowledge_dir}.")

    documents = []

    for filename in pdf_files:
        filepath = os.path.join(knowledge_dir, filename)
        print(f"Processing {filename}...")

        try:
            reader = PdfReader(filepath)
            num_pages = len(reader.pages)

            current_chunk = ""
            current_pages = []

            for page_idx in range(num_pages):
                page_text = reader.pages[page_idx].extract_text() or ""
                page_text = page_text.strip()

                if not page_text:
                    continue

                if len(current_chunk) + len(page_text) > CHUNK_SIZE and current_chunk:
                    documents.append({
                        "source": filename,
                        "pages": list(current_pages),
                        "content": current_chunk.strip()
                    })
                    current_chunk = ""
                    current_pages = []

                current_chunk += "\n" + page_text
                current_pages.append(page_idx + 1)

            if current_chunk:
                documents.append({
                    "source": filename,
                    "pages": list(current_pages),
                    "content": current_chunk.strip()
                })

        except Exception as e:
            print(f"Error processing {filename}: {e}")

    print(f"Total chunks extracted: {len(documents)}")
    return documents


def build_semantic_index(documents):
    """构建语义向量索引 (ChromaDB 嵌入式向量数据库, 公共教材库)

    支持后续灵活增删改查:
      python -m src.agents.vector_store --stats / --add / --delete / --query
    """
    from src.agents.vector_store import VectorStore

    print("Writing documents into ChromaDB vector store...")
    store = VectorStore()

    # 全量重建: 先清空旧集合
    if store.count() > 0:
        print(f"Clearing existing collection ({store.count()} docs)...")
        store.client.delete_collection(store.collection.name)
        store.collection = store.client.get_or_create_collection(
            name=store.collection.name, metadata={"hnsw:space": "cosine"}
        )

    texts = [doc["content"] for doc in documents]
    sources = [doc["source"] for doc in documents]

    batch = 128
    for i in range(0, len(texts), batch):
        store.add(texts[i:i + batch], sources=sources[i:i + batch])
        print(f"  {min(i + batch, len(texts))}/{len(texts)}")

    stats = store.stats()
    print(f"ChromaDB index built at: {store.persist_dir}")
    print(f"Total documents: {stats['total']}")
    print(f"By grade: {stats['by_grade']}")


def add_documents(new_texts, sources=None):
    """向已有语义索引增量插入文档

    Args:
        new_texts: 新文档文本列表
        sources: 对应来源文件名列表（可选）
    """
    from src.agents.vector_store import VectorStore

    store = VectorStore()
    sources = sources or ["manual_input"] * len(new_texts)
    ids = store.add(new_texts, sources=sources)
    print(f"增量插入 {len(new_texts)} 条完成, 索引总数: {store.count()}")
    print(f"新增 ID: {ids}")


def main():
    parser = argparse.ArgumentParser(description="英语知识库索引构建 (ChromaDB 语义索引)")
    args = parser.parse_args()

    documents = extract_documents()
    build_semantic_index(documents)


if __name__ == "__main__":
    main()
