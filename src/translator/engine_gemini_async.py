# -*- coding: utf-8 -*-
"""在线程池中调用 Gemini 翻译器，支持异步文本与视觉批次。"""
import asyncio
from typing import List, Dict, Any, Optional
from concurrent.futures import ThreadPoolExecutor

from ..core.schema import ContentSegment, SegmentList, contains_failed_marker
from .base import BaseAsyncTranslator
from .engine_common import _reraise_if_provider_fatal
from .engine_gemini import GeminiTranslator, _ResponseValidationError
from ..utils.logger import get_logger

logger = get_logger(__name__)


class AsyncGeminiTranslator(BaseAsyncTranslator):
    """异步 Gemini 翻译客户端，支持并发批量翻译。
    
    继承自 BaseAsyncTranslator，实现 Gemini 的异步翻译逻辑。
    支持上下文管理器自动资源清理。
    """

    def __init__(self, base_translator: GeminiTranslator):
        """
        Args:
            base_translator: 基础的 GeminiTranslator 实例，用于复用配置和同步方法
        """
        # 调用父类构造函数
        super().__init__(base_translator)
        
        # 从 settings 获取线程池大小，默认 10
        max_workers = getattr(base_translator.settings.processing, 'async_max_workers', 10)
        self.executor = ThreadPoolExecutor(max_workers=max_workers)
        
        # 从 settings 获取视觉 API 信号量，默认 3
        self.vision_semaphore_limit = getattr(base_translator.settings.processing, 'vision_max_concurrent', 3)
        
        logger.debug(f"🔧 AsyncGeminiTranslator initialized: workers={max_workers}, vision_sem={self.vision_semaphore_limit}")

    async def __aenter__(self):
        """异步上下文管理器入口"""
        return self
    
    async def __aexit__(self, exc_type, exc_val, exc_tb):
        """异步上下文管理器退出，自动清理资源"""
        self.cleanup()
        return False
    
    def __enter__(self):
        """同步上下文管理器入口（兼容性）"""
        return self
    
    def __exit__(self, exc_type, exc_val, exc_tb):
        """同步上下文管理器退出"""
        self.cleanup()
        return False
    
    def __del__(self):
        """析构函数，确保资源清理"""
        try:
            if hasattr(self, 'executor') and self.executor is not None:
                self.cleanup()
        except Exception:
            pass
    
    async def translate_text_batch_async(
        self,
        segments: SegmentList,
        context: str,
        glossary: Optional[Dict[str, str]] = None
    ) -> List[str]:
        """在线程池中复用同步文本翻译的提示词、重试和响应解析。"""
        if not segments:
            return []

        loop = asyncio.get_running_loop()
        if hasattr(self.base, "_translate_text_batch"):
            return await loop.run_in_executor(
                self.executor, self.base._translate_text_batch, segments, context, glossary
            )

        # 仅提供原始生成接口的客户端沿用空响应失败标记。
        try:
            return await loop.run_in_executor(
                self.executor, GeminiTranslator._translate_text_batch, self.base, segments, context, glossary
            )
        except _ResponseValidationError:
            return ["[Failed: Empty Gemini response candidates/parts]"] * len(segments)

    async def translate_vision_batch_async(
        self,
        segments: SegmentList,
        context: str,
        glossary: Optional[Dict[str, str]] = None
    ) -> List[str]:
        """
        异步批量翻译包含图像的segment
        
        使用信号量限制并发数，避免触发 Gemini 速率限制
        """
        if not segments:
            return []
        
        logger.info(f"🖼️ 使用异步模式翻译 {len(segments)} 个视觉段（并发限制: {self.vision_semaphore_limit}）...")
        
        # 创建信号量，限制并发视觉 API 调用数（从配置读取）
        semaphore = asyncio.Semaphore(self.vision_semaphore_limit)
        
        # 创建翻译任务
        tasks = []
        for seg in segments:
            if seg.content_type == "image" and seg.image_path:
                task = self._call_vision_api_async(
                    seg.image_path,
                    context,
                    semaphore,
                    glossary=glossary
                )
            else:
                # 文本降级处理
                task = self._translate_text_fallback_async(seg, context, glossary)
            
            tasks.append(task)
        
        # 等待所有翻译完成
        results = await asyncio.gather(*tasks, return_exceptions=True)
        
        # 处理异常结果
        final_results = []
        for i, result in enumerate(results):
            if isinstance(result, Exception):
                _reraise_if_provider_fatal(result)
                logger.error(f"❌ 视觉翻译失败 (segment {segments[i].segment_id}): {result}")
                final_results.append(f"[Failed: {str(result)}]")
            else:
                final_results.append(result)
        
        logger.info(f"✅ 异步视觉翻译完成")
        return final_results

    async def _call_vision_api_async(
        self,
        img_path: str,
        context: str,
        semaphore: asyncio.Semaphore,
        retry_count: int = 0,
        glossary: Optional[Dict[str, str]] = None
    ) -> str:
        """异步调用视觉 API，使用信号量限制并发。

        retry_count 缺省 0：`base._call_vision_api` 内部已有
        `_VISION_TRANSIENT_RETRIES=2`（3 次尝试 + 指数退避）的完整重试，此前外层再
        默认包 2 次（对失败标记/异常各自重试）会嵌套放大成最坏 3×3=9 次真实 API
        调用，且两层各打一遍"尝试 X/3"日志、排查时相互冒充——同步路径与
        OpenAI-compatible 异步路径都是单层 3 次。保留循环机制（失败标记检测/
        provider 级错误立即上抛），只把外层预算归零对齐单层语义；调用方仍可显式
        传 retry_count 恢复外层重试。"""

        async with semaphore:  # 限制并发数
            # 获取当前事件循环（安全方式）
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = asyncio.get_event_loop()

            # 在线程池中执行 I/O 绑定的图像处理
            def _process_vision():
                # 直接调用基础翻译器的视觉API方法
                return self.base._call_vision_api(img_path, context, glossary)
            
            # 重试逻辑
            last_error: Any = None
            for attempt in range(retry_count + 1):
                try:
                    result = await loop.run_in_executor(self.executor, _process_vision)

                    # base._call_vision_api 把瞬态失败吞成 "[Failed: ...]" 字符串正常返回：
                    # 不检查返回值的话第一次失败就被当成功 return，except 分支的重试
                    # 永不可达（死代码）。把失败标记也算一次失败才能真正用上重试预算。
                    if contains_failed_marker(result):
                        last_error = result
                        if attempt < retry_count:
                            msg = str(result).lower()
                            wait_time = min(60, 2 ** (attempt + 2)) if ("429" in msg or "resource_exhausted" in msg or "rate limit" in msg) else (2 ** attempt)
                            logger.warning(f"⚠️ 视觉 API 返回失败标记（尝试 {attempt + 1}/{retry_count + 1}），{wait_time}s 后重试: {img_path}")
                            await asyncio.sleep(wait_time)
                        else:
                            logger.error(f"❌ 视觉 API 失败，已用尽所有重试: {img_path}")
                        continue

                    await asyncio.sleep(self.settings.processing.vision_rate_limit_delay)

                    if attempt > 0:
                        logger.info(f"✅ 视觉 API 重试成功（第 {attempt + 1} 次尝试）: {img_path}")

                    return result

                except Exception as e:
                    # hard/soft 的 provider 级错误已由 base 层 _reraise_if_provider_fatal
                    # 上抛至此：hard 重试必然复现，soft 必须交回退链计数切换，
                    # 都不该在这里空转重试，立即传导给上层。
                    from .fallback import classify_fatal
                    if classify_fatal(e) is not None:
                        raise
                    last_error = e
                    if attempt < retry_count:
                        wait_time = 2 ** attempt
                        logger.warning(f"⚠️ 视觉 API 失败（尝试 {attempt + 1}/{retry_count + 1}），{wait_time}s 后重试: {img_path}")
                        await asyncio.sleep(wait_time)
                    else:
                        logger.error(f"❌ 视觉 API 失败，已用尽所有重试: {img_path}")

            # 失败标记字符串直接透传（保留底层错误细节），异常则统一包一层
            if isinstance(last_error, str):
                return last_error
            return f"[Failed: {str(last_error)}]"

    async def _translate_text_fallback_async(
        self,
        segment: ContentSegment,
        context: str,
        glossary: Optional[Dict[str, str]]
    ) -> str:
        """异步文本降级处理"""
        # 获取当前事件循环（安全方式）
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = asyncio.get_event_loop()
        
        def _sync_fallback():
            results = self.base._translate_text_batch(
                [segment],
                context,
                glossary
            )
            return results[0] if results else "[Fallback Failed]"
        
        return await loop.run_in_executor(self.executor, _sync_fallback)

    def cleanup(self):
        """清理资源"""
        if hasattr(self, 'executor') and self.executor is not None:
            try:
                self.executor.shutdown(wait=True)
                self.executor = None  # 标记为已清理
                logger.info("🧹 异步翻译器已清理资源")
            except Exception as e:
                logger.debug(f"清理 executor 时出现警告: {e}")
