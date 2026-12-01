from __future__ import annotations

import csv
import hashlib
import io
import os
import re
import subprocess
import tempfile
import unicodedata
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

from PIL import Image, ImageOps


TextItem = dict[str, str]

IMAGE_EXTENSIONS = {
    ".bmp",
    ".gif",
    ".jpeg",
    ".jpg",
    ".png",
    ".tif",
    ".tiff",
    ".webp",
}
TEXT_EXTENSIONS = {".txt", ".md", ".json", ".xml", ".html", ".htm"}
SUPPORTED_EXTENSIONS = (
    IMAGE_EXTENSIONS
    | TEXT_EXTENSIONS
    | {".pdf", ".docx", ".xlsx", ".xlsm", ".csv", ".tsv"}
)

_OCR_ENGINE: Any | None = None
_OCR_ENGINE_KIND: str | None = None

IMAGE_AREA_RATIO = 0.03
MIN_IMAGE_RATIO = 0.01
PDF_OCR_RESOLUTION = 150
WINDOWS_OCR_PDF_RESOLUTION = 200
PARALLEL_OCR_MAX_WORKERS = 3

_ATTACHMENT_NUMBER_RE = re.compile(
    r"^(附\s*[件表录])\s*([0-9]+|[一二三四五六七八九十百]+|[IVXLCDMivxlcdm]+)"
    r"(?=$|[\s：:、,，.。;；\-—_()（）【】\[\]])"
)
_ATTACHMENT_NAMED_RE = re.compile(
    r"^(附\s*[件表录])\s*[:：]\s*([^\s：:，。；;]{1,24})(?:\s|$)"
)


def extract_text_list(
    file_paths: str | Path | Iterable[str | Path],
) -> list[TextItem]:
    """批量读取本地文件，并严格返回 file_name/content 两项结构。"""

    files = _normalise_file_paths(file_paths)
    text_list: list[TextItem] = []

    for file_path in files:
        try:
            content = extract_file_content(file_path)
        except Exception as exc:  # 单个文件失败时不中断整批任务
            content = f"[读取失败] {type(exc).__name__}: {exc}"

        text_list.append(
            {
                "file_name": file_path.name,
                "content": content.strip() or "未提取到可用文字。",
            }
        )

    return text_list


def extract_file_content(file_path: str | Path) -> str:
    """读取一个文件，并把正文、表格和截图文字汇总成一个字符串。"""

    path = Path(file_path).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"文件不存在：{path}")

    suffix = path.suffix.lower()
    if suffix == ".pdf":
        return _extract_pdf(path)
    if suffix == ".docx":
        return _extract_docx(path)
    if suffix in {".xlsx", ".xlsm"}:
        return _extract_excel(path)
    if suffix in {".csv", ".tsv"}:
        return _extract_csv(path)
    if suffix in IMAGE_EXTENSIONS:
        return _extract_image_file(path)
    if suffix in TEXT_EXTENSIONS:
        return _read_text_file(path)

    raise ValueError(
        f"暂不支持 {suffix or '无扩展名'} 文件。"
        "支持 PDF、DOCX、XLSX/XLSM、CSV/TSV、常见图片和纯文本。"
    )


def extract_image_text(file_path: str | Path) -> str:
    """单独识别一张本地截图中的文字。"""

    path = Path(file_path).expanduser().resolve()
    if path.suffix.lower() not in IMAGE_EXTENSIONS:
        raise ValueError(f"不是受支持的图片格式：{path}")
    return _ocr_image_bytes(path.read_bytes(), source=path.name)


def _normalise_file_paths(
    file_paths: str | Path | Iterable[str | Path],
) -> list[Path]:
    if isinstance(file_paths, (str, Path)):
        raw_paths: Sequence[str | Path] = [file_paths]
    else:
        raw_paths = list(file_paths)

    files: list[Path] = []
    for raw_path in raw_paths:
        path = Path(raw_path).expanduser().resolve()
        if path.is_dir():
            files.extend(
                sorted(
                    child
                    for child in path.rglob("*")
                    if child.is_file()
                    and child.suffix.lower() in SUPPORTED_EXTENSIONS
                )
            )
        else:
            files.append(path)

    return files


