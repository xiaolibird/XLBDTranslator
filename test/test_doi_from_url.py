# -*- coding: utf-8 -*-
"""doi_from_url：出版商 URL 直取 DOI 的规则表。

用例全部取自全库 996 条 URL 含 DOI 条目的真实形态（2026-11-30 盘点），规则对全库
回验过：930/946 与联网补全写进索引的 DOI 一致，剩余 16 条属「两侧各说各话但都真」
（预印本 vs 正刊 DOI、版本差异）或索引自身错误——那些不是抽取规则的错。
"""
import pytest

from src.scholar.doi_from_url import doi_from_url


@pytest.mark.parametrize("url, want", [
    # doi.org 短链（原 _extract_doi_from_url 唯一认的形态）
    ("https://doi.org/10.1038/s41746-026-02861-6", "10.1038/s41746-026-02861-6"),
    ("https://dx.doi.org/10.1093/jamia/ocaa343", "10.1093/jamia/ocaa343"),
    # Springer：article / content-pdf；_reference.pdf 是 Nature 系引用导出
    ("https://link.springer.com/article/10.1007/s10618-020-00724-6", "10.1007/s10618-020-00724-6"),
    ("https://link.springer.com/content/pdf/10.1007/s44443-026-00632-7_reference.pdf",
     "10.1007/s44443-026-00632-7"),
    # Springer 整书 PDF 带 #page= 章节锚：条目是章、URL 是书，不取（身份不同）
    ("https://link.springer.com/content/pdf/10.1007/978-981-16-2275-5.pdf#page=480", None),
    # BMC / SpringerOpen 子域
    ("https://bmcmedinformdecismak.biomedcentral.com/articles/10.1186/s12911-021-01742-0",
     "10.1186/s12911-021-01742-0"),
    ("https://journalofbigdata.springeropen.com/articles/10.1186/s40537-023-00719-2",
     "10.1186/s40537-023-00719-2"),
    # OUP：站内文章 id 甚至「id+文章号重复」追加在 DOI 后
    ("https://academic.oup.com/jamia/advance-article-abstract/doi/10.1093/jamia/ocaa343/6140019",
     "10.1093/jamia/ocaa343"),
    ("https://academic.oup.com/bioinformatics/advance-article-pdf/doi/10.1093/bioinformatics/btad301/50425559/btad301",
     "10.1093/bioinformatics/btad301"),
    # OUP 期刊托管 Karger DOI：同样三段截断
    ("https://academic.oup.com/nef/advance-article-pdf/doi/10.1159/nef/adtag014/73133442/2026-6-30",
     "10.1159/nef/adtag014"),
    # ACM：正常 DOI 取，10.5555 替代键不取（另有正式 DOI，采它会裂成两个身份）
    ("https://dl.acm.org/doi/abs/10.1145/3450439.3451855", "10.1145/3450439.3451855"),
    ("https://dl.acm.org/doi/abs/10.5555/3535850.3536051", None),
    # ovid / lww：`~` 后是杂志 slug
    ("https://journals.lww.com/shockjournal/abstract/10.1097/shk.0000000000002921~phenotyping-sepsis-at-emergency-department",
     "10.1097/shk.0000000000002921"),
    ("https://www.ovid.com/jnls/ajom/fulltext/10.4103/ajom.ajom_121_26~cystatin-c-as-a-predictive-biomarker",
     "10.4103/ajom.ajom_121_26"),
    # frontiers / medrxiv / degruyter：渲染尾巴
    ("https://www.frontiersin.org/journals/cardiovascular-medicine/articles/10.3389/fcvm.2024.1399138/pdf",
     "10.3389/fcvm.2024.1399138"),
    ("https://www.medrxiv.org/content/10.1101/2022.12.23.22283912.full.pdf", "10.1101/2022.12.23.22283912"),
    ("https://www.degruyter.com/document/doi/10.1515/cclm-2021-1194/html", "10.1515/cclm-2021-1194"),
    # 查询串里的 DOI（PLOS / tandfonline 的 needAccess）
    ("https://journals.plos.org/plosone/article?id=10.1371/journal.pone.0257992",
     "10.1371/journal.pone.0257992"),
    ("https://www.tandfonline.com/doi/pdf/10.1080/0886022X.2022.2151468?needAccess=true&role=button",
     "10.1080/0886022x.2022.2151468"),
    # .short 渲染尾巴（SPIE / Project Euclid）
    ("https://www.spiedigitallibrary.org/conference-proceedings-of-spie/11792/117920C/x/doi/10.1117/12.2590704.short",
     "10.1117/12.2590704"),
    # Karger：内部 id + 标题 slug
    ("https://karger.com/bpu/article-abstract/doi/10.1159/bpu/abpag007/954375/Differences-in-pediatric-continuous-renal",
     "10.1159/bpu/abpag007"),
    # MIT Press：两段 DOI + 站内 id
    ("https://direct.mit.edu/tacl/article/doi/10.1162/TACL.a.612/135721", "10.1162/tacl.a.612"),
    # 站点未收录 / 无 DOI 形态 / 空值：一律 None（联网路径兜底）
    ("https://example.org/article/10.1234/foo", None),
    ("https://arxiv.org/abs/2611.30951", None),
    ("https://www.nature.com/articles/s41746-026-02861-6", None),   # nature 路径不含 DOI 前缀
    ("", None),
    (None, None),
    # 无 scheme
    ("doi.org/10.1038/s41746-026-02861-6", "10.1038/s41746-026-02861-6"),
])
def test_doi_from_url(url, want):
    assert doi_from_url(url) == want


# ---------------- R1 敌意审：编码边界与 doi.org 的归一 ----------------

@pytest.mark.parametrize("url, want", [
    # 编码的保留字符属于 DOI 内容：先捕获原始形态、只解码捕获值（不截成半截）
    ("https://doi.org/10.1234/foo%3Fbar", "10.1234/foo?bar"),
    ("https://doi.org/10.1234/foo%23bar", "10.1234/foo#bar"),
    ("https://doi.org/10.1234/foo%3Dbar", "10.1234/foo=bar"),
    # doi.org 的 path 是完整标识符：DOI suffix 合法地以 .pdf 结尾，不裁
    ("https://doi.org/10.1234/foo.pdf", "10.1234/foo.pdf"),
    # doi.org 上的 10.5555 合法保留（替代键排除只针对 dl.acm.org 的已知形态）
    ("https://doi.org/10.5555/only-registered-identity", "10.5555/only-registered-identity"),
])
def test_doi_from_url_encoding_and_doi_org(url, want):
    assert doi_from_url(url) == want
