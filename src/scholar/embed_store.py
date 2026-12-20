# -*- coding: utf-8 -*-
"""札记库向量库：literature_index.json → chunk 抽取 → SQLite 落盘 → 内存检索。

分三层：
  chunks_from_index()  纯函数，索引 dict -> chunk 列表，不碰网络/磁盘
  sync_store()         chunk 列表 vs 库内内容哈希 diff -> 增量 embed -> 事务写库
  VectorStore           把整张表读进内存做暴力余弦检索（万条量级，matmul 比建索引划算）

向量库是索引的纯派生物：随时可 --full 全量重建，损坏/删除的最坏后果只是语义
检索暂时不可用，不影响 notes_index.py / notes_query.py 等既有链路。
"""
import hashlib
import os
import pickle
import re
import sqlite3
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np

try:
    import fcntl
except ImportError:
    fcntl = None  # Windows fallback

from ..utils.logger import get_logger
from .notes_index import INDEX_JSON, is_retracted, iter_keepers

logger = get_logger(__name__)

SCHEMA_VERSION = 3  # v3: 加 chapter/pages/book_key 三列 + ch: 章节级（老库需 --full 重建）
# v2: highlight chunk id 掺入 role+序号，修复同文本覆盖丢数据

DB_NAME = "embeddings.sqlite3"  # notes_dir 下的库文件名，全部调用方从这里取，别再各自硬编码

# 同目录索引文件名（新鲜度比对的另一端）。权威常量是 notes_index.INDEX_JSON——
# 这里保留旧名 re-export（既有调用方 from embed_store import INDEX_NAME 不动）。
# 2026-08-21 收敛前该文件名字面量散在 12 个文件 16 处、外加 4 个各自为政的常量。
INDEX_NAME = INDEX_JSON

# 摘要 sidecar（scripts/backfill_abstracts.py 的产物，dedup_key -> {abstract, ...}）。
# 加载责任收在 sync_store 单点：5 个生产入口（notes_embed/ingest_notes/read_pdf/
# backfill_notes/notes_index 改键）零改动、期望集天然一致——任何一个入口漏接
# abstracts 都会把 2200+ 条 paper 级向量在厚/瘦文本间反复震荡重嵌（本批审核 high）。
ABSTRACTS_NAME = "abstracts.json"
ABSTRACT_CLIP = 800  # ab: 厚 chunk 拼入的摘要截断长度，与 digest 查询侧 abstract[:800] 对齐

# 增量路径 ab: 删除量独立上限（2026-08-21 第3轮：0.5 比例闸只挡 <50% 阶段——删 sidecar
# 从头重跑 backfill 时每 ~100 键 flush 一次，一旦某次 watcher 采样落在 50%-99% 窗口，
# 比例闸放行、增量会把未抓完的几百条 ab: 厚向量当场删掉再随后续 flush 分批重嵌）。
# 按"本次要删多少条 ab:"设独立闸：超过 max(FLOOR, old_ab*RATIO) 即拒绝。
# FLOOR 容忍零星合法删减（撤稿踢库/个别摘要修订/少量改键）；RATIO 兜大库比例。
# 残余放行窗口只剩最后 ~RATIO（1804 条约 90 条），震荡规模从上千条压到一次 flush 量级。
#
# 2026-08-23 复审记账（防止把这个窗口误读成"随时会被键漂移填满"）：dedup_key 漂移能造成的
# ab: 删除量在当前库规模下有天花板——全库"键还能再升级且已有摘要"的 keeper 只有 70 篇，
# 而 cap = max(20, 1798×0.05) = 89.9，即**漂移这条路根本触不到删除闸**（改 citekey 更是
# 完全正交：dedup_key_fields 里 citekey 只出现在 id: 兜底那一支，recompute_entry_key 还会
# 保留原值，实测把全部 2343 条的 citekey 都改掉，dedup_key 变化 0 条）。漂移的真实危害是
# 静默通过（见 sync_store 里的 _drift 告警），不是卡死。若将来摘要覆盖率补到接近全量、
# old_ab 抬到 2256（cap 112.8）而可升级集涨到 295，才需要重新评估这个结论。
_AB_DELETE_FLOOR = 20
_AB_DELETE_RATIO = 0.05

# 向量库落后索引超过这个秒数就不再"只是提醒"：无人值守的消费方应直接降级为不用向量库。
# 24h 的依据：唯一的自动同步入口是周度 ingest（周一 09:30），正常节奏下库最多落后一天；
# 超过一天说明有一次改键/重建没被跟进，此时库里很可能带着已注销的 citekey——
# 把死键喂给 LLM 裁决或粘进稿子，比这一轮没有近邻更糟。
STALE_DEGRADE_SECONDS = 24 * 3600

_GENERATED_AT_RE = re.compile(r'"generated_at"\s*:\s*"([^"]+)"')


def read_index_generated_at(index_path) -> Optional[str]:
    """只取 literature_index.json 的 generated_at（8MB 的索引不值得为一个时间戳整份解析）。

    先在文件头 8KB 里正则找（它是 schema_version 之后的第二个字段，实测在前 100 字节内）；
    找不到再退回整份 json.load 兜底，字段位置将来挪了也不会静默失效。
    文件缺失/损坏一律返回 None——新鲜度检查随之跳过，绝不因此阻塞调用方。
    """
    p = Path(index_path)
    try:
        with open(str(p), "r", encoding="utf-8") as fh:
            head = fh.read(8192)
    except Exception:
        return None
    m = _GENERATED_AT_RE.search(head)
    if m:
        return m.group(1)
    try:
        import json as _json
        data = _json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None
    val = data.get("generated_at") if isinstance(data, dict) else None
    return val if isinstance(val, str) else None


def model_matches(store_model: Optional[str], want_model: Optional[str]) -> bool:
    """embedding 模型一致性判定：只比基础名（split(":")[0]）——`bge-m3:latest` 与
    `bge-m3` 是同一模型，整串比较会让带 tag 的配置触发虚假的"模型不一致"。"""
    return (store_model or "").split(":")[0] == (want_model or "").split(":")[0]

_CREATE_META_SQL = "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)"
_CREATE_CHUNKS_SQL = """
CREATE TABLE IF NOT EXISTS chunks (
  id TEXT PRIMARY KEY, level TEXT NOT NULL, citekey TEXT NOT NULL,
  role TEXT, tag TEXT, section TEXT, month TEXT, series TEXT, tier TEXT,
  bucket TEXT, year INTEGER, has_full_text INTEGER NOT NULL DEFAULT 0,
  note_file TEXT, note_line INTEGER,
  chapter TEXT, pages TEXT, book_key TEXT,
  text TEXT NOT NULL,
  text_hash TEXT NOT NULL, vec BLOB NOT NULL
)
"""
_CREATE_INDEX_SQL = "CREATE INDEX IF NOT EXISTS idx_chunks_citekey ON chunks(citekey)"

_CHUNK_COLUMNS = (
    "id", "level", "citekey", "role", "tag", "section", "month", "series",
    "tier", "bucket", "year", "has_full_text", "note_file", "note_line",
    # 书籍链路（2026-08-26）：章节粒度检索与带定位符的引用。文章条目恒为 None，
    # 且不进 id 与 text_hash——改页锚不会触发重嵌入，只走 meta UPDATE。
    "chapter", "pages", "book_key",
    "text", "text_hash", "vec",
)
# 元数据列 = 除主键/文本/哈希/向量外的全部列。增量 diff 的 SELECT、meta UPDATE 语句
# 与 _meta_tuple 都由它生成（2026-08-21 收敛前三处各写一遍列名清单，加列必漂移）。
# 列名与 Chunk 的字段名一一同名——_meta_tuple 的 getattr 依赖这一点。
_META_COLUMNS = tuple(c for c in _CHUNK_COLUMNS if c not in ("id", "text", "text_hash", "vec"))


