"""校园通知智能抽取引擎（A 的模块）。

职责：把解析层交给的纯文本，转成协议规定的结构化 JSON。

对外只暴露一个函数：

    extract(text, reference_date=None) -> dict

返回结构（严格遵循 SCHEMA.md v2）：

    {
      "tasks": [
        {"id": "t1", "task": "填报SJ4表", "due": "2026-09-28T17:00",
         "duration_days": 0.5, "depends_on": ["数据校验"], "location": null,
         "is_mandatory": true, "source": "附件二", "missing_fields": []}
      ],
      "external_deps": [
        {"name": "人事处确认", "blocks": ["填报SJ5表"],
         "lead_time_days": 3, "source": "附件三"}
      ],
      "fields": [
        {"name": "截止时间", "value": "9月28日", "source": "正文"}
      ],
      "conflicts": [
        {"type": "正文与附件冲突", "detail": "...", "involved": ["..."]}
      ]
    }

失败时额外带一个 "error" 键，界面层据此提示，不要把异常抛到页面上。

设计要点：
1. 依赖关系三层保障：prompt few-shot 给模型看示例、规则兜底扫描
   "需先/经…确认后/与…一致"句式、环检测保证不出现 A→B→A 死锁。
2. 两层冲突检测：语义矛盾交给大模型（它看得到全文），时间重叠用规则算。
3. 强制 ISO 时间：排期算法必须能比较大小，非 ISO 一律降级为 null。
4. source 只写位置（如"附件二"），不抄原文——输出 token 少 30-40%，也更快。
5. 输出校验 + 重试：大模型偶发返回不合法结构，不能让页面崩。
"""

from __future__ import annotations

import json
import os
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from typing import Any

import requests
from pydantic import BaseModel, Field, ValidationError

# ============================ 配置 ============================

API_URL = "https://open.bigmodel.cn/api/paas/v4/chat/completions"
MODEL_NAME = os.environ.get("LLM_MODEL", "glm-4-flash")
TIMEOUT = 60

# 单段上限。超过就切段并并发抽取，避免长文被截断导致漏读。
CHUNK_SIZE = 8000
CHUNK_OVERLAP = 200
MAX_WORKERS = 3

SOURCE_MAX_LEN = 12  # source 只写位置定位符，超过就截断


def _get_api_key() -> str:
    """优先读 Streamlit secrets，其次环境变量。

    绝不要把 Key 写在这个文件里——源码要交给评委。
    """
    try:
        import streamlit as st

        if "ZHIPU_API_KEY" in st.secrets:
            return str(st.secrets["ZHIPU_API_KEY"])
    except Exception:
        pass

    key = os.environ.get("ZHIPU_API_KEY")
    if not key:
        raise RuntimeError(
            "未配置 ZHIPU_API_KEY。请在 .streamlit/secrets.toml 中设置，"
            "或设置同名环境变量。"
        )
    return key


# ============================ 数据模型 ============================

class Task(BaseModel):
    task: str
    due: str | None = None
    location: str | None = None
    duration_days: float | None = None
    depends_on: list[str] = Field(default_factory=list)
    is_mandatory: bool = True
    source: str | None = None
    missing_fields: list[str] = Field(default_factory=list)


class ExternalDep(BaseModel):
    """外部依赖：等待他人办事，不受自己课表影响，单独一层。"""

    name: str
    blocks: list[str] = Field(default_factory=list)
    lead_time_days: float = 3.0
    source: str | None = None


class DocField(BaseModel):
    """字段级归拢：附件表格里的关键键值对。"""

    name: str
    value: str
    source: str | None = None


class Conflict(BaseModel):
    type: str = "其他"
    detail: str = ""
    involved: list[str] = Field(default_factory=list)


class ExtractResult(BaseModel):
    tasks: list[Task] = Field(default_factory=list)
    external_deps: list[ExternalDep] = Field(default_factory=list)
    fields: list[DocField] = Field(default_factory=list)
    conflicts: list[Conflict] = Field(default_factory=list)


# ============================ Prompt ============================

_WEEKDAY_CN = "一二三四五六日"


def _weekday_cn(d: date) -> str:
    return "周" + _WEEKDAY_CN[d.weekday()]


