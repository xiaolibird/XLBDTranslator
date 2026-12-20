# -*- coding: utf-8 -*-
"""研究方向单点与多主题配置加载器。

支持两层模式：
1. 默认配置 `config/research_profile.yaml`（profile 名为 `"default"`），保持现有行为与测试契约。
2. 命名 profile `config/profiles/<name>.yaml`：
   - 默认以 `"default"`（或 `extends:` 指定的父 profile）为基底深度合并，`key: null` 表示删除继承键；
   - `standalone: true` 表示从零定义新研究主题，不继承默认方向与黑名单词表。

激活优先级：显式参数 > 环境变量 `SCHOLAR_PROFILE` > `config/active_profile` > `"default"`。
"""
import copy
from functools import lru_cache
import os
from pathlib import Path
import re
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple, Union

from .paths import repo_path
from ..utils.logger import get_logger

try:
    import yaml
except ImportError:  # pragma: no cover - 兜底：环境缺 pyyaml 时不炸，直接落内嵌默认
    yaml = None

logger = get_logger("research_profile")

PROFILE_FILE = repo_path("config/research_profile.yaml")
PROFILES_DIR = repo_path("config/profiles")
ACTIVE_PROFILE_FILE = repo_path("config/active_profile")
DEFAULT_PROFILE_NAME = "default"
ENV_PROFILE_KEY = "SCHOLAR_PROFILE"

_VALID_PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
_PROFILE_CACHE_EPOCH = 0

_DEFAULT_DANGER_FLAGS = (
    'R1. 文中主张 "attention weights reveal causal structure" 或\n'
    '    "causal graph learned from observational EHR" → 标记为\n'
    '    OVERCLAIM_PRECEDENT（可作为本文 scope statement 的反例引用）。\n'
    'R2. 文中提供与本文相反的实证结论 → 标记为 THREAT。\n'
    'R3. 已使用 ≥3 个独立数据库做外部验证 → 标记为 BENCHMARK。'
)

_STANDALONE_DANGER_FLAGS = (
    "R1. 文中出现方法学/因果结论明显越界声明 → 标记为 OVERCLAIM_PRECEDENT。\n"
    "R2. 文中提供与本研究主线相反的实证结论 → 标记为 THREAT。\n"
    "R3. 已使用 ≥3 个独立数据集/队列做外部验证 → 标记为 BENCHMARK。"
)

_DEFAULT_FEW_SHOT_EXAMPLES = """# 示例（少样本裁决参考，仅校准边界，不得机械模仿命中词）
以下 4 条为典型边界案例：X2（纯填补增量）与 B（缺失感知建模）的分界、证据不足时的
MAYBE、以及 THREAT 且 MUST_ENGAGE 的反例捕获。示例 id 特意取六位数 900001-900004 区间：
PubMed esearch 单次 retmax 硬上限 10000，真实输入 id 物理上不可能进入六位数区间，与
示例 id 不存在碰撞风险；**输出中不得出现示例 id，只输出 `## 待裁决论文` 中出现过的 id**。

输入：
```json
[
  {"id": 900001, "title": "ImputeFormer: A Transformer Imputer for Multivariate Clinical Time Series",
   "abstract": "We propose a new transformer-based imputer achieving 12% lower RMSE than SAITS on MIMIC-IV vitals, with no downstream prediction task evaluated."},
  {"id": 900002, "title": "Mask-Aware Attention for ICU Mortality Prediction under Missing Labs",
   "abstract": "We embed a learnable per-feature missingness mask into the attention mechanism of an ICU mortality model, showing the mask itself carries prognostic signal beyond imputation quality."},
  {"id": 900003, "title": "Association between Nurse Staffing Ratios and Sepsis Outcomes: A Single-Center Cohort",
   "abstract": "Retrospective cohort of 800 patients; abstract does not report missing-data handling or model details, unclear whether missingness was analyzed."},
  {"id": 900004, "title": "Attention Weights in EHR Transformers Do Not Recover the True Causal Graph",
   "abstract": "We show empirically that attention weights from EHR transformer models fail to recover ground-truth causal structure in semi-synthetic experiments, contradicting prior claims of causal interpretability."}
]
```

输出：
```json
{
  "verdicts": [
    {"id": 900001, "decision": "EXCLUDE", "bucket": [], "exclude_reason": "X2", "flags": [], "role": "NONE",
     "one_line": "纯填补 RMSE 增量，无下游/机制分析", "confidence": 0.85},
    {"id": 900002, "decision": "INCLUDE", "bucket": ["B"], "exclude_reason": null, "flags": [], "role": "CITE_SUPPORT",
     "one_line": "缺失掩码嵌入具预后信号，非单纯插补", "confidence": 0.8},
    {"id": 900003, "decision": "MAYBE", "bucket": [], "exclude_reason": null, "flags": [], "role": "BACKGROUND",
     "one_line": "摘要未披露缺失处理方式，证据不足判定", "confidence": 0.3},
    {"id": 900004, "decision": "INCLUDE", "bucket": ["E"], "exclude_reason": null, "flags": ["THREAT"], "role": "MUST_ENGAGE",
     "one_line": "反例：attention 权重不可靠恢复因果图，须正面应对", "confidence": 0.9}
  ]
}
```"""

