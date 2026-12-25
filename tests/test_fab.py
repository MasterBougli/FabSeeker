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
    on_install = None
    images_served = 0

    def log_message(self, *args):
        pass

    def do_GET(self):
        FakeUnreal.images_served += 1
        kind = "text/html" if "page" in self.path else "image/jpeg"
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", "4")
        self.end_headers()
        self.wfile.write(b"\xff\xd8\xff\xd9")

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
            if arguments["listingId"] == "00000003-aaaa":
                return {"isError": True, "content": [{"type": "text", "text": "Fab has no such listing. Fab says: Not found."}]}
            value = {"tags": ["stylized"], "description": "<p>Has a <strong>windmill</strong>.</p><p>Mills &amp; barns</p>"}
        else:
            FakeUnreal.installs.append(arguments)
            if FakeUnreal.on_install:
                threading.Thread(target=FakeUnreal.on_install, daemon=True).start()
            value = {"status": "handed-to-editor"}
        return {"content": [{"type": "text", "text": json.dumps({"returnValue": json.dumps(value)})}]}


class FabTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.root = Path(self.folder.name)
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeUnreal)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/mcp"
        FakeUnreal.fail_after, FakeUnreal.installs, FakeUnreal.on_install = None, [], None
        FakeUnreal.images_served, self.environment = 0, {}

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.folder.cleanup()

    def fab(self, *arguments, ok=True):
        done = subprocess.run([sys.executable, str(SCRIPT), *arguments], capture_output=True, encoding="utf-8",
                              cwd=self.root, env={**os.environ, "FABSEEKER_HOME": str(self.root / "home"), "FABSEEKER_PAUSE": "0",
                                                  "LOCALAPPDATA": str(self.root), "FABSEEKER_QUIET": "4",
                                                  "FABSEEKER_LOW_SPACE_GB": "0", "FABSEEKER_IMAGE_SERVER": self.url[:-3],
                                                  **self.environment})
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
        self.assertIn("29 assets; 0 still", self.fab("sync", "--details", "50", "--url", self.url))
        self.fab("sync", "--url", self.url)
        self.assertIn("29 matches", self.fab("search", "windmill"))

    def test_install_refuses_when_the_open_project_is_not_this_one(self):
        self.fab("sync", "--url", self.url)
        project = self.project()
        self.assertIn("Nothing was", self.fab("install", "00000000-aaaa", "--project", project, "--url", self.url, ok=False))
        self.assertEqual(FakeUnreal.installs, [])
        self.fab("install", "00000000-aaaa", "--project", project, "--url", self.url, "--any-project",
                 "--wait", "0")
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

    def test_descriptions_are_text_and_withdrawn_assets_are_told(self):
        self.fab("sync", "--url", self.url)
        out = self.fab("sync", "--details", "30", "--url", self.url)
        self.assertIn("Details added to 29 assets; 0 still to read", out)
        self.assertIn("1 others are no longer on Fab's site", out)
        shown = json.loads(self.fab("show", "00000000", "--url", self.url))
        self.assertEqual(shown["description"], "Has a windmill .\nMills & barns")
        self.assertIn("0 shown", self.fab("search", "strong"))

    def test_what_only_the_launcher_lists_is_kept(self):
        walk = self.root / "com.epicgames.eglv2/fab/detect-cache/library-walk.json"
        walk.parent.mkdir(parents=True)
        walk.write_text(json.dumps({"listings": [{"uid": "00000000-aaaa", "title": "Medieval Village"},
                                                 {"uid": "bazaar-aaaa", "title": "Bazaar"}]}), "utf-8")
        for _ in range(2):   # kept by each sync, not only the first
            self.assertIn("31 assets", self.fab("sync", "--url", self.url))
        self.assertIn("ONLY IN THE LAUNCHER", self.fab("search", "bazaar"))
        self.assertNotIn("ONLY IN", self.fab("search", "village"))
        self.project()
        self.assertIn("Epic Games Launcher", self.fab("install", "bazaar-aaaa", "--project", str(self.root / "Game"), "--url",
                                                      self.url, "--any-project", ok=False))

    def test_a_word_is_found_inside_a_longer_one(self):
        self.fab("sync", "--url", self.url)
        self.assertIn("Sword Animations", self.fab("search", "word animation"))
        self.assertIn("Medieval Village", self.fab("search", "dieval"))
        self.assertIn("0 shown", self.fab("search", "ages"))   # too short to match the end of "villages"

    def test_only_fab_assets_and_which_are_downloaded(self):
        self.fab("sync", "--url", self.url)
        index = self.root / "home/index.json"
        data = json.loads(index.read_text("utf-8"))
        (self.root / "packs/Castle Village").mkdir(parents=True)
        index.write_text(json.dumps({**data, "folders": [str(self.root / "packs")]}), "utf-8")   # left by 0.1
        launcher = self.root / "com.epicgames.eglv2"
        launcher.mkdir()
        here = {"complete": True, "path": str(self.root / "packs")}
        (launcher / "fab.jsonl").write_text("\n".join(json.dumps(line) for line in (
            {"version": 1}, {"uid": "00000000-aaaa", "downloads": [here]},
            {"uid": "00000001-aaaa", "downloads": [{"complete": True, "path": str(self.root / "gone")}]},
            {"uid": "not-in-library", "downloads": [here]})), "utf-8")
        out = self.fab("search", "village", "castle")
        self.assertNotIn("Castle", out)
        self.assertIn("30 assets searched", out)
        self.assertEqual(out.count("already on this computer"), 1)
        self.assertIn("1 shown of 1 matches, 1 assets", self.fab("search", "village", "--downloaded"))

    def install(self, *arguments, ok=True):
        return self.fab("install", "00000000-aaaa", "--project", str(self.root / "Game"), "--url", self.url,
                        "--any-project", *arguments, ok=ok)

    def arrive(self, record):
        """What the editor does: files come in, then Fab's plugin notes where the asset went."""
        folder = self.root / "Game/Content/Village"
        folder.mkdir(parents=True)
        (folder / "House.uasset").write_bytes(b"x" * 5000)
        if record:
            (self.root / "Game/Content/Other").mkdir()
            (self.root / "Game/Content/Other/Mine.uasset").write_bytes(b"y")   # saved by the user meanwhile
            settings = self.root / "Game/Saved/Config/WindowsEditor/EditorPerProjectUserSettings.ini"
            settings.parent.mkdir(parents=True)
            settings.write_text('[/Script/Fab.FabLocalAssets]\nPathsListingID=(("/Game/Village", "00000000-aaaa"))\n', "utf-16")

    def test_install_writes_the_team_card_by_itself(self):
        self.fab("sync", "--url", self.url)
        self.project()
        (self.root / "Game/FabTeam/members").mkdir(parents=True)
        index = self.root / "home/index.json"
        index.write_text(json.dumps({**json.loads(index.read_text("utf-8")), "member": "Kevin"}), "utf-8")
        FakeUnreal.on_install = lambda: self.arrive(record=True)
        out = self.install("--why", "Main street", "--wait", "40")
        self.assertIn("Content/Village: 1 files", out)
        card = json.loads(next((self.root / "Game/FabTeam/assets").glob("*.json")).read_text("utf-8"))
        self.assertEqual((card["folder"], card["owner"], card["why"]), ("Content/Village", "Kevin", "Main street"))

    def test_the_card_takes_the_git_name_when_nothing_was_shared(self):
        self.fab("sync", "--url", self.url)
        self.project()
        (self.root / "Game/FabTeam").mkdir()
        (self.root / "gitconfig").write_text("[user]\n\tname = Marie\n", "utf-8")
        self.environment = {"GIT_CONFIG_GLOBAL": str(self.root / "gitconfig")}
        FakeUnreal.on_install = lambda: self.arrive(record=True)
        self.install("--wait", "40")
        card = json.loads(next((self.root / "Game/FabTeam/assets").glob("*.json")).read_text("utf-8"))
        self.assertEqual(card["owner"], "Marie")

    def test_install_without_a_team_or_without_waiting(self):
        self.fab("sync", "--url", self.url)
        self.project()
        FakeUnreal.on_install = lambda: self.arrive(record=False)
        self.assertIn("Arrived", self.install("--wait", "40"))
        self.assertFalse((self.root / "Game/FabTeam").exists())
        FakeUnreal.on_install = None
        (self.root / "Game/FabTeam").mkdir()
        self.assertIn("No team card was written", self.install("--wait", "0"))

    def test_install_refuses_a_full_disk(self):
        self.fab("sync", "--url", self.url)
        self.project()
        self.environment = {"FABSEEKER_LOW_SPACE_GB": "999999"}
        self.assertIn("Nothing was installed", self.install("--wait", "0", ok=False))
        self.assertEqual(FakeUnreal.installs, [])
        self.install("--wait", "0", "--low-disk")
        self.assertEqual(len(FakeUnreal.installs), 1)

    def test_preview(self):
        self.fab("sync", "--url", self.url)
        server = self.url[:-3]
        page = self.root / "page.jsonl"
        page.write_text("\n".join(json.dumps(line) for line in (
            {"listingId": "00000000-aaaa", "seller": "<b>S</b>", "images": [server + "a.jpg", server + "b.jpg"]},
            {"listingId": "00000001-aaaa", "images": [server + "page"]},
            {"listingId": "00000002-aaaa", "images": ["http://example.com/a.jpg", "file:///c:/x.jpg"]})), "utf-8")
        self.fab("learn", str(page))
        ids = ("00000000", "00000001", "00000002", "00000003")
        out = self.fab("preview", *ids)
        self.assertEqual(len(list((self.root / "home/images").iterdir())), 1)
        self.assertEqual(out.count("https://www.fab.com/listings/"), 3)   # not an image, not Fab's, not known
        sheet = (self.root / "home/preview.html").read_text("utf-8")
        self.assertIn("&lt;b&gt;", sheet)
        self.assertNotIn("<b>", sheet)
        served = FakeUnreal.images_served
        self.fab("preview", "00000000")
        self.assertEqual(FakeUnreal.images_served, served)   # kept on disk

    def test_no_editor_is_a_one_line_error(self):
        out = self.fab("sync", "--url", "http://127.0.0.1:9/mcp", ok=False)
        self.assertIn("No Unreal editor answers", out)
        self.assertNotIn("Traceback", out)


if __name__ == "__main__":
    unittest.main()