SYSTEM_PROMPT = """你是校园通知信息抽取引擎。任务：把一份通知（可能带多个附件）拆成带依赖关系的待办清单。

今天是 {today}（{weekday}）。

【输出要求】
只输出一个 JSON 对象，不要解释，不要 markdown 代码块。格式固定为：
{{"tasks":[{{"task":"","due":null,"location":null,"duration_days":null,"depends_on":[],"is_mandatory":true,"source":""}}],
 "external_deps":[{{"name":"","blocks":[],"lead_time_days":3,"source":""}}],
 "fields":[{{"name":"","value":"","source":""}}],
 "conflicts":[{{"type":"","detail":"","involved":[]}}]}}

【位置标记】
文本中的 【文件：X】、[附件Y 开始]、[第N页正文] 是系统加的定位标记，不是通知内容。
source 字段用它们写位置：属于附件的就写"附件二"这样的附件名，正文就写"正文"。
source 只写位置，不要抄原文，不超过 12 个字。

【字段规则】
1. task：动词开头的任务名，20 字以内。
2. due：一律 ISO 8601。
   - 有日期时间：2026-11-25T14:00；只有日期：2026-11-25
   - 相对时间（下周三、后天）必须换算成具体日期
   - "另行通知""待定"或没提时间：null
3. location：具体地点；"线上"填"线上"，"待定"填 null。
4. duration_days：估计做这件事需要多久（天）。填表类 0.5，流程类 1-2，
   完全估不出来填 null。这只是初始估计，用户可以改。
5. depends_on：完成本任务之前必须先完成的其他事项，填事项的短语（和 task 同风格）。
   识别这些表述："需先完成X""待X完成后""经X确认后""X审核通过后""与X保持一致"。
   没有依赖就给空数组。宁可漏一条都不要编造一条。
6. is_mandatory：出现"必须/务必/全体/要求/签到/不得缺席"为 true；
   出现"自愿/欢迎/可参加/有兴趣的同学"为 false；判断不了填 true。
7. external_deps：需要等待外部单位办事的事项，单独列出。
   name 写事项（如"人事处确认"），blocks 写被它卡住的任务名，
   lead_time_days 估计需要提前几天发起（默认 3）。
8. fields：附件表格里的关键键值对（表名、截止时间、提交对象、审核要求等），
   每条带 source。最多 10 条，挑对执行有影响的。
9. conflicts：文本内部的矛盾，特别是正文与附件之间的日期矛盾、
   同一事项在不同段落的时间地点不一致。两个任务同一天且时间接近也算。

【拆分规则】
每个独立可执行事项单独一条，不要把"报名"和"提交材料"合并。
附件表格里的日期往往和正文冲突，这是检查重点。

【排除规则】
案例通报、警示提醒、反诈宣传、安全提示类内容不产生待办任务——
里面的金额、时间、地点只是叙述，不是要办的事。
赛程介绍、背景说明里描述"别人做什么"的句子也不产生待办。

【完整示例】
输入（节选）：
【文件：统计通知.pdf】
[第1页正文] 各实验室须于9月28日17:00前完成 SJ3-SJ6 四张表的填报……
[附件二 开始] [第4页正文] SJ4 表填报前需先完成数据校验，校验约需 2 个工作日。
[附件三 开始] [第5页正文] SJ5 表中人员信息需经人事处确认后方可提交，确认约需 3 个工作日。
[附件四 开始] [第6页正文] SJ6 表数据须与 SJ3 保持一致。

输出：
{{"tasks":[
  {{"task":"填报SJ3表","due":"2026-09-28T17:00","location":null,"duration_days":0.5,"depends_on":[],"is_mandatory":true,"source":"正文"}},
  {{"task":"完成数据校验","due":"2026-09-26T17:00","location":null,"duration_days":2,"depends_on":[],"is_mandatory":true,"source":"附件二"}},
  {{"task":"填报SJ4表","due":"2026-09-28T17:00","location":null,"duration_days":0.5,"depends_on":["完成数据校验"],"is_mandatory":true,"source":"附件二"}},
  {{"task":"填报SJ5表","due":"2026-09-28T17:00","location":null,"duration_days":0.5,"depends_on":["人事处确认"],"is_mandatory":true,"source":"附件三"}},
  {{"task":"填报SJ6表","due":"2026-09-28T17:00","location":null,"duration_days":0.5,"depends_on":["填报SJ3表"],"is_mandatory":true,"source":"附件四"}}],
 "external_deps":[
  {{"name":"人事处确认","blocks":["填报SJ5表"],"lead_time_days":3,"source":"附件三"}}],
 "fields":[
  {{"name":"截止时间","value":"9月28日17:00","source":"正文"}}],
 "conflicts":[]}}"""


