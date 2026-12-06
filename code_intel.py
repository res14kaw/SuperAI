"""Bounded, local symbol indexing for the SuperAI workspace."""

from __future__ import annotations

import ast
import os
import re
import stat
from collections import OrderedDict, deque
from dataclasses import asdict, dataclass
from functools import lru_cache
from importlib import import_module
from pathlib import Path, PureWindowsPath
from threading import RLock
from time import monotonic
from typing import Any

from tools import Workspace, WorkspaceError, _file_identity, _validate_node

_LANGUAGES = {
    ".py": "python", ".pyi": "python", ".js": "javascript", ".cjs": "javascript", ".mjs": "javascript",
    ".jsx": "javascript", ".ts": "typescript", ".mts": "typescript", ".cts": "typescript", ".tsx": "tsx",
    ".vue": "javascript", ".svelte": "javascript", ".go": "go", ".rs": "rust", ".java": "java",
    ".kt": "kotlin", ".kts": "kotlin", ".cs": "csharp", ".c": "c", ".h": "c", ".cc": "cpp", ".cpp": "cpp",
    ".cxx": "cpp", ".hh": "cpp", ".hpp": "cpp", ".rb": "ruby", ".php": "php", ".swift": "swift",
}
_IGNORE = frozenset({"node_modules", "vendor", "dist", "build", "target", "bin", "obj", "__pycache__", "coverage", "captures"})
_MAX_ENTRIES = 3600
_MAX_FILES = 240
_MAX_FILE_BYTES = 256 * 1024
_MAX_BYTES = 10 * 1024 * 1024
_MAX_FILE_SYMBOLS = 180
_CACHE_FILES = 320
_CACHE_AGE = 20
_METHODS = frozenset({"get", "post", "put", "patch", "delete", "head", "options", "websocket"})
_IDENT = r"[A-Za-z_$][\w$]*"
_CONTROL = frozenset({"if", "for", "while", "switch", "catch", "return", "new", "match", "else", "do"})

_DECLARATIONS = re.compile(rf"\b(?:class|interface|struct|enum|trait|record|protocol|object|type)\s+({_IDENT})")
_NATIVE_FUNCTION = re.compile(rf"\b(?:function\*?|func|fn|fun|def)\s+(?:\([^)]{{1,100}}\)\s+)?({_IDENT}[!?]?)\s*(?:[<(]|$)")
_ARROW = re.compile(rf"\b(?:const|let|var|export)\s+({_IDENT})\s*(?::[^=]{{1,110}})?=\s*(?:async\s+)?(?:[\w$]+|\([^)]{{0,240}}\))\s*=>")
_METHOD = re.compile(rf"^\s*(?:[\w$:<>,.?*\[\]&~]+\s+){{0,10}}({_IDENT})\s*\([^;=]{{0,220}}\)\s*(?:\{{|=>|throws\s)")
_LITERAL = re.compile(r"\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`")
_PY_IMPORT = re.compile(rf"^\s*(?:from\s+([\w.]+)\s+import\s+({_IDENT})|import\s+([\w.]+))")
_IMPORT = re.compile(r"\b(?:import|export)\s+(?:[^;]{0,220}?\s+from\s+)?['\"]([^'\"\r\n]{1,220})['\"]|"
                     r"\b(?:require(?:_relative)?|import)\s*\(\s*['\"]([^'\"\r\n]{1,220})['\"]|"
                     r"^\s*(?:#\s*include\s*[<\"]([^>\"\r\n]{1,220})|(?:import|use|using|require(?:_relative)?)\s+([\w.:\\]+))")
_ROUTE = re.compile(r"(?:\.(?P<method>get|post|put|patch|delete|head|options|websocket|route)"
                    r"|\.(?:map|handle)(?P<mapped>get|post|put|patch|delete|head|options)"
                    r"|@(?P<annotation>get|post|put|patch|delete|request)mapping"
                    r"|\[(?:http)(?P<attribute>get|post|put|patch|delete)"
                    r"|^\s*(?P<bare>get|post|put|patch|delete))\s*\(?\s*['\"](?P<path>/[^'\"\r\n]{0,190})['\"]", re.IGNORECASE)
