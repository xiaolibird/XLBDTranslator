"""
文档加载器 (DocumentLoader)
统一入口，负责根据文件类型选择合适的解析器并管理缓存
"""
import json
import os
import shutil
from collections import Counter
from datetime import datetime
from pathlib import Path

from ..core.schema import ContentSegment, Settings, SegmentList
from ..core.exceptions import DocumentFormatError, TranslationError
from .formats import PDFParser, EPUBParser
from ..utils.logger import get_logger

logger = get_logger(__name__)

MARGINS = ("margin_top", "margin_bottom", "margin_left", "margin_right")


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    try:
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


class DocumentLoader:
    """加载文档结构，保留可复用的译文及其预翻译状态。"""

    def __init__(self, settings: Settings):
        self.settings = settings
        self.pretranslated_ids: set[int] = set()
        self.reparsed = False

    def _parse_params(self) -> dict:
        doc = getattr(self.settings, "document", None)
        processing = self.settings.processing
        start, end = getattr(doc, "page_range", None) or (None, None)
        toc = getattr(doc, "custom_toc_path", None)
        return {
            "start_page": start,
            "end_page": end,
            **{key: getattr(doc, key, None) for key in MARGINS},
            "use_vision": processing.use_vision_mode,
            "max_chunk_size": processing.max_chunk_size,
            "custom_toc_path": str(toc) if toc else None,
            "use_breadcrumb": processing.use_breadcrumb,
            "use_toc_hierarchy": getattr(processing, "use_toc_hierarchy", getattr(doc, "use_toc_hierarchy", None)),
            "toc_mode": getattr(processing, "toc_mode", getattr(doc, "toc_mode", None)),
        }

    def _read_cache(self, path: Path) -> SegmentList:
        self.pretranslated_ids.clear()
        if not path.exists():
            return []
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(raw, list) or not raw:
                raise ValueError("结构缓存必须是非空列表")
            segments = [ContentSegment(**item) for item in raw]
            self.pretranslated_ids.update(
                seg.segment_id for seg, item in zip(segments, raw) if item.get("pretranslated")
            )
            return segments
        except (ValueError, TypeError) as exc:
            backup = path.with_name(f"{path.name}.corrupt-{datetime.now():%Y%m%d_%H%M%S}")
            os.replace(path, backup)
            logger.error(f"结构缓存损坏（{exc}），已备份至 {backup}，将重新解析")
            return []

    def _restore_translations(self, old: SegmentList, segments: SegmentList) -> int:
        """优先按段号和原文匹配。段号变化时只迁移两侧都唯一的原文。"""
        previous_drafts = self.pretranslated_ids.copy()
        self.pretranslated_ids.clear()
        old_counts = Counter(seg.original_text for seg in old)
        new_counts = Counter(seg.original_text for seg in segments)
        exact = {(seg.segment_id, seg.original_text): seg for seg in old if seg.is_translated}
        unique = {text: seg for (_, text), seg in exact.items()
                  if text and old_counts[text] == new_counts[text] == 1}
        migrated_ids: set[int] = set()
        for seg in segments:
            source = exact.get((seg.segment_id, seg.original_text)) or unique.get(seg.original_text)
            if not source or seg.content_type != source.content_type:
                continue
            # 视觉段原文均为空，需核对实际页码和裁切图。
            if seg.content_type == "image" and (
                seg.page_index != source.page_index or seg.image_path != source.image_path
            ):
                continue
            seg.translated_text = source.translated_text
            migrated_ids.add(source.segment_id)
            if source.segment_id in previous_drafts:
                self.pretranslated_ids.add(seg.segment_id)
        return len({seg.segment_id for seg in old if seg.is_translated} - migrated_ids)

    def save_structure_map(self, path: Path, segments: SegmentList) -> None:
        if not segments:
            raise TranslationError("文档解析失败，未生成任何内容片段")
        data = [seg.model_dump() for seg in segments]
        if self.pretranslated_ids:
            for item in data:
                if item["segment_id"] in self.pretranslated_ids:
                    item["pretranslated"] = True
        _write_json(path, data)

    def load_document(self, file_path: Path, cache_path: Path) -> SegmentList:
        """读取与解析参数一致的结构缓存，或重解析后原子保存。"""
        self.reparsed = False
        old = self._read_cache(cache_path)
        params = self._parse_params()
        meta_path = cache_path.with_name("structure_meta.json")
        if old and self.settings.processing.enable_cache:
            try:
                if not meta_path.exists() or json.loads(meta_path.read_text(encoding="utf-8")) == params:
                    logger.info(f"从结构缓存加载 {len(old)} 个片段")
                    return old
            except ValueError as exc:
                logger.warning(f"解析参数文件损坏，将重新解析: {exc}")

        ext = file_path.suffix.lower()
        parser_type = {".pdf": PDFParser, ".epub": EPUBParser}.get(ext)
        if parser_type is None:
            raise DocumentFormatError(f"Unsupported file format: {ext}")

        # PDF 解析器在缓存文件旁按页码复用图片，不同裁切区域需分开存放。
        directory = cache_path.parent
        if ext == ".pdf" and params["use_vision"]:
            crop = "_".join(str(params[key] or 0) for key in MARGINS)
            directory = directory / f"vision_{crop}"
        directory.mkdir(parents=True, exist_ok=True)
        # 传临时路径：既为解析器提供图片目录，也防止解析器在校验前覆写正式缓存。
        tmp = directory / (cache_path.name + ".tmp")
        try:
            segments = parser_type(file_path, tmp, self.settings).run()
        finally:
            tmp.unlink(missing_ok=True)
        if old and segments:
            unmigrated = self._restore_translations(old, segments)
            if unmigrated and cache_path.exists():
                backup = cache_path.with_name(f"{cache_path.name}.bak-{datetime.now():%Y%m%d_%H%M%S}")
                shutil.copy2(cache_path, backup)
                logger.warning(f"重解析有 {unmigrated} 条旧译文无法自动迁移，已备份旧缓存至 {backup}")
        self.save_structure_map(cache_path, segments)
        _write_json(meta_path, params)
        self.reparsed = True
        return segments


# 便捷函数
def load_document_structure(
    file_path: Path,
    cache_path: Path,
    settings: Settings
) -> SegmentList:
    """
    加载文档结构的便捷函数

    Args:
        file_path: 文档路径
        cache_path: 缓存路径
        settings: 设置

    Returns:
        ContentSegment 列表
    """
    loader = DocumentLoader(settings)
    return loader.load_document(file_path, cache_path)