def _extract_pdf(path: Path) -> str:
    import pdfplumber

    page_sections: list[list[str]] = []
    ocr_pages: list[tuple[int, str | None]] = []
    current_attachment: str | None = None

    with pdfplumber.open(path) as pdf:
        for page_number, page in enumerate(pdf.pages, start=1):
            sections_for_page: list[str] = []
            page_text, page_tables = _extract_pdf_page_text_and_tables(page)

            if page_text:
                text_sections, current_attachment = _format_pdf_sections(
                    page_number=page_number,
                    text=page_text,
                    current_attachment=current_attachment,
                    content_kind="正文",
                )
                sections_for_page.extend(text_sections)

            table_texts: list[str] = []
            for table_number, table in enumerate(page_tables, start=1):
                table_text = _rows_to_text(table)
                if table_text:
                    table_texts.append(table_text)
                    marker = _pdf_location_marker(
                        page_number,
                        f"表格 {table_number}",
                        current_attachment,
                    )
                    sections_for_page.append(f"{marker}\n{table_text}")

            ocr_decision_text = "\n".join([page_text, *table_texts])
            if _pdf_page_needs_ocr(page, ocr_decision_text):
                ocr_pages.append((page_number, current_attachment))

            page_sections.append(sections_for_page)

    ocr_results = _ocr_pdf_pages(
        path,
        [page_number for page_number, _ in ocr_pages],
    )
    for page_number, attachment_scope in ocr_pages:
        ocr_text, ocr_error = ocr_results.get(
            page_number,
            (None, RuntimeError("OCR 未执行")),
        )
        if ocr_error is not None:
            marker = _pdf_location_marker(
                page_number,
                "图片识别失败",
                attachment_scope,
            )
            page_sections[page_number - 1].append(
                f"{marker} {type(ocr_error).__name__}: {ocr_error}"
            )
        elif ocr_text:
            image_sections, _ = _format_pdf_sections(
                page_number=page_number,
                text=ocr_text,
                current_attachment=attachment_scope,
                content_kind="图片",
            )
            page_sections[page_number - 1].extend(image_sections)

    return _join_sections(
        section for page in page_sections for section in page
    )


def _extract_pdf_page_text_and_tables(
    page: Any,
) -> tuple[str, list[list[list[Any]]]]:
    """正文提取时排除表格区域，避免正文和表格重复输出。"""

    try:
        found_tables = page.find_tables() or []
    except Exception:
        found_tables = []

    if not found_tables:
        return _clean_text(page.extract_text() or ""), []

    table_boxes = [tuple(table.bbox) for table in found_tables]

    def outside_tables(obj: dict[str, Any]) -> bool:
        if obj.get("object_type") != "char":
            return True
        center_x = (float(obj.get("x0", 0)) + float(obj.get("x1", 0))) / 2
        center_y = (float(obj.get("top", 0)) + float(obj.get("bottom", 0))) / 2
        return not any(
            left <= center_x <= right and top <= center_y <= bottom
            for left, top, right, bottom in table_boxes
        )

    try:
        filtered_page = page.filter(outside_tables)
        body_text = _clean_text(filtered_page.extract_text() or "")
    except Exception:
        body_text = _clean_text(page.extract_text() or "")

    extracted_tables: list[list[list[Any]]] = []
    for table in found_tables:
        try:
            extracted = table.extract()
        except Exception:
            continue
        if extracted:
            extracted_tables.append(extracted)

    return body_text, extracted_tables


def _detect_attachment_header(line: str) -> str | None:
    """只把段落开头的短标题识别为附件名，避免误判“详见附件一”。"""

    normalized = unicodedata.normalize("NFKC", line).strip()
    if not normalized or len(normalized) > 80:
        return None

    number_match = _ATTACHMENT_NUMBER_RE.match(normalized)
    if number_match:
        kind = re.sub(r"\s+", "", number_match.group(1))
        return f"{kind}{number_match.group(2)}"

    named_match = _ATTACHMENT_NAMED_RE.match(normalized)
    if named_match:
        kind = re.sub(r"\s+", "", named_match.group(1))
        title = re.sub(r"\s+", "", named_match.group(2))
        return f"{kind}：{title}"

    return None


