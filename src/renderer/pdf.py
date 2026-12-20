"""
PDF 渲染器
负责将 ContentSegment 列表渲染为 PDF 文件
直接从 SegmentList 获取信息，利用 toc_level 控制层级间距
"""
import re
from html import escape as _html_escape
from pathlib import Path
from typing import Iterable, List, Optional, Dict, Tuple
from urllib.parse import unquote, urlparse

from ..core.schema import Settings, SegmentList
from .markdown import MarkdownRenderer
from ..utils.logger import get_logger

# 渲染时允许加载的本地资源类型（图片 / 字体 / 样式）
_SAFE_RESOURCE_SUFFIXES = frozenset({
    '.png', '.jpg', '.jpeg', '.gif', '.webp', '.svg', '.bmp', '.tif', '.tiff',
    '.css', '.ttf', '.otf', '.woff', '.woff2',
})

# 译文来自 LLM 输出，其中的原始 HTML 会被 markdown2 原样透传进 WeasyPrint
_DANGEROUS_TAG_RE = re.compile(
    r'<(?=\s*/?\s*(?:script|iframe|object|embed|link|meta|base)\b)', re.IGNORECASE)
_FENCE_RE = re.compile(r'^\s{0,3}(```|~~~)')
_CODE_SPAN_RE = re.compile(r'(`+)(?:.+?)\1')


def _escape_dangerous_html(markdown_text: str) -> str:
    """转义代码块以外的危险原始 HTML 标签的 `<`，其余 Markdown 与注释原样保留。"""
    out = []
    fence = None
    for line in markdown_text.split('\n'):
        m = _FENCE_RE.match(line)
        if fence:
            if m and m.group(1) == fence:
                fence = None
            out.append(line)
            continue
        if m:
            fence = m.group(1)
            out.append(line)
            continue
        pieces, pos = [], 0
        for cm in _CODE_SPAN_RE.finditer(line):
            pieces.append(_DANGEROUS_TAG_RE.sub('&lt;', line[pos:cm.start()]))
            pieces.append(cm.group(0))
            pos = cm.end()
        pieces.append(_DANGEROUS_TAG_RE.sub('&lt;', line[pos:]))
        out.append(''.join(pieces))
    return '\n'.join(out)


def _make_safe_url_fetcher(base_dir: Path, css_path: Optional[Path] = None,
                           extra_dirs: Iterable[Path] = ()):
    """WeasyPrint url_fetcher：只放行允许目录内的图片/字体/样式文件与 data:image/。

    允许目录 = base_dir（PDF 输出目录）、css_path 所在目录、extra_dirs（页面图片目录）。
    网络地址与目录外的本地文件一律拒绝。
    """
    from weasyprint import default_url_fetcher

    roots = [Path(base_dir).resolve()]
    if css_path is not None:
        roots.append(Path(css_path).resolve().parent)
    roots.extend(Path(d).resolve() for d in extra_dirs)

    def fetcher(url, *args, **kwargs):
        if url.startswith('data:'):
            if url[5:].lower().startswith('image/'):
                return default_url_fetcher(url, *args, **kwargs)
            raise ValueError("拒绝加载非图片 data URL")
        parsed = urlparse(url)
        if parsed.scheme != 'file':
            raise ValueError(f"拒绝加载外部资源: {url[:200]}")
        target = Path(unquote(parsed.path)).resolve()
        if target.suffix.lower() not in _SAFE_RESOURCE_SUFFIXES:
            raise ValueError(f"拒绝加载非资源类文件: {target}")
        if not any(target.is_relative_to(root) for root in roots):
            raise ValueError(f"拒绝加载允许目录以外的文件: {target}")
        return default_url_fetcher(url, *args, **kwargs)

    return fetcher


