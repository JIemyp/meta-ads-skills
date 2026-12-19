#!/usr/bin/env python3
"""Детерминированные расчёты по Meta Ads. Запускать ДО любых выводов LLM.

Только стандартная библиотека, Python 3.9+. Сеть не используется, файлы не меняются.

  metrics   CPA/ROAS/CTR/CPM, MER, nCAC, break-even, доля view-through, гейт изменений
  fatigue   усталость креативов: два равных НЕпересекающихся окна
  coverage  гейт полноты данных (>=60%) и health score по чек-листу
  cooldown  правило 48 часов: последняя правка бюджета объекта по журналу изменений

Режимы metrics: purchase (по умолчанию) и tof (верх воронки: цена своего события, без CPA покупки, ROAS и MER).

Вход: CSV из Ads Manager либо JSON из Insights API ({"data": [...]} или список).
Недостающее значение всегда null + запись в "missing"/"warnings", никогда не 0.

Формулы и пороги адаптированы из claude-ads (MIT, (c) 2026 Daniel Agrici).
"""
import argparse
import csv
import io
import json
import re
import sys
from collections import OrderedDict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path

from validate_run import journal_rows

MIN_WINDOW_DAYS = 7          # решения по более коротким данным запрещены
LEARNING_FREEZE_DAYS = 7     # верхняя граница правила "первые 5-7 дней не трогать"
LEARNING_EVENTS = 50         # ориентир выхода из обучения: событий на адсет в неделю
VIEW_SHARE_LIMIT = Decimal("30")
VIEW_MIN_CONVERSIONS = Decimal("30")
OVERCLAIM_LIMIT = Decimal("20")
COOLDOWN_HOURS = 48          # правило H5: бюджет меняется не чаще
# Эти события не могут быть основной метрикой TOF: они вспомогательные либо относятся к режиму purchase.
NOT_TOF_EVENTS = {"purchase", "lead", "landing_page_view", "omni_landing_page_view", "link_click", "video_view"}
NULLS = {"", "-", "--", "—", "n/a", "na", "null", "none"}

# Типы событий перекрываются: берём ПЕРВЫЙ найденный, никогда не складываем.
EVENT_ALIASES = {
    "purchase": ("omni_purchase", "purchase", "offsite_conversion.fb_pixel_purchase"),
    "lead": ("lead", "offsite_conversion.fb_pixel_lead", "onsite_conversion.lead_grouped"),
}
COLUMNS = {
    "campaign_id": ("campaign_id", "campaign id"),
    "campaign_name": ("campaign_name", "campaign name"),
    "adset_id": ("adset_id", "ad set id"),
    "adset_name": ("adset_name", "ad set name"),
    "ad_id": ("ad_id", "ad id"),
    "ad_name": ("ad_name", "ad name"),
    "date_start": ("date_start", "reporting starts", "day"),
    "date_stop": ("date_stop", "reporting ends", "day"),
    "currency": ("account_currency", "currency"),
    "attribution": ("attribution_setting", "attribution setting"),
    "delivery": ("learning_status", "delivery status", "campaign delivery", "ad set delivery", "delivery"),
    "started": ("start_time", "created_time", "starts", "date created"),
    "edited": ("last_significant_edit", "last significant edit"),
    "spend": ("spend", "amount spent"),
    "impressions": ("impressions",),
    "reach": ("reach",),
    "clicks": ("inline_link_clicks", "link clicks"),
    "frequency": ("frequency",),
    "video_view": ("video_view", "3-second video plays"),
    "video_thruplay": ("video_thruplay", "thruplays"),
    "conversions": ("conversions",),
    "value": ("conversion_value",),
    "conv_1d_view": ("conv_1d_view",),
    "conv_7d_click": ("conv_7d_click",),
}
# Колонки CSV, зависящие от --event: покупки не должны попасть в лиды и наоборот.
EVENT_COLUMNS = {
    "purchase": {"conversions": ("purchases", "website purchases"),
                 "value": ("purchases conversion value", "website purchases conversion value")},
    "lead": {"conversions": ("leads",), "value": ("leads conversion value",)},
}
LEAD_PARTS = ("website leads", "on-facebook leads")   # непересекающиеся части общего числа лидов
RESULT_TYPE = ("result indicator", "result type")
# Валюты Meta без дробных единиц: бюджет в API уже в целых единицах.
ZERO_DECIMAL = {"CLP", "COP", "CRC", "HUF", "ISK", "IDR", "JPY", "KRW", "PYG", "TWD", "VND"}
ACTIVE = {"ACTIVE", "IN_PROCESS", "WITH_ISSUES"}
TEXT_FIELDS = {"campaign_id", "campaign_name", "adset_id", "adset_name", "ad_id", "ad_name", "date_start",
               "date_stop", "currency", "attribution", "delivery", "started", "edited"}
SUMMED = ("spend", "impressions", "clicks", "conversions", "value", "conv_1d_view", "conv_7d_click")

# id: вес. critical=5, high=3, medium=1. Описания: skills/meta-data-auditor/REFERENCE.md
CHECKS = OrderedDict([
    ("PX1", 5), ("PX2", 5), ("PX3", 5), ("PX4", 3), ("PX5", 1), ("PX6", 3), ("PX7", 5),
    ("AT1", 3), ("AT2", 1), ("AT3", 1),
    ("ST1", 3), ("ST2", 3), ("ST3", 3), ("ST4", 3), ("ST5", 1), ("ST6", 3), ("ST7", 5),
    ("CR1", 3), ("CR2", 3), ("CR3", 1), ("CR4", 1), ("CR5", 5),
    ("PL1", 5),
])


def div(a, b):
    return None if a is None or b is None or b == 0 else a / b


def rnd(x, places="0.01"):
    return None if x is None else float(x.quantize(Decimal(places), rounding=ROUND_HALF_UP))