# 内嵌默认：逐字对应 config/research_profile.yaml 的默认值。
_DEFAULT_PROFILE: Dict[str, Any] = {
    "interests": (
        "论文主题：EHR 缺失机制（MNAR）与「缺失条件依赖结构」的跨中心可迁移性；"
        "定位为 causal hypothesis generation，不做 causal identification。"
        "基础工作：MA-GCT（特征专属可学习掩码嵌入 + Guide/Prior 注意力约束）。"
    ),
    "inclusion_dims": (
        "# 纳入维度（命中任一 → 进入候选池）\n"
        "A. 缺失机制方法学：MNAR / MAR、missingness mechanism diagnosis、\n"
        "   Little's test、informative missingness、missingness indicator、\n"
        "   missingness as signal / mask、imputation distortion。\n"
        "B. 缺失感知建模：missingness-aware architecture、mask embedding、\n"
        "   learnable mask token、attention with missing input、\n"
        "   graph learning with attribute missing、feature propagation。\n"
        "C. 缺失 × 因果：missingness graph (m-graph)、MNAR identifiability、\n"
        "   causal discovery under missing data、test-order / measurement confounding、\n"
        "   missingness indicators as DAG nodes。\n"
        "D. 跨域/跨中心迁移：transportability、domain shift / dataset shift、\n"
        "   external validation across databases、LODO、site heterogeneity、\n"
        "   distribution shift in EHR。\n"
        "E. 对抗性证据（**必须捕获，不得因“结论与本文相反”而排除**）：\n"
        "   声称因果特征集不提升泛化、causal features vs. all features、\n"
        "   attention ≠ causality、可解释性权重的可靠性质疑。\n"
        "F. venue 基准：多库大规模 ICU 预测验证（MIMIC-IV / eICU / AmsterdamUMCdb / HiRID）。\n"
        "G. 临床落地场景：sepsis subphenotype、AKI、CKD/透析、ICU 死亡率预测。\n"
        "H. 重症/急诊/肾脏临床研究（收为主线，用于观察真实研究的纳排与预处理做法）：\n"
        "   ICU / sepsis / ARDS / AKI / CRRT / 急诊队列研究、评分（SOFA 等）开发与外部验证、\n"
        "   轨迹表型、液体与通气管理的观察性研究；关注其纳入排除标准、缺失处理、\n"
        "   数据预处理与队列构建。即使没有方法学贡献也纳入。\n"
        "I. 与本线相邻的方法基础：表格基础模型（TabPFN 系）、算法公平性与因果公平、\n"
        "   生成式建模基础方法（flow matching / diffusion，作为生成式插补的底层）、\n"
        "   医学基础模型的表示比较与评估方法（含影像/病理，不受 X1 约束）。"
    ),
    "exclusion_dims": (
        "# 排除维度（命中 → drop，除非同时强命中 A/C/E）\n"
        "X1. 纯影像 / 基因组 / 单细胞 / 蛋白组，无表格型 EHR。\n"
        "X2. 时序填补方法本身的增量改进（新 imputer + 更低 RMSE），无下游/机制分析。\n"
        "X3. 综述/观点文，且不提供可引用的定量证据或分类框架。\n"
        "X4. LLM/foundation model 通用能力，未涉及缺失或迁移。\n"
        "X5. RCT / 流行病学关联研究，无方法学贡献——但命中 H（重症/急诊/肾脏）的不在此列。\n"
        "X6. 因果推断纯理论（do-calculus、identification proofs），无缺失或无实证。\n"
        "X7. 会议 workshop 短文、无实验的 preprint stub。"
    ),
    "journal_screen": {
        "covid_safeguard_keywords": [
            "EHR", "electronic health record", "missingness", "MNAR",
            "causal", "multi-site", "multi-center", "external validation",
            "transportability", "missing data", "imputation",
        ],
        "omics_ehr_signal_keywords": [
            "EHR", "electronic health record", "clinical predict",
            "missing data", "missingness", "MNAR", "imputation",
            "multi-site", "multi-center", "external validation",
        ],
    },
    "pdf_ingest": {
        "contamination_example_terms": ["MNAR", "缺失指纹", "跨中心迁移"],
    },
    "whitelist_keywords": [
        # EHR / 临床预测
        "EHR", "Electronic Health Record", "EMR", "Electronic Medical Record",
        "Clinical Prediction", "Predictive Model", "Risk Prediction", "Clinical Decision Support",
        # 缺失机制方法学
        "MNAR", "MAR", "missing not at random", "missingness", "informative missingness",
        "missing data", "imputation", "mask embedding", "missingness-aware", "missingness indicator",
        # 缺失 × 因果
        "missingness graph", "m-graph", "causal discovery", "causal structure", "identifiability",
        # 跨域 / 迁移
        "transportability", "domain shift", "dataset shift", "distribution shift",
        "external validation", "LODO", "site heterogeneity", "generalization",
        # 建模
        "GNN", "Graph Neural Network", "Graph Convolutional", "attention", "feature propagation",
        "LLM", "Large Language Model", "foundation model", "Transformer",
        "Semi-supervised", "Active Learning",
        # venue 基准 / 临床场景
        "MIMIC", "eICU", "AmsterdamUMCdb", "HiRID", "ICU",
        "sepsis", "AKI", "acute kidney injury", "CKD", "mortality prediction",
        "ARDS", "CRRT", "SOFA", "emergency",
        # 相邻方法基础（I 维度）
        "TabPFN", "fairness", "diffusion", "flow matching",
    ],
    "journal_blacklist_categories": {
        "A-医学影像视觉": [
            "image", "imaging", "neuroimaging",
            "vision", "visual", "segmentation",
            "radiolog", "radiograph", "radiomic",
            "CT scan", "X-ray", "mammograph", "ultrasound", "ultrasonograph",
            "echocardiograph", "fundus", "retinal", "retinopath", "ophthalm",
            "dermatoscop", "dermoscop", "dermatolog",
            "histolog", "histopatholog", "pathology image",
            "endoscop", "colonoscop", "angiograph", "tomograph",
            "MRI", "magnetic resonance", "PET/CT", "SPECT",
            "photoacoustic", "hyperspectral",
        ],
        "B-可穿戴传感器移动健康": [
            "wearable", "accelerometer", "smartwatch",
            "photoplethysmograph", "PPG",
            "motion sensor", "activity track", "gait",
            "step count", "sleep track",
            "digital biomarker", "digital phenotyp",
            "smartphone sensor", "mobile health app",
            "consumer wearable",
        ],
        "C-纯NLP_LLM无临床深度": [
            "chatbot", "conversational agent", "question answering",
            "medical dialogue", "sentiment analysis",
            "social media", "tweet", "clinical note generation",
            "note generation", "clinical text summariz",
        ],
        "D-纯组学测序": [
            "genom", "proteom", "single-cell", "single cell RNA",
            "scRNA-seq", "microbio", "metagenom", "metabolom",
            "transcriptom", "epigenom",
        ],
        "E-明显不相关": [
            "blockchain", "3D print",
        ],
    },
    "bucket_labels": {
        "A": "缺失机制方法学", "B": "缺失感知建模", "C": "缺失与因果",
        "D": "跨域跨中心迁移", "E": "对抗性证据", "F": "多库ICU基准", "G": "临床落地场景",
        "H": "重症急诊肾脏临床", "I": "相邻方法基础",
    },
}