def _format_pdf_sections(
    page_number: int,
    text: str,
    current_attachment: str | None,
    content_kind: str,
) -> tuple[list[str], str | None]:
    """按附件标题切分单页文字，并给每段加上来源标记。"""

    sections: list[str] = []
    active_attachment = current_attachment
    buffer: list[str] = []

    def flush_buffer() -> None:
        if not buffer:
            return
        cleaned = _clean_text("\n".join(buffer))
        buffer.clear()
        if not cleaned:
            return
        marker = _pdf_location_marker(
            page_number,
            content_kind,
            active_attachment,
        )
        sections.append(f"{marker}\n{cleaned}")

    for line in text.splitlines():
        attachment_header = _detect_attachment_header(line)
        if attachment_header:
            flush_buffer()
            sections.append(f"[{attachment_header} 开始]")
            active_attachment = attachment_header
            buffer.append(line)
        else:
            buffer.append(line)

    flush_buffer()
    return sections, active_attachment


def _pdf_location_marker(
    page_number: int,
    content_kind: str,
    attachment: str | None,
) -> str:
    if attachment:
        return f"[第 {page_number} 页 {attachment} {content_kind}]"
    if content_kind == "正文":
        return f"[第 {page_number} 页正文]"
    return f"[第 {page_number} 页{content_kind}]"


def _extract_docx(path: Path) -> str:
    from docx import Document
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    document = Document(path)
    sections: list[str] = []
    paragraph_buffer: list[str] = []
    table_number = 0

    def flush_paragraphs() -> None:
        if paragraph_buffer:
            sections.append("[正文]\n" + "\n".join(paragraph_buffer))
            paragraph_buffer.clear()

    for child in document.element.body.iterchildren():
        if child.tag.endswith("}p"):
            paragraph = Paragraph(child, document)
            text = _clean_text(paragraph.text)
            if text:
                paragraph_buffer.append(text)
        elif child.tag.endswith("}tbl"):
            flush_paragraphs()
            table_number += 1
            table = Table(child, document)
            rows = [
                _docx_row_cell_texts(row)
                for row in table.rows
            ]
            table_text = _rows_to_text(rows)
            if table_text:
                sections.append(f"[表格 {table_number}]\n{table_text}")

    flush_paragraphs()

    # 某些 Word 文件的正文位于文本框或内容控件中。
    if not any(section.startswith("[正文]") for section in sections):
        extra_text = _docx_textbox_text(path)
        if extra_text:
            sections.insert(0, f"[正文]\n{extra_text}")

    seen_images: set[str] = set()
    image_number = 0
    with zipfile.ZipFile(path) as archive:
        media_names = sorted(
            name
            for name in archive.namelist()
            if name.startswith("word/media/") and not name.endswith("/")
        )
        for media_name in media_names:
            image_bytes = archive.read(media_name)
            digest = hashlib.sha256(image_bytes).hexdigest()
            if digest in seen_images:
                continue
            seen_images.add(digest)

            try:
                ocr_text = _ocr_image_bytes(
                    image_bytes, source=Path(media_name).name
                )
            except Exception as exc:
                sections.append(
                    f"[图片 {Path(media_name).name} 识别失败] "
                    f"{type(exc).__name__}: {exc}"
                )
                continue

            if ocr_text:
                image_number += 1
                sections.append(f"[图片文字 {image_number}]\n{ocr_text}")

    return _join_sections(sections)


def _docx_row_cell_texts(row: Any) -> list[str]:
    """横向合并单元格在 python-docx 中会出现多次，只保留一次。"""

    texts: list[str] = []
    previous_tc: Any | None = None
    for cell in row.cells:
        current_tc = cell._tc
        if current_tc is previous_tc:
            continue
        texts.append(cell.text)
        previous_tc = current_tc
    return texts


def _extract_excel(path: Path) -> str:
    from openpyxl import load_workbook

    workbook = load_workbook(path, data_only=True, read_only=False)
    sections: list[str] = []
    seen_images: set[str] = set()
    image_number = 0

    try:
        for worksheet in workbook.worksheets:
            rows: list[list[Any]] = []
            for row in worksheet.iter_rows(values_only=True):
                if any(value not in (None, "") for value in row):
                    rows.append(list(row))
            table_text = _rows_to_text(rows)
            if table_text:
                sections.append(
                    f"[工作表：{worksheet.title}]\n{table_text}"
                )

            for image in getattr(worksheet, "_images", []):
                image_bytes = image._data()
                digest = hashlib.sha256(image_bytes).hexdigest()
                if digest in seen_images:
                    continue
                seen_images.add(digest)

                try:
                    ocr_text = _ocr_image_bytes(image_bytes, source=worksheet.title)
                except Exception as exc:
                    sections.append(
                        f"[工作表 {worksheet.title} 内图片识别失败] "
                        f"{type(exc).__name__}: {exc}"
                    )
                    continue

                if ocr_text:
                    image_number += 1
                    sections.append(f"[表格图片文字 {image_number}]\n{ocr_text}")
    finally:
        workbook.close()

    return _join_sections(sections)


