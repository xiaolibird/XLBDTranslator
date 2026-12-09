# -*- coding: utf-8 -*-
"""多源检索连接器、滚雪球、去重、期刊白名单与出版商 URL 解析测试（全离线）。"""
import json
from datetime import date

import httpx
import pytest
import yaml

from src.scholar import academic_search as AS
from src.scholar.doi_from_url import doi_from_url
from src.scholar.journal_screen import JournalScreener
from src.scholar.paths import repo_path
from src.scholar.schema import ScholarSettings
import scripts.search_pubs as sp


def test_europepmc_search_and_preprints_filter():
    seen_queries = []

    def handler(req):
        q = req.url.params.get("query", "")
        seen_queries.append(q)
        payload = {
            "nextCursorMark": "c1",
            "resultList": {
                "result": [
                    {
                        "title": "Informative missingness in digital health cohorts.",
                        "source": "PPR",
                        "doi": "10.1101/2026.01.01.0001",
                        "authorString": "Alice Smith, Bob Jones",
                        "abstractText": "<p>Preprint abstract.</p>",
                        "firstPublicationDate": "2026-02-10",
                        "citedByCount": 3,
                    }
                ]
            },
        }
        return httpx.Response(200, json=payload)

    cli = AS.AcademicSearchClient()
    cli._client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        items = cli.search_europepmc(
            "missingness EHR", max_results=5,
            date_range=(date(2026, 1, 1), date(2026, 3, 1)),
            preprints_only=True,
        )
    finally:
        cli._client.close()

    assert len(items) == 1
    assert "SRC:PPR" in seen_queries[0]
    assert "FIRST_PDATE:[2026-01-01 TO 2026-03-01]" in seen_queries[0]
    assert items[0]["is_preprint"] is True
    assert items[0]["source"] == "europepmc_preprint"
    assert items[0]["abstract"] == "Preprint abstract."
    assert items[0]["doi"] == "10.1101/2026.01.01.0001"


def test_openalex_search_reconstructs_abstract_and_concepts():
    seen_params = {}

    def handler(req):
        seen_params.update(dict(req.url.params))
        return httpx.Response(200, json={
            "results": [
                {
                    "id": "https://openalex.org/W12345",
                    "title": "Foundation models in intensive care",
                    "abstract_inverted_index": {"Missing": [0], "data": [1], "matter.": [2]},
                    "authorships": [{"author": {"display_name": "Ada Lovelace"}}],
                    "ids": {"doi": "https://doi.org/10.1056/NEJMoa0001", "pmid": "https://pubmed.ncbi.nlm.nih.gov/999"},
                    "primary_location": {"source": {"display_name": "NEJM", "issn": ["0028-4793", "1533-4406"]}},
                    "publication_date": "2026-01-15",
                    "cited_by_count": 42,
                    "topics": [{"display_name": "Artificial Intelligence"}],
                    "type": "article",
                    "open_access": {"oa_url": "https://example.org/oa"},
                }
            ]
        })

    cli = AS.AcademicSearchClient(email="test@example.org")
    cli._client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        items = cli.search_openalex(
            "foundation models", max_results=5, min_citations=10, oa_only=True,
            issns=["0028-4793"], sort="cited",
        )
    finally:
        cli._client.close()

    assert len(items) == 1
    assert items[0]["abstract"] == "Missing data matter."
    assert items[0]["pmid"] == "999"
    assert items[0]["concepts"] == ["Artificial Intelligence"]
    assert items[0]["citation_count"] == 42
    assert "cited_by_count:>9" in seen_params["filter"]
    assert "is_oa:true" in seen_params["filter"]
    assert "0028-4793" in seen_params["filter"]


def test_s2_search_and_snowball_with_openalex_and_s2_fallback():
    def handler(req):
        url = str(req.url)
        if "/paper/search" in url:
            return httpx.Response(200, json={
                "data": [{
                    "paperId": "s2-1",
                    "externalIds": {"DOI": "10.1000/s2.1", "ArXiv": "2601.00001"},
                    "title": "S2 Paper Title",
                    "abstract": None,
                    "tldr": {"text": "Concise TLDR summary."},
                    "authors": [{"name": "Lin X"}],
                    "publicationDate": "2026-02-01",
                    "venue": "NeurIPS",
                    "citationCount": 11,
                }]
            })
        if "api.openalex.org/works/https://doi.org/10.1000/seed" in url:
            return httpx.Response(200, json={
                "id": "https://openalex.org/W100",
                "referenced_works": ["https://openalex.org/W1"],
            })
        if "openalex:W1" in url:
            return httpx.Response(200, json={
                "results": [{"id": "https://openalex.org/W1", "title": "Cited Ref Work", "doi": "10.1/ref1"}]
            })
        if "cites:W100" in url:
            return httpx.Response(200, json={
                "results": [{"id": "https://openalex.org/W2", "title": "Forward Citing Work", "doi": "10.1/cite1"}]
            })
        # trigger S2 fallback for 10.1000/s2fallback
        if "api.openalex.org" in url:
            return httpx.Response(404, json={})
        if "/references" in url:
            return httpx.Response(200, json={"data": [{"citedPaper": {"title": "S2 Fallback Ref", "externalIds": {"DOI": "10.1/fref"}}}]})
        if "/citations" in url:
            return httpx.Response(200, json={"data": [{"citingPaper": {"title": "S2 Fallback Cite", "externalIds": {"DOI": "10.1/fcite"}}}]})
        return httpx.Response(404, json={})

    cli = AS.AcademicSearchClient()
    cli._client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        s2_items = cli.search_s2("clinical AI", max_results=5)
        assert s2_items[0]["abstract"] == "Concise TLDR summary."

        snow_oa = cli.snowball_citations("10.1000/seed", direction="both", max_results=10)
        assert {x["relation"] for x in snow_oa} == {"reference", "citation"}

        snow_s2 = cli.snowball_citations("10.1000/s2fallback", direction="both", max_results=10)
        assert {x["relation"] for x in snow_s2} == {"reference", "citation"}
    finally:
        cli._client.close()