class PDFRenderer:
    """
    PDF 渲染器

    职责：将 ContentSegment 列表转换为 PDF 文件
    - 直接从 SegmentList 读取 page_index, toc_level 等信息
    - 根据 toc_level 计算层级间距（h5 最近，h2 最远）
    - 页码标记显示在 blockquote 右上方外侧
    - 页码对于 markdown 是 h6，对 PDF 只渲染不进入章节信息
    """

    # 层级间距配置（单位：em）
    TOC_LEVEL_SPACING = {
        2: 0.20,  # h2 最远
        3: 0.15,
        4: 0.10,
        5: 0.05,  # h5 最近
    }

    def __init__(self, settings: Settings):
        self.settings = settings

        self.logger = get_logger(__name__)

        # CSS 文件路径（动态定位）
        self.css_path = self._locate_css_file()

    def _locate_css_file(self, version: str = "desktop") -> Optional[Path]:
        """定位 CSS 文件
        
        Args:
            version: 'desktop' 或 'mobile'，指定要使用的CSS版本
        """
        # 根据版本选择 CSS 文件名
        css_filename = "pdf_style.css" if version == "desktop" else "pdf_style_mobile.css"
        
        # 优先级：config/ -> assets/ -> 项目根目录
        candidates = [
            Path(__file__).parent.parent.parent / "config" / css_filename,  # 配置目录（推荐）
            Path(__file__).parent.parent.parent / "assets" / css_filename,
            Path(__file__).parent.parent.parent / css_filename,  # 项目根目录（向后兼容）
        ]

        for css_path in candidates:
            if css_path.exists():
                return css_path

        return None

    def render_to_file(self, segments: SegmentList, output_path: Path,
                       title: str = "Document", translated_title: str = "",
                       version: str = "desktop", generate_both: bool = False) -> List[Path]:
        """
        将片段列表渲染到 PDF 文件 (优化版，支持高阶 CSS 渲染)

        直接从 SegmentList 获取 page_index, toc_level 等信息，
        不再完全依赖 markdown 生成的内容

        Args:
            segments: 片段列表
            output_path: 输出路径（桌面版）
            title: 文档标题
            translated_title: 翻译后的标题
            version: 'desktop' 或 'mobile'
            generate_both: 是否同时生成桌面版和移动版

        Returns:
            实际成功生成的 PDF 路径列表（渲染失败的版本不在其中——调用方
            必须按此判断成败，内部异常已降级为日志不再上抛）
        """
        produced: List[Path] = []
        if generate_both:
            # 两个版本只有 CSS 不同：markdown 渲染 + markdown2 + 后处理正则
            # 预计算一次共享（此前每版本各跑一遍，全书 markdown 生成翻倍）。
            # 预计算失败则传 None，桌面版按原诊断路径重算并报告。
            shared_html: Optional[str] = None
            try:
                shared_html = self._build_html_body(segments, title, translated_title)
            except Exception:
                pass
            # 生成桌面版
            if self._render_single_version(segments, output_path, title, translated_title, "desktop", html_body=shared_html):
                produced.append(output_path)
            # 生成移动版
            mobile_path = output_path.parent / f"{output_path.stem}_mobile{output_path.suffix}"
            if self._render_single_version(segments, mobile_path, title, translated_title, "mobile", html_body=shared_html):
                produced.append(mobile_path)
        else:
            # 只生成指定版本
            if self._render_single_version(segments, output_path, title, translated_title, version):
                produced.append(output_path)
        return produced

    def _build_html_body(self, segments: SegmentList, title: str, translated_title: str) -> str:
        """把 SegmentList 渲染为 PDF 用的 html_body（版本无关的共享前半段）。"""
        import markdown2

        segment_metadata = self._build_segment_metadata(segments)
        md_renderer = MarkdownRenderer(self.settings)
        # PDF 的页码由 content-block 输出。章节标题和段尾分隔线放在块外。
        title_mode = md_renderer._detect_title_mode(segments)
        md_renderer.render_page_markers = False
        parts = [md_renderer.render_to_string([], title, translated_title)]
        for index, segment in enumerate(segments):
            parts.append(md_renderer._render_structure_elements(segment, title_mode))
            body = md_renderer._render_segment_content(segment)
            if body:
                parts.append(f"\n\n<!-- segment:{index} -->\n\n{body}\n\n<!-- /segment -->")
                parts.append(md_renderer.templates["section_separator"])
        clean_markdown = "".join(parts)
        html_body = markdown2.markdown(
            _escape_dangerous_html(clean_markdown),
            extras=[
                "fenced-code-blocks",
                "tables",
                "footnotes",
                "break-on-newline",
                "header-ids",
                "code-friendly",
                "cuddled-lists"
            ]
        )
        html_body = self._convert_blockquote_to_original(html_body)
        html_body = self._enhance_blockquotes_with_metadata(html_body, segment_metadata)
        html_body = self._add_heading_spacing(html_body, segment_metadata)
        return html_body

    def _render_single_version(self, segments: SegmentList, output_path: Path,
                              title: str, translated_title: str, version: str,
                              html_body: Optional[str] = None) -> bool:
        """
        渲染单个版本的 PDF

        Args:
            html_body: 预计算的共享 HTML 正文（generate_both 时由 render_to_file
                       传入，避免每版本重跑 markdown 全链路）；None 则自行构建

        Returns:
            是否成功生成（失败已内部记录日志并降级，不上抛）
        """
        # 动态加载指定版本的 CSS
        css_path = self._locate_css_file(version)
        if version == "mobile" and css_path is None:
            self.logger.warning("未找到 pdf_style_mobile.css，跳过移动版 PDF")
            return False
        version_label = "桌面版" if version == "desktop" else "移动版(iPhone)"

        try:
            # 1. 延迟导入依赖，确保环境缺失时不会直接崩溃
            from weasyprint import HTML, CSS
            from weasyprint.text.fonts import FontConfiguration

            # 2-5. 构建版本无关的 HTML 正文（可复用预计算结果）
            if html_body is None:
                html_body = self._build_html_body(segments, title, translated_title)

            # 6. 生成 HTML 模板（使用动态CSS路径）
            display_title = translated_title if translated_title else title
            html_content = self._create_html_template(html_body, display_title, title, css_path)

            # 调试：保存 HTML 到临时文件
            # debug_html_path = output_path.parent / f"{output_path.stem}_debug.html"
            # debug_html_path.write_text(html_content, encoding='utf-8')
            # self.logger.info(f"🔍 调试 HTML 已保存: {debug_html_path}")

            # 7. 准备 PDF 渲染环境
            output_path.parent.mkdir(parents=True, exist_ok=True)
            
            # 初始化字体配置
            font_config = FontConfiguration()
            
            # 注意：CSS 已经内嵌到 HTML 模板的 <style> 标签中
            # 不再通过 stylesheets 参数重复传递，避免双重应用导致渲染冲突
            # 这是导致"拖动后才显示文字"问题的可能原因之一
            stylesheets = []

            if css_path and css_path.exists():
                self.logger.info(f"🎨 [{version_label}] CSS 样式已内嵌到 HTML: {css_path.name}")
            else:
                self.logger.warning(f"⚠️ [{version_label}] 未找到 CSS 样式表，PDF 将使用默认样式")

            # 8. 渲染 PDF
            # base_url 设为输出目录或项目根目录，确保图片相对路径解析正确
            # presentational_hints=False 避免 HTML 属性与 CSS 冲突
            # 重要：禁用 optimize_size 的 'fonts' 选项，避免中文字体子集化导致乱码
            image_dirs = {Path(seg.image_path).parent for seg in segments
                          if getattr(seg, 'image_path', None)}
            url_fetcher = _make_safe_url_fetcher(output_path.parent, css_path, image_dirs)
            HTML(string=html_content, base_url=str(output_path.parent),
                 url_fetcher=url_fetcher).write_pdf(
                output_path,
                stylesheets=stylesheets,
                font_config=font_config,
                presentational_hints=False,  # 减少样式冲突
                optimize_size=('images',)  # 仅优化图片，保留完整字体
            )

            self.logger.info(f"✅ [{version_label}] PDF 已成功生成: {output_path}")
            return True

        except ImportError as e:
            lib_name = str(e).split("'")[-2] if "'" in str(e) else "weasyprint/markdown2"
            self.logger.error(f"⚠️ PDF 导出跳过: 缺少 Python 依赖库 - {lib_name}")
            self.logger.error("💡 请运行: pip install weasyprint markdown2")
            self.logger.error("📄 降级处理: 仅生成 Markdown 文件")
            return False

        except Exception as e:
            error_msg = str(e)
            # 针对 WeasyPrint 常见的系统底层库缺失报错进行诊断
            if any(lib in error_msg for lib in ["libgobject", "cairo", "pango", "gdk-pixbuf"]):
                self.logger.error("⚠️ PDF 导出跳过: 缺少必要的系统底层库 (Pango/Cairo)")
                self.logger.error("💡 macOS 请运行: brew install cairo pango gdk-pixbuf libffi")
                self.logger.error("💡 提示: conda 环境需带 DYLD_FALLBACK_LIBRARY_PATH=/opt/homebrew/lib 运行")
                self.logger.error("💡 Ubuntu 请运行: apt-get install libpango1.0-dev libcairo2-dev")
            else:
                self.logger.error(f"⚠️ PDF 导出失败: {error_msg}")
            self.logger.error("📄 降级处理: 仅生成 Markdown 文件")
            return False

    def _build_segment_metadata(self, segments: SegmentList) -> Dict[int, Dict]:
        """
        从 SegmentList 构建元数据映射
        
        Returns:
            {segment_index: {
                'page_index': int,
                'toc_level': int,
                'is_new_chapter': bool,
                'chapter_title': str
            }}
        """
        metadata = {}
        for i, segment in enumerate(segments):
            metadata[i] = {
                'page_index': segment.page_index,
                'toc_level': segment.toc_level or 0,
                'is_new_chapter': segment.is_new_chapter,
                'chapter_title': segment.chapter_title or '',
                'segment_id': segment.segment_id
            }
        return metadata

    def _extract_page_numbers_and_clean(self, markdown_content: str):
        """
        从 markdown 内容中提取页码信息并清理标记
        
        Returns:
            (clean_markdown, page_map): 清理后的 markdown 和页码映射
            page_map: {marker_index: page_number}
        """
        import re
        
        page_map = {}
        marker_index = 0
        
        # 查找所有页码标记
        page_pattern = r'\n*#{6}\s*---\s*原文第\s*(\d+)\s*页\s*---\s*\n*'
        
        def replace_with_marker(match):
            nonlocal marker_index
            page_num = match.group(1)
            page_map[marker_index] = page_num
            # self.logger.info(f"📍 找到页码标记: 第 {page_num} 页 (索引 {marker_index})")
            marker_index += 1
            return f'\n\n<!-- PAGE_MARKER_{marker_index - 1} -->\n\n'
        
        # 替换页码标记为注释标记
        clean_markdown = re.sub(page_pattern, replace_with_marker, markdown_content)
        
        self.logger.info(f"📊 总共提取了 {len(page_map)} 个页码标记")
        
        # 清理 Segment 标记
        segment_pattern = r"🔖\s*\*\*Segment\s+\d+\*\*(?: \(Image\))?.*"
        clean_markdown = re.sub(segment_pattern, "", clean_markdown)
        
        # 清理多余的连续空行
        clean_markdown = re.sub(r'\n{3,}', '\n\n', clean_markdown)
        
        return clean_markdown, page_map

    def _convert_blockquote_to_original(self, html: str) -> str:
        """替换外层引用容器，保留原文中的段落、标题、列表和嵌套引用。"""
        if "<blockquote" not in html:
            return html
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(html, "html.parser")
        for quote in reversed(soup.find_all("blockquote")):
            if quote.find_parent("blockquote"):
                continue
            quote.insert_before(soup.new_tag("hr", attrs={"class": "bilingual-separator"}))
            quote.name = "div"
            quote["class"] = [*quote.get("class", []), "original"]
        return str(soup)

    def _enhance_blockquotes_with_metadata(self, html_body: str, segment_metadata: Dict[int, Dict]) -> str:
        """用段索引绑定正文、来源页码和页眉，保留段内的 Markdown 分隔线。"""
        show_pages = MarkdownRenderer(self.settings).render_page_markers

        def wrap_segment(match):
            meta = segment_metadata[int(match.group(1))]
            page = meta["page_index"]
            marker = ""
            if show_pages and page is not None:
                marker = f'<span class="page-marker">P{page + 1}</span>'
            title = _html_escape(meta["chapter_title"])
            return (
                '<div class="content-block">'
                f'<div class="chapter-title" style="string-set: chapter content(); display:none;">{title}</div>'
                '<span class="decor" aria-hidden="true"></span>'
                f'{marker}{match.group(2)}</div>'
            )

        return re.sub(r"<!-- segment:(\d+) -->(.*?)<!-- /segment -->",
                      wrap_segment, html_body, flags=re.DOTALL)

    def _add_heading_spacing(self, html_body: str, segment_metadata: Dict[int, Dict]) -> str:
        """
        根据 toc_level 为标题元素添加间距样式
        h5 最近 (0.05em), h4 (0.10em), h3 (0.15em), h2 最远 (0.20em)
        """
        # 为 h2-h5 标题添加 data-toc-level 属性和对应的间距
        for level in range(2, 6):
            spacing = self.TOC_LEVEL_SPACING.get(level, 0.10)
            # 匹配 <h2>, <h3>, <h4>, <h5> 标签
            pattern = rf'<h{level}(\s[^>]*)?>|<h{level}>'
            
            def add_spacing_attr(match):
                tag = match.group(0)
                if 'data-toc-spacing' in tag:
                    return tag
                if tag == f'<h{level}>':
                    return f'<h{level} data-toc-level="{level}" style="margin-top: {spacing}em;">'
                else:
                    # 已有属性的情况
                    return tag.replace(f'<h{level}', f'<h{level} data-toc-level="{level}" style="margin-top: {spacing}em;"')
            
            html_body = re.sub(pattern, add_spacing_attr, html_body)
        
        return html_body

    def _create_html_template(self, html_body: str, translated_title: str, original_title: str, 
                             css_path: Optional[Path] = None) -> str:
        """强化版模板：嵌入完整CSS样式，确保与test_final.html一致"""
        # 读取CSS文件内容
        css_content = ""
        css_file = css_path if css_path else self.css_path
        if css_file and css_file.exists():
            css_content = css_file.read_text(encoding='utf-8')
        
        display_title = f"{translated_title} - {original_title}" if translated_title != original_title else translated_title
        
        # Add fallback CSS for running headers if not present in css_content
        running_header_css = """
        /* Running header: use the last .chapter-title element's string for header */
        .chapter-title { string-set: chapter content(); display: none; }
        @page {
            @top-center {
                content: string(chapter);
                font-size: 12px;
                color: #333333;
            }
        }
        """

        # Avoid duplicating rules if css already contains 'string-set' or '@top-center'
        if 'string-set' not in css_content and '@top-center' not in css_content:
            css_content = css_content + '\n' + running_header_css

        return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="UTF-8">
    <title>{_html_escape(display_title)}</title>
    <style>
        {css_content}
    </style>
</head>
<body>
    <div class="main-content">
        {html_body}
    </div>
</body>
</html>"""

    def render_to_string(self, segments: SegmentList, title: str = "Document", 
                         translated_title: str = "") -> str:
        """
        生成清理后的 Markdown 字符串（用于调试）

        Args:
            segments: 要渲染的片段列表
            title: 原始文档标题
            translated_title: 翻译后的文档标题

        Returns:
            清理后的 Markdown 字符串
        """
        md_renderer = MarkdownRenderer(self.settings)
        markdown_content = md_renderer.render_to_string(segments, title, translated_title)
        clean_markdown, _ = self._extract_page_numbers_and_clean(markdown_content)
        return clean_markdown