def _extract_csv(path: Path) -> str:
    raw_text = _read_text_with_fallback(path)
    sample = raw_text[:4096]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",\t;")
        row_delimiter = dialect.delimiter
    except csv.Error:
        row_delimiter = "\t" if path.suffix.lower() == ".tsv" else ","

    rows = list(csv.reader(io.StringIO(raw_text), delimiter=row_delimiter))
    return _rows_to_text(rows)


def _extract_image_file(path: Path) -> str:
    text = _ocr_image_bytes(path.read_bytes(), source=path.name)
    return f"[截图文字]\n{text}" if text else ""


def _read_text_file(path: Path) -> str:
    return _clean_text(_read_text_with_fallback(path))


def _read_text_with_fallback(path: Path) -> str:
    raw_bytes = path.read_bytes()
    for encoding in ("utf-8-sig", "gb18030", "utf-16", "big5"):
        try:
            return raw_bytes.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw_bytes.decode("utf-8", errors="replace")


def _docx_textbox_text(path: Path) -> str:
    from lxml import etree

    with zipfile.ZipFile(path) as archive:
        try:
            xml_bytes = archive.read("word/document.xml")
        except KeyError:
            return ""

    root = etree.fromstring(xml_bytes)
    namespaces = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    blocks: list[str] = []
    for block in root.xpath(".//w:txbxContent", namespaces=namespaces):
        text = "".join(block.xpath(".//w:t/text()", namespaces=namespaces))
        if text.strip():
            blocks.append(_clean_text(text))
    return "\n".join(blocks)


def _pdf_page_needs_ocr(page: Any, page_text: str) -> bool:
    if len(re.sub(r"\s+", "", page_text)) < 30:
        return True

    page_area = float(page.width) * float(page.height)
    if page_area <= 0:
        return False

    image_area = 0.0
    for image in page.images:
        width = float(image.get("x1", 0)) - float(image.get("x0", 0))
        height = float(image.get("bottom", 0)) - float(image.get("top", 0))
        if width <= 0 or height <= 0:
            continue
        image_ratio = (width * height) / page_area
        if image_ratio < MIN_IMAGE_RATIO:
            continue
        image_area += width * height

    return image_area / page_area >= IMAGE_AREA_RATIO


def _ocr_pdf_pages(
    path: Path,
    page_numbers: Iterable[int],
) -> dict[int, tuple[str | None, Exception | None]]:
    """一次打开 PDF，批量渲染需要 OCR 的页面。"""

    import pdfplumber

    page_numbers = list(page_numbers)
    if not page_numbers:
        return {}

    try:
        _, engine_kind = _get_ocr_engine()
    except Exception as exc:
        return {page_number: (None, exc) for page_number in page_numbers}

    resolution = (
        WINDOWS_OCR_PDF_RESOLUTION
        if engine_kind == "windows"
        else PDF_OCR_RESOLUTION
    )
    results: dict[int, tuple[str | None, Exception | None]] = {}
    page_images: dict[int, bytes] = {}

    try:
        with pdfplumber.open(path) as document:
            for page_number in page_numbers:
                try:
                    page = document.pages[page_number - 1]
                    rendered = page.to_image(
                        resolution=resolution,
                        antialias=True,
                    ).original
                    output = io.BytesIO()
                    rendered.convert("RGB").save(output, format="PNG")
                    page_images[page_number] = output.getvalue()
                except Exception as exc:
                    results[page_number] = (None, exc)
    except Exception as exc:
        for page_number in page_numbers:
            results.setdefault(page_number, (None, exc))

    if engine_kind in {"rapidocr", "windows"} and len(page_images) > 1:
        with ThreadPoolExecutor(
            max_workers=min(PARALLEL_OCR_MAX_WORKERS, len(page_images))
        ) as executor:
            futures = {
                executor.submit(
                    _ocr_image_bytes,
                    image_bytes,
                    f"PDF 第 {page_number} 页",
                ): page_number
                for page_number, image_bytes in page_images.items()
            }
            for future in as_completed(futures):
                page_number = futures[future]
                try:
                    results[page_number] = (future.result(), None)
                except Exception as exc:
                    results[page_number] = (None, exc)
    else:
        for page_number, image_bytes in page_images.items():
            try:
                text = _ocr_image_bytes(
                    image_bytes,
                    source=f"PDF 第 {page_number} 页",
                )
                results[page_number] = (text, None)
            except Exception as exc:
                results[page_number] = (None, exc)

    return results


