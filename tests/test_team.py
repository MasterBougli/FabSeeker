"""Runs team.py as two people on temporary repositories: python -m unittest tests.test_team

One class per part: MemberLists, AssetCards, MissingCheck. TwoPeople runs them together over a real Git remote.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).parent.parent / "fabseeker/scripts"
PERSONAL = [{"name": "Personal", "licenseId": "p"}]
VILLAGE = {"listingId": "11111111-village", "title": "Medieval Village", "listingType": "3d-model",
           "distributionMethod": "asset_pack", "tags": ["Medieval"], "licenses": PERSONAL, "description": "Long text"}
FLOW = {"listingId": "22222222-flow", "title": "Code Flow", "listingType": "tool-and-plugin",
        "distributionMethod": "code_plugin", "licenses": PERSONAL}
OLD = {"listingId": "33333333-old", "title": "Old Castle", "listingType": "3d-model", "licenseSlugs": ["legacy-uem"]}
FOREST = {"listingId": "44444444-forest", "title": "Forêt d'été", "listingType": "3d-model", "licenses": PERSONAL}


class Person:
    """Someone with their own Fab index and their own copy of the project."""

    def __init__(self, test, base, name, items):
        self.test, self.home, self.root = test, base / f"{name}-home", base / f"{name}-project"
        self.home.mkdir()
        (self.home / "index.json").write_text(json.dumps(
            {"items": {item["listingId"]: item for item in items}, "folders": [], "syncedAt": None, "source": None}), "utf-8")
        self.root.mkdir(exist_ok=True)
        (self.root / "Game.uproject").write_text("{}", "utf-8")

    def run(self, script, *arguments, ok=True):
        done = subprocess.run([sys.executable, str(SCRIPTS / script), *arguments, "--project", str(self.root)],
                              capture_output=True, encoding="utf-8", env={**os.environ, "FABSEEKER_HOME": str(self.home)})
        self.test.assertEqual(done.returncode == 0, ok, done.stdout + done.stderr)
        self.test.assertNotIn("Traceback", done.stderr)
        return done.stdout + done.stderr

    def team(self, *arguments, ok=True):
        return self.run("team.py", *arguments, ok=ok)

    def check(self):
        return json.loads(self.team("check", "--json"))

    def git(self, *arguments):
        done = subprocess.run(["git", "-C", str(self.root), "-c", "user.name=T", "-c", "user.email=t@example.com",
                               "-c", "core.hooksPath=", *arguments], capture_output=True, encoding="utf-8")
        self.test.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return done.stdout

    def add_files(self, folder, name="A.uasset", content=b"x" * 2000):
        (self.root / folder).mkdir(parents=True, exist_ok=True)
        (self.root / folder / name).write_bytes(content)

    def member_file(self, name):
        return self.root / f"FabTeam/members/{name}.json"


class TeamTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name)

    def person(self, name, *items):
        return Person(self, self.base, name, items)

    def same_project(self, first, second):
        second.root = first.root


class MemberLists(TeamTest):
    def test_share_writes_only_what_the_team_needs(self):
        kevin = self.person("kevin", VILLAGE, FOREST)
        kevin.team("share", "--name", "Kévin")
        text = kevin.member_file("kevin").read_text("utf-8")
        self.assertEqual([a["title"] for a in json.loads(text)["assets"]], ["Forêt d'été", "Medieval Village"])
        self.assertNotIn("Long text", text)
        self.assertEqual(len(text.splitlines()), 4)   # one asset a line
        kevin.team("share")   # the name is remembered, and nothing changed
        self.assertEqual(kevin.member_file("kevin").read_text("utf-8"), text)

    def test_nobody_overwrites_someone_elses_list(self):
        kevin, other = self.person("kevin", VILLAGE), self.person("other", FLOW)
        self.same_project(kevin, other)
        kevin.team("share", "--name", "Kevin")
        self.assertIn("someone else", other.team("share", "--name", "Kevin", ok=False))
        self.assertIn("Medieval Village", kevin.member_file("kevin").read_text("utf-8"))
        other.team("share", "--name", "Kevin", "--replace")
        self.assertIn("Code Flow", kevin.member_file("kevin").read_text("utf-8"))

    def test_unshare_deletes_only_my_list(self):
        kevin, marie = self.person("kevin", VILLAGE), self.person("marie", FLOW)
        self.same_project(kevin, marie)
        kevin.team("share", "--name", "Kevin")
        marie.team("share", "--name", "Marie")
        marie.team("unshare")
        self.assertTrue(kevin.member_file("kevin").exists())
        self.assertFalse(kevin.member_file("marie").exists())

    def test_search_finds_what_a_teammate_owns(self):
        kevin, marie = self.person("kevin", VILLAGE, FOREST), self.person("marie", VILLAGE)
        self.same_project(kevin, marie)
        kevin.team("share", "--name", "Kevin")
        found = marie.run("fab.py", "search", "foret", "village")
        self.assertIn("NOT YOURS: owned by Kevin", found)
        self.assertEqual(found.count("Medieval Village"), 1)
        self.assertEqual(found.count("NOT YOURS"), 1)
        self.assertNotIn("Forêt", marie.run("fab.py", "search", "foret", "village", "--mine"))
        self.assertIn("No asset", marie.run("fab.py", "install", FOREST["listingId"], ok=False))


class AssetCards(TeamTest):
    def card(self, person):
        return json.loads(next((person.root / "FabTeam/assets").glob("*.json")).read_text("utf-8"))

    def test_a_card_says_what_where_whose_and_why(self):
        kevin = self.person("kevin", VILLAGE)
        kevin.team("share", "--name", "Kevin")
        kevin.add_files("Content/Village")
        kevin.team("use", "11111111", "--folder", "Content/Village", "--why", "Main street")
        card = self.card(kevin)
        self.assertEqual((card["kind"], card["folder"], card["owner"], card["why"], card["licenceClear"]),
                         ("content", "Content/Village", "Kevin", "Main street", True))
        self.assertEqual(card["fabUrl"], "https://www.fab.com/listings/11111111-village")

    def test_an_update_keeps_what_is_not_given(self):
        kevin = self.person("kevin", FLOW)
        kevin.team("share", "--name", "Kevin")
        kevin.add_files("Plugins/Flow", "Flow.uplugin")
        kevin.team("use", "22222222", "--folder", "Plugins/Flow", "--why", "Timers", "--covers", "Marie")
        kevin.team("use", "22222222", "--covers", "Paul")
        card = self.card(kevin)
        self.assertEqual((card["why"], card["kind"], card["coveredMembers"]), ("Timers", "plugin", ["Marie", "Paul"]))

    def test_a_folder_outside_the_project_is_refused(self):
        kevin = self.person("kevin", VILLAGE)
        (self.base / "elsewhere").mkdir()
        for folder in ("../elsewhere", str(self.base / "elsewhere"), "Content/../../elsewhere", "Content", "Content/None"):
            self.assertIn("No folder", kevin.team("use", "11111111", "--folder", folder, "--owner", "K", ok=False))
        self.assertFalse((kevin.root / "FabTeam").exists())

    def test_licences_are_clear_only_when_known_to_be(self):
        reference = {**FOREST, "licenses": [{"name": "Personal - Reference Only"}]}
        offered = {**VILLAGE, "licenses": None, "licenseSlugs": ["personal"]}
        kevin = self.person("kevin", OLD, reference, offered)
        kevin.add_files("Content/X")
        for asset in (OLD, reference, offered):
            kevin.team("use", asset["listingId"], "--folder", "Content/X", "--owner", "Kevin")
        cards = [json.loads(p.read_text("utf-8")) for p in (kevin.root / "FabTeam/assets").glob("*.json")]
        self.assertEqual([card["licenceClear"] for card in cards], [False, False, False])
        kevin.team("use", OLD["listingId"], "--licence-ok")
        self.assertEqual(len(kevin.check()["licence"]), 2)

    def test_unuse_deletes_the_card_and_keeps_the_files(self):
        kevin = self.person("kevin", VILLAGE)
        kevin.add_files("Content/Village")
        kevin.team("use", "11111111", "--folder", "Content/Village", "--owner", "Kevin")
        kevin.team("unuse", "11111111")
        self.assertEqual(kevin.check()["assets"], 0)
        self.assertTrue((kevin.root / "Content/Village/A.uasset").exists())


class MissingCheck(TeamTest):
    def setUp(self):
        super().setUp()
        self.kevin, self.marie = self.person("kevin", VILLAGE, FLOW), self.person("marie", FOREST)
        self.same_project(self.kevin, self.marie)
        self.kevin.team("share", "--name", "Kevin")
        self.marie.team("share", "--name", "Marie")

    def use(self, asset, folder, name="A.uasset", *more):
        self.kevin.add_files(folder, name)
        self.kevin.team("use", asset["listingId"], "--folder", folder, *more)

    def test_nothing_missing(self):
        self.use(VILLAGE, "Content/Village")
        self.assertIn("Nothing is missing", self.marie.team("check"))

    def test_missing_folder_names_who_can_add_it(self):
        self.use(VILLAGE, "Content/Village")
        (self.kevin.root / "Content/Village/A.uasset").unlink()
        missing = self.marie.check()["you"]
        self.assertEqual(len(missing), 1)
        self.assertIn("Kevin has to add it", missing[0])

    def test_lfs_pointers_are_not_the_asset(self):
        self.use(VILLAGE, "Content/Village")
        self.kevin.add_files("Content/Village", content=b"version https://git-lfs.github.com/spec/v1\noid sha256:0\n")
        self.assertIn("git lfs pull", self.marie.check()["you"][0])

    def test_a_plugin_needs_a_licence_for_each_member(self):
        self.use(FLOW, "Plugins/Flow", "Flow.uplugin")
        licence = self.kevin.check()["licence"]
        self.assertEqual(len(licence), 1)
        self.assertIn("No licence seen for: Marie.", licence[0])
        self.kevin.team("use", FLOW["listingId"], "--covers", "Marie")
        self.assertEqual(self.kevin.check()["licence"], [])
        self.marie.team("unshare")
        self.kevin.team("use", FLOW["listingId"])
        paul = self.person("paul", VILLAGE)
        self.same_project(self.kevin, paul)
        self.assertIn("you", paul.check()["licence"][0])   # shares no list, still told

    def test_files_not_in_git_and_owner_gone(self):
        self.kevin.git("init", "-q")
        self.use(VILLAGE, "Content/Village")
        self.assertIn("not in Git", self.kevin.check()["team"][0])
        self.kevin.git("add", "Content")
        self.assertEqual(self.kevin.check()["team"], [])
        self.kevin.team("unshare")
        self.assertIn("no shared list shows who owns it", self.marie.check()["team"][0])

    def test_a_broken_file_is_named_and_the_rest_is_checked(self):
        self.use(VILLAGE, "Content/Village")
        (self.kevin.root / "FabTeam/assets/bad.json").write_text("<<<<<<< HEAD\n", "utf-8")
        self.kevin.member_file("paul").write_text("[]", "utf-8")
        result = self.marie.check()
        self.assertEqual((len(result["unreadable"]), result["assets"], result["members"]), (2, 1, ["Kevin", "Marie"]))

    def test_a_card_pointing_outside_the_project_reads_nothing(self):
        self.use(VILLAGE, "Content/Village")
        path = next((self.kevin.root / "FabTeam/assets").glob("*.json"))
        path.write_text(json.dumps({**json.loads(path.read_text("utf-8")), "folder": "../../"}), "utf-8")
        self.assertIn("not in ../../", self.marie.check()["you"][0])


class TwoPeople(TeamTest):
    def test_both_work_at_once_and_git_merges_without_conflict(self):
        remote = self.base / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
        kevin = self.person("kevin", VILLAGE)
        kevin.git("init", "-q", "-b", "main")
        kevin.git("remote", "add", "origin", str(remote))
        kevin.git("add", ".")
        kevin.git("commit", "-qm", "start")
        kevin.git("push", "-q", "-u", "origin", "main")
        subprocess.run(["git", "clone", "-q", str(remote), str(self.base / "marie-project")], check=True)
        marie = self.person("marie", FOREST)

        for person, name, asset, folder in ((kevin, "Kevin", VILLAGE, "Content/Village"),
                                            (marie, "Marie", FOREST, "Content/Forest")):
            person.add_files(folder)
            person.team("share", "--name", name)
            person.team("use", asset["listingId"], "--folder", folder)
            person.git("add", ".")
            person.git("commit", "-qm", name)
        kevin.git("push", "-q")
        marie.git("pull", "-q", "--no-rebase", "--no-edit")   # fails on a conflict
        marie.git("push", "-q")
        kevin.git("pull", "-q")
        for person in (kevin, marie):
            result = person.check()
            self.assertEqual((result["assets"], result["members"]), (2, ["Kevin", "Marie"]))
            self.assertEqual((result["you"], result["team"], result["licence"]), ([], [], []))
        self.assertIn("owned by Kevin", marie.run("fab.py", "search", "village"))


if __name__ == "__main__":
    unittest.main()
