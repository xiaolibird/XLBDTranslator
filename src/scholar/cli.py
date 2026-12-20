# -*- coding: utf-8 -*-
"""
Scholar Digest CLI 实现
从 scholar_main.py 下沉而来：argparse 构建 + 各子命令的执行逻辑。
scholar_main.py 只留薄入口（import + main() 转发），保持历史命令行调用方式不变。
"""
import sys
import json
import argparse
from pathlib import Path
from datetime import date, timedelta
import traceback

from src.utils.notify import notify
from src.scholar.paths import repo_path
from src.scholar.schema import ScholarSettings  # noqa: F401  re-export 兼容（run_digest 等签名仍用）
from src.scholar.settings import load_scholar_settings
from src.scholar.workflow import ScholarWorkflow
from src.utils.logger import logger


def _parse_month_range(args):
    """从 --month YYYY-MM 或 --since/--until YYYY-MM-DD 解析 [start,end]（含端点）。无则 None。"""
    month = getattr(args, 'month', None)
    since = getattr(args, 'since', None)
    until = getattr(args, 'until', None)
    if month:
        y, m = [int(x) for x in month.split('-')[:2]]
        start = date(y, m, 1)
        end = date(y + (m == 12), (m % 12) + 1, 1) - timedelta(days=1)
        return (start, end)
    if since or until:
        start = date.fromisoformat(since) if since else date(2000, 1, 1)
        end = date.fromisoformat(until) if until else date.today()
        return (start, end)
    return None


def add_digest_arguments(parser):
    """digest 子命令的参数定义。

    digest 子命令与「无子命令」的旧格式兼容参数完全重复，抽成单函数两处复用
    （main() 里 digest_parser 与 legacy_parser 各调用一次），避免定义漂移。
    """
    # 配置文件
    parser.add_argument('--config', type=str, default='config/scholar.env', help='配置文件路径')

    # 邮件获取参数
    parser.add_argument('--days', type=int, default=None, help='获取最近 N 天的邮件')
    parser.add_argument('--max-emails', type=int, default=None, help='最大处理邮件数量')
    parser.add_argument('--all', action='store_true', help='获取所有历史邮件')
    parser.add_argument('--month', type=str, default=None, help='按月回填 YYYY-MM（Gmail/PubMed/arXiv 都按此月区间检索）')
    parser.add_argument('--since', type=str, default=None, help='起始日期 YYYY-MM-DD（区间回填）')
    parser.add_argument('--until', type=str, default=None, help='结束日期 YYYY-MM-DD（区间回填）')

    # LLM 参数
    parser.add_argument('--provider', type=str, default=None,
                         choices=['gemini', 'deepseek', 'ollama', 'claude-agent', 'openai-compatible'],
                         help='LLM 提供商（覆盖配置文件）')
    parser.add_argument('--model', type=str, default=None, help='LLM 模型名称（覆盖配置文件）')

    # 处理参数
    parser.add_argument('--batch-size', type=int, default=None, help='LLM 批量处理大小')
    parser.add_argument('--filter-mode', type=str, default=None,
                         choices=['llm', 'keyword'],
                         help='白名单过滤模式：llm=LLM相关性裁决（默认），keyword=关键词匹配')
    parser.add_argument('--no-translate', action='store_true', help='不翻译摘要')
    parser.add_argument('--no-summary', action='store_true',
                         help='翻译已关时也跳过 LLM 批处理步骤（不产出独立总结，仅省关键词/相关度/优先级评分）')
    parser.add_argument('--no-mark-read', action='store_true', help='不标记邮件为已读')
    parser.add_argument('--external', action='store_true', help='启用 PubMed/arXiv 外部检索来源')
    parser.add_argument('--no-external', action='store_true', help='禁用 PubMed/arXiv 外部检索来源')
    parser.add_argument('--frontier-radar', action='store_true', help='启用医学顶刊与医学信息学前沿雷达（Step 2.3）')
    parser.add_argument('--no-frontier-radar', action='store_true', help='禁用前沿雷达（Step 2.3）')
    parser.add_argument('--frontier-groups', type=str, default=None,
                        help='覆盖前沿雷达关注刊群（逗号分隔，如 big4_flagship,med_informatics_top20）')
    parser.add_argument('--zotero', action='store_true', help='digest 后写入 Zotero 并生成 pandoc 札记（需 Zotero 在线）')
    parser.add_argument('--no-zotero', action='store_true', help='禁用 Zotero 联动')
    parser.add_argument('--close-read', action='store_true', help='对高优先级 top-N 做全文精读（句级三色联想）')
    parser.add_argument('--overwrite-notes', action='store_true',
                        help='目标月度札记已存在时允许整篇覆盖（默认拒绝，防止 --month 重跑静默抹掉历史札记；'
                             '覆盖前自动把旧 md/references/sidecar/docx 备份到 .digest_overwrite_backup/）')

    # 输出参数
    parser.add_argument('--output-dir', type=str, default=None, help='输出目录路径')
    parser.add_argument('--export-csv', action='store_true', help='额外导出 CSV 格式')

    # 调试参数
    parser.add_argument('--debug', action='store_true', help='启用调试模式')
    parser.add_argument('--dry-run', action='store_true', help='仅获取和解析邮件')
    return parser