def num_style(text):
    """us | eu | ambiguous | None. "1,234" неоднозначно: 1234 или 1.234."""
    body = text.lstrip("+-")
    comma, dot = "," in body, "." in body
    if not comma and not dot:
        return None
    if comma and dot:
        return "us" if body.rfind(".") > body.rfind(",") else "eu"
    sep = "," if comma else "."
    parts = body.split(sep)
    if len(parts) > 2:
        return "us" if sep == "," else "eu"
    if len(parts[1]) == 3 and 1 <= len(parts[0]) <= 3 and not parts[0].startswith("0"):
        return "ambiguous"
    return "eu" if sep == "," else "us"


def strip_number(raw):
    text = re.sub(r"[\s\u00a0\u202f]", "", str(raw))
    return re.sub(r"^[^\d+\-.,]+|[^\d]+$", "", text)


def parse_number(raw, style):
    """Decimal или None. ValueError, если значение есть, но прочитать его надёжно нельзя."""
    if raw is None or str(raw).strip().lower() in NULLS:
        return None
    text = strip_number(raw)
    own = num_style(text)
    if own == "ambiguous":
        if style is None:
            raise ValueError("формат числа %r неоднозначен, задайте --number-format us|eu" % raw)
        own = style
    text = text.replace(".", "").replace(",", ".") if own == "eu" else text.replace(",", "")
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise ValueError("не число: %r" % raw)
    if not value.is_finite() or value < 0:
        raise ValueError("отрицательное или бесконечное значение: %r" % raw)
    return value


def parse_day(raw):
    match = re.match(r"(\d{4})-(\d{2})-(\d{2})", str(raw or "").strip())
    return date(*map(int, match.groups())) if match else None


def parse_margin(raw):
    """0.35 или "35%". Голое 35 неоднозначно и отклоняется."""
    if raw is None:
        return None
    text = raw.strip()
    try:
        value = Decimal(text[:-1]) / 100 if text.endswith("%") else Decimal(text)
    except InvalidOperation:
        raise ValueError("маржа: укажите 0.35 или 35%")
    if not value.is_finite() or not 0 < value <= 1:
        raise ValueError("маржа должна быть в (0, 1] или с явным знаком %, например 35%")
    return value


def arg_number(raw):
    return None if raw is None else parse_number(raw, "us")


# ---------- загрузка ----------

def pick_event(items, event):
    """(элемент, список есть?) для actions / action_values."""
    if not isinstance(items, list) or not items:
        return None, False
    by_type = {i.get("action_type"): i for i in items if isinstance(i, dict)}
    for alias in EVENT_ALIASES.get(event, (event,)):
        if alias in by_type:
            return by_type[alias], True
    return None, True


def flatten_api(rows, event, verified_since=None):
    """Разворачивает actions. Ноль ставится, только если событие реально встречается в файле
    либо человек подтвердил, что Meta его считает, и вся строка позже даты подтверждения."""
    picked = [(pick_event(r.get("actions"), event), pick_event(r.get("action_values"), event)) for r in rows]
    event_seen = any(a[0] for a, _ in picked)
    # Окно считается запрошенным, если встретилось хотя бы раз; тогда его отсутствие в строке = 0.
    default = {w: "0" if any(a[0] and w in a[0] for a, _ in picked) else None for w in ("1d_view", "7d_click")}
    thruplay_seen = any(r.get("video_thruplay_watched_actions") for r in rows)
    out = []
    for row, ((act, has_actions), (val, _)) in zip(rows, picked):
        row = dict(row)
        views = pick_event(row.get("actions"), "video_view")[0]
        thruplays = pick_event(row.get("video_thruplay_watched_actions"), "video_view")[0]
        if views:
            row["video_view"] = views.get("value")
        if thruplays:
            row["video_thruplay"] = thruplays.get("value")
        elif views and thruplay_seen:
            row["video_thruplay"] = "0"   # поле запрошено, Meta опускает нулевые досмотры
        if "actions" in row or event_seen:
            if act:
                row["conversions"] = act.get("value")
                row["conv_1d_view"] = act.get("1d_view", default["1d_view"])
                row["conv_7d_click"] = act.get("7d_click", default["7d_click"])
                # Событие без ценности и отсутствие ценности различаем: второе остаётся MISSING.
                row["conversion_value"] = val.get("value") if val else None
            elif event_seen and (has_actions or row.get("impressions") is not None or row.get("spend") is not None):
                # Meta опускает ключ actions целиком, если действий не было.
                row["conversions"] = row["conversion_value"] = "0"
                row["conv_1d_view"], row["conv_7d_click"] = default["1d_view"], default["7d_click"]
            elif verified_since and not event_seen and has_actions and \
                    (parse_day(row.get("date_start")) or date.min) >= verified_since:
                row["conversions"] = "0"
        stage = row.get("learning_stage_info")
        if isinstance(stage, dict):
            row["learning_status"] = stage.get("status")
        out.append(row)
    return out


def clean_header(name):
    name = name.strip().lstrip("\ufeff").lower()
    match = re.search(r"\(([a-z]{3})\)$", name)
    return (name[:match.start()].strip() if match else name), (match.group(1).upper() if match else None)


