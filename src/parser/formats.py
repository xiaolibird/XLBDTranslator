"""
文档解析器集合
包含所有文档格式的解析器实现：BaseDocPipeline, PDFParser, EPUBParser
"""
import csv
import fitz  # PyMuPDF
import ebooklib
from abc import ABC, abstractmethod
from pathlib import Path
from typing import List, Dict, Any, Iterator, Tuple, Optional

from ebooklib import epub
from bs4 import BeautifulSoup

from ..core.schema import ContentSegment, Settings
from ..core.exceptions import DocumentParseError
from .helpers import iter_epub_blocks, parse_epub_toc, process_unified_toc, split_text_unit
from ..utils.logger import get_logger

logger = get_logger(__name__)


# ============================================================================
# 基础抽象类
# ============================================================================

class BaseDocPipeline(ABC):
    """
    文档处理流水线的抽象基类。
    负责将文档流转换为 List[ContentSegment] 对象流。
    """
    def __init__(self, file_path: Path, cache_path: Path, settings: Settings):
        self.file_path = file_path
        self.cache_path = cache_path
        self.settings = settings

        # 结果容器
        self.all_segments: List[ContentSegment] = []
        self.global_id_counter: int = 0

        # 文本缓冲区
        self.rolling_buffer: List[str] = []
        self.current_buffer_length: int = 0

        # 上下文状态
        self.current_chapter_title: str = "前言/未命名章节"
        self.current_page_index: int = 0
        self.pending_new_chapter: bool = False
        self.current_toc_level: int = 1
        # 章节映射表 {UnitKey: ChapterTitle}
        self.chapter_map: Dict[Any, Dict[str, Any]] = {}

    def run(self) -> List[ContentSegment]:
        """主流程：迭代单元 -> 维护状态 -> 生成对象"""
        logger.info(f"Starting pipeline '{self.__class__.__name__}' for {self.file_path.name}")

        self._load_metadata()
        limit = self.settings.processing.max_chunk_size
        if limit <= 0:
            raise DocumentParseError("max_chunk_size 必须大于 0")

        # 遍历内容单元 (UnitKey 通常是 页码 或 文件名)
        for unit_key, content, content_type in self._iter_content_units():
            if isinstance(unit_key, int) and unit_key != self.current_page_index:
                self._flush_buffer()
                self.current_page_index = unit_key

            # 空白页也可能是新章节的起点
            chap_info = self.chapter_map.get(unit_key)

            if chap_info:
                new_title = chap_info.get("title", "Untitled")
                new_level = chap_info.get("level", 1)

                if new_title != self.current_chapter_title or new_level != self.current_toc_level:
                    self._flush_buffer()
                    self.current_chapter_title = new_title
                    self.current_toc_level = new_level
                    logger.debug(f"New chapter detected: {new_title}")
                    self.pending_new_chapter = True

            # 2. 视觉/图片模式处理
            if content_type == "image":
                self._flush_buffer()

                seg = ContentSegment(
                    segment_id=self.global_id_counter,
                    original_text="",
                    content_type="image",
                    image_path=content,
                    page_index=unit_key if isinstance(unit_key, int) else 0,
                    chapter_title=self.current_chapter_title,
                    toc_level=self.current_toc_level,
                    is_new_chapter=self.pending_new_chapter
                )
                self.all_segments.append(seg)
                self.global_id_counter += 1
                self.pending_new_chapter = False
                continue

            # 3. 纯文本模式处理
            if not content or not content.strip():
                continue

            # 段间空行也计入长度。长段独立切分，便于 EPUB 按原段回填。
            if self.rolling_buffer and self.current_buffer_length + 2 + len(content) > limit:
                self._flush_buffer()
            if len(content) > limit:
                for part in split_text_unit(content, limit):
                    self.rolling_buffer.append(part)
                    self._flush_buffer()
            else:
                if self.rolling_buffer:
                    self.current_buffer_length += 2
                self.rolling_buffer.append(content)
                self.current_buffer_length += len(content)

        self._flush_buffer()
        if not self.all_segments:
            raise DocumentParseError(f"{self.file_path.name} 未提取到可翻译内容")
        logger.info(f"Pipeline finished. Generated {len(self.all_segments)} segments.")
        return self.all_segments

    def _flush_buffer(self):
        """将当前缓冲区打包成一个 Segment"""
        if not self.rolling_buffer:
            return

        full_text = "\n\n".join(self.rolling_buffer)

        seg = ContentSegment(
            segment_id=self.global_id_counter,
            original_text=full_text,
            content_type="text",
            chapter_title=self.current_chapter_title,
            toc_level=self.current_toc_level,
            is_new_chapter=self.pending_new_chapter,
            page_index=self.current_page_index
        )

        self.all_segments.append(seg)
        self.global_id_counter += 1

        # 重置状态
        self.rolling_buffer = []
        self.current_buffer_length = 0
        self.pending_new_chapter = False

    @abstractmethod
    def _load_metadata(self):
        pass

    @abstractmethod
    def _iter_content_units(self) -> Iterator[Tuple[Any, str, str]]:
        """
        Yields: (unit_key, content, content_type)
        content_type: 'text' | 'image'
        """
        pass


