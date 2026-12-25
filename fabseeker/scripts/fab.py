#!/usr/bin/env python3
"""FabSeeker: search the user's own Fab library and install from it into an Unreal project.

Fab is reached only through Unreal Engine 5.8's own Fab tools, served by the running editor on
127.0.0.1. The editor holds the Fab sign-in; this script never sees a password, cookie or token.
"""
import argparse
import datetime
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
import unicodedata
import urllib.error
import urllib.request
from pathlib import Path

HOME = Path(os.environ.get("FABSEEKER_HOME") or Path.home() / ".fabseeker")
INDEX = HOME / "index.json"
DEFAULT_URL = "http://127.0.0.1:8000/mcp"
SERVER_NAME = "unreal-mcp"
TEAM = "FabTeam"
TOOLSET = "FabToolset.FabToolset"
STOPWORDS = set("a an and by for from in of on or the to with".split())
ARCHIVES = {".zip", ".rar", ".7z", ".unitypackage"}
PAUSE = float(os.environ.get("FABSEEKER_PAUSE", 0.3))   # seconds between requests, to go easy on Fab
DETAILS = ("title", "seller", "listingType", "category", "tags", "description", "rating", "ratingCount",
           "assetFormats", "engineVersions", "licenseSlugs", "publishedAt", "fabUrl")
AUTOSTART_SECTION = "[/Script/ModelContextProtocolEngine.ModelContextProtocolSettings]"


class FabError(Exception):
    """A failure to report in one line."""


# ---------------------------------------------------------------- Unreal's MCP server

