"""校园通知归拢工具 · 总装入口（A 负责）。

流程：
    上传文件 ──> parser.extract_text_list() ──┐
                                              ├──> ai_engine.extract() ──> ui.render_ui()
    粘贴文字 ──────────────────────────────────┘

三个模块的边界见 SCHEMA.md。本文件只做串联与错误处理，不写业务逻辑。
"""

from __future__ import annotations

import hashlib
import shutil
import tempfile
from datetime import date
from pathlib import Path

import streamlit as st

from ai_engine import extract  # A 的模块

# B 的模块：改名还没落地时不让页面直接崩，只禁用上传入口。
try:
    import parser as doc_parser  # type: ignore
except ImportError:  # pragma: no cover
    doc_parser = None

# C 的模块：ui.py 上线前用临时渲染兜底。
try:
    from ui import render_ui  # type: ignore
except ImportError:  # pragma: no cover
    render_ui = None


APP_NAME = "不漏"
APP_SLOGAN = "把一整份通知，拆成不会漏的待办"

SUPPORTED = [
    "pdf", "docx", "xlsx", "xlsm", "csv", "tsv",
    "txt", "md", "html", "htm",
    "png", "jpg", "jpeg", "webp", "bmp", "tif", "tiff", "gif",
]

MAX_UPLOAD_MB = 50  # 超过直接拒绝，防止拖垮内存（免费版只有 1GB）

st.set_page_config(page_title=APP_NAME, page_icon="📋", layout="centered")


# ============================ 辅助函数 ============================

@st.cache_data(show_spinner=False)
def _cached_extract(text: str, reference_date: str) -> dict:
    """同一份文本 + 同一基准日期，结果直接走缓存。

    答辩演示会反复用同一份样本：第一次 15 秒，第二次 0 秒。
    文本哈希进缓存 key，改一个字都会重新算。
    """
    return extract(text, reference_date=reference_date)


def _read_uploaded(file) -> str:
    """落盘到临时目录，解析完立刻删除。

    不要用 upload_file.name 直接写当前目录：中文名可能编码出错、
    同名会互相覆盖、还可能被构造出 ../ 这类路径。
    拼接时保留文件名边界（【文件：X】），模型才能写出"附件二"这样的来源。
    """
    if doc_parser is None:
        raise RuntimeError("解析模块 parser.py 尚未就位，暂时只能粘贴文字。")

    if file.size > MAX_UPLOAD_MB * 1024 * 1024:
        raise RuntimeError(f"文件超过 {MAX_UPLOAD_MB}MB，请拆分后再上传。")

    suffix = Path(file.name).suffix.lower().lstrip(".")
    if suffix and suffix not in SUPPORTED:
        raise RuntimeError(f"暂不支持 .{suffix} 格式。")

    tmpdir = Path(tempfile.mkdtemp(prefix="notice_"))
    try:
        path = tmpdir / f"upload{Path(file.name).suffix or '.txt'}"
        path.write_bytes(file.getbuffer())
        items = doc_parser.extract_text_list(str(path))
        # items 形如 [{"file_name": ..., "content": ...}]
        # 文件名边界必须保留：抽取引擎靠它区分正文和附件
        return "\n\n".join(
            f"【文件：{item.get('file_name', '未命名')}】\n{item.get('content', '')}"
            for item in items
        )
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _resolve_source(uploaded, pasted: str) -> tuple[str, str | None]:
    """返回 (文本, 错误信息)。"""
    if uploaded is not None:
        try:
            return _read_uploaded(uploaded), None
        except Exception as exc:
            return "", f"文件解析失败：{exc}"
    if pasted.strip():
        return pasted, None
    return "", None


def _card(task: dict, bg: str, border: str) -> None:
    due = task.get("due") or "时间未定"
    loc = task.get("location") or "地点未定"
    missing = task.get("missing_fields") or []
    warn = ""
    if missing:
        warn = (
            f"<div style='color:#b26b00;font-size:12px;margin-top:4px'>"
            f"⚠ 缺{'、'.join(missing)}</div>"
        )
    dep = task.get("depends_on") or []
    dep_html = ""
    if dep:
        dep_html = (
            f"<div style='color:#1a5fb4;font-size:12px;margin-top:4px'>"
            f"🔗 需先完成：{'、'.join(dep)}</div>"
        )
    dur = task.get("duration_days")
    dur_html = ""
    if dur:
        dur_html = f"　⏳ 约 {dur:g} 天"

    st.markdown(
        f"""
        <div style="background:{bg};border-left:4px solid {border};border-radius:8px;
                    padding:10px 12px;margin-bottom:8px;line-height:1.5">
          <div style="font-weight:600;font-size:15px;color:#1f1f1f">{task.get('task', '')}</div>
          <div style="font-size:13px;color:#555;margin-top:4px">🕒 {due}　📍 {loc}{dur_html}</div>
          {dep_html}{warn}
        </div>
        """,
        unsafe_allow_html=True,
    )


