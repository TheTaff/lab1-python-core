# ЛР 4. Надёжность и релиз

Траектория **Python Core**, основной уровень. Пакет `labcheck 1.0.0` принимает учебные сдачи с AI-декларацией, ведёт журнал попыток в SQLite и хранит один итоговый отчёт на задание. Преподаватель смотрит основания и фиксирует решение отдельной командой. Нужен Python 3.11+ и стандартная библиотека.

## Сборка wheel

Запускать в PowerShell из каталога `lab4`:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-build.txt
$env:SOURCE_DATE_EPOCH = "1797206400"
.\.venv\Scripts\python.exe -m pip wheel --no-build-isolation --no-deps --wheel-dir dist .
```

Чтобы проверить установку вне репозитория, перенеси wheel и папку `data` в пустой каталог и выполни команды уже там:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --no-index .\labcheck-1.0.0-py3-none-any.whl
$labcheck = ".\.venv\Scripts\labcheck.exe"
& $labcheck submit data/submissions.jsonl
$run = &$labcheck analyze sub-002 --analyzer ast_template --idempotency-key review-demo | ConvertFrom-Json
$report =$run.jobs[0].report_id
& $labcheck report$report
& $labcheck decide$report --teacher-id teacher-01 --outcome needs_clarification --rationale "Уточнить происхождение фрагмента" --feedback "Опишите, как обработали входные данные"
& $labcheck decide$report --teacher-id teacher-02 --outcome no_issue
& $labcheck student-report$report --student-id student-02
```

Команда `report` показывает результат анализа, AI-декларацию и историю решений преподавателя. В `student-report` студент видит анализ своей работы, статусы решений и текст из `--feedback`. Внутреннее обоснование передаётся через `--rationale` — для `policy_violation` оно обязательно. Это учебная модель ролей на доверенном рабочем месте.

Для попарного сравнения работ можно запустить `analyze` с другим ключом и `--analyzer peer_similarity`. Преподаватель получает до пяти похожих сдач по тому же заданию с диапазонами обеих работ. Собственные работы студента не попадают в выдачу, а чужие ID и основания скрыты в студенческом отчёте. Анализ берёт срез сдач на момент постановки задания, поэтому для новых работ нужен другой ключ идемпотентности.

## Повторы и обработка сбоев

Команда `analyze` сначала сохраняет весь пакет в журнал, а затем запускает обработчики. Повтор с тем же `idempotency-key` и теми же входными данными/конфигом вернёт уже созданное задание, а изменение нагрузки или параметров для того же ключа даст `conflict`. Число рабочих потоков задаётся через `--workers` (по умолчанию 3), лимит незавершённых задач в журнале — через `--queue-limit` (по умолчанию 100).

Пример политики повторов лежит в `data/retry.json`. `max_attempts` считает первую попытку тоже. Для временных сбоев задержка растёт по экспоненте с добавлением случайного `jitter` и режется потолком в 60 секунд. Постоянная ошибка — `invalid_code`, временная — `dependency_unavailable`. Если задание уже дошло до терминального статуса, для повторного запуска нужен новый ключ.

Каждая попытка крутится в отдельном дочернем процессе, и `timeout_seconds` учитывает его старт. Если время вышло, процесс завершается принудительно, а попытка получает статус `timeout`. Из другого окна терминала можно посмотреть ID через `status` и остановить задачу командой `cancel JOB_ID` — при отмене активного анализа дочерний процесс гасится, а результат отменённой попытки не сохраняется.

Проверка из папки `lab4` с исходниками:

```powershell
$env:PYTHONPATH = "src"
python -m labcheck.cli --db faults.sqlite3 submit data/submissions.jsonl
python -m labcheck.cli --db faults.sqlite3 --log-json analyze sub-001 sub-002 sub-003 --analyzer fault_demo --retry-config data/retry.json --idempotency-key faults-demo
python -m labcheck.cli --db faults.sqlite3 diagnostics
```

Здесь `sub-001` проходит сразу, `sub-002` тратит три попытки, а `sub-003` падает на первой постоянной ошибке; при наличии ошибок команда завершается с кодом 1. `diagnostics` читает журнал после перезапуска, а `status JOB_ID` и `diagnostics --job-id JOB_ID` позволяют посмотреть конкретное задание и его попытки.

## Сбой и восстановление

Для проверки падений лучше брать отдельный файл БД. Вспомогательный скрипт выводит ID задания и завершает процесс с кодом 73:

```powershell
python -m labcheck.cli --db crash.sqlite3 submit data/submissions.jsonl
python examples/crash_once.py --at before_save --db crash.sqlite3 analyze sub-001 --idempotency-key crash-before
python -m labcheck.cli --db crash.sqlite3 resume
python examples/crash_once.py --at after_commit --db crash.sqlite3 analyze sub-002 --idempotency-key crash-after
python -m labcheck.cli --db crash.sqlite3 resume
python -m labcheck.cli --db crash.sqlite3 analyze sub-002 --idempotency-key crash-after
python -m labcheck.cli --db crash.sqlite3 diagnostics
```

Если падение произошло до фиксации результата, после перезапуска попытка помечается как `interrupted`, а `resume` запускает новую при оставшихся попытках. Если сбой случился уже после коммита, `resume` сохраняет готовый результат в истории, и повтор исходного запроса возвращает тот же `report_id`.

## Контракт анализатора и плагины

Свой плагин — это класс с конструктором без аргументов, строками `analyzer_id` (уникальным) и `analyzer_version`, а также методом `analyze(submission, context) -> AnalysisReport`. Модели берутся из `labcheck.models`, контекст — из `labcheck.analyzers`. В `Evidence` указывается `text` или `code` и реальный диапазон строк (нумерация с 1).

Постоянные ошибки поднимаются через `AnalyzerError`, временные — через `TransientAnalyzerError` (для временной недоступности зависимости используется код `dependency_unavailable`) из `labcheck.errors`. Обработчики при повторах должны быть идемпотентны и не исполнять код из сдачи.

```powershell
$env:PYTHONPATH = "src;examples"
python -m labcheck.cli --db plugin.sqlite3 submit data/submissions.jsonl
python -m labcheck.cli --db plugin.sqlite3 analyze sub-001 --plugin review_plugin:CodeLines --analyzer code_lines --idempotency-key plugin-demo
python -m unittest discover -s tests -v
```

Прогнать регрессии по предыдущим лабораторным из каталога `lab4`:

```powershell
python examples/check_regressions.py
```

Для тестов из набора ЛР 1 в окружении нужен `pytest`; каждый набор запускается со своей версией пакета `labcheck`.

## Backup и restore SQLite

```powershell
& $labcheck --db labcheck-v1.sqlite3 backup snapshot.sqlite3
& $labcheck --db restored.sqlite3 restore snapshot.sqlite3
& $labcheck --db restored.sqlite3 report$report
```

Резервная копия снимается через SQLite Backup API. При восстановлении база записывается в новый файл с проверкой целостности и внешних ключей (схема версии 1).

Подробности по БД, экспериментам и ограничениям — в [REPORT.md](REPORT.md), участие ИИ описано в [AI_USAGE.md](AI_USAGE.md).