_TREE_CLASSES = frozenset({"class_declaration", "class_definition", "class_specifier", "struct_item", "struct_specifier",
                           "interface_declaration", "enum_declaration", "enum_item", "type_alias_declaration",
                           "type_spec", "trait_item", "record_declaration", "protocol_declaration"})
_TREE_FUNCTIONS = frozenset({"function_declaration", "function_definition", "function_item", "method_declaration",
                             "method_definition", "singleton_method", "method", "constructor_declaration",
                             "local_function_statement"})


class CodeIntelError(ValueError):
    """A code index request could not be completed inside the workspace."""


@dataclass(frozen=True, slots=True)
class Symbol:
    name: str
    kind: str
    line: int
    end_line: int
    detail: str = ""


@dataclass(frozen=True, slots=True)
class _IndexedFile:
    path: str
    language: str
    parser: str
    symbols: tuple[Symbol, ...]


@dataclass(frozen=True, slots=True)
class _Cached:
    stamp: tuple[int, ...]
    checked: float
    indexed: _IndexedFile


class _PythonSymbols(ast.NodeVisitor):
    def __init__(self):
        self.parents: list[str] = []
        self.symbols: list[Symbol] = []

    def visit(self, node):
        if len(self.symbols) < _MAX_FILE_SYMBOLS:
            return super().visit(node)
        return None

    def _add(self, node: Any, name: str, kind: str, detail: str = "") -> None:
        if len(self.symbols) < _MAX_FILE_SYMBOLS and name:
            line = node.lineno
            self.symbols.append(Symbol(name[:220], kind, line, node.end_lineno or line, detail[:260]))

    def _scope(self, node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.parents.append(node.name)
        self.generic_visit(node)
        self.parents.pop()

    def visit_ClassDef(self, node: ast.ClassDef):
        self._add(node, ".".join([*self.parents, node.name]), "class")
        self._scope(node)

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef):
        name = ".".join([*self.parents, node.name])
        arguments = [item.arg for item in (*node.args.posonlyargs, *node.args.args)]
        if node.args.vararg is not None:
            arguments.append("*" + node.args.vararg.arg)
        elif node.args.kwonlyargs:
            arguments.append("*")
        arguments.extend(item.arg for item in node.args.kwonlyargs)
        if node.args.kwarg is not None:
            arguments.append("**" + node.args.kwarg.arg)
        prefix = "async " if isinstance(node, ast.AsyncFunctionDef) else ""
        self._add(node, name, "function", f"{prefix}{node.name}({', '.join(arguments)})")
        for decorator in node.decorator_list:
            if isinstance(decorator, ast.Call):
                self._route(decorator, name)
        self._scope(node)

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Import(self, node: ast.Import):
        for alias in node.names:
            self._add(node, alias.name, "import", alias.asname or "")

    def visit_ImportFrom(self, node: ast.ImportFrom):
        module = "." * node.level + (node.module or "")
        prefix = module + "." if node.module else module
        for alias in node.names:
            self._add(node, prefix + alias.name, "import", alias.asname or "")

    def _route(self, node: ast.Call, handler: str) -> None:
        if not isinstance(node.func, ast.Attribute):
            return
        method = node.func.attr.casefold()
        if method not in _METHODS | {"route", "api_route", "add_api_route", "add_route"}:
            return
        path = node.args[0] if node.args else next((item.value for item in node.keywords if item.arg == "path"), None)
        if not isinstance(path, ast.Constant) or not isinstance(path.value, str) or not path.value.startswith("/"):
            return
        methods = [method.upper()] if method in _METHODS else []
        for item in node.keywords:
            if item.arg == "methods" and isinstance(item.value, (ast.List, ast.Tuple, ast.Set)):
                methods.extend(part.value.upper() for part in item.value.elts if isinstance(part, ast.Constant)
                               and isinstance(part.value, str) and part.value.casefold() in _METHODS)
        self._add(node, f"{'|'.join(dict.fromkeys(methods)) or 'ROUTE'} {path.value}", "route", handler)

    def visit_Call(self, node: ast.Call):
        if isinstance(node.func, ast.Attribute) and node.func.attr in {"add_route", "add_api_route"}:
            self._route(node, "")
        self.generic_visit(node)


