#!/usr/bin/env python3
"""Проверяет, что отчёт агента заполнен без пропусков. Код 0: принят, 1: есть ошибки (список в stderr).

  python3 scripts/validate_run.py 01 01-audit.md --rules learned-rules.md
  python3 scripts/validate_run.py journal applied-changes.md

Роли 00-04: отчёты агентов. journal: общий журнал применённых изменений.
--rules для отчётов обязателен: путь к действующим правилам, а не к пустому шаблону репозитория.
Проверяется полнота, а не правильность выводов: это работа оркестратора.
"""
import argparse
import re
import sys
from pathlib import Path

# роль: (имя агента, префикс шагов, область learned-rules)
ROLES = {
    "00": ("00-lead-orchestrator", "OR", "plan"),
    "01": ("01-data-auditor", "AU", "audit"),
    "02": ("02-structure-budget", "ST", "structure"),
    "03": ("03-creative-loop", "CR", "creative"),
    "04": ("04-ad-copy", "CP", "copy"),
}
STEPS = 6
HEADER = ("agent", "status", "mode", "window", "attribution", "currency", "coverage", "inputs")
REPORT_STATUS = {"COMPLETE", "PARTIAL", "BLOCKED"}
MODES = {"purchase", "tof"}
STEP_STATUS = {"DONE", "NA", "BLOCKED"}
# Отчёты пишут по-русски или по-украински: принимаются оба варианта заголовка.
SECTIONS = (("Факты", "Факти"), ("Гипотезы", "Гіпотези"), ("Нет данных", "Немає даних"))
CONTROL = ("Контроль исполнения", "Контроль виконання")
ACTIVE = ("Активные", "Активні")
JOURNAL = ("Журнал",)
JOURNAL_COLUMNS = ("time", "object", "id", "field", "before", "after", "who", "plan", "approval", "tag")
OVERRIDE = "HUMAN_OVERRIDE"
OVERRIDE_PARTS = ("order", "risk", "confirm")
EMPTY = {"", "-", "--", "—", "–", "...", "…", "todo", "tbd"}


def blank(text):
    return text.strip().strip("`*_ ").lower() in EMPTY


def step_ids(role):
    return ["%s-%02d" % (ROLES[role][1], n) for n in range(1, STEPS + 1)]


def sections(text):
    """[(заголовок, тело)]; примеры в ``` и комментарии не учитываются. Подзаголовки входят в тело."""
    text = re.sub(r"<!--.*?-->", "", text, flags=re.S)
    text = re.sub(r"^```.*?^```[^\n]*$", "", text, flags=re.S | re.M)
    heads = list(re.finditer(r"^(#{1,6})\s+(.+?)\s*#*\s*$", text, re.M))
    out = []
    for i, head in enumerate(heads):
        end = next((h.start() for h in heads[i + 1:] if len(h.group(1)) <= len(head.group(1))), len(text))
        out.append((head.group(2).strip("*_ "), text[head.end():end]))
    return out


def find(parts, titles):
    starts = tuple(t.lower() for t in titles)
    return next((body for name, body in parts if name.lower().startswith(starts)), None)


def table(body):
    """Строки Markdown-таблицы без шапки и разделителя."""
    rows = []
    for line in body.splitlines():
        line = line.strip()
        if line.startswith("|"):
            line = re.sub(r"(?<!\\)\|$", "", line[1:])
            rows.append([c.strip() for c in re.split(r"(?<!\\)\|", line)])
    return [r for r in rows[1:] if not all(re.fullmatch(r":?-+:?", c) for c in r)]


def active_rules(path, area, errors):
    body = find(sections(Path(path).read_text(encoding="utf-8-sig")), ACTIVE)
    if body is None:
        errors.append("%s: нет раздела «%s»" % (path, ACTIVE[0]))
        return []
    known = {"all"} | {r[2] for r in ROLES.values()}
    ids = []
    for row in table(body):
        if not any(row):
            continue
        areas = set(re.split(r"[\s,/`]+", row[3].lower())) - {""} if len(row) > 3 else set()
        if not areas or areas - known:
            errors.append("learned-rules.md, %s: неизвестная область %r" % (row[0], row[3] if len(row) > 3 else ""))
        elif areas & {"all", area}:
            ids.append(row[0].strip("`* "))
    return ids


def journal_rows(text):
    """Записи журнала: [{колонка: значение}]. ValueError, если строку нельзя прочитать однозначно."""
    body = find(sections(text), JOURNAL)
    if body is None:
        raise ValueError("нет раздела «%s»" % JOURNAL[0])
    out = []
    for row in table(body):
        if len(row) != len(JOURNAL_COLUMNS):
            raise ValueError("журнал, строка %r: колонок %d, нужно %d" % (row[0], len(row), len(JOURNAL_COLUMNS)))
        out.append({k: v.strip("`* ") for k, v in zip(JOURNAL_COLUMNS, row)})
    return out