def lead_fallback(raw_rows, headers, style, blank_is_zero, path, warnings):
    """Лиды без колонки Leads: сумма частей (сайт + формы), иначе Results с проверкой типа результата."""
    parts = [h for h in LEAD_PARTS if h in headers]
    kind = next((h for h in RESULT_TYPE if h in headers), None)
    if parts:
        if len(parts) < len(LEAD_PARTS):
            warnings.append("%s: есть только %r, остальные лиды не учтены" % (path, parts[0]))
        for index, raw in enumerate(raw_rows, 1):
            try:
                values = [parse_number(raw.get(h), style) for h in parts]
            except ValueError as exc:
                warnings.append("%s, строка %d, лиды: %s -> MISSING" % (path, index, exc))
                continue
            if blank_is_zero:
                values = [v or Decimal(0) for v in values]
            if None not in values:
                raw["leads"] = sum(values, Decimal(0))
            elif any(v is not None for v in values):
                warnings.append("%s, строка %d: заполнена только часть колонок лидов -> MISSING "
                                "(пустое = ноль? --blank-is-zero)" % (path, index))
    elif "results" in headers:
        if not kind:
            warnings.append("%s: лиды взяты из Results без типа результата, проверьте, что это лиды" % path)
        for index, raw in enumerate(raw_rows, 1):
            if kind and raw.get(kind) and "lead" not in raw[kind].lower():
                warnings.append("%s, строка %d: Results это %r, не лиды -> MISSING" % (path, index, raw[kind]))
            else:
                raw["leads"] = raw.get("results")


def load(path, event, number_format, blank_is_zero, warnings, verified_since=None):
    text = Path(path).read_text(encoding="utf-8-sig")
    header_currency = None
    columns = dict(COLUMNS)
    for field, names in EVENT_COLUMNS.get(event, {}).items():
        columns[field] = COLUMNS[field] + names
    if text.lstrip()[:1] in ("{", "["):
        payload = json.loads(text)
        if isinstance(payload, dict):
            if payload.get("error"):
                raise ValueError("%s: ответ API содержит ошибку, а не данные" % path)
            if (payload.get("paging") or {}).get("next"):
                warnings.append("%s: есть paging.next, выгрузка неполная" % path)
            payload = payload.get("data")
        if not isinstance(payload, list) or not all(isinstance(r, dict) for r in payload):
            raise ValueError('%s: ожидается {"data": [...]} или список объектов' % path)
        raw_rows, style = flatten_api(payload, event, verified_since), "us"
    else:
        first = text.split("\n", 1)[0]
        delimiter = max("\t;,", key=first.count)
        reader = csv.reader(io.StringIO(text), delimiter=delimiter)
        headers = []
        for name in next(reader, []):
            clean, code = clean_header(name)
            headers.append(clean)
            header_currency = header_currency or code
        raw_rows = [dict(zip(headers, r)) for r in reader if any(c.strip() for c in r)]
        style = number_format
        if style is None:
            numeric = {alias for f, names in columns.items() if f not in TEXT_FIELDS for alias in names}
            if event == "lead":
                numeric |= set(LEAD_PARTS) | {"results"}
            styles = {num_style(strip_number(v)) for r in raw_rows for k, v in r.items() if k in numeric and v}
            styles -= {None, "ambiguous"}
            if len(styles) > 1:
                raise ValueError("%s: в файле смешаны форматы чисел, задайте --number-format" % path)
            style = styles.pop() if styles else None
        if event == "lead" and "leads" not in headers:
            lead_fallback(raw_rows, headers, style, blank_is_zero, path, warnings)

    rows = []
    for index, raw in enumerate(raw_rows, 1):
        row = {}
        for field, names in columns.items():
            cell = next((raw[n] for n in names if raw.get(n) not in (None, "")), None)
            if field in TEXT_FIELDS:
                row[field] = str(cell).strip() if cell is not None else None
                continue
            try:
                row[field] = cell if isinstance(cell, Decimal) else parse_number(cell, style)
            except ValueError as exc:
                row[field] = None
                warnings.append("%s, строка %d, %s: %s -> MISSING" % (path, index, field, exc))
            if row[field] is None and blank_is_zero and field in ("conversions", "value") \
                    and any(n in raw for n in names) and str(cell or "").strip() in ("", "-", "--", "—"):
                row[field] = Decimal(0)
        row["currency"] = row["currency"] or header_currency
        rows.append(row)

    # Итоговая строка Ads Manager: колонка с именем есть, значение пустое либо Total.
    names = [f for f in ("campaign_name", "adset_name", "ad_name") if any(r[f] for r in rows)]
    kept = [r for r in rows if not names or
            (any(r[f] for f in names) and not any((r[f] or "").lower() in ("total", "итого") for f in names))]
    if len(kept) < len(rows):
        warnings.append("%s: отброшено итоговых строк: %d" % (path, len(rows) - len(kept)))
    return kept


# ---------- metrics ----------

def windows_of(rows):
    """Множество (start, stop) или None, если у части строк нет дат."""
    found = set()
    for r in rows:
        start, stop = parse_day(r["date_start"]), parse_day(r["date_stop"])
        if not start or not stop or stop < start:
            return None
        found.add((start, stop))
    return found


def group_rows(rows):
    groups = OrderedDict()
    for r in rows:
        groups.setdefault(tuple(r[l + "_id"] or r[l + "_name"] for l in ("campaign", "adset", "ad")), []).append(r)
    return groups


def check_windows(rows):
    """Пересечение проверяем внутри самой мелкой сущности строки: разные адсеты могут стартовать в разные дни."""
    for key, group in group_rows(rows).items():
        ordered = sorted(windows_of(group))
        for (_, stop), (start, _) in zip(ordered, ordered[1:]):
            if start <= stop:
                raise ValueError("%s: периоды строк пересекаются (например, 7д и 28д в одном файле): сумма "
                                 "задвоит данные, разнесите по файлам" % " / ".join(k for k in key if k))


def span_days(windows):
    """Уникальные календарные дни: пересекающиеся окна разных адсетов не складываются."""
    return len({a.toordinal() + i for a, b in windows for i in range((b - a).days + 1)})


