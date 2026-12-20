"""JSON 文本预处理工具（跨 translator/scholar 共用）"""
import json
import re
from typing import Any, Optional


def strip_code_fences(text: str) -> str:
    """剥掉 LLM 响应外层的 markdown 代码围栏（```json ... ```）。

    此前 scholar/closereading.py 与 scholar/pdf_ingest.py 各持一份逐字相同的
    `_strip_json`，改一处不同步另一处；收敛为唯一出处。
    """
    s = (text or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z]*\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
    return s.strip()


# 抢救的规模上限。正常响应（20 篇翻译约 22 KB）远在闸下；触发闸说明响应本身已不正常。
_SALVAGE_MAX_CHARS = 200_000


def _close_suffix(head: str) -> Optional[str]:
    """给一段 JSON 前缀算出闭合后缀（按真实的括号栈，忽略字符串内与转义）。栈非法返回 None。"""
    stack = []
    in_str = False
    esc = False
    for c in head:
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
            continue
        if c == '"':
            in_str = True
        elif c in "{[":
            stack.append(c)
        elif c in "}]":
            if not stack or {"}": "{", "]": "["}[c] != stack.pop():
                return None
    if in_str:
        return None
    return "".join("}" if b == "{" else "]" for b in reversed(stack))


def loads_lenient(text: str) -> Any:
    """解析 LLM JSON；畸形时抢救出**畸形点之前**的完整前缀，按括号栈闭合后重试。

    实测覆盖的畸形类型（见 test_json_tools.py）：响应被截断、数组元素间漏逗号、
    中途插入散文、尾随逗号。多个完整载荷无法区分时返回 None。

    **生产上真正发生的是截断，不是漏逗号。** 2026-08-17 那轮 digest 有 15 篇失败，
    分属**三个独立批次各 5 篇**（翻译 batch=5），报错分别在 line 124 col 1 /
    line 123 col 4 ×2——而 5 篇论文的响应正好 119–125 行，**三次独立调用全部报在
    文末**。漏逗号会报在漏的那一处、随机分布；截断恒报在文档末尾。字符数各异
    （4623/5220/5247）而行数几乎相同，是中文 char/token 比波动、结构长度恒定的
    token 级截断签名。根因在 `llm_client._call_agent`：claude-agent 路径把半截响应
    当成功调用返回。2026-08-20 已在那里补上正文完整性校验（`looks_like_complete_json`）
    + 重试，重试耗尽才把残料交还到这里。**本函数是最后一道防线，不是根因修复**
    ——排查别顺着"漏逗号"去调 prompt 措辞。

    两条曾经写在这里、后被实测推翻的猜测，留档免得再走一遍：
    ① "不看 stop_reason" ——信封里 `stop_reason` 在这种截断下恒为 `end_turn`、
       `terminal_reason` 恒为 `completed`，干净得看不出任何异常，光查信封够不着。
    ② "把 max_tokens 丢掉" ——CLI 默认上限是 64000 token，而这些响应只有约 1500
       token，远够用；且 CLI 认 `CLAUDE_CODE_MAX_OUTPUT_TOKENS`，而 pdf_ingest 传
       的是 1024/2048——真把 max_tokens 传下去反而会**主动制造**截断。

    **抢救是有损的**：畸形点之后的元素全部丢弃。调用方拿到结果后必须自行发现「少了几条」
    并按缺失处理（workflow 两处都已有 id 缺失→单篇回退的分支），且**必须打日志**——
    静默少收数据比直接失败更难查。

    解析不出任何东西时返回 None（不抛），由调用方决定是抛还是走原有回退。
    """
    s = strip_code_fences(text)
    try:
        return json.loads(s)
    except (ValueError, RecursionError):
        if len(s) > _SALVAGE_MAX_CHARS:
            return None

    # raw_decode 的结束位置跳过整棵对象，包括嵌套数组和字符串里的括号。
    # 前言可能复述格式，也可能含有完整示例；只有明确标出的示例可忽略。
    decoder = json.JSONDecoder()
    pos = 0
    result = None
    for _ in range(_MAX_START_CANDIDATES):
        match = _JSON_START.search(s, pos)
        if not match:
            return result
        start = match.start()
        try:
            obj, end = decoder.raw_decode(s, start)
        except (ValueError, RecursionError):
            if result is not None:
                return result
            prefix = _salvage_from(s[start:])
            if prefix is not None or start == 0:
                return prefix
            pos = start + 1
            continue
        if result is not None:
            is_footnote = (
                isinstance(obj, list) and bool(obj)
                and all(isinstance(x, int) and not isinstance(x, bool) for x in obj)
                and (isinstance(result, dict) or (isinstance(result, list) and bool(result) and isinstance(result[0], dict)))
            )
            if is_footnote:
                pos = end
                continue
            return None
        if not (_EXAMPLE_PREFIX.search(s[pos:start]) and _JSON_START.search(s, end)):
            result = obj
        pos = end
    return result if not _JSON_START.search(s, pos) else None


