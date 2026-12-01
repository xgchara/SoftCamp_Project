from __future__ import annotations

import argparse
from pathlib import Path

from parser import extract_text_list


DEFAULT_PDF = Path(
    Path(__file__).with_name("samples")
    / "multi_attachment_fixture.pdf"
)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("pdf", nargs="?", type=Path, default=DEFAULT_PDF)
    args = parser.parse_args()

    content = extract_text_list(args.pdf)[0]["content"]
    assertions = {
        "正文保留": "[第 1 页正文]" in content,
        "正文引用未误判": content.count("[附件一 开始]") == 1,
        "附件一开始": "[附件一 开始]" in content,
        "附件二开始": "[附件二 开始]" in content,
        "附件二图片归属": "页 附件二 图片]" in content,
        "附件二跨页归属": content.count("页 附件二 正文]") >= 2,
        "表格未在正文重复": content.count("某同学") == 2,
    }

    for name, passed in assertions.items():
        print(f"{name}: {'通过' if passed else '失败'}")
    failed = [name for name, passed in assertions.items() if not passed]
    if failed:
        raise SystemExit(f"集成测试失败：{', '.join(failed)}")

    output_path = Path(__file__).with_name(
        f"{args.pdf.stem}_checked.txt"
    )
    output_path.write_text(content, encoding="utf-8")
    print(f"全部通过，输出：{output_path}")


if __name__ == "__main__":
    main()