# 多主题扩展字段（默认 profile 与命名 profile 共用；不在 _DEFAULT_PROFILE 中直接列出，
# 以保持未知键告警与单文件兜底行为的既有测试契约不变）。
_EXTENDED_FIELD_DEFAULTS: Dict[str, Any] = {
    "name": "",
    "description": "",
    "standalone": False,
    "extends": "",
    "domain_transfer_note": "",
    "danger_flags": _DEFAULT_DANGER_FLAGS,
    "must_keep_buckets": ["C", "E"],
    "few_shot_examples": _DEFAULT_FEW_SHOT_EXAMPLES,
    "search_queries": {},
    "auto_triage_criteria": "",
    "topics_file": "config/topics.yaml",
}

_EXTENDED_TOP_KEYS = frozenset(_EXTENDED_FIELD_DEFAULTS.keys())
_EXTENDED_JOURNAL_SCREEN_KEYS = frozenset({"covid_filter_enabled", "exemptions"})
_OPEN_ENDED_DICT_KEYS = frozenset({"journal_blacklist_categories", "bucket_labels", "search_queries"})


def _bump_epoch() -> None:
    global _PROFILE_CACHE_EPOCH
    _PROFILE_CACHE_EPOCH += 1


def get_profile_cache_epoch() -> int:
    return _PROFILE_CACHE_EPOCH


def clear_profile_cache() -> None:
    _load_cached.cache_clear()
    _load_named_cached.cache_clear()
    _bump_epoch()


def _validate_profile_name(name: str) -> str:
    clean = (name or "").strip()
    if not clean or not _VALID_PROFILE_NAME_RE.match(clean):
        raise ValueError(
            "非法 profile 名称 {!r}（仅允许字母/数字/下划线/连字符，且须以字母或数字开头）".format(name)
        )
    return clean