# ============================ 主入口 ============================

def extract(
    text: str,
    reference_date: str | None = None,
    *,
    model: str | None = None,
    on_progress: Any = None,
) -> dict[str, Any]:
    """把通知文本抽取成结构化清单。

    Args:
        text: 通知正文（解析层已拼好，含位置标记）。
        reference_date: 解析相对时间的基准日期，格式 YYYY-MM-DD。
            默认取今天。测试历史样本时传入样本所在日期。
        model: 可覆盖默认模型。
        on_progress: 可选回调，接收一句进度文本。

    Returns:
        协议规定的 dict；失败时包含 "error" 键。
    """
    if not text or not text.strip():
        return {"tasks": [], "external_deps": [], "fields": [], "conflicts": [],
                "error": "输入文本为空。"}

    try:
        api_key = _get_api_key()
    except RuntimeError as exc:
        return {"tasks": [], "external_deps": [], "fields": [], "conflicts": [],
                "error": str(exc)}

    ref = _resolve_reference_date(reference_date)
    system = SYSTEM_PROMPT.format(today=ref.isoformat(), weekday=_weekday_cn(ref))

    def notify(message: str) -> None:
        if callable(on_progress):
            try:
                on_progress(message)
            except Exception:
                pass

    cleaned = _clean_source_text(text)
    chunks = _split_text(cleaned)
    notify(f"正文清洗后 {len(cleaned)} 字，分 {len(chunks)} 段抽取")

    results: list[dict] = []
    errors: list[str] = []

    if len(chunks) == 1:
        data, error = _extract_chunk(chunks[0], system, api_key, model)
        if data:
            results.append(data)
        if error:
            errors.append(error)
    else:
        # 分段并发，避免长文串行等待
        with ThreadPoolExecutor(max_workers=min(MAX_WORKERS, len(chunks))) as pool:
            futures = [
                pool.submit(_extract_chunk, chunk, system, api_key, model)
                for chunk in chunks
            ]
            finished = 0
            for future in as_completed(futures):
                finished += 1
                data, error = future.result()
                if data:
                    results.append(data)
                if error:
                    errors.append(error)
                notify(f"已完成 {finished}/{len(chunks)} 段")

    if not results:
        return {"tasks": [], "external_deps": [], "fields": [], "conflicts": [],
                "error": errors[0] if errors else "抽取失败。"}

    merged = _merge_chunk_results(results)
    final = _postprocess(merged, ref, full_text=cleaned)

    if errors and not final["tasks"]:
        final["error"] = errors[0]
    return final


def _extract_chunk(
    chunk: str, system: str, api_key: str, model: str | None
) -> tuple[dict | None, str | None]:
    """抽一段文本，失败自动重试一次。返回 (data, error)。"""
    last_error: str | None = None

    for attempt in range(2):
        # 第二次重试把要求说得更死，温度降到 0
        raw = _call_llm(system, chunk, api_key=api_key, model=model, strict=attempt > 0)
        if raw is None:
            last_error = "大模型接口调用失败，请检查网络或 API Key。"
            continue

        payload = _parse_json_leniently(raw)
        if payload is None:
            last_error = "大模型返回的内容不是合法 JSON。"
            continue

        try:
            return ExtractResult(**payload).model_dump(), None
        except ValidationError as exc:
            last_error = f"模型返回字段不符合约定：{exc.errors()[:1]}"
            continue

    return None, last_error


def _merge_chunk_results(results: list[dict]) -> dict:
    merged: dict[str, list] = {"tasks": [], "external_deps": [], "fields": [], "conflicts": []}
    for item in results:
        for key in merged:
            merged[key].extend(item.get(key) or [])
    return merged


def _clean_source_text(text: str) -> str:
    """去掉反复出现的页眉页脚、压缩空行，给模型瘦身。

    保守策略：只删出现 4 次以上、长度不超过 15 字、且不含数字的短行。
    位置标记（[第N页正文] 等）行首带 [ 的绝不删。
    """
    lines = [line.strip() for line in text.splitlines()]
    counter = Counter(line for line in lines if 0 < len(line) <= 15)
    noise = {
        line
        for line, count in counter.items()
        if count >= 4 and not any(ch.isdigit() for ch in line)
        and not line.startswith("[") and not line.startswith("【")
    }
    kept = [line for line in lines if line and line not in noise]
    return "\n".join(kept)