@lru_cache(maxsize=1)
def _optional_pack():
    try:
        return import_module("tree_sitter_language_pack")
    except (ImportError, OSError):
        return None


def _tree_symbols(raw: bytes, language: str) -> list[Symbol]:
    try:
        pack = _optional_pack()
        available = getattr(pack, "has_parser", None)
        if pack is None or not callable(available) or not available(language):
            return []
        root = pack.get_parser(language).parse(raw).root_node
        pending = [root]
        symbols = []
        for _ in range(12_000):
            if not pending or len(symbols) >= _MAX_FILE_SYMBOLS:
                break
            node = pending.pop()
            pending.extend(reversed(node.named_children))
            if node.type not in _TREE_CLASSES and node.type not in _TREE_FUNCTIONS:
                continue
            name = node.child_by_field_name("name")
            if name is not None:
                value = raw[name.start_byte:name.end_byte].decode("utf-8", "replace")[:220]
                symbols.append(Symbol(value, "class" if node.type in _TREE_CLASSES else "function",
                                      int(node.start_point[0]) + 1, int(node.end_point[0]) + 1))
        return symbols
    except (AttributeError, ImportError, OSError, RuntimeError, TypeError, ValueError, IndexError):
        return []


def _regex_symbols(source: str, language: str) -> list[Symbol]:
    result = []
    in_go_import = False
    in_comment = False
    for line_no, raw_line in enumerate(source.splitlines(), 1):
        line = raw_line[:650].strip()
        if in_comment:
            if "*/" in line:
                in_comment = False
            continue
        if line.startswith("/*"):
            in_comment = "*/" not in line[2:]
            continue
        if not line or line.startswith(("//", "*", "<!--")) or (line.startswith("#") and not line.startswith("#include")):
            continue
        import_match = (_PY_IMPORT if language == "python" else _IMPORT).search(line)
        if import_match:
            groups = [item for item in import_match.groups() if item]
            result.append(Symbol(".".join(groups) if language == "python" else groups[0], "import", line_no, line_no))
        elif language == "go":
            if line == "import (":
                in_go_import = True
            elif line == ")":
                in_go_import = False
            elif in_go_import and (module := re.fullmatch(r'(?:\w+\s+)?"([^"\r\n]+)"', line)):
                result.append(Symbol(module[1], "import", line_no, line_no))
        code = _LITERAL.sub(" ", line).partition("//")[0]
        if declaration := _DECLARATIONS.search(code):
            result.append(Symbol(declaration[1], "class", line_no, line_no))
        function = _NATIVE_FUNCTION.search(code) or _ARROW.search(code) or _METHOD.match(code)
        if function and function[1] not in _CONTROL:
            result.append(Symbol(function[1], "function", line_no, line_no))
        if route := _ROUTE.search(line):
            method = next((value for key, value in route.groupdict().items() if key != "path" and value), "route")
            result.append(Symbol(f"{method.upper()} {route['path']}", "route", line_no, line_no))
        if len(result) >= _MAX_FILE_SYMBOLS:
            break
    return result[:_MAX_FILE_SYMBOLS]


def _parse(path: str, language: str, raw: bytes) -> _IndexedFile:
    text = raw.decode("utf-8-sig")
    if language == "python":
        try:
            visitor = _PythonSymbols()
            visitor.visit(ast.parse(text))
            return _IndexedFile(path, language, "ast", tuple(visitor.symbols))
        except (SyntaxError, RecursionError, ValueError):
            pass
    syntax = _tree_symbols(text.encode("utf-8"), language) if language != "python" else []
    locations = {(item.kind, item.line) for item in syntax}
    symbols = syntax + [item for item in _regex_symbols(text, language) if (item.kind, item.line) not in locations]
    symbols.sort(key=lambda item: item.line)
    return _IndexedFile(path, language, "tree-sitter" if syntax else "regex", tuple(symbols[:_MAX_FILE_SYMBOLS]))


