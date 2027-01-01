"""Index markdown notes into viewer/graph-data.js.

Usage:  python build.py [notes_folder]      (default: ./notes)

A node's id is always its index in GRAPH.nodes. Two notes are linked when one
mentions the other's title, one [[wikilinks]] to the other, or both wikilink to
the same page that has no note of its own.
"""
import json
import os
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
NOTES_DIR = ROOT / "notes"
OUTPUT = ROOT / "viewer" / "graph-data.js"
EXCERPT_CHARS = 700
MIN_TITLE_CHARS = 4  # shorter titles would match ordinary words everywhere

WIKILINK = re.compile(r"\[\[([^\]|#]+)(?:#[^\]|]*)?(?:\|([^\]]*))?\]\]")


def normalise(text):
    """Lowercase words separated by single spaces, so 'Cold-Brew' == 'cold brew'."""
    return " ".join(re.findall(r"\w+", text.lower()))


def read_note(path):
    """Return the note's text without a BOM or YAML front matter."""
    text = path.read_text(encoding="utf-8-sig", errors="replace").replace("\r\n", "\n")
    return re.sub(r"\A---\n.*?\n---\n", "", text, flags=re.S).strip()


def plain_text(text):
    """Strip the markdown that would look like noise in a plain excerpt."""
    text = re.sub(r"\A#\s+.*\n+", "", text)  # the title is already the label
    text = WIKILINK.sub(lambda m: m.group(2) or m.group(1), text)
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"^#{1,6}\s+", "", text, flags=re.M)
    text = re.sub(r"\*\*|__|`", "", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def shorten(text, limit):
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(None, 1)[0].rstrip(",;:") + "…"


def make_node(index, path, raw):
    return {
        "id": index,
        "label": re.sub(r"[-_\s]+", " ", path.stem).strip(),
        "group": path.parent.name,
        "path": Path(os.path.relpath(path, ROOT)).as_posix(),
        "excerpt": shorten(plain_text(raw), EXCERPT_CHARS),
    }


def link_record(label, raw):
    """What are_linked needs to know about one note."""
    return {"title": normalise(label), "body": f" {normalise(raw)} ",
            "targets": {normalise(m.group(1).split("/")[-1]) for m in WIKILINK.finditer(raw)}}


def are_linked(a, b, known):
    """The one linking rule, also used when a note is added to a running galaxy."""
    for one, other in ((a, b), (b, a)):
        if one["title"] in other["targets"]:
            return True
        if len(one["title"]) >= MIN_TITLE_CHARS and f" {one['title']} " in other["body"]:
            return True
    return bool((a["targets"] & b["targets"]) - known)


def read_graph():
    raw = OUTPUT.read_text(encoding="utf-8")
    return json.loads(raw[raw.index("{"):raw.rindex("}") + 1])


def write_graph(graph):
    OUTPUT.parent.mkdir(exist_ok=True)
    temp = OUTPUT.with_suffix(".tmp")
    temp.write_text(
        "const GRAPH = " + json.dumps(graph, ensure_ascii=False, indent=1) + ";\n",
        encoding="utf-8", newline="\n",
    )
    for attempt in range(40):
        try:
            return os.replace(temp, OUTPUT)  # nobody ever sees a half-written file
        except PermissionError:  # Windows: a browser is downloading it this instant
            if attempt == 39:
                raise
            time.sleep(0.05)


def build(notes_dir):
    files = sorted(
        (p for p in notes_dir.rglob("*")
         if p.is_file() and p.suffix.lower() == ".md"
         and not any(part.startswith(".") for part in p.relative_to(notes_dir).parts)),
        key=lambda p: p.relative_to(notes_dir).as_posix().lower(),
    )

    nodes, records = [], []
    for index, path in enumerate(files):
        raw = read_note(path)
        nodes.append(make_node(index, path, raw))
        records.append(link_record(nodes[-1]["label"], raw))

    known = {record["title"] for record in records}
    links = [{"source": a, "target": b}
             for a in range(len(nodes)) for b in range(a + 1, len(nodes))
             if are_linked(records[a], records[b], known)]
    return {"nodes": nodes, "links": links}


def main():
    notes_dir = Path(sys.argv[1] if len(sys.argv) > 1 else NOTES_DIR).resolve()
    if not notes_dir.is_dir():
        sys.exit(f"Notes folder not found: {notes_dir}")
    graph = build(notes_dir)
    if not graph["nodes"]:
        sys.exit(f"No .md files found in {notes_dir}")

    write_graph(graph)
    print(f"{len(graph['nodes'])} notes, {len(graph['links'])} links -> {OUTPUT}")


if __name__ == "__main__":
    main()
