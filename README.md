# 校园通知归拢工具

把校园通知的正文、附件和截图解析成统一文本，再抽取任务、依赖关系和
可执行排期。

## 本地运行

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .\secrets.toml.example .\.streamlit\secrets.toml
```

把真实 Key 填入 `.streamlit/secrets.toml`，然后启动：

```powershell
.\.venv\Scripts\streamlit.exe run main.py
```

`.streamlit/secrets.toml` 已被 `.gitignore` 排除，禁止提交。

## 解析层

- 入口：`parser.py`
- 对外函数：`extract_text_list()`
- 返回：`[{"file_name": "...", "content": "..."}]`
- 支持：PDF、DOCX、XLSX/XLSM、CSV/TSV、常见图片和纯文本
- OCR：RapidOCR 优先，Windows 本地可降级到系统 OCR

## Streamlit Community Cloud

- Main file path：`main.py`
- Python 依赖：`requirements.txt`
- Secrets：在应用的 Settings → Secrets 中填写
- 当前公网地址：https://softcamp-project.streamlit.app

```toml
ZHIPU_API_KEY = "真实密钥"
```

云端为 Linux，不能使用 Windows OCR；部署环境必须安装并启用 RapidOCR。