def get_active_profile_name() -> str:
    """解析当前激活的 profile 名：SCHOLAR_PROFILE 环境变量 > config/active_profile > 'default'。"""
    env_name = os.environ.get(ENV_PROFILE_KEY, "").strip()
    if env_name:
        return env_name
    if ACTIVE_PROFILE_FILE.exists():
        try:
            for line in ACTIVE_PROFILE_FILE.read_text(encoding="utf-8").splitlines():
                s = line.strip()
                if s and not s.startswith("#"):
                    return s
        except OSError as e:
            logger.warning("读取 active_profile 失败（{}），回退 default: {}".format(ACTIVE_PROFILE_FILE, e))
    return DEFAULT_PROFILE_NAME


def apply_profile_arg(profile_name: Optional[str]) -> Optional[str]:
    """供 CLI `--profile` 调用：校验 profile 存在、写入进程 env 并清缓存。"""
    if not profile_name:
        return None
    clean = _validate_profile_name(profile_name)
    if clean != DEFAULT_PROFILE_NAME:
        p = PROFILES_DIR / "{}.yaml".format(clean)
        if not p.exists():
            raise FileNotFoundError("找不到 profile 文件: {}".format(p))
    os.environ[ENV_PROFILE_KEY] = clean
    clear_profile_cache()
    return clean


def _deep_merge_defaults(
    loaded: Dict[str, Any],
    defaults: Dict[str, Any],
    *,
    allow_new_keys: bool = False,
    path_prefix: str = "",
    strict: bool = False,
) -> Dict[str, Any]:
    """yaml 里没写的键回落内嵌默认；处理受控默认配置与扩展可选字段。"""
    def invalid(message):
        if strict:
            raise ValueError(message)
        logger.warning(message)

    merged = copy.deepcopy(defaults)
    for k, v in loaded.items():
        full_path = "{}.{}".format(path_prefix, k) if path_prefix else k

        # 顶层扩展字段（danger_flags / must_keep_buckets / search_queries / ...）
        if not path_prefix and k in _EXTENDED_TOP_KEYS:
            if v is not None:
                merged[k] = copy.deepcopy(v)
            continue

        # journal_screen 下扩展子键（covid_filter_enabled / exemptions）
        if path_prefix == "journal_screen" and k in _EXTENDED_JOURNAL_SCREEN_KEYS:
            if v is not None:
                merged[k] = copy.deepcopy(v)
            continue

        if k not in defaults:
            if allow_new_keys and defaults:
                sample = next(iter(defaults.values()))
                if isinstance(sample, list):
                    if isinstance(v, list):
                        filtered = [item for item in v if isinstance(item, str)]
                        if len(filtered) != len(v):
                            invalid(
                                "research_profile.yaml 新增键 {} 列表含 {} 个非字符串元素，"
                                "已过滤".format(full_path, len(v) - len(filtered)))
                        merged[k] = filtered
                    else:
                        invalid(
                            "research_profile.yaml 新增键 {} 类型应为 list，实际 {}，"
                            "已忽略、不会生效".format(full_path, type(v).__name__))
                elif isinstance(sample, str):
                    if isinstance(v, str):
                        merged[k] = v
                    else:
                        invalid(
                            "research_profile.yaml 新增键 {} 类型应为 str，实际 {}，"
                            "已忽略、不会生效".format(full_path, type(v).__name__))
                else:
                    invalid(
                        "research_profile.yaml 新增键 {} 无法推断预期类型，已忽略、"
                        "不会生效".format(full_path))
                continue
            invalid(
                "research_profile.yaml 含未知键 {}（不在默认 profile 结构中，"
                "可能是拼写错误，该键已忽略、不会生效）".format(full_path))
            continue

        default_v = defaults[k]
        if v is None:
            invalid("research_profile.yaml 键 {} 为空，回落内嵌默认".format(full_path))
            continue
        if isinstance(default_v, dict):
            if isinstance(v, dict):
                merged[k] = _deep_merge_defaults(
                    v, default_v,
                    allow_new_keys=(k in _OPEN_ENDED_DICT_KEYS),
                    path_prefix=full_path, strict=strict,
                )
            else:
                invalid(
                    "research_profile.yaml 键 {} 类型应为 dict，实际 {}，回落内嵌默认".format(
                        full_path, type(v).__name__))
            continue
        if isinstance(default_v, list):
            if isinstance(v, list):
                filtered = [item for item in v if isinstance(item, str)]
                if len(filtered) != len(v):
                    invalid(
                        "research_profile.yaml 键 {} 列表含 {} 个非字符串元素，已过滤".format(
                            full_path, len(v) - len(filtered)))
                merged[k] = filtered
            else:
                invalid(
                    "research_profile.yaml 键 {} 类型应为 list，实际 {}，回落内嵌默认".format(
                        full_path, type(v).__name__))
            continue
        if not isinstance(v, type(default_v)):
            invalid(
                "research_profile.yaml 键 {} 类型应为 {}，实际 {}，回落内嵌默认".format(
                    full_path, type(default_v).__name__, type(v).__name__))
            continue
        merged[k] = v
    return merged