def aggregate(rows):
    """Частичная сумма опасна: одно неизвестное значение при расходе делает итог неизвестным."""
    out = {}
    for field in SUMMED:
        values = [r[field] for r in rows if r[field] is not None or r["spend"] != 0]
        out[field] = None if not values or None in values else sum(values, Decimal(0))
    settings = {r["attribution"] for r in rows if r["attribution"]}
    if len(settings) > 1:
        for field in ("conversions", "value", "conv_1d_view", "conv_7d_click"):
            out[field] = None
    # Видео считаем только по строкам с video_view: статика не должна разбавлять hook rate.
    video = [r for r in rows if r["video_view"] is not None]
    for name, field in (("video_view", "video_view"), ("video_thruplay", "video_thruplay"),
                        ("video_impressions", "impressions")):
        values = [r[field] for r in video]
        out[name] = None if not values or None in values else sum(values, Decimal(0))
    if not video:
        thruplays = [r["video_thruplay"] for r in rows if r["video_thruplay"] is not None]
        out["video_thruplay"] = sum(thruplays, Decimal(0)) if thruplays else None
    return out, sorted(settings)


def unit_metrics(t):
    ratio = {
        "cpa": div(t["spend"], t["conversions"]), "roas": div(t["value"], t["spend"]),
        "cpc_link": div(t["spend"], t["clicks"]), "aov_platform": div(t["value"], t["conversions"]),
    }
    out = {k: rnd(t[k]) for k in SUMMED + ("video_view", "video_thruplay")}
    out.update({k: rnd(v) for k, v in ratio.items()})
    for name, a, b, k in (("ctr_link_pct", "clicks", "impressions", 100), ("cvr_pct", "conversions", "clicks", 100),
                          ("cpm", "spend", "impressions", 1000),
                          ("hook_rate_pct", "video_view", "video_impressions", 100),
                          ("hold_rate_pct", "video_thruplay", "video_view", 100)):
        value = div(t[a], t[b])
        out[name] = rnd(None if value is None else value * k)
    return out


def view_through(t):
    view, click = t["conv_1d_view"], t["conv_7d_click"]
    if view is None or click is None:
        return {"status": "MISSING"}
    total = view + click
    share = div(view * 100, total)
    if total < VIEW_MIN_CONVERSIONS:
        status = "abstained_low_volume"
    else:
        status = "flagged" if share >= VIEW_SHARE_LIMIT else "ok"
    return {"status": status, "view_share_pct": rnd(share), "conversions": rnd(total)}


def change_gate(rows, windows):
    """Можно ли вообще предлагать изменение по объекту: OPEN | BLOCKED | NEEDS_DATA."""
    blocked, unknown = [], []
    if windows is None:
        unknown.append("нет дат отчёта")
    else:
        days = span_days(windows)
        if days < MIN_WINDOW_DAYS:
            blocked.append("данных %d дн., нужно >= %d" % (days, MIN_WINDOW_DAYS))
    last = max(b for _, b in windows) if windows else None
    for field, label in (("started", "запуска"), ("edited", "последней значимой правки")):
        days = [d for d in (parse_day(r[field]) for r in rows) if d]
        if not days:
            if field == "started":
                unknown.append("нет даты запуска")
        elif last:
            age = (last - max(days)).days + 1
            if age < LEARNING_FREEZE_DAYS:
                blocked.append("с %s прошло %d дн., заморозка %d дн." % (label, max(age, 0), LEARNING_FREEZE_DAYS))
    states = {re.sub(r"[\s_]+", " ", (r["delivery"] or "").lower()) for r in rows}
    if states & {"learning", "in learning"}:
        blocked.append("статус обучения: learning")
    limited = bool(states & {"learning limited", "fail"})
    return {"status": "BLOCKED" if blocked else "NEEDS_DATA" if unknown else "OPEN",
            "reasons": blocked + unknown, "learning_limited": limited}


def check_mode(args):
    """Режимы не смешиваются: чужой флаг это ошибка, а не молча проигнорированное значение."""
    economy = [f for f in ("gross_margin", "aov", "target_cpa", "business_revenue", "new_customers")
               if getattr(args, f) is not None]
    tof = [f for f in ("target_cost", "event_verified_since") if getattr(args, f) is not None]
    if args.mode == "purchase":
        if tof:
            raise ValueError("только для --mode tof: " + ", ".join("--" + f.replace("_", "-") for f in tof))
        return None
    if economy:
        raise ValueError("в --mode tof не применяются: " + ", ".join("--" + f.replace("_", "-") for f in economy))
    if not args.event or args.event in NOT_TOF_EVENTS:
        raise ValueError("--mode tof: в --event нужен action_type перехода на сайт. Просмотр статьи, клик и покупка "
                         "основной метрикой TOF не бывают; их смотрят отдельным запуском без --mode")
    if args.event_verified_since is None:
        return None
    since = parse_day(args.event_verified_since)
    if not since:
        raise ValueError("--event-verified-since: нужна дата ГГГГ-ММ-ДД")
    return since


def tof_result(result, rows, since, target):
    """Убирает метрики покупки и закрывает решения, пока событие перехода не подтверждено."""
    starts = [parse_day(r["date_start"]) for r in rows]
    verified = bool(since) and None not in starts and min(starts) >= since
    reason = "событие перехода не подтверждено" if not since else "окно начинается раньше подтверждения события"
    for unit in [result["account"]] + [e["metrics"] for e in result["entities"]]:
        unit["cost_per_event"] = unit.pop("cpa")
        for name in ("value", "roas", "aov_platform"):
            unit.pop(name)
    if not verified:
        for entity in result["entities"]:
            gate = entity["change_gate"]
            gate["reasons"].append(reason)
            if gate["status"] == "OPEN":
                gate["status"] = "NEEDS_DATA"
    result["economics"] = {"target_cost": rnd(target),
                           "learning_budget_per_adset_day": rnd(None if target is None else target * LEARNING_EVENTS / 7),
                           "min_test_spend_per_concept": rnd(None if target is None else target * 3)}
    result["tof_status"] = "VERIFIED" if verified else "INVESTIGATE"
    if not verified:
        result["warnings"].append("TOF = INVESTIGATE: %s. Решений по тестам нет" % reason)
    gone = {"value", "roas", "aov_platform", "cpa", "break_even_roas", "break_even_cpa", "mer", "ncac",
            "platform_overclaim_pct", "overclaim_flag", "learning_budget_per_adset_day", "min_test_spend_per_concept"}
    result["missing"] = [m for m in result["missing"] if m not in gone]
    if result["account"]["cost_per_event"] is None:
        result["missing"].append("cost_per_event")
    result["missing"] += [k for k, v in result["economics"].items() if v is None]
    return result


