# -*- coding: utf-8 -*-
"""测试目录共享的隔离与限速夹具。"""
import pytest


@pytest.fixture(autouse=True)
def _isolate_repo_overrides(monkeypatch, tmp_path_factory):
    """把人工裁决的来源关进 tmp——**任何**测试文件里的 _global_pass 都不得读仓库那份真文件。

    生产行为不改（仓库 config 与 notes_dir 取并集是有意设计，见 _read_override_files），
    这里只是把仓库那一侧的路径指向一个不存在的文件。不隔离的话，往
    config/dedup_overrides.json 里加一条涉及 title:a / doi:10.1/aaa 之类通用键的真实裁决，
    就会让不相干的用例变红或变绿；test_notes_index.test_override_transitivity_and_bad_file_is_tolerated
    的「文件损坏」分支尤其名不副实——tmp 里的损坏文件被跳过后，仓库那份仍被正常读入，
    测的根本不是「唯一来源损坏」。

    ⚠️ 必须放在 conftest.py 而不是某个测试文件里：update_index → _global_pass →
    _read_override_files 这条链在 test_vault.py 与 test_pdf_ingest.py 里同样会走，
    只在 test_notes_index.py 加 autouse fixture 等于只护住了三分之一（实测毒化仓库文件后
    test_vault.py 有 3 个用例变红）。

    import 放在函数体内：这份 conftest 对整个 test/ 目录生效，模块级导入
    src.scholar.notes_index 会让所有测试文件（含与 scholar 无关的翻译链路）都被迫
    在收集期加载它。
    """
    from src.scholar import notes_index as ni
    monkeypatch.setattr(
        ni, "REPO_OVERRIDES_PATH",
        tmp_path_factory.mktemp("no_repo_overrides") / ni.DEDUP_OVERRIDES_JSON)


@pytest.fixture(autouse=True)
def _reset_host_breaker():
    """fulltext.HOST_BREAKER / EPMC_BREAKER 是进程级状态（2026-09-05 四通道默认打开的配套熔断）。
    任何用 403/429 桩的测试都可能把某个宿主跳闸，下一条测试就会拿到合成 429 而不触网——
    顺序依赖型的假红/假绿。每条用例前后复位；PMCID 缓存也一并清空（R2-1.3）。"""
    try:
        from src.scholar import fulltext as _ft
        _ft.HOST_BREAKER.reset()
        _ft.HOST_BREAKER.failures = 3
        _ft.EPMC_BREAKER.reset()
        _ft.EPMC_BREAKER.failures = 3
        _ft.reset_pmcid_cache()
    except Exception:
        pass
    yield
    try:
        from src.scholar import fulltext as _ft
        _ft.HOST_BREAKER.reset()
        _ft.HOST_BREAKER.failures = 3
        _ft.EPMC_BREAKER.reset()
        _ft.EPMC_BREAKER.failures = 3
        _ft.reset_pmcid_cache()
    except Exception:
        pass


@pytest.fixture(autouse=True)
def _no_confirm_start_date(monkeypatch):
    """入库确认起点（thresholds.CONFIRM_START_DATE）是生产开关；测试夹具日期早于它，默认关掉。
    需要测起点行为的用例自己 monkeypatch 回来。"""
    from src.scholar import thresholds as TH
    monkeypatch.setattr(TH, "CONFIRM_START_DATE", None, raising=False)


@pytest.fixture(autouse=True)
def _fast_crossref(monkeypatch):
    """Crossref 进程级节流/退避在测试里归零（公共池 1 req/s 的等待在单测里纯烧时间）。

    节流行为本身由 test_crossref.py 的 test_crossref_paces_requests 用 fake clock 显式
    验证（那里会自行把 _CR_MIN_INTERVAL 设回 1.1）。
    """
    from src.scholar import crossref as _cr
    monkeypatch.setattr(_cr, "_CR_MIN_INTERVAL", 0.0)
    monkeypatch.setattr(_cr, "_CR_BACKOFF", 0.0)


@pytest.fixture(autouse=True)
def _fast_fulltext_polite(monkeypatch):
    """全文请求默认免等待，显式传入的 sleep 仍能记录完整退避序列。"""
    from src.scholar import fulltext
    # first_delay 在定义时已绑定，脚本也会直接导入 polite_get。
    monkeypatch.setitem(fulltext.polite_get.__kwdefaults__, "sleep", lambda delay: None)


@pytest.fixture
def bilingual_settings(tmp_path):
    from src.core.schema import (APISettings, FileSettings, LoggingSettings,
                                 ProcessingSettings, Settings)

    return Settings.model_construct(
        api=APISettings(),
        files=FileSettings.model_construct(output_base_dir=tmp_path),
        processing=ProcessingSettings.model_construct(retain_original=True),
        logging=LoggingSettings(),
    )