# ============================================================================
# PDF 解析器
# ============================================================================

def load_standardized_toc(doc: "fitz.Document",
                          custom_toc_path: Optional[Path] = None) -> List[Dict[str, Any]]:
    """PDF → 标准目录三元组列表 `{'level': int, 'title': str, 'key': 0-based页序}`。

    梯子：CSV 自定义目录（最高优先）→ PDF 原生书签 → 空列表（调用方据此走纯页码回退）。

    独立于 Settings 与 BaseDocPipeline，好让不需要翻译流水线的消费方（书籍 digest 的
    scholar.book_ingest）直接复用同一套目录解析口径——两处各写一份的话，同一本书在
    翻译侧与精读侧会切出不同的章节边界。
    """
    standardized_items: List[Dict[str, Any]] = []

    # 分支 A: CSV 自定义目录（优先级最高）
    if custom_toc_path and Path(custom_toc_path).exists():
        logger.info(f"Loading custom TOC from CSV: {custom_toc_path}")
        try:
            # utf-8-sig 兼容 Excel 保存的 CSV
            with open(custom_toc_path, 'r', encoding='utf-8-sig') as f:
                reader = csv.DictReader(f)
                for row in reader:
                    # 健壮性读取：处理 CSV 列名大小写或空格
                    # 假设标准列名: Page, Title, Level (可选)
                    row_lower = {k.lower().strip(): v for k, v in row.items()}

                    page_str = row_lower.get('page') or row_lower.get('页码')
                    if not page_str: continue

                    p_idx = int(page_str) - 1 # 用户习惯 1-based, 内部逻辑 0-based

                    title = row_lower.get('title') or row_lower.get('标题') or f"Page {p_idx+1}"
                    level_str = row_lower.get('level') or row_lower.get('层级') or "1"

                    if p_idx >= 0:
                        standardized_items.append({
                            'level': int(level_str),
                            'title': title.strip(),
                            'key': p_idx
                        })
        except Exception as e:
            logger.error(f"Failed to parse CSV TOC: {e}. Falling back to native TOC.")
            standardized_items = [] # 解析失败，清空以触发回退

    # 分支 B: PDF 原生 TOC（CSV 为空时）
    if not standardized_items:
        # fitz.get_toc() 返回: [[lvl, title, page, ...], ...]
        raw_toc = doc.get_toc()
        if raw_toc:
            logger.info("Loading native PDF TOC.")
            for item in raw_toc:
                lvl = item[0]
                title = item[1]
                page_num = item[2]

                p_idx = page_num - 1
                if p_idx >= 0:
                    standardized_items.append({
                        'level': lvl,
                        'title': title,
                        'key': p_idx
                    })

    return standardized_items