def preflight_existing_note(workflow, month_range):
    """开跑前预检：本次 run 会不会整篇覆盖一份已存在的月度札记？会则返回那份路径，否则 None。

    条件：会写札记（zotero_enabled）∧ 显式 `--month/--since/--until` 区间 ∧ 未加 `--overwrite-notes`
    ∧ 目标四件套任一已存在。写盘时的护栏（workflow._step_sync_zotero）照样会拒绝，但那时
    Gmail/PubMed 抓取、LLM 过滤与翻译已经跑完，白烧一轮额度——预检省的是这一轮。
    只在显式区间时预检：常规 `--days` 跑写的是日期戳文件名，同日重跑到了写盘护栏同样会被拒绝
    （加 --overwrite-notes 才覆盖），但 digest 主产出（json/md/_stats）那时已完整落盘，
    不该为此把整个 run 在开跑前中止。
    """
    if not (workflow.settings.processing.zotero_enabled and month_range
            and not workflow.allow_note_overwrite):
        return None
    from .notes import note_file_paths
    from pathlib import Path as _P
    paths = note_file_paths(_P(workflow.settings.processing.notes_dir), workflow.planned_note_stem())
    if any(p.exists() for p in paths.values()):
        return paths["md"]
    return None


def run_digest(args, settings):
    """运行论文提取和摘要流程"""
    # 命令行参数覆盖配置
    if args.all:
        settings.processing.days_to_fetch = 0
        settings.processing.max_emails = 0 # 0 在客户端中表示不限制
        logger.info("模式切换: 获取历史上所有的邮件")

    if args.days is not None:
        settings.processing.days_to_fetch = args.days
    if args.max_emails is not None:
        settings.processing.max_emails = args.max_emails
    if args.batch_size is not None:
        settings.processing.batch_size = args.batch_size
    if getattr(args, 'provider', None):
        settings.llm.provider = args.provider
        # 切换到 DeepSeek 时若模型仍是 gemini 默认值，则换用 DeepSeek 默认模型
        if args.provider != 'gemini' and settings.llm.model.startswith('gemini'):
            settings.llm.model = 'deepseek-v4-flash'
            logger.info("提供商切换为 {}，默认模型: deepseek-v4-flash".format(args.provider))
    if getattr(args, 'model', None):
        settings.llm.model = args.model
    if args.no_translate:
        settings.processing.translate_abstracts = False
    if args.no_summary:
        settings.processing.generate_summary = False
    if args.no_mark_read:
        settings.processing.auto_mark_read = False
    if args.output_dir:
        settings.processing.output_dir = Path(args.output_dir)
    if args.debug:
        settings.log_level = "DEBUG"
    if getattr(args, 'filter_mode', None):
        settings.processing.filter_mode = args.filter_mode

    # 外部检索来源开关（--external / --no-external 覆盖配置）
    if getattr(args, 'external', False):
        settings.processing.external_sources_enabled = True
    if getattr(args, 'no_external', False):
        settings.processing.external_sources_enabled = False

    # 前沿雷达开关与刊群（--frontier-radar / --no-frontier-radar / --frontier-groups 覆盖配置）
    if getattr(args, 'frontier_radar', False):
        settings.processing.frontier_radar_enabled = True
    if getattr(args, 'no_frontier_radar', False):
        settings.processing.frontier_radar_enabled = False
    frontier_groups_raw = getattr(args, 'frontier_groups', None)
    if frontier_groups_raw is not None:
        parsed_groups = [g.strip() for g in str(frontier_groups_raw).split(',') if g.strip()]
        if parsed_groups:
            settings.processing.frontier_radar_groups = parsed_groups

    # Zotero 联动开关（--zotero / --no-zotero 覆盖配置）
    if getattr(args, 'zotero', False):
        settings.processing.zotero_enabled = True
    if getattr(args, 'no_zotero', False):
        settings.processing.zotero_enabled = False

    # 全文精读开关
    if getattr(args, 'close_read', False):
        settings.processing.closeread_enabled = True

    # 黑白名单词表来自配置链路：schema 默认值 <- env (PROCESSING__WHITELIST/BLACKLIST)
    # <- CLI。不再在这里硬编码覆盖（曾导致 env 配置静默失效）。

    # Dry run 不发任何 LLM 调用，过滤强制回退关键词模式，且跳过外部网络检索与写库/标已读
    if args.dry_run:
        if settings.processing.filter_mode == 'llm':
            settings.processing.filter_mode = 'keyword'
            logger.info("Dry Run 模式：过滤模式回退为 keyword（不调用 LLM）")
        settings.processing.external_sources_enabled = False
        settings.processing.frontier_radar_enabled = False
        settings.processing.zotero_enabled = False
        settings.processing.translate_abstracts = False
        settings.processing.generate_summary = False
        settings.processing.auto_mark_read = False
        logger.info("Dry Run 模式：跳过 PubMed/arXiv 外部检索、前沿雷达与 Zotero 写库（不发网络请求）")
        logger.info("Dry Run 模式：仅获取和解析邮件")

    # 打印启动信息
    logger.info("=" * 60)
    logger.info("Scholar Digest 启动")
    logger.info("=" * 60)
    logger.info("  获取天数: {}".format(settings.processing.days_to_fetch))
    logger.info("  最大邮件数: {}".format(settings.processing.max_emails))
    logger.info("  批次大小: {}".format(settings.processing.batch_size))
    logger.info("  过滤模式: {} (黑名单 {} 词 / 白名单 {} 词)".format(
        settings.processing.filter_mode,
        len(settings.processing.blacklist),
        len(settings.processing.whitelist)
    ))
    logger.info("  外部检索: {} (PubMed/arXiv)".format('是' if settings.processing.external_sources_enabled else '否'))
    logger.info("  前沿雷达: {}".format(
        '是 ({})'.format(','.join(getattr(settings.processing, 'frontier_radar_groups', []) or []))
        if getattr(settings.processing, 'frontier_radar_enabled', False) else '否'
    ))
    logger.info("  Zotero 联动: {}".format('是（写库+citekey+札记）' if settings.processing.zotero_enabled else '否'))
    logger.info("  翻译摘要: {}".format('是' if settings.processing.translate_abstracts else '否'))
    # 名不副实提醒：该开关不产出独立总结内容，只决定是否仍跑 LLM 批处理步骤
    # （关键词/相关度/优先级评分）——见 ProcessingSettings.generate_summary 注释。
    logger.info("  LLM 批处理步骤（无独立总结）: {}".format('是' if settings.processing.generate_summary else '否'))
    logger.info("  自动已读: {}".format('是' if settings.processing.auto_mark_read else '否'))
    logger.info("  输出目录: {}".format(settings.processing.output_dir))

    # 检查 API 密钥（按提供商区分；llm.api_key 是 Gemini 专用字段）
    if settings.processing.translate_abstracts or settings.processing.generate_summary:
        if settings.llm.provider.lower() == 'gemini' and not settings.llm.api_key:
            logger.error("需要 LLM API 密钥进行翻译和摘要")
            logger.error("   请在配置文件中设置 LLM__GEMINI_API_KEY 或使用 --no-translate --no-summary")
            sys.exit(1)
        # deepseek / openai-compatible 的密钥校验交给 workflow._create_llm_client
        #（支持回退复用 config/config.env 的 API__OPENAI_API_KEY）

    # 按月/区间回填：显式日期区间，且默认不标已读历史邮件
    month_range = _parse_month_range(args)
    if month_range and not args.no_mark_read:
        settings.processing.auto_mark_read = False
        logger.info("回填模式：日期区间 {} ~ {}，自动关闭标已读".format(
            month_range[0], month_range[1]))

    # 创建并执行工作流
    workflow = ScholarWorkflow(settings)
    workflow.date_range = month_range
    workflow.allow_note_overwrite = bool(getattr(args, 'overwrite_notes', False))
    blocked = preflight_existing_note(workflow, month_range)
    if blocked is not None:
        logger.error("⛔ 目标月度札记已存在：{}".format(blocked))
        logger.error("   `digest --month` 会用本次抓到的论文集合**整篇重造**它，原有精读句/人工修订会永久丢失"
                     "（output/ 不在 git 内）。确要重造请加 --overwrite-notes（覆盖前自动备份旧四件套）；"
                     "只想补漏抓的论文请改用 scripts/ingest_notes.py。本次未执行任何抓取。")
        sys.exit(1)
    output = workflow.execute()

    # 额外导出 CSV
    if args.export_csv:
        csv_path = workflow.export_to_csv()
        logger.info("CSV 已导出: {}".format(csv_path))

    # 打印完成信息
    logger.info("=" * 60)
    logger.info("Scholar Digest 完成!")
    logger.info("   处理邮件: {}".format(output.total_emails))
    logger.info("   提取论文: {}".format(output.total_papers))

    # 显示优先级最高的 5 篇论文
    if output.segments:
        logger.info("\n🔥 本次 Top 5 论文 (按优先级排序):")
        # 确保 workflow 已经排过序了；已在库的跨周重复推送（♻️）不占 Top 5 名额
        sorted_papers = sorted(output.segments, key=lambda x: x.priority_score, reverse=True)
        fresh_papers = [s for s in sorted_papers if not s.in_library]
        if len(fresh_papers) < len(sorted_papers):
            logger.info("  ♻️ {} 篇已在库（跨周重复推送），不参与 Top 5".format(
                len(sorted_papers) - len(fresh_papers)))
        for i, seg in enumerate(fresh_papers[:5], 1):
            logger.info("  {}. [{:.2f}] {}".format(
                i, seg.priority_score, seg.metadata.title[:80] + ("..." if len(seg.metadata.title) > 80 else "")
            ))
            logger.info("      理由: {}".format(seg.metadata.priority_reason or "N/A"))
            if seg.metadata.citation_count:
                logger.info("      引用数: {}".format(seg.metadata.citation_count))

    logger.info("\n   领域分布:")
    for field, count in sorted(output.fields_distribution.items(), key=lambda x: -x[1])[:5]:
        logger.info("     - {}: {}".format(field, count))
    logger.info("=" * 60)

    return output