def _ocr_image_bytes(image_bytes: bytes, source: str = "图片") -> str:
    image = _open_and_prepare_image(image_bytes)
    engine, engine_kind = _get_ocr_engine()

    if engine_kind == "rapidocr":
        return _ocr_with_rapidocr(engine, image)
    if engine_kind == "paddleocr":
        return _ocr_with_paddleocr(engine, image)
    if engine_kind == "tesseract":
        return _ocr_with_tesseract(image)
    if engine_kind == "windows":
        return _ocr_with_windows(image)

    raise RuntimeError(
        f"未找到可用的 OCR 引擎，无法识别 {source}。"
    )


def _get_ocr_engine() -> tuple[Any, str]:
    global _OCR_ENGINE, _OCR_ENGINE_KIND

    if _OCR_ENGINE is not None and _OCR_ENGINE_KIND is not None:
        return _OCR_ENGINE, _OCR_ENGINE_KIND

    try:
        from rapidocr_onnxruntime import RapidOCR
    except ImportError:
        pass
    else:
        _OCR_ENGINE = RapidOCR()
        _OCR_ENGINE_KIND = "rapidocr"
        return _OCR_ENGINE, _OCR_ENGINE_KIND

    try:
        from paddleocr import PaddleOCR
    except ImportError:
        pass
    else:
        try:
            _OCR_ENGINE = PaddleOCR(use_angle_cls=True, lang="ch", show_log=False)
        except TypeError:
            _OCR_ENGINE = PaddleOCR(lang="ch")
        _OCR_ENGINE_KIND = "paddleocr"
        return _OCR_ENGINE, _OCR_ENGINE_KIND

    try:
        import pytesseract
    except ImportError:
        pass
    else:
        _OCR_ENGINE = pytesseract
        _OCR_ENGINE_KIND = "tesseract"
        return _OCR_ENGINE, _OCR_ENGINE_KIND

    windows_ocr_script = Path(__file__).with_name("windows_ocr.ps1")
    if os.name == "nt" and windows_ocr_script.is_file():
        _OCR_ENGINE = windows_ocr_script
        _OCR_ENGINE_KIND = "windows"
        return _OCR_ENGINE, _OCR_ENGINE_KIND

    raise RuntimeError(
        "未找到 OCR 引擎。Windows 用户请保留 windows_ocr.ps1；"
        "也可以安装 rapidocr-onnxruntime、paddleocr 或 pytesseract。"
    )


def _ocr_with_rapidocr(engine: Any, image: Image.Image) -> str:
    import numpy as np

    raw_result = engine(np.asarray(image))
    if isinstance(raw_result, tuple):
        raw_result = raw_result[0]

    if hasattr(raw_result, "txts"):
        texts = list(raw_result.txts or [])
        return _clean_ocr_lines(texts)

    texts: list[str] = []
    if raw_result:
        for item in raw_result:
            if isinstance(item, dict):
                text = item.get("txt") or item.get("text") or ""
                score = float(item.get("score", 1.0))
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                text = item[1]
                try:
                    score = float(item[2]) if len(item) >= 3 else 1.0
                except (TypeError, ValueError):
                    score = 1.0
            else:
                continue
            if str(text).strip() and score >= 0.30:
                texts.append(str(text))

    return _clean_ocr_lines(texts)