def _deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    """用于命名 profile 的深度合并：`override[k] is None` 删除该键；字典递归；列表/标量覆盖。"""
    out = copy.deepcopy(base)
    for k, v in override.items():
        if v is None:
            out.pop(k, None)
        elif isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def _standalone_skeleton() -> Dict[str, Any]:
    return {
        "name": "",
        "description": "",
        "standalone": True,
        "interests": "",
        "inclusion_dims": "",
        "exclusion_dims": "",
        "journal_screen": {
            "covid_filter_enabled": False,
            "covid_safeguard_keywords": [],
            "omics_ehr_signal_keywords": [],
            "exemptions": {},
        },
        "pdf_ingest": {
            "contamination_example_terms": [],
        },
        "whitelist_keywords": [],
        "journal_blacklist_categories": {},
        "bucket_labels": {},
        "danger_flags": _STANDALONE_DANGER_FLAGS,
        "must_keep_buckets": [],
        "few_shot_examples": "",
        "search_queries": {},
        "auto_triage_criteria": "",
        "topics_file": "config/topics.yaml",
    }


def _strip_nones(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: _strip_nones(v) for k, v in obj.items() if v is not None}
    return copy.deepcopy(obj)


@lru_cache(maxsize=None)
def _load_cached(path_str: str) -> Dict[str, Any]:
    """按路径缓存单文件加载结果；path_str 是缓存键，测试用不同路径即可绕开旧缓存。"""
    path = Path(path_str)
    if yaml is None:
        logger.warning("pyyaml 未安装，research_profile 使用内嵌默认")
        return copy.deepcopy(_DEFAULT_PROFILE)
    if not path.exists():
        logger.warning("research_profile.yaml 缺失（{}），使用内嵌默认".format(path))
        return copy.deepcopy(_DEFAULT_PROFILE)
    try:
        with path.open("r", encoding="utf-8") as f:
            loaded = yaml.safe_load(f) or {}
    except Exception as e:
        logger.warning("research_profile.yaml 解析失败（{}），使用内嵌默认: {}".format(path, e))
        return copy.deepcopy(_DEFAULT_PROFILE)
    if not isinstance(loaded, dict):
        logger.warning(
            "research_profile.yaml 顶层结构应为 dict，实际 {}（{}），使用内嵌默认".format(
                type(loaded).__name__, path))
        return copy.deepcopy(_DEFAULT_PROFILE)
    try:
        return _deep_merge_defaults(loaded, _DEFAULT_PROFILE)
    except Exception as e:
        logger.warning("research_profile.yaml 合并失败（{}），使用内嵌默认: {}".format(path, e))
        return copy.deepcopy(_DEFAULT_PROFILE)


def _read_yaml_dict(path: Path, *, strict: bool = False) -> Dict[str, Any]:
    if yaml is None:
        raise RuntimeError("pyyaml 未安装，无法加载 profile: {}".format(path))
    with path.open("r", encoding="utf-8") as f:
        loaded = yaml.safe_load(f)
    if loaded is None and not strict:
        return {}
    if not isinstance(loaded, dict):
        raise ValueError("profile 顶层结构应为 YAML 映射（dict），实际 {}：{}".format(
            type(loaded).__name__, path))
    if strict:
        for key, expected in (("standalone", bool), ("extends", str),
                              ("journal_screen", dict), ("pdf_ingest", dict)):
            if key in loaded and not isinstance(loaded[key], expected):
                raise ValueError("{} 中 {} 须为 {}".format(path, key, expected.__name__))
    return loaded


def _resolve_named_profile(name: str, _visited: Tuple[str, ...] = (), *, strict: bool = False) -> Dict[str, Any]:
    clean = _validate_profile_name(name)
    if clean in _visited:
        raise ValueError("profile 继承存在循环: {}".format(" -> ".join((*_visited, clean))))
    if clean == DEFAULT_PROFILE_NAME:
        if strict:
            raw = _read_yaml_dict(PROFILE_FILE, strict=True)
            base = _deep_merge_defaults(raw, _DEFAULT_PROFILE, strict=True)
        else:
            base = copy.deepcopy(_load_cached(str(PROFILE_FILE)))
        base.setdefault("name", DEFAULT_PROFILE_NAME)
        return base

    path = PROFILES_DIR / "{}.yaml".format(clean)
    if not path.exists():
        raise FileNotFoundError("找不到命名 profile 文件: {}".format(path))
    override = _read_yaml_dict(path, strict=strict)

    if override.get("standalone") is True:
        merged = _deep_merge(_standalone_skeleton(), _strip_nones(override))
        merged["standalone"] = True
        merged.setdefault("name", clean)
        return merged

    parent_name = str(override.get("extends") or DEFAULT_PROFILE_NAME).strip() or DEFAULT_PROFILE_NAME
    base = _resolve_named_profile(parent_name, _visited=(*_visited, clean), strict=strict)
    # 确保非 standalone 继承时即使 parent 为 default 也可安全继承扩展默认
    merged = _deep_merge(base, override)
    merged["standalone"] = bool(override.get("standalone", base.get("standalone", False)))
    merged["name"] = str(override.get("name") or clean)
    return merged


