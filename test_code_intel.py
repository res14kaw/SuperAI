"""Workspace code indexing fixtures for the offline parsers and path guard."""

import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from code_intel import CodeIndex, CodeIntelError, _parse
from tools import Workspace


class CodeIndexTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory(prefix="superai-code-index-")))
        self.workspace = Workspace(self.directory / "workspace")
        self.index = CodeIndex(self.workspace)

    def test_python_ast_maps_qualified_declarations_routes_and_imports(self):
        self.workspace.write("src/routes.py", """from fastapi import APIRouter
router = APIRouter()

class Handler:
    @router.get('/reports')
    async def list_reports(self, *, year: int = 2026):
        return []

@router.api_route('/status', methods=['GET', 'HEAD'])
def status():
    return True
""")
        response = self.index.get_repo_map("src")
        self.assertEqual(response["files_scanned"], 1)
        row = response["files"][0]
        self.assertEqual((row["path"], row["language"], row["parser"]), ("src/routes.py", "python", "ast"))
        by_name = {symbol["name"]: symbol for symbol in row["symbols"]}
        self.assertEqual(by_name["fastapi.APIRouter"]["kind"], "import")
        self.assertEqual(by_name["Handler"]["kind"], "class")
        self.assertEqual(by_name["Handler.list_reports"]["detail"], "async list_reports(self, *, year)")
        self.assertEqual(by_name["GET /reports"]["line"], 5)
        self.assertEqual(by_name["GET|HEAD /status"]["detail"], "status")
        self.assertEqual(self.index.search_symbols("list_reports")["matches"][0]["name"], "Handler.list_reports")

    def test_fallback_indexes_incomplete_python_typescript_go_and_rust(self):
        self.workspace.write("bad.py", "def unfinished(\n")
        self.workspace.write("src/index.ts", """import { serve } from "@fixture/http";
export class ReportStore { }
const getReport = async (name) => name;
app.post('/reports', getReport);
// class NotADeclaration {}
const title = "class AlsoNotADeclaration";
""")
        self.workspace.write("src/service.go", """package fixture
import (
    "net/http"
)
type Client struct {}
func (c Client) Run() {}
""")
        self.workspace.write("src/lib.rs", "use std::io;\npub struct Job {}\npub fn execute() {}\n")
        pack = SimpleNamespace(has_parser=Mock(return_value=False), get_parser=Mock())
        with patch("code_intel._optional_pack", return_value=pack):
            mapped = self.index.get_repo_map()["files"]
        by_file = {row["path"]: {symbol["name"] for symbol in row["symbols"]} for row in mapped}
        self.assertEqual(by_file["bad.py"], {"unfinished"})
        self.assertEqual(by_file["src/index.ts"], {"@fixture/http", "ReportStore", "getReport", "POST /reports"})
        self.assertEqual(by_file["src/service.go"], {"net/http", "Client", "Run"})
        self.assertEqual(by_file["src/lib.rs"], {"std::io", "Job", "execute"})
        pack.get_parser.assert_not_called()

    def test_optional_tree_sitter_adds_source_ranges_with_no_install(self):
        self.workspace.write("code.ts", "declare function code(): void;\n")
        name = SimpleNamespace(start_byte=17, end_byte=21)
        method = SimpleNamespace(type="function_declaration", start_point=(0, 0), end_point=(0, 30),
                                 child_by_field_name=lambda field: name, named_children=[])
        tree = SimpleNamespace(root_node=SimpleNamespace(type="program", named_children=[method]))
        parser = SimpleNamespace(parse=Mock(return_value=tree))
        pack = SimpleNamespace(has_parser=Mock(return_value=True), get_parser=Mock(return_value=parser))
        with patch("code_intel._optional_pack", return_value=pack):
            row = self.index.get_repo_map()["files"][0]
        self.assertEqual(row["parser"], "tree-sitter")
        self.assertEqual([item["name"] for item in row["symbols"]], ["code"])
        pack.get_parser.assert_called_once_with("typescript")

    def test_file_cache_refreshes_on_replacement_deletion_and_invalidation(self):
        self.workspace.write("src/service.py", "def alpha(): pass\n")
        with patch("code_intel._parse", wraps=_parse) as parse:
            self.assertEqual(self.index.search_symbols("alpha")["matches"][0]["line"], 1)
            self.index.get_repo_map()
            self.assertEqual(parse.call_count, 1)
            self.workspace.write("src/service.py", "def bravo(): pass\n")
            self.assertEqual(self.index.search_symbols("alpha")["matches"], [])
            self.assertEqual(self.index.search_symbols("bravo")["matches"][0]["name"], "bravo")
            self.assertEqual(parse.call_count, 2)
            self.index.invalidate("src")
            self.index.get_repo_map()
            self.assertEqual(parse.call_count, 3)
            self.workspace.delete("src/service.py")
            self.assertEqual(self.index.search_symbols("bravo")["matches"], [])

    def test_jail_rejects_parent_absolute_symlink_and_hardlink_entries(self):
        outside = self.directory / "outside.py"
        outside.write_text("def outside_marker(): pass\n", encoding="utf-8")
        os.link(outside, self.workspace.root / "hard.py")
        with self.assertRaisesRegex(CodeIntelError, "hard link"):
            self.index.get_repo_map("hard.py")
        try:
            (self.workspace.root / "redirect.py").symlink_to(outside)
        except OSError:
            pass
        else:
            with self.assertRaisesRegex(CodeIntelError, "reparse|links"):
                self.index.get_repo_map("redirect.py")
        for path in ("../outside.py", "..\\outside.py", str(outside)):
            with self.subTest(path=path), self.assertRaises(CodeIntelError):
                self.index.get_repo_map(path)
        self.assertEqual(self.index.search_symbols("outside_marker")["matches"], [])

    def test_limits_and_ignored_paths_keep_large_workspace_queries_bounded(self):
        for name in ("one", "two", "zero"):
            self.workspace.write(f"{name}.py", f"def {name}(): pass\n")
        self.workspace.write("node_modules/ignored.py", "def ignored(): pass\n")
        self.workspace.write("huge.py", "#" * 4096)
        with patch("code_intel._MAX_FILE_BYTES", 1024):
            result = self.index.get_repo_map(max_files=2, max_symbols=1)
            self.assertEqual(result["files_scanned"], 2)
            self.assertTrue(result["truncated"])
            self.assertEqual(sum(len(file["symbols"]) for file in result["files"]), 1)
            self.assertEqual(self.index.search_symbols("ignored")["matches"], [])
