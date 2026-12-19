#!/usr/bin/env python3
"""Сжимает сырые JSON-ответы Meta API в компактные Markdown-таблицы.

  python3 json_to_md.py insights.json adsets.json --sort spend --max-rows 30
  python3 json_to_md.py insights.json --fields campaign_name,spend,actions.purchase

Отсутствующее поле печатается как MISSING, а не 0. paging не выводится: в ссылках бывает access_token.
"""
import argparse
import json
import re
import sys
from pathlib import Path

DEFAULT_ACTIONS = ("omni_purchase", "purchase", "offsite_conversion.fb_pixel_purchase", "lead",
                   "omni_add_to_cart", "add_to_cart", "initiate_checkout",
                   "video_view", "video_thruplay_watched_actions", "video_p25_watched_actions",
                   "video_p50_watched_actions")
MINOR_UNITS = {"daily_budget", "lifetime_budget", "budget_remaining", "bid_amount"}
SECRET = re.compile(r"(access_token=)[^&\s\"]+|\bEAA[A-Za-z0-9]{20,}")
INVISIBLE = re.compile(r"[\u0000-\u001f\u007f-\u009f\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]")


def flatten(obj, prefix="", actions=DEFAULT_ACTIONS):
    """Вложенные объекты -> ключи через точку; actions -> actions.<тип> и actions.<тип>.<окно>."""
    out = {}
    for key, value in obj.items():
        name = prefix + key
        if isinstance(value, dict):
            out.update(flatten(value, name + ".", actions))
        elif isinstance(value, list) and value and all(isinstance(i, dict) and "action_type" in i for i in value):
            # video_*_actions: отдельные массивы Insights, метрика в имени поля, внутри обычно один video_view.
            video = key.startswith("video_") and key.endswith("_actions")
            for item in value:
                if video or actions is None or item["action_type"] in actions:
                    base = name if video and item["action_type"] == "video_view" else \
                        "%s.%s" % (name, item["action_type"])
                    for k, v in item.items():
                        if k != "action_type":
                            out[base if k == "value" else base + "." + k] = v
        elif isinstance(value, list):
            out[name] = json.dumps(value, ensure_ascii=False) if value else None
        else:
            out[name] = value
    return out


def cell(value, width):
    if value is None or value == "":
        return "MISSING"
    text = SECRET.sub("[REDACTED]", INVISIBLE.sub(" ", str(value))).replace("|", "\\|").strip()
    return text if len(text) <= width else text[:width - 1] + "…"


def sort_key(row, field):
    try:
        return (0, -float(row.get(field)))
    except (TypeError, ValueError):
        return (1, 0)


def render(path, args):
    payload = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    lines = ["### %s" % Path(path).name]
    incomplete = False
    if isinstance(payload, dict):
        if payload.get("error"):
            err = payload["error"] if isinstance(payload["error"], dict) else {"message": payload["error"]}
            return "\n".join(lines + ["**ОШИБКА API, данных нет:** code %s, %s" % (
                cell(err.get("code"), 20), cell(err.get("message"), 300))])
        incomplete = bool((payload.get("paging") or {}).get("next"))
        payload = payload["data"] if "data" in payload else [payload]
    if not isinstance(payload, list) or not all(isinstance(r, dict) for r in payload):
        raise ValueError("%s: ожидается объект, список объектов или {\"data\": [...]}" % path)
    if not payload:
        return "\n".join(lines + ["**NO DATA.** Пустой ответ не означает нулевые показатели: проверьте период, "
                                  "фильтры, права и включён ли breakdown на аккаунте."])
    rows = [flatten(r, actions=None if args.all_actions or args.fields else DEFAULT_ACTIONS) for r in payload]
    if args.sort:
        rows.sort(key=lambda r: sort_key(r, args.sort))
    columns = args.fields.split(",") if args.fields else list(dict.fromkeys(k for r in rows for k in r))
    note = "Строк: %d" % len(rows)
    if len(rows) > args.max_rows:
        note += ", показано %d" % args.max_rows
    lines.append(note + ".")
    if incomplete:
        lines.append("**НЕПОЛНО:** у ответа есть следующая страница (paging.next).")
    # Одинаковые во всех строках значения выносим из таблицы.
    if len(rows) > 1 and not args.fields:
        same = [c for c in columns if rows[0].get(c) not in (None, "") and all(r.get(c) == rows[0][c] for r in rows)]
        if same:
            lines.append("Общее для всех строк: " + "; ".join("%s=%s" % (c, cell(rows[0][c], args.width)) for c in same))
            columns = [c for c in columns if c not in same]
    if any(c.split(".")[-1] in MINOR_UNITS for r in rows for c in r):
        lines.append("Бюджеты и ставки: как отдаёт API, в минимальных единицах валюты (для USD это центы).")
    if columns:
        lines += ["", "| " + " | ".join(cell(c, 80) for c in columns) + " |", "|" + "---|" * len(columns)]
        lines += ["| " + " | ".join(cell(r.get(c), args.width) for c in columns) + " |" for r in rows[:args.max_rows]]
    return "\n".join(lines)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("paths", nargs="+")
    p.add_argument("--fields", help="колонки через запятую")
    p.add_argument("--sort", help="поле для сортировки по убыванию")
    p.add_argument("--max-rows", type=int, default=50)
    p.add_argument("--width", type=int, default=60, help="максимум символов в ячейке")
    p.add_argument("--all-actions", action="store_true", help="все action_type, а не только ключевые")
    args = p.parse_args(argv)
    try:
        print("\n\n".join(render(path, args) for path in args.paths))
    except (OSError, ValueError) as exc:
        print("ошибка: %s" % exc, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
