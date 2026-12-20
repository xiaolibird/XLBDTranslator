"""
解析器工具函数
包含 HTML 清理、PDF 工具等通用功能
"""
import re
from typing import Dict, Any, Iterator, List
from bs4 import BeautifulSoup, NavigableString, Tag
from urllib.parse import unquote

def clean_html_text(text: str) -> str:
    """清理 HTML 文本"""
    if not text or not text.strip():
        return ""

    # 移除多余的换行和空格
    text = re.sub(r'\n\s*\n', '\n\n', text.strip())

    # 移除行首行尾的空白字符，但保留段落间的换行
    lines = text.split('\n')
    cleaned_lines = []
    for line in lines:
        cleaned_line = line.strip()
        if cleaned_line:  # 只保留非空行
            cleaned_lines.append(cleaned_line)

    return '\n\n'.join(cleaned_lines)


def extract_text_from_html(html_content: str) -> str:
    """从 HTML 内容提取纯文本"""
    try:
        soup = BeautifulSoup(html_content, 'html.parser')

        # 移除脚本和样式
        for script in soup(["script", "style"]):
            script.extract()

        # 获取文本内容
        text = soup.get_text(separator='\n', strip=True)

        return clean_html_text(text)
    except Exception:
        return ""


def is_likely_chinese(text: str) -> bool:
    """简单检测是否包含中文字符"""
    for char in text:
        if '\u4e00' <= char <= '\u9fff':
            return True
    return False


def split_text_unit(text: str, limit: int) -> Iterator[str]:
    """按换行、句末或词间空白切分长段，连续长词按字符截断。"""
    if limit < 1:
        raise ValueError("max_chunk_size 必须大于 0")
    start = 0
    while len(text) - start > limit:
        end = start + limit
        for pattern in (r"\n", r"[。！？.!?]", r"\s"):
            matches = list(re.finditer(pattern, text[start:end]))
            if matches:
                end = start + matches[-1].end()
                break
        part = text[start:end].strip()
        if part:
            yield part
        start = end
    if text[start:].strip():
        yield text[start:].strip()


_EPUB_BLOCKS = {
    "p", "h1", "h2", "h3", "h4", "h5", "h6", "li", "blockquote", "pre", "div",
    "section", "article", "figure", "figcaption", "td", "th", "img",
}


def iter_epub_blocks(root: Tag) -> Iterator[Tag | NavigableString]:
    """按文档顺序定位可回填的叶子块、图片和混合容器里的直接文本。"""
    for child in root.children:
        if isinstance(child, Tag):
            if child.name in ("script", "style", "head"):
                continue
            if child.find(_EPUB_BLOCKS):
                yield from iter_epub_blocks(child)
            else:
                yield child
        elif type(child) is NavigableString and child.strip():
            yield child


def process_unified_toc(
    raw_toc_items: List[Dict[str, Any]],
    use_breadcrumb: bool = True
) -> Dict[Any, Dict[str, Any]]:
    """
    统一处理 TOC 项目
    生成章节映射表 {key: {"title": str, "level": int}}
    """
    chapter_map = {}
    title_stack = []  # 路径栈

    for item in raw_toc_items:
        level = item['level']
        raw_title = item['title'].strip()
        key = item['key']

        while title_stack and title_stack[-1][0] >= level:
            title_stack.pop()
        title_stack.append((level, raw_title))
        if key is None or key == "":
            continue

        # 2. 策略应用
        if use_breadcrumb:
            final_title = " > ".join(title for _, title in title_stack)
            final_level = 1  # 面包屑强制层级为 1 (H2)
        else:
            final_title = raw_title
            final_level = level  # 保留原始语义层级

        # 3. 写入 Map (防覆盖：保留第一次出现)
        if key not in chapter_map:
            chapter_map[key] = {
                "title": final_title,
                "level": final_level
            }

    return chapter_map


def parse_epub_toc(toc, level: int = 1) -> List[Dict[str, Any]]:
    """解析 EPUB 目录结构"""
    items = []

    for node in toc:
        # 兼容 ebooklib 的两种节点格式
        entry = node[0] if isinstance(node, (list, tuple)) else node
        children = node[1] if isinstance(node, (list, tuple)) and len(node) > 1 else []

        href = getattr(entry, "href", "") or ""
        href_key = unquote(href.split("#")[0]).lstrip("/")
        if href_key or children:
            items.append({
                "level": level,
                "title": entry.title or "Untitled",
                "key": href_key or None,
            })

        if children:
            items.extend(parse_epub_toc(children, level + 1))

    return items