def run_deep_research(args, settings):
    """运行 Deep Research 生成论文绪论"""
    from src.scholar.deep_research import DeepResearchClient

    # 加载论文数据
    papers_file = Path(args.papers_file)
    if not papers_file.exists():
        logger.error("论文文件不存在: {}".format(papers_file))
        sys.exit(1)

    with open(papers_file, 'r', encoding='utf-8') as f:
        data = json.load(f)

    # 转换为 PaperSegment 对象（反序列化下沉到 schema.PaperSegment.from_digest_json）
    from src.scholar.schema import PaperSegment
    segments = []
    for seg_data in data.get('segments', []):
        try:
            segments.append(PaperSegment.from_digest_json(seg_data))
        except Exception as e:
            logger.warning("跳过无效论文数据: {}".format(str(e)))
            continue

    logger.info("从 {} 加载了 {} 篇论文".format(papers_file, len(segments)))

    # 运行 Deep Research
    client = DeepResearchClient(settings)
    try:
        result = client.generate_thesis_introduction(
            papers=segments,
            research_topic=args.topic,
            target_words=args.target_words,
            save_output=True
        )
    finally:
        client.close()

    if result.get('success'):
        logger.info("\n" + "=" * 60)
        logger.info("SUCCESS! 论文绪论已生成")
        logger.info("输出文件: {}".format(result.get('output_file')))
        logger.info("=" * 60)
    else:
        logger.error("生成失败: {}".format(result.get('error')))
        sys.exit(1)


