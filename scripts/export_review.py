#!/usr/bin/env python3
"""Склеивает файлы системы или прогона в один .txt в ~/Downloads/ для ревью.

  python3 scripts/export_review.py system
  python3 scripts/export_review.py run runs/2026-12-18-audit
"""
import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPORTS = ("01-audit.md", "02-structure.md", "03-creative.md", "change-plan.md")


def system_files():
    files = []
    for path in ROOT.rglob("*"):
        parts = path.relative_to(ROOT).parts
        if path.suffix in (".md", ".py") and path.is_file() and not path.is_symlink() \
                and parts[0] != "runs" and not any(p.startswith(".") for p in parts):
            files.append(path)
    return sorted(files, key=lambda p: (p.name != "AGENTS.md", str(p.relative_to(ROOT))))


def bundle(files, base, missing=()):
    lines = ["Файлов: %d" % len(files)] + ["- %s" % f.relative_to(base) for f in files]
    lines += ["- %s: НЕТ В ПРОГОНЕ" % name for name in missing]
    for f in files:
        lines += ["", "=" * 80, "FILE: %s" % f.relative_to(base), "=" * 80, "",
                  f.read_text(encoding="utf-8").rstrip()]
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="mode", required=True)
    sub.add_parser("system")
    sub.add_parser("run").add_argument("folder")
    args = parser.parse_args(argv)
    try:
        if args.mode == "system":
            name, text = "meta-mediabuying-bundle.txt", bundle(system_files(), ROOT)
        else:
            folder = Path(args.folder).expanduser().resolve()
            files = [folder / n for n in REPORTS if (folder / n).is_file()]
            if not files:
                raise ValueError("в %s нет отчётов прогона" % folder)
            missing = [n for n in REPORTS if folder / n not in files]
            name, text = "meta-run-%s.txt" % folder.name, bundle(files, folder, missing)
        target = Path.home() / "Downloads" / name
        target.parent.mkdir(exist_ok=True)
        target.write_text(text, encoding="utf-8")
    except (OSError, ValueError) as exc:
        print("ошибка: %s" % exc, file=sys.stderr)
        return 2
    print(target)
    return 0


if __name__ == "__main__":
    sys.exit(main())