def cmd_metrics(args):
    since = check_mode(args)
    args.event = args.event or "purchase"
    warnings = []
    rows = load(args.path, args.event, args.number_format, args.blank_is_zero, warnings, since)
    if not rows:
        return {"status": "no_data", "warnings": warnings + [
            "пустой ответ: это НЕ нулевые показатели (фильтры, права, период или невключённый breakdown)"]}
    currencies = {r["currency"] for r in rows if r["currency"]}
    if len(currencies) > 1:
        raise ValueError("разные валюты в одном файле: %s" % ", ".join(sorted(currencies)))
    windows = windows_of(rows)
    if windows:
        check_windows(rows)
        if len({frozenset(windows_of(g)) for g in group_rows(rows).values()}) > 1:
            warnings.append("у сущностей разные периоды: итог аккаунта покрывает %s..%s, сравнивать сущности "
                            "напрямую нельзя" % (min(a for a, _ in windows), max(b for _, b in windows)))
    else:
        warnings.append("нет дат отчёта: длину окна проверить нельзя")

    totals, settings = aggregate(rows)
    if len(settings) > 1:
        warnings.append("разные окна атрибуции (%s): конверсии не суммируются" % "; ".join(settings))
    if not settings:
        warnings.append("окно атрибуции MISSING")

    margin, aov = parse_margin(args.gross_margin), arg_number(args.aov)
    target, revenue = arg_number(args.target_cpa), arg_number(args.business_revenue)
    new_customers = arg_number(args.new_customers)
    be_cpa = None if margin is None or aov is None else aov * margin
    overclaim = None if totals["value"] is None or not revenue else (totals["value"] - revenue) / revenue * 100
    economics = {
        "break_even_roas": rnd(div(Decimal(1), margin)), "break_even_cpa": rnd(be_cpa),
        "mer": rnd(div(revenue, totals["spend"])), "ncac": rnd(div(totals["spend"], new_customers)),
        "platform_overclaim_pct": rnd(overclaim),
        "overclaim_flag": None if overclaim is None else overclaim > OVERCLAIM_LIMIT,
        "learning_budget_per_adset_day": rnd(None if target is None else target * LEARNING_EVENTS / 7),
        "min_test_spend_per_concept": rnd(None if target is None else target * 3),
    }

    level = args.level or next((l for l in ("ad", "adset", "campaign")
                                if any(r[l + "_id"] or r[l + "_name"] for r in rows)), None)
    currency = next(iter(currencies), None)
    holders, states = [], {}
    if args.objects:
        campaigns, adsets, states = load_objects(args.objects, level, warnings)
        holders = budget_holders(campaigns, adsets)
        if level:
            join_objects(rows, states, level, warnings)
        lifetime = [str(o.get("id")) for o, on in holders
                    if on is not False and not raw_budget(o) and raw_budget(o, "lifetime_budget")]
        if lifetime:
            warnings.append("lifetime_budget у активных объектов (%s): дневного бюджета нет, в сумму hard_cap "
                            "не входит, темп расхода проверьте вручную" % ", ".join(lifetime))
        if not currency and any(raw_budget(o) for o, _ in holders):
            warnings.append("валюта MISSING: бюджеты показаны только в минимальных единицах API")
    groups = OrderedDict()
    if level:
        for r in rows:
            groups.setdefault(r[level + "_id"] or r[level + "_name"] or "MISSING", []).append(r)
    entities = []
    for key, group in groups.items():
        own_windows = windows_of(group)
        own_totals, _ = aggregate(group)
        entities.append({"id": key, "name": group[0][level + "_name"], "window_days":
                         span_days(own_windows) if own_windows else None, "metrics": unit_metrics(own_totals),
                         "change_gate": change_gate(group, own_windows)})
        if args.objects:
            state = states.get(key, {})
            raw = raw_budget(state)
            level_of_budget = state.get("budget_level") or (
                level if raw or raw_budget(state, "lifetime_budget") else None)
            entities[-1].update(status=state.get("status"), effective_status=state.get("effective_status"),
                                daily_budget=rnd(major(raw, currency)), daily_budget_api_units=rnd(raw),
                                lifetime_budget=rnd(major(raw_budget(state, "lifetime_budget"), currency)),
                                budget_level=level_of_budget)
    entities.sort(key=lambda e: -(e["metrics"]["spend"] or 0))

    account = unit_metrics(totals)
    video_fields = ("video_view", "video_thruplay", "hook_rate_pct", "hold_rate_pct")
    has_video = any(account[k] is not None for k in video_fields)
    missing = [k for k, v in list(account.items()) + list(economics.items())
               if v is None and (has_video or k not in video_fields)]
    result = {"status": "ok", "currency": currency, "attribution_settings": settings,
            "window": {"start": str(min(a for a, _ in windows)), "stop": str(max(b for _, b in windows)),
                       "days": span_days(windows)} if windows else None,
            "mode": args.mode, "conversion_event": args.event, "account": account, "economics": economics,
            "view_through": view_through(totals), "level": level, "entities": entities,
            "missing": missing, "warnings": warnings}
    cap = arg_number(args.daily_hard_cap)
    if cap is not None:
        result["hard_cap"] = hard_cap(cap, holders, currency, totals["spend"], span_days(windows) if windows else None)
        result["hard_cap_alert"] = result["hard_cap"].pop("hard_cap_alert")
    if args.mode == "tof":
        return tof_result(result, rows, since, arg_number(args.target_cost))
    return result