class PDFParser(BaseDocPipeline):
    """PDF 文档解析器"""

    def __init__(self, file_path: Path, cache_path: Path, settings: Settings):
        super().__init__(file_path, cache_path, settings)
        self.doc: fitz.Document = None

    def _load_metadata(self):
        """
        加载元数据并适配 process_unified_toc 架构。
        支持：CSV 自定义 -> PDF 原生 TOC -> 纯页码回退。
        """
        self.doc = fitz.open(str(self.file_path))

        standardized_items = load_standardized_toc(
            self.doc, self.settings.document.custom_toc_path)

        # =========================================================
        # 分支 C: 纯页码回退模式 (如果以上都为空)
        # =========================================================
        is_fallback_mode = False
        if not standardized_items:
            logger.info("No TOC found. Using page-index-only mode (no chapter structure).")
            is_fallback_mode = True
            # 纯页码回退模式：不创建任何章节结构
            # chapter_map 保持为空，所有页面都是 is_new_chapter=False
            # 页码将通过 page_index 渲染为 h6 标记（不进入章节信息）

        # =========================================================
        # 2. 统一调用核心策略
        # =========================================================

        # 纯页码回退模式：不创建 chapter_map，所有页面保持 is_new_chapter=False
        if is_fallback_mode:
            self.chapter_map = {}
            logger.info("📄 纯页码模式：所有页面将通过 page_index 渲染为 h6 标记（不作为章节）")
        else:
            # 获取面包屑开关 (默认开启)
            use_bc = self.settings.processing.use_breadcrumb

            # 调用 process_unified_toc 生成最终 Map
            # 结果格式: { 0: {"title": "...", "level": 1}, 5: {"title": "...", "level": 2} }
            self.chapter_map = process_unified_toc(standardized_items, use_breadcrumb=use_bc)

        # (可选) 保存 raw items 供 process_flow 进行预翻译使用
        self.raw_toc_entries = standardized_items

        logger.info(f"Metadata loaded. Chapter Map contains {len(self.chapter_map)} entries.")

    def _iter_content_units(self) -> Iterator[Tuple[int, str, str]]:
        """
        根据模式 Yield 内容。
        Vision 模式 -> type='image', content=path
        Text 模式 -> type='text', content=string
        """
        use_vision = self.settings.processing.use_vision_mode
        # 根据 settings.document.page_range 进行页面切割
        actual_start_page = 0
        actual_end_page = len(self.doc) # 总页数

        if self.settings.document.page_range:
            user_start, user_end = self.settings.document.page_range
            
            # 将用户输入的 1-based 转换为 0-based 索引
            potential_start_idx = user_start - 1
            potential_end_idx = user_end # range 是 exclusive 的，所以直接用 user_end
            
            # 确保范围不超出文档实际页数
            actual_start_page = max(0, potential_start_idx)
            actual_end_page = min(len(self.doc), potential_end_idx)

            logger.info(f"📄 页面范围切割: 用户请求 {user_start}-{user_end}，实际处理 {actual_start_page + 1}-{actual_end_page}")
            if actual_start_page >= actual_end_page:
                logger.warning(f"⚠️ 设定的页面范围 {user_start}-{user_end} 无效或超出文档范围，将跳过页面解析。")
                return # 范围无效，不生成任何内容

        previous = max((idx for idx in self.chapter_map if idx < actual_start_page), default=None)
        if previous is not None:
            chapter = self.chapter_map[previous]
            self.current_chapter_title = chapter["title"]
            self.current_toc_level = chapter["level"]
            self.pending_new_chapter = True

        for i in range(actual_start_page, actual_end_page):
            page = self.doc[i]

            text = None if use_vision else self._extract_text(page, i)
            render_image = use_vision
            if use_vision is None and not text:
                try:
                    rect = self._get_crop_rect(page) or page.rect
                    visible = rect * page.derotation_matrix
                    render_image = any(visible.intersects(image["bbox"]) for image in page.get_image_info())
                except Exception as e:
                    logger.warning(f"第 {i + 1} 页图像检测失败: {e}")
                    text = None

            if render_image:
                # --- Vision 模式 ---
                img_path = self._save_page_image(page, i)
                if img_path:
                    # yield (页码, 图片路径, 类型)
                    yield i, img_path, "image"
                else:
                    # 渲染失败 ≠ 空白页：此前连 content unit 都不 yield，该页在
                    # structure_map/成品里无声消失，quality_report 也扫不到（它只扫
                    # 已存在 segment 的失败标记）。与 EPUB 侧的占位段约定对齐，
                    # 让失败在成品对应位置可见。
                    # 下游影响：占位文本会随相邻正文进翻译管线（EPUB 侧是原文替换式渲染、
                    # 占位不进成品；PDF 侧则会出现在成品对应位置——这正是目的）。方括号
                    # 包裹的中文提示被 LLM 透传或译写后仍清晰可辨，且不匹配
                    # contains_failed_marker 的失败标记集，不会误触发质检重译回路。
                    yield i, (f"[PDF 第{i + 1}页渲染失败] 本页原文未能渲染为图片，"
                              f"请检查源文件。"), "text"
            else:
                if text is None:
                    # 抽取异常（None）≠ 真空白页（""）：前者注入占位段可见化，
                    # 后者维持跳过语义（run() 对空文本不建 segment）。
                    yield i, (f"[PDF 第{i + 1}页解析失败] 本页原文未能提取，"
                              f"请检查源文件。"), "text"
                else:
                    # yield (页码, 文本内容, 类型)
                    yield i, text, "text"

    def _save_page_image(self, page, page_idx) -> str:
        """
        以 200 DPI 渲染裁切后的页面图片。
        直接在渲染阶段根据 Settings 里的 Margin 参数移除页眉页脚。
        """
        try:
            # 1. 准备目录
            project_dir = self.cache_path.parent

            # 在项目目录下创建 images 文件夹
            image_dir = project_dir / "images"
            image_dir.mkdir(parents=True, exist_ok=True)

            # 2. 生成文件名
            doc = self.settings.document
            margins = (doc.margin_top, doc.margin_bottom, doc.margin_left, doc.margin_right)
            crop = "_".join(str(value or 0) for value in margins)
            filename = f"page_{page_idx + 1:04d}_{crop}.jpg"
            full_path = image_dir / filename

            if full_path.exists():
                return str(full_path.resolve())

            # 4. 计算裁切区域
            clip_rect = self._get_crop_rect(page)

            # 5. 渲染图片
            zoom = 200 / 72  # 200 DPI
            mat = fitz.Matrix(zoom, zoom)
            pix = page.get_pixmap(matrix=mat, clip=clip_rect, alpha=False)

            # 6. 保存
            pix.save(str(full_path))
            return str(full_path.resolve())

        except Exception as e:
            logger.error(f"Failed to render image for page {page_idx}: {e}")
            return ""

    def _extract_text(self, page, page_idx) -> Optional[str]:
        """
        提取页面文本，根据 settings 里的百分比参数进行裁切 (Clip)。
        """
        try:
            rect = self._get_crop_rect(page)
            if rect is None:
                text = page.get_text("text", sort=True)
            else:
                text = page.get_text("text", clip=rect * page.derotation_matrix, sort=True)
            return text.strip()

        except Exception as e:
            # None = 抽取失败（与空白页的 "" 区分开，调用方注入占位段）
            logger.error(f"Failed to extract text from page {page_idx}: {e}")
            return None

    def _get_crop_rect(self, page: fitz.Page) -> Optional[fitz.Rect]:
        """返回显示坐标下的裁切矩形，全页使用默认范围。"""
        # 获取边距设置
        m_top = self.settings.document.margin_top or 0.0
        m_bottom = self.settings.document.margin_bottom or 0.0
        m_left = self.settings.document.margin_left or 0.0
        m_right = self.settings.document.margin_right or 0.0

        if not any((m_top, m_bottom, m_left, m_right)):
            return None

        w = page.rect.width
        h = page.rect.height
        x0 = w * m_left
        y0 = h * m_top
        x1 = w * (1.0 - m_right)
        y1 = h * (1.0 - m_bottom)

        # 安全检查
        if x0 >= x1 or y0 >= y1:
            return None

        return fitz.Rect(x0, y0, x1, y1)


