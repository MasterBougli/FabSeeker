#!/usr/bin/env python3
"""FabSeeker: search the user's own Fab library and install from it into an Unreal project.

Fab is reached only through Unreal Engine 5.8's own Fab tools, served by the running editor on
127.0.0.1. The editor holds the Fab sign-in; this script never sees a password, cookie or token.
"""
import argparse
import base64
import datetime
import hashlib
import html
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.request
from pathlib import Path

HOME = Path(os.environ.get("FABSEEKER_HOME") or Path.home() / ".fabseeker")
INDEX = HOME / "index.json"
LAUNCHER = Path(os.environ.get("LOCALAPPDATA", "")) / "com.epicgames.eglv2"
DEFAULT_URL = "http://127.0.0.1:8000/mcp"
SERVER_NAME = "unreal-mcp"
TEAM = "FabTeam"
TOOLSET = "FabToolset.FabToolset"
STOPWORDS = set("a an and by for from in of on or the to with".split())
LOW_SPACE_GB = float(os.environ.get("FABSEEKER_LOW_SPACE_GB", 20))
QUIET_SECONDS = float(os.environ.get("FABSEEKER_QUIET", 30))   # no file written for this long: the import is over
PAUSE = float(os.environ.get("FABSEEKER_PAUSE", 0.3))   # seconds between requests, to go easy on Fab
DETAILS = ("title", "seller", "listingType", "category", "tags", "description", "rating", "ratingCount",
           "assetFormats", "engineVersions", "licenseSlugs", "publishedAt", "fabUrl", "images", "isMature")
AUTOSTART_SECTION = "[/Script/ModelContextProtocolEngine.ModelContextProtocolSettings]"


IMAGE_SERVER = os.environ.get("FABSEEKER_IMAGE_SERVER", "https://media.fab.com/")
IMAGE_TYPES = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}
MAX_IMAGE = 5 * 1024 * 1024
SHEET = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>FabSeeker</title><style>
:root { color-scheme: light dark }
body { font: 15px/1.4 system-ui, sans-serif; margin: 24px; display: grid; gap: 24px;
       grid-template-columns: repeat(auto-fill, minmax(300px, 1fr)) }
img { width: 100%; aspect-ratio: 16 / 9; object-fit: cover; border-radius: 6px; display: block; margin-bottom: 6px }
h2 { font-size: 17px; margin: 8px 0 2px } p { margin: 0; opacity: .7 } a { color: inherit }
</style></head><body>
CARDS
</body></html>
"""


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
        index = json.loads(INDEX.read_text("utf-8"))
        index.pop("folders", None)   # version 0.1 also searched folders that are not from Fab
        return index
    except FileNotFoundError:
        return {"items": {}, "syncedAt": None, "source": None}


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
    before, index["items"] = index["items"], dict(seen)
    index["syncedAt"], index["source"] = now(), "editor"
    try:
        sync_from_launcher(index)
    except FabError:
        return   # no Launcher here
    for key in index["items"].keys() - seen.keys():   # the editor leaves out some that the Launcher does list
        index["items"][key] = {**before.get(key, {}), **index["items"][key], "launcherOnly": True}


def sync_from_launcher(index):
    """Titles and ids the Epic Games Launcher keeps on disk. No editor or connection needed."""
    walk = LAUNCHER / "fab/detect-cache/library-walk.json"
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
    failures = done = withdrawn = 0
    for number, item in enumerate(todo, 1):
        try:
            merge_details(item, editor.fab("GetFabListingDetails", listingId=item["listingId"]))
            failures, done = 0, done + 1
        except FabError as error:
            if "no such listing" in str(error).lower():
                item["detailsAt"] = now()   # no longer public: asking again would not help
                withdrawn += 1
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
    print(f"Details added to {done} assets; {left} still to read.")
    if withdrawn:
        print(f"{withdrawn} others are no longer on Fab's site, so there is no description to read. They stay yours.")


def readable(description):
    """The text of a description, which the editor gives as HTML."""
    text = html.unescape(re.sub(r"</?[A-Za-z][^<>]*>", " ", re.sub(r"(?i)<br\s*/?>|</(?:p|li|h\d|div)>", "\n", description)))
    lines = (" ".join(line.split()) for line in text.replace("\ufffd", " ").splitlines())
    return "\n".join(line for line in lines if line)


def merge_details(item, detail):
    for key in DETAILS:
        if key == "engineVersions" and "installOptions" in item:
            continue   # the editor listed every version; a page only gives the ends of each range
        if detail.get(key):
            item[key] = readable(detail[key]) if key == "description" else detail[key]
    item["detailsAt"] = now()


def downloaded(index):
    """Assets of the library that the Epic Games Launcher has on this computer, with their folder."""
    found = {}
    try:
        lines = (LAUNCHER / "fab.jsonl").read_text("utf-8").splitlines()
    except OSError:
        return found
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        for copy in entry.get("downloads") or []:
            if entry.get("uid") in index["items"] and copy.get("complete") and Path(copy["path"]).is_dir():
                found[entry["uid"]] = copy["path"]
    return found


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
        if len(term) > 3 and any(word.startswith(term) for word in field):
            return 0.6
        # "longsword" for "sword". Shorter terms end too many other words: "cape" and "landscape".
        return 0.5 if len(term) > 4 and any(word.endswith(term) for word in field) else 0.0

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
    if item.get("launcherOnly"):
        lines.append("    ONLY IN THE LAUNCHER: Unreal's Fab tools do not list it; the user adds it from the Epic Games Launcher")
    if item.get("downloaded"):
        lines.append(f"    already on this computer: {item['downloaded']}")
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
    print(f"On this computer: {len(downloaded(index))} of them, downloaded by the Epic Games Launcher")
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
    here = downloaded(index)
    pool = [*({**item, "downloaded": here[key]} if key in here else item for key, item in index["items"].items()), *team]
    if not index["items"] and not team:
        raise FabError("The index is empty. Run `sync` with the editor open, or `sync --offline`.")
    if args.type:
        wanted = set(args.type.split(","))
        pool = [item for item in pool if item.get("listingType") in wanted]
    if args.downloaded:
        pool = [item for item in pool if item.get("downloaded")]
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
            print(f"{item['listingId'][:8]} {item['title']}{owner}{' [on this computer]' if item.get('downloaded') else ''}")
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


def fetch_image(url):
    """An image from Fab's own image server, kept on disk. Returns its path, or None."""
    name = HOME / "images" / hashlib.sha256(url.encode()).hexdigest()[:20]
    for suffix in IMAGE_TYPES.values():
        if name.with_suffix(suffix).exists():
            return name.with_suffix(suffix)
    if not url.startswith(IMAGE_SERVER):
        return None
    try:
        # The server turns away Python's default name.
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "FabSeeker"}), timeout=30) as response:
            suffix = IMAGE_TYPES.get(response.headers.get_content_type())
            data = response.read(MAX_IMAGE + 1)
            if not suffix or len(data) > MAX_IMAGE or not response.url.startswith(IMAGE_SERVER):
                return None
    except OSError:
        return None
    name.parent.mkdir(parents=True, exist_ok=True)
    name.with_suffix(suffix).write_bytes(data)
    return name.with_suffix(suffix)


