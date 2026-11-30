"""Capture a task-owned document corpus and search its isolated text extractions."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
import sysconfig
from bisect import bisect_right
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

from filelock import FileLock, Timeout

from deepheart.runtime.sandbox import LinuxSandbox, PopplerMounts, ToolBlockedError, ToolExecutionError
from deepheart.runtime.storage.store import ArtifactStore, ArtifactWriter

from .office_files import MAX_MATERIAL_CHARS, OOXML_SUFFIXES, OUTPUT_SUFFIXES

_MANIFEST = "document-manifest.json"
_PREPARED = "document-searchable.json"
_TEXT = "document.txt"
_PDF = "document.pdf"
_EXTENSIONS = {".txt", ".md", ".rst", ".csv", ".tsv", ".log", ".jsonl"} | OUTPUT_SUFFIXES
_MAX_FILES = 64
_MAX_FILE_BYTES = 64 * 1024**2
_MAX_TOTAL_BYTES = 128 * 1024**2
_MAX_PAGES = 10_000
_MAX_HITS = 20


class DocumentError(ValueError):
    """The authorized document input cannot be searched as supplied."""


@dataclass(frozen=True)
class _Document:
    file: str
    artifact_id: str
    sha256: str
    page_starts: tuple[int, ...] = ()


def _read_file(directory: int, name: str, limit: int) -> bytes:
    try:
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(descriptor, "rb") as file:
            before = os.fstat(file.fileno())
            if not stat.S_ISREG(before.st_mode):
                raise DocumentError("the selection contains a non-regular document")
            data = file.read(limit + 1)
            after = os.fstat(file.fileno())
            if (before.st_mtime_ns, before.st_ctime_ns, before.st_size) != (after.st_mtime_ns, after.st_ctime_ns, after.st_size):
                raise DocumentError(f"Document {name!r} changed while the snapshot was being captured")
    except OSError as exc:
        raise DocumentError(f"Could not snapshot ordinary document {name!r}") from exc
    if len(data) > limit:
        raise DocumentError(f"Document {name!r} exceeds the file or corpus size limit")
    return data


def _selected_files(source: Path) -> Iterator[tuple[str, bytes]]:
    if source.is_file():
        if source.suffix.lower() not in _EXTENSIONS:
            raise DocumentError("unsupported document format")
        descriptor = os.open(source.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            yield source.name, _read_file(descriptor, source.name, _MAX_FILE_BYTES)
        finally:
            os.close(descriptor)
        return
    if not source.is_dir():
        raise DocumentError("select a regular document or an existing directory")
    size = count = visited = 0
    for directory, children, filenames, descriptor in os.fwalk(source, follow_symlinks=False):
        relative = Path(directory).relative_to(source)
        visited += len(children) + len(filenames)
        if visited > 8192 or len(relative.parts) > 48:
            raise DocumentError("document selection is too broad; select a smaller directory")
        children[:] = sorted(name for name in children if not name.startswith("."))
        for name in sorted(filenames):
            if name.startswith(".") or Path(name).suffix.lower() not in _EXTENSIONS:
                continue
            count += 1
            if count > _MAX_FILES:
                raise DocumentError(f"A document corpus supports up to {_MAX_FILES} files")
            data = _read_file(descriptor, name, min(_MAX_TOTAL_BYTES - size, _MAX_FILE_BYTES))
            size += len(data)
            yield (relative / name).as_posix(), data


def _poppler() -> PopplerMounts:
    libraries = os.getenv("DEEPHEART_POPPLER_LIBDIR")
    return PopplerMounts(Path(os.getenv("DEEPHEART_PDFTOTEXT_BIN", "/usr/bin/pdftotext")), Path(libraries) if libraries else None)


def _extracted_bytes(output: Path, filename: str, limit: int) -> bytes:
    if set(os.listdir(output)) != {_TEXT}:
        raise DocumentError(f"Extraction produced unexpected output for {filename!r}")
    if hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_DIRECTORY") and hasattr(os, "O_NONBLOCK"):
        dir_fd = os.open(output, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            return _read_file(dir_fd, _TEXT, limit)
        finally:
            os.close(dir_fd)
    text = output / _TEXT
    if text.is_symlink() or not text.is_file():
        raise DocumentError(f"Extraction produced unexpected output for {filename!r}")
    with text.open("rb") as file:
        raw = file.read(limit + 1)
    if len(raw) > limit:
        raise DocumentError(f"Document {filename!r} exceeds the file size limit")
    return raw


def _extract_office(sandbox: LinuxSandbox, data: bytes, filename: str) -> bytes:
    suffix = PurePosixPath(filename).suffix.lower()
    if suffix not in OOXML_SUFFIXES:
        raise DocumentError("unsupported Office document format")
    paths = sysconfig.get_paths()
    packages = tuple(dict.fromkeys([Path(__file__).resolve().parents[1],
                                    *(Path(paths[key]).resolve() for key in ("purelib", "platlib"))]))
    limit = MAX_MATERIAL_CHARS * 4
    with TemporaryDirectory(prefix="deepheart-office-read-") as scratch:
        incoming, output = Path(scratch) / "input", Path(scratch) / "output"
        incoming.mkdir()
        output.mkdir()
        (incoming / ("source" + suffix)).write_bytes(data)
        command = ["/usr/bin/prlimit", f"--fsize={limit}:{limit}", "--", "/usr/bin/python3", "-I", "-S", "-B", "-c",
                   Path(__file__).with_name("_office_reader.py").read_text(encoding="utf-8"),
                   f"{sys.version_info.major}.{sys.version_info.minor}", suffix,
                   *(f"/opt/deepheart/deps/{i}" for i in range(len(packages)))]
        try:
            result = sandbox.run(command, output, inputs=incoming, writable=True, python_packages=packages, timeout=45)
        except ToolExecutionError as exc:
            raise DocumentError(f"Office extraction did not complete for {filename!r}: {exc}") from exc
        if result.returncode == 78:
            raise ToolBlockedError("Office extraction requires DeepHeart and /usr/bin/python3 to use the same Python version")
        if result.returncode == 65:
            lines = result.output.strip().splitlines()
            reason = lines[-1][:200] if lines else "Office 文件损坏"
            raise DocumentError(f"{filename!r}：{reason}")
        if result.returncode:
            raise DocumentError(f"Could not read {filename!r}; check the Office format, encryption and size limits")
        return _extracted_bytes(output, filename, limit)


def _extract_pdf(sandbox: LinuxSandbox, data: bytes, filename: str) -> tuple[bytes, tuple[int, ...]]:
    with TemporaryDirectory(prefix="deepheart-pdf-") as scratch:
        directory = Path(scratch)
        incoming, output = directory / "input", directory / "output"
        incoming.mkdir()
        output.mkdir()
        (incoming / "source.pdf").write_bytes(data)
        try:
            result = sandbox.run([
                "/usr/bin/prlimit", f"--fsize={_MAX_FILE_BYTES}:{_MAX_FILE_BYTES}", "--", "/opt/deepheart/pdftotext",
                "-layout", "-enc", "UTF-8", "-eol", "unix", "-l", str(_MAX_PAGES + 1), "/inputs/source.pdf", "/workspace/document.txt",
            ], output, inputs=incoming, writable=True, poppler=_poppler(), timeout=45)
        except ToolExecutionError as exc:
            raise DocumentError(f"PDF extraction did not complete for {filename!r}: {exc}") from exc
        if result.returncode == 127:
            raise ToolBlockedError("Poppler runtime libraries are unavailable in the PDF sandbox")
        if result.returncode != 0:
            raise DocumentError(f"Poppler could not extract {filename!r}; check the PDF and poppler-utils installation")
        raw = _extracted_bytes(output, filename, _MAX_FILE_BYTES)
    pages = raw.split(b"\f")
    if pages[-1] == b"":
        pages.pop()
    if len(pages) > _MAX_PAGES:
        raise DocumentError(f"{filename!r} exceeds {_MAX_PAGES} PDF pages")
    if not raw.strip():
        return b"", ()
    starts, prepared, line = [], [], 1
    for page in pages:
        starts.append(line)
        if not page.endswith(b"\n"):
            page += b"\n"
        prepared.append(page)
        line += page.count(b"\n")
    return b"".join(prepared), tuple(starts)


def _sandbox() -> LinuxSandbox:
    return LinuxSandbox(bwrap=Path(os.getenv("DEEPHEART_BWRAP_BIN", "/usr/bin/bwrap")))


def capture_documents(artifacts: ArtifactWriter, task_id: str, source: Path, *, state_dir: Path) -> str:
    """Capture only the operator-selected local corpus and return its task-owned manifest ID."""
    if source.is_symlink():
        raise DocumentError("the authorized document selection cannot be a symlink")
    source = source.resolve()
    state_dir = state_dir.resolve()
    if source.is_relative_to(state_dir) or state_dir.is_relative_to(source):
        raise DocumentError("authorized documents and DeepHeart state must be separate")
    if not hasattr(os, "fwalk"):
        raise DocumentError("local document snapshot intake requires Linux file identity checks")
    documents = []
    for filename, source_data in _selected_files(source):
        digest = hashlib.sha256(source_data).hexdigest()
        asset_id = hashlib.sha256(filename.encode("utf-8") + b"\0" + digest.encode("ascii")).hexdigest()
        suffix = PurePosixPath(filename).suffix.lower()
        name = "document" + suffix if suffix in OUTPUT_SUFFIXES else _TEXT
        artifact = artifacts.put(task_id, name, source_data, artifact_id=asset_id)
        documents.append(_Document(filename, artifact, digest))
    if not documents:
        raise DocumentError("No supported documents in the authorized selection")
    return artifacts.put(task_id, _MANIFEST, json.dumps({"files": [asdict(doc) for doc in documents]}, ensure_ascii=False))


class DocumentSearch:
    """A read-only capability bound to one task and one immutable corpus."""

    def __init__(self, store: ArtifactStore, task_id: str, manifest_id: str, *, state_dir: Path) -> None:
        artifact = store.read(task_id, manifest_id)
        if artifact.filename != _MANIFEST:
            raise DocumentError("the document capability is not an authorized manifest")
        manifest = json.loads(artifact.content)
        self._sources = [_Document(**entry) for entry in manifest["files"]]
        self._store = store
        self._task_id = task_id
        self._manifest_id = manifest_id
        self._prepared_id = hashlib.sha256(f"fastbot:document-searchable:v1\0{manifest_id}".encode()).hexdigest()
        self._state_dir = state_dir
        self._sandbox = _sandbox()

    @property
    def artifact_ids(self) -> tuple[str, ...]:
        ids = [self._manifest_id, *(source.artifact_id for source in self._sources)]
        prepared = self._load_prepared()
        if prepared is not None:
            ids.extend((self._prepared_id, *(entry["artifact_id"] for entry in prepared["files"])))
        return tuple(dict.fromkeys(ids))

    def describe_corpus(self) -> list[dict[str, str]]:
        """Return authorized source filenames and artifact IDs in read-only order."""
        return [{"file": source.file, "artifact_id": source.artifact_id} for source in self._sources]

    def _load_prepared(self) -> dict | None:
        try:
            receipt = self._store.read(self._task_id, self._prepared_id)
        except KeyError:
            return None
        if receipt.filename != _PREPARED:
            raise DocumentError("invalid saved document extraction receipt")
        return json.loads(receipt.content)

    def prepare(self) -> dict:
        """Normalize the captured bytes once under a task-scoped receipt and lock."""
        self._sandbox.preflight()
        self._sandbox._executable(Path("/usr/bin/rg"))
        cached = self._load_prepared()
        if cached is not None:
            return cached
        directory = self._state_dir / "locks"
        directory.mkdir(mode=0o700, exist_ok=True)
        lock = hashlib.sha256(f"document-lock\0{self._task_id}\0{self._manifest_id}".encode()).hexdigest()
        try:
            with FileLock(directory / f"{lock}.lock", timeout=60):
                cached = self._load_prepared()
                if cached is not None:
                    return cached
                return self._normalize()
        except Timeout as exc:
            raise ToolBlockedError("The document snapshot is being prepared by another process") from exc

    def _normalize(self) -> dict:
        files, unavailable, total = [], [], 0
        for source in self._sources:
            artifact = self._store.read(self._task_id, source.artifact_id)
            if artifact.filename == _PDF:
                data, pages = _extract_pdf(self._sandbox, artifact.content, source.file)
                if not data:
                    unavailable.append({"file": source.file, "reason": "PDF has no extractable text"})
                    continue
            elif PurePosixPath(artifact.filename).suffix in OOXML_SUFFIXES:
                data = _extract_office(self._sandbox, artifact.content, source.file)
                pages = ()
                if not data.strip():
                    unavailable.append({"file": source.file, "reason": "Office file has no extractable text"})
                    continue
            else:
                try:
                    text = artifact.content.decode("utf-8-sig")
                except UnicodeDecodeError:
                    raise DocumentError(f"Document {source.file!r} must be UTF-8") from None
                if "\0" in text:
                    raise DocumentError(f"Document {source.file!r} contains binary data")
                data, pages = text.replace("\r\n", "\n").replace("\r", "\n").encode("utf-8"), ()
            total += len(data)
            if total > _MAX_TOTAL_BYTES:
                raise DocumentError("Extracted text exceeds the corpus size limit")
            if artifact.filename == _TEXT and artifact.content == data:
                identifier = source.artifact_id
            else:
                normalized = hashlib.sha256(source.artifact_id.encode("ascii") + b"\0" + data).hexdigest()
                identifier = self._store.put(self._task_id, _TEXT, data, artifact_id=normalized)
            files.append(asdict(_Document(source.file, identifier, source.sha256, pages)))
        if not files:
            raise DocumentError("No extractable text in the authorized selection")
        receipt = {"files": files, "unsearchable": unavailable}
        self._store.put(self._task_id, _PREPARED, json.dumps(receipt, ensure_ascii=False), artifact_id=self._prepared_id)
        return receipt

    def search(self, query: str, *, limit: int = 10, file: str | None = None) -> dict:
        if not query.strip() or len(query) > 256 or any(ord(char) < 32 for char in query) or not 1 <= limit <= _MAX_HITS:
            raise DocumentError("Search requires a single-line literal of 1–256 characters and a limit of 1–20")
        prepared = self.prepare()
        files = {_file["artifact_id"]: _Document(**_file) for _file in prepared["files"]}
        selection = [key for key, document in files.items() if file is None or file == document.file]
        if not selection:
            raise DocumentError("File is outside this task's authorized searchable corpus")
        search_paths = [f"/inputs/{key}/{_TEXT}" for key in selection]
        with TemporaryDirectory(prefix="deepheart-document-search-") as scratch:
            root = Path(scratch)
            incoming = self._store.materialize(self._task_id, selection, root / "inputs", max_bytes=_MAX_TOTAL_BYTES)
            workspace = root / "work"
            workspace.mkdir()
            try:
                process = self._sandbox.run([
                    "/usr/bin/rg", "--fixed-strings", "--ignore-case", "--no-config", "--color=never", "--no-heading",
                    "--with-filename", "--line-number", "--null", "--max-columns=512", "--max-columns-preview",
                    "--sort=path", "--max-count", str(limit + 1), "--", query, *search_paths,
                ], workspace, inputs=incoming, timeout=30)
            except (ToolBlockedError, ToolExecutionError) as exc:
                raise DocumentError(str(exc)) from exc
        if process.returncode not in {0, 1}:
            raise DocumentError("ripgrep did not complete the authorized document search")
        rows = process.output.split("\n")
        hits = [self._position(row, files) for row in rows if "\0" in row]
        hits.sort(key=lambda hit: (hit["file"], hit.get("page", 0), hit["line"]))
        return {"hits": hits[:limit], "truncated": len(hits) > limit, "unsearchable": prepared["unsearchable"]}

    @staticmethod
    def _position(row: str, files: dict[str, _Document]) -> dict:
        path, _, result = row.partition("\0")
        line, _, text = result.partition(":")
        document = files[PurePosixPath(path).parent.name]
        number = int(line)
        source = {"file": document.file, "line": number, "source_sha256": document.sha256, "text": text.strip()}
        if document.page_starts:
            page = bisect_right(document.page_starts, number)
            source.update(page=page, line=number - document.page_starts[page - 1] + 1)
        return source
