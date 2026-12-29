#!/usr/bin/env python3
"""Generate changelog.md against a base ref (default: latest CHANGELOG_REMOTE release/* tag)."""
from __future__ import annotations

import os
import re
import subprocess
import sys
import tomllib
from collections import defaultdict
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML

REPO = Path.cwd()
PLATFORM = "modrinth"
BASE_DEFAULT = "bb754d4"
FILE_LIST = "file_list.yml"
SECTIONS = ("enabled_files", "disabled_files", "resource_files")
ID_KEYS = ("mr_slug", "cf_slug", "name")


def git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=REPO, capture_output=True, text=True, encoding="utf-8").stdout


def read_blobs(specs: list[str]) -> dict[str, bytes]:
    if not specs:
        return {}
    proc = subprocess.run(
        ["git", "cat-file", "--batch"],
        cwd=REPO,
        input=("\n".join(specs) + "\n").encode("utf-8"),
        capture_output=True,
    )
    buf, pos, blobs = proc.stdout, 0, {}
    for spec in specs:
        nl = buf.find(b"\n", pos)
        if nl == -1:
            break
        header, pos = buf[pos:nl].decode("utf-8", "replace"), nl + 1
        if header.endswith(" missing"):
            continue
        size = int(header.split()[2])
        blobs[spec], pos = buf[pos : pos + size], pos + size + 1
    return blobs


def resolve_base() -> str:
    if len(sys.argv) > 1:
        return sys.argv[1]
    remote = os.environ.get("CHANGELOG_REMOTE", "origin")
    tags = [
        (parts[1].removeprefix("refs/tags/"), parts[0])
        for line in git("ls-remote", "--tags", remote, "release/*").splitlines()
        if len(parts := line.split()) >= 2 and not parts[1].endswith("^{}")
    ]
    if not tags:
        return BASE_DEFAULT
    return max(tags, key=lambda t: tuple(map(int, re.findall(r"\d+", t[0]))))[1]


def try_toml(src: bytes | Path | None) -> dict[str, Any]:
    if not src:
        return {}
    try:
        raw = src.read_text("utf-8") if isinstance(src, Path) else src.decode("utf-8")
        return tomllib.loads(raw)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return {}


def norm(s: str) -> str:
    return re.sub(r"[\s_-]+", "-", s.strip().lower())


def ver_key(v: str) -> tuple[tuple[int, int | str], ...]:
    return tuple((0, int(p)) if p.isdigit() else (1, p) for p in re.split(r"(\d+)", v) if p)


def parse_file_list(raw: bytes | None) -> list[tuple[set[str], str, str]]:
    if not raw:
        return []
    data = YAML(typ="safe").load(raw.decode("utf-8")) or {}
    return [
        (ids, str(e.get("mr_slug") or e.get("name") or e.get("cf_slug")), str(e.get("name") or e.get("mr_slug") or e.get("cf_slug")))
        for sec in SECTIONS
        for e in data.get(sec) or []
        if isinstance(e, dict) and (ids := {norm(str(e[k])) for k in ID_KEYS if e.get(k)})
    ]


def fingerprint(data: dict[str, Any]) -> tuple[Any, ...]:
    dl, mr = data.get("download") or {}, (data.get("update") or {}).get("modrinth") or {}
    return (data.get("filename"), dl.get("url"), dl.get("hash"), mr.get("version"))


