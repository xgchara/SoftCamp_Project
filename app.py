import streamlit as st

# 设置页面标题
st.title("文件上传展示页面")
st.subheader("Streamlit前端演示")

# 文件上传组件
upload_file = st.file_uploader("请选择文件上传", type=None)

# 文本展示区域
st.markdown("### 文本展示区")
content = st.text_area("在这里输入文本", height=200)
if content:
    st.write("你输入的内容：")
    st.write(content)

# 上传文件后展示文件信息
if upload_file is not None:
    st.success("文件上传成功！")
    st.write("文件名：", upload_file.name)
    st.write("文件大小：", upload_file.size, "字节")


# ========== 行动清单展示函数 ==========
def render_ui(tasks_json):
    """接收 JSON 字典，在网页上渲染行动清单。
    兼容两种格式：
    1) {"tasks": [{...}, {...}]}                                   多任务
    2) {"task_name": ..., "task_time": ..., "task_location": ...}  大模型返回的单任务
    """
    tasks = tasks_json.get("tasks") or []
    if not tasks and tasks_json.get("task_name"):
        tasks = [tasks_json]  # 单任务包成列表，后面统一处理

    if not tasks:
        st.info("tasks_json 中没有可展示的任务。")
        return

    rows = [{
        "任务": t.get("task") or t.get("task_name", "-"),
        "截止时间": t.get("due") or t.get("task_time", "-"),
        "地点": t.get("location") or t.get("task_location", "-"),
        "出处": t.get("source", "-"),
        "缺失字段": "、".join(t.get("missing_fields") or []) or "-",
    } for t in tasks]
    st.table(rows)

    # 冲突标红
    for c in tasks_json.get("conflicts") or []:
        st.error(f"[{c.get('type', '未知类型')}] {c.get('detail', '')}")