def run_zotero_sync(args, settings):
    """独立 Zotero 联动：读已有 digest JSON → 写库 → 回查 citekey → 生成 pandoc 札记。

    用于「cron 无人值守出 digest，人在时再交互式推 Zotero」的分离流程。
    """
    from src.scholar.schema import DigestOutput
    from src.scholar.zotero_sync import sync_segments_to_zotero
    from src.scholar.notes import write_notes, auto_shot_kwargs

    proc = settings.processing
    if args.base_url:
        proc.zotero_base_url = args.base_url
    if args.notes_dir:
        proc.notes_dir = Path(args.notes_dir)
    if args.no_pdf:
        proc.zotero_attach_pdf = False
    if args.no_enrich:
        proc.zotero_enrich_crossref = False
    if args.collection:
        proc.zotero_collection = args.collection

    input_path = Path(args.input)
    if not input_path.exists():
        logger.error("digest JSON 不存在: {}".format(input_path))
        sys.exit(1)

    output = DigestOutput.load_from_file(input_path)
    segments = output.segments
    logger.info("从 {} 加载 {} 篇入选论文".format(input_path, len(segments)))
    if not segments:
        logger.warning("无论文可同步，退出")
        return

    if args.translation_server is not None:
        proc.zotero_translation_server_url = args.translation_server
    if getattr(args, 'close_read', False):
        proc.closeread_enabled = True

    email = proc.zotero_email or proc.external_email or ""
    results = sync_segments_to_zotero(
        segments,
        base_url=proc.zotero_base_url,
        email=email,
        attach_pdf=proc.zotero_attach_pdf,
        enrich_crossref=proc.zotero_enrich_crossref,
        require_collection=proc.zotero_collection,
        write_to_zotero=not args.notes_only,
        translation_server_url=proc.zotero_translation_server_url,
    )
    citekeys = {pid: r.citekey for pid, r in results.items()}

    # 全文精读（高优先级 top-N）
    if proc.closeread_enabled:
        from src.scholar.closereading import close_read_segments
        from src.scholar.llm_client import LLMClient
        llm_client = LLMClient(settings.llm)
        try:
            close_read_segments(
                segments, proc.research_interests, llm_client,
                top_n=proc.closeread_top_n, email=email,
                model=(settings.llm.closeread_model or settings.llm.model),
                deep=proc.closeread_deep, max_chars=proc.closeread_max_chars,
                max_chunks=proc.closeread_max_chunks,
                tail_max_chars=getattr(proc, "closeread_tail_max_chars", 0),
                tail_max_chunks=getattr(proc, "closeread_tail_max_chunks", 4),
                extra_routes=getattr(proc, "fulltext_extra_routes", False),
                route_delay=getattr(proc, "fulltext_route_delay", 0.0),
                extra_max_per_batch=getattr(proc, "fulltext_extra_max_per_batch", 80),
                host_breaker_failures=getattr(proc, "fulltext_host_breaker_failures", 3),
            )
        finally:
            llm_client.close()

    # 聚合札记：一个时间窗一篇，文件名取 digest 输入名
    summary = write_notes(
        segments, citekeys, out_dir=proc.notes_dir,
        instruction=proc.notes_instruction,
        digest_title="Scholar Digest — {}".format(input_path.stem),
        filename=input_path.stem,
        emit_docx=proc.notes_emit_docx,
        cjk_font=proc.notes_docx_cjk_font,
        **auto_shot_kwargs(segments, settings.llm),     # 精读时落盘的 PDF → 原文截图
    )

    saved = sum(1 for r in results.values() if r.saved)
    unfiled = sum(1 for r in results.values() if r.saved and not r.filed)
    resolved = sum(1 for r in results.values() if r.citekey)
    oa_hit = sum(1 for r in results.values() if r.pdf_url)
    logger.info("=" * 60)
    # 「写库」按**条目在不在库里**算，归类失败单独说——否则会出现「写库 0 篇 / citekey 1 篇」
    # 这种自相矛盾的行（citekey 解析得出来恰恰证明条目在库里），而看见「写库 0 篇」的人
    # 最自然的下一步是重跑，重跑会写出重复条目（2026-09-04 第 5 轮终审 CONFIRMED）。
    logger.info("Zotero 联动完成: 写库 {} 篇{} / citekey {} 篇 / OA 命中 {} 篇".format(
        saved, "（其中 {} 篇未归类，需在 Zotero 里手动拖）".format(unfiled) if unfiled else "",
        resolved, oa_hit))
    logger.info("聚合札记: {}".format(summary.get("note_path")))
    logger.info("references.json: {}".format(summary.get("references_json")))
    logger.info("=" * 60)


