"""Fixed isolated entry point for extracting one captured Office file."""

import sys
from pathlib import Path


if __name__ == "__main__":
    version, suffix, *packages = sys.argv[1:]
    if version != f"{sys.version_info.major}.{sys.version_info.minor}":
        sys.exit(78)
    sys.path[:0] = packages
    from documents.chat_materials import read_office_content
    from documents.office_files import OfficeFileError

    try:
        text = read_office_content(Path("/inputs") / ("source" + suffix))
    except OfficeFileError as exc:
        print(str(exc))
        sys.exit(65)
    Path("/workspace/document.txt").write_text(text, encoding="utf-8")