# ============================================================================
# EPUB 解析器
# ============================================================================

class EPUBParser(BaseDocPipeline):
    """EPUB 文档解析器"""

    def __init__(self, file_path: Path, cache_path: Path, settings: Settings):
        super().__init__(file_path, cache_path, settings)
        self.book: epub.EpubBook = None

    def _load_metadata(self):
        """解析 EPUB 元数据和目录结构"""
        logger.info("Parsing EPUB metadata.")
        # 1. 读取 EPUB
        self.book = epub.read_epub(str(self.file_path))

        # 2. 尝试从 NCX/NAV 获取目录
        # 使用 helpers 中的统一解析器 (带 unquote 和路径规整)
        standardized_items = parse_epub_toc(self.book.toc)

        # 3. 兜底逻辑：如果目录为空，使用 Spine
        if not any(item["key"] for item in standardized_items):
            logger.warning("⚠️ EPUB TOC is empty. Falling back to Spine (linear reading order).")

            for item_id, linear in self.book.spine:
                item = self.book.get_item_with_id(item_id)

                if item:
                    if item.get_type() != ebooklib.ITEM_DOCUMENT:
                        continue

                    if 'nav' in (item.get_name() or "").lower():
                        continue

                    file_name = item.get_name()
                    standardized_items.append({
                        'level': 1,
                        'title': f"Section: {file_name}",
                        'key': file_name
                    })

        # 4. 统一处理核心策略
        use_bc = self.settings.processing.use_breadcrumb
        self.chapter_map = process_unified_toc(standardized_items, use_breadcrumb=use_bc)
        logger.info(f"✅ Metadata loaded. Chapter Map size: {len(self.chapter_map)}")

    def _iter_content_units(self):
        """按照 EPUB Spine 遍历，并解析 HTML 块级元素"""
        # 统计解析失败的 spine item，迭代结束后汇总告警一条，避免逐条日志被淹没
        failed_item_count = 0

        for item_id, linear in self.book.spine:
            item = self.book.get_item_with_id(item_id)

            if not item: continue
            if item.get_type() != ebooklib.ITEM_DOCUMENT: continue

            try:
                # 1. 解析 HTML
                raw_content = item.get_content()
                # 防御：部分 EPUB 中 item 存在但 content 为 None（EPUBRenderer 侧已证实），
                # 显式抛出以走下方统一的占位通道，而不是让 BeautifulSoup 行为不定
                if raw_content is None:
                    raise ValueError(f"{item_id} content is None")
                soup = BeautifulSoup(raw_content, 'html.parser')

                # 获取文件名作为 Key
                unit_key = item.get_name()

                # 2. 找到 Body
                root = soup.find('body') or soup

                has_blocks = False
                for block in iter_epub_blocks(root):
                    has_blocks = True
                    if block.name == "img":
                        alt = block.get("alt", "").strip()
                        text = f"[插图: {alt}]" if alt else ""
                    else:
                        text = block.get_text(separator=" ", strip=True)
                    yield unit_key, text, "text"
                if not has_blocks:
                    yield unit_key, "", "text"

            except Exception as e:
                logger.error(f"Failed to parse HTML structure for {item_id}: {e}")
                failed_item_count += 1
                # 不再静默丢章：注入一个显式占位段，让失败在 structure_map 及
                # markdown/PDF 成品的对应章节位置可见（EPUB 渲染器是原文替换式，
                # 占位文本不会出现在 EPUB 成品里，可见性靠 structure_map/日志/质检层）。
                # unit_key 必须用真实键 item.get_name()（文件名）而非 item_id：
                # BaseDocPipeline.run() 用 unit_key 查 chapter_map，其键正是
                # get_name()——用合成键必然 miss，章节切换与 _flush_buffer 不触发，
                # 占位文本会被错误并入前一章的 rolling buffer。
                # 失败标记只放在文本内容里，不污染 key。
                yield item.get_name(), (
                    f"[EPUB 章节解析失败 {item_id}: {e}] 本章原文未能提取，请检查源文件。"
                ), "text"

        if failed_item_count > 0:
            logger.error(f"⚠️ {failed_item_count} 个章节解析失败，占位段已注入")