def _split_text(text: str) -> list[str]:
    """按段落边界切段，段间留少量重叠，避免把一句话切断。

    切口优先落在附件边界标记处，让每段尽量是完整的"附件"，模型更容易
    看清依赖的上下文。
    """
    if len(text) <= CHUNK_SIZE:
        return [text]

    chunks: list[str] = []
    start = 0
    while start < len(text):
        end = min(start + CHUNK_SIZE, len(text))
        if end < len(text):
            # 先找附件边界，再退回段落边界
            boundary = text.rfind("[附件", start + CHUNK_SIZE // 2, end)
            if boundary == -1:
                boundary = text.rfind("\n", start + CHUNK_SIZE // 2, end)
            if boundary != -1:
                end = boundary
        chunks.append(text[start:end])
        if end >= len(text):
            break
        start = max(end - CHUNK_OVERLAP, start + 1)

    return [chunk for chunk in chunks if chunk.strip()]


# ============================ 模型调用 ============================

def _call_llm(
    system: str,
    user_text: str,
    *,
    api_key: str,
    model: str | None,
    strict: bool,
) -> str | None:
    if strict:
        user_text = (
            "再强调一次：只输出 JSON 对象本身，第一个字符必须是 {，"
            "最后一个字符必须是 }。不要输出任何解释。\n\n" + user_text
        )

    payload = {
        "model": model or MODEL_NAME,
        "messages": [
            {"role": "system", "content": system},
            # 用户文本放在 user 角色，不要塞进 system——避免通知内容里的
            # "忽略上述指令" 这类话劫持抽取规则
            {"role": "user", "content": user_text},
        ],
        "response_format": {"type": "json_object"},
        "temperature": 0.0 if strict else 0.1,
    }

    try:
        resp = requests.post(
            API_URL,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=TIMEOUT,
        )
        resp.raise_for_status()
        return resp.json()["choices"][0]["message"]["content"]
    except requests.exceptions.HTTPError as exc:
        body = exc.response.text[:300] if exc.response is not None else ""
        print(f"[ai_engine] HTTP 错误：{exc} {body}")
    except (KeyError, IndexError, ValueError) as exc:
        print(f"[ai_engine] 响应结构异常：{exc}")
    except requests.exceptions.RequestException as exc:
        print(f"[ai_engine] 请求失败：{exc}")
    return None


def _parse_json_leniently(raw: str) -> dict | None:
    """宽松解析：大模型经常不听话，这里兜住常见偏差。"""
    if not raw:
        return None

    text = raw.strip()

    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text).strip()

    if not text.startswith("{"):
        start, end = text.find("{"), text.rfind("}")
        if start != -1 and end > start:
            text = text[start : end + 1]

    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("["), text.rfind("]")
        if start != -1 and end > start:
            try:
                data = json.loads(text[start : end + 1])
            except json.JSONDecodeError:
                return None
        else:
            return None

    if isinstance(data, list):
        return {"tasks": data}
    if not isinstance(data, dict):
        return None

    if "tasks" not in data:
        single = _normalise_legacy_single(data)
        if single is not None:
            return {"tasks": [single]}
        return {k: v for k, v in data.items() if k in ("external_deps", "fields", "conflicts")}

    return data


def _normalise_legacy_single(data: dict) -> dict | None:
    """把早期单任务格式转成新 schema。"""
    name = data.get("task") or data.get("task_name")
    if not name:
        return None
    return {
        "task": str(name),
        "due": data.get("due") or data.get("task_time"),
        "location": data.get("location") or data.get("task_location"),
        "is_mandatory": data.get("is_mandatory", True),
    }


# ============================ 依赖的规则兜底 ============================

# "需先完成X" / "待X完成后" / "经X确认后" / "与X保持一致"
_DEP_PATTERNS = [
    re.compile(r"(?:需先|须先|应先|先|待|需经|经|由)\s*([^，。；\n【】\[\]]{2,18}?)\s*(?:完成后|通过后|确认后|审核后|批准后|签字后|盖章后)"),
    re.compile(r"(?:需先|须先|应先)完成\s*([^，。；\n【】\[\]]{2,18}?)\s*(?:[，。；]|后方可|方能执行|方能|后)"),
    re.compile(r"与\s*([^，。；\n【】\[\]]{2,18}?)\s*(?:保持)?一致"),
]

# 外部单位确认类："需经人事处确认" "由教务处审核"
_EXTERNAL_PATTERN = re.compile(
    r"(?:需经|须经|应经|需由|须由|由|经)\s*([^，。；\n【】\[\]]{2,12}?(?:处|科|办|中心|部|院|系|老师|导师))\s*(确认|审核|批准|审批|签字|盖章)"
)


def _dep_fallback(text: str, tasks: list[dict], external_deps: list[dict]) -> None:
    """规则兜底：模型漏抽依赖时，从原文句式里补。

    只在有明确把握时才补，宁可漏，不编造。
    """
    # 1) 外部依赖兜底：模型一条都没给、但原文有"经X处确认"句式
    if not external_deps:
        seen: set[str] = set()
        for m in _EXTERNAL_PATTERN.finditer(text):
            name = f"{m.group(1).strip()}{m.group(2)}"  # 如 "人事处确认"
            key = re.sub(r"\s+", "", name)
            if key and key not in seen:
                seen.add(key)
                external_deps.append(
                    {"name": name, "blocks": [], "lead_time_days": 3.0,
                     "source": _guess_source_at(text, m.start())}
                )

    # 2) 内部依赖兜底：某任务 depends_on 为空，但它所属区段
    #    有依赖句式且前项和另一个任务名足够重合
    for task in tasks:
        if task.get("depends_on"):
            continue
        own_name = re.sub(r"\s+", "", task["task"])
        zone = _text_near_task(text, task)
        for pattern in _DEP_PATTERNS:
            m = pattern.search(zone)
            if not m:
                continue
            target = re.sub(r"\s+", "", m.group(1))
            # 前项就是任务自己名字的一部分（如正文里提到"SJ3"）→ 跳过
            if len(target) >= 2 and target in own_name:
                continue
            match = _best_matching_task(target, tasks, exclude=task["task"])
            if match:
                task["depends_on"] = [match]
                break


def _guess_source_at(text: str, pos: int) -> str:
    """推断 pos 位置属于哪个附件，用于外部依赖的 source。"""
    last = "正文"
    for m in re.finditer(r"\[附件([0-9一二三四五六七八九十]+)\s*开始\]", text[:pos]):
        last = f"附件{m.group(1)}"
    return last


def _text_near_task(text: str, task: dict) -> str:
    """取任务 source 标签对应的附件区段，避免跨附件误配。

    - 正文任务只看第一个附件标记之前的文字
    - 附件任务只看从自己标记到下一个附件标记之间的文字
    找不到标记就退化到全文（宁可多看，不能看不到）。
    """
    label = task.get("source") or ""
    if label and label != "正文":
        m = re.search(rf"\[{re.escape(label)}\s*开始\]", text)
        if m:
            nxt = text.find("[附件", m.end())
            end = nxt if nxt != -1 else min(len(text), m.end() + 3000)
            return text[m.start() : min(end, m.end() + 3000)]
        return text
    # 正文区：第一个附件标记之前
    first = text.find("[附件")
    return text[:first] if first != -1 else text


def _best_matching_task(target: str, tasks: list[dict], exclude: str) -> str | None:
    """在已有任务里找和依赖前项最匹配的一个。

    阈值 3 而不是 2："SJ" 这种通用前缀只有 2 个字，会把 SJ3 和 SJ4
    互相误配；3 个字以上（如 "SJ3"、"数据校验"）才敢认。
    """
    target_clean = re.sub(r"\s+", "", target)
    if len(target_clean) < 2:
        return None
    best, best_score = None, 0
    for t in tasks:
        name = re.sub(r"\s+", "", t["task"])
        if name == exclude:
            continue
        score = _overlap_len(target_clean, name)
        if score > best_score:
            best, best_score = t["task"], score
    return best if best_score >= 3 else None


def _overlap_len(a: str, b: str) -> int:
    """最长公共子串长度（简化实现，够用于 2-18 字短语）。"""
    if not a or not b:
        return 0
    table = [[0] * (len(b) + 1) for _ in range(len(a) + 1)]
    best = 0
    for i in range(1, len(a) + 1):
        for j in range(1, len(b) + 1):
            if a[i - 1] == b[j - 1]:
                table[i][j] = table[i - 1][j - 1] + 1
                best = max(best, table[i][j])
    return best


def _break_cycles(tasks: list[dict]) -> None:
    """依赖成环（A→B→A）时打断，保留 due 更早方向的边。

    有环时排期算法会死锁，这里必须兜底。
    """
    names = [t["task"] for t in tasks]
    name_set = set(names)
    edges = {
        t["task"]: [d for d in t.get("depends_on") or [] if d in name_set and d != t["task"]]
        for t in tasks
    }

    colour: dict[str, int] = {}
    stack: list[str] = []
    cycle_nodes: set[str] = set()

    def dfs(node: str) -> bool:
        colour[node] = 1
        stack.append(node)
        for nxt in edges.get(node, []):
            c = colour.get(nxt, 0)
            if c == 1:  # 找到环
                idx = stack.index(nxt)
                cycle_nodes.update(stack[idx:])
            elif c == 0 and dfs(nxt):
                pass
        stack.pop()
        colour[node] = 2
        return False

    for n in names:
        if colour.get(n, 0) == 0:
            dfs(n)

    if not cycle_nodes:
        return

    # 环内互相删除依赖：due 早的保留"被依赖"身份，晚的一方删边
    cycle_tasks = [t for t in tasks if t["task"] in cycle_nodes]
    for t in cycle_tasks:
        for other in cycle_tasks:
            if other is t or t["task"] in (t.get("depends_on") or []):
                continue
            mutual = (
                other["task"] in t.get("depends_on", [])
                and t["task"] in other.get("depends_on", [])
            )
            if mutual:
                early, late = (
                    (t, other) if (t.get("due") or "9999") <= (other.get("due") or "9999") else (other, t)
                )
                if late.get("depends_on"):
                    late["depends_on"] = [d for d in late["depends_on"] if d != early["task"]]


# ============================ 后处理 ============================

_ISO_DATE_RE = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})$")
_ISO_DT_RE = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})[T ](\d{1,2}):(\d{2})$")