class CodeIndex:
    """Cache parsed symbols without keeping raw source or sharing it outside the workspace."""

    def __init__(self, workspace: Workspace):
        self.workspace = workspace
        self._lock = RLock()
        self._cache: OrderedDict[str, _Cached] = OrderedDict()

    def _path(self, value: str) -> Path:
        if (not isinstance(value, str) or not value or len(value) > 240 or PureWindowsPath(value).anchor
                or value.startswith(("/", "\\")) or ".." in value.replace("\\", "/").split("/")):
            raise CodeIntelError("Choose a file or folder relative to the workspace.")
        try:
            if value == ".":
                _validate_node(self.workspace.root)
                return self.workspace.root
            return self.workspace._path(value.replace("\\", "/"))
        except (OSError, WorkspaceError) as exc:
            raise CodeIntelError(str(exc)) from None

    def checkpoint_scope(self, active_file: str | None, project_id: int | None) -> tuple[Path, Path | None]:
        """Resolve the current Workbench file to a bounded project directory."""
        workspace_root = self.workspace.root
        default = self._path(f"projects/project-{project_id}") if project_id else workspace_root
        if not active_file:
            return default, None
        target = self._path(active_file)
        relative = target.relative_to(workspace_root)
        top = next(iter(relative.parts), "").casefold()
        if (not top or top in {"media", "captures"}
                or any(part.startswith(".") for part in relative.parts) or not target.is_file()):
            raise CodeIntelError("Select a saved source file inside the workspace project.")
        for parent in target.parents:
            if parent == workspace_root:
                break
            if any((parent / marker).exists() for marker in ("PROJECT_STATE.md", ".git", "pyproject.toml", "package.json")):
                return parent, relative
        if len(relative.parts) <= 2 and top in {"artifacts", "projects"}:
            return default, relative
        if len(relative.parts) == 1:
            return workspace_root, relative
        depth = 2 if top in {"artifacts", "projects"} else 1
        return workspace_root.joinpath(*relative.parts[:depth]), relative

    def invalidate(self, path=None):
        resolved = self._path(path) if path is not None else None
        with self._lock:
            if resolved is None or resolved == self.workspace.root:
                self._cache.clear()
            else:
                key = self._key(resolved)
                for cached in list(self._cache):
                    if cached == key or cached.startswith(key + "/"):
                        del self._cache[cached]

    def _key(self, path: Path):
        return os.path.normcase(path.relative_to(self.workspace.root).as_posix()).replace("\\", "/")

    def _index(self, path: Path, language: str, remaining: int):
        relative = path.relative_to(self.workspace.root).as_posix()
        key = self._key(path)
        try:
            with self.workspace._lock, self.workspace._open_file(relative) as (info, stream):
                if info.st_size > min(_MAX_FILE_BYTES, remaining):
                    return None, 0, True
                stamp = _file_identity(info)
                with self._lock:
                    cached = self._cache.get(key)
                    if cached is not None and cached.stamp == stamp and monotonic() - cached.checked <= _CACHE_AGE:
                        self._cache.move_to_end(key)
                        return cached.indexed, info.st_size, False
                raw = stream.read(min(_MAX_FILE_BYTES, remaining) + 1)
                current = os.fstat(stream.fileno())
                end_stamp = _file_identity(current)
                if len(raw) != info.st_size or stamp != end_stamp or b"\0" in raw:
                    return None, len(raw), False
            indexed = _parse(relative, language, raw)
        except (OSError, UnicodeError, WorkspaceError):
            return None, 0, False
        with self._lock:
            self._cache[key] = _Cached(stamp, monotonic(), indexed)
            self._cache.move_to_end(key)
            if len(self._cache) > _CACHE_FILES:
                self._cache.popitem(last=False)
        return indexed, len(raw), False

    def _scan(self, path: str, file_limit: int):
        selected = self._path(path)
        try:
            metadata = _validate_node(selected)
        except (OSError, WorkspaceError) as exc:
            raise CodeIntelError(str(exc)) from None
        if metadata is None:
            raise CodeIntelError("The workspace path does not exist.")
        pending = deque([selected])
        files = []
        visited = 0
        size = 0
        limited = False
        while pending and size < _MAX_BYTES and len(files) < file_limit:
            target = pending.popleft()
            try:
                target = self._path(target.relative_to(self.workspace.root).as_posix())
                info = _validate_node(target)
                if info is None:
                    continue
                if stat.S_ISDIR(info.st_mode):
                    if visited >= _MAX_ENTRIES:
                        limited = True
                        continue
                    with os.scandir(target) as children:
                        additions = []
                        for child in children:
                            visited += 1
                            if visited >= _MAX_ENTRIES:
                                limited = True
                                break
                            if child.name.startswith(".") or child.name.casefold() in _IGNORE:
                                continue
                            if child.is_dir(follow_symlinks=False) or Path(child.name).suffix.casefold() in _LANGUAGES:
                                additions.append(target / child.name)
                    pending.extend(sorted(additions, key=lambda item: item.name.casefold()))
                elif stat.S_ISREG(info.st_mode) and (language := _LANGUAGES.get(target.suffix.casefold())):
                    indexed, read, truncated = self._index(target, language, _MAX_BYTES - size)
                    limited |= truncated
                    size += read
                    if indexed is not None:
                        files.append(indexed)
            except (OSError, CodeIntelError, WorkspaceError):
                continue
        return files, limited or bool(pending)

    def get_repo_map(self, path=".", *, max_files=40, max_symbols=120) -> dict[str, Any]:
        if type(max_files) is not int or type(max_symbols) is not int or not 1 <= max_files <= 80 or not 1 <= max_symbols <= 240:
            raise CodeIntelError("Choose 1–80 files and 1–240 symbols for the map.")
        scanned, truncated = self._scan(path, max_files)
        rows = []
        remaining = max_symbols
        for indexed in scanned:
            symbols = sorted(indexed.symbols, key=lambda item: (item.kind == "import", item.line))
            shown = symbols[:min(remaining, 20)]
            truncated |= len(shown) < len(symbols)
            rows.append({"path": indexed.path, "language": indexed.language, "parser": indexed.parser,
                         "symbols": [asdict(symbol) for symbol in shown]})
            remaining -= len(shown)
        return {"files": rows, "files_scanned": len(scanned), "truncated": truncated}

    def search_symbols(self, query: str, *, path=".", limit=20) -> dict[str, Any]:
        if not isinstance(query, str) or not query.strip() or len(query) > 200 or type(limit) is not int or not 1 <= limit <= 50:
            raise CodeIntelError("Enter a symbol search of 1–200 characters and a limit of 1–50 results.")
        needle = query.strip().casefold()
        terms = tuple(word for word in re.findall(r"[\w$]+", needle) if word)
        files, truncated = self._scan(path, _MAX_FILES)
        matches = []
        for indexed in files:
            relative = indexed.path.casefold()
            for symbol in indexed.symbols:
                name = symbol.name.casefold()
                related = f"{name} {symbol.kind} {symbol.detail.casefold()} {relative}"
                if name == needle or name.rsplit(".", 1)[-1] == needle:
                    rank = 0
                elif name.startswith(needle):
                    rank = 1
                elif needle in name:
                    rank = 2
                elif needle in related or (terms and all(term in related for term in terms)):
                    rank = 3
                else:
                    continue
                matches.append((rank, symbol.kind == "import", relative, symbol.line, indexed, symbol))
        matches.sort(key=lambda item: item[:4])
        return {"matches": [{"path": indexed.path, "language": indexed.language, **asdict(symbol)}
                            for *_, indexed, symbol in matches[:limit]],
                "files_scanned": len(files), "truncated": truncated or len(matches) > limit}