def main() -> None:
    base = resolve_base()

    # Discover current packs and mod files on disk.
    curr_mc = {
        d.name: str(pack.get("versions", {}).get("minecraft", d.name))
        for d in (REPO / PLATFORM).iterdir()
        if d.is_dir() and (pack := try_toml(d / "pack.toml"))
    }
    folders = sorted(curr_mc, key=lambda f: ver_key(curr_mc[f]))
    order = {f: i for i, f in enumerate(folders)}

    curr_mods: dict[str, tuple[str, str, dict[str, Any]]] = {}
    names: dict[tuple[str, str], str] = {}
    for folder in folders:
        mods_dir = REPO / PLATFORM / folder / "mods"
        for p in sorted(mods_dir.glob("*.pw.toml")) if mods_dir.exists() else ():
            if data := try_toml(p):
                slug = p.name.removesuffix(".pw.toml")
                curr_mods[p.relative_to(REPO).as_posix()] = (folder, slug, data)
                if data.get("name"):
                    names[(folder, slug)] = str(data["name"])

    def mod_name(slug: str, search: list[str], fallback: str | None = None) -> str:
        return next((names[(f, slug)] for f in search if (f, slug) in names), None) or fallback or slug.replace("-", " ").replace("_", " ").title()

    # Load base file_list.yml, pack.toml files, and shared mod files in one git call.
    base_packs, base_mods = {}, set()
    for rel in git("ls-tree", "-r", "--name-only", base, PLATFORM).splitlines():
        parts = Path(rel).parts
        if len(parts) == 3 and parts[2] == "pack.toml":
            base_packs[parts[1]] = rel
        elif len(parts) == 4 and parts[2] == "mods" and parts[3].endswith(".pw.toml"):
            base_mods.add(rel)

    specs = [f"{base}:{FILE_LIST}", *(f"{base}:{r}" for r in base_packs.values()), *(f"{base}:{r}" for r in sorted(base_mods & curr_mods.keys()))]
    blobs = read_blobs(specs)
    base_mc = {f: str(p.get("versions", {}).get("minecraft", f)) for f, r in base_packs.items() if (p := try_toml(blobs.get(f"{base}:{r}")))}

    base_entries = parse_file_list(blobs.get(f"{base}:{FILE_LIST}"))
    curr_entries = parse_file_list((REPO / FILE_LIST).read_bytes() if (REPO / FILE_LIST).exists() else None)
    base_all_ids = {i for ids, _, _ in base_entries for i in ids}
    curr_all_ids = {i for ids, _, _ in curr_entries for i in ids}
    added_entries = [e for e in curr_entries if e[0].isdisjoint(base_all_ids)]
    removed_entries = [e for e in base_entries if e[0].isdisjoint(curr_all_ids)]
    added_ids = {i for ids, _, _ in added_entries for i in ids}

    news_folders = {f for f in folders if base_mc.get(f) != curr_mc[f]}
    newly_compat: dict[str, list[str]] = defaultdict(list)
    mod_folders: dict[str, set[str]] = defaultdict(set)
    for rel, (folder, slug, data) in curr_mods.items():
        if folder in news_folders or norm(slug) in added_ids or norm(names.get((folder, slug), "")) in added_ids:
            continue
        if rel not in base_mods:
            newly_compat[folder].append(slug)
        elif fingerprint(data) != fingerprint(try_toml(blobs.get(f"{base}:{rel}"))):
            mod_folders[slug].add(folder)

    updates: dict[tuple[int, int], list[str]] = defaultdict(list)
    for slug, fs in mod_folders.items():
        idxs = [order[f] for f in fs]
        updates[(min(idxs), max(idxs))].append(slug)

    out = ["## News", ""]
    out += [f"- Added {curr_mc[f]}" for f in folders if f in news_folders]
    out += [f"- Added {n}" for n in sorted({mod_name(s, folders, d) for _, s, d in added_entries}, key=str.lower)]
    if newly_compat:
        out.append("- Added newly compatible mods to:")
        for f in sorted(newly_compat, key=order.__getitem__):
            out.append(f"  - {curr_mc[f]}:")
            out += [f"    - {mod_name(s, [f])}" for s in sorted(set(newly_compat[f]), key=lambda s: mod_name(s, [f]).lower())]

    out += ["", "## Changes", ""]
    out += [f"- Removed {base_mc[f]}" for f in sorted(base_mc, key=lambda f: ver_key(base_mc[f])) if f not in curr_mc]
    out += [f"- Removed {n}" for n in sorted({mod_name(s, folders, d) for _, s, d in removed_entries}, key=str.lower)]

    out += ["", "## Updates", ""]
    for start, end in sorted(updates, key=lambda k: (-(k[1] - k[0]), k[0], k[1])):
        rng = folders[start : end + 1]
        a, b = curr_mc[rng[0]], curr_mc[rng[-1]]
        out.append(f"- {a}-{b}:" if a != b else f"- {a}:")
        out += [f"  - {mod_name(s, rng)}" for s in sorted(updates[(start, end)], key=lambda s: mod_name(s, rng).lower())]

    with (REPO / "changelog.md").open("w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(out) + "\n")


if __name__ == "__main__":
    main()