def main():
    """主函数，协调整个 Scholar Digest 流程"""
    try:
        # 创建主解析器
        parser = argparse.ArgumentParser(
            description="Scholar Digest - Google Scholar 邮件论文摘要工具",
            formatter_class=argparse.RawDescriptionHelpFormatter,
        )

        # 创建子命令
        subparsers = parser.add_subparsers(dest='command', help='可用命令')

        # ========== digest 命令 ==========
        digest_parser = subparsers.add_parser(
            'digest',
            help='提取论文并生成摘要',
            formatter_class=argparse.RawDescriptionHelpFormatter,
            epilog="""
示例用法:
    python scholar_main.py digest                       # 使用默认配置
    python scholar_main.py digest --days 14             # 获取最近14天的邮件
    python scholar_main.py digest --all                 # 获取所有历史邮件
    python scholar_main.py digest --no-translate        # 不翻译摘要
            """
        )
        add_digest_arguments(digest_parser)

        # ========== deep-research 命令 ==========
        dr_parser = subparsers.add_parser(
            'deep-research',
            help='使用 Deep Research 生成论文绪论',
            formatter_class=argparse.RawDescriptionHelpFormatter,
            epilog="""
示例用法:
    python scholar_main.py deep-research --papers output/digest.json
    python scholar_main.py deep-research --papers output/digest.json --topic "EHR and GNN"
    python scholar_main.py deep-research --papers output/digest.json --target-words 20000
            """
        )

        dr_parser.add_argument('--config', type=str, default='config/scholar.env', help='配置文件路径')
        dr_parser.add_argument('--papers', dest='papers_file', type=str, required=True, help='论文 JSON 文件路径')
        dr_parser.add_argument('--topic', type=str, default=None,
                                help='研究主题；留空时从 config/research_profile.yaml 的研究方向派生')
        dr_parser.add_argument('--target-words', type=int, default=15000, help='目标字数')
        dr_parser.add_argument('--debug', action='store_true', help='启用调试模式')

        # ========== zotero 命令 ==========
        zt_parser = subparsers.add_parser(
            'zotero',
            help='把已有 digest 写入 Zotero 并生成 pandoc 札记',
            formatter_class=argparse.RawDescriptionHelpFormatter,
            epilog="""
示例用法:
    python scholar_main.py zotero --input output/scholar_digest/<run_id>.json
    # 先用 cron 无人值守出 digest，人在（Zotero 开着）时再执行本命令推送
            """
        )
        zt_parser.add_argument('--config', type=str, default='config/scholar.env', help='配置文件路径')
        zt_parser.add_argument('--input', type=str, required=True, help='digest 输出的 JSON 文件路径')
        zt_parser.add_argument('--base-url', type=str, default=None, help='Zotero 连接器地址（默认 http://localhost:23119）')
        zt_parser.add_argument('--notes-dir', type=str, default=None, help='札记输出目录')
        zt_parser.add_argument('--collection', type=str, default=None, help='防呆：要求 Zotero 里选中同名分类才写入（如 P4）')
        zt_parser.add_argument('--no-pdf', action='store_true', help='不解析/附加 OA PDF')
        zt_parser.add_argument('--no-enrich', action='store_true', help='不做 Crossref 元数据增强')
        zt_parser.add_argument('--notes-only', action='store_true', help='只重生成聚合札记（不写 Zotero，仅读 BBT 解析 citekey）')
        zt_parser.add_argument('--translation-server', type=str, default=None,
                               help='Zotero translation-server 地址（如 http://localhost:1969），交它做权威解析')
        zt_parser.add_argument('--close-read', action='store_true',
                               help='对高优先级 top-N 做全文精读（下 PDF 抽全文 → 强模型 → 句级三色联想）')
        zt_parser.add_argument('--debug', action='store_true', help='启用调试模式')

        # 解析参数：无参数或首个非 -h/--help 参数不是已知子命令时，交由 legacy_parser 解析
        subcommands = {'digest', 'deep-research', 'zotero'}
        argv = sys.argv[1:]
        first_arg = next((a for a in argv if a not in ('-h', '--help')), None)
        if argv and (first_arg is None or first_arg in subcommands):
            args = parser.parse_args(argv)
        else:
            # 为了向后兼容，解析旧格式的参数（与 digest 子命令共用 add_digest_arguments）
            legacy_parser = argparse.ArgumentParser()
            add_digest_arguments(legacy_parser)
            args = legacy_parser.parse_args(argv)
            args.command = 'digest'

        # 加载配置（F1 收敛：加载/锚定统一走 load_scholar_settings，契约见其 docstring）。
        # patch_gemini=False 是硬约束：digest 主链路历史上不打 gemini→deepseek 迁移补丁
        # （provider 切换走 --provider 参数），统一 loader 时不得静默改变这一行为。
        settings = load_scholar_settings(args.config, patch_gemini=False)

        # 设置调试日志
        if args.debug:
            import logging
            logging.basicConfig(level=logging.DEBUG)
            logger.remove()
            logger.add(sys.stderr, level="DEBUG")

        # 执行对应命令
        if args.command == 'digest':
            run_digest(args, settings)
        elif args.command == 'deep-research':
            run_deep_research(args, settings)
        elif args.command == 'zotero':
            run_zotero_sync(args, settings)
        else:
            parser.print_help()
            sys.exit(1)

    except FileNotFoundError as e:
        logger.error("文件未找到: {}".format(e))
        logger.error("   请确保 Gmail API 凭据文件存在")
        notify("Scholar digest 失败", "文件未找到（疑似 Gmail 凭据/TCC）：{}".format(str(e)[:200]))
        sys.exit(1)
    except Exception as e:
        logger.critical("发生错误: {}".format(e))
        traceback.print_exc()
        notify("Scholar digest 失败", "{}: {}".format(type(e).__name__, str(e)[:200]))
        sys.exit(1)
    finally:
        logger.info("系统关闭。")