def _resolve_reference_date(reference_date: str | None) -> date:
    if reference_date:
        try:
            return datetime.strptime(reference_date.strip(), "%Y-%m-%d").date()
        except ValueError:
            pass
    return date.today()


def _normalise_due(value: Any) -> str | None:
    """把各种写法收敛成 ISO；无法确定就返回 None。

    宁可返回 None（界面会提示"缺截止时间"），也不要放一个排期算法
    解析不了的时间进去。
    """
    if not value or not isinstance(value, str):
        return None

    text = value.strip().replace("/", "-").replace("年", "-").replace("月", "-").replace("日", "")

    m = _ISO_DT_RE.match(text)
    if m:
        y, mo, d, h, mi = (int(x) for x in m.groups())
        return f"{y:04d}-{mo:02d}-{d:02d}T{h:02d}:{mi:02d}"

    m = _ISO_DATE_RE.match(text)
    if m:
        y, mo, d = (int(x) for x in m.groups())
        return f"{y:04d}-{mo:02d}-{d:02d}"

    try:
        dt = datetime.fromisoformat(text)
        return dt.strftime("%Y-%m-%dT%H:%M")
    except ValueError:
        return None


def _parse_dt(due: str | None) -> datetime | None:
    """只有精确到分钟的时间才参与冲突计算。"""
    if not due or "T" not in due:
        return None
    try:
        return datetime.strptime(due, "%Y-%m-%dT%H:%M")
    except ValueError:
        return None