def is_active(obj):
    """None, если статус неизвестен."""
    status = obj.get("effective_status") or obj.get("status")
    return None if not status else str(status).upper() in ACTIVE


def raw_budget(obj, field="daily_budget"):
    """Сырое значение API. "0" означает, что бюджет задан на другом уровне или другого типа."""
    return parse_number(obj.get(field), "us") or None


def major(raw, currency):
    if raw is None or not currency:
        return None
    return raw if currency in ZERO_DECIMAL else raw / 100


def last_edit(obj):
    stamp = (obj.get("learning_stage_info") or {}).get("last_sig_edit_ts")
    return datetime.fromtimestamp(int(stamp), timezone.utc).date().isoformat() if stamp else None


def own_state(obj):
    return dict(obj, start_time=obj.get("start_time") or obj.get("created_time"), edited=last_edit(obj),
                learning=(obj.get("learning_stage_info") or {}).get("status"))


def rollup_campaign(campaign, adsets):
    """Бюджет и статус берём у кампании, обучение у активных адсетов.

    Без статуса адсет считаем активным: так гейт строже.
    """
    state = own_state(campaign) if campaign else {}
    if not adsets:
        return state
    active = [o for o in adsets if is_active(o) is not False]
    pool = active or adsets
    stages = {(o.get("learning_stage_info") or {}).get("status") for o in active}
    starts = [state.get("start_time")] + [o.get("start_time") or o.get("created_time") for o in pool]
    state.update(
        start_time=max(filter(None, starts), default=None),
        edited=max(filter(None, map(last_edit, pool)), default=None),
        learning=next((x for x in ("LEARNING", "FAIL", "SUCCESS") if x in stages), None))
    if not campaign:
        state["effective_status"] = "ACTIVE" if any(is_active(o) for o in adsets) else None
    if not any(raw_budget(state, f) for f in ("daily_budget", "lifetime_budget")):
        budgets = [raw_budget(o) for o in active]
        state["daily_budget"] = sum(budgets, Decimal(0)) if budgets and all(budgets) else None
        state["budget_level"] = "adset" if any(
            raw_budget(o, f) for o in active for f in ("daily_budget", "lifetime_budget")) else None
    return state


def read_objects(path, warnings):
    payload = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if isinstance(payload, dict):
        if payload.get("error"):
            raise ValueError("%s: ответ API содержит ошибку, а не данные" % path)
        if (payload.get("paging") or {}).get("next"):
            warnings.append("%s: есть paging.next, список объектов неполный" % path)
        payload = payload.get("data")
    if not isinstance(payload, list) or not all(isinstance(o, dict) for o in payload):
        raise ValueError('%s: ожидается {"data": [...]} или список объектов' % path)
    if any(is_active(o) is None for o in payload):
        warnings.append("%s: не у всех объектов есть effective_status/status" % path)
    return payload


def load_objects(paths, level, warnings):
    """(кампании, адсеты, {id сущности: состояние}) из одного или нескольких ответов API."""
    objects = [o for path in paths for o in read_objects(path, warnings)]
    has_adsets = any(o.get("campaign_id") for o in objects)
    kinds = {"campaign": {}, "adset": {}, "ad": {}}
    for o in objects:
        kind = "ad" if o.get("adset_id") else "adset" if o.get("campaign_id") else \
            "campaign" if has_adsets or level is None else level
        kinds[kind][str(o.get("id"))] = o
    campaigns, adsets = kinds["campaign"], kinds["adset"]
    if level != "campaign":
        states = {key: own_state(o) for key, o in kinds[level or "campaign"].items()}
        for state in states.values():
            parent = campaigns.get(str(state.get("campaign_id")))
            if parent and any(raw_budget(parent, f) for f in ("daily_budget", "lifetime_budget")):
                state["budget_level"] = "campaign"
        return campaigns, adsets, states
    children = {}
    for o in adsets.values():
        children.setdefault(str(o["campaign_id"]), []).append(o)
    return campaigns, adsets, {key: rollup_campaign(campaigns.get(key), children.get(key, []))
                               for key in set(campaigns) | set(children)}


def join_objects(rows, states, level, warnings):
    """Дополняет строки датами и статусом обучения (в Insights их нет)."""
    ids = {r[level + "_id"] or r[level + "_name"] for r in rows}
    matched = ids & set(states)
    if len(matched) < len(ids):
        warnings.append("--objects: сматчилось %d из %d сущностей уровня %s; без данных: %s" % (
            len(matched), len(ids), level, ", ".join(sorted(str(i) for i in ids - matched)[:5])))
    unknown = sorted(i for i in matched if not states[i].get("learning"))
    if level == "campaign" and unknown:
        warnings.append("статус обучения неизвестен (нужен adsets.json с learning_stage_info): " + ", ".join(unknown[:5]))
    for r in rows:
        state = states.get(r[level + "_id"])
        if state:
            r["started"] = state.get("start_time") or r["started"]
            r["edited"] = state.get("edited") or r["edited"]
            r["delivery"] = state.get("learning") or r["delivery"]


def budget_holders(campaigns, adsets):
    """Объекты, бюджет которых реально тратится, без двойного счёта CBO: [(объект, активен?)]."""
    holders, parents = [], {str(o.get("campaign_id")) for o in adsets.values()}
    for key, c in campaigns.items():
        funded = any(raw_budget(c, f) for f in ("daily_budget", "lifetime_budget"))
        if funded or key not in parents:          # CBO либо ABO, адсеты которой не переданы
            holders.append((c, is_active(c)))
    for o in adsets.values():
        parent = campaigns.get(str(o.get("campaign_id")))
        if parent:
            if any(raw_budget(parent, f) for f in ("daily_budget", "lifetime_budget")):
                continue
            states = (is_active(parent), is_active(o))
            holders.append((o, False if False in states else None if None in states else True))
        else:
            holders.append((o, is_active(o)))
    return holders