_MAX_START_CANDIDATES = 6
_JSON_START = re.compile(r"[\[{]")
_EXAMPLE_PREFIX = re.compile(r"(?:示例|格式(?:为)?|example|schema)\s*[:：]?\s*$", re.I)


def _salvage_from(s: str) -> Any:
    """对单个候选起点做「整体解析 → 失败则抢救最长合法前缀」。救不出返回 None。"""
    try:
        return json.loads(s)
    except json.JSONDecodeError as e:
        # 从**报错位置**往回扫，而不是从串尾。两个好处：
        # ① 快得多——尾部那一大段永远解析不了，扫它纯属浪费；实测 190 KB 逗号串
        #    从 16.6 s 降到毫秒级。单纯限制尝试次数没用，因为每次 json.loads 本身是 O(n)。
        # ② 更正确——从尾部扫取的是「最长可解析前缀」，当模型漏转义引号让字符串边界
        #    错位时，尾部某个切点可能恰好配平括号栈而解析成功，产出语法合法但字段
        #    张冠李戴的结果。可解析前缀必然在报错点之前，从 e.pos 起扫就排除了这一类。
        start = min(max(e.pos, 0), len(s) - 1) if len(s) else 0
    except Exception:
        return None
    for cut in range(start, 0, -1):
        if s[cut] not in ",]}":
            continue
        head = s[:cut] if s[cut] == "," else s[:cut + 1]
        suffix = _close_suffix(head)
        if suffix is None:
            continue
        try:
            got = json.loads(head + suffix)
        except Exception:
            continue
        # 空容器 = 什么都没救出来，不该冒充成功：`{",,,"` 这类垃圾会在 cut=1 处
        # 闭合成合法的 `{}`，调用方拿到后只会在下游更远的地方以更难懂的方式失败。
        # 真正合法的 {} / [] 在开头那次 json.loads 就返回了，不经过这里。
        if isinstance(got, (dict, list)) and not got:
            continue
        return got
    return None


def looks_like_complete_json(text: str) -> bool:
    """文本是否是一份**完整**的 JSON（用于在 LLM 客户端层判断响应有没有被截断）。

    2026-08-20：08-17 那轮 digest 的 15 篇（翻译，3 批 × 5）与 40 篇（filter，
    2 批 × 20）都是响应被截断。实测确认那种截断的**信封是干净的**
    （is_error=false / terminal_reason=completed / api_error_status=null），
    只有正文是半截的——光看信封判据一条都够不着，必须校验正文本身。

    **判的是「结构有没有写完」，不是「能不能直接 json.loads」。** 这两件事必须分开：
    尾随逗号、数组元素间漏逗号、正文前后带说明文字——都让
    `json.loads` 失败，但它们是**格式跑偏**，重试换不来更好的结果，而 `loads_lenient`
    本来就能救；只有括号栈没闭合（或字符串没收尾）才是**截断**，那才值得重试。

    曾经用「先 json.loads，失败就从散文里抠首个 {...}」做判据，方向是倒挂的：
    `'[{"id":1},{"id":2}]\\n以上是 2 条裁决。'` 判成截断（白重试 + 打假警报），
    而同样内容**加一句开场白**反而判成完整——加句废话就能让成本减半。
    """
    s = strip_code_fences(text or "").strip()
    if not s:
        return False
    try:
        json.loads(s)
        return True
    except Exception:
        pass
    # 没有任何括号 = 模型压根没输出 JSON（实测形状：整段自述"已完成合成，要点：…"，
    # 或反问"这个请求缺少主题——请告知后我再输出 JSON"）。这类重试才有意义。
    if "{" not in s and "[" not in s:
        return False
    # 括号栈没闭合（或字符串没收尾）⇒ 真截断。_close_suffix 返回空串表示无需补任何
    # 闭合符；返回非空表示还欠着括号；返回 None 表示栈非法或字符串未收尾
    # （'[{"id":1},{"id":2,"t":"未闭' 走的正是这条）。
    if _close_suffix(s) != "":
        return False
    # 结构写完了，但直接 json.loads 不过（尾随逗号/漏逗号/前言/尾随说明…）。
    # 此时的判据必须与下游**构造上一致**：闸门放行 ⟺ 抢救层真拿得出东西。
    # 否则会出现「闸门说完整、下游一个字段都取不到」的最坏组合——实测形状是模型
    # 用一整段带花括号的散文反问（"请告知主题，我再输出 {"verdicts":[…]} 形式的
    # 结果"）：括号是配平的，但那是句子的一部分，不是载荷。放行它 = 不重采样 +
    # 下游整批回退 + 还把它记成一次健康调用。
    return loads_lenient(s) is not None