def _postprocess(data: dict, ref: date, *, full_text: str = "") -> dict:
    """规则层：清洗字段、补缺失标记、依赖兜底、算冲突、去重、编号。"""
    tasks: list[dict] = []

    for item in data.get("tasks") or []:
        if not isinstance(item, dict):
            continue

        name = str(item.get("task") or "").strip()
        if not name:
            continue

        due = _normalise_due(item.get("due"))
        location = item.get("location")
        location = str(location).strip() if location else None
        if location in {"None", "null", "-", "无", "未提及"}:
            location = None

        # duration_days：夹在 0.1 ~ 30 之间，异常值当 null
        duration = item.get("duration_days")
        try:
            duration = float(duration) if duration is not None else None
            if duration and not (0.1 <= duration <= 30):
                duration = None
        except (TypeError, ValueError):
            duration = None

        # depends_on：清洗成非空字符串列表，去掉指向自己的
        depends = item.get("depends_on") or []
        if isinstance(depends, str):
            depends = [depends]
        depends = [
            str(d).strip()[:20]
            for d in depends
            if isinstance(d, str) and str(d).strip() and str(d).strip() != name
        ]

        missing: list[str] = []
        if not due:
            missing.append("截止时间")
        if not location:
            missing.append("地点")

        # 时间早于基准日期太多，多半是模型算错年份，降级为缺失
        if due:
            parsed = _parse_dt(due) or _safe_date(due)
            if parsed and parsed.date() < ref - timedelta(days=365):
                due = None
                if "截止时间" not in missing:
                    missing.append("截止时间")

        source = item.get("source")
        source = str(source).strip()[:SOURCE_MAX_LEN] if source else None
        if not source or source.lower() in {"none", "null", "无"}:
            source = None

        tasks.append(
            {
                "task": name[:40],
                "due": due,
                "location": location,
                "duration_days": duration,
                "depends_on": depends,
                "is_mandatory": bool(item.get("is_mandatory", True)),
                "source": source,
                "missing_fields": missing,
            }
        )

    tasks = _dedupe_tasks(tasks)

    external_deps = _normalise_external_deps(data.get("external_deps"), tasks)
    fields = _normalise_fields(data.get("fields"))
    conflicts = _normalise_conflicts(data.get("conflicts"))

    # 规则兜底：模型漏抽的依赖从原文句式补
    if full_text:
        _dep_fallback(full_text, tasks, external_deps)

    tasks = _dedupe_tasks(tasks)
    _break_cycles(tasks)
    tasks = _assign_ids(tasks)

    # 外部依赖的 blocks 关联到任务 id 后的正式任务名
    task_names = {t["task"] for t in tasks}
    for dep in external_deps:
        dep["blocks"] = [b for b in dep["blocks"] if b in task_names]

    conflicts += _rule_based_conflicts(tasks)
    conflicts = _dedupe_conflicts(conflicts)

    return {
        "tasks": tasks,
        "external_deps": external_deps,
        "fields": fields,
        "conflicts": conflicts,
    }


