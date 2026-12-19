"""python3 -B -m unittest discover -s tests"""
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))
import validate_run  # noqa: E402

SKILL_OF = {"00-lead-orchestrator": "meta-lead-orchestrator", "01-data-auditor": "meta-data-auditor",
            "02-structure-budget": "meta-structure-budget", "03-creative-loop": "meta-creative-loop",
            "04-ad-copy": "meta-ad-copy"}
CSV_HEAD = "Reporting starts,Reporting ends,Campaign name,Amount spent (USD),Impressions,"


def action(value, kind="omni_purchase", **windows):
    return dict(action_type=kind, value=value, **windows)


def row(i, spend="100", purchases=None, start="2026-12-01", stop="2026-12-14", campaign="c1", **extra):
    out = dict(campaign_id=campaign, adset_id=str(i), adset_name="S%s" % i, date_start=start, date_stop=stop,
               spend=spend, impressions="10000", reach="5000", inline_link_clicks="100", account_currency="USD")
    if purchases is not None:
        out["actions"] = [action(purchases)]
        out["action_values"] = [action(str(int(purchases) * 50))]
    out.update(extra)
    return out


def obj(i, stage="SUCCESS", start="2026-11-01", status="ACTIVE", **extra):
    return dict(id=str(i), start_time=start + "T00:00:00+0000", effective_status=status,
                learning_stage_info={"status": stage}, **extra)


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir, self.count = Path(tmp.name), 0

    def file(self, content):
        self.count += 1
        path = self.dir / ("f%d" % self.count)
        path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")
        return str(path)

    def run_script(self, name, *args):
        env = dict(os.environ, HOME=str(self.dir))
        done = subprocess.run([sys.executable, "-B", str(SCRIPTS / name)] + list(args),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        out, err = done.stdout.decode("utf-8"), done.stderr.decode("utf-8")
        self.assertNotIn("Traceback", err)
        return done.returncode, out, err

    def diag(self, *args):
        _, out, err = self.run_script("math_diagnostics.py", *args)
        return json.loads(out or err)

    def metrics(self, rows, *args):
        return self.diag("metrics", self.file(rows if isinstance(rows, str) else {"data": rows}), *args)

    def entity(self, result, key):
        return next(e for e in result["entities"] if e["id"] == key)


class Windows(Base):
    def test_different_start_dates(self):
        r = self.metrics([row(1, purchases="2"), row(2, purchases="2", start="2026-12-10")])
        self.assertEqual(r["status"], "ok")
        self.assertEqual(r["window"], {"start": "2026-12-01", "stop": "2026-12-14", "days": 14})
        self.assertEqual(self.entity(r, "2")["window_days"], 5)
        self.assertTrue(any("разные периоды" in w for w in r["warnings"]))

    def test_overlap_inside_entity_rejected(self):
        self.assertEqual(self.metrics([row(1), row(1, start="2026-12-08")])["status"], "invalid")

    def test_campaign_days_are_unique_not_summed(self):
        r = self.metrics([row(1, start="2026-12-11"), row(2, start="2026-12-12")], "--level", "campaign")
        self.assertEqual(r["entities"][0]["window_days"], 4)
        self.assertEqual(r["entities"][0]["change_gate"]["status"], "BLOCKED")

    def test_freeze_boundary(self):
        for start, status in (("2026-12-08", "OPEN"), ("2026-12-09", "BLOCKED")):
            r = self.metrics([row(1)], "--objects", self.file([obj(1, start=start)]))
            self.assertEqual(r["entities"][0]["change_gate"]["status"], status, start)


class Actions(Base):
    def test_row_without_actions_is_zero(self):
        r = self.metrics([row(1, purchases="4"), row(2)])
        self.assertEqual((r["account"]["conversions"], r["account"]["cpa"], r["account"]["roas"]), (4, 50, 1))
        self.assertEqual(self.entity(r, "2")["metrics"]["conversions"], 0)

    def test_event_never_seen_stays_missing(self):
        self.assertIsNone(self.metrics([row(1), row(2)])["account"]["conversions"])

    def test_aliases_not_summed(self):
        r = self.metrics([row(1, actions=[action("5", "purchase"), action("5")])])
        self.assertEqual(r["account"]["conversions"], 5)

    def test_empty_response(self):
        self.assertEqual(self.metrics([])["status"], "no_data")

    def test_mixed_attribution_not_summed(self):
        r = self.metrics([row(1, purchases="4", attribution_setting="a"), row(2, purchases="4", attribution_setting="b")])
        self.assertIsNone(r["account"]["conversions"])


class Objects(Base):
    def test_unmatched_warning_and_fields(self):
        objects = self.file([obj(1, daily_budget="5000", status="ACTIVE")])
        r = self.metrics([row(1), row(2)], "--objects", objects)
        self.assertTrue(any("сматчилось 1 из 2" in w for w in r["warnings"]))
        e = self.entity(r, "1")
        self.assertEqual((e["effective_status"], e["daily_budget"], e["daily_budget_api_units"]), ("ACTIVE", 50, 5000))
        self.assertIsNone(self.entity(r, "2")["daily_budget"])

    def test_zero_decimal_currency(self):
        r = self.metrics([row(1, account_currency="JPY")], "--objects", self.file([obj(1, daily_budget="5000")]))
        self.assertEqual(r["entities"][0]["daily_budget"], 5000)

    def rollup(self, *adsets):
        return self.metrics([row(1), row(2)], "--level", "campaign", "--objects", self.file(list(adsets)))["entities"][0]

    def test_campaign_blocked_by_learning_adset(self):
        e = self.rollup(obj(1, campaign_id="c1", daily_budget="3000"),
                        obj(2, "LEARNING", campaign_id="c1", daily_budget="2000"))
        self.assertEqual((e["id"], e["change_gate"]["status"], e["daily_budget"]), ("c1", "BLOCKED", 50))
        self.assertIn("статус обучения: learning", e["change_gate"]["reasons"])

    def test_campaign_ignores_paused_learning_adset(self):
        e = self.rollup(obj(1, campaign_id="c1", daily_budget="3000"),
                        obj(2, "LEARNING", status="PAUSED", campaign_id="c1", daily_budget="2000"))
        self.assertEqual((e["change_gate"]["status"], e["daily_budget"]), ("OPEN", 30))


class HardCap(Base):
    def cap(self, cap, *objects, **kw):
        args = ["--objects", self.file(list(objects))] if objects else []
        return self.metrics([row(1, spend=kw.get("spend", "140"))], "--daily-hard-cap", cap, *args)["hard_cap_alert"]

    def test_budget_sum_includes_objects_without_insights(self):
        self.assertIs(self.cap("100", obj(1, daily_budget="6000"), obj(9, daily_budget="5000")), True)

    def test_paused_excluded(self):
        self.assertIs(self.cap("100", obj(1, daily_budget="6000"), obj(9, status="PAUSED", daily_budget="5000")), False)

    def test_average_spend(self):
        self.assertIs(self.cap("100", spend="1500"), True)   # 1500 / 14 = 107

    def test_unknown_budget_is_null_not_false(self):
        self.assertIsNone(self.cap("100"))
        self.assertIsNone(self.cap("100", obj(1)))


class CsvLeads(Base):
    def leads(self, header, values, *args):
        text = CSV_HEAD + header + "\n2026-12-01,2026-12-14,A,100,1000," + values + "\n"
        r = self.metrics(text, "--event", "lead", *args)
        return r["account"]["conversions"], r["warnings"]

    def test_columns(self):
        self.assertEqual(self.leads("Leads,Purchases", "8,3")[0], 8)
        self.assertEqual(self.leads("Website leads,On-Facebook leads", "5,3")[0], 8)
        self.assertEqual(self.leads("Results,Result indicator", "8,actions:lead")[0], 8)

    def test_not_leads(self):
        self.assertIsNone(self.leads("Results,Result indicator", "8,actions:link_click")[0])
        self.assertIsNone(self.leads("Purchases", "8")[0])

    def test_partial_parts(self):
        self.assertIsNone(self.leads("Website leads,On-Facebook leads", "5,")[0])
        self.assertEqual(self.leads("Website leads,On-Facebook leads", "5,", "--blank-is-zero")[0], 5)

    def test_purchase_still_works(self):
        r = self.metrics(CSV_HEAD + "Purchases\n2026-12-01,2026-12-14,A,100,1000,4\n")
        self.assertEqual(r["account"]["cpa"], 25)


class Fatigue(Base):
    def test_frequency_column_without_reach(self):
        head = "Reporting starts,Reporting ends,Ad name,Amount spent (USD),Impressions,Link clicks,Frequency\n"
        recent = self.file(head + "2026-12-08,2026-12-14,A,300,20000,200,4.1\n")
        base = self.file(head + "2026-12-01,2026-12-07,A,300,20000,400,2.0\n")
        ad = self.diag("fatigue", recent, base)["ads"][0]
        self.assertEqual((ad["verdict"], ad["frequency"]), ("fatigued", 4.1))


class JsonToMd(Base):
    def test_video_metrics(self):
        path = self.file({"data": [{"ad_name": "A", "actions": [action("90", "video_view"), action("1", "zzz")],
                                    "video_thruplay_watched_actions": [action("40", "video_view")],
                                    "video_p25_watched_actions": [action("60", "video_view")]}]})
        out = self.run_script("json_to_md.py", path)[1]
        self.assertIn("| ad_name | actions.video_view | video_thruplay_watched_actions | video_p25_watched_actions |", out)
        self.assertIn("| A | 90 | 40 | 60 |", out)
        self.assertNotIn("zzz", out)
        self.assertIn("| 60 |", self.run_script("json_to_md.py", path, "--fields", "video_p25_watched_actions")[1])


class Export(Base):
    def test_run(self):
        run = self.dir / "2026-12-18-x"
        run.mkdir()
        (run / "01-audit.md").write_text("аудит", encoding="utf-8")
        (run / "raw.json").write_text("СЫРОЕ", encoding="utf-8")
        code, out, _ = self.run_script("export_review.py", "run", str(run) + "/")
        target = self.dir / "Downloads" / "meta-run-2026-12-18-x.txt"
        self.assertEqual((code, out.strip()), (0, str(target)))
        text = target.read_text(encoding="utf-8")
        self.assertIn("аудит", text)
        self.assertIn("change-plan.md: НЕТ В ПРОГОНЕ", text)
        self.assertNotIn("СЫРОЕ", text)

    def test_missing_run(self):
        self.assertEqual(self.run_script("export_review.py", "run", str(self.dir / "nope"))[0], 2)

    def test_system(self):
        self.assertEqual(self.run_script("export_review.py", "system")[0], 0)
        text = (self.dir / "Downloads" / "meta-mediabuying-bundle.txt").read_text(encoding="utf-8")
        self.assertIn("FILE: AGENTS.md", text)
        self.assertIn("FILE: scripts/math_diagnostics.py", text)
        self.assertFalse([line for line in text.splitlines() if line.startswith("FILE: runs/")])


class FatigueWindows(Base):
    def ad(self, i, start, stop, clicks="400", reach="10000"):
        return dict(ad_id=str(i), ad_name="N%s" % i, date_start=start, date_stop=stop, spend="300",
                    impressions="20000", reach=reach, inline_link_clicks=clicks)

    def fatigue(self, recent, base):
        return self.diag("fatigue", self.file(recent), self.file(base))

    def test_late_ads_do_not_break_report(self):
        r = self.fatigue(
            [self.ad(1, "2026-12-08", "2026-12-14", "200", "5000"), self.ad(2, "2026-12-11", "2026-12-14"),
             self.ad(3, "2026-12-08", "2026-12-14"), self.ad(4, "2026-12-08", "2026-12-14")],
            [self.ad(1, "2026-12-01", "2026-12-07"), self.ad(3, "2026-12-05", "2026-12-07")])
        ads = {a["id"]: a for a in r["ads"]}
        self.assertEqual({k: a["verdict"] for k, a in ads.items()},
                         {"1": "fatigued", "2": "partial_window", "3": "partial_window", "4": "no_baseline"})
        self.assertEqual((ads["2"]["window_days_recent"], ads["2"]["window_days_baseline"]), (4, None))
        self.assertEqual((ads["3"]["window_days_recent"], ads["3"]["window_days_baseline"]), (7, 3))
        self.assertEqual(r["partial_window"], ["2", "3"])

    def test_short_files_are_partial_not_error(self):
        r = self.fatigue([self.ad(1, "2026-12-12", "2026-12-14")], [self.ad(1, "2026-12-09", "2026-12-11")])
        self.assertEqual(r["ads"][0]["verdict"], "partial_window")

    def test_duplicates_overlap_and_unequal_rejected(self):
        a, b = self.ad(1, "2026-12-08", "2026-12-14"), self.ad(1, "2026-12-01", "2026-12-07")
        self.assertEqual(self.fatigue([a, a], [b])["status"], "invalid")
        self.assertEqual(self.fatigue([a], [self.ad(1, "2026-12-02", "2026-12-08")])["status"], "invalid")
        self.assertEqual(self.fatigue([a], [self.ad(1, "2026-11-24", "2026-12-07")])["status"], "invalid")


class CampaignsAndAdsets(Base):
    def setUp(self):
        super().setUp()
        self.rows = [row(1), row(2), row(3, campaign="c2")]
        self.adsets = [obj(1, campaign_id="c1"), obj(2, "LEARNING", campaign_id="c1"),
                       obj(3, campaign_id="c2", daily_budget="3000"),
                       obj(4, campaign_id="c2", daily_budget="1000", status="PAUSED")]

    def campaign(self, key, **extra):
        return dict(id=key, start_time="2026-10-01T00:00:00+0000", status="ACTIVE", effective_status="ACTIVE", **extra)

    def both(self, campaigns, *args):
        return self.metrics(self.rows, "--objects", self.file({"data": campaigns}), self.file({"data": self.adsets}),
                            "--daily-hard-cap", "100", *args)

    def test_cbo_plus_abo(self):
        r = self.both([self.campaign("c1", daily_budget="5000"), self.campaign("c2")], "--level", "campaign")
        c1, c2 = self.entity(r, "c1"), self.entity(r, "c2")
        self.assertEqual((c1["daily_budget"], c1["budget_level"], c1["status"], c1["change_gate"]["status"]),
                         (50, "campaign", "ACTIVE", "BLOCKED"))
        self.assertEqual((c2["daily_budget"], c2["budget_level"], c2["change_gate"]["status"]), (30, "adset", "OPEN"))
        self.assertEqual(r["hard_cap"]["active_daily_budget_sum"], 80)
        self.assertIs(r["hard_cap_alert"], False)

    def test_no_double_count_when_both_levels_have_budget(self):
        self.adsets[0]["daily_budget"] = "5000"
        r = self.both([self.campaign("c1", daily_budget="5000"), self.campaign("c2")], "--level", "campaign")
        self.assertEqual(r["hard_cap"]["active_daily_budget_sum"], 80)

    def test_adset_level_and_repeated_flag(self):
        r = self.metrics(self.rows, "--level", "adset", "--daily-hard-cap", "100",
                         "--objects", self.file([self.campaign("c1", daily_budget="5000"), self.campaign("c2")]),
                         "--objects", self.file(self.adsets))
        e = self.entity(r, "1")
        self.assertEqual((e["daily_budget"], e["budget_level"]), (None, "campaign"))
        self.assertEqual(r["hard_cap"]["active_daily_budget_sum"], 80)
        self.assertIs(r["hard_cap_alert"], False)

    def test_paused_campaign_ignored(self):
        paused = dict(self.campaign("c2"), status="PAUSED", effective_status="PAUSED")
        r = self.both([self.campaign("c1", daily_budget="5000"), paused], "--level", "campaign")
        self.assertEqual(r["hard_cap"]["active_daily_budget_sum"], 50)

    def test_lifetime_budget(self):
        r = self.both([self.campaign("c1", lifetime_budget="90000"), self.campaign("c2")], "--level", "campaign")
        self.assertTrue(any("lifetime_budget" in w and "c1" in w for w in r["warnings"]))
        self.assertEqual(r["hard_cap"]["active_lifetime_budgets"], [{"id": "c1", "lifetime_budget": 900}])
        self.assertEqual(r["hard_cap"]["active_daily_budget_sum"], 30)
        self.assertIsNone(r["hard_cap_alert"])
        self.assertEqual(self.entity(r, "c1")["lifetime_budget"], 900)

    def test_campaigns_only_warns_about_learning(self):
        r = self.metrics(self.rows, "--level", "campaign", "--objects", self.file([self.campaign("c1"), self.campaign("c2")]))
        self.assertTrue(any("статус обучения неизвестен" in w for w in r["warnings"]))


class Video(Base):
    def test_api(self):
        video = row(1, actions=[action("3000", "video_view")],
                    video_thruplay_watched_actions=[action("600", "video_view")])
        r = self.metrics([video, row(2)])
        for m in (r["account"], self.entity(r, "1")["metrics"]):     # статика не разбавляет итог
            self.assertEqual((m["hook_rate_pct"], m["hold_rate_pct"]), (30, 20))
        self.assertIsNone(self.entity(r, "2")["metrics"]["hook_rate_pct"])

    def test_omitted_thruplay_is_zero_only_if_requested(self):
        views = [action("3000", "video_view")]
        seen = row(1, actions=views, video_thruplay_watched_actions=[action("600", "video_view")])
        r = self.metrics([seen, row(2, actions=views)])
        self.assertEqual(self.entity(r, "2")["metrics"]["hold_rate_pct"], 0)
        r = self.metrics([row(2, actions=views)])
        self.assertIsNone(r["account"]["hold_rate_pct"])
        self.assertIn("hold_rate_pct", r["missing"])

    def test_csv(self):
        r = self.metrics(CSV_HEAD + "3-second video plays,ThruPlays\n2026-12-01,2026-12-14,A,100,1000,250,50\n")
        self.assertEqual((r["account"]["hook_rate_pct"], r["account"]["hold_rate_pct"]), (25, 20))

    def test_no_video_no_noise(self):
        r = self.metrics([row(1, purchases="4")])
        self.assertIsNone(r["account"]["hook_rate_pct"])
        self.assertFalse([m for m in r["missing"] if "video" in m or "rate" in m])


class ValidateRun(Base):
    RULES = ("# Правила\n## Активные\n| ID | Проверка | Должно быть | Область | Слова | Дата |\n|---|---|---|---|---|---|\n"
             "%s\n## Отключённые\n| ID | Проверка | Причина | Дата |\n|---|---|---|---|\n| LR-99 | x | y | z |\n")

    def report(self, role="01", extra=""):
        agent, prefix, _ = validate_run.ROLES[role]
        head = "\n".join("%s: %s" % (k, {"agent": agent, "status": "COMPLETE", "mode": "purchase"}.get(k, "MISSING"))
                         for k in validate_run.HEADER)
        steps = "\n".join("| %s | DONE | metrics.json |" % i for i in validate_run.step_ids(role))
        return ("# Отчёт\n```\n%s\n```\n## Факты\n- F-01\n## Гипотезы\nнет\n## Нет данных (MISSING)\nнет\n"
                "## Контроль исполнения\n| ID | Статус | Доказательство |\n|---|---|---|\n%s\n%s" % (head, steps, extra))

    def check(self, text, role="01", rules=""):
        code, _, err = self.run_script("validate_run.py", role, self.file(text), "--rules", self.file(self.RULES % rules))
        return code, err

    def test_pass_all_roles(self):
        for role in validate_run.ROLES:
            self.assertEqual(self.check(self.report(role), role), (0, ""), role)

    def test_fail(self):
        good = self.report()
        for old, new, message in (
                ("currency: MISSING\n", "", "нет поля currency"),
                ("mode: purchase\n", "", "нет поля mode"),
                ("mode: purchase", "mode: mof", "допустимо: purchase, tof"),
                ("window: MISSING", "window:", "поле window пустое"),
                ("agent: 01-data-auditor", "agent: 02-structure-budget", "ожидается"),
                ("| AU-03 | DONE | metrics.json |\n", "", "нет обязательного шага AU-03"),
                ("| AU-03 | DONE | metrics.json |", "| AU-03 | DONE | |", "AU-03, пустое"),
                ("| AU-03 | DONE | metrics.json |", "| AU-03 | DONE |", "AU-03, пустое"),
                ("| AU-03 | DONE |", "| AU-03 | OK |", "AU-03, статус"),
                ("## Гипотезы\nнет", "", "нет секции «Гипотезы»"),
                ("## Гипотезы\nнет", "## Гипотезы", "секция «Гипотезы» пустая"),
                ("## Контроль исполнения", "## Прочее", "нет секции «Контроль")):
            self.assertIn(old, good)
            code, err = self.check(good.replace(old, new))
            self.assertEqual(code, 1, message)
            self.assertIn(message, err)

    def test_table_inside_code_block_does_not_count(self):
        text = self.report().replace("## Контроль исполнения", "```\n## Контроль исполнения") + "\n```\n"
        self.assertEqual(self.check(text)[0], 1)

    def test_learned_rules(self):
        rules = "| LR-01 | a | ДА | audit | x | d |\n| LR-02 | a | ДА | creative | x | d |\n| LR-03 | a | ДА | all | x | d |"
        code, err = self.check(self.report(), rules=rules)
        self.assertEqual(code, 1)
        self.assertIn("LR-01", err)
        self.assertIn("LR-03", err)
        self.assertNotIn("LR-02", err)
        self.assertNotIn("LR-99", err)
        rows = "| LR-01 | DONE | ДА, ожидалось ДА |\n| LR-03 | DONE | ДА, ожидалось ДА |\n"
        self.assertEqual(self.check(self.report(extra=rows), rules=rules), (0, ""))
        self.assertIn("неизвестная область", self.check(self.report(), rules="| LR-01 | a | ДА | audti | x | d |")[1])

    def test_missing_file(self):
        self.assertEqual(self.run_script("validate_run.py", "01", str(self.dir / "nope.md"), "--rules", "x")[0], 1)

    def test_rules_path_is_mandatory(self):
        code, _, err = self.run_script("validate_run.py", "01", self.file(self.report()))
        self.assertEqual(code, 1)
        self.assertIn("--rules", err)

    def test_ukrainian_headings(self):
        text = self.report()
        for ru, uk in (("## Факты", "## Факти"), ("## Гипотезы", "## Гіпотези"), ("## Нет данных", "## Немає даних"),
                       ("## Контроль исполнения", "## Контроль виконання")):
            text = text.replace(ru, uk)
        self.assertEqual(self.check(text), (0, ""))

    def test_skills_and_real_rules_match_validator(self):
        root = SCRIPTS.parent
        for role, (agent, _, area) in validate_run.ROLES.items():
            text = (root / "skills" / SKILL_OF[agent] / "SKILL.md").read_text(encoding="utf-8")
            for step in validate_run.step_ids(role):
                self.assertIn("| %s |" % step, text)
            errors = []
            validate_run.active_rules(root / "context" / "learned-rules.md", area, errors)
            self.assertEqual(errors, [])


TRANSIT = "offsite_conversion.custom.111"


class Tof(Base):
    """Верх воронки: цена своего события, без метрик покупки."""
    def tof(self, rows, *args):
        return self.metrics(rows, "--mode", "tof", "--event", TRANSIT, *args)

    def rows(self, count="10", start="2026-12-01"):
        return [row(1, start=start, actions=[action(count, TRANSIT), action("40", "landing_page_view")]),
                row(2, start=start, actions=[action("80", "landing_page_view")])]

    def test_cost_and_threshold(self):
        r = self.tof(self.rows(), "--target-cost", "14", "--event-verified-since", "2026-12-01",
                     "--objects", self.file([obj(1), obj(2)]))
        self.assertEqual((r["mode"], r["tof_status"]), ("tof", "VERIFIED"))
        self.assertEqual(r["account"]["cost_per_event"], 20)
        self.assertEqual(r["economics"], {"target_cost": 14, "learning_budget_per_adset_day": 100,
                                          "min_test_spend_per_concept": 42})
        self.assertEqual(self.entity(r, "1")["change_gate"]["status"], "OPEN")
        self.assertEqual(self.entity(r, "2")["metrics"]["conversions"], 0)
        self.assertIsNone(self.entity(r, "2")["metrics"]["cost_per_event"])

    def test_no_purchase_metrics_left(self):
        text = json.dumps(self.tof(self.rows()))
        for name in ('"cpa"', '"roas"', '"mer"', '"break_even_cpa"', '"aov_platform"', '"ncac"'):
            self.assertNotIn(name, text)

    def test_unverified_closes_every_gate(self):
        r = self.tof(self.rows(), "--objects", self.file([obj(1), obj(2, "LEARNING")]))
        self.assertEqual(r["tof_status"], "INVESTIGATE")
        self.assertEqual(self.entity(r, "1")["change_gate"]["status"], "NEEDS_DATA")
        self.assertEqual(self.entity(r, "2")["change_gate"]["status"], "BLOCKED")

    def test_window_before_verification_is_investigate(self):
        self.assertEqual(self.tof(self.rows(), "--event-verified-since", "2026-12-05")["tof_status"], "INVESTIGATE")

    def test_absent_event_is_zero_only_when_verified(self):
        rows = [row(1, actions=[action("40", "landing_page_view")])]
        self.assertIsNone(self.tof(rows)["account"]["conversions"])
        self.assertIsNone(self.tof(rows, "--event-verified-since", "2026-12-05")["account"]["conversions"])
        self.assertEqual(self.tof(rows, "--event-verified-since", "2026-12-01")["account"]["conversions"], 0)
        # Поле actions не запрошено: ноль не доказан даже для подтверждённого события.
        self.assertIsNone(self.tof([row(1)], "--event-verified-since", "2026-12-01")["account"]["conversions"])

    def test_wrong_flags_rejected(self):
        for args in (["--mode", "tof"], ["--mode", "tof", "--event", "landing_page_view"],
                     ["--mode", "tof", "--event", "purchase"],
                     ["--mode", "tof", "--event", TRANSIT, "--target-cpa", "30"],
                     ["--mode", "tof", "--event", TRANSIT, "--event-verified-since", "вчера"],
                     ["--target-cost", "3"], ["--event-verified-since", "2026-12-01"]):
            self.assertEqual(self.metrics(self.rows(), *args)["status"], "invalid", args)

    def test_landing_page_view_is_separate_auxiliary_run(self):
        r = self.metrics(self.rows(), "--event", "landing_page_view")
        self.assertEqual((r["mode"], r["account"]["conversions"]), ("purchase", 120))

    def test_purchase_mode_unchanged(self):
        r = self.metrics([row(1, purchases="4")], "--target-cpa", "35", "--aov", "100", "--gross-margin", "40%")
        self.assertEqual((r["mode"], r["account"]["cpa"], r["account"]["roas"]), ("purchase", 25, 2))
        self.assertEqual((r["economics"]["break_even_cpa"], r["economics"]["min_test_spend_per_concept"]), (40, 105))
        self.assertNotIn("tof_status", r)


class Journal(Base):
    HEAD = ("# J\n## Журнал\n| Время | Объект | ID | Поле | Было | Стало | Кто | План | Одобрение | Тег |\n"
            "|---|---|---|---|---|---|---|---|---|---|\n")

    def journal(self, *rows):
        return self.file(self.HEAD + "\n".join("| %s |" % " | ".join(r) for r in rows) + "\n")

    def line(self, time="2026-12-18T12:00-05:00", id="111", field="daily_budget", approval="карточка 5", tag=""):
        return (time, "S1", id, field, "10", "12", "владелец", "CP-1-v1", approval, tag)

    def cooldown(self, now, *rows, **kw):
        return self.diag("cooldown", self.journal(*rows), "--object", kw.get("id", "111"), "--now", now)

    def test_48_hours_boundary_across_timezones(self):
        for now, status in (("2026-12-20T16:59:00+00:00", "BLOCKED"), ("2026-12-20T17:00:00Z", "OPEN")):
            self.assertEqual(self.cooldown(now, self.line())["objects"][0]["status"], status, now)

    def test_latest_budget_change_wins(self):
        r = self.cooldown("2026-12-21T00:00Z", self.line("2026-12-20T00:00Z"), self.line("2026-12-01T00:00Z"))
        self.assertEqual(r["objects"][0]["hours_since"], 24)

    def test_unknown_object_is_not_open(self):
        self.assertEqual(self.cooldown("2026-12-30T00:00Z", self.line(), id="222")["objects"][0]["status"], "NEEDS_DATA")
        self.assertEqual(self.cooldown("2026-12-30T00:00Z")["objects"][0]["status"], "NEEDS_DATA")

    def test_status_change_does_not_start_budget_cooldown(self):
        self.assertEqual(self.cooldown("2026-12-18T18:00-05:00", self.line(field="status"))["objects"][0]["status"], "OPEN")

    def test_bad_time_rejected(self):
        self.assertEqual(self.cooldown("2026-12-30T00:00", self.line())["status"], "invalid")
        self.assertEqual(self.cooldown("2026-12-30T00:00Z", self.line("2026-12-18"))["status"], "invalid")
        self.assertEqual(self.cooldown("2026-12-01T00:00Z", self.line())["status"], "invalid")

    def validate(self, *rows):
        code, _, err = self.run_script("validate_run.py", "journal", self.journal(*rows))
        return code, err

    def test_journal_validation(self):
        self.assertEqual(self.validate(self.line()), (0, ""))
        self.assertEqual(self.validate(), (0, ""))
        self.assertIn("время", self.validate(self.line("2026-12-18"))[1])
        self.assertIn("approval", self.validate(self.line(approval=""))[1])
        self.assertIn("неизвестный тег", self.validate(self.line(tag="OVERRIDE"))[1])

    def test_human_override_needs_order_risk_and_confirmation(self):
        full = "order: «подними сейчас», комментарий 5; risk: 3 дня, обучение заново; confirm: «да», комментарий 7"
        self.assertEqual(self.validate(self.line(approval=full, tag="HUMAN_OVERRIDE")), (0, ""))
        for part in ("order", "risk", "confirm"):
            for broken in (full.replace(part + ":", ""), re.sub(part + r": [^;]+", part + ": ", full)):
                code, err = self.validate(self.line(approval=broken, tag="HUMAN_OVERRIDE"))
                self.assertEqual(code, 1, broken)
                self.assertIn("HUMAN_OVERRIDE", err)


class CopyCheck(Base):
    def check(self, **item):
        base = dict(id="T-01", placement="facebook_feed", primary="a" * 150, headline="b" * 27)
        code, out, _ = self.run_script("copy_check.py", self.file([dict(base, **item)]))
        return code, json.loads(out)["ads"][0]

    def test_boundaries(self):
        self.assertEqual(self.check()[0], 0)
        self.assertEqual(self.check(primary="a" * 151)[0], 1)
        self.assertEqual(self.check(headline="b" * 28)[0], 1)
        self.assertEqual(self.check(placement="instagram_reels", primary="a" * 45, headline="x")[0], 1)

    def test_decomposed_letters_count_once(self):
        self.assertEqual(self.check(primary="и\u0306" * 150)[1]["chars"]["primary"], 150)

    def test_unknown_limit_is_said_not_passed_silently(self):
        code, ad = self.check(placement="facebook_reels", primary="a" * 900)
        self.assertEqual(code, 0)
        self.assertTrue(any("900" in n for n in ad["not_checked"]))

    def test_bad_input(self):
        self.assertEqual(self.check(placement="tiktok")[0], 1)
        self.assertEqual(self.check(primary=" ")[0], 1)
        self.assertEqual(self.run_script("copy_check.py", self.file("[]"))[0], 2)


class Repository(unittest.TestCase):
    ROOT = SCRIPTS.parent

    def test_manifest_matches_folders(self):
        listed = json.loads((self.ROOT / ".claude-plugin/plugin.json").read_text(encoding="utf-8"))["skills"]
        self.assertEqual(sorted(listed), sorted("./skills/" + p.parent.name for p in self.ROOT.glob("skills/*/SKILL.md")))

    def test_skills_are_short_and_named_as_folder(self):
        for path in self.ROOT.glob("skills/*/SKILL.md"):
            lines = path.read_text(encoding="utf-8").splitlines()
            self.assertLessEqual(len(lines), 200, path)
            self.assertEqual(lines[1], "name: " + path.parent.name)

    def test_paths_in_skills_exist(self):
        for path in self.ROOT.glob("skills/*/*.md"):
            text = path.read_text(encoding="utf-8")
            for rel in re.findall(r"(?:\$META|\$\{CLAUDE_PLUGIN_ROOT\})/([\w./-]+)", text):
                self.assertTrue((self.ROOT / rel).exists(), "%s: %s" % (path, rel))

    def test_copy_limits_match_reference(self):
        text = (self.ROOT / "skills/meta-ad-copy/REFERENCE.md").read_text(encoding="utf-8")
        for label, primary, headline in (("Facebook, лента", "50–150", "27"), ("Instagram, лента", "125", "40"),
                                         ("Facebook Stories", "125", "40"), ("Instagram Stories", "125", "–"),
                                         ("Instagram Reels", "44", "–")):
            self.assertIn("| %s | %s | %s |" % (label, primary, headline), text)

    def test_context_templates_are_empty(self):
        rules = []
        for name, title in (("learned-rules.md", "Активные"), ("winners-log.md", "Победители"), ("applied-changes.md", "Журнал")):
            parts = validate_run.sections((self.ROOT / "context" / name).read_text(encoding="utf-8"))
            rules += validate_run.table(validate_run.find(parts, (title,)))
        self.assertEqual(rules, [])
        product = (self.ROOT / "context/product-context.md").read_text(encoding="utf-8")
        for line in product.splitlines():
            if "★" in line and line.startswith("| ★"):
                self.assertEqual(line.split("|")[2].strip(), "MISSING", line)

    def test_no_private_data(self):
        """Публичный репозиторий: ни ID кабинетов, ни ключей, ни чужих ссылок."""
        allowed = ("facebook.com", "developers.facebook.com", "elevarus.com", "jonloomer.com", "github.com")
        for path in self.ROOT.rglob("*"):
            if not path.is_file() or ".git" in path.parts or path.suffix == ".pyc":
                continue
            text = path.read_text(encoding="utf-8")
            self.assertIsNone(re.search(r"act_\d|EAA[A-Za-z0-9]{10}|\b\d{12,}\b|/Use" + "rs/", text), path)
            self.assertIsNone(re.search("gree" + "spi", text, re.I), path)
            for host in re.findall(r"https?://([^/\s)`\"']+)", text):
                self.assertTrue(host.endswith(allowed), "%s: %s" % (path, host))


if __name__ == "__main__":
    unittest.main()