def test_cross_source_deduplicate_items_merges_richest_fields():
    items = [
        {"source": "arxiv", "title": "Cross-Site Transportability", "doi": "https://doi.org/10.1000/ABC", "abstract": "short", "citation_count": 2},
        {"source": "pubmed", "title": "Cross-Site Transportability", "doi": "10.1000/abc", "abstract": "much richer structured abstract", "pmid": "123", "citation_count": 5, "mesh_terms": ["ICU"]},
        {"source": "openalex", "title": "Cross site transportability!", "doi": None, "abstract": "mid", "citation_count": 12, "concepts": ["Missing Data"]},
    ]
    deduped = AS.deduplicate_items(items)
    assert len(deduped) == 1
    row = deduped[0]
    assert set(row["sources"]) == {"arxiv", "pubmed", "openalex"}
    assert row["abstract"] == "much richer structured abstract"
    assert row["pmid"] == "123"
    assert row["citation_count"] == 12
    assert row["mesh_terms"] == ["ICU"]
    assert row["concepts"] == ["Missing Data"]


def test_venue_lists_big4_issns_complete_and_unique():
    raw = repo_path("config/venue_lists.yaml").read_text(encoding="utf-8")
    data = yaml.safe_load(raw)
    issns = data["white"]["issn"]
    # Big-4 print + online ISSNs all present
    for expected in (
        "0028-4793", "1533-4406",  # NEJM
        "0140-6736", "1474-547X",  # Lancet
        "0098-7484", "1538-3598",  # JAMA
        "0959-8138", "1756-1833",  # BMJ
        "2836-9386", "2589-7500", "2574-3805", "2632-1009",  # AI/digital sisters
    ):
        assert expected in issns
    # Ensure no duplicate ISSN keys in YAML lines
    seen = set()
    in_white_issn = False
    for line in raw.splitlines():
        if line.strip().startswith("#"):
            continue
        if line.strip() == "issn:" and "white:" in raw[:raw.index(line)]:
            in_white_issn = True
            continue
        if in_white_issn and line.startswith("  name_regex:"):
            break
        if in_white_issn and '": ' in line:
            key = line.split('"', 2)[1]
            assert key not in seen, "Duplicate ISSN in venue_lists.yaml: " + key
            seen.add(key)


@pytest.mark.parametrize("url, want", [
    ("https://www.thelancet.com/journals/lancet/article/PIIS0140-6736(24)00001-1/fulltext", None),  # PII without 10.x -> None
    ("https://www.bmj.com/content/384/bmj-2024-012345", None),  # no 10.x in URL -> None
    ("https://evidence.nejm.org/doi/full/10.1056/EVIDoa2400001", "10.1056/evidoa2400001"),
    ("https://jamanetwork.com/journals/jama/fullarticle/10.1001/jama.2024.1234/pdf", "10.1001/jama.2024.1234"),
])
def test_doi_from_url_big4_hosts(url, want):
    assert doi_from_url(url) == want


def test_journal_screen_slug_results_and_flags(tmp_path, monkeypatch):
    s = ScholarSettings()
    s.processing.output_dir = tmp_path / "out"
    screener = JournalScreener(tmp_path / "screen", s)

    monkeypatch.setattr(
        AS.AcademicSearchClient, "search_pubmed",
        lambda self, *a, **kw: [
            {"title": "AI mortality trial", "abstract": "x", "pub_types": ["Journal Article"]},
            {"title": "MRI brain segmentation", "abstract": "x", "pub_types": ["Journal Article"]},
            {"title": "Reply to AI trial", "abstract": "x", "pub_types": ["Letter", "Comment"]},
        ],
    )
    res = screener.search_and_blacklist(
        "The Lancet", (date(2026, 1, 1), date(2026, 2, 1)),
        prefilter_blacklist=True, exclude_non_research=True,
    )
    assert res["non_research_excluded"] == 1
    assert len(res["kept"]) == 1
    saved = screener.save_search_results(res)
    assert saved.name == "search_results_the_lancet.json"
    loaded = screener.load_search_results("The Lancet")
    assert loaded["journal"] == "The Lancet"


def test_search_pubs_retracted_marker_and_snowball(tmp_path, monkeypatch, capsys):
    idx_file = tmp_path / "literature_index.json"
    idx_file.write_text(json.dumps({
        "papers": [{"citekey": "estruch2013Primary", "doi": "10.1056/retr", "retracted": True}]
    }), encoding="utf-8")
    monkeypatch.setattr(sp, "INDEX_PATH", idx_file)

    class _FakeCli:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def snowball_citations(self, ident, direction="both", max_results=15):
            return [{
                "source": "openalex",
                "title": "Retracted Landmark",
                "doi": "10.1056/retr",
                "relation": "reference",
                "published": "2013-02-25",
                "authors": ["Estruch R"],
            }]

    monkeypatch.setattr(sp, "AcademicSearchClient", _FakeCli)
    monkeypatch.setattr("sys.argv", ["search_pubs.py", "--snowball", "10.1000/x", "--json"])
    sp.main()
    payload = json.loads(capsys.readouterr().out)
    assert payload["results"][0]["in_library"] == "estruch2013Primary"
    assert payload["results"][0]["in_library_retracted"] is True