def validate_journal(text):
    errors = []
    for e in journal_rows(text):
        label = "журнал: %s, %s" % (e["time"] or "без времени", e["id"] or "без ID")
        errors += ["%s: пустая колонка %s (нет данных: напишите MISSING)" % (label, k)
                   for k in JOURNAL_COLUMNS if k != "tag" and blank(e[k])]
        if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d(:\d\d)?([Zz]|[+-]\d\d:\d\d)", e["time"]):
            errors.append("%s: время нужно в виде 2026-12-18T21:10-05:00" % label)
        if e["tag"] not in ("", "-", OVERRIDE):
            errors.append("%s: неизвестный тег %r" % (label, e["tag"]))
        if e["tag"] == OVERRIDE:
            # order: приказ человека (цитата или ссылка); risk: предупреждение; confirm: подтверждение после него.
            found = dict(re.findall(r"\b(order|risk|confirm):\s*(.*?)\s*(?=;\s*(?:order|risk|confirm):|$)", e["approval"]))
            errors += ["%s: %s без «%s: ...» в колонке approval" % (label, OVERRIDE, k)
                       for k in OVERRIDE_PARTS if blank(found.get(k, "").strip(";\"«» "))]
    return errors


def validate(role, text, rules_path):
    errors = []
    agent, _, area = ROLES[role]

    # Шапка: до первого раздела второго уровня, в блоке ``` или без него.
    top = re.split(r"^##\s", text, maxsplit=1, flags=re.M)[0]
    header = {k.lower(): v for k, v in re.findall(r"^[ \t]*([A-Za-z]+)[ \t]*:[ \t]*(.*?)[ \t]*$", top, re.M)}
    for key in HEADER:
        if key not in header:
            errors.append("шапка: нет поля %s" % key)
        elif blank(header[key]):
            errors.append("шапка: поле %s пустое (нет данных: напишите MISSING)" % key)
    if not blank(header.get("agent", "")) and header["agent"] != agent:
        errors.append("шапка: agent %r, для роли %s ожидается %r" % (header["agent"], role, agent))
    if not blank(header.get("status", "")) and header["status"] not in REPORT_STATUS:
        errors.append("шапка: status %r, допустимо: %s" % (header["status"], ", ".join(sorted(REPORT_STATUS))))

    if not blank(header.get("mode", "")) and header["mode"] not in MODES:
        errors.append("шапка: mode %r, допустимо: %s" % (header["mode"], ", ".join(sorted(MODES))))

    parts = sections(text)
    control = find(parts, CONTROL)
    seen = set()
    if control is None:
        errors.append("нет секции «%s»" % CONTROL[0])
    else:
        for row in table(control):
            key = row[0].strip("`* ")
            if key in seen:
                errors.append("контроль: %s повторяется" % key)
            seen.add(key)
            status = row[1].strip("`* ") if len(row) > 1 else ""
            if status not in STEP_STATUS:
                errors.append("контроль: %s, статус %r, допустимо: DONE, NA, BLOCKED" % (key, status))
            if len(row) < 3 or blank(row[2]):
                errors.append("контроль: %s, пустое «Доказательство»" % key)
    errors += ["контроль: нет обязательного шага %s" % i for i in step_ids(role) if i not in seen]
    errors += ["контроль: нет правила %s из learned-rules.md" % i
               for i in active_rules(rules_path, area, errors) if i not in seen]

    for titles in SECTIONS:
        body = find(parts, titles)
        if body is None:
            errors.append("нет секции «%s»" % titles[0])
        elif blank(body):
            errors.append("секция «%s» пустая (нечего писать: напишите «нет»)" % titles[0])
    return errors


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("role", choices=sorted(ROLES) + ["journal"])
    p.add_argument("report")
    p.add_argument("--rules", help="путь к действующему learned-rules.md; обязателен для отчётов 00-04")
    args = p.parse_args(argv)
    try:
        text = Path(args.report).read_text(encoding="utf-8-sig")
        if args.role == "journal":
            errors = validate_journal(text)
        elif not args.rules:
            errors = ["не указан --rules: без действующих правил отчёт не проверен"]
        else:
            errors = validate(args.role, text, args.rules)
    except (OSError, ValueError) as exc:
        errors = [str(exc)]
    if errors:
        print("%s: НЕ ПРИНЯТ, ошибок: %d" % (args.report, len(errors)), file=sys.stderr)
        for e in errors:
            print("- " + e, file=sys.stderr)
        return 1
    print("%s: OK" % args.report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