def hard_cap(cap, holders, currency, spend, days):
    """true: лимит превышен; false: обе проверки пройдены; null: превышения не видно, но данных не хватает."""
    active = [o for o, on in holders if on]
    budgets = [major(raw_budget(o), currency) for o in active]
    known = sum((b for b in budgets if b is not None), Decimal(0))
    complete = bool(holders) and None not in budgets and all(on is not None for _, on in holders)
    average = div(spend, Decimal(days)) if days else None
    over = known > cap or (average is not None and average > cap)
    return {"hard_cap_alert": True if over else False if complete and average is not None else None,
            "daily_hard_cap": rnd(cap),
            "active_daily_budget_sum": rnd(known) if any(b is not None for b in budgets) else None,
            "active_without_daily_budget": budgets.count(None),
            "active_lifetime_budgets": [
                {"id": str(o.get("id")), "lifetime_budget": rnd(major(raw_budget(o, "lifetime_budget"), currency))}
                for o in active if not raw_budget(o) and raw_budget(o, "lifetime_budget")],
            "avg_daily_spend": rnd(average)}


# ---------- fatigue ----------

def cmd_fatigue(args):
    args.event = args.event or "purchase"
    warnings = []
    recent, base = (load(p, args.event, args.number_format, args.blank_is_zero, warnings)
                    for p in (args.recent, args.baseline))
    win_r, win_b = windows_of(recent), windows_of(base)
    if not win_r or not win_b:
        raise ValueError("в обоих файлах нужны данные и даты отчёта")
    # Целевое окно файла = самая длинная строка; объявления, запущенные позже, короче.
    days_r, days_b = (max(span_days({w}) for w in windows) for windows in (win_r, win_b))
    if days_r != days_b and min(days_r, days_b) >= MIN_WINDOW_DAYS:
        raise ValueError("целевые окна файлов должны быть равны (сейчас %d и %d дн.)" % (days_r, days_b))
    target_days = max(days_r, days_b, MIN_WINDOW_DAYS)
    if max(b for _, b in win_b) >= min(a for a, _ in win_r):
        raise ValueError("baseline должен полностью предшествовать recent")
    if any(len({r[f] for r in recent + base if r[f]}) > 1 for f in ("currency", "attribution")):
        raise ValueError("в окнах разные валюты или настройки атрибуции")

    def index(rows):
        out = {}
        for r in rows:
            key = r["ad_id"] or r["ad_name"]
            if not key:
                raise ValueError("нужен уровень объявления: ad_id или ad_name")
            if key in out:
                raise ValueError("объявление %r повторяется: нужна одна строка за весь период, без breakdown и разбивки "
                                 "по дням (reach нельзя складывать)" % key)
            out[key] = r
        return out

    now, before = index(recent), index(base)
    min_spend = arg_number(args.min_spend)
    ads = []
    for key, r in now.items():
        item = {"id": key, "name": r["ad_name"], "spend": rnd(r["spend"])}
        b = before.get(key)
        change = {}
        for name, top, bottom in (("frequency", "impressions", "reach"), ("ctr", "clicks", "impressions"),
                                  ("cpa", "spend", "conversions")):
            new, old = (div(r[top], r[bottom]), div(b[top], b[bottom])) if b else (None, None)
            if name == "frequency" and b:
                # Нет reach: берём готовую колонку. 0 у API означает «не поддерживается», а не частоту.
                new, old = new or r["frequency"] or None, old or b["frequency"] or None
            change[name] = None if new is None or not old else (new - old) / old * 100
            if name == "frequency":
                item["frequency"] = rnd(new)
        item.update({k + "_change_pct": rnd(v) for k, v in change.items()})
        volumes = [x[f] for x in (r, b or r) for f in ("spend", "impressions")]
        signals = [change["ctr"] is not None and change["ctr"] <= -20,
                   change["cpa"] is not None and change["cpa"] >= 25]
        item["window_days_recent"] = span_days(windows_of([r]))
        item["window_days_baseline"] = span_days(windows_of([b])) if b else None
        if min(item["window_days_recent"], item["window_days_baseline"] or target_days) < target_days:
            item["verdict"] = "partial_window"
        elif b is None:
            item["verdict"] = "no_baseline"
        elif None in volumes:
            item["verdict"] = "MISSING"
        elif min(r["spend"], b["spend"]) < min_spend or min(r["impressions"], b["impressions"]) < 1000:
            item["verdict"] = "low_volume"
        elif change["frequency"] is None or (change["ctr"] is None and change["cpa"] is None):
            item["verdict"] = "MISSING"
        else:
            item["verdict"] = "fatigued" if change["frequency"] > 0 and any(signals) else "ok"
        ads.append(item)
    spend = [r["spend"] for r in now.values()]
    top2 = None if None in spend else div(sum(sorted(spend)[-2:], Decimal(0)) * 100, sum(spend, Decimal(0)))
    return {"status": "ok", "window_days": target_days, "ads": ads,
            "fatigued": [a["id"] for a in ads if a["verdict"] == "fatigued"],
            "partial_window": [a["id"] for a in ads if a["verdict"] == "partial_window"],
            "top2_ads_spend_share_pct": rnd(top2), "warnings": warnings}


# ---------- coverage ----------

