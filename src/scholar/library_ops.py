# -*- coding: utf-8 -*-
"""Library curation sidecar (`paper_meta.json`) operations.

Manages user curation metadata (`status`, `tags`, `project`, `priority_override`,
`note`) in `<notes_dir>/paper_meta.json` while keeping curation strictly
decoupled from index-level `RETRACTED` flags.
"""
from __future__ import annotations

import json
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple, Union

from .notes_index import INDEX_JSON, RETRACTED_FLAG, is_missing_citekey, keepers_by_citekey, load_index_file

META_FILENAME = "paper_meta.json"
ALL_REFS_BIB = "all_references.bib"
ABSTRACTS_JSON = "abstracts.json"
SCHEMA_VERSION = 1
VALID_STATUSES = ("active", "muted", "archived")
_VALID_STATUS_SET = frozenset(VALID_STATUSES)

_BIB_ENTRY_HEAD_RE = re.compile(r"@([A-Za-z]+)\s*([{(])")


def meta_path(notes_dir: Union[str, Path]) -> Path:
    """Return the `paper_meta.json` path under `notes_dir`."""
    return Path(notes_dir).expanduser() / META_FILENAME


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _validate_status(status: str) -> str:
    if not isinstance(status, str) or status not in _VALID_STATUS_SET:
        raise ValueError(
            "Invalid status {!r}; expected one of {}".format(status, list(VALID_STATUSES))
        )
    return status


def _normalize_citekeys(citekeys: Union[str, Iterable[str]]) -> List[str]:
    raw_list = [citekeys] if isinstance(citekeys, str) else list(citekeys)
    out: List[str] = []
    seen = set()
    for item in raw_list:
        ck = str(item or "").strip()
        if not ck:
            raise ValueError("citekey must be a non-empty string")
        if ck not in seen:
            seen.add(ck)
            out.append(ck)
    return out


def _normalize_tags(tags: Union[str, Iterable[str]]) -> List[str]:
    raw_list = [tags] if isinstance(tags, str) else list(tags)
    out: List[str] = []
    seen = set()
    for item in raw_list:
        tag = str(item or "").strip()
        if tag and tag not in seen:
            seen.add(tag)
            out.append(tag)
    return out


def is_entry_retracted(entry: Dict[str, Any]) -> bool:
    """Return True if an index entry is marked retracted via any supported field."""
    flags = {str(f).upper() for f in (entry.get("flags") or [])}
    return bool(
        entry.get("retracted")
        or str(entry.get("status") or "").upper() == RETRACTED_FLAG
        or RETRACTED_FLAG in flags
    )


def _normalize_record(raw: Any) -> Dict[str, Any]:
    rec = raw if isinstance(raw, dict) else {}
    status = rec.get("status") or "active"
    if not isinstance(status, str) or status not in _VALID_STATUS_SET:
        status = "active"
    return {
        "status": status,
        "tags": _normalize_tags(rec.get("tags") or []),
        "project": str(rec.get("project") or "").strip(),
        "priority_override": str(rec.get("priority_override") or "").strip(),
        "note": "" if rec.get("note") is None else str(rec.get("note")),
        "updated_at": str(rec.get("updated_at") or ""),
    }


def _extract_papers_map(meta: Any) -> Dict[str, Any]:
    if not isinstance(meta, dict):
        return {}
    if "papers" in meta and isinstance(meta["papers"], dict):
        return meta["papers"]
    if "version" in meta:
        return {}
    return meta


