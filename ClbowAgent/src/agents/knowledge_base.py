"""
知识库 (Knowledge Base) 与 RAG (Retrieval-Augmented Generation)

此文件实现了针对小学和初中英语教材（Grade 3-9）的知识检索系统。
包含：
1. 严格只检索英语学习相关的语法/词汇/句式，非英语内容自动拒绝拦截。
2. 区分不同年级的英语知识库大纲与统计。
3. 统计年级核心词汇量、场景词汇量以及必背句子数，并能直接输出统计报告。
4. 初中（7-9年级）基于 ChromaDB 语义向量库检索教材 PDF 分块；
   小学（3-6年级）与通用查询关联大纲场景数据。
5. 账号历史记录管理: 按账号隔离存储, 数据永久保留。
"""
import os
import json
import re
from typing import List, Dict

SHARED_ACCOUNT = "shared"

class KnowledgeBase:
    """初中与小学英语教科书知识库管理与 RAG 检索"""

    def __init__(self):
        self.metadata = {}
        self.loaded_metadata = False

        # ChromaDB 语义向量库 (唯一检索方案, 支持运行时增删改)
        self.vector_store = None
        self.loaded_semantic_index = False

        knowledge_dir = os.path.dirname(__file__)
        english_dir = os.path.join(knowledge_dir, "english_knowledge")
        self.metadata_path = os.path.join(english_dir, "curriculum_metadata.json")
        chroma_dir = os.path.join(english_dir, "chroma_db")

        # 1. 加载 ChromaDB 语义向量库
        if os.path.isdir(chroma_dir):
            try:
                from .vector_store import VectorStore
                self.vector_store = VectorStore()
                if self.vector_store.count() > 0:
                    self.loaded_semantic_index = True
                    print(f"[Knowledge Base] 成功加载 ChromaDB 向量库 "
                          f"({self.vector_store.count()} 个文本分块, 余弦检索)")
                else:
                    print("[Knowledge Base] 警告: ChromaDB 向量库为空, 请运行 build_index --semantic")
            except Exception as e:
                print(f"[Knowledge Base] 加载 ChromaDB 失败: {e}")
        else:
            print(f"[Knowledge Base] 警告: 未找到向量库 ({chroma_dir})")

        # 2. 加载课程大纲及单词/句子场景统计数据
        if os.path.exists(self.metadata_path):
            try:
                with open(self.metadata_path, 'r', encoding='utf-8') as f:
                    self.metadata = json.load(f)
                    self.loaded_metadata = True
                print(f"[Knowledge Base] 成功加载课程大纲场景数据 ({len(self.metadata)} 个年级)")
            except Exception as e:
                print(f"[Knowledge Base] 加载课程大纲失败: {e}")
        else:
            print(f"[Knowledge Base] 警告: 课程大纲未找到 ({self.metadata_path})")

    # ---------- 运行时知识管理 ----------
    def add_knowledge(self, texts: List[str], sources: List[str] = None,
                      account_id: str = SHARED_ACCOUNT) -> List[str]:
        """运行时动态插入知识 (自动 embedding 并立即可检索)

        防重复: 相同(账号+来源+文本)重复插入时自动替换旧记录。
        account_id 传账号ID即为该账号的隔离数据 (永久保留)。
        """
        if self.vector_store is None:
            print("[Knowledge Base] ChromaDB 未初始化, 无法插入")
            return []
        return self.vector_store.add(texts, sources=sources, account_id=account_id)

    def remove_knowledge(self, ids: List[str]) -> None:
        """运行时按 ID 删除知识"""
        if self.vector_store is not None:
            self.vector_store.delete(ids)


    def _semantic_search(self, query: str, target_grade: str, top_k: int,
                         account_id: str = None):
        """ChromaDB 语义检索: where 年级过滤 + 余弦相似度

        account_id 传入时同时检索该账号历史记录与公共教材。
        """
        if self.vector_store is None:
            return []
        # 小学 3-6 年级无 PDF 教材, 只查初中年级
        grade = target_grade if target_grade in ("7", "8", "9") else None
        results = self.vector_store.query(query, grade=grade, top_k=top_k,
                                          account_id=account_id)
        return [(
            {
                "id": r["id"],
                "source": r["source"],
                "pages": [],
                "content": r["text"],
            },
            r["score"],
        ) for r in results]

    def tokenize(self, text: str) -> List[str]:
        """中英双语分词器"""
        text = text.lower()
        return re.findall(r'[a-z0-9]+|[\u4e00-\u9fa5]', text)

    def _parse_grade_from_query(self, query: str) -> str:
        """从用户的查询中解析目标年级，匹配三年级至九年级"""
        grade_mapping = {
            "三": "3", "3": "3", "three": "3",
            "四": "4", "4": "4", "four": "4",
            "五": "5", "5": "5", "five": "5",
            "六": "6", "6": "6", "six": "6",
            "七": "7", "7": "7", "seven": "7", "初一": "7",
            "八": "8", "8": "8", "eight": "8", "初二": "8",
            "九": "9", "9": "9", "nine": "9", "初三": "9",
        }
        for keyword, grade_id in grade_mapping.items():
            if any(x in query for x in [f"{keyword}年级", f"grade {keyword}", f"grade{keyword}", f"初{keyword}"]):
                return grade_id
            # 允许数字直接匹配，例如 "7年级单词统计"
            if keyword.isdigit() and keyword in re.findall(r'\d+', query):
                return grade_id
        return None

    def _is_english_query(self, query: str) -> bool:
        """限制非英语问题检索，确保知识库只被英语教学和英语学习调用"""
        english_keywords = [
            "english", "英语", "单词", "句子", "词汇", "语法", "课本", "教材",
            "背", "记", "意思", "翻译", "用法", "句型", "场景", "对话", "听写",
            "supposed", "expected", "shake", "custom", "manner", "weather",
            "spring", "summer", "autumn", "winter", "greetings", "introduce",
            "grade", "年级", "初一", "初二", "初三", "小学"
        ]
        query_lower = query.lower()
        return any(kw in query_lower for kw in english_keywords)

    def retrieve(self, query: str, top_k: int = 3) -> str:
        """
        根据用户的查询检索相关英语教材知识。
        
        1. 验证是否属于英语相关检索。
        2. 自动定位年级（Grade 3-9）。
        3. 若为统计相关的查询，输出年级词汇、场景分类和背诵句子统计。
        4. 普通查询根据年级路由检索，返回相关的单词表、大纲必背句型或教材 PDF 匹配行。
        """
        # 1. 严格安全拦截限制：非英语知识库查询直接拒绝
        if not self._is_english_query(query):
            return "[拦截说明] 本系统只支持英语课程相关的词汇、语法及教材知识检索，当前查询与英语学习无关，不予处理。"

        # 2. 定位目标年级
        target_grade = self._parse_grade_from_query(query)
        
        # 若用户没有明确指定，根据环境配置做默认映射
        if not target_grade:
            from ..core.config import get_settings
            try:
                settings = get_settings()
                if settings.student_stage == "junior_high":
                    target_grade = "7"  # 默认初中七年级
                else:
                    target_grade = "3"  # 默认小学三年级
            except Exception:
                target_grade = "7"

        # 3. 统计与大纲输出查询判断 (如：统计七年级单词，七年级场景，有多少句子等)
        stats_keywords = ["统计", "多少", "大纲", "场景", "划分", "句子", "有哪些", "词汇量", "单词量", "数量"]
        is_stats_query = any(kw in query for kw in stats_keywords)
        
        if is_stats_query and self.loaded_metadata and target_grade in self.metadata:
            grade_data = self.metadata[target_grade]
            report = f"### 📊 【{grade_data['grade_name']} 英语教材统计大纲】\n"
            report += f"- **大纲英语核心词汇总量**：约 {grade_data['total_words']} 个\n"
            report += f"- **核心学习场景 (分类场景数)**：{len(grade_data['scenarios'])} 个主要生活与对话场景\n\n"
            report += "#### 🏷️ 场景词汇与要背的句子统计分布：\n"
            for idx, sc in enumerate(grade_data['scenarios'], 1):
                report += f"{idx}. **{sc['name']}**\n"
                report += f"   - 💡 核心单词数：{len(sc['words'])} 个 (重点词汇: {', '.join(sc['words'][:8])}...)\n"
                report += f"   - 💬 必背句子数：{len(sc['sentences'])} 句\n"
                report += f"   - 📝 推荐背诵句型精选：\n"
                for s in sc['sentences']:
                    report += f"     * “ {s} ”\n"
            return report

        # 4. 普通词汇、语法和教材原文内容匹配
        print(f"[Knowledge Base] 正在检索英语课本知识库，年级: {target_grade}年级，查询内容: '{query}'")
        
        # A. 大纲与场景元数据大纲检索
        metadata_context = ""
        if self.loaded_metadata and target_grade in self.metadata:
            grade_data = self.metadata[target_grade]
            matched_scenarios = []
            
            # 对查询词进行匹配
            tokens = self.tokenize(query)
            for sc in grade_data['scenarios']:
                matches = [t for t in tokens if t in sc['words'] or any(t in s.lower() for s in sc['sentences'])]
                if matches:
                    matched_scenarios.append(sc)
            
            if matched_scenarios:
                metadata_context = f"【{grade_data['grade_name']} 大纲大纲场景词汇与必背句】\n"
                for sc in matched_scenarios:
                    metadata_context += f"📌 场景分类: {sc['name']}\n"
                    metadata_context += f"   - 核心单词: {', '.join(sc['words'])}\n"
                    metadata_context += f"   - 推荐背诵句子:\n"
                    for s in sc['sentences']:
                        metadata_context += f"     * {s}\n"
                metadata_context += "\n"

        # B. 教材 PDF 真实分块检索 (针对初中 7-9 年级, ChromaDB 语义向量检索)
        pdf_context = ""
        if target_grade in ["7", "8", "9"]:
            results = []

            if self.vector_store is not None:
                try:
                    results = self._semantic_search(query, target_grade, top_k)
                except Exception as e:
                    print(f"[Knowledge Base] 语义检索异常: {e}")
                    results = []

            if results:
                pdf_context = "【教材课文参考知识段落】\n"
                for i, (doc, score) in enumerate(results, 1):
                    pages_str = (f"第 {', '.join(map(str, doc['pages']))} 页"
                                 if doc['pages'] else "语义匹配段落")
                    pdf_context += f"【参考原文 {i}】 《{doc['source'].replace('.pdf', '')}》 {pages_str} (匹配度: {score:.2%})\n"
                    pdf_context += f"原文内容：\n{doc['content']}\n\n"

        # 组合输出
        final_context = metadata_context + pdf_context
        
        if not final_context.strip():
            # 回退机制：提供目标年级第一个场景作为参考
            if self.loaded_metadata and target_grade in self.metadata:
                grade_data = self.metadata[target_grade]
                first_sc = grade_data['scenarios'][0]
                return (f"未能精确匹配到关于“{query}”的教材原文段落。以下是 {grade_data['grade_name']} 关联的大纲基础场景词汇：\n"
                        f"📌 场景: {first_sc['name']}\n"
                        f"核心单词: {', '.join(first_sc['words'])}\n"
                        f"推荐背诵: {', '.join(first_sc['sentences'])}")
            return "知识库未找到匹配内容。"
            
        if len(final_context) > 1800:
            final_context = final_context[:1800] + "\n...(内容过多已截断)"
            
        return final_context

# 导出单例
kb_instance = KnowledgeBase()