class VectorStoreError(RuntimeError):
    """库文件缺失 / schema 版本不兼容 / 结构异常。调用方（notes_search.py 等）
    据此退出码 2 并给可操作提示，不把 traceback 抛给用户。"""


class ConcurrentSyncError(VectorStoreError):
    """另一个进程（常见为 launchd com.xlbd.scholar-embed）并发写入后的主动避让。"""


def load_abstracts(dir_path) -> Dict[str, str]:
    """读 <dir>/abstracts.json 的 abstracts 段 -> {dedup_key: 摘要文本}。

    文件缺失返回空 dict（喂厚未回填时行为与历史完全一致）；文件**存在但读不出/
    结构不对**则 raise VectorStoreError——"按无摘要处理"会让 sync_store 的期望集
    一条 ab: 都不含，增量 diff 随之把库内全部 abstract 级向量静默删光（骤缩闸
    比值约 0.92 拦不住），digest 的 min_sim=0.62 是厚库标定值，删光即阈值失配；
    sidecar 修好后又整批重嵌，正是文件头注释标 high 的厚/瘦震荡。同款宁缺毋滥。
    单条 entry 结构不对仍只跳过：局部脏数据不该整文件连坐。
    """
    p = Path(dir_path) / ABSTRACTS_NAME
    if not p.exists():
        return {}
    try:
        import json as _json
        data = _json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:
        raise VectorStoreError(
            "{} 存在但读不出（{}）。拒绝同步：按无摘要继续会删光库内全部 abstract 级"
            "向量。请修复该文件后重跑；确认回退瘦库请删除该文件并删除库文件后 --full 重建（增量路径的 ab: 骤缩闸会拦下 new_ab=0，防误删事故——有意回退必须走 --full）。".format(p, e))
    raw = data.get("abstracts") if isinstance(data, dict) else None
    if not isinstance(raw, dict):
        raise VectorStoreError(
            "{} 缺少 abstracts 段或结构不对。拒绝同步：按无摘要继续会删光库内全部"
            " abstract 级向量。请修复该文件后重跑；确认回退瘦库请删除该文件并删除库文件后 --full 重建（增量路径的 ab: 骤缩闸会拦下 new_ab=0，防误删事故——有意回退必须走 --full）。".format(p))
    out: Dict[str, str] = {}
    for k, v in raw.items():
        text = v.get("abstract") if isinstance(v, dict) else None
        if isinstance(text, str) and text.strip():
            out[k] = text
    return out


def read_abstracts_generated_at(dir_path) -> Optional[str]:
    """读取 abstracts.json 的生成时间，缺失时使用文件 mtime。"""
    p = Path(dir_path) / ABSTRACTS_NAME
    if not p.exists():
        return None
    try:
        import json as _json
        data = _json.loads(p.read_text(encoding="utf-8"))
        value = data.get("generated_at") if isinstance(data, dict) else None
        if isinstance(value, str) and value:
            return value
    except Exception:
        pass
    try:
        return datetime.fromtimestamp(p.stat().st_mtime).isoformat()
    except OSError:
        return None


# ---------------------------------------------------------------------------
# Chunk 抽取（纯函数）
# ---------------------------------------------------------------------------

@dataclass
class Chunk:
    id: str
    level: str          # "paper" | "highlight"
    citekey: str
    text: str
    role: Optional[str]
    tag: Optional[str]
    section: Optional[str]
    month: Optional[str]
    series: Optional[str]
    tier: Optional[str]
    bucket: str          # 逗号 join（源数据是 list）
    year: Optional[int]
    has_full_text: int   # 0/1
    note_file: Optional[str]
    note_line: Optional[int]
    # 书籍链路；文章条目恒为 None（列名必须与 _CHUNK_COLUMNS 同名，_meta_tuple 靠 getattr）
    chapter: Optional[str] = None      # 章节定位，如 "Ch.7 · pp.241-259 · Nonignorable models"
    pages: Optional[str] = None        # 该句的原书页码锚，如 "247"
    book_key: Optional[str] = None     # 章条目所属书的 citekey


def lookup_abstract_for_entry(entry: dict, abstracts: Dict[str, str]) -> str:
    """优先按当前去重键查摘要，再尝试补齐元数据前的 arXiv、场地和标题键。"""
    from ._citekey_utils import dedup_key_fields

    abstract = abstracts.get(entry.get("dedup_key") or "")
    if not abstract:
        title, url = entry.get("title"), entry.get("url")
        for key in (
            dedup_key_fields(None, entry.get("arxiv_id"), title, url=url),
            dedup_key_fields(None, None, title, url=url),
            dedup_key_fields(None, None, title),
            entry.get("citekey"),  # 直接按 citekey 提供的摘要
        ):
            if key and abstracts.get(key):
                abstract = abstracts[key]
                break
    return (abstract or "").replace("\n", " ").strip()