def cmd_preview(args):
    """Puts the assets' pictures on disk for Claude to look at, and on one page for the user."""
    index, cards, missing = load_index(), [], []
    for listing_id in args.ids:
        item = get_item(index, listing_id)
        paths = [path for url in (item.get("images") or [])[:args.images] if (path := fetch_image(url))]
        if not paths:
            missing.append(item)
            continue
        print(f"{item['title']}{' (18+, blurred)' if item.get('isMature') else ''}")
        print("\n".join(f"    {path}" for path in paths))
        pictures = "".join(
            f'<img alt="" src="data:{next(t for t, x in IMAGE_TYPES.items() if x == path.suffix)};base64,'
            f'{base64.b64encode(path.read_bytes()).decode()}">' for path in paths)
        versions = sorted(item.get("engineVersions") or [], key=version_key)
        facts = [item.get("seller"), f"Unreal {versions[0][3:]} – {versions[-1][3:]}" if versions else None,
                 f"{item['rating']:.1f} ★ ({item.get('ratingCount', 0)})" if item.get("rating") else None]
        url = item.get("fabUrl") or f"https://www.fab.com/listings/{item['listingId']}"
        cards.append(f'<article>{pictures}<h2><a href="{html.escape(url)}">{html.escape(item["title"])}</a></h2>'
                     f'<p>{html.escape(" · ".join(fact for fact in facts if fact))}</p></article>')
    if missing:
        print("No picture known yet. Read these pages with read-page.js, then `learn`:")
        for item in missing:
            print(f"    https://www.fab.com/listings/{item['listingId']}  {item['title']}")
    if cards:
        sheet = HOME / "preview.html"
        sheet.write_text(SHEET.replace("CARDS", "\n".join(cards)), "utf-8")
        print(f"Page for the user: {sheet}")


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
            raise FabError("Unreal's Fab tools do not list this asset. If the Epic Games Launcher does, the user can add "
                           "it to the project from there.")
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
    check_space(target, args.low_disk)
    before = content_state(target)
    arguments = {"listingId": item["listingId"], "title": item["title"], **option}
    if args.file_id:
        arguments["fileId"] = args.file_id
    reply = editor.fab("InstallFabListing", **arguments)
    print(json.dumps(reply, ensure_ascii=False, indent=1))
    if reply.get("status") == "handed-to-editor":
        folder = wait_for_files(target, before, args.wait, item["listingId"]) if args.wait else None
        write_card(target, item["listingId"], folder, args.why)