@lru_cache(maxsize=None)
def _load_named_cached(name: str, profiles_dir_str: str, default_file_str: str) -> Dict[str, Any]:
    return _resolve_named_profile(name)


def get_profile(path: Optional[Path] = None, *, name: Optional[str] = None) -> Dict[str, Any]:
    """加载研究方向配置（带缓存）。

    Args:
        path: 仅测试/单文件加载用，指定具体 YAML 路径（传它时跳过命名 profile 解析）。
        name: 指定命名 profile（如 `'oncology'`）；留空时按 `SCHOLAR_PROFILE` /
              `config/active_profile` / `'default'` 解析。
    """
    if path is not None:
        return _load_cached(str(path))
    target = name.strip() if name else get_active_profile_name()
    if target == DEFAULT_PROFILE_NAME:
        return _load_cached(str(PROFILE_FILE))
    return _load_named_cached(target, str(PROFILES_DIR), str(PROFILE_FILE))


def list_profiles() -> List[Dict[str, Any]]:
    """列出全部可用 profile（含 'default' 及 config/profiles/*.yaml，跳过 '_' 开头模板）。"""
    active = get_active_profile_name()
    items: List[Dict[str, Any]] = []

    default_prof = _load_cached(str(PROFILE_FILE))
    items.append({
        "name": DEFAULT_PROFILE_NAME,
        "active": active == DEFAULT_PROFILE_NAME,
        "standalone": False,
        "description": str(default_prof.get("description") or "默认研究方向（config/research_profile.yaml）"),
        "path": str(PROFILE_FILE),
    })

    if PROFILES_DIR.exists():
        for p in sorted(PROFILES_DIR.glob("*.yaml")):
            if p.name.startswith("_"):
                continue
            pname = p.stem
            try:
                raw = _read_yaml_dict(p)
                standalone = bool(get_profile(name=pname).get("standalone"))
                desc = str(raw.get("description") or "").strip()
                err = ""
            except Exception as e:
                standalone = False
                desc = ""
                err = str(e)
            items.append({
                "name": pname,
                "active": active == pname,
                "standalone": standalone,
                "description": desc,
                "path": str(p),
                **({"error": err} if err else {}),
            })
    return items


def validate_profile(profile_or_name: Union[str, Dict[str, Any], None] = None) -> List[str]:
    """校验 profile 完整性与交叉字段一致性；返回错误信息列表（空列表表示通过）。"""
    try:
        if isinstance(profile_or_name, dict):
            prof = profile_or_name
        else:
            name = (profile_or_name or "").strip() or get_active_profile_name()
            prof = _resolve_named_profile(name, strict=True)
    except Exception as e:
        return ["无法加载 profile: {}".format(e)]

    errors: List[str] = []
    if not isinstance(prof.get("interests"), str) or not prof["interests"].strip():
        errors.append("缺少或为空: interests（研究主题描述）")
    if not isinstance(prof.get("inclusion_dims"), str) or not prof["inclusion_dims"].strip():
        errors.append("缺少或为空: inclusion_dims（纳入维度）")
    if not isinstance(prof.get("exclusion_dims"), str) or not prof["exclusion_dims"].strip():
        errors.append("缺少或为空: exclusion_dims（排除维度）")

    bl = prof.get("bucket_labels")
    if not isinstance(bl, dict) or not bl:
        errors.append("缺少或为空: bucket_labels（至少定义一个维度映射）")
    elif not all(isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip() for k, v in bl.items()):
        errors.append("bucket_labels 键值须均为非空字符串")

    wl = prof.get("whitelist_keywords")
    if not isinstance(wl, list) or not wl or not all(isinstance(w, str) and w.strip() for w in wl):
        errors.append("whitelist_keywords 须为非空字符串列表")

    mk = prof.get("must_keep_buckets")
    if mk is not None:
        if not isinstance(mk, list) or not all(isinstance(x, str) for x in mk):
            errors.append("must_keep_buckets 须为字符串列表")
        elif isinstance(bl, dict) and bl:
            unknown = [x for x in mk if x not in bl]
            if unknown:
                errors.append("must_keep_buckets 包含未在 bucket_labels 定义的键: {}".format(unknown))

    bl_cats = prof.get("journal_blacklist_categories")
    if bl_cats is not None:
        if not isinstance(bl_cats, dict):
            errors.append("journal_blacklist_categories 须为字典")
        else:
            for cat, words in bl_cats.items():
                if not isinstance(cat, str) or not isinstance(words, list) or not all(isinstance(w, str) for w in words):
                    errors.append("journal_blacklist_categories[{}] 须为字符串列表".format(cat))

    sq = prof.get("search_queries")
    if sq is not None:
        if not isinstance(sq, dict):
            errors.append("search_queries 须为按检索源分键的字典")
        else:
            for src, qs in sq.items():
                if isinstance(qs, str):
                    continue
                if not isinstance(qs, list) or not all(isinstance(q, str) for q in qs):
                    errors.append("search_queries[{}] 须为字符串或字符串列表".format(src))
    return errors