class Editor:
    """A session with the MCP server of a running Unreal editor."""

    def __init__(self, url):
        self.url, self.session, self.version, self.next_id = url, None, None, 0
        result = self._rpc("initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "fabseeker", "version": "1.0"}})
        self.version = result.get("protocolVersion")
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def _post(self, body):
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        if self.version:
            headers["Mcp-Protocol-Version"] = self.version
        request = urllib.request.Request(self.url, json.dumps(body).encode(), headers)
        try:
            with urllib.request.urlopen(request, timeout=90) as response:
                self.session = response.headers.get("Mcp-Session-Id") or self.session
                return response.read().decode("utf-8")
        except urllib.error.HTTPError as error:
            raise FabError(f"Unreal's MCP server answered {error.code}: {error.read().decode('utf-8', 'replace')[:300]}")
        except (urllib.error.URLError, OSError) as error:
            raise FabError(f"No Unreal editor answers on {self.url} ({error}). Open the project in Unreal 5.8 "
                           "with the ModelContextProtocol plugin on; `fab.py setup` turns it on.")

    def _rpc(self, method, params):
        self.next_id += 1
        text = self._post({"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params})
        if text.lstrip().startswith(("event:", "data:")):
            text = [line[5:] for line in text.splitlines() if line.startswith("data:")][-1]
        reply = json.loads(text)
        if "error" in reply:
            raise FabError(reply["error"].get("message", str(reply["error"])))
        return reply["result"]

    def fab(self, tool, **arguments):
        """Calls one of Epic's Fab tools and returns its decoded JSON."""
        result = self._rpc("tools/call", {"name": "call_tool", "arguments": {
            "toolset_name": TOOLSET, "tool_name": tool, "arguments": arguments}})
        text = "".join(part.get("text", "") for part in result.get("content", []))
        if result.get("isError"):
            raise FabError(text or f"{tool} failed")
        value = json.loads(text)
        if isinstance(value, dict) and "returnValue" in value:
            value = value["returnValue"]
        return json.loads(value) if isinstance(value, str) else value


# ---------------------------------------------------------------- projects

def find_project(start):
    """The .uproject at, in, or above a path; None when there is none."""
    path = Path(start).resolve()
    if path.suffix == ".uproject":
        return path if path.is_file() else None
    for folder in (path, *path.parents):
        found = sorted(folder.glob("*.uproject")) if folder.is_dir() else []
        if found:
            return found[0]
    return None


def server_url(project, override=None):
    if override:
        return override
    if project:
        try:
            config = json.loads((project.parent / ".mcp.json").read_text("utf-8-sig"))
            return config["mcpServers"][SERVER_NAME]["url"]
        except (OSError, ValueError, KeyError):
            pass
    return DEFAULT_URL


def editor_project(url):
    """The .uproject open in the editor that listens on the url's port, or None if it cannot be told."""
    port = re.search(r":(\d+)", url.split("//", 1)[-1])
    if os.name != "nt" or not port:
        return None
    script = (f"$c = Get-NetTCPConnection -State Listen -LocalPort {port.group(1)} -ErrorAction SilentlyContinue | "
              "Select-Object -First 1; if ($c) { [Console]::OutputEncoding = [Text.Encoding]::UTF8; "
              "(Get-CimInstance Win32_Process -Filter \"ProcessId=$($c.OwningProcess)\").CommandLine }")
    try:
        line = subprocess.run(["powershell", "-NoProfile", "-Command", script], capture_output=True,
                              timeout=30).stdout.decode("utf-8", "replace")
    except (OSError, subprocess.TimeoutExpired):
        return None
    found = re.search(r'"([^"]+\.uproject)"|(\S+\.uproject)', line)
    return Path(found.group(1) or found.group(2)).resolve() if found else None


# ---------------------------------------------------------------- the index

def load_index():
    try:
        return json.loads(INDEX.read_text("utf-8"))
    except FileNotFoundError:
        return {"items": {}, "folders": [], "syncedAt": None, "source": None}


def save_index(index):
    HOME.mkdir(parents=True, exist_ok=True)
    partial = INDEX.with_suffix(".tmp")
    partial.write_text(json.dumps(index, ensure_ascii=False, indent=0), "utf-8")
    os.replace(partial, INDEX)


def now():
    return datetime.datetime.now().isoformat(timespec="seconds")


def sync_from_editor(index, editor):
    """Reads the whole library, 24 results a page. Drops what is gone only after a complete read."""
    seen, cursor, pages = {}, "", 0
    while True:
        page = editor.fab("SearchFabMyLibrary", sortBy="newest", count=24, **({"cursor": cursor} if cursor else {}))
        for result in page.get("results", []):
            old = index["items"].get(result["listingId"], {})
            kept = {key: old[key] for key in (*DETAILS, "detailsAt") if key in old}
            result.pop("thumbnailUrl", None)
            seen[result["listingId"]] = {**kept, **result}
        pages += 1
        following = page.get("nextCursor")
        if not following or following == cursor:
            break
        cursor = following
        if pages % 10 == 0:
            print(f"  {len(seen)} assets read...", file=sys.stderr)
        time.sleep(PAUSE)
    if not seen:
        raise FabError("Fab returned an empty library; the index was left as it was.")
    index["items"] = seen
    index["syncedAt"], index["source"] = now(), "editor"


def sync_from_launcher(index):
    """Titles and ids the Epic Games Launcher keeps on disk. No editor or connection needed."""
    walk = Path(os.environ.get("LOCALAPPDATA", "")) / "com.epicgames.eglv2/fab/detect-cache/library-walk.json"
    try:
        listings = json.loads(walk.read_text("utf-8"))["listings"]
    except (OSError, ValueError, KeyError):
        raise FabError(f"The Epic Games Launcher has no library list at {walk}.")
    for listing in listings:
        item = index["items"].setdefault(listing["uid"], {"listingId": listing["uid"], "title": listing["title"]})
        if "engineVersions" not in item:
            versions = {match.group(1) for artifact in listing.get("artifactIds") or []
                        if (match := re.search(r"_(\d\.\d+)$", artifact))}
            if versions:
                item["engineVersions"] = sorted((f"UE_{v}" for v in versions), key=version_key)
    index["syncedAt"], index["source"] = now(), index["source"] or "launcher"


def add_details(index, editor, limit):
    """Tags and descriptions, one request per asset: slow, polite, and resumed where it stopped."""
    todo = [item for item in index["items"].values() if "detailsAt" not in item][:limit]
    failures = done = 0
    for number, item in enumerate(todo, 1):
        try:
            merge_details(item, editor.fab("GetFabListingDetails", listingId=item["listingId"]))
            failures, done = 0, done + 1
        except FabError as error:
            if "no such listing" in str(error).lower():
                item["detailsAt"] = now()   # no longer public: asking again would not help
                continue
            failures += 1
            if failures == 3:
                save_index(index)
                raise FabError(f"Stopped after three failures in a row; {done} done and kept. Last one: {error}")
        if number % 25 == 0:
            save_index(index)
            print(f"  {number}/{len(todo)}", file=sys.stderr)
        time.sleep(PAUSE)
    left = sum("detailsAt" not in item for item in index["items"].values())
    print(f"Details added to {done} assets; {left} still without.")


def merge_details(item, detail):
    for key in DETAILS:
        if key == "engineVersions" and "installOptions" in item:
            continue   # the editor listed every version; a page only gives the ends of each range
        if detail.get(key):
            item[key] = detail[key]
    item["detailsAt"] = now()


def folder_items(index):
    """The packs that sit in the user's own asset folders, read afresh each time."""
    for folder in index["folders"]:
        try:
            entries = sorted(Path(folder).iterdir())
        except OSError:
            continue
        unpacked = {entry.name.strip() for entry in entries if entry.is_dir()}
        for entry in entries:
            if entry.is_dir() or entry.suffix.lower() in ARCHIVES and entry.stem.strip() not in unpacked:
                yield {"listingId": f"local:{entry}", "title": entry.stem if entry.is_file() else entry.name,
                       "listingType": "local", "path": str(entry)}


# ---------------------------------------------------------------- the team's lists (written by team.py)

def read_json(path):
    try:
        return json.loads(path.read_text("utf-8-sig"))
    except (OSError, ValueError):
        return None


def team_members(root):
    """The members' lists in a project, and the files that cannot be read."""
    members, broken = [], []
    for path in sorted((root / TEAM / "members").glob("*.json")):
        member = read_json(path)
        if isinstance(member, dict) and member.get("member") and isinstance(member.get("assets"), list):
            member["assets"] = [a for a in member["assets"] if isinstance(a, dict) and a.get("listingId") and a.get("title")]
            members.append((path, member))
        else:
            broken.append(path)
    return members, broken


def team_items(root, index):
    """What teammates own and the user does not, once each, with ownedBy."""
    found = {}
    for _, member in team_members(root)[0]:
        for asset in member["assets"]:
            if asset["listingId"] not in index["items"]:
                found.setdefault(asset["listingId"], {**asset, "ownedBy": []})["ownedBy"].append(member["member"])
    return list(found.values())


# ---------------------------------------------------------------- search

def plain(text):
    return unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()


def words(text):
    found = re.findall(r"[a-z0-9]+", plain(text))
    return [w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w for w in found]


def version_key(version):
    return tuple(int(n) for n in re.findall(r"\d+", version))


def search(items, queries, limit):
    """Ranks items by their best query. A title match weighs most, then tags, category and description."""
    weights = {"title": 5.0, "tags": 3.0, "category": 2.0, "listingType": 2.0, "seller": 1.5, "description": 1.0}
    documents = []
    for item in items:
        fields = {name: set(words(" ".join(value) if isinstance(value, list) else value))
                  for name in weights if (value := item.get(name))}
        documents.append((item, fields))
    counts = {}
    for _, fields in documents:
        for word in set().union(*fields.values()) if fields else ():
            counts[word] = counts.get(word, 0) + 1

    def strength(term, field):
        if term in field:
            return 1.0
        return 0.6 if len(term) > 3 and any(word.startswith(term) for word in field) else 0.0

    ranked = []
    for item, fields in documents:
        best = 0.0
        for query in queries:
            terms = [word for word in dict.fromkeys(words(query)) if word not in STOPWORDS]
            total = hits = 0
            for term in terms:
                value = max((weight * strength(term, fields[name]) for name, weight in weights.items()
                             if name in fields), default=0)
                if value:
                    hits += 1
                    total += value * math.log(1 + len(documents) / (1 + counts.get(term, 0)))
            if hits:
                best = max(best, total * (hits / len(terms)) ** 2)
        if best:
            ranked.append((best, item))
    ranked.sort(key=lambda pair: (-pair[0], pair[1]["title"]))
    return [item for _, item in ranked[:limit]], len(ranked)


def summary(item):
    if item.get("path"):
        return f"- {item['title']}\n    local folder: {item['path']}"
    versions = sorted(item.get("engineVersions") or [], key=version_key)
    span = f"{versions[0]}..{versions[-1]}" if len(versions) > 1 else "".join(versions)
    facts = [item.get("listingType"), item.get("distributionMethod"), span,
             f"by {item['seller']}" if item.get("seller") else None]
    if item.get("installable") is False:
        facts.append("NOT INSTALLABLE: " + item.get("notInstallableReason", "no reason given"))
    lines = [f"- {item['title']}", f"    id {item['listingId']}"]
    if item.get("ownedBy"):
        lines.append(f"    NOT YOURS: owned by {', '.join(item['ownedBy'])}, who can add it to the project")
    if any(facts):
        lines.append("    " + " | ".join(fact for fact in facts if fact))
    if item.get("tags"):
        lines.append("    tags: " + ", ".join(item["tags"][:12]))
    if item.get("fabUrl"):
        lines.append("    " + item["fabUrl"])
    return "\n".join(lines)


def get_item(index, listing_id):
    matches = [item for key, item in index["items"].items() if key == listing_id or
               (len(listing_id) >= 8 and key.startswith(listing_id))]
    if len(matches) != 1:
        raise FabError(f"{'No asset' if not matches else 'Several assets'} in the index for id {listing_id}. "
                       "Copy the id from a search result, or run `sync` first.")
    return matches[0]


# ---------------------------------------------------------------- commands

def cmd_status(args):
    index, project = load_index(), find_project(args.project)
    items = index["items"].values()
    print(f"Index: {len(items)} assets, {sum('tags' in i or 'description' in i for i in items)} with details, "
          f"synced {index['syncedAt'] or 'never'} from {index['source'] or '-'}")
    print("Asset folders: " + (", ".join(index["folders"]) or "none"))
    print(f"Project here: {project or 'none'}")
    url = server_url(project, args.url)
    try:
        editor = Editor(url)
    except FabError as error:
        print(f"Editor: {error}")
        return
    print(f"Editor: answers on {url}, open project {editor_project(url) or 'unknown'}")
    try:
        editor.fab("SearchFabMyLibrary", count=1)
        print("Fab: signed in")
    except FabError as error:
        print(f"Fab: {error}")


def cmd_sync(args):
    index = load_index()
    if args.offline:
        sync_from_launcher(index)
    else:
        editor = Editor(server_url(find_project(args.project), args.url))
        if args.details is None or not index["items"] or index["source"] != "editor":
            sync_from_editor(index, editor)
    save_index(index)
    print(f"Index: {len(index['items'])} assets from the {index['source']}.")
    if not args.offline and args.details is not None:
        add_details(index, editor, args.details)
        save_index(index)


def cmd_search(args):
    index = load_index()
    project = find_project(args.project)
    team = team_items(project.parent, index) if project and not args.mine else []
    pool = [*index["items"].values(), *folder_items(index), *team]
    if not pool:
        raise FabError("The index is empty. Run `sync` with the editor open, or `sync --offline`.")
    if args.type:
        wanted = set(args.type.split(","))
        pool = [item for item in pool if item.get("listingType") in wanted]
    if args.installable:
        pool = [item for item in pool if item.get("installable")]
    if args.queries:
        found, total = search(pool, args.queries, args.limit)
    else:
        found, total = sorted(pool, key=lambda i: i["title"].lower())[:args.limit], len(pool)
    if args.json:
        print(json.dumps(found, ensure_ascii=False))
        return
    if args.titles:
        for item in found:
            owner = f" [owned by {', '.join(item['ownedBy'])}]" if item.get("ownedBy") else ""
            print(f"{item['listingId'][:8] if not item.get('path') else 'local'} {item['title']}{owner}")
    else:
        print("\n".join(summary(item) for item in found))
    print(f"{len(found)} shown of {total} matches, {len(pool)} assets searched.")


def cmd_show(args):
    index = load_index()
    item = get_item(index, args.id)
    if "detailsAt" not in item or args.refresh:
        try:
            editor = Editor(server_url(find_project(args.project), args.url))
            merge_details(item, editor.fab("GetFabListingDetails", listingId=item["listingId"]))
            save_index(index)
        except FabError as error:
            print(f"(No live details: {error})\nRead them from https://www.fab.com/listings/{item['listingId']} "
                  "with read-page.js, then `learn`.", file=sys.stderr)
    print(json.dumps(item, ensure_ascii=False, indent=1))


def cmd_learn(args):
    """Keeps what read-page.js returned for one or more listings, one JSON object a line."""
    index = load_index()
    text = Path(args.file).read_text("utf-8-sig") if args.file else sys.stdin.read()
    for line in filter(str.strip, text.splitlines()):
        try:
            detail = json.loads(line)
            detail = json.loads(detail) if isinstance(detail, str) else detail
            item = index["items"][detail["listingId"]]
        except (ValueError, TypeError):
            raise FabError(f"Not the JSON read-page.js returns: {line[:80]}")
        except KeyError:
            raise FabError("That listing is not in the user's library index; only owned assets are kept.")
        merge_details(item, detail)
        print(f"Learned: {item['title']}")
    save_index(index)


def cmd_signin(args):
    print(Editor(server_url(find_project(args.project), args.url)).fab("FabSignIn")["message"])


def content_state(project):
    """Path and size of every file an install can add."""
    state = {}
    for name in ("Content", "Plugins"):
        for path in (project.parent / name).rglob("*"):
            try:
                if path.is_file():
                    state[path] = path.stat().st_size
            except OSError:
                pass
    return state


def cmd_install(args):
    index = load_index()
    item = get_item(index, args.id)
    project = find_project(args.project)
    if not project:
        raise FabError("No .uproject here. Run from the project's folder or pass --project.")
    url = server_url(project, args.url)
    editor = Editor(url)
    opened = editor_project(url)
    if opened != project and not args.any_project:
        raise FabError(f"The editor on {url} has {opened or 'an unknown project'} open, not {project}. Nothing was "
                       "installed. Open the right project, or pass --any-project to install into the one that is open.")
    target = opened or project
    options = item.get("installOptions")
    if options is None:   # indexed offline: ask Fab for this one asset
        page = editor.fab("SearchFabMyLibrary", keywords=item["title"], count=24)
        live = next((r for r in page["results"] if r["listingId"] == item["listingId"]), None)
        if not live:
            raise FabError("Fab's library search did not return this asset. Run `sync` and try again.")
        live.pop("thumbnailUrl", None)
        item.update(live)
        save_index(index)
        options = item.get("installOptions")
    if not options:
        raise FabError(f"This editor cannot install it: {item.get('notInstallableReason', 'no install option')}")
    option = options[0]
    if args.format:
        option = next((o for o in options if o["assetFormat"] == args.format), None)
        if not option:
            raise FabError("Formats offered: " + ", ".join(o["assetFormat"] for o in options))
    before = content_state(target)
    arguments = {"listingId": item["listingId"], "title": item["title"], **option}
    if args.file_id:
        arguments["fileId"] = args.file_id
    reply = editor.fab("InstallFabListing", **arguments)
    print(json.dumps(reply, ensure_ascii=False, indent=1))
    if reply.get("status") == "handed-to-editor" and args.wait:
        wait_for_files(target, before, args.wait)


def wait_for_files(project, before, seconds):
    """Waits until new files have appeared and stopped changing for 15 seconds."""
    deadline, last, quiet_since = time.time() + seconds, before, None
    while time.time() < deadline:
        time.sleep(3)
        state = content_state(project)
        if state != last:
            last, quiet_since = state, time.time()
        elif quiet_since and time.time() - quiet_since >= 15:
            break
    new = [path for path in last if before.get(path) != last[path]]
    if not new:
        print(f"No new file after {seconds} s. The download may still be running: look at the editor.")
        return
    folders = {}
    for path in new:
        folder = "/".join(path.relative_to(project.parent).parts[:2])
        count, size = folders.get(folder, (0, 0))
        folders[folder] = (count + 1, size + last[path])
    settled = quiet_since and time.time() - quiet_since >= 15
    print("New files, and nothing written for 15 s:" if settled else "Still arriving when the wait ended:")
    for folder, (count, size) in sorted(folders.items()):
        print(f"  {folder}: {count} files, {size / 1048576:.1f} MB")


def cmd_setup(args):
    project = find_project(args.project)
    if not project:
        raise FabError("No .uproject here. Run from the project's folder or pass --project.")
    root, changes = project.parent, []

    descriptor = json.loads(project.read_text("utf-8-sig"))
    engine = descriptor.get("EngineAssociation", "")
    if re.fullmatch(r"\d+\.\d+", engine) and version_key(engine) < (5, 8):
        raise FabError(f"This project uses Unreal {engine}. Epic's Fab tools need 5.8 or later.")
    plugins = descriptor.setdefault("Plugins", [])
    entry = next((p for p in plugins if p.get("Name") == "ModelContextProtocol"), None)
    if not entry or not entry.get("Enabled"):
        if entry:
            entry["Enabled"] = True
        else:
            plugins.append({"Name": "ModelContextProtocol", "Enabled": True})
        changes.append((project, json.dumps(descriptor, indent="\t", ensure_ascii=False) + "\n",
                        "enable Unreal's ModelContextProtocol plugin"))

    ini = root / "Config/DefaultEditorPerProjectUserSettings.ini"
    text = ini.read_text("utf-8-sig") if ini.exists() else ""
    if "bAutoStartServer" not in text:
        if AUTOSTART_SECTION in text:
            text = text.replace(AUTOSTART_SECTION, AUTOSTART_SECTION + "\nbAutoStartServer=True", 1)
        else:
            text = (text.rstrip() + "\n\n" if text.strip() else "") + AUTOSTART_SECTION + "\nbAutoStartServer=True\n"
        changes.append((ini, text, "start the MCP server with the editor"))

    mcp = root / ".mcp.json"
    config = json.loads(mcp.read_text("utf-8-sig")) if mcp.exists() else {}
    if SERVER_NAME not in config.setdefault("mcpServers", {}):
        config["mcpServers"][SERVER_NAME] = {"type": "http", "url": DEFAULT_URL}
        changes.append((mcp, json.dumps(config, indent="\t") + "\n", "let Claude Code reach the editor's tools"))

    if not changes:
        print(f"{project.name} is already set up.")
        return
    for path, content, why in changes:
        print(f"{'Changed' if args.apply else 'Would change'} {path}: {why}")
        if args.apply:
            if path.exists():
                shutil.copy2(path, path.with_name(path.name + ".fabseeker.bak"))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, "utf-8")
    print("Restart the editor and Claude Code to use it." if args.apply else "Nothing written. Add --apply to do it.")


def cmd_folders(args):
    index = load_index()
    if args.action != "list":
        if not args.path:
            raise FabError("Give the folder's path.")
        path = str(Path(args.path).resolve())
        if args.action == "add":
            if not Path(path).is_dir():
                raise FabError(f"Not a folder: {path}")
            if path not in index["folders"]:
                index["folders"].append(path)
        elif path in index["folders"]:
            index["folders"].remove(path)
        save_index(index)
    for folder in index["folders"]:
        print(folder)
    print(f"{sum(1 for _ in folder_items(index))} packs in {len(index['folders'])} folders.")


def main():
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--project", default=".", help="the .uproject or its folder (default: here)")
    common.add_argument("--url", help="the editor's MCP address (default: from the project's .mcp.json)")
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(required=True, metavar="command")

    def command(name, function, text):
        sub = commands.add_parser(name, parents=[common], help=text)
        sub.set_defaults(run=function)
        return sub

    command("status", cmd_status, "index, editor and sign-in state")
    sub = command("sync", cmd_sync, "read the whole library into the index")
    sub.add_argument("--offline", action="store_true", help="titles only, from the Epic Games Launcher's files")
    sub.add_argument("--details", type=int, nargs="?", const=200, metavar="N",
                     help="add tags and descriptions to N more assets (default 200)")
    sub = command("search", cmd_search, "search the index; several queries widen it")
    sub.add_argument("queries", nargs="*")
    sub.add_argument("--type", help="listing types, comma-separated: 3d-model,material,animation,vfx,audio,ui,...")
    sub.add_argument("--installable", action="store_true", help="only what the editor said it can install")
    sub.add_argument("--mine", action="store_true", help="leave out what only teammates own")
    sub.add_argument("--limit", type=int, default=15)
    sub.add_argument("--titles", action="store_true", help="one short line each")
    sub.add_argument("--json", action="store_true")
    sub = command("show", cmd_show, "everything known about one asset")
    sub.add_argument("id")
    sub.add_argument("--refresh", action="store_true")
    sub = command("learn", cmd_learn, "keep details read from a Fab page (JSON lines on stdin or in a file)")
    sub.add_argument("file", nargs="?")
    command("signin", cmd_signin, "open Epic's sign-in page in the browser")
    sub = command("install", cmd_install, "download an owned asset into the open project")
    sub.add_argument("id")
    sub.add_argument("--format", help="one of the asset's formats (default: the first offered)")
    sub.add_argument("--file-id", help="a fileId from a choose-file answer")
    sub.add_argument("--wait", type=int, default=0, metavar="S", help="watch the project up to S seconds")
    sub.add_argument("--any-project", action="store_true", help="install even if another project is open")
    sub = command("setup", cmd_setup, "prepare a project (shows the changes; --apply writes them)")
    sub.add_argument("--apply", action="store_true")
    sub = command("folders", cmd_folders, "also search folders of packs on disk")
    sub.add_argument("action", choices=("list", "add", "remove"))
    sub.add_argument("path", nargs="?")

    args = parser.parse_args()
    try:
        args.run(args)
    except FabError as error:
        sys.exit(f"Error: {error}")


if __name__ == "__main__":
    main()
