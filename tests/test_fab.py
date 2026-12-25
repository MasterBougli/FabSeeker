"""Runs fab.py against a fake Unreal MCP server: python -m unittest discover tests"""
import http.server
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

SCRIPT = Path(__file__).parent.parent / "fabseeker/scripts/fab.py"
LIBRARY = [{"listingId": f"{n:08d}-aaaa", "title": title, "seller": "S", "listingType": kind, "installable": True,
            "engineVersions": ["UE_5.10", "UE_5.8"],
            "installOptions": [{"assetFormat": "unreal-engine", "engineVersion": "UE_5.8",
                                "distributionMethod": "asset_pack"}]}
           for n, (title, kind) in enumerate([("Medieval Village", "3d-model"), ("Village Sounds", "audio"),
                                              ("Sword Animations", "animation"), ("Save and Load", "game-system")]
                                             + [(f"Filler {i}", "material") for i in range(26)])]


class FakeUnreal(http.server.BaseHTTPRequestHandler):
    fail_after = None
    installs = []

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if "id" not in body:
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if body["method"] == "initialize":
            result = {"protocolVersion": "2025-06-18"}
        else:
            assert self.headers["Mcp-Session-Id"] == "abc"
            call = body["params"]["arguments"]
            result = self.tool(call["tool_name"], call["arguments"])
        data = json.dumps({"jsonrpc": "2.0", "id": body["id"], "result": result}).encode()
        self.send_response(200)
        self.send_header("Mcp-Session-Id", "abc")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def tool(self, name, arguments):
        if name == "SearchFabMyLibrary":
            start = int(arguments.get("cursor", 0))
            if self.fail_after is not None and start >= self.fail_after:
                return {"isError": True, "content": [{"type": "text", "text": "Fab is down"}]}
            value = {"results": LIBRARY[start:start + 24]}
            if start + 24 < len(LIBRARY):
                value["nextCursor"] = str(start + 24)
        elif name == "GetFabListingDetails":
            value = {"tags": ["stylized"], "description": "Has a windmill."}
        else:
            FakeUnreal.installs.append(arguments)
            value = {"status": "handed-to-editor"}
        return {"content": [{"type": "text", "text": json.dumps({"returnValue": json.dumps(value)})}]}


class FabTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.root = Path(self.folder.name)
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeUnreal)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/mcp"
        FakeUnreal.fail_after, FakeUnreal.installs = None, []

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.folder.cleanup()

    def fab(self, *arguments, ok=True):
        done = subprocess.run([sys.executable, str(SCRIPT), *arguments], capture_output=True, encoding="utf-8",
                              cwd=self.root, env={**os.environ, "FABSEEKER_HOME": str(self.root / "home"), "FABSEEKER_PAUSE": "0",
                                                  "LOCALAPPDATA": str(self.root)})
        self.assertEqual(done.returncode == 0, ok, done.stdout + done.stderr)
        return done.stdout + done.stderr

    def project(self, engine="5.8"):
        path = self.root / "Game/Game.uproject"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps({"EngineAssociation": engine}), "utf-8")
        return str(path)

    def test_sync_reads_every_page_and_search_ranks(self):
        self.assertIn("30 assets", self.fab("sync", "--url", self.url))
        out = self.fab("search", "medieval villages")
        self.assertLess(out.index("Medieval Village"), out.index("Village Sounds"))
        self.assertIn("UE_5.8..UE_5.10", out)
        self.assertNotIn("Medieval", self.fab("search", "village", "--type", "audio"))
        self.assertIn("1 matches", self.fab("search", "sword and the shield"))

    def test_failed_sync_keeps_the_old_index(self):
        self.fab("sync", "--url", self.url)
        FakeUnreal.fail_after = 24
        self.assertIn("Fab is down", self.fab("sync", "--url", self.url, ok=False))
        self.assertIn("30 assets searched", self.fab("search", "village"))

    def test_details_are_searchable_and_survive_a_sync(self):
        self.fab("sync", "--url", self.url)
        self.assertIn("30 assets; 0 still", self.fab("sync", "--details", "50", "--url", self.url))
        self.fab("sync", "--url", self.url)
        self.assertIn("30 matches", self.fab("search", "windmill"))

    def test_install_refuses_when_the_open_project_is_not_this_one(self):
        self.fab("sync", "--url", self.url)
        project = self.project()
        self.assertIn("Nothing was", self.fab("install", "00000000-aaaa", "--project", project, "--url", self.url, ok=False))
        self.assertEqual(FakeUnreal.installs, [])
        self.fab("install", "00000000-aaaa", "--project", project, "--url", self.url, "--any-project")
        self.assertEqual(FakeUnreal.installs[0]["engineVersion"], "UE_5.8")
        self.assertEqual(FakeUnreal.installs[0]["distributionMethod"], "asset_pack")

    def test_setup_writes_only_with_apply_and_keeps_what_is_there(self):
        project = Path(self.project())
        before = project.read_text("utf-8")
        mcp = project.parent / ".mcp.json"
        mcp.write_text('{"mcpServers": {"other": {"url": "x"}}}', "utf-8")
        self.fab("setup", "--project", str(project))
        self.assertEqual(project.read_text("utf-8"), before)
        self.fab("setup", "--project", str(project), "--apply")
        self.assertEqual(set(json.loads(mcp.read_text("utf-8"))["mcpServers"]), {"other", "unreal-mcp"})
        self.assertTrue(re.search("bAutoStartServer=True", (project.parent /
                        "Config/DefaultEditorPerProjectUserSettings.ini").read_text("utf-8")))
        self.assertIn("already set up", self.fab("setup", "--project", str(project)))

    def test_setup_refuses_an_older_engine(self):
        self.assertIn("5.8 or later", self.fab("setup", "--project", self.project("5.7"), ok=False))

    def test_learn_keeps_a_page_and_refuses_an_asset_not_owned(self):
        self.fab("sync", "--url", self.url)
        page = self.root / "page.jsonl"
        page.write_text(json.dumps({"listingId": "00000000-aaaa", "tags": ["Samurai"],
                                    "engineVersions": ["UE_4.27"]}) + "\n", "utf-8")
        self.fab("learn", str(page))
        out = self.fab("search", "samurai")
        self.assertIn("Medieval Village", out)
        self.assertIn("UE_5.8..UE_5.10", out)
        page.write_text('{"listingId": "not-mine"}', "utf-8")
        self.assertIn("only owned", self.fab("learn", str(page), ok=False))
        page.write_text("No listing data on this page", "utf-8")
        self.assertIn("Not the JSON", self.fab("learn", str(page), ok=False))

    def test_folders(self):
        packs = self.root / "packs"
        (packs / "Zombie Pack").mkdir(parents=True)
        (packs / "Zombie Pack.zip").touch()
        (packs / "Knight Pack.rar").touch()
        (packs / "readme.txt").touch()
        self.assertIn("2 packs", self.fab("folders", "add", str(packs)))
        self.assertIn("Knight Pack", self.fab("search", "knight"))

    def test_no_editor_is_a_one_line_error(self):
        out = self.fab("sync", "--url", "http://127.0.0.1:9/mcp", ok=False)
        self.assertIn("No Unreal editor answers", out)
        self.assertNotIn("Traceback", out)


if __name__ == "__main__":
    unittest.main()