def set_active_profile(name: str) -> Path:
    """校验并切换 `config/active_profile`。"""
    clean = _validate_profile_name(name)
    errs = validate_profile(clean)
    if errs:
        raise ValueError("profile {!r} 校验失败: {}".format(clean, "; ".join(errs)))
    ACTIVE_PROFILE_FILE.parent.mkdir(parents=True, exist_ok=True)
    ACTIVE_PROFILE_FILE.write_text(clean + "\n", encoding="utf-8")
    clear_profile_cache()
    return ACTIVE_PROFILE_FILE


def _resolve_prof_arg(path: Optional[Path] = None, profile: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    if profile is not None:
        return profile
    return get_profile(path)


def get_default_research_interests(path: Optional[Path] = None, profile: Optional[Dict[str, Any]] = None) -> str:
    return _resolve_prof_arg(path, profile).get("interests", "")


def get_inclusion_dims(path: Optional[Path] = None, profile: Optional[Dict[str, Any]] = None) -> str:
    return _resolve_prof_arg(path, profile).get("inclusion_dims", "")


def get_exclusion_dims(path: Optional[Path] = None, profile: Optional[Dict[str, Any]] = None) -> str:
    return _resolve_prof_arg(path, profile).get("exclusion_dims", "")


def get_covid_safeguard_keywords(path: Optional[Path] = None, profile: Optional[Dict[str, Any]] = None) -> List[str]:
    js = _resolve_prof_arg(path, profile).get("journal_screen") or {}
    return list(js.get("covid_safeguard_keywords") or [])


def get_omics_ehr_signal_keywords(path: Optional[Path] = None, profile: Optional[Dict[str, Any]] = None) -> List[str]:
    js = _resolve_prof_arg(path, profile).get("journal_screen") or {}
    return list(js.get("omics_ehr_signal_keywords") or [])


def is_covid_filter_enabled(path: Optional[Path] = None, profile: Optional[Dict[str, Any]] = None) -> bool:
    prof = _resolve_prof_arg(path, profile)
    js = prof.get("journal_screen") or {}
    if "covid_filter_enabled" in js and js["covid_filter_enabled"] is not None:
        return bool(js["covid_filter_enabled"])
    return not bool(prof.get("standalone", False))


def get_journal_screen_exemptions(
    path: Optional[Path] = None,
    profile: Optional[Dict[str, Any]] = None,
) -> Dict[str, List[str]]:
    """返回 `{黑名单类目前缀或精确名: 豁免词列表}`。

    向后兼容：若未显式写 `exemptions["D-"]` 但配了 `omics_ehr_signal_keywords`，
    则自动将其挂载到 `"D-"`（当非 standalone 或显式提供时）。
    """
    prof = _resolve_prof_arg(path, profile)
    js = prof.get("journal_screen") or {}
    out: Dict[str, List[str]] = {}
    raw_ex = js.get("exemptions")
    if isinstance(raw_ex, dict):
        for prefix, words in raw_ex.items():
            if isinstance(words, list):
                out[str(prefix)] = [str(w) for w in words if isinstance(w, str) and w.strip()]
    omics = js.get("omics_ehr_signal_keywords") or []
    if omics and "D-" not in out and "D-纯组学测序" not in out:
        out["D-"] = [str(w) for w in omics if isinstance(w, str) and w.strip()]
    return out


def get_contamination_example_terms(path: Optional[Path] = None, profile: Optional[Dict[str, Any]] = None) -> List[str]:
    pi = _resolve_prof_arg(path, profile).get("pdf_ingest") or {}
    return list(pi.get("contamination_example_terms") or [])


def get_whitelist_keywords(path: Optional[Path] = None, profile: Optional[Dict[str, Any]] = None) -> List[str]:
    return list(_resolve_prof_arg(path, profile).get("whitelist_keywords") or [])


def get_journal_blacklist_categories(
    path: Optional[Path] = None,
    profile: Optional[Dict[str, Any]] = None,
) -> Dict[str, List[str]]:
    categories = _resolve_prof_arg(path, profile).get("journal_blacklist_categories") or {}
    return {cat: list(words) for cat, words in categories.items()}


def get_bucket_labels(path: Optional[Path] = None, profile: Optional[Dict[str, Any]] = None) -> Dict[str, str]:
    return dict(_resolve_prof_arg(path, profile).get("bucket_labels") or {})


def get_bucket_legend_markdown(path: Optional[Path] = None, profile: Optional[Dict[str, Any]] = None) -> str:
    labels = get_bucket_labels(path, profile=profile)
    if not labels:
        return "（未定义维度）"
    return " · ".join("{}-{}".format(k, v) for k, v in labels.items())


def get_bucket_keys_spec(path: Optional[Path] = None, profile: Optional[Dict[str, Any]] = None) -> str:
    labels = get_bucket_labels(path, profile=profile)
    keys = sorted(labels.keys())
    if not keys:
        return '"A".."G"'
    if len(keys) >= 2 and all(len(k) == 1 for k in keys):
        ords = [ord(k) for k in keys]
        if ords == list(range(ords[0], ords[-1] + 1)):
            return '"{}".."{}"'.format(keys[0], keys[-1])
    return " | ".join('"{}"'.format(k) for k in keys)


def get_must_keep_buckets(path: Optional[Path] = None, profile: Optional[Dict[str, Any]] = None) -> List[str]:
    prof = _resolve_prof_arg(path, profile)
    if "must_keep_buckets" in prof and prof["must_keep_buckets"] is not None:
        return list(prof["must_keep_buckets"])
    if prof.get("standalone"):
        return []
    return list(_EXTENDED_FIELD_DEFAULTS["must_keep_buckets"])


def get_must_keep_rule_text(path: Optional[Path] = None, profile: Optional[Dict[str, Any]] = None) -> str:
    buckets = get_must_keep_buckets(path, profile=profile)
    if not buckets:
        return "- 宁可 MAYBE 不可 EXCLUDE：核心关键维度证据存疑时一律不低于 MAYBE。"
    if len(buckets) == 1:
        joined = buckets[0]
    elif len(buckets) == 2:
        joined = "{} 或 {}".format(buckets[0], buckets[1])
    else:
        joined = "、".join(buckets[:-1]) + " 或 " + buckets[-1]
    return "- 宁可 MAYBE 不可 EXCLUDE：与 {} 沾边的一律不低于 MAYBE。".format(joined)


def get_danger_flags_text(path: Optional[Path] = None, profile: Optional[Dict[str, Any]] = None) -> str:
    prof = _resolve_prof_arg(path, profile)
    raw = prof.get("danger_flags")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    if isinstance(raw, list) and raw:
        lines: List[str] = []
        for idx, item in enumerate(raw, 1):
            if isinstance(item, str):
                lines.append(item.strip())
            elif isinstance(item, dict):
                code = str(item.get("code") or "R{}".format(idx)).strip()
                rule = str(item.get("rule") or "").strip()
                flag = str(item.get("flag") or "").strip()
                if rule and flag:
                    lines.append("{}. {} → 标记为 {}。".format(code, rule, flag))
                elif rule:
                    lines.append("{}. {}".format(code, rule))
        if lines:
            return "\n".join(lines)
    if prof.get("standalone"):
        return _STANDALONE_DANGER_FLAGS
    return _DEFAULT_DANGER_FLAGS


def get_few_shot_examples_text(path: Optional[Path] = None, profile: Optional[Dict[str, Any]] = None) -> str:
    prof = _resolve_prof_arg(path, profile)
    raw = prof.get("few_shot_examples")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    if isinstance(raw, list) and raw:
        lines = []
        for ex in raw:
            if isinstance(ex, str):
                lines.append(ex.strip())
            elif isinstance(ex, dict):
                lines.append("- {}".format(ex))
        if lines:
            return "# 示例\n" + "\n".join(lines)
    if prof.get("standalone"):
        return "# 示例\n（未额外指定领域示例，严格依据上述纳入与排除维度裁决，禁止输出示例 id。）"
    return _DEFAULT_FEW_SHOT_EXAMPLES


def get_search_queries(path: Optional[Path] = None, profile: Optional[Dict[str, Any]] = None) -> Dict[str, List[str]]:
    prof = _resolve_prof_arg(path, profile)
    raw = prof.get("search_queries") or {}
    out: Dict[str, List[str]] = {}
    if not isinstance(raw, dict):
        return out
    for src, qs in raw.items():
        key = str(src).strip().lower()
        if isinstance(qs, str) and qs.strip():
            out[key] = [qs.strip()]
        elif isinstance(qs, list):
            clean = [str(q).strip() for q in qs if isinstance(q, str) and q.strip()]
            if clean:
                out[key] = clean
    return out


def get_auto_triage_criteria(path: Optional[Path] = None, profile: Optional[Dict[str, Any]] = None) -> str:
    prof = _resolve_prof_arg(path, profile)
    raw = str(prof.get("auto_triage_criteria") or "").strip()
    return raw


def get_topics_file(path: Optional[Path] = None, profile: Optional[Dict[str, Any]] = None) -> Path:
    prof = _resolve_prof_arg(path, profile)
    raw = str(prof.get("topics_file") or "config/topics.yaml").strip() or "config/topics.yaml"
    return repo_path(raw)
