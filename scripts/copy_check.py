#!/usr/bin/env python3
"""Считает знаки в текстах объявлений и сверяет с рекомендациями Meta по плейсментам. Сеть не используется.

  python3 scripts/copy_check.py copy.json

Вход: [{"id": "C-01-a", "placement": "facebook_feed", "primary": "...", "headline": "...", "description": "..."}]
Код 0: всё в пределах; 1: есть превышения или неизвестный плейсмент; 2: файл не прочитан.
Числа Meta это рекомендации до обрезки текста, а не запрет на публикацию. None: Meta число не указывает.
"""
import argparse
import json
import sys
import unicodedata
from pathlib import Path

# (основной текст, заголовок). Проверено 2026-12-18 по Meta Ads Guide; источники: meta-ad-copy/REFERENCE.md
LIMITS = {
    "facebook_feed": (150, 27),
    "instagram_feed": (125, 40),
    "facebook_stories": (125, 40),
    "instagram_stories": (125, None),
    "instagram_reels": (44, None),
    "facebook_reels": (None, None),
}
FIELDS = ("primary", "headline", "description")


def length(text):
    """Видимые знаки: «й» и «é» считаются одним, как бы они ни были закодированы."""
    return len(unicodedata.normalize("NFC", text.strip()))


def check(item):
    out = {"id": item.get("id"), "placement": item.get("placement"), "chars": {}, "problems": [], "not_checked": []}
    if item.get("placement") not in LIMITS:
        out["problems"].append("неизвестный плейсмент, допустимо: " + ", ".join(LIMITS))
        return out
    limits = dict(zip(FIELDS, LIMITS[item["placement"]] + (None,)))
    for field in FIELDS:
        text = item.get(field)
        if not isinstance(text, str) or not text.strip():
            out["chars"][field] = None
            if field != "description":
                out["problems"].append("%s: текста нет" % field)
            continue
        size = out["chars"][field] = length(text)
        if limits[field] is None:
            out["not_checked"].append("%s: %d зн., у Meta нет числа для этого места" % (field, size))
        elif size > limits[field]:
            out["problems"].append("%s: %d зн., рекомендовано до %d" % (field, size, limits[field]))
    return out


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("path")
    args = p.parse_args(argv)
    try:
        items = json.loads(Path(args.path).read_text(encoding="utf-8-sig"))
        if not isinstance(items, list) or not items or not all(isinstance(i, dict) for i in items):
            raise ValueError("ожидается непустой список объектов")
    except (OSError, ValueError) as exc:
        print(json.dumps({"status": "invalid", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    result = [check(i) for i in items]
    failed = any(r["problems"] for r in result)
    print(json.dumps({"status": "over_limit" if failed else "ok", "ads": result}, ensure_ascii=False, indent=2))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
