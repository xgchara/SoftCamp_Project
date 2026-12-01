from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import parser as attachment_parser


class AttachmentHeaderTests(unittest.TestCase):
    def test_detects_numbered_headers(self) -> None:
        cases = {
            "附件1": "附件1",
            "附 件 一": "附件一",
            "附件III": "附件III",
            "附表2：名单": "附表2",
            "附件三：材料要求": "附件三",
        }
        for line, expected in cases.items():
            with self.subTest(line=line):
                self.assertEqual(
                    attachment_parser._detect_attachment_header(line),
                    expected,
                )

    def test_detects_named_attachment(self) -> None:
        self.assertEqual(
            attachment_parser._detect_attachment_header("附件：报名表"),
            "附件：报名表",
        )

    def test_ignores_references_inside_sentences(self) -> None:
        cases = [
            "详见附件一",
            "请查看附件二中的材料说明",
            "附件二规定所有学生都要提交",
            "本通知的附件一为报名表",
        ]
        for line in cases:
            with self.subTest(line=line):
                self.assertIsNone(
                    attachment_parser._detect_attachment_header(line)
                )


class PdfSectionFormattingTests(unittest.TestCase):
    def test_splits_body_and_multiple_attachments(self) -> None:
        text = "\n".join(
            [
                "关于开展信息统计工作的通知",
                "详见附件一。",
                "附件一",
                "学生报名信息表",
                "附件二：材料清单",
                "请按清单提交材料。",
            ]
        )
        sections, active_attachment = attachment_parser._format_pdf_sections(
            page_number=5,
            text=text,
            current_attachment=None,
            content_kind="正文",
        )
        output = "\n".join(sections)

        self.assertIn("[第 5 页正文]", output)
        self.assertIn("[附件一 开始]", output)
        self.assertIn("[第 5 页 附件一 正文]", output)
        self.assertIn("[附件二 开始]", output)
        self.assertIn(
            "[第 5 页 附件二 正文]",
            output,
        )
        self.assertEqual(active_attachment, "附件二")
        self.assertEqual(output.count("开始]"), 2)

    def test_carries_attachment_scope_to_next_page(self) -> None:
        sections, active_attachment = attachment_parser._format_pdf_sections(
            page_number=6,
            text="提交截止时间为11月20日17:00。",
            current_attachment="附件二",
            content_kind="正文",
        )

        self.assertEqual(active_attachment, "附件二")
        self.assertIn("[第 6 页 附件二 正文]", sections[0])

    def test_image_marker_without_attachment(self) -> None:
        sections, _ = attachment_parser._format_pdf_sections(
            page_number=2,
            text="截图中的报名二维码和截止时间",
            current_attachment=None,
            content_kind="图片",
        )

        self.assertIn("[第 2 页图片]", sections[0])


class PdfOcrDecisionTests(unittest.TestCase):
    class FakePage:
        width = 1000
        height = 1000

        def __init__(self, images: list[dict[str, float]]) -> None:
            self.images = images

    def test_short_text_always_needs_ocr(self) -> None:
        page = self.FakePage([])
        self.assertTrue(
            attachment_parser._pdf_page_needs_ocr(page, "文字很少")
        )

    def test_decoration_below_one_percent_is_ignored(self) -> None:
        page = self.FakePage(
            [
                {"x0": 0, "x1": 50, "top": 0, "bottom": 100},
                {
                    "x0": 100,
                    "x1": 250,
                    "top": 100,
                    "bottom": 200,
                },
            ]
        )
        text = "这是一段长度超过三十个字符的页面正文，不应因为校徽而误触发OCR。"
        self.assertFalse(attachment_parser._pdf_page_needs_ocr(page, text))

    def test_total_image_area_at_three_percent_needs_ocr(self) -> None:
        page = self.FakePage(
            [
                {"x0": 0, "x1": 60, "top": 0, "bottom": 300},
                {"x0": 100, "x1": 160, "top": 0, "bottom": 300},
            ]
        )
        text = "这是一段长度超过三十个字符的页面正文，同时页面中包含通知截图。"
        self.assertTrue(attachment_parser._pdf_page_needs_ocr(page, text))


class DocxTableTests(unittest.TestCase):
    def test_horizontally_merged_cell_is_not_repeated(self) -> None:
        from docx import Document

        with TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "merged.docx"
            document = Document()
            table = document.add_table(rows=2, cols=3)
            table.cell(0, 0).text = "项目"
            merged = table.cell(0, 1).merge(table.cell(0, 2))
            merged.text = "合并内容"
            table.cell(1, 0).text = "A"
            table.cell(1, 1).text = "B"
            table.cell(1, 2).text = "B"
            document.save(path)

            content = attachment_parser.extract_file_content(path)

        self.assertIn("项目 | 合并内容", content)
        self.assertNotIn("合并内容 | 合并内容", content)
        self.assertIn("A | B | B", content)


if __name__ == "__main__":
    unittest.main()
