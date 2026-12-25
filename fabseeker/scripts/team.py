#!/usr/bin/env python3
"""FabTeam: who owns which Fab asset, and which ones an Unreal project uses, kept in the project's repository.

FabTeam/members/<name>.json   what one member owns, written by that member only
FabTeam/assets/<asset>.json   one asset the project uses

One file per member and per asset, so that two people's changes do not meet in the same file.
This script only writes files: it never commits, pushes or installs.
"""
import argparse
import json
import subprocess
import sys
import uuid
from pathlib import Path

sys.dont_write_bytecode = True   # keep the plugin's folder clean
import fab  # noqa: E402
from fab import FabError  # noqa: E402

SHARED = ("listingId", "title", "listingType", "distributionMethod", "tags", "engineVersions", "licenses",
          "licenseSlugs", "fabUrl")
# Licences whose terms let one owner share the files with the people working on the same project.
SHAREABLE = ("personal", "professional", "personnelle", "professionnelle", "standard", "cc-0", "cc0", "cc-by", "cc by")
LFS_POINTER = b"version https://git-lfs"


def slug(text):
    return "-".join(fab.re.findall(r"[a-z0-9]+", fab.plain(text)))[:60] or "x"


def write_json(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as file:   # the same bytes on every system, for Git
        file.write(text)


def git(root, *arguments):
    """git's output lines, or None where there is no git or no repository."""
    try:
        done = subprocess.run(["git", "-C", str(root), *arguments], capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return done.stdout.decode("utf-8", "replace").splitlines() if done.returncode in (0, 1) else None


def need_project(args):
    project = fab.find_project(args.project)
    if not project:
        raise FabError("No .uproject here. Run from the project's folder or pass --project.")
    return project.parent


# ---------------------------------------------------------------- members' lists

def cmd_share(args):
    root, index = need_project(args), fab.load_index()
    if not index["items"]:
        raise FabError("Your index is empty. Run `fab.py sync` first.")
    name = (args.name or index.get("member") or "".join(git(root, "config", "user.name") or [])).strip()
    if not name:
        raise FabError("Give your name with --name.")
    index["member"] = name
    index.setdefault("memberId", uuid.uuid4().hex)
    path = root / fab.TEAM / "members" / f"{slug(name)}.json"
    if path.exists() and not args.replace:
        old = fab.read_json(path) or {}
        if old.get("memberId") != index["memberId"]:
            raise FabError(f"{path.name} was written by someone else, or by you on another computer. Take another "
                           "--name, or pass --replace if that list is yours.")
    assets = [{key: item[key] for key in SHARED if item.get(key)} for item in index["items"].values()]
    assets.sort(key=lambda asset: (asset["title"].lower(), asset["listingId"]))
    # One asset a line: a new purchase is then a one-line change in the history.
    lines = ",\n".join(json.dumps(asset, ensure_ascii=False) for asset in assets)
    head = json.dumps({"member": name, "memberId": index["memberId"]}, ensure_ascii=False)[:-1]
    write_json(path, f'{head}, "assets": [\n{lines}\n]}}\n')
    fab.save_index(index)
    print(f"Wrote {len(assets)} assets to {path}. The others see it once you commit and push it.")
    if git(root, "check-ignore", str(path)):
        print("Warning: .gitignore leaves this file out, so nobody else would receive it.")


def cmd_unshare(args):
    root, index = need_project(args), fab.load_index()
    for path, member in fab.team_members(root)[0]:
        if member.get("memberId") == index.get("memberId"):
            path.unlink()
            print(f"Deleted {path}. It stays in the Git history if it was ever committed.")
            return
    print("You share no list in this project.")


# ---------------------------------------------------------------- cards of the assets in use

def kind_of(asset):
    """content, plugin, or unknown. Only a plugin is licensed per person."""
    if asset.get("distributionMethod"):
        return "plugin" if asset["distributionMethod"] == "code_plugin" else "content"
    if not asset.get("listingType"):
        return "unknown"
    return "plugin" if asset["listingType"] == "tool-and-plugin" else "content"


def licence_of(asset):
    """The licences held, when Fab's library said so. What a page offers today is not what was bought."""
    held = [licence if isinstance(licence, str) else licence.get("name", "") for licence in asset.get("licenses") or []]
    clear = bool(held) and all(any(word in name.lower() for word in SHAREABLE) and "reference" not in name.lower()
                               for name in held)
    if not held and asset.get("licenseSlugs"):
        clear = all(name in ("cc-0", "cc-by") for name in asset["licenseSlugs"])
        held = [f"offered as {name}" for name in asset["licenseSlugs"]]
    return held, clear


def read_cards(root):
    """The cards, and the files that cannot be read (a merge conflict left in one, for example)."""
    cards, broken = [], []
    for path in sorted((root / fab.TEAM / "assets").glob("*.json")):
        card = fab.read_json(path)
        if isinstance(card, dict) and card.get("listingId") and card.get("title"):
            cards.append((path, card))
        else:
            broken.append(path)
    return cards, broken


def inside(root, folder):
    """The folder as a path under Content or Plugins; None for anything else, such as ../elsewhere."""
    path = (root / folder).resolve()
    for name in ("Content", "Plugins"):
        base = (root / name).resolve()
        if base in path.parents:
            return path
    return None


def cmd_use(args):
    root, index = need_project(args), fab.load_index()
    pool = {"items": {**{item["listingId"]: item for item in fab.team_items(root, index)}, **index["items"]}}
    asset = fab.get_item(pool, args.id)
    me = index.get("member") or "".join(git(root, "config", "user.name") or []).strip()   # as `share` would
    path = root / fab.TEAM / "assets" / f"{slug(asset['title'])}-{asset['listingId'][:8]}.json"
    old = (fab.read_json(path) or {}) if path.exists() else {}
    owner = args.owner or old.get("owner") or (asset.get("ownedBy") or [me])[0]
    if not owner:
        raise FabError("Say whose copy it is with --owner, or run `team.py share` first.")
    folder = args.folder or old.get("folder")
    if not folder:
        raise FabError("Say where it is with --folder, for example --folder Content/MedievalVillage.")
    place = inside(root, folder)
    if not place or not place.is_dir():
        raise FabError(f"No folder {folder} under this project's Content or Plugins.")
    held, clear = licence_of(asset)
    card = {
        "listingId": asset["listingId"], "title": asset["title"],
        "fabUrl": asset.get("fabUrl") or f"https://www.fab.com/listings/{asset['listingId']}",
        "kind": args.kind or (kind_of(asset) if kind_of(asset) != "unknown" else old.get("kind", "unknown")),
        "folder": place.relative_to(root.resolve()).as_posix(),
        "owner": owner,
        "licences": held or old.get("licences", []),
        "licenceClear": bool(args.licence_ok or clear or old.get("licenceClear")),
        "coveredMembers": sorted({*old.get("coveredMembers", []), *split(args.covers)}),
        "version": args.version or asset.get("publishedAt") or old.get("version"),
        "why": args.why or old.get("why"),
        "addedBy": old.get("addedBy") or me or owner, "addedAt": old.get("addedAt") or fab.now()[:10],
    }
    write_json(path, json.dumps(card, ensure_ascii=False, indent=2) + "\n")
    print(f"{'Updated' if old else 'Wrote'} {path}")


def split(names):
    return [name.strip() for name in (names or "").split(",") if name.strip()]


def cmd_unuse(args):
    root = need_project(args)
    found = [path for path, card in read_cards(root)[0] if card["listingId"].startswith(args.id) and len(args.id) >= 8]
    if len(found) != 1:
        raise FabError(f"{'No card' if not found else 'Several cards'} for id {args.id}.")
    found[0].unlink()
    print(f"Deleted the card {found[0].name}. The asset's own files were left where they are.")


# ---------------------------------------------------------------- what is missing

def files_state(root, folder):
    """here, missing, or pointers: Git LFS stand-ins whose real files were not downloaded."""
    place = inside(root, folder)
    if not place or not place.is_dir():
        return "missing"
    files = [path for path in place.rglob("*") if path.suffix.lower() in (".uasset", ".umap", ".uplugin")]
    if not files:
        return "missing"
    for path in files:
        if path.stat().st_size < 1024 and path.read_bytes().startswith(LFS_POINTER):
            return "pointers"
    return "here"


def cmd_check(args):
    root, index = need_project(args), fab.load_index()
    members, broken_members = fab.team_members(root)
    cards, broken_cards = read_cards(root)
    owners = {}
    for _, member in members:
        for asset in member["assets"]:
            owners.setdefault(asset["listingId"], []).append(member["member"])
    names = [member["member"] for _, member in members]
    me = next((m["member"] for _, m in members if m.get("memberId") == index.get("memberId")), None)
    in_git = git(root, "rev-parse", "--is-inside-work-tree") == ["true"]

    todo = {"you": [], "team": [], "licence": []}
    for _, card in cards:
        title, folder = card["title"], str(card.get("folder", ""))
        having = set(owners.get(card["listingId"], []))
        if card["listingId"] in index["items"]:
            having.add(me or "you")
        holder = " or ".join(sorted(having)) or card.get("owner") or "nobody known"

        state = files_state(root, folder)
        if state == "pointers":
            todo["you"].append(f"{title}: only Git LFS pointers in {folder}. Run `git lfs pull`.")
        elif state == "missing" and card.get("kind") == "plugin":
            todo["you"].append(f"{title}: not in {folder}. {'Install it' if (me or 'you') in having else 'You need your own licence'}: "
                               f"{card.get('fabUrl')}")
        elif state == "missing":
            todo["you"].append(f"{title}: not in {folder}. Pull the repository; if it is not there, {holder} has to add it.")
        elif in_git and card.get("kind") != "plugin" and not git(root, "ls-files", "--", folder):
            todo["team"].append(f"{title}: {folder} is not in Git, so the others cannot get it.")

        if not having:
            todo["team"].append(f"{title}: no shared list shows who owns it (the card says {card.get('owner')}).")
        if card.get("kind") == "plugin":
            people = names if me else [*names, index.get("member") or "you"]
            without = [name for name in people if name not in having and name not in card.get("coveredMembers", [])
                       and name != card.get("owner")]
            if without:
                todo["licence"].append(f"{title} is a code plugin, licensed per user. No licence seen for: "
                                       f"{', '.join(without)}.")
        elif card.get("kind") == "unknown":
            todo["licence"].append(f"{title}: not known whether it is a code plugin, which is licensed per user.")
        if not card.get("licenceClear"):
            todo["licence"].append(f"{title}: licence to check before sharing the files "
                                   f"({', '.join(card.get('licences') or []) or 'not known'}).")

    if args.json:
        print(json.dumps({"me": me, "members": names, "assets": len(cards), **todo,
                          "unreadable": [str(p) for p in broken_members + broken_cards]}, ensure_ascii=False, indent=1))
        return
    print(f"{len(cards)} assets in use, {len(names)} members share a list: {', '.join(names) or 'nobody yet'}")
    if not me:
        print("You share no list here, so the others cannot see what you own.")
    for path in broken_members + broken_cards:
        print(f"Unreadable, perhaps a merge conflict: {path}")
    for key, heading in (("you", "Missing for you"), ("team", "Missing for the team"), ("licence", "Licences to check")):
        if todo[key]:
            print(f"\n{heading}:")
            print("\n".join(f"  - {line}" for line in todo[key]))
    if cards and not any(todo.values()):
        print("Nothing is missing.")


def main():
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--project", default=".", help="the .uproject or its folder (default: here)")
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(required=True, metavar="command")

    def command(name, function, text):
        sub = commands.add_parser(name, parents=[common], help=text)
        sub.set_defaults(run=function)
        return sub

    sub = command("share", cmd_share, "write the list of what you own into the project")
    sub.add_argument("--name", help="your name for the team (default: the last one used, then Git's)")
    sub.add_argument("--replace", action="store_true", help="the list under this name is yours, from another computer")
    command("unshare", cmd_unshare, "delete your list from the project")
    sub = command("use", cmd_use, "write or update the card of an asset the project uses")
    sub.add_argument("id")
    sub.add_argument("--folder", help="where it is, such as Content/MedievalVillage")
    sub.add_argument("--why", help="what it is for")
    sub.add_argument("--owner", help="whose copy it is (default: the member who owns it)")
    sub.add_argument("--version", help="its version (default: the date of the seller's last update)")
    sub.add_argument("--kind", choices=("content", "plugin"))
    sub.add_argument("--covers", help="plugin: members with a paid seat, comma-separated")
    sub.add_argument("--licence-ok", action="store_true", help="someone read the licence and it allows sharing")
    sub = command("unuse", cmd_unuse, "delete an asset's card, not its files")
    sub.add_argument("id")
    sub = command("check", cmd_check, "what is missing, for you and for the team")
    sub.add_argument("--json", action="store_true")

    args = parser.parse_args()
    try:
        args.run(args)
    except FabError as error:
        sys.exit(f"Error: {error}")


if __name__ == "__main__":
    main()