def cmd_coverage(args):
    payload = json.loads(Path(args.path).read_text(encoding="utf-8-sig"))
    if not isinstance(payload, list):
        raise ValueError('ожидается список [{"id": "PX1", "status": "pass", "evidence": "..."}]')
    states, notes = {}, []
    for item in payload:
        cid, state = item.get("id"), item.get("status")
        if cid not in CHECKS or cid in states:
            raise ValueError("неизвестный или повторный id проверки: %r" % cid)
        if state not in ("pass", "fail", "unknown", "not_applicable"):
            raise ValueError("%s: недопустимый статус %r" % (cid, state))
        if state != "unknown" and not str(item.get("evidence") or "").strip():
            notes.append("%s: статус %s без доказательства -> unknown" % (cid, state))
            state = "unknown"
        states[cid] = state
    for cid in CHECKS:
        if cid not in states:
            states[cid] = "unknown"
            notes.append("%s: не оценён -> unknown" % cid)
    weight = {s: sum(CHECKS[c] for c in CHECKS if states[c] == s) for s in ("pass", "fail", "unknown")}
    known = weight["pass"] + weight["fail"]
    applicable = known + weight["unknown"]
    coverage = div(Decimal(known * 100), Decimal(applicable))
    gate = "insufficient_evidence" if coverage is None or coverage < 60 else \
        "provisional" if coverage < 80 else "graded"
    health = div(Decimal(weight["pass"] * 100), Decimal(known)) if gate != "insufficient_evidence" else None
    return {"status": "ok", "evidence_coverage_pct": rnd(coverage), "gate": gate, "health_score": rnd(health),
            "failed": [c for c in CHECKS if states[c] == "fail"],
            "unknown": [c for c in CHECKS if states[c] == "unknown"],
            "critical_unknown": [c for c in CHECKS if states[c] == "unknown" and CHECKS[c] == 5], "notes": notes}


# ---------- cooldown ----------

def parse_moment(raw):
    """Дата и время с обязательным часовым поясом."""
    try:
        moment = datetime.fromisoformat(re.sub(r"[Zz]$", "+00:00", str(raw).strip()))
    except ValueError:
        raise ValueError("время %r: нужен формат 2026-12-18T21:10-05:00" % raw)
    if moment.tzinfo is None:
        raise ValueError("время %r без часового пояса" % raw)
    return moment


def cmd_cooldown(args):
    """OPEN: последняя правка бюджета в журнале старше 48 ч. Нет записей об объекте: NEEDS_DATA, а не OPEN."""
    now = parse_moment(args.now)
    entries = journal_rows(Path(args.journal).read_text(encoding="utf-8-sig"))
    out = []
    for key in args.object:
        mine = [(parse_moment(e["time"]), e) for e in entries if e["id"] == key]
        if any(t > now for t, _ in mine):
            raise ValueError("%s: запись в журнале позже --now" % key)
        budget = [t for t, e in mine if e["field"] in ("daily_budget", "lifetime_budget")]
        item = {"id": key, "records": len(mine), "last_budget_change": None, "hours_since": None, "open_at": None}
        if not mine:
            item.update(status="NEEDS_DATA", reason="объекта нет в журнале: сверить историю изменений в Meta")
        elif not budget:
            item.update(status="OPEN", reason="правок бюджета в журнале нет")
        else:
            last = max(budget)
            hours = Decimal(int((now - last).total_seconds())) / 3600
            item.update(last_budget_change=last.isoformat(), hours_since=rnd(hours),
                        open_at=(last + timedelta(hours=COOLDOWN_HOURS)).isoformat(),
                        status="OPEN" if hours >= COOLDOWN_HOURS else "BLOCKED",
                        reason="с последней правки бюджета прошло %s ч" % rnd(hours))
        out.append(item)
    return {"status": "ok", "cooldown_hours": COOLDOWN_HOURS, "now": now.isoformat(), "objects": out,
            "warnings": ["журнал видит только записанные правки: перед применением сверить историю изменений в Meta"]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--event", help="purchase (по умолчанию), lead или точный action_type")
    common.add_argument("--number-format", choices=("us", "eu"), help="us: 1,234.56; eu: 1.234,56")
    common.add_argument("--blank-is-zero", action="store_true",
                        help="пустые конверсии в CSV считать нулём (только если человек это подтвердил)")
    m = sub.add_parser("metrics", parents=[common])
    m.add_argument("path")
    m.add_argument("--mode", choices=("purchase", "tof"), default="purchase",
                   help="tof: основная метрика = цена события из --event, без экономики покупки")
    m.add_argument("--target-cost", help="tof: целевая цена перехода в валюте аккаунта")
    m.add_argument("--event-verified-since", metavar="ГГГГ-ММ-ДД",
                   help="tof: с какой даты подтверждено, что Meta считает событие. Раньше неё решений нет")
    m.add_argument("--level", choices=("campaign", "adset", "ad"))
    m.add_argument("--objects", nargs="+", action="extend", help="JSON /campaigns или /adsets: start_time, learning_stage_info, "
                   "effective_status, daily_budget; можно оба файла сразу. Указывать после файла выгрузки")
    for flag, text in (("--gross-margin", "0.35 или 35%%"), ("--aov", "средний чек"), ("--target-cpa", "целевой CPA"),
                       ("--business-revenue", "вся выручка бизнеса за ТОТ ЖЕ период"),
                       ("--new-customers", "новые клиенты за ТОТ ЖЕ период"),
                       ("--daily-hard-cap", "лимит расхода в день, в единицах валюты аккаунта")):
        m.add_argument(flag, help=text)
    f = sub.add_parser("fatigue", parents=[common])
    f.add_argument("recent", help="последние N дней")
    f.add_argument("baseline", help="предыдущие N дней")
    f.add_argument("--min-spend", default="50", help="минимум расхода за окно в валюте аккаунта")
    c = sub.add_parser("coverage")
    c.add_argument("path")
    d = sub.add_parser("cooldown")
    d.add_argument("journal", help="журнал изменений (applied-changes) в Markdown")
    d.add_argument("--object", nargs="+", required=True, help="ID объектов, на которых задан бюджет")
    d.add_argument("--now", required=True, help="текущее время с часовым поясом")
    args = parser.parse_args(argv)
    commands = {"metrics": cmd_metrics, "fatigue": cmd_fatigue, "coverage": cmd_coverage, "cooldown": cmd_cooldown}
    try:
        result = commands[args.command](args)
    except (OSError, ValueError, csv.Error) as exc:
        print(json.dumps({"status": "invalid", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