def chunks_from_index(index: dict, abstracts: Optional[Dict[str, str]] = None) -> List[Chunk]:
    """literature_index.json -> 三级 chunk 列表（paper / abstract / highlight）。

    只取 duplicate_of 为空且有 citekey 的 keeper（与 notes_query.py 的入选口径一致）。
    paper 级：id=`p:<citekey>`，文本=title+"\\n"+one_line（one_line 空则仅 title）——瘦精准向量。
    abstract 级：id=`ab:<citekey>`，文本=title+"\\n"+one_line+"\\n"+摘要[:ABSTRACT_CLIP]——厚召回向量。
      **一篇双向量，而不是把摘要拼进 paper 文本**（2026-08-21 三轮 bench A/B 实测）：
      - 只有混合文本（拼进 paper）：概念换述 @5 63%→73% 但中文判词 @1 87%→73%（稀释）；
      - 摘要单独成 chunk（纯英文摘要文本）：判词恢复，但中文换述查询跨语命中弱，@5 掉回 63%；
      - 现方案：瘦 paper 向量保判词精准，厚 ab: 向量（判词+摘要同文，中文判词当跨语桥）保召回，
        检索侧按 citekey 聚组取最优（notes_search / workflow._library_neighbors）。
      附带好处：回填/更新摘要只动 ab: chunk，paper 向量与其 text_hash 纹丝不动。
    abstracts 参数由 sync_store 单点加载注入（load_abstracts），保持本函数纯函数契约。
    highlight 级：id=`h:<citekey>:<role>:<sha1(text)[:12]>:<seq>`——内容寻址（句子编辑/citekey
    改名会自然让旧 id 消失、新 id 出现，sync_store 的 diff 据此"删旧嵌新"）；掺入 role+序号避免
    同篇同文本不同 role（如一句同时标 citable/refutable）碰撞覆盖丢数据。
    """
    out: List[Chunk] = []
    # keeper 过滤（duplicate / 无 citekey / MISSING-KEY 占位键）收敛到 notes_index.iter_keepers：
    # 占位键不对应真实文献，嵌进向量库会让 notes_search --cite 输出死引用，与 all_references
    # 剔除口径一致。此前这里手写一遍、backfill_deepread._keepers 又手写一遍，两份口径迟早漂移
    # （见 docs/bugs/2026-09-04-index-keeper-view-missing.md）。撤稿留在下面单独判：要打日志。
    for e in iter_keepers(index, include_retracted=True):
        citekey = e["citekey"]
        if is_retracted(e):
            # 已撤稿：**札记保留**（读过它、判断过它的记录不该消失），但整篇踢出向量库。
            # 这一行就是"从 RAG 里删掉"的全部实现——`sync_store` 的期望集不含它，
            # 下一次同步会把它已有的 chunk 一并删除。于是概念页合成、问答召回、
            # `notes_search` 三条路都再也召不到它，也就不可能有人照着它写进稿子。
            # 判据在 md 的 `⚑ RETRACTED`（见 notes_index.RETRACTED_FLAG）。
            logger.info("citekey '{}' 已标记撤稿，跳过（札记保留，仅踢出向量库）", citekey)
            continue

        bucket_raw = e.get("bucket") or []
        bucket = ",".join(str(b) for b in bucket_raw) if isinstance(bucket_raw, list) else str(bucket_raw)
        has_full_text = 1 if e.get("has_full_text_reading") else 0
        tier = e.get("priority_tier")
        month = e.get("month")
        series = e.get("series")
        year = e.get("year")
        note_file = e.get("note_file")
        note_line = e.get("note_line")

        # 压掉内嵌换行：paper 文本用 "\n" 分隔 title/one_line，下游 split("\n") 还原，
        # 多行标题（邮件解析产物）会把标题后半误当 one_line
        book_key = e.get("book_key") or (citekey if e.get("entry_type") == "book" else None)
        title = (e.get("title") or "").replace("\n", " ").strip()
        one_line = (e.get("one_line") or "").replace("\n", " ").strip()
        abstract = lookup_abstract_for_entry(e, abstracts) if abstracts else ""
        paper_text = "{}\n{}".format(title, one_line) if one_line else title
        if not paper_text:
            # title 与 one_line 都空：嵌空串只会得到无意义向量占据检索名额。
            # 只跳过 paper 级——下面的 highlight 循环照常跑，否则该篇的句级证据
            # 会连带静默退出语义检索（md 解析残条但精读句仍在的存量条目踩过）。
            logger.warning("citekey '{}' 的 title/one_line 均为空，跳过 paper 级 chunk"
                           "（highlight 照常入库）", citekey)
        else:
            out.append(Chunk(
                id="p:{}".format(citekey), level="paper", citekey=citekey, text=paper_text,
                role=None, tag=None, section=None, month=month, series=series, tier=tier,
                bucket=bucket, year=year, has_full_text=has_full_text,
                note_file=note_file, note_line=note_line, book_key=book_key,
            ))
        if abstract:
            # 厚召回 chunk（见 docstring：title/one_line 与摘要同文，判词作跨语桥）。
            # paper 级被跳过（title/one_line 全空）时它照样入库——citekey 聚组的消费方
            # 会因缺 paper 元数据而跳过展示，但这类残条极少，不为它们丢摘要向量。
            out.append(Chunk(
                id="ab:{}".format(citekey), level="abstract", citekey=citekey,
                text="{}\n{}\n{}".format(title, one_line, abstract[:ABSTRACT_CLIP]),
                role=None, tag=None, section=None, month=month, series=series, tier=tier,
                bucket=bucket, year=year, has_full_text=has_full_text,
                note_file=note_file, note_line=note_line, book_key=book_key,
            ))

        # 章节级 chunk（ch:）——只对专著发射：专著全书只有一条索引条目，没有这一层
        # 就没有任何「按章召回」的入口（编著的章各自已有 p:/ab:，不需要重复一份）。
        if e.get("entry_type") == "book":
            for i, head in enumerate(_chapter_headings(e)):
                out.append(Chunk(
                    id="ch:{}:{:02d}".format(citekey, i + 1), level="chapter",
                    citekey=citekey, text=head,
                    role=None, tag=None, section=None, month=month, series=series,
                    tier=tier, bucket=bucket, year=year, has_full_text=has_full_text,
                    note_file=note_file, note_line=note_line,
                    chapter=head, book_key=citekey))
        seen_hl: Dict[str, int] = {}
        for h in (e.get("highlights") or []):
            if not isinstance(h, dict):
                continue
            text = (h.get("text") or "").strip()
            if not text:
                continue
            # 内容寻址 id 掺入 role + 出现序号：同篇同文本被标不同 role（citable/refutable）
            # 或同 role 重复出现时，各自独立成 chunk，避免静默覆盖丢数据。
            role = h.get("role")
            hash12 = hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]
            base = "h:{}:{}:{}".format(citekey, role or "", hash12)
            seq = seen_hl.get(base, 0)
            seen_hl[base] = seq + 1
            hid = "{}:{}".format(base, seq)
            out.append(Chunk(
                id=hid, level="highlight", citekey=citekey, text=text,
                role=role, tag=h.get("tag"), section=h.get("section"),
                month=month, series=series, tier=tier, bucket=bucket, year=year,
                has_full_text=has_full_text, note_file=note_file, note_line=note_line,
                chapter=(h.get("chapter") or _chapter_of_section(h.get("section"))),
                pages=h.get("pages"), book_key=book_key,
            ))
    return out


# 专著的精读分节标题形如 "Ch.7 · pp.241-259 · Nonignorable models · 方法与数据"
# （book_notes._sections_from 的格式契约）。取前三段即章节定位。
_CH_HEAD_RE = re.compile(r"^(Ch\.\d+\s·\s[^·]+·[^·]+)")


def _chapter_of_section(section: Optional[str]) -> Optional[str]:
    """从精读分节标题里抽出章节定位；不是书籍分节则返回 None。"""
    m = _CH_HEAD_RE.match((section or "").strip())
    return m.group(1).strip() if m else None


def _chapter_headings(entry: dict) -> List[str]:
    """专著条目里出现过的章节定位（按首次出现顺序去重）。"""
    seen, out = set(), []
    for h in (entry.get("highlights") or []):
        if not isinstance(h, dict):
            continue
        head = h.get("chapter") or _chapter_of_section(h.get("section"))
        if head and head not in seen:
            seen.add(head)
            out.append(head)
    return out


def _text_hash(model: str, text: str) -> str:
    """模型名织入哈希：换 embedding 模型 = 全体 chunk 自动判过期，按基础名归一以兼容 tag 差异。"""
    base_model = (model or "").strip().split(":")[0]
    raw = "{}\x00{}".format(base_model, text).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


# ---------------------------------------------------------------------------
# 落盘同步
# ---------------------------------------------------------------------------

@dataclass
class SyncStats:
    total: int = 0
    embedded: int = 0
    embedded_paper: int = 0
    embedded_abstract: int = 0
    embedded_chapter: int = 0
    embedded_highlight: int = 0
    deleted: int = 0
    deleted_paper: int = 0
    deleted_abstract: int = 0
    deleted_chapter: int = 0
    deleted_highlight: int = 0
    # meta_refreshed：text_hash 未变（无需重嵌）的行数——历史语义保持不变（消费方按
    # "total - embedded" 理解它）。真正执行 UPDATE 的行数在 meta_updated：
    # 只有元数据列真的变了才 UPDATE。零变化的重复同步 meta_updated 必须为 0
    # （此前 hash 相同的 2 万行每次全量 UPDATE 刷一遍，纯 churn）。
    meta_refreshed: int = 0
    meta_updated: int = 0
    model: str = ""
    dry_run: bool = False
    full: bool = False


def _ensure_schema(conn: sqlite3.Connection) -> None:
    # WAL：写事务 commit 时读方不再被短暂互斥（读快照不阻塞，超出默认 5s busy timeout 也不炸读方）
    try:
        conn.execute("PRAGMA journal_mode=WAL")
    except sqlite3.DatabaseError:
        pass  # 某些只读文件系统不支持 WAL，退化到默认 journal 模式
    conn.execute(_CREATE_META_SQL)
    conn.execute(_CREATE_CHUNKS_SQL)
    conn.execute(_CREATE_INDEX_SQL)


def _write_meta(conn: sqlite3.Connection, meta: Dict[str, str]) -> None:
    conn.executemany(
        "INSERT INTO meta (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        list(meta.items()),
    )


def _read_meta_dict(conn: sqlite3.Connection) -> Dict[str, str]:
    try:
        return {k: v for k, v in conn.execute("SELECT key, value FROM meta")}
    except sqlite3.DatabaseError:
        return {}


