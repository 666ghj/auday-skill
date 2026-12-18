"""Build the Mac-compatible role catalog from the bundled ROLE.md files."""
import argparse
import json
from pathlib import Path
import re
import unicodedata

ROOT = Path(__file__).resolve().parents[1] / "references" / "roles"
OUTPUT = ROOT / "catalog.json"
BYTE_LIMIT = 1_048_576
CATEGORIES = ("关系沟通", "内心感受", "工作成长", "日常生活")
FEATURED = ("life-referee", "reflection-mentor", "meeting-editor", "promise-tracker")
HEADER = re.compile(
    r"---\nname: (?P<id>[a-z0-9]+(?:-[a-z0-9]+)*)\n"
    r"description: (?P<description>[^\n]+)\nmetadata:\n"
    r"  title: (?P<title>[^\n]+)\n"
    r"  category: (?P<category>[^\n]+)\n"
    r"  starter: (?P<starter>[^\n]+)\n---\n"
)


def read_skill(folder):
    path = folder / "ROLE.md"
    if folder.is_symlink() or path.is_symlink() or not path.is_file():
        raise ValueError(f"{path} must be a regular file")
    source = path.read_text(encoding="utf-8")
    header = HEADER.match(source)
    if not header:
        raise ValueError(f"{path} expected single-line metadata in the documented order")
    skill = header.groupdict()
    if skill["id"] != folder.name or len(folder.name) > 63:
        raise ValueError(f"{path} name must match the directory and fit in 63 characters")
    if skill["category"] not in CATEGORIES:
        raise ValueError(f"{path} unknown category")
    for key, limit in (("title", 10), ("description", 60), ("starter", 60)):
        text = skill[key]
        if (text != text.strip() or len(text) > limit or not text[0].isalnum()
                or ": " in text or " #" in text or "\t" in text):
            raise ValueError(f"{path} invalid {key} format or length (limit {limit})")
    skill["instructions"] = source[header.end():].strip()
    if not skill["instructions"] or len(skill["instructions"]) > 1500:
        raise ValueError(f"{path} expected 1 to 1500 characters of instructions")
    for key, text in skill.items():
        for char in text:
            if key == "instructions" and char == "\n":
                continue
            if unicodedata.category(char) in ("Cc", "Cf", "Zl", "Zp"):
                raise ValueError(f"{path} {key} contains unsupported character U+{ord(char):04X}")
    return skill


def catalog(root):
    skills = [read_skill(entry) for entry in root.iterdir() if not entry.name.startswith(".")]
    if not skills or len({s["title"] for s in skills}) != len(skills):
        raise ValueError("Expected a nonempty catalog with unique role titles")
    skills.sort(key=lambda s: (CATEGORIES.index(s["category"]), s["id"] not in FEATURED, s["id"]))
    result = json.dumps({"version": 1, "skills": skills}, ensure_ascii=False, indent=2) + "\n"
    if len(result.encode("utf-8")) > BYTE_LIMIT:
        raise ValueError("Catalog exceeds the 1 MiB limit on Mac")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="verify catalog.json without writing it")
    args = parser.parse_args()
    try:
        data = catalog(ROOT / "skills").encode("utf-8")
        if args.check:
            if OUTPUT.read_bytes() != data:
                parser.error("Catalog is stale. Run python3 -I tools/catalog.py")
        else:
            OUTPUT.write_bytes(data)
    except (ValueError, OSError) as error:
        parser.error(str(error))
    print(f"Verified {len(json.loads(data)['skills'])} roles in catalog.json")


if __name__ == "__main__":
    main()