def load_paper_meta(notes_dir: Union[str, Path]) -> Dict[str, Any]:
    """Load `paper_meta.json`, returning an empty version-1 skeleton if missing."""
    path = meta_path(notes_dir)
    if not path.exists():
        return {"version": SCHEMA_VERSION, "papers": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError("Failed to parse {}: {}".format(path, exc)) from exc
    if not isinstance(data, dict):
        raise ValueError("Invalid {} structure: root must be a JSON object".format(path))
    raw_papers = data.get("papers")
    if raw_papers is None:
        raw_papers = {}
    if not isinstance(raw_papers, dict):
        raise ValueError("Invalid {} structure: 'papers' must be an object".format(path))
    papers = {
        str(k): _normalize_record(v)
        for k, v in raw_papers.items()
        if str(k).strip()
    }
    return {
        "version": int(data.get("version") or SCHEMA_VERSION),
        "papers": papers,
    }


def save_paper_meta(notes_dir: Union[str, Path], data: Dict[str, Any]) -> Path:
    """Atomically write `paper_meta.json` using `.tmp-{pid}-{tid}` + `os.replace`."""
    if not isinstance(data, dict):
        raise ValueError("paper_meta payload must be a dict")
    raw_papers = data.get("papers")
    if raw_papers is None:
        raw_papers = {}
    if not isinstance(raw_papers, dict):
        raise ValueError("paper_meta 'papers' field must be a dict")

    normalized_papers: Dict[str, Dict[str, Any]] = {}
    for ck, rec in raw_papers.items():
        key = str(ck or "").strip()
        if not key:
            raise ValueError("paper_meta keys must be non-empty strings")
        if not isinstance(rec, dict):
            raise ValueError("paper_meta record for {!r} must be a dict".format(key))
        raw_status = rec.get("status")
        if raw_status is not None:
            _validate_status(raw_status)
        normalized_papers[key] = _normalize_record(rec)

    payload = {
        "version": int(data.get("version") or SCHEMA_VERSION),
        "papers": normalized_papers,
    }

    target = meta_path(notes_dir)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(
        "{}.tmp-{}-{}".format(target.name, os.getpid(), threading.get_ident())
    )
    content = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    return target


def get_paper_meta(meta: Dict[str, Any], citekey: str) -> Dict[str, Any]:
    """Return normalized curation metadata for `citekey` with safe defaults."""
    papers = _extract_papers_map(meta)
    return _normalize_record(papers.get(citekey))


def validate_keeper_citekeys(notes_dir: Union[str, Path], citekeys: Union[str, Iterable[str]]) -> None:
    """Validate the entire CLI batch before changing paper_meta.json."""
    index, error = load_index_file(Path(notes_dir).expanduser() / INDEX_JSON)
    if error:
        raise ValueError(error)
    keepers = keepers_by_citekey(index)
    unknown = [key for key in _normalize_citekeys(citekeys) if key not in keepers]
    if unknown:
        raise ValueError("Unknown keeper citekey(s): {}".format(", ".join(unknown)))


def _update_records(
    notes_dir: Union[str, Path],
    citekeys: Union[str, Iterable[str]],
    mutator,
) -> Dict[str, Any]:
    keys = _normalize_citekeys(citekeys)
    data = load_paper_meta(notes_dir)
    if not keys:
        return data
    now = _now_iso()
    papers = data["papers"]
    for ck in keys:
        rec = _normalize_record(papers.get(ck))
        mutator(rec)
        rec["updated_at"] = now
        papers[ck] = rec
    save_paper_meta(notes_dir, data)
    return data


def bulk_update_status(
    notes_dir: Union[str, Path],
    citekeys: Union[str, Iterable[str]],
    status: str,
) -> Dict[str, Any]:
    """Set curation visibility `status` for one or more citekeys."""
    clean_status = _validate_status(status)

    def _apply(rec: Dict[str, Any]) -> None:
        rec["status"] = clean_status

    return _update_records(notes_dir, citekeys, _apply)


def set_status(
    notes_dir: Union[str, Path],
    citekeys: Union[str, Iterable[str]],
    status: str,
) -> Dict[str, Any]:
    """Set curation visibility `status` for one or more citekeys."""
    return bulk_update_status(notes_dir, citekeys, status)


def add_tags(
    notes_dir: Union[str, Path],
    citekeys: Union[str, Iterable[str]],
    tags: Union[str, Iterable[str]],
) -> Dict[str, Any]:
    """Add `tags` (deduplicated, preserving order) to one or more citekeys."""
    to_add = _normalize_tags(tags)
    if not to_add:
        _normalize_citekeys(citekeys)
        return load_paper_meta(notes_dir)

    def _apply(rec: Dict[str, Any]) -> None:
        existing = list(rec["tags"])
        seen = set(existing)
        for tag in to_add:
            if tag not in seen:
                seen.add(tag)
                existing.append(tag)
        rec["tags"] = existing

    return _update_records(notes_dir, citekeys, _apply)


def remove_tags(
    notes_dir: Union[str, Path],
    citekeys: Union[str, Iterable[str]],
    tags: Union[str, Iterable[str]],
) -> Dict[str, Any]:
    """Remove `tags` from one or more citekeys."""
    keys = _normalize_citekeys(citekeys)
    to_remove = set(_normalize_tags(tags))
    data = load_paper_meta(notes_dir)
    if not keys or not to_remove:
        return data
    now = _now_iso()
    papers = data["papers"]
    changed = False
    for ck in keys:
        if ck not in papers:
            continue
        rec = _normalize_record(papers[ck])
        updated = [t for t in rec["tags"] if t not in to_remove]
        if updated != rec["tags"]:
            rec["tags"] = updated
            rec["updated_at"] = now
            papers[ck] = rec
            changed = True
    if changed:
        save_paper_meta(notes_dir, data)
    return data


def set_project(
    notes_dir: Union[str, Path],
    citekeys: Union[str, Iterable[str]],
    project: str,
) -> Dict[str, Any]:
    """Assign `project` name (empty string clears) to one or more citekeys."""
    clean_project = "" if project is None else str(project).strip()

    def _apply(rec: Dict[str, Any]) -> None:
        rec["project"] = clean_project

    return _update_records(notes_dir, citekeys, _apply)


def set_priority_override(
    notes_dir: Union[str, Path],
    citekeys: Union[str, Iterable[str]],
    priority: str,
) -> Dict[str, Any]:
    """Set `priority_override` (empty string clears) for one or more citekeys."""
    clean_priority = "" if priority is None else str(priority).strip()

    def _apply(rec: Dict[str, Any]) -> None:
        rec["priority_override"] = clean_priority

    return _update_records(notes_dir, citekeys, _apply)


def set_note(
    notes_dir: Union[str, Path],
    citekey: str,
    note: str,
) -> Dict[str, Any]:
    """Set free-text `note` for a single citekey."""
    if not isinstance(citekey, str) or not citekey.strip():
        raise ValueError("citekey must be a non-empty string")
    clean_note = "" if note is None else str(note).strip()

    def _apply(rec: Dict[str, Any]) -> None:
        rec["note"] = clean_note

    return _update_records(notes_dir, [citekey.strip()], _apply)


def filter_citekeys(
    index_entries: Union[Sequence[Dict[str, Any]], Dict[str, Any]],
    meta: Dict[str, Any],
    *,
    status: str = "active",
    tags: Optional[Union[str, Iterable[str]]] = None,
    project: Optional[str] = None,
    include_retracted: bool = False,
    include_duplicates: bool = False,
) -> List[Dict[str, Any]]:
    """Filter index entries by curation status, tags, and project.

    Tag matching uses subset semantics (`set(tags) <= set(entry_tags)`), requiring
    all requested tags to be present on an entry. Retracted entries are always
    excluded unless `include_retracted=True`, regardless of `paper_meta` status
    or `status="all"`.
    """
    if status != "all":
        _validate_status(status)

    if isinstance(index_entries, dict) and isinstance(index_entries.get("papers"), list):
        entries = index_entries["papers"]
    else:
        entries = index_entries

    req_tags = set(_normalize_tags(tags)) if tags is not None else set()
    req_project = str(project).strip() if project is not None and str(project).strip() else None

    out: List[Dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if not include_duplicates and entry.get("duplicate_of"):
            continue
        ck = entry.get("citekey")
        if not ck or is_missing_citekey(entry):
            continue
        if not include_retracted and is_entry_retracted(entry):
            continue

        cmeta = get_paper_meta(meta, ck)
        if status != "all" and cmeta["status"] != status:
            continue
        if req_tags and not (req_tags <= set(cmeta["tags"])):
            continue
        if req_project is not None and cmeta["project"] != req_project:
            continue
        out.append(entry)
    return out


def _read_index_papers(notes_dir: Union[str, Path]) -> Tuple[List[Dict[str, Any]], bool]:
    idx_path = Path(notes_dir).expanduser() / INDEX_JSON
    if not idx_path.exists():
        return [], False
    try:
        data = json.loads(idx_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError("Failed to parse {}: {}".format(idx_path, exc)) from exc
    if not isinstance(data, dict) or not isinstance(data.get("papers"), list):
        raise ValueError("Invalid {} structure: missing 'papers' list".format(idx_path))
    return [e for e in data["papers"] if isinstance(e, dict)], True


def _read_abstracts_keys(notes_dir: Union[str, Path]) -> set:
    abs_path = Path(notes_dir).expanduser() / ABSTRACTS_JSON
    if not abs_path.exists():
        return set()
    try:
        data = json.loads(abs_path.read_text(encoding="utf-8"))
        raw = data.get("abstracts") if isinstance(data, dict) else None
        if not isinstance(raw, dict):
            return set()
        return {
            k for k, v in raw.items()
            if isinstance(v, dict) and isinstance(v.get("abstract"), str) and v["abstract"].strip()
        }
    except Exception:
        return set()


def _has_abstract(entry: Dict[str, Any], abstract_keys: set) -> bool:
    if str(entry.get("abstract") or "").strip():
        return True
    try:
        if int(entry.get("abstract_len") or 0) > 0:
            return True
    except (TypeError, ValueError):
        pass
    dk = entry.get("dedup_key")
    return bool(dk and dk in abstract_keys)


def audit_library_health(notes_dir: Union[str, Path]) -> Dict[str, Any]:
    """Read-only health audit combining `literature_index.json` and `paper_meta.json`."""
    papers, _ = _read_index_papers(notes_dir)
    meta = load_paper_meta(notes_dir)
    meta_papers = _extract_papers_map(meta)
    abstract_keys = _read_abstracts_keys(notes_dir)

    keeper_entries: List[Dict[str, Any]] = []
    duplicate_entries: List[Dict[str, Any]] = []
    for entry in papers:
        if entry.get("duplicate_of"):
            duplicate_entries.append(entry)
        else:
            keeper_entries.append(entry)

    active = muted = archived = retracted = 0
    missing_abstract = missing_doi = 0
    retracted_citekeys_set = set()
    keeper_citekeys = set()

    for entry in keeper_entries:
        ck = entry.get("citekey")
        if ck:
            keeper_citekeys.add(ck)
        if is_entry_retracted(entry):
            retracted += 1
            if ck:
                retracted_citekeys_set.add(ck)
            continue

        status = get_paper_meta(meta, ck or "")["status"]
        if status == "muted":
            muted += 1
        elif status == "archived":
            archived += 1
        else:
            active += 1

        if not _has_abstract(entry, abstract_keys):
            missing_abstract += 1
        if not str(entry.get("doi") or "").strip():
            missing_doi += 1

    duplicate_citekeys_set = set()
    for entry in duplicate_entries:
        ck = entry.get("citekey")
        if ck:
            duplicate_citekeys_set.add(ck)
        if is_entry_retracted(entry) and ck:
            retracted_citekeys_set.add(ck)

    stale_meta_keys = sorted(k for k in meta_papers if k not in keeper_citekeys)

    return {
        "total_entries": len(papers),
        "keepers": len(keeper_entries),
        "duplicates": len(duplicate_entries),
        "active": active,
        "muted": muted,
        "archived": archived,
        "retracted": retracted,
        "missing_abstract": missing_abstract,
        "missing_doi": missing_doi,
        "stale_meta_keys": stale_meta_keys,
        "retracted_citekeys": sorted(retracted_citekeys_set),
        "duplicate_citekeys": sorted(duplicate_citekeys_set),
    }


def library_stats(notes_dir: Union[str, Path]) -> Dict[str, Any]:
    """Return curation and index statistics for `notes_dir` (read-only)."""
    health = audit_library_health(notes_dir)
    papers, index_exists = _read_index_papers(notes_dir)
    meta = load_paper_meta(notes_dir)
    live_keepers = filter_citekeys(papers, meta, status="all", include_retracted=False)

    tag_counts: Dict[str, int] = {}
    project_counts: Dict[str, int] = {}
    tagged_papers = 0
    priority_overrides = 0
    noted_papers = 0

    for entry in live_keepers:
        cmeta = get_paper_meta(meta, entry["citekey"])
        if cmeta["tags"]:
            tagged_papers += 1
            for tag in cmeta["tags"]:
                tag_counts[tag] = tag_counts.get(tag, 0) + 1
        if cmeta["project"]:
            proj = cmeta["project"]
            project_counts[proj] = project_counts.get(proj, 0) + 1
        if cmeta["priority_override"]:
            priority_overrides += 1
        if cmeta["note"]:
            noted_papers += 1

    return {
        "index_exists": index_exists,
        "total_entries": health["total_entries"],
        "keepers": health["keepers"],
        "duplicates": health["duplicates"],
        "active": health["active"],
        "muted": health["muted"],
        "archived": health["archived"],
        "retracted": health["retracted"],
        "tagged_papers": tagged_papers,
        "priority_overrides": priority_overrides,
        "noted_papers": noted_papers,
        "projects": dict(sorted(project_counts.items())),
        "tags": dict(sorted(tag_counts.items(), key=lambda kv: (-kv[1], kv[0]))),
    }


def _scan_bib_blocks(text: str) -> Dict[str, str]:
    """Extract raw `@type{citekey, ...}` blocks keyed by citekey."""
    blocks: Dict[str, str] = {}
    pos = 0
    length = len(text)
    while pos < length:
        match = _BIB_ENTRY_HEAD_RE.search(text, pos)
        if not match:
            break
        etype = match.group(1).lower()
        open_ch = match.group(2)
        close_ch = "}" if open_ch == "{" else ")"
        start = match.start()
        idx = match.end()
        depth = 1
        in_quote = False
        while idx < length and depth > 0:
            ch = text[idx]
            if ch == "\\":
                idx += 2
                continue
            if open_ch == "{" and ch == '"' and depth == 1:
                in_quote = not in_quote
            elif not in_quote:
                if ch == open_ch:
                    depth += 1
                elif ch == close_ch:
                    depth -= 1
            idx += 1
        pos = idx
        if depth != 0 or etype in ("comment", "preamble", "string"):
            continue
        inner = text[match.end():idx - 1]
        comma_idx = inner.find(",")
        if comma_idx < 0:
            continue
        key = inner[:comma_idx].strip()
        if key and key not in blocks:
            blocks[key] = text[start:idx].strip()
    return blocks


_BIB_BARE_SPECIAL_RE = re.compile(r"(?<!\\)([{}%])")
_BIB_KEY_UNSAFE_RE = re.compile(r"[,{}\s]+")


def _clean_bib_val(val: Any) -> str:
    return " ".join(str(val or "").split())


def _escape_bib_val(val: str) -> str:
    """转义裸 `{` / `}` / `%`，字段值无法提前闭合 `{...}` 或注入新的 `@entry`。"""
    return _BIB_BARE_SPECIAL_RE.sub(r"\\\1", val)


def _synthesize_bibtex_entry(entry: Dict[str, Any]) -> str:
    ck = _BIB_KEY_UNSAFE_RE.sub("", str(entry["citekey"]))
    etype_raw = str(entry.get("entry_type") or "").strip().lower()
    if etype_raw == "book":
        bib_type = "book"
    elif etype_raw == "chapter":
        bib_type = "incollection"
    elif str(entry.get("journal") or "").strip():
        bib_type = "article"
    else:
        bib_type = "misc"

    fields: List[Tuple[str, str]] = []
    title = _clean_bib_val(entry.get("title"))
    if title:
        fields.append(("title", title))

    authors = entry.get("authors")
    if isinstance(authors, (list, tuple)):
        author_str = " and ".join(_clean_bib_val(a) for a in authors if _clean_bib_val(a))
    else:
        author_str = _clean_bib_val(authors)
    if author_str:
        fields.append(("author", author_str))

    editors = entry.get("editors")
    if isinstance(editors, (list, tuple)):
        editor_str = " and ".join(_clean_bib_val(ed) for ed in editors if _clean_bib_val(ed))
        if editor_str:
            fields.append(("editor", editor_str))

    if entry.get("year"):
        fields.append(("year", str(entry["year"]).strip()))

    if bib_type == "incollection" and _clean_bib_val(entry.get("container_title")):
        fields.append(("booktitle", _clean_bib_val(entry.get("container_title"))))
    elif bib_type == "article" and _clean_bib_val(entry.get("journal")):
        fields.append(("journal", _clean_bib_val(entry.get("journal"))))

    if _clean_bib_val(entry.get("publisher")):
        fields.append(("publisher", _clean_bib_val(entry.get("publisher"))))
    if _clean_bib_val(entry.get("volume")):
        fields.append(("volume", _clean_bib_val(entry.get("volume"))))
    if _clean_bib_val(entry.get("issue")):
        fields.append(("number", _clean_bib_val(entry.get("issue"))))
    pages = _clean_bib_val(entry.get("pages") or entry.get("page_range"))
    if pages:
        fields.append(("pages", pages))
    if _clean_bib_val(entry.get("doi")):
        fields.append(("doi", _clean_bib_val(entry.get("doi"))))
    if _clean_bib_val(entry.get("isbn")):
        fields.append(("isbn", _clean_bib_val(entry.get("isbn"))))
    if _clean_bib_val(entry.get("arxiv_id")):
        fields.append(("eprint", _clean_bib_val(entry.get("arxiv_id"))))
        fields.append(("archivePrefix", "arXiv"))
    if _clean_bib_val(entry.get("url")):
        fields.append(("url", _clean_bib_val(entry.get("url"))))

    lines = ["@{}{{{},".format(bib_type, ck)]
    for i, (fname, fval) in enumerate(fields):
        comma = "," if i < len(fields) - 1 else ""
        lines.append("  {} = {{{}}}{}".format(fname, _escape_bib_val(fval), comma))
    lines.append("}")
    return "\n".join(lines)


def export_filtered_bib(
    notes_dir: Union[str, Path],
    *,
    tags: Optional[Union[str, Iterable[str]]] = None,
    project: Optional[str] = None,
    status: str = "active",
    include_retracted: bool = False,
) -> str:
    """Export BibTeX entries matching filters from `all_references.bib` or index fields."""
    papers, _ = _read_index_papers(notes_dir)
    meta = load_paper_meta(notes_dir)
    matched = filter_citekeys(
        papers,
        meta,
        status=status,
        tags=tags,
        project=project,
        include_retracted=include_retracted,
    )
    if not matched:
        return ""

    bib_path = Path(notes_dir).expanduser() / ALL_REFS_BIB
    bib_blocks: Dict[str, str] = {}
    if bib_path.exists():
        bib_blocks = _scan_bib_blocks(bib_path.read_text(encoding="utf-8"))

    exported: List[str] = []
    seen = set()
    for entry in matched:
        ck = entry["citekey"]
        if ck in seen:
            continue
        seen.add(ck)
        if ck in bib_blocks:
            exported.append(bib_blocks[ck])
        else:
            exported.append(_synthesize_bibtex_entry(entry))
    return "\n\n".join(exported) + "\n"


# Pandoc 引用键：字母/数字/下划线开头，内部可含 :.#$%&-+?<>~/，末尾标点不属于键。
# 前面紧邻单词字符、`.`、`@` 或 `\` 的 `@` 不算引用（邮箱 word@domain.tld、LaTeX `\@`）。
_MD_CITE_RE = re.compile(r"(?<![\w.@\\])@([A-Za-z0-9_][\w:.#$%&\-+?<>~/]*)")
_MD_KEY_TRAILING = ":.#$%&-+?<>~/"
# natbib / biblatex 引用命令：\cite \citep \citet \parencite \textcite \autocite \nocite …
_TEX_CITE_RE = re.compile(r"\\[a-zA-Z]*cite[a-zA-Z]*\*?(?:\[[^\]]*\])*\{([^}]*)\}")
CITE_STATUSES = ("ok", "retracted", "duplicate", "muted", "archived", "missing")


def extract_manuscript_citekeys(text: str, *, latex_only: bool = False) -> List[str]:
    """按出现顺序提取稿件中的引用键（Markdown `@key` 与 LaTeX `\\cite*{a,b}`）。"""
    keys: List[str] = []
    for m in _TEX_CITE_RE.finditer(text):
        keys.extend(k.strip() for k in m.group(1).split(",") if k.strip() not in ("", "*"))
    if not latex_only:
        for m in _MD_CITE_RE.finditer(text):
            key = m.group(1).rstrip(_MD_KEY_TRAILING)
            if key:
                keys.append(key)
    return keys


def check_manuscript_cites(
    notes_dir: Union[str, Path], paths: Sequence[Union[str, Path]]
) -> Dict[str, Any]:
    """对照 `literature_index.json` 与 `paper_meta.json` 检查稿件引用键的状态。

    每个键归入 ok / retracted / duplicate（附 keeper）/ muted / archived / missing。
    `.tex` 文件只取 `\\cite`，其余文件同时取 Markdown `@key` 与 `\\cite`。
    文件不存在时抛 FileNotFoundError。
    """
    files = [Path(p).expanduser() for p in paths]
    for f in files:
        if not f.is_file():
            raise FileNotFoundError(str(f))

    papers, _ = _read_index_papers(notes_dir)
    meta = load_paper_meta(notes_dir)
    by_ref = {
        "{}@{}".format(e["dedup_key"], e["month"]): e
        for e in papers
        if not e.get("duplicate_of") and e.get("dedup_key") and e.get("month")
    }
    by_key: Dict[str, Dict[str, Any]] = {}
    for e in papers:
        ck = e.get("citekey")
        if not ck or is_missing_citekey(e):
            continue
        # 同一键既有 keeper 又有重复条目时以 keeper 为准
        if ck not in by_key or (by_key[ck].get("duplicate_of") and not e.get("duplicate_of")):
            by_key[ck] = e

    found: Dict[str, Dict[str, Any]] = {}
    for f in files:
        text = f.read_text(encoding="utf-8")
        for ck in extract_manuscript_citekeys(text, latex_only=f.suffix.lower() == ".tex"):
            rec = found.setdefault(ck, {"citekey": ck, "count": 0, "files": []})
            rec["count"] += 1
            if str(f) not in rec["files"]:
                rec["files"].append(str(f))

    summary = {s: 0 for s in CITE_STATUSES}
    for ck, rec in found.items():
        entry = by_key.get(ck)
        if entry is None:
            rec["status"] = "missing"
        elif is_entry_retracted(entry):
            rec["status"] = "retracted"
        elif entry.get("duplicate_of"):
            keeper = by_ref.get(entry["duplicate_of"])
            rec["keeper"] = keeper.get("citekey") if keeper else None
            if keeper and is_entry_retracted(keeper):
                rec["status"] = "retracted"
                rec["via_duplicate"] = True
            else:
                rec["status"] = "duplicate"
        else:
            status = get_paper_meta(meta, ck)["status"]
            rec["status"] = status if status in ("muted", "archived") else "ok"
        summary[rec["status"]] += 1

    return {
        "files": [str(f) for f in files],
        "citations": sorted(found.values(), key=lambda r: r["citekey"]),
        "summary": summary,
        "failed": bool(summary["retracted"] or summary["missing"]),
    }