def _fallback_render(data: dict) -> None:
    """临时渲染，C 的 ui.py 到位后删除。

    故意做得简单：红区放必须做的，灰区放可选的，冲突单独提示。
    """
    tasks = data.get("tasks") or []
    must = [t for t in tasks if t.get("is_mandatory")]
    optional = [t for t in tasks if not t.get("is_mandatory")]

    st.divider()
    st.subheader(f"共 {len(tasks)} 件事")

    col_must, col_opt = st.columns(2)

    with col_must:
        st.markdown(f"#### 🔴 必须做（{len(must)}）")
        for t in must:
            _card(t, "#fdecec", "#d64545")

    with col_opt:
        st.markdown(f"#### ⚪ 可以做（{len(optional)}）")
        for t in optional:
            _card(t, "#f4f4f4", "#8a8a8a")

    conflicts = data.get("conflicts") or []
    if conflicts:
        st.markdown("#### ⚠️ 冲突提醒")
        for c in conflicts:
            st.error(f"**{c.get('type', '冲突')}** — {c.get('detail', '')}")

    external = data.get("external_deps") or []
    if external:
        st.markdown("#### 📮 需要提前办的外部事项")
        for d in external:
            blocks = "、".join(d.get("blocks") or []) or "（见任务清单）"
            lead = d.get("lead_time_days", 3)
            st.warning(
                f"**{d.get('name', '')}** — 卡住：{blocks}。"
                f"建议提前 {lead:g} 天发起"
                + (f"（{d.get('source')}）" if d.get("source") else "")
            )

    fields = data.get("fields") or []
    if fields:
        st.markdown("#### 📋 关键信息归拢")
        for f in fields:
            st.markdown(
                f"- **{f.get('name', '')}**：{f.get('value', '')}"
                + (f"（{f.get('source')}）" if f.get("source") else "")
            )


# ============================ 侧边栏 ============================

with st.sidebar:
    st.subheader("解析设置")
    ref_date = st.date_input(
        "相对时间基准",
        value=date.today(),
        help="用来换算「下周三」「后天」这类说法。测试历史样本时改成样本日期，"
             "否则年份会算错。",
    )
    st.divider()
    st.caption(
        "支持 PDF / Word / Excel / 图片（OCR）/ 纯文本。"
        "扫描件和截图会自动启用文字识别，会慢几秒。"
    )


# ============================ 主界面 ============================

st.title(APP_NAME)
st.caption(APP_SLOGAN)

tab_file, tab_text = st.tabs(["📎 上传通知文件", "⌨️ 直接粘贴文字"])

with tab_file:
    uploaded = st.file_uploader(
        "选择通知文件",
        type=SUPPORTED,
        label_visibility="collapsed",
    )
    if doc_parser is None:
        st.caption("⚠ 解析模块未就位，暂时只能用右侧粘贴。")

with tab_text:
    pasted = st.text_area(
        "粘贴通知内容",
        height=200,
        placeholder="把群里的通知、课代表的作业要求、学院公告直接粘进来……",
        label_visibility="collapsed",
    )

run = st.button("开始解析", type="primary", use_container_width=True)


# ============================ 处理 ============================

if "result" not in st.session_state:
    st.session_state.result = None
if "source_text" not in st.session_state:
    st.session_state.source_text = ""

if run:
    st.session_state.result = None
    st.session_state.source_text = ""

    if uploaded is not None and pasted.strip():
        st.info("文件和文字都提供了，本次按上传的文件处理。")

    source, error = _resolve_source(uploaded, pasted)

    if error:
        st.error(error)
        st.caption("扫描版 PDF 或截图依赖 OCR 引擎（rapidocr-onnxruntime），确认已安装。")
    elif not source.strip():
        if uploaded is None and not pasted.strip():
            st.warning("请先上传一个文件，或者粘贴一段通知文字。")
        else:
            st.error("没有提取到文字，可能是扫描件识别失败或文件为空。")
    else:
        st.session_state.source_text = source
        with st.status("正在整理成清单…", expanded=True) as status:
            st.write(f"已提取 {len(source)} 字（同一份文件第二次解析会直接出结果）")
            result = _cached_extract(source, ref_date.isoformat())
            count = len(result.get("tasks") or [])
            if result.get("error"):
                status.update(label="处理失败", state="error", expanded=False)
            elif count:
                status.update(label=f"完成：识别出 {count} 件事", state="complete", expanded=False)
            else:
                status.update(label="完成：没有识别出待办", state="complete", expanded=False)
        st.session_state.result = result


# ============================ 渲染 ============================

result = st.session_state.result

if result:
    if result.get("error"):
        st.error(result["error"])
    elif not result.get("tasks"):
        st.info("没识别出明确的待办事项。换一份内容更完整的通知试试。")
    elif render_ui is not None:
        render_ui(result)
    else:
        _fallback_render(result)


with st.expander("查看原始提取文本（排查用）"):
    st.text(st.session_state.source_text[:4000] or "（无）")