def editor_settings(project):
    """The project's per-user editor settings, where Fab's plugin keeps its own."""
    path = project.parent / "Saved/Config/WindowsEditor/EditorPerProjectUserSettings.ini"
    try:
        data = path.read_bytes()
    except OSError:
        return ""
    return data.decode("utf-16" if data[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8", "replace")


def check_space(project, accept_low):
    """Fab gives no download size, so this can only refuse to start on a disk that is nearly full."""
    cache = re.search(r'CacheDirectoryPath=\(Path="([^"]+)"', editor_settings(project))
    places = {"the project": project.parent, "Fab's download cache": Path(cache.group(1) if cache else tempfile.gettempdir())}
    for name, place in places.items():
        while not place.exists() and place != place.parent:
            place = place.parent
        free = shutil.disk_usage(place).free / 1024 ** 3
        print(f"Free space for {name} ({place.anchor}): {free:.0f} GB")
        if free < LOW_SPACE_GB and not accept_low:
            raise FabError(f"Less than {LOW_SPACE_GB:g} GB free for {name}. Packs can be larger than that. Nothing was "
                           "installed; free some space, or pass --low-disk to go on.")


def recorded_folder(project, listing_id):
    """Where Fab's plugin noted that it put a listing, as Content/X. It notes it once the import is done."""
    found = re.search(r'"/Game/([^"]+)"\s*,\s*"' + re.escape(listing_id) + '"', editor_settings(project))
    return f"Content/{found.group(1)}" if found else None


def wait_for_files(project, before, seconds, listing_id):
    """Waits for the import to end, reports what arrived, and returns the asset's folder when it is certain."""
    deadline, last, quiet_since, pause = time.time() + seconds, before, None, 3
    known = recorded_folder(project, listing_id)
    done = False
    while time.time() < deadline and not done:
        time.sleep(pause)
        started = time.time()
        state = content_state(project)
        pause = max(3, 5 * (time.time() - started))   # a large project takes long to read: do so less often
        if state != last:
            last, quiet_since = state, time.time()
        elif quiet_since:
            recorded = recorded_folder(project, listing_id)
            done = time.time() - quiet_since >= (3 if recorded and recorded != known else QUIET_SECONDS)
    new = [path for path in last if before.get(path) != last[path]]
    if not new:
        print(f"No new file after {seconds} s. The download may still be running: look at the editor.")
        return None
    folders = {}
    for path in new:
        folder = "/".join(path.relative_to(project.parent).parts[:2])
        count, size = folders.get(folder, (0, 0))
        folders[folder] = (count + 1, size + last[path])
    print("Arrived:" if done else "Still arriving when the wait ended:")
    for folder, (count, size) in sorted(folders.items()):
        print(f"  {folder}: {count} files, {size / 1048576:.1f} MB")
    if not done:
        return None
    folder = recorded_folder(project, listing_id) or (next(iter(folders)) if len(folders) == 1 else None)
    return folder if folder and (project.parent / folder).is_dir() else None


def write_card(project, listing_id, folder, why):
    """In a project with FabTeam, notes the new asset there. team.py does it, as if called by hand."""
    if not (project.parent / TEAM).is_dir():
        return
    command = ["use", listing_id, "--folder", folder or "Content/<its folder>", "--project", str(project)]
    if why:
        command += ["--why", why]
    if folder:
        done = subprocess.run([sys.executable, str(Path(__file__).with_name("team.py")), *command],
                              capture_output=True, encoding="utf-8")
        print((done.stdout + done.stderr).strip())
        if done.returncode == 0:
            return
    print("No team card was written. Once the asset is in place, run: team.py "
          + " ".join(f'"{part}"' if " " in part else part for part in command))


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


def main():
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", line_buffering=True)   # seen at once when run in the background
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
    sub.add_argument("--downloaded", action="store_true", help="only what is already on this computer")
    sub.add_argument("--mine", action="store_true", help="leave out what only teammates own")
    sub.add_argument("--limit", type=int, default=15)
    sub.add_argument("--titles", action="store_true", help="one short line each")
    sub.add_argument("--json", action="store_true")
    sub = command("show", cmd_show, "everything known about one asset")
    sub.add_argument("id")
    sub.add_argument("--refresh", action="store_true")
    sub = command("learn", cmd_learn, "keep details read from a Fab page (JSON lines on stdin or in a file)")
    sub.add_argument("file", nargs="?")
    sub = command("preview", cmd_preview, "pictures of assets, to compare them by eye")
    sub.add_argument("ids", nargs="+")
    sub.add_argument("--images", type=int, default=1, metavar="N", help="pictures for each asset, up to 4 (default 1)")
    command("signin", cmd_signin, "open Epic's sign-in page in the browser")
    sub = command("install", cmd_install, "download an owned asset into the open project")
    sub.add_argument("id")
    sub.add_argument("--format", help="one of the asset's formats (default: the first offered)")
    sub.add_argument("--file-id", help="a fileId from a choose-file answer")
    sub.add_argument("--why", help="what it is for, kept on the team's card")
    sub.add_argument("--wait", type=int, default=1800, metavar="S",
                     help="watch the project up to S seconds (default 1800; 0 returns at once)")
    sub.add_argument("--low-disk", action="store_true", help="install even when the disk is nearly full")
    sub.add_argument("--any-project", action="store_true", help="install even if another project is open")
    sub = command("setup", cmd_setup, "prepare a project (shows the changes; --apply writes them)")
    sub.add_argument("--apply", action="store_true")

    args = parser.parse_args()
    try:
        args.run(args)
    except FabError as error:
        sys.exit(f"Error: {error}")


if __name__ == "__main__":
    main()
