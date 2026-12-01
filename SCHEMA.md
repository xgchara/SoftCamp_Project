# 接口契约（SCHEMA v2）

三个模块之间只通过这里定义的格式通信。**字段名一个字都不能改**，要改先在群里说。

v2 变更（2026-11-20）：Task 新增 `id / duration_days / depends_on`，新增 `external_deps` 和 `fields` 两层，`source` 从"抄原文"改为"写位置"。

## 一、B → A：解析层输出

```python
extract_text_list(
    file_path: str | Path | Iterable[str | Path],
) -> list[dict]
```

返回：

```python
[
    {"file_name": "统计通知.pdf", "content": "……完整文本……"},
]
```

约定：

- 一个文件一条，`content` 是已经把正文、表格、OCR 文字拼在一起的纯文本
- 不做任何摘要、不改写、不丢内容
- 解析失败时 `content` 填 `"[读取失败] 原因"`，不要抛异常中断整批

**content 内部必须带两种位置标记**（v2 新增，这是附件级溯源的前提）：

```text
[第 1 页正文]          ← 已有，保持
[附件二 开始]          ← 新增：附件标题行之前插入
[第 4 页 附件二 正文]   ← 附件区段正文
[第 5 页 附件二 图片]   ← 附件区段 OCR
[第 5 页 附件二 表格 1] ← 附件区段表格
```

识别规则（防误判）：

1. 只匹配**独占一行**、长度 ≤ 80 字的标题行
2. 形如 `附件一 / 附表2 / 附件III / 附件：报名表`
   （编号支持阿拉伯数字、中文数字和罗马数字）
3. **排除**含"详见附件一""参见附件2""如附件"的正文引用句
4. 附件名保持原有编号形式，不统一成阿拉伯数字

附件正文、OCR 和表格标记都沿用 `[第 N 页 附件X 内容类型]`，
比只写 `[第 N 页 附件X]` 多一个内容类型后缀，但 `file_name/content`
外层字段不变。

A 侧消费方式（main.py 已实现）：

```python
text = "\n\n".join(
    f"【文件：{item.get('file_name', '未命名')}】\n{item.get('content', '')}"
    for item in items
)
```

## 二、A → C / 界面：抽取引擎输出

```python
ai_engine.extract(text: str, reference_date: str | None = None) -> dict
```

返回结构：

```json
{
  "tasks": [
    {
      "id": "t2",
      "task": "填报SJ4表",
      "due": "2026-09-28T17:00",
      "duration_days": 0.5,
      "depends_on": ["完成数据校验"],
      "location": null,
      "is_mandatory": true,
      "source": "附件二",
      "missing_fields": ["地点"]
    }
  ],
  "external_deps": [
    {"name": "人事处确认", "blocks": ["填报SJ5表"], "lead_time_days": 3.0, "source": "附件三"}
  ],
  "fields": [
    {"name": "截止时间", "value": "9月28日17:00", "source": "正文"}
  ],
  "conflicts": [
    {"type": "正文与附件冲突", "detail": "正文要求25号前审核，附件表格写20号", "involved": ["填报SJ3表"]}
  ]
}
```

字段约定：

| 字段 | 规则 |
|---|---|
| `id` | `t1, t2, …`，去重排序后由引擎分配，排期算法引用它 |
| `due` | **只输出 ISO 8601**（`2026-09-28T17:00` 或 `2026-09-28`），推不出就 `null` |
| `duration_days` | 引擎估计的工时（天），排期层可让用户在界面上改 |
| `depends_on` | 前置事项短语，**指向其他任务的 `task` 名或外部依赖的 `name`** |
| `external_deps` | 等待外部单位办事，单独一层。`lead_time_days` 是等待时间，不是工时，排期时不受课表影响 |
| `fields` | 字段级归拢：附件表格里的关键键值对，最多 10 条 |
| `source` | **只写位置**（`正文` / `附件二`），不抄原文 |
| `missing_fields` | 缺什么提示什么，缺时间的任务排期层不要丢，排最后标"待定" |

失败时返回带 `"error"` 键的 dict，界面据此提示，不抛异常。

## 三、C 的排期层输入输出

输入：上面整个 dict + 用户的课表空档（侧边栏 21 格勾选：周一~周日 × 上午/下午/晚上）。

输出（排期层追加进每个任务，不要改原有字段）：

```json
{
  "suggested_time": "9/24 上午",
  "slack_days": 1.0
}
```

- `slack_days`（总时差）为负 → 触发"来不及"预警，例如：外部依赖需要 3 天、
  但按依赖链只剩 2 天 → 提示"今天就去发起确认"
- 外部依赖排在依赖链最前端（先发起等待，等待期间可做别的任务）
- 有课的时段不排任务

## 四、配置

API Key 走 `st.secrets["ZHIPU_API_KEY"]` 或同名环境变量，**绝不写进源码**。
模板见 `secrets.toml.example`。

`ai_engine.py` 顶部可调参数：`MODEL_NAME`（默认 glm-4-flash）、`CHUNK_SIZE`（8000）、
`CHUNK_OVERLAP`（200）、`MAX_WORKERS`（3，报 429 降到 2）。