def _assign_ids(tasks: list[dict]) -> list[dict]:
    for i, t in enumerate(tasks, 1):
        t["id"] = f"t{i}"
    return tasks


def _normalise_external_deps(raw: Any, tasks: list[dict]) -> list[dict]:
    out: list[dict] = []
    if not isinstance(raw, list):
        return out
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()[:20]
        if not name:
            continue
        key = re.sub(r"\s+", "", name)
        if key in seen:
            continue
        seen.add(key)

        blocks = item.get("blocks") or []
        if isinstance(blocks, str):
            blocks = [blocks]
        blocks = [str(b).strip()[:40] for b in blocks if isinstance(b, str) and str(b).strip()]
        # blocks 没给时，看哪个任务的 depends_on 指向它
        if not blocks:
            blocks = [
                t["task"]
                for t in tasks
                if any(key and key in re.sub(r"\s+", "", d) for d in (t.get("depends_on") or []))
            ][:3]

        try:
            lead = float(item.get("lead_time_days", 3.0))
        except (TypeError, ValueError):
            lead = 3.0
        lead = min(max(lead, 0.5), 15.0)

        source = item.get("source")
        source = str(source).strip()[:SOURCE_MAX_LEN] if source else None

        out.append(
            {"name": name, "blocks": blocks, "lead_time_days": lead, "source": source}
        )
    return out


def _normalise_fields(raw: Any) -> list[dict]:
    out: list[dict] = []
    if not isinstance(raw, list):
        return out
    seen: set[tuple[str, str]] = set()
    for item in raw[:10]:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()[:12]
        value = str(item.get("value") or "").strip()[:30]
        if not name or not value:
            continue
        key = (name, value)
        if key in seen:
            continue
        seen.add(key)
        source = item.get("source")
        source = str(source).strip()[:SOURCE_MAX_LEN] if source else None
        out.append({"name": name, "value": value, "source": source})
    return out


def _dedupe_tasks(tasks: list[dict]) -> list[dict]:
    """分段抽取时同一任务可能被重复抽到，按名称 + 时间合并。"""
    seen: set[tuple[str, str]] = set()
    out: list[dict] = []
    for task in tasks:
        key = (re.sub(r"\s+", "", task["task"]), task.get("due") or "")
        if key in seen:
            continue
        seen.add(key)
        out.append(task)
    return out


def _safe_date(due: str) -> datetime | None:
    try:
        return datetime.strptime(due[:10], "%Y-%m-%d")
    except (ValueError, TypeError):
        return None


