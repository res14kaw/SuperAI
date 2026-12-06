"""Decode local uploads and split their text into overlapping search passages."""

import csv
from codecs import BOM_UTF16_BE, BOM_UTF16_LE, BOM_UTF32_BE, BOM_UTF32_LE
from io import BytesIO, StringIO
from pathlib import PureWindowsPath
from zipfile import ZipFile

MAX_UPLOAD_BYTES = 12 * 1024 * 1024
_MAX_TEXT_CHARS = 2_000_000
_CHUNK_SIZE = 1400
_CHUNK_OVERLAP = 180
_MAX_PDF_PAGES = 600
_MAX_PDF_PAGE_STREAM = 3_000_000
_MAX_DOCX_UNCOMPRESSED = 48 * 1024 * 1024
_MAX_SHEETS = 24
_MAX_COLUMNS = 128
_MAX_SHEET_ROWS = 5000
_MAX_WORKBOOK_ROWS = 20_000
_TEXT_SUFFIXES = frozenset(
    [".txt", ".md", ".mdx", ".markdown", ".rst", ".csv", ".tsv", ".json", ".jsonl", ".ndjson", ".xml", ".yml", ".yaml", ".toml", ".ini", ".cfg", ".conf", ".properties", ".log", ".py", ".pyw", ".pyi", ".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx", ".vue", ".svelte", ".html", ".htm", ".css", ".scss", ".less", ".svg", ".mermaid", ".mmd", ".sql", ".sh", ".bash", ".bat", ".cmd", ".ps1", ".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".cs", ".java", ".kt", ".kts", ".go", ".rs", ".rb", ".php", ".swift", ".lua", ".pl", ".r", ".dart", ".scala", ".ex", ".exs", ".clj", ".fs", ".fsx", ".vb", ".tex", ".gradle", ".mk", ".cmake", ".proto", ".ipynb"]
)
_TEXT_NAMES = frozenset({"dockerfile", "makefile", "gemfile", "rakefile", "license", "readme", "procfile", ".gitignore"})


def _decode_text(data):
    if data.startswith((BOM_UTF32_BE, BOM_UTF32_LE)):
        encoding = "utf-32"
    elif data.startswith((BOM_UTF16_BE, BOM_UTF16_LE)):
        encoding = "utf-16"
    else:
        encoding = "utf-8-sig"
    try:
        text = data.decode(encoding)
    except UnicodeDecodeError as exc:
        raise ValueError("Text files must use UTF-8 or include a Unicode byte-order mark.") from exc
    if "\0" in text:
        raise ValueError("The file contains binary data.")
    return text


def _bounded_join(parts):
    blocks = []
    length = 0
    for part in parts:
        if not part.strip():
            continue
        length += len(part) + 2
        if length > _MAX_TEXT_CHARS:
            raise ValueError("The document has more than 2 million characters. Split it into smaller files.")
        blocks.append(part)
    return "\n\n".join(blocks)


def _pdf_pages(reader):
    if reader.is_encrypted:
        raise ValueError("Upload a PDF without password protection.")
    if len(reader.pages) > _MAX_PDF_PAGES:
        raise ValueError(f"PDFs are limited to {_MAX_PDF_PAGES} pages per upload.")
    total_stream_size = 0
    for index, page in enumerate(reader.pages, start=1):
        contents = page.get_contents()
        if contents is None:
            continue
        page_stream_size = len(contents.get_data())
        total_stream_size += page_stream_size
        if page_stream_size > _MAX_PDF_PAGE_STREAM or total_stream_size > 24_000_000:
            raise ValueError("The PDF is too complex to extract locally. Split it into smaller files.")
        text = page.extract_text()
        if text.strip():
            yield f"[Page {index}]\n{text}"


def _read_pdf(data):
    if b"%PDF-" not in data[:1024]:
        raise ValueError("The file does not have a valid PDF header.")
    from pypdf import PdfReader, apply_configuration
    from pypdf.errors import LimitReachedError

    try:
        with apply_configuration(
            array_based_stream_maximum_output_length=_MAX_PDF_PAGE_STREAM,
            zlib_maximum_output_length=_MAX_PDF_PAGE_STREAM,
            lzw_maximum_output_length=_MAX_PDF_PAGE_STREAM,
            run_length_maximum_output_length=_MAX_PDF_PAGE_STREAM,
            brotli_maximum_output_length=_MAX_PDF_PAGE_STREAM,
            stream_decoding_work_maximum_length=8_000_000,
            stream_parsing_work_maximum_count=100_000,
            page_tree_maximum_entries=4_000,
            xform_maximum_invocations_per_extraction=250,
            jbig2dec_binary=None,
        ), PdfReader(BytesIO(data), root_object_recovery_limit=2_000,
                       xref_stream_maximum_entries=100_000) as reader:
            return _bounded_join(_pdf_pages(reader))
    except LimitReachedError as exc:
        raise ValueError("The PDF exceeded the local parser's resource limits.") from exc
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("The PDF could not be read.") from exc


def _docx_blocks(document):
    from docx.text.paragraph import Paragraph

    for block in document.iter_inner_content():
        if isinstance(block, Paragraph):
            yield block.text
        else:
            for row in block.rows:
                yield " | ".join(cell.text for cell in row.cells)


def _read_docx(data):
    from docx import Document

    try:
        with ZipFile(BytesIO(data)) as archive:
            members = archive.infolist()
            if len(members) > 1500 or sum(info.file_size for info in members) > _MAX_DOCX_UNCOMPRESSED:
                raise ValueError("The Word document exceeds the unpacked size limit.")
        return _bounded_join(_docx_blocks(Document(BytesIO(data))))
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("The Word document could not be read.") from exc


def _xlsx_blocks(workbook):
    if len(workbook.worksheets) > _MAX_SHEETS:
        raise ValueError(f"Workbooks are limited to {_MAX_SHEETS} sheets.")
    total_rows = 0
    for sheet in workbook.worksheets:
        if (sheet.max_column or 0) > _MAX_COLUMNS or (sheet.max_row or 0) > _MAX_SHEET_ROWS:
            raise ValueError(f"Each worksheet is limited to {_MAX_SHEET_ROWS} rows and {_MAX_COLUMNS} columns.")
        yield f"[Sheet: {sheet.title}]"
        for index, row in enumerate(sheet.iter_rows(max_row=_MAX_SHEET_ROWS + 1, max_col=_MAX_COLUMNS + 1,
                                                    values_only=True), 1):
            cells = ["" if value is None else str(value) for value in row]
            while cells and not cells[-1]:
                cells.pop()
            if not cells:
                continue
            total_rows += 1
            if index > _MAX_SHEET_ROWS or len(cells) > _MAX_COLUMNS or total_rows > _MAX_WORKBOOK_ROWS:
                raise ValueError("The workbook exceeds the local row or column limit.")
            yield f"Row {index}: " + " | ".join(cells)


def _read_xlsx(data):
    from openpyxl import load_workbook

    try:
        with ZipFile(BytesIO(data)) as archive:
            members = archive.infolist()
            if len(members) > 1500 or sum(info.file_size for info in members) > _MAX_DOCX_UNCOMPRESSED:
                raise ValueError("The workbook exceeds the unpacked size limit.")
        workbook = load_workbook(BytesIO(data), read_only=True, data_only=True, keep_links=False)
        try:
            return _bounded_join(_xlsx_blocks(workbook))
        finally:
            workbook.close()
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("The Excel workbook could not be read.") from exc


def _csv_blocks(text, separator):
    for index, row in enumerate(csv.reader(StringIO(text), delimiter=separator), 1):
        if len(row) > _MAX_COLUMNS or index > _MAX_WORKBOOK_ROWS:
            raise ValueError("The table exceeds the local row or column limit.")
        if any(row):
            yield " | ".join(row)


def _read_csv(data, separator):
    text = _decode_text(data)
    if len(text) > _MAX_TEXT_CHARS:
        raise ValueError("The table exceeds the local text limit. Split it into smaller files.")
    try:
        return _bounded_join(_csv_blocks(text, separator))
    except csv.Error:
        # Preserve earlier plain-text ingestion for irregular delimited files.
        return text


def _chunk_text(text):
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if len(text) > _MAX_TEXT_CHARS:
        raise ValueError("The document has more than 2 million characters. Split it into smaller files.")
    chunks = []
    start = 0
    while start < len(text):
        end = min(start + _CHUNK_SIZE, len(text))
        if end < len(text):
            boundary = start + _CHUNK_SIZE * 3 // 4
            for separator in ("\n\n", "\n", " "):
                split = text.rfind(separator, boundary, end)
                if split != -1:
                    end = split + len(separator)
                    break
        passage = text[start:end].strip("\n")
        if passage.strip():
            chunks.append(passage)
        if end == len(text):
            break
        start = end - _CHUNK_OVERLAP
    return chunks


def parse_document(name, data):
    if len(data) > MAX_UPLOAD_BYTES:
        raise ValueError("Documents must be 12 MB or smaller.")
    path = PureWindowsPath(name)
    suffix = path.suffix.casefold()
    if suffix == ".pdf":
        text = _read_pdf(data)
    elif suffix == ".docx":
        text = _read_docx(data)
    elif suffix == ".xlsx":
        text = _read_xlsx(data)
    elif suffix in {".csv", ".tsv"}:
        text = _read_csv(data, "\t" if suffix == ".tsv" else ",")
    elif suffix in _TEXT_SUFFIXES or path.name.casefold() in _TEXT_NAMES:
        text = _decode_text(data)
    else:
        raise ValueError("Upload a PDF, DOCX, XLSX, plain text, structured text, or source code file.")
    chunks = _chunk_text(text)
    if not chunks:
        raise ValueError("No text was found. Scanned PDF pages need OCR before upload.")
    return chunks
