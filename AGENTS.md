# Meta Ads: навыки отдела медиабаинга

Правила, роли, режимы и формат отчёта: [skills/meta-ads-rules/SKILL.md](skills/meta-ads-rules/SKILL.md). Прочитай их первыми. Здесь только правила для тех, кто меняет репозиторий.

- **Репозиторий публичный.** Только код, инструкции и пустые шаблоны `context/`. Названия компании, цифр, маржи, ссылок, ID и логов здесь нет. Реальные `product-context`, `learned-rules`, `winners-log` и `applied-changes` хранятся в приватном пространстве.
- Каждый `SKILL.md` не длиннее 200 строк.
- ID шагов (`OR`, `AU`, `ST`, `CR`, `CP` 01–06) связаны с `validate_run.py`; веса проверок в `skills/meta-data-auditor/REFERENCE.md` с `math_diagnostics.py`; длины текстов в `skills/meta-ad-copy/REFERENCE.md` с `copy_check.py`. Меняются только вместе.
- Human Override описан в `meta-ads-rules`: прямое решение человека выше правила 7 дней, одно предупреждение, подтверждение, тег `HUMAN_OVERRIDE` в журнале.
- Перед коммитом: `python3 -B -m unittest discover -s tests`.
