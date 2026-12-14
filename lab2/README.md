# ЛР 2. Анализ сходства и оценка качества

Траектория: **Python Core**, основной уровень.

Расширение пакета `labcheck` потоковым чтением JSONL, извлечением признаков через `tokenize` и `ast`, сравнением по коэффициенту Жаккара, выдачей top-k и воспроизводимой оценкой качества. Чтение исходных сдач использует модель и валидатор ЛР 1. Код обрабатывается как данные.

## Установка

Нужен Python 3.10 или новее. Сторонних зависимостей нет (используется стандартная библиотека; при наличии можно запускать тесты через `pytest` или `unittest`).

```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -e .
```

## Запуск

```powershell
$env:PYTHONPATH = "src"
python -m unittest discover -s tests -v
python -m labcheck.cli --submissions data/corpus_submissions.jsonl --pairs data/corpus_pairs.jsonl --out data/eval_summary.json
python -m labcheck.cli --top-for s13 --top-k 5 --method ast
python -m labcheck.cli --submissions ../lab1/data/submissions.jsonl --top-for sub-001 --top-k 5
```

Для сдач ЛР 1 идентификатор передаётся в `--top-for`; можно взять любую принятую запись из `../lab1/data/submissions.jsonl`. Некорректные строки пропускаются и перечисляются в `submission_errors`. Пары со ссылкой на пропущенную сдачу исключаются из расчёта и перечисляются в `skipped_pairs`. Top-k выдаёт работы других студентов по тому же заданию, сортируя определённые оценки по убыванию.

## Формат корпуса и пар

Одна строка JSONL в корпусе сдач — одна работа или шаблон задания.

| Поле | Тип | Назначение |
|---|---|---|
| `submission_id` | строка | идентификатор сдачи |
| `assignment_id` | строка | идентификатор задания |
| `student_id` | строка | идентификатор студента |
| `attempt` | число | номер попытки/версии |
| `family_id` | строка | семейство исходного решения (без пересечений между `tune` и `eval`) |
| `code` | строка | исходный код на Python |
| `is_template` | булево | признак разрешённого шаблона (необязательное, по умолчанию `false`) |

Семейства решений разделены между выборками `tune` и `eval` в `data/corpus_pairs.jsonl`. Данные в `data/` учебные, реальных работ студентов в них нет.

## Устройство

```text
src/labcheck/
  models.py      dataclass: Submission, CodeFeatures, PairComparison, EvidenceSpan
  pipeline.py    потоковое чтение JSONL, токены, шаблоны и эквивалентные варианты нормализации AST
  similarity.py  Jaccard по 3-граммам, правила сравнения, откат при SyntaxError, evidence
  eval_bench.py  подбор порога на tune, метрики на eval, cProfile, tracemalloc и бенчмарк
  cli.py         запуск оценки качества и профилирования с сохранением отчёта в JSON
tests/
  test_lab2.py   контрактные и модульные тесты
REPORT.md        отчёт с метриками, разбором ошибок и замерами времени/памяти
AI_USAGE.md      отметка об использовании ИИ
```

### Правила сравнения и граничные случаи

| Кейс | Поведение |
|---|---|
| Пустое объединение 3-грамм | Возвращается `score = None` (`null` в JSON) с причиной `insufficient_data_empty_union` |
| Разрешённый шаблон (`template_only`) | Общие 3-граммы шаблона выделяются отдельно; совпадение только по шаблону не выставляет `review_required` |
| `SyntaxError` или `IndentationError` | Откат на токены с токеновым порогом и объяснением в `reason`. Сохраняются токены, прочитанные до ошибки |
| `self-match` и повторные сдачи | `self-match` исключён; повторные версии одного студента в одном `assignment_id` учитываются отдельно |
| Evidence | `start_line` и `end_line` относятся к левой сдаче, `right_start_line` и `right_end_line` к правой. Для AST диапазон охватывает исходные операторы, содержащие 3-грамму |