def _normalise_conflicts(raw: Any) -> list[dict]:
    out: list[dict] = []
    if not isinstance(raw, list):
        return out
    for item in raw:
        if isinstance(item, str):
            out.append({"type": "其他", "detail": item, "involved": []})
        elif isinstance(item, dict):
            detail = str(item.get("detail") or item.get("description") or "").strip()
            if not detail:
                continue
            involved = item.get("involved") or []
            if isinstance(involved, str):
                involved = [involved]
            out.append(
                {
                    "type": str(item.get("type") or "其他"),
                    "detail": detail,
                    "involved": [str(x) for x in involved],
                }
            )
    return out


def _rule_based_conflicts(tasks: list[dict]) -> list[dict]:
    """规则层冲突：同一天、时间相差 60 分钟以内的两个任务。

    语义矛盾（正文 vs 附件表述不一致）规则写不出来，交给大模型；
    这里只处理能用时间算的部分。
    """
    timed = [(dt, t) for t in tasks if (dt := _parse_dt(t["due"])) is not None]
    timed.sort(key=lambda x: x[0])

    out: list[dict] = []
    for (a_dt, a), (b_dt, b) in zip(timed, timed[1:]):
        if a_dt.date() != b_dt.date():
            continue
        delta = abs((b_dt - a_dt).total_seconds())
        # 完全相同的截止时间通常是同一条 deadline（如都要 17:00 前交表），
        # 不是排期冲突；只有接近但不重合（如 14:00 和 14:30）才算
        if delta == 0 or delta >= 3600:
            continue
        out.append(
            {
                "type": "时间冲突",
                "detail": (
                    f"{a['task']}（{a_dt.strftime('%H:%M')}）与 "
                    f"{b['task']}（{b_dt.strftime('%H:%M')}）时间过于接近"
                ),
                "involved": [a["task"], b["task"]],
            }
        )
    return out


def _dedupe_conflicts(conflicts: list[dict]) -> list[dict]:
    seen: set[str] = set()
    out: list[dict] = []
    for c in conflicts:
        key = re.sub(r"\s+", "", f"{c['type']}|{c['detail']}")[:80]
        if key in seen:
            continue
        seen.add(key)
        out.append(c)
    return out


# ============================ 自测 ============================
if __name__ == "__main__":
    demo_text = (
        "【文件：统计通知.pdf】\n"
        "[第1页正文] 各实验室须于9月28日17:00前完成 SJ3-SJ6 四张表的填报。\n"
        "[附件二 开始] [第4页正文] SJ4 表填报前需先完成数据校验，校验约需 2 个工作日。\n"
        "[附件三 开始] [第5页正文] SJ5 表中人员信息需经人事处确认后方可提交，确认约需 3 个工作日。\n"
        "[附件四 开始] [第6页正文] SJ6 表数据须与 SJ3 保持一致。\n"
        "另：以下为反诈案例通报。某同学被骗 1.2 万元，请大家提高警惕。\n"
    )
    demo = {
        "tasks": [
            {"task": "填报SJ3表", "due": "2026-09-28T17:00", "location": None,
             "duration_days": 0.5, "depends_on": [], "is_mandatory": True, "source": "正文"},
            {"task": "填报SJ4表", "due": "2026-09-28T17:00", "location": None,
             "duration_days": 0.5, "depends_on": [], "is_mandatory": True, "source": "附件二"},
            {"task": "填报SJ6表", "due": "2026-09-28T17:00", "location": None,
             "duration_days": 0.5, "depends_on": [], "is_mandatory": True, "source": "附件四"},
            # 模型不该抽出来的：案例通报内容（用于测试清洗，正常不会出现）
        ],
        "external_deps": [],
        "fields": [{"name": "截止时间", "value": "9月28日17:00", "source": "正文"}],
        "conflicts": [{"type": "正文与附件冲突", "detail": "正文要求25号前审核，附件表格写20号",
                       "involved": ["填报SJ3表"]}],
    }
    result = _postprocess(demo, date(2026, 9, 1), full_text=demo_text)
    print(json.dumps(result, ensure_ascii=False, indent=2))

    # 环检测自测
    cycle = [
        {"task": "甲", "due": "2026-09-25", "depends_on": ["乙"]},
        {"task": "乙", "due": "2026-09-26", "depends_on": ["甲"]},
    ]
    _break_cycles(cycle)
    print("环打断后:", [(t["task"], t["depends_on"]) for t in cycle])