def sync_store(db_path, index: dict, client, *, full: bool = False,
               dry_run: bool = False, batch_size: int = 64,
               progress_cb: Optional[Callable[[int, int], None]] = None) -> SyncStats:
    """index -> chunk 期望集，与库内 (id, text_hash) diff，增量 embed 后单事务落盘。

    - full=True：忽略库内已有内容，全部重嵌；写入临时文件成功后再 rename 替换
      （中途失败旧库原样保留，不会留半成品）。
    - full=False：按 id 找库内旧 text_hash；hash 不同或 id 不存在 -> 待嵌；
      hash 相同但其它元数据变了 -> 只 UPDATE 不重嵌（meta_refreshed 计数）；
      期望集里没有的旧 id -> 待删。text_hash 已经把模型名织入，换模型时旧
      hash 自然全部对不上新 hash，无需单独判断"模型变了"。
    - dry_run=True：只算计划不落库、不调 client.embed/probe（db 已存在时仍会建只读连接做 diff）。
    - progress_cb(done, total)：每嵌完一批（batch_size 条）回调一次，供 CLI 打进度行。
    """
    db_path = Path(db_path)
    # abstracts 单点加载：按库文件同目录自动发现，5 个生产入口零改动。
    # 若改成调用方传参，任一入口漏传都会让期望集在厚/瘦文本间震荡（全体 paper 级重嵌）。
    abstracts = load_abstracts(db_path.parent)
    abstracts_generated_at = read_abstracts_generated_at(db_path.parent)
    chunks = chunks_from_index(index, abstracts=abstracts)
    if not chunks:
        # 索引为空（重建中途产物/误配置）时 --full 会把现有库整体替换成 0 行，不可逆丢失。
        # 宁缺毋滥：空期望集一律拒绝落库，提示先核对索引。
        raise VectorStoreError(
            "索引没有产出任何 chunk（papers 为空或全被 duplicate_of 过滤）。"
            "拒绝执行，避免清空现有向量库。")
    model = client.model
    # 显式循环而非字典推导式：citekey 撞键（两条 keeper 共用一个 citekey，正是
    # fix_citekey_collisions 存在的理由）会让两篇的 p:/ab: 算出同一个 id，推导式是
    # last-wins —— 甲的篇级向量被乙静默覆盖、SyncStats.total 跟着少算，而甲的 highlight
    # （内容哈希不同得以存活）仍带着这个 citekey，被 workflow._library_neighbors 的
    # paper_rec_by_ck 反查到**乙**的 title/one_line/year，成了跨篇张冠李戴。
    expected: Dict[str, Tuple[Chunk, str]] = {}
    _collided: Dict[str, int] = {}
    for c in chunks:
        if c.id in expected:
            _collided[c.citekey] = _collided.get(c.citekey, 0) + 1
            continue                    # 保留先出现者：与索引顺序一致，可复现
        expected[c.id] = (c, _text_hash(model, c.text))
    if _collided:
        logger.warning(
            "citekey 撞键 {} 组、{} 条 chunk 被丢弃（同 citekey 只能有一份 p:/ab: 向量，"
            "存活的句级证据会被按 citekey 反查到另一篇）：{}。先跑 "
            "`PYTHONPATH=. python scripts/notes_index.py --fix-collisions` 再同步",
            len(_collided), sum(_collided.values()), ", ".join(sorted(_collided)))

    # --full 模式持排他文件锁：防止两个进程同时全量重建互相覆盖（各自 embed 完再
    # os.replace，后完成的把先完成的静默抹掉）。增量模式不抢锁——WAL + BEGIN IMMEDIATE
    # 已经提供足够隔离。
    lock_fd = None
    lock_path = None
    if full:
        lock_path = db_path.with_suffix(db_path.suffix + ".lock")
        if fcntl is not None:
            try:
                lock_fd = open(str(lock_path), "w")
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except (IOError, OSError) as e:
                if lock_fd:
                    lock_fd.close()
                raise VectorStoreError(
                    "无法获取向量库排他锁（{}）：另一个 --full 正在运行，稍后重试。"
                    "（flock 随进程退出自动释放，不存在需要手动清理的残留；"
                    "删除锁文件反而会让两个 --full 并行互相覆盖）".format(e))
        else:
            # Windows fallback：用文件存在性作为互斥信号
            try:
                lock_path.touch(exist_ok=False)
            except FileExistsError:
                # 进程崩溃后锁文件残留会导致永久无法重建——检查 mtime 清理残留
                age = time.time() - lock_path.stat().st_mtime
                if age > 3600:  # 超过 1 小时视为上次崩溃残留
                    logger.warning("锁文件 {} 已残留 {:.0f} 分钟，疑似上次进程崩溃，自动清理",
                                   lock_path, age / 60)
                    lock_path.unlink()
                    try:
                        lock_path.touch(exist_ok=False)
                    except FileExistsError:
                        # 两进程同时判定残留并清理，对方抢先重建了锁
                        raise VectorStoreError(
                            "无法获取排他锁 {}：清理残留后被并发 --full 抢占，稍后重试。".format(lock_path))
                else:
                    raise VectorStoreError(
                        "无法获取排他锁 {}：已有另一个 --full 进程在运行。".format(lock_path))

    try:
        existing_hash: Dict[str, str] = {}
        existing_level: Dict[str, str] = {}
        db_exists = db_path.exists()
        if db_exists and full:
            # --full 前核对索引是否骤缩（配合过期/部分生成的索引会把好库原子替换成小库）
            conn = None  # connect() 本身抛错（路径是目录/权限拒绝）时 conn 保持 None
            try:
                conn = sqlite3.connect(str(db_path))
                old_count = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
            except sqlite3.DatabaseError:
                old_count = 0
            finally:
                if conn is not None:
                    conn.close()
            if old_count and len(chunks) < old_count * 0.5:
                raise VectorStoreError(
                    "索引 chunk 数 {} 不到现有库 {} 的一半，疑似索引过期/部分生成。"
                    "拒绝 --full 替换，避免好库被缩水。确认无误请手动处理。".format(
                        len(chunks), old_count))
        existing_meta: Dict[str, Tuple] = {}
        existing_content_version = ""
        if db_exists and not full:
            # connect() 在 try 外：它自己抛错时直接向上传播，不存在 close 未定义对象的问题
            conn = sqlite3.connect(str(db_path))
            try:
                _ensure_schema(conn)
                meta = _read_meta_dict(conn)
                existing_content_version = (meta.get("content_version") or "").strip()
                # schema 版本闸。_ensure_schema 只 CREATE IF NOT EXISTS、从不看版本，而
                # 收尾的 _write_meta 无条件写当前 SCHEMA_VERSION——于是一次增量同步就把
                # 旧版库**静默盖章**成新版：库行仍是旧语义（v1 的 highlight id 不含
                # role+seq，正是 v2 要修的"同文本覆盖丢数据"），却从此骗过读侧
                # VectorStore.load 那道唯一的版本闸。而 embed watcher 是 WatchPaths
                # 自动跑的，升级代码后第一次索引变动就完成这次伪迁移，人没有介入窗口。
                old_ver = (meta.get("schema_version") or "").strip()
                if old_ver and old_ver != str(SCHEMA_VERSION):
                    raise VectorStoreError(
                        "向量库 schema 版本是 {}，代码期望 {}：增量同步无法迁移库行语义，"
                        "只会把版本号盖成新的（读侧从此放行一个旧语义库）。"
                        "请跑 `PYTHONPATH=. python scripts/notes_embed.py --full` 重建。"
                        .format(old_ver, SCHEMA_VERSION))
                old_model = meta.get("model", "")
                if old_model and not model_matches(old_model, model):
                    # 换 embedding 模型后跑增量：text_hash 织入模型名 → 全部旧 hash 对不上 →
                    # 静默全量重嵌。给明确提示，避免用户在不知情下等几十分钟到几小时。
                    raise VectorStoreError(
                        "向量库 embedding 模型是 '{}'，配置改为 '{}'：增量同步会重嵌全部 {} 条。"
                        "建议先 `notes_embed.py --full` 一次性重建（迁移命令）。"
                        .format(old_model, model, len(chunks)))
                for row in conn.execute(
                        "SELECT id, text_hash, {} FROM chunks".format(", ".join(_META_COLUMNS))):
                    cid, h, lvl = row[0], row[1], row[2]
                    existing_hash[cid] = h
                    existing_level[cid] = lvl
                    existing_meta[cid] = row[2:]     # 与 _META_COLUMNS 逐位对齐（首列是 level）
            finally:
                conn.close()

        if not full and existing_hash and len(chunks) < len(existing_hash) * 0.5:
            # 与 --full 同款骤缩防护：索引重建中途产物只剩零头时，增量会把差集全删。
            # 库虽可自愈但整库重嵌是小时级，且无人值守链路正走增量——一样拒绝。
            raise VectorStoreError(
                "索引 chunk 数 {} 不到现有库 {} 的一半，疑似索引过期/部分生成。"
                "拒绝增量同步（将删除 {} 条）。确认索引无误后重跑；确属大幅删减，"
                "请删除库文件后 --full 重建。".format(
                    len(chunks), len(existing_hash),
                    sum(1 for cid in existing_hash if cid not in expected)))

        if not full:
            # abstracts.json 误删/截半专项闸（load_abstracts 只拦"存在但坏"，文件整个
            # 没了或键只剩半截是合法内容路径，会走到这里）。两道并联条件：
            # 1) ab: 级期望数不到库内一半——与 0.5 总量闸同款口径（总量闸按全部 chunk
            #    计，ab: 占比小、删光也拉不动比值），拦住 sidecar 整体消失（new_ab=0）
            #    与部分重建产物的前半程；
            # 2) 本次要删的 ab: 数超过 max(_AB_DELETE_FLOOR, old_ab*_AB_DELETE_RATIO)
            #    ——只有条件 1 时，删掉 sidecar 从头重跑 backfill_abstracts.py（每 ~100
            #    键 flush 一次，watcher 盯 abstracts.json 随即增量同步）的中途产物一旦
            #    越过半数即被放行，未抓完的几百条 ab: 厚向量仍会被当场删掉再随后续
            #    flush 分批重嵌（2026-08-21 第3轮确认：50%-99% 窗口长达十几分钟，
            #    600s 节流的 watcher 必有采样落入）。删除量闸把放行窗口压到最后
            #    ~_AB_DELETE_RATIO，残余震荡至多一次 flush 量级。
            # 有意回退瘦库/大批改键的出口是删库后 --full 重建（full 路径不经此闸）。
            old_ab = sum(1 for lvl in existing_level.values() if lvl == "abstract")
            new_ab = sum(1 for c, _ in expected.values() if c.level == "abstract")
            # 漂移检测（只读，不改删除行为）：一篇**仍在索引里**、库里有 ab: 厚向量、
            # 而这轮期望集里没有它 —— 这就是 dedup_key 升级（backfill_pmlr_metadata /
            # enrich 补 url、doi）让 abstracts.json 的键成孤儿的指纹。删除量小于闸的
            # 放行窗口时它完全静默，日志只写"-N 删除"，读起来像正常增量；而**没有任何
            # 自动入口按新键补抓**（backfill_abstracts.py 会做漂移对账，但它没有任何调度）。
            # 判据刻意限定"该 citekey 仍有 p: 期望"，排除掉「条目已整个离开索引」
            # （撤稿踢库、duplicate_of 归并）那一类——那类删除是正确的，不该报警。
            _drift = sorted({cid[len("ab:"):] for cid, lvl in existing_level.items()
                             if lvl == "abstract" and cid not in expected
                             and "p:" + cid[len("ab:"):] in expected})
            if _drift:
                logger.warning(
                    "本次将删除 {} 条 ab: 厚向量，而这些篇仍在索引里（{}{}）——"
                    "多半是 dedup_key 漂移导致 {} 的键成孤儿。删掉后没有任何自动入口补回，"
                    "该篇只剩 p: 瘦向量、跨语召回按基线掉档。请先跑 "
                    "`PYTHONPATH=. python scripts/backfill_abstracts.py`（启动时会做漂移对账）"
                    "再同步。".format(len(_drift), ", ".join(_drift[:5]),
                                      " 等" if len(_drift) > 5 else "", ABSTRACTS_NAME))
            if old_ab:
                ab_delete = sum(1 for cid, lvl in existing_level.items()
                                if lvl == "abstract" and cid not in expected)
                ab_delete_cap = max(_AB_DELETE_FLOOR, old_ab * _AB_DELETE_RATIO)
                if new_ab < old_ab * 0.5 or ab_delete > ab_delete_cap:
                    raise VectorStoreError(
                        "期望集 abstract 级 chunk {} 条（库内 {} 条），本次将删除 {} 条厚向量"
                        "（增量上限 {:g}）——疑似 {} 被误删/截半，或 backfill 从头重抓的中途"
                        "产物。拒绝增量同步（批删后再分批重嵌会造成厚向量震荡并让 digest "
                        "阈值失配）。请核对该文件或等 backfill 抓完；确认回退瘦库或大批改键，"
                        "请删除库文件后 --full 重建。".format(
                            new_ab, old_ab, ab_delete, ab_delete_cap, ABSTRACTS_NAME))

        def _meta_tuple(c: Chunk) -> Tuple:
            """与增量读库 SELECT 的 row[2:] 逐位对齐（列序由 _META_COLUMNS 单点定义）。"""
            return tuple(getattr(c, col) for col in _META_COLUMNS)

        to_embed_ids: List[str] = []
        meta_refresh_ids: List[str] = []   # hash 未变（不重嵌）——含元数据也没变的行
        meta_update_ids: List[str] = []    # 其中元数据真变了、需要 UPDATE 的子集
        for cid, (c, h) in expected.items():
            old = existing_hash.get(cid)
            if old is None or old != h:
                to_embed_ids.append(cid)
            else:
                meta_refresh_ids.append(cid)
                if existing_meta.get(cid) != _meta_tuple(c):
                    meta_update_ids.append(cid)
        to_delete_ids = [] if full else [cid for cid in existing_hash if cid not in expected]

        stats = SyncStats(
            total=len(expected),
            embedded=len(to_embed_ids),
            embedded_paper=sum(1 for cid in to_embed_ids if expected[cid][0].level == "paper"),
            embedded_abstract=sum(1 for cid in to_embed_ids if expected[cid][0].level == "abstract"),
            embedded_chapter=sum(1 for cid in to_embed_ids if expected[cid][0].level == "chapter"),
            embedded_highlight=sum(1 for cid in to_embed_ids if expected[cid][0].level == "highlight"),
            deleted=len(to_delete_ids),
            deleted_paper=sum(1 for cid in to_delete_ids if existing_level.get(cid) == "paper"),
            deleted_abstract=sum(1 for cid in to_delete_ids if existing_level.get(cid) == "abstract"),
            deleted_chapter=sum(1 for cid in to_delete_ids if existing_level.get(cid) == "chapter"),
            deleted_highlight=sum(1 for cid in to_delete_ids if existing_level.get(cid) == "highlight"),
            meta_refreshed=len(meta_refresh_ids),
            meta_updated=len(meta_update_ids),
            model=model, dry_run=dry_run, full=full,
        )
        if dry_run:
            return stats

        tmp_path: Optional[Path] = None
        write_path = db_path
        if full:
            tmp_path = db_path.with_name(db_path.name + ".tmp-{}".format(os.getpid()))
            # 清掉历史 SIGKILL 残留的同类临时库（旧 pid），避免永久留盘累积
            for stale in db_path.parent.glob(db_path.name + ".tmp-*"):
                if stale != tmp_path:
                    try:
                        stale.unlink()
                    except OSError:
                        pass
            write_path = tmp_path

        # embed 全部放在写事务之外：写锁持有时长从"embed 总耗时"（分钟级网络调用）降到
        # 纯写入（毫秒级）。并发安全不靠锁住 embed 期间——靠 BEGIN IMMEDIATE 后的快照复核：
        # 期间库被并发修改则整体放弃报错重试，而不是拿着锁让并发写方 database is locked。
        # 全量向量驻留内存的代价可接受：1 万 chunk × 1024 维 float32 ≈ 41MB。
        vec_by_id: Dict[str, bytes] = {}
        dim: Optional[int] = None
        if to_embed_ids:
            total = len(to_embed_ids)
            done = 0
            for i in range(0, total, batch_size):
                batch_ids = to_embed_ids[i:i + batch_size]
                texts = [expected[cid][0].text for cid in batch_ids]
                vecs = client.embed(texts, batch_size=batch_size)
                if dim is None and vecs.size:
                    dim = int(vecs.shape[1])
                for cid, vec in zip(batch_ids, vecs):
                    vec_by_id[cid] = vec.astype(np.float32).tobytes()
                done += len(batch_ids)
                if progress_cb:
                    progress_cb(done, total)
            if dim is None:
                dim = 0

        # isolation_level=None：autocommit，显式管理事务（BEGIN IMMEDIATE / COMMIT / ROLLBACK）。
        conn = sqlite3.connect(str(write_path), isolation_level=None)
        sync_ok = False
        pre_stat = None
        try:
            _ensure_schema(conn)
            cur = conn.cursor()

            if not full:
                # 记录连接期文件身份：_ensure_schema 已建表落盘，文件此刻必然存在。
                # COMMIT 前重新 stat 比对 (st_ino, st_dev)——并发 --full 的 os.replace
                # 换 inode 后，本连接的写会落在已 unlink 的旧 inode 上被静默丢弃。
                # （不能用 os.path.samefile(db_path, write_path)：增量下两者是同一路径，
                # 按路径 stat 两次永远相等，检测不到 fd 指向的旧 inode 已被换。）
                st = os.stat(str(db_path))
                pre_stat = (st.st_ino, st.st_dev)
                cur.execute("BEGIN IMMEDIATE")
                # diff 读（上面独立 conn）与本事务之间的并发修改，这里全量比对必然抓到，
                # 不会出现"基于过期快照的 lost update"。
                current = dict(cur.execute("SELECT id, text_hash FROM chunks"))
                if current != existing_hash:
                    diff_ids = [cid for cid in set(current) | set(existing_hash)
                                if current.get(cid) != existing_hash.get(cid)]
                    raise ConcurrentSyncError(
                        "并发写入避让：另一个进程在本次 diff 快照之后改了向量库（{} 处），"
                        "本次同步主动放弃，**库没有损坏、数据没有丢失**。\n"
                        "常见成因：手动跑 notes_embed.py 的同时，launchd 的 "
                        "com.xlbd.scholar-embed 被 literature_index.json 变动触发，两者叠跑。\n"
                        "对方那次同步已经把改动写进去了；要确认最终状态是否齐活，"
                        "跑 `notes_embed.py --dry-run` 看待嵌/待删是否为 0 即可。"
                        .format(len(diff_ids)))

            if to_embed_ids:
                upsert_sql = (
                    "INSERT INTO chunks ({cols}) VALUES ({qs}) "
                    "ON CONFLICT(id) DO UPDATE SET {updates}".format(
                        cols=", ".join(_CHUNK_COLUMNS),
                        qs=", ".join("?" for _ in _CHUNK_COLUMNS),
                        updates=", ".join(
                            "{0}=excluded.{0}".format(col) for col in _CHUNK_COLUMNS if col != "id"),
                    )
                )
                # 值元组也由 _CHUNK_COLUMNS 生成。此前这里是手写的列序，而上面的 SQL
                # 已经是生成的——2026-08-26 加 chapter/pages/book_key 三列时立刻炸成
                # 「statement uses 20 bindings, 17 supplied」。手写那一份就是模块头
                # 注释警告过的第四处列名清单。
                def _row(c: Chunk, h: str, vec) -> Tuple:
                    return tuple(vec if col == "vec" else h if col == "text_hash"
                                 else getattr(c, col) for col in _CHUNK_COLUMNS)

                cur.executemany(upsert_sql, (
                    _row(c, h, vec_by_id[cid])
                    for cid, (c, h) in ((cid, expected[cid]) for cid in to_embed_ids)
                ))

            if meta_update_ids:
                # 只刷元数据真变了的行：hash 相同且元数据相同的 2 万行不再每次全量
                # UPDATE（零变化同步的 churn 会放大 WAL/磁盘写且掩盖真实变更量）。
                cur.executemany(
                    "UPDATE chunks SET {} WHERE id=?".format(
                        ", ".join("{}=?".format(col) for col in _META_COLUMNS)),
                    [
                        _meta_tuple(c) + (c.id,)
                        for c, _ in (expected[cid] for cid in meta_update_ids)
                    ],
                )

            if to_delete_ids:
                cur.executemany("DELETE FROM chunks WHERE id=?", [(cid,) for cid in to_delete_ids])

            if dim is None:
                row = cur.execute("SELECT LENGTH(vec) FROM chunks LIMIT 1").fetchone()
                dim = (row[0] // 4) if row and row[0] else 0

            data_changed = bool(full or to_embed_ids or meta_update_ids or to_delete_ids)
            content_version = (
                uuid.uuid4().hex
                if (data_changed or not existing_content_version)
                else existing_content_version
            )

            _write_meta(conn, {
                "schema_version": str(SCHEMA_VERSION),
                "model": model,
                "dim": str(dim),
                "normalized": "l2",
                "built_at": datetime.now().isoformat(),
                "source_generated_at": index.get("generated_at") or "",
                "abstracts_generated_at": abstracts_generated_at or "",
                "content_version": content_version,
            })
            if not full:
                # 已知窗口（接受）：反向时序——增量先 COMMIT、--full 用更早的索引快照后
                # replace，会把这次增量结果短暂回退；下一轮增量 diff 自动补齐。
                # stat 比对与 COMMIT 之间仍有极窄竞态窗口，接受（--full 锁已排除双 full）。
                try:
                    st = os.stat(str(db_path))
                except FileNotFoundError:
                    raise VectorStoreError(
                        "向量库文件在同步期间消失（被删除或替换后清理）。本次增量已放弃，请重试。")
                if (st.st_ino, st.st_dev) != pre_stat:
                    raise ConcurrentSyncError(
                        "向量库文件被并发 --full 替换（inode 已换）。本次增量已放弃，请重试。")
                conn.execute("COMMIT")
            sync_ok = True
        except BaseException:
            if not full:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
        finally:
            conn.close()
            # tmp 清理必须在 conn.close() 之后：Windows 上删打开中的文件抛 PermissionError，
            # 且异常路径上它会**替换**真正的失败原因向上传播（掩盖 embed 维度错/磁盘满等）
            if not sync_ok and tmp_path is not None and tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

        if tmp_path is not None:
            # WAL sidecar 按**文件名**配对：旧库残留的 -wal 会在换上的新库上被错误回放
            # （SQLite 官方列明的损坏源）。替换前对旧库 checkpoint 清 WAL，替换后删残留。
            if db_path.exists():
                try:
                    old_conn = sqlite3.connect(str(db_path))
                    try:
                        old_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    finally:
                        old_conn.close()
                except sqlite3.DatabaseError:
                    pass
            os.replace(str(tmp_path), str(db_path))
            for sfx in ("-wal", "-shm"):
                try:
                    os.unlink(str(db_path) + sfx)
                except OSError:
                    pass

        # 仅在数据实际变动或缓存尚不存在时刷新 sidecar 加速缓存（best-effort）
        try:
            vec_cache, rec_cache = _cache_paths(db_path)
            if data_changed or not (vec_cache.exists() and rec_cache.exists()):
                store = VectorStore._load_from_sqlite(db_path)
                _write_cache_best_effort(db_path, store)
        except Exception as e:  # noqa: BLE001
            logger.debug("sync_store 刷新向量缓存跳过：{}", e)

        return stats
    finally:
        # 释放 --full 排他锁
        if lock_fd is not None:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                lock_fd.close()
            except Exception:
                pass
        elif lock_path is not None:
            # Windows fallback: 删除锁文件
            try:
                lock_path.unlink()
            except OSError:
                pass


def sync_store_best_effort(notes_dir, index: dict, settings, *,
                           notify_title: str, context: str) -> Optional[SyncStats]:
    """best-effort 向量库同步：入库/回填/手动精读收尾统一走这里。

    三条入库路径（周度 ingest_notes.py / 月度 backfill_notes.py / 手动 read_pdf.py）
    此前各自复制一份 8 行同款的「建 client → sync_store → finally close」，且已漂移出
    行为差异：read_pdf 的版本失败只 warning 不 notify——而它自己的 Y3 复审早已论证过
    「实际跑这条路径的是自动权限模式的 agent 会话，warning 没人看」，同一论证对向量
    同步等价成立。收敛到这里后 notify 是统一行为，不再看调用方记不记得。

    契约：向量库是索引的纯派生物，任何异常（Ollama 不可达 / 模型未 pull / 网络问题）
    只 log warning + 弹系统通知并返回 None——不抛、不改变调用方退出码、不中断主流程。
    遇到 ConcurrentSyncError（常见于 launchd com.xlbd.scholar-embed 并发抢先写完）时，
    先在当前连接上单次重试；若仍避让则只记 info 不弹系统通知，返回 None。
    成功返回 SyncStats。context 填主流程名（"入库"/"回填"/"手动精读归档"），
    notify_title 与调用方其它通知同名（如 "Scholar 周入库"）。
    """
    from ..utils.notify import notify
    try:
        from .embeddings import EmbeddingClient, resolve_embedding_base_url
        client = EmbeddingClient(
            base_url=resolve_embedding_base_url(settings.llm),
            model=settings.llm.embedding_model,
        )
        try:
            try:
                stats = sync_store(Path(notes_dir) / DB_NAME, index, client)
            except ConcurrentSyncError:
                stats = sync_store(Path(notes_dir) / DB_NAME, index, client)
        finally:
            client.close()
    except ConcurrentSyncError as e:
        logger.info("向量库同步避让（{}，已由并发进程处理）：{}".format(context, e))
        return None
    except Exception as e:
        logger.warning("向量库同步跳过（不影响{}）：{}".format(context, e))
        # 无人值守时 warning 没人看——弹系统通知（notify 自身失败静默，见 utils.notify）
        # 240 而非 120：本模块的闸消息把「怎么修」放在句尾（实测一条 202 字符的
        # ab: 删除闸消息在 120 处被砍成「…拒绝增量同步（批」，可操作部分一个字没露出来）。
        # 无人值守路径上 notify 是唯一出口，截掉修复指引等于这条通知白发。
        notify(notify_title, "向量库同步失败（{}已完成）：{}".format(context, str(e)[:240]))
        return None
    logger.info("向量库已同步：+{} 嵌入 / -{} 删除 / {} 元数据刷新".format(
        stats.embedded, stats.deleted, stats.meta_refreshed))
    return stats


def read_store_meta(db_path) -> Dict[str, str]:
    """只读 meta 表（供 --stats 用，不加载整表向量）。库不存在返回空 dict。"""
    db_path = Path(db_path)
    if not db_path.exists():
        return {}
    conn = sqlite3.connect(str(db_path))
    try:
        return _read_meta_dict(conn)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 内存检索 + Sidecar 零损加速缓存（float32 mmap + records pickle）
# ---------------------------------------------------------------------------

_RECORDS_CACHE_VERSION = 1


def _cache_paths(db_path: Path) -> Tuple[Path, Path]:
    db_path = Path(db_path)
    return (
        db_path.with_name(db_path.stem + ".vec.npy"),
        db_path.with_name(db_path.stem + ".records.pkl"),
    )


def _try_load_cache(
    db_path: Path, meta: Dict[str, str], row_count: int
) -> Optional[Tuple[List[dict], np.ndarray]]:
    cv = (meta.get("content_version") or "").strip()
    if not cv:
        return None
    vec_path, rec_path = _cache_paths(db_path)
    if not (vec_path.exists() and rec_path.exists()):
        return None
    dim = int(meta.get("dim") or 0)
    model = meta.get("model", "")
    schema_version = int(meta.get("schema_version") or 0)
    try:
        with open(str(rec_path), "rb") as fh:
            payload = pickle.load(fh)
        if not isinstance(payload, dict):
            return None
        if payload.get("version") != _RECORDS_CACHE_VERSION:
            return None
        if payload.get("content_version") != cv:
            return None
        if payload.get("schema_version") != schema_version:
            return None
        if payload.get("model") != model or payload.get("dim") != dim:
            return None
        if payload.get("n") != row_count:
            return None
        records = payload.get("records")
        if not isinstance(records, list) or len(records) != row_count:
            return None
        if dim and row_count:
            mat = np.load(str(vec_path), mmap_mode="r")
            if mat.shape != (row_count, dim) or mat.dtype != np.float32:
                return None
        else:
            mat = np.zeros((row_count, 0), dtype=np.float32)
        return records, mat
    except Exception as e:  # noqa: BLE001 —— 缓存失效/损坏一律静默退回 SQLite
        logger.debug("读取向量 sidecar 缓存失败，退回 SQLite：{}", e)
        return None


def _write_cache_best_effort(db_path: Path, store: "VectorStore") -> None:
    cv = (store.meta.get("content_version") or "").strip()
    if not cv:
        return
    vec_path, rec_path = _cache_paths(db_path)
    pid = os.getpid()
    tmp_vec = vec_path.with_name(vec_path.name + ".tmp-{}.npy".format(pid))
    tmp_rec = rec_path.with_name(rec_path.name + ".tmp-{}".format(pid))
    try:
        mat = np.ascontiguousarray(store.mat, dtype=np.float32)
        with open(str(tmp_vec), "wb") as fh:
            np.save(fh, mat, allow_pickle=False)
        payload = {
            "version": _RECORDS_CACHE_VERSION,
            "content_version": cv,
            "schema_version": int(store.meta.get("schema_version") or 0),
            "model": store.model,
            "dim": store.dim,
            "n": len(store.records),
            "records": store.records,
        }
        with open(str(tmp_rec), "wb") as fh:
            pickle.dump(payload, fh, protocol=pickle.HIGHEST_PROTOCOL)
        os.replace(str(tmp_vec), str(vec_path))
        os.replace(str(tmp_rec), str(rec_path))
    except Exception as e:  # noqa: BLE001 —— 只读目录或磁盘异常绝不阻塞加载
        logger.debug("写入向量 sidecar 缓存跳过：{}", e)
        for p in (tmp_vec, tmp_rec):
            if p.exists():
                try:
                    p.unlink()
                except OSError:
                    pass


class VectorStore:
    """整表精确检索：支持 float32 mmap + records pickle 旁挂缓存，25 万行内 matmul <60ms。"""

    MAX_IN_MEMORY_CHUNKS = 250000

    def __init__(self, meta: Dict[str, str], records: List[dict], mat: np.ndarray):
        self.meta = meta
        self.records = records          # 与 mat 行一一对应的 dict 列表
        self.mat = mat                  # (n, dim) float32，已 L2 归一（可为 mmap 只读）
        self.model = meta.get("model", "")
        self.dim = int(meta.get("dim") or 0)
        self._col_cache: Optional[dict] = None

    @classmethod
    def _read_meta_and_count(cls, db_path: Path) -> Tuple[Dict[str, str], int]:
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute("BEGIN")
            try:
                meta = {k: v for k, v in conn.execute("SELECT key, value FROM meta")}
            except sqlite3.OperationalError as e:
                if "no such table" in str(e):
                    meta = {}
                else:
                    raise
            if not meta:
                raise VectorStoreError(
                    "向量库为空/未初始化：{}\n跑：PYTHONPATH=. python scripts/notes_embed.py --full".format(
                        db_path))
            schema_version = int(meta.get("schema_version") or 0)
            if schema_version != SCHEMA_VERSION:
                raise VectorStoreError(
                    "向量库 schema 版本不兼容（库={}，代码期望={}），需要 --full 重建".format(
                        schema_version, SCHEMA_VERSION))
            row_count = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
            conn.execute("COMMIT")
            return meta, int(row_count)
        except sqlite3.OperationalError as e:
            raise VectorStoreError(
                "读取向量库失败（可能正被并发写/磁盘异常）：{}\n稍后重试或 `--full` 重建".format(e)
            ) from e
        finally:
            conn.close()

    @classmethod
    def _load_from_sqlite(cls, db_path: Path) -> "VectorStore":
        db_path = Path(db_path)
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute("BEGIN")
            try:
                meta = {k: v for k, v in conn.execute("SELECT key, value FROM meta")}
            except sqlite3.OperationalError as e:
                if "no such table" in str(e):
                    meta = {}
                else:
                    raise
            if not meta:
                raise VectorStoreError(
                    "向量库为空/未初始化：{}\n跑：PYTHONPATH=. python scripts/notes_embed.py --full".format(
                        db_path))
            schema_version = int(meta.get("schema_version") or 0)
            if schema_version != SCHEMA_VERSION:
                raise VectorStoreError(
                    "向量库 schema 版本不兼容（库={}，代码期望={}），需要 --full 重建".format(
                        schema_version, SCHEMA_VERSION))
            dim = int(meta.get("dim") or 0)
            row_count = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
            if row_count > cls.MAX_IN_MEMORY_CHUNKS:
                logger.warning(
                    "向量库行数 {} 超过内存阈值 {}，建议评估分片；"
                    "当前仍全量加载，若 OOM 请先清理旧库或缩小索引范围",
                    row_count, cls.MAX_IN_MEMORY_CHUNKS)
            cols = tuple(c for c in _CHUNK_COLUMNS if c != "text_hash")
            rows = conn.execute("SELECT {} FROM chunks".format(", ".join(cols))).fetchall()
            conn.execute("COMMIT")
        except sqlite3.OperationalError as e:
            raise VectorStoreError(
                "读取向量库失败（可能正被并发写/磁盘异常）：{}\n稍后重试或 `--full` 重建".format(e)
            ) from e
        finally:
            conn.close()

        n = len(rows)
        if n and not dim:
            raise VectorStoreError(
                "向量库 meta.dim=0 但有 {} 行 chunk，库损坏。请 `notes_embed.py --full` 重建。"
                .format(n))
        mat = np.zeros((n, dim), dtype=np.float32) if dim else np.zeros((n, 0), dtype=np.float32)
        records: List[dict] = []
        for i, row in enumerate(rows):
            rec = dict(zip(cols, row))
            cid, vec_blob = rec["id"], rec["vec"]
            if dim:
                if len(vec_blob) != dim * 4:
                    raise VectorStoreError(
                        "chunk '{}' 向量维度 {} 与 meta.dim {} 不符（{} 字节 ≠ {}*4）。"
                        "库可能混入旧模型残留，请 `notes_embed.py --full` 重建。"
                        .format(cid, len(vec_blob) // 4, dim, len(vec_blob), dim))
                mat[i] = np.frombuffer(vec_blob, dtype=np.float32)
            rec.pop("vec", None)
            rec["bucket"] = rec["bucket"].split(",") if rec.get("bucket") else []
            rec["has_full_text"] = bool(rec.get("has_full_text"))
            records.append(rec)
        return cls(meta=meta, records=records, mat=mat)

    @classmethod
    def load(cls, db_path) -> "VectorStore":
        db_path = Path(db_path)
        if not db_path.exists():
            raise VectorStoreError(
                "向量库不存在：{}\n先跑：PYTHONPATH=. python scripts/notes_embed.py".format(db_path))
        meta, row_count = cls._read_meta_and_count(db_path)
        if row_count > cls.MAX_IN_MEMORY_CHUNKS:
            logger.warning(
                "向量库行数 {} 超过内存阈值 {}，建议评估分片；"
                "当前仍全量加载，若 OOM 请先清理旧库或缩小索引范围",
                row_count, cls.MAX_IN_MEMORY_CHUNKS)
        fast = _try_load_cache(db_path, meta, row_count)
        if fast is not None:
            records, mat = fast
            return cls(meta=meta, records=records, mat=mat)
        store = cls._load_from_sqlite(db_path)
        _write_cache_best_effort(db_path, store)
        return store

    def __len__(self) -> int:
        return len(self.records)

    def search(self, query_vec: np.ndarray, mask: Optional[np.ndarray] = None,
               top_k: int = 50) -> List[Tuple[int, float]]:
        """query_vec 需已 L2 归一。mask 为布尔数组（True=参与检索），先过滤再算分——
        窄过滤不会因为"top-k 后再筛"而空手。返回 [(row_idx, cosine_score), ...] 降序。"""
        if len(self.records) == 0:
            return []
        scores = self.mat @ query_vec.astype(np.float32)
        if mask is not None:
            scores = np.where(mask, scores, -np.inf)
        k = min(top_k, len(scores)) if top_k > 0 else len(scores)
        idx = np.argpartition(-scores, k - 1)[:k] if k < len(scores) else np.arange(len(scores))
        idx = idx[np.argsort(-scores[idx])]
        return [(int(i), float(scores[i])) for i in idx if np.isfinite(scores[i])]

    def freshness_warning(self, index_generated_at: Optional[str],
                          abstracts_generated_at: Optional[str] = None) -> Optional[str]:
        """向量库落后当前索引时给一句提醒（不阻塞，stderr 打印用）。

        措辞必须点明**两类**后果。只说"可能漏掉最新入库内容"会把危害说轻：读者的
        合理反应是"那我先用着，反正只是不全"，于是照单全收地把检索结果粘进稿子。
        而陈旧库更严重的一面是 chunk 上的 citekey 可能是已改名/已删除的旧键——
        磁盘上根本不存在这个条目，pandoc --citeproc 会报 not found 并渲染成 (key?)。
        """
        src = self.meta.get("source_generated_at") or ""
        abstract_src = self.meta.get("abstracts_generated_at") or ""
        candidates = [x for x in (index_generated_at, abstracts_generated_at) if x]
        if not candidates:
            return None
        stale_source = bool(src and index_generated_at and src < index_generated_at)
        stale_abstracts = bool(abstract_src and abstracts_generated_at and abstract_src < abstracts_generated_at)
        if stale_source or stale_abstracts:
            return (
                "⚠️ 向量库落后于当前源文件（库快照 {} vs 当前 {}）：可能漏掉最新入库内容，"
                "且检索结果里的 citekey 可能是已改名/已删除的旧键"
                "（粘进 pandoc 稿会挂不上书目，渲染成 (key?)）。"
                "请跑 PYTHONPATH=. python scripts/notes_embed.py 增量同步".format(
                    src or abstract_src, ", ".join(candidates)))
        return None

    def freshness_lag_seconds(self, index_generated_at: Optional[str]) -> Optional[float]:
        """向量库快照比索引旧多少秒；不旧或两端时间戳缺失/解析不了都返回 None。

        与 freshness_warning 分开是因为两者服务的判断不同：warning 只回答"旧不旧"
        （字符串比较即可，ISO 8601 同长度时字典序等价于时间序），本函数回答"旧多少"，
        供无人值守的调用方按 STALE_DEGRADE_SECONDS 决定是提醒还是直接降级。
        注意 None 有歧义（不旧 / 解析不出），调用方要先用 freshness_warning 判定旧不旧，
        再用本函数取幅度；「已判定旧但取不到幅度」应按"超阈值"从严处理。
        """
        src = self.meta.get("source_generated_at") or ""
        if not src or not index_generated_at:
            return None
        try:
            t_src = datetime.fromisoformat(src)
            t_idx = datetime.fromisoformat(index_generated_at)
        except (TypeError, ValueError):
            return None
        delta = (t_idx - t_src).total_seconds()
        return delta if delta > 0 else None