def _ocr_with_paddleocr(engine: Any, image: Image.Image) -> str:
    import numpy as np

    texts: list[str] = []
    if hasattr(engine, "predict"):
        result = engine.predict(np.asarray(image))
        for page_result in result or []:
            data = getattr(page_result, "json", None)
            if isinstance(data, dict):
                for value in data.get("res", {}).get("rec_texts", []):
                    texts.append(str(value))
            elif isinstance(page_result, dict):
                for value in page_result.get("rec_texts", []):
                    texts.append(str(value))
    else:
        result = engine.ocr(np.asarray(image), cls=True)
        for page_result in result or []:
            for line in page_result or []:
                if len(line) >= 2 and isinstance(line[1], (list, tuple)):
                    text = line[1][0]
                    score = float(line[1][1]) if len(line[1]) > 1 else 1.0
                    if score >= 0.30:
                        texts.append(str(text))

    return _clean_ocr_lines(texts)


def _ocr_with_tesseract(image: Image.Image) -> str:
    import pytesseract

    try:
        text = pytesseract.image_to_string(image, lang="chi_sim+eng")
    except pytesseract.TesseractError:
        text = pytesseract.image_to_string(image)
    return _clean_ocr_lines(text.splitlines())


def _ocr_with_windows(image: Image.Image) -> str:
    helper_path = Path(__file__).with_name("windows_ocr.ps1")
    if not helper_path.is_file():
        raise FileNotFoundError(f"Windows OCR 辅助脚本不存在：{helper_path}")

    with tempfile.TemporaryDirectory(prefix="campus_notice_ocr_") as temp_dir:
        image_path = Path(temp_dir) / "image.png"
        image.save(image_path, format="PNG")
        completed = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(helper_path),
                "-ImagePath",
                str(image_path),
            ],
            capture_output=True,
            timeout=120,
            check=False,
        )

    if completed.returncode != 0:
        error_text = completed.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"Windows OCR 执行失败：{error_text}")

    output = completed.stdout.decode("utf-8-sig", errors="replace")
    return _clean_ocr_lines(output.splitlines())


def _open_and_prepare_image(image_bytes: bytes) -> Image.Image:
    with Image.open(io.BytesIO(image_bytes)) as opened:
        image = ImageOps.exif_transpose(opened).convert("RGB")

    width, height = image.size
    if min(width, height) < 60:
        raise ValueError(f"图片尺寸过小，无法可靠识别：{width}×{height}")

    longest_side = max(width, height)
    if longest_side < 1200:
        scale = min(2.5, 1200 / longest_side)
        image = image.resize(
            (round(width * scale), round(height * scale)),
            Image.Resampling.LANCZOS,
        )
    elif longest_side > 4200:
        scale = 4200 / longest_side
        image = image.resize(
            (round(width * scale), round(height * scale)),
            Image.Resampling.LANCZOS,
        )

    return image


def _rows_to_text(rows: Iterable[Iterable[Any]]) -> str:
    output_rows: list[str] = []
    for row in rows:
        cells = [_cell_to_text(cell) for cell in row]
        if any(cells):
            output_rows.append(" | ".join(cells).rstrip())
    return "\n".join(output_rows)


def _cell_to_text(value: Any) -> str:
    if value is None:
        return ""
    if hasattr(value, "isoformat"):
        try:
            value = value.isoformat()
        except (TypeError, ValueError):
            pass
    return re.sub(r"\s+", " ", str(value)).strip()


def _clean_ocr_lines(lines: Iterable[Any]) -> str:
    cleaned: list[str] = []
    previous = ""
    for line in lines:
        text = re.sub(r"[ \t]+", " ", str(line)).strip()
        text = re.sub(
            r"(?<=[\u3400-\u9fff]) +(?=[\u3400-\u9fff])",
            "",
            text,
        )
        text = re.sub(
            r"(?<=[\u3400-\u9fff]) +(?=[，。！？；：、（）《》“”])",
            "",
            text,
        )
        text = re.sub(
            r"(?<=[，。！？；：、（）《》“”]) +(?=[\u3400-\u9fff])",
            "",
            text,
        )
        if not text or text == previous:
            continue
        cleaned.append(text)
        previous = text
    return "\n".join(cleaned)


def _clean_text(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = [re.sub(r"[ \t]+", " ", line).rstrip() for line in text.splitlines()]
    text = "\n".join(lines)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _join_sections(sections: Iterable[str]) -> str:
    return _clean_text("\n\n".join(section for section in sections if section.strip()))
