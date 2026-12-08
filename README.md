# Sourcefolio

Рабочее название локальной системы, которая превращает сохранённые TikTok-видео, слайдшоу и другие источники не в очередную базу саммари, а в **архив доказательств, личный контекст и историю решений**.

> Реализованы evidence-ядро, resumable ingestion, `yt-dlp` video path, отдельный `gallery-dl` slideshow resolver, archive audit, operational capture report, bounded OCR backlog + saved reports, OCR quality evaluation, generated Obsidian cards/overview, lexical search + evaluation, retrieval-only evidence packs + integrity verification и versioned OCR records. Добавлены TikTok-collections pipeline (userscript → `import-collections` → collection indexes, triage dashboards и human `ideas/`), per-collection LLM-каталог (`llm-catalog`), реестр кандидатов и MCP-сервер. Дополнительно выполнены live public surrogate ingest (1 video + 1 slideshow) и real Tesseract на 6 synthetic golden slides. Это не заменяет пилот личного export и human-reviewed качество. ASR/keyframes и wiki-compilers остаются следующими этапами.

## Короткий путь

Минимальный маршрут «импорт → просмотр → разбор → поиск» на synthetic-примере, работает без личного export и без сети. Установка и проверка окружения — в разделе «Быстрый старт» ниже.

```bash
sourcefolio quickstart --demo-dir data/quickstart-demo
sourcefolio serve --archive-dir data/quickstart-demo/archive --derived-dir data/quickstart-demo/derived --vault data/quickstart-demo/vault --open
```

`quickstart` одной командой складывает synthetic capture в демо-архив, генерирует Obsidian-карточки и печатает готовые next-step команды (повтор вернёт `capture_created: false` — архив идемпотентен). `serve` поднимает локальный браузер: архив, triage-запись и вкладка «Поиск» с поиском и ask прямо в интерфейсе — типичная задача «вопрос → источники → excerpts» закрывается без переключения в CLI или Obsidian. CLI-поиск тоже есть: `sourcefolio search "нейронки" --archive-dir data/quickstart-demo/archive --derived-dir data/quickstart-demo/derived`. Куда двигаться дальше:

- реальный TikTok export, видео и слайдшоу — «Быстрый старт» и «TikTok collections → база знаний»;
- human/generated зоны vault и ручные заметки — «База знаний: human и generated зоны»;
- `ask`, `refresh` и регулярный прогон — «Ответы, профили и refresh»; автозапуск refresh по расписанию — `install-schedule` (`--dry-run` печатает команду планировщика без установки);
- локальный браузер и triage — «Локальный браузер архива»;
- фиксация результата решения или просмотра — `outcome-new`/`outcome-list` (human-owned `user_outcome` в `<vault>/outcomes/`) или панель «Итог» в drawer источника прямо в браузере;
- кандидаты в дубли — `dedup-candidates` (read-only отчёт), человеческое решение об объединении — `merge-record`/`merge-list` в `<vault>/merges/`; агент сам ничего не объединяет;
- классификация по своим проектам — «Проекты и классификация» ниже.

## Проекты и классификация

Если у тебя несколько своих проектов (`data/projects.json`), видео классифицируются по ним двумя независимыми сигналами:

- **collection** — дешёвый deterministic: опциональное поле `collections` у проекта в `projects.json` маппит коллекции TikTok на проект (например `"collections": ["Нейронки"]` у midas). Работает мгновенно на всём архиве без LLM.
- **llm** — дорогой: `project-fit` матчит captures на проекты через chat model и накапливает индекс в `data/derived/project-fit/index.json` (fit high/medium/low + feature + why). Это `agent_inference`, не факт.

При совпадении сигналов fit берётся максимальный, пометка `llm+collection`. Что это даёт:

```bash
sourcefolio classify-coverage    # сколько источников классифицировано/нет, per-project counts
sourcefolio search "ноутки" --project midas           # только источники проекта
sourcefolio search "аналоги" --project midas --min-fit medium
```

В браузере (`serve`): chips проектов на карточках архива и результатах поиска, фильтр по проекту в архиве и поиске, секция «Источники проекта» во вкладке проектов (рядом с candidates-аналогами из registry). `classify-coverage` — главная метрика «чего не хватает»: большой `unclassified_sources` означает, что пора прогнать `project-fit` или дописать `collections` в `projects.json`.

## Главная идея

**Archive everything, extract cheaply, compile selectively, research on demand, rebuild syntheses, verify through outcomes.**

- Сохранённое видео — не истина и не обязательство его переработать.
- Raw capture доказывает только то, что источник содержал определённые данные.
- `creator_claim`, `agent_inference`, `external_observation` и `user_outcome` не смешиваются.
- Backlog — candidate pool. Синтез создаётся вокруг реального вопроса, проекта или решения.
- Obsidian — человекочитаемый vault и интерфейс, не очередь задач и не база состояния обработки.
- Загрузчики, модели, поиск и wiki-движки заменяемы. Пользователю принадлежат ID, архив, контракты, ручные связи, контекст, решения и outcomes.

## Что уже работает

1. `SourcePacket` со стабильным `source_id` и content-derived `capture_id`.
2. Потоковое сохранение больших файлов без загрузки всего файла в память.
3. Content-addressed артефакты `art_<sha256>` и защита от перезаписи.
4. Идемпотентный повтор одинакового capture; новая версия capture не затирает прежнюю.
5. Строгие evidence-контракты без универсального «trust score».
6. JSON Schema экспортируется из кода для сменных реализаций.
7. Потоковый TikTok JSON/TXT export parser с сохранением raw entries и дедупликацией.
8. Bounded async worker pool, backpressure, retry с backoff/jitter и thread-offloaded archive.
9. Resumable SQLite jobs/attempts; успешные операции пропускаются, partial/failed повторяются.
10. `yt-dlp` subprocess adapter: site limit, timeouts, process kill, byte/disk limits и sanitized metadata.
11. Dedicated `gallery-dl` slideshow resolver: ordered images, inventory/completeness checks, separate operation key и sanitized metadata.
12. Read-only `archive-audit`: наличие/SHA-256 артефактов и orphan report без автоматического удаления.
13. Generated Obsidian source cards и overview: YAML properties, provenance, limitations, OCR/ASR excerpts и artifact links; human notes не перезаписываются.
14. Lexical search по packets, textual artifacts и derived OCR text; filters и воспроизводимый ranking.
15. `search-evaluate`: judged queries, hit rate, MRR, recall и precision@k.
16. `ExtractionRecord v1`: typed slide/timestamp/text-span locators, request/cache IDs, extractor version/config и immutable derived storage.
17. `ocr-capture` и `ocr-backlog`: bounded Tesseract subprocesses, filters, latest-per-source, limits, failure isolation, idempotent resume и p50/p95 metrics.
18. `capture-report`: read-only operational JSON/Markdown из SQLite jobs/attempts, retries, durations, stale candidates и sanitized recent errors.
19. `evidence-pack`: query-driven JSON/Markdown с ranked sources, snippets, typed locators, artifact links, provenance и limitations — без автоматического ответа.
20. `ocr-backlog --report`: immutable `ocr-backlog-report/v1` с parameters, extractor config, per-item request IDs, failures и resume history.
21. `ocr-evaluate`: golden `ocr-evaluation/v1`, NFKC/casefold/whitespace normalization, exact/CER/WER, empty/failed/missing и per-extractor metrics.
22. `evidence-pack-verify`: schema/reference/provenance checks и optional SHA-256 verification сохранённого pack.
23. `import-collections`: архивирует `collection-capture/v1` metadata-only packets с resumable bounded workers; повтор идемпотентен.
24. `project-obsidian` collection indexes: per-collection `collection-index/v1` со списком видео и извлечёнными repositories (GitHub/GitLab) и hashtags.
25. Triage dashboards (`triage-dashboard/v1`, `inbox`/`keep`/`drop`/`done`) на Dataview и human `ideas/` scaffolding без перезаписи.
26. `llm-catalog`: per-collection `llm-catalog/v1` — дедуплицированный каталог произведений через OpenAI-compatible chat model, cache и явная пометка `agent_inference`.
27. MCP-сервер `sourcefolio-mcp`: CLI как MCP tools для search, evidence packs, collections, Obsidian projection и operational reports.
28. `project-fit`: сопоставление latest captures с проектами пользователя через chat model, накопительный индекс совпадений и per-project briefs `project-fit/v1`.
29. Knowledge-base surfaces: human `ideas/`/`projects/`/`decisions/`, generated `entities/` (repo nodes), `graph/` (Mermaid), `decisions/` index и `projects/` briefs; команды `scaffold-projects`, `decision-new`, `decision-search`, `context` и `project-fit --profiles`.
30. `ask`: единая точка входа — retrieval через search + evidence-pack и optional grounded LLM synthesis только по excerpts; immutable per-run note `answer/v1` в `answers/` с `provenance: agent_inference`, citations и human decision stub.
31. `profile-draft`: черновик human-профиля проекта из его собственного репозитория (README + `pyproject.toml`/`package.json`) с `create_if_absent` и без перезаписи.
32. `refresh`: последовательный прогон `import-collections` (при `--capture`) → `project-fit` (при `--fit`) → `registry-extract` (при `--registry`) → `registry-build` → `project-obsidian` → `context` → `render-ui` с одним combined JSON; без daemon, расписание ручное.
33. `serve`: локальный HTTP-сервер архива — отдаёт тот же браузер, что `render-ui`, вместе с превью-артефактами (Range) и записывает triage/заголовок/«зачем сохранил» прямо в human `ideas/` через `POST /api/note`.
34. Реестр кандидатов: `registry-extract`/`registry-build`/`registry-queue`/`candidate-decide` превращают captures в per-project очередь разработок — заякоренные цитаты, трёхсостоянные вердикты, content-addressed append-only snapshots, human-решения с обязательным `approved_by` и browser-вид «Проекты» (`GET /api/registry`, `POST /api/candidate`). Без auto-accept и без межпроектного ранжирования.
35. `item-note`: описание и теги каждого элемента (`summary`, `value`, `topics`, `kind`, `confidence`, `evidence`) в immutable `item-note/v1`; из них строятся секции карточки источника и generated-индекс `tags/`, а `registry-extract` получает структурированный разбор вместо одной подписи.
36. `visual-note`: визуальное чтение кадров (`layout`, `components`, `palette`, `typography`, `reusable`) в `visual-note/v1`, с проверкой видимого текста против OCR того же кадра.

## Быстрый старт

Требуется Python 3.12+.

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[dev]'
pytest
ruff check .
ruff format --check .
mypy src
```

Внешние инструменты находятся автоматически, без `--executable` и без активации venv: `gallery-dl` и `yt-dlp` (extras `media` и `slides`) ищутся в `PATH`, затем рядом с текущим интерпретатором — extras ставят консольные скрипты именно туда. Tesseract — отдельная нативная установка; на Windows он ищется в `%ProgramFiles%\Tesseract-OCR`, `%ProgramFiles(x86)%\Tesseract-OCR` и `%LOCALAPPDATA%\Programs\Tesseract-OCR`. Языковые данные в комплект не входят: для дефолтного `eng+rus` нужен `rus.traineddata` в tessdata Tesseract, иначе OCR-запись помечается limitation'ом о недостающих языках с подсказкой про `--tessdata-dir`. Флаги `--executable` и `--tessdata-dir` нужны только для нестандартной раскладки.

Проверить окружение одной командой:

```bash
sourcefolio doctor
sourcefolio doctor --format markdown
```

`doctor` показывает, какой инструмент где найден и какой версии (`gallery-dl`, `yt-dlp`, `tesseract` с языками, extras `curl_cffi`/`mcp`), и какие локальные пути отсутствуют (`data/archive`, `data/derived`, `data/vault`, проекты, конфиг модели). `--format markdown` даёт человеческий вид; exit code 1 означает блокер (нет Python 3.12+ или архива), отсутствующий необязательный инструмент печатается как `missing` или `degraded` с подсказкой, что доустановить.

Импортировать synthetic-пример:

```bash
sourcefolio archive-capture \
  examples/manual-capture/manifest.json \
  --archive-dir data/archive
```

Повтор команды вернёт `created: false` и те же идентификаторы. Локальные данные в `data/` не входят в репозиторий.

Проверить TikTok export без записи, затем архивировать saved-item metadata ограниченным worker pool:

```bash
sourcefolio tiktok-inspect \
  examples/tiktok-export/user_data.json \
  --export-timezone Europe/Moscow

sourcefolio tiktok-import \
  examples/tiktok-export/user_data.json \
  --export-timezone Europe/Moscow \
  --concurrency 4
```

`tiktok-import` **не скачивает медиа**: он создаёт resumable backlog и честные partial packets. Повтор той же операции вернёт `skipped` для уже обработанных задач.

Для видео установить optional media dependency и запустить отдельную operation:

```bash
python -m pip install -e '.[media]'
sourcefolio tiktok-download /path/to/user_data.json \
  --concurrency 4 \
  --site-limit 2 \
  --limit 10
```

Докачать само видео для уже архивированных источников (по canonical_url, без export-файла):

```bash
sourcefolio fetch-media \
  --collection нейронки \
  --source-id src_<id> \
  --max-mb 300
```

`fetch-media` пишет новый capture с `original_video` (+ обложка и yt-dlp метаданные), снимает ложную limitation `media capture was not requested`, дубликаты обложек не плодит и идемпотентен по содержимому. `--source-id` повторяется, `--kind` ограничивает типы. Формат по умолчанию — `bv*[height<=1024]+ba/b`: на 6.5-минутном видео это 43.7 MiB вместо 90.1 MiB у `best`, при этом OCR по тем же таймкодам сохраняет 9 из 10 ключевых токенов. `--video-format` переопределяет селектор; для экранов с мелким текстом нужен `bv*[height<=1280]+ba/b`.

Прочитать текст с экрана видео (ffmpeg + Tesseract, без новых зависимостей):

```bash
sourcefolio frames-ocr \
  --source-id src_<id> \
  --interval 4 \
  --max-frames 12 \
  --executable "C:\Program Files\Tesseract-OCR\tesseract.exe" \
  --tessdata-dir data/tessdata
```

`frames-ocr` выбирает кадры через ffmpeg (один на `--interval` секунд, максимум `--max-frames`), прогоняет каждый через Tesseract и пишет derived-записи с типизированным TIMESTAMP-локатором `(start_seconds, end_seconds)` — в `data/derived/extractions/`, raw capture не мутируется. Повтор идемпотентен по request id; ошибки отдельных кадров не роняют прогон.

Транскрипт речи (локальный ASR, optional extra):

```bash
python -m pip install -e '.[asr]'
sourcefolio transcribe \
  --source-id src_<id> \
  --language ru \
  --model small
```

`transcribe` пишет `asr_text`-записи с TIMESTAMP-локаторами: речь разбита на сегменты, повтор идемпотентен по request id, ошибка отдельного сегмента не роняет прогон. `--batch-size` (по умолчанию 8) включает батчинг `BatchedInferencePipeline`: на RTX 3080 это 4.5 s вместо 22.5 s на 6.5-минутном видео, но сегменты становятся грубее (~14 s вместо ~2 s) и текста примерно на 3% меньше; `--batch-size 1` возвращает точные таймкоды. Capture, у которого уже есть `asr_text`-записи, пропускается: смена конфигурации попадает в request id, и без пропуска повторный прогон создал бы дубли сегментов. `--refresh` переписывает. Модель скачивается при первом запуске; extra фиксирует `av<16`, потому что `faster-whisper` 1.2 несовместим с `av>=16`. Без extra команда падает с подсказкой про `.[asr]`.

`item-note` подхватывает этот текст автоматически: в живом тесте кадры дали `agent-desktop`, `npm i -g agent-desktop`, `Acts on refs, not pixels`, `snapshot --app Maps -i`, `--agent-id a1 click "Zoom In"`, а транскрипт — «Верцель выложили в Open Source агент Desktop» и «273 токена вместо почти 4000, примерно в 14 раз дешевле».

`--limit 10` подходит для первого пилота. `tiktok-download` по-прежнему не объявляет slideshow решённым. Вместе с видео архивируется обложка поста (`--write-thumbnail`): она сохраняется как `original_image` и даёт превью в `render-ui`. Для слайдшоу используется отдельная operation:

```bash
python -m pip install -e '.[slides]'
sourcefolio tiktok-slides /path/to/user_data.json \
  --concurrency 4 \
  --site-limit 2 \
  --max-slides 50 \
  --limit 10
```

Resolver отбирает только slideshow tasks и считает capture complete лишь при непрерывной нумерации и совпадении числа images с `imagePost.images`. Иначе сохраняет честный partial. Живой TikTok не вызывается в test suite: оба subprocess-пути проверены fake executables.

Добрать обложки к уже архивированным источникам (нужно для превью в `render-ui`):

```bash
python -m pip install -e '.[media,slides]'
sourcefolio fetch-covers \
  --archive-dir data/archive \
  --collection Нейронки \
  --limit 50
```

`fetch-covers` берёт latest capture каждого источника, скачивает только обложку (`yt-dlp --skip-download --write-thumbnail`, для slideshow — `gallery-dl`) и сохраняет новый capture, который содержит прежние артефакты плюс `original_image`. Исходные captures не меняются. `--collection` повторяется для нескольких коллекций, `--kind` ограничивает типы источников, `--include-existing` перезапускает обработку источников, у которых обложка уже есть. Повторный прогон идемпотентен: источники с обложкой пропускаются. Для `yt-dlp` нужен `curl-cffi` (extra `media`) — без него `--impersonate chrome` не работает.

Добрать слайды к уже архивированным слайдшоу:

```bash
sourcefolio fetch-slides \
  --archive-dir data/archive \
  --collection нейронки \
  --limit 50 \
  --max-slides 50
```

`fetch-slides` скачивает изображения latest capture каждого слайдшоу коллекции в новый capture и не меняет исходные. Подписанные CDN-URL в сохранённых метаданных истекают через несколько дней, поэтому при недоступных URL или пустом `images` свежие прямые ссылки резолвятся через `gallery-dl` (`--executable`, `--timeout`); факт резолва фиксируется в metadata (`image_urls_source: re-resolved`), а расхождение числа картинок с сохранённым списком — в limitations со статусом partial. `--max-slides` ограничивает общее число скачанных изображений за прогон, `--max-mb` — размер одного файла. Повторный прогон идемпотентен.

Пересобрать generated source cards и выполнить baseline search:

```bash
sourcefolio project-obsidian \
  --archive-dir data/archive \
  --derived-dir data/derived \
  --vault data/vault

sourcefolio search "нейронки агенты" \
  --archive-dir data/archive \
  --collection Нейронки \
  --limit 10

sourcefolio evidence-pack "нейронки агенты" \
  --archive-dir data/archive \
  --derived-dir data/derived \
  --format markdown \
  --excerpt-limit 3
```

Cards появляются только в `data/vault/_generated/sourcefolio/source-cards/`, а coverage dashboard — в `.../overview/index.md`; ручные заметки следует хранить вне этого machine-owned пути. Search использует AND для терминов, Unicode casefold и bounded textual artifacts. Он не выполняет OCR сам, но подхватывает уже сохранённые derived records и не присваивает источникам trust score. `evidence-pack` лишь собирает проверяемые ссылки и excerpts: relevance не является истинностью, автоматический ответ не создаётся.

После установки Tesseract с нужными language data можно извлечь OCR из слайдов одного capture. ID берётся из результата search/source card:

```bash
sourcefolio ocr-capture cap_<64-hex> \
  --language eng+rus \
  --concurrency 2 \
  --limit 50

sourcefolio search "текст со слайда"
```

OCR пишет только `data/derived/`, не изменяет raw SourcePacket. Повтор с тем же Tesseract version/config пропускается по request ID; смена языка или версии создаёт новую операцию. Для строгого model cache дополнительно укажите `--tessdata-dir /path/to/tessdata`: SHA-256 traineddata войдёт в request. Без него результат сохраняется с limitation `language data fingerprint unavailable`.

Для bounded batch по backlog используйте `ocr-backlog` (по умолчанию только latest capture на source, 10 captures и 100 slides):

```bash
sourcefolio ocr-backlog \
  --archive-dir data/archive \
  --derived-dir data/derived \
  --collection Нейронки \
  --capture-limit 10 \
  --slide-limit 100 \
  --concurrency 2 \
  --report data/reports/ocr-run-001.json

sourcefolio capture-report \
  --control-db data/control/capture.sqlite3 \
  --format markdown
```

`ocr-backlog` изолирует failed slides, повторяет их при следующем запуске и возвращает created/skipped/failed plus p50/p95. Это bounded runner без persistent multiprocess OCR queue. `--report` создаёт immutable JSON; для каждого запуска укажите новый путь, чтобы resume history не перезаписывалась. `capture-report` только читает SQLite и не меняет jobs.

Golden OCR samples используют stable `capture_id + artifact_id + typed locator` и `expected_text`; optional `request_id` закрепляет конкретную extractor operation. ID и request IDs доступны в evidence pack/batch report. Синтетический шаблон лежит в `examples/ocr-evaluation/`; перед запуском замените zero IDs и текст на реальную human-reviewed разметку:

```bash
sourcefolio ocr-evaluate /path/to/ocr-samples.json \
  --derived-dir data/derived \
  --batch-report data/reports/ocr-run-001.json \
  --output data/reports/ocr-evaluation-001.json

sourcefolio evidence-pack "текст со слайда" \
  --archive-dir data/archive \
  --derived-dir data/derived \
  > data/reports/evidence-pack-001.json

sourcefolio evidence-pack-verify data/reports/evidence-pack-001.json \
  --archive-dir data/archive \
  --derived-dir data/derived \
  --verify-bytes
```

Evaluator возвращает exact/CER/WER и empty rate по evaluated samples; failed ставится только при явной failed-записи в supplied batch reports, иначе остаётся missing. CER/WER измеряют текстовое сходство, не истинность. Integrity exit code 1 означает найденные reference/hash issues; невалидная pack schema отклоняется при загрузке.

Проверить evidence archive и прогнать judged search queries:

```bash
sourcefolio archive-audit --verify-bytes

sourcefolio search-evaluate \
  examples/search-evaluation/queries.json
```

`archive-audit` ничего не удаляет: orphan artifacts только выводятся в report. Example queries synthetic; для настоящего gate нужно записать 10 реальных вопросов и релевантные IDs.

Экспортировать машинный контракт:

```bash
sourcefolio schema source-packet
sourcefolio schema evidence-item
sourcefolio schema capture-task
sourcefolio schema search-evaluation
sourcefolio schema extraction-record
sourcefolio schema evidence-pack
sourcefolio schema evidence-pack-integrity
sourcefolio schema ocr-backlog-report
sourcefolio schema ocr-evaluation
sourcefolio schema ocr-evaluation-report
sourcefolio schema collection-capture
sourcefolio schema visual-note
```

## TikTok collections → база знаний

Tampermonkey userscript `userscripts/tiktok-collections-capture.user.js` собирает коллекции из залогиненной веб-сессии TikTok в `collection-capture/v1` JSON (или CSV). Режим «Собрать» делает полный слепок, «Только новое» — инкрементальный diff против сохранённого baseline. Опционально собираются топ-20 комментариев по выбранным коллекциям. Прогресс хранится в GM storage: пауза, стоп и продолжение с места остановки.

Архивировать metadata-only packets (медиа не скачивается):

```bash
sourcefolio import-collections \
  /path/to/tiktok-collections-<stamp>.json \
  --archive-dir data/archive \
  --control-db data/control/capture.sqlite3 \
  --concurrency 4
```

`import-collections` создаёт resumable backlog и честные partial packets; повтор той же операции идемпотентен. Затем пересобрать generated views и, при желании, создать human `ideas/`:

```bash
sourcefolio project-obsidian \
  --archive-dir data/archive \
  --derived-dir data/derived \
  --vault data/vault \
  --scaffold-ideas

sourcefolio scaffold-ideas \
  --archive-dir data/archive \
  --vault data/vault
```

`project-obsidian` дополнительно строит per-collection indexes в `<vault>/_generated/sourcefolio/collections/`: для каждой коллекции `<slug>.md` со списком видео и извлечёнными repositories (GitHub/GitLab) и hashtags, плюс `index.md`. Triage dashboards лежат в `.../dashboards/` (`inbox`, `keep`, `drop`, `done`) и используют Dataview-запросы над `ideas/`, поэтому **нужен плагин Obsidian Dataview**. `--scaffold-ideas` создаёт отсутствующие human notes в `<vault>/ideas/<source_id>.md` (frontmatter `status: inbox`) и не перезаписывает существующие; `scaffold-ideas` делает то же без пересборки generated views. `project-obsidian` также пересобирает `entities/`, `graph/` и `decisions/` (см. раздел «База знаний: human и generated зоны»).

Каталог произведений коллекции:

```bash
sourcefolio llm-catalog \
  --collection Нейронки \
  --archive-dir data/archive \
  --derived-dir data/derived \
  --vault data/vault \
  --limit 20
```

`llm-catalog` прогоняет latest captures коллекции через OpenAI-compatible chat model и строит дедуплицированный каталог произведений (фильмы, сериалы, аниме), о которых эти видео: note `llm-catalog/v1` в `<vault>/_generated/sourcefolio/llm-catalog/<slug>.md`. Каталог помечен `provenance: agent_inference` и warning-callout: это machine inference, не `creator_claim`. Конфигурация резолвится по приоритету: флаги `--base-url`/`--api-key`/`--model`, затем env `EV_LLM_BASE_URL`/`EV_LLM_API_KEY`/`EV_LLM_MODEL`, затем `data/llm.json` (ключи `base_url`/`api_key`/`model`), затем встроенные defaults. Ответы кэшируются в `data/derived/llm-catalog/`; `--refresh` игнорирует кэш, `--dry-run` ничего не пишет. Заметки пишутся через `merge_namespace`: прогон одной коллекции не удаляет заметки других коллекций. Обратная сторона: заметки переименованных или удалённых коллекций не подчищаются автоматически — generated-зона machine-owned, поэтому удалить их вручную безопасно.

Каталог репозиториев коллекции:

```bash
sourcefolio repo-catalog \
  --collection Нейронки \
  --archive-dir data/archive \
  --derived-dir data/derived \
  --vault data/vault
```

`repo-catalog` извлекает ссылки на репозитории из latest captures коллекции (desc + комментарии), дедуплицирует по нормализованному `owner/repo` и обогащает GitHub-репозитории через REST API (endpoint `GET /repos/{owner}/{repo}` на `api.github.com`): stars, language, license, archived, last push, topics. Результат — note `repo-catalog/v1` в `<vault>/_generated/sourcefolio/repos/<slug>.md` с `provenance: external_observation`: таблица репозиториев плюс число видео и wikilinks на упомянувшие их source cards. GitLab-ссылки подсчитываются, но не обогащаются (v1 — только GitHub). Токен берётся из `--token` или env `GITHUB_TOKEN`; без токена лимит API — 60 запросов/час, а 403/429/404 изолируются как ошибка отдельного репозитория, прогон продолжается. Метаданные кэшируются в `data/derived/repos/`; `--refresh` игнорирует кэш, `--dry-run` ничего не пишет и не запрашивает. Заметки `repos/` тоже пишутся через `merge_namespace`: прогон одной коллекции не удаляет заметки других.

Сопоставление сохранённого с проектами:

```bash
sourcefolio project-fit \
  --collection Нейронки \
  --projects data/projects.json \
  --archive-dir data/archive \
  --derived-dir data/derived \
  --vault data/vault
```

`project-fit` прогоняет latest captures коллекции через OpenAI-compatible chat model и сопоставляет каждый элемент с проектами из `--projects` (JSON `{"projects": [{"id", "name", "description"}]}`). Результат — per-project briefs `project-fit/v1` в `<vault>/_generated/sourcefolio/projects/<slug>.md` плюс `projects/index.md` со списком проектов и числом глобально нерелевантных элементов. Каждый brief помечен `provenance: agent_inference` и warning-callout: это machine inference, не `creator_claim`.

`--collection` можно повторять; без него сканируется latest capture каждого источника в архиве (это может быть много). Совпадения накапливаются в `<derived-dir>/project-fit/index.json`: повторный запуск с другой коллекцией не затирает прежние briefs, а пересобирает все заметки из индекса. `--refresh` перезапрашивает модель и перезаписывает записи обработанных элементов; без него ответы берутся из кэша. `--max-ocr-kb` (по умолчанию 20) ограничивает объединяемый OCR-текст на элемент. Если для capture есть `item-note`, в промпт добавляется тот же структурированный блок `Summary`/`Value`/`Topics`/`Kind`, что и в `registry-extract`; блок входит в отпечаток промпта, поэтому появление заметки делает следующий прогон повторным запросом. `--dry-run` печатает план и первые промпты в stderr, ничего не записывая. Конфигурация модели резолвится по приоритету: флаги `--base-url`/`--api-key`/`--model`, затем env `EV_LLM_BASE_URL`/`EV_LLM_API_KEY`/`EV_LLM_MODEL`, затем `data/llm.json` (ключи `base_url`/`api_key`/`model`), затем встроенные defaults.

## База знаний: human и generated зоны

Vault делится на две зоны. Human-зона хранит канонические заметки, которые пишет пользователь. Generated-зона пересобирается командами и никогда не перезаписывает human-заметки.

Human-зона:

- `<vault>/ideas/`: заметки по сохранённым источникам (`<source_id>.md`, frontmatter `status: inbox`). Создаются `scaffold-ideas` или `project-obsidian --scaffold-ideas`.
- `<vault>/projects/`: профили проектов (`<project.id>.md`, frontmatter `type: project`, `status: draft`). Создаются `scaffold-projects`.
- `<vault>/decisions/`: решения (`<date>-<slug>.md`, frontmatter `type: decision`, `status: open`, `projects`, `tags`). Создаются `decision-new`.

Generated-зона `<vault>/_generated/sourcefolio/`:

- `source-cards/`, `overview/`, `collections/`, `dashboards/`, `llm-catalog/`, `repos/`: как описано выше.
- `source-cards/index.md` — человеческий вход в карточки: дата, автор, краткое описание, теги и ссылка; сами карточки лежат по `<source_id>/<capture_id>.md`, ID уникальны и не меняются.
- `entities/`: по одной заметке на GitHub-репозиторий (`<owner>__<repo>.md`, `type: repo`, `provenance: external_observation`). Метаданные берутся из кэша `repo-catalog`, плюс число упомянувших источников и связанные проекты.
- `graph/index.md`: knowledge graph на Mermaid (`type: graph`) с проектами, идеями, коллекциями, репозиториями и кандидатами реестра. Строится из всех последних захватов (project→collection→idea→repo), а не только из совпадений `project-fit`; рёбра project→idea упорядочены по релевантности и ограничены. На проект добавляется до 8 узлов кандидатов с рёбрами project→candidate; подписи узлов несут статус решения, frontmatter сообщает `idea_shown` / `idea_total` / `idea_truncated` и `candidate_count` / `candidate_total` / `candidate_truncated`, а секция Links содержит блок `### Candidates` со ссылками на registry-заметку проекта. Рендерится без плагинов.
- `decisions/index.md`: индекс human-решений (`decision-index/v1`) со ссылками на заметки в `decisions/`.
- `projects/`: per-project briefs `project-fit/v1` и `index.md`.

`project-obsidian` пересобирает source cards, overview, collection indexes, dashboards, а также `entities/`, `graph/` и `decisions/`. Mermaid-граф рендерится без плагинов; triage dashboards по-прежнему требуют плагин Dataview.

Команды:

```bash
sourcefolio scaffold-projects \
  --vault data/vault \
  --projects data/projects.json

sourcefolio decision-new \
  --vault data/vault \
  --title "Выбрать gallery-dl для слайдшоу" \
  --problem "Нужен надёжный resolver для photo posts" \
  --option "yt-dlp" \
  --option "gallery-dl" \
  --chosen "gallery-dl" \
  --rationale "Отдельный slideshow path с inventory checks" \
  --project sourcefolio \
  --tag ingestion

sourcefolio decision-search "gallery-dl" --vault data/vault

sourcefolio context \
  --vault data/vault \
  --derived-dir data/derived \
  --archive-dir data/archive \
  --projects data/projects.json \
  --format markdown

sourcefolio project-fit \
  --collection Нейронки \
  --projects data/projects.json \
  --profiles data/vault/projects \
  --archive-dir data/archive \
  --derived-dir data/derived \
  --vault data/vault
```

`scaffold-projects` создаёт отсутствующие профили в `<vault>/projects/<project.id>.md` и не перезаписывает существующие. `decision-new` создаёт заметку решения в `<vault>/decisions/` (тоже без перезаписи); `decision-search` ищет по терминам (AND, casefold) и возвращает path/title/date/status. `context` собирает session brief из проектов, накопленных совпадений `project-fit` и решений; `--format markdown` печатает человекочитаемый вид, по умолчанию JSON, и дополнительно пишет бриф в `<vault>/_generated/sourcefolio/context/index.md` (+ `context.json`). Отсутствие файла `--projects` не роняет команду. `project-fit --profiles <dir>` подмешивает в промпт тело профиля `<project.id>.md` (без frontmatter) из указанной директории. `id` проекта обязан соответствовать `^[a-z0-9][a-z0-9-]*$`.

## Ответы, профили и refresh

`ask` — единая точка входа: retrieval через search + evidence-pack и, если доступна модель, grounded synthesis только по найденным excerpts. Без ключа или с `--no-llm` команда работает в retrieval-only режиме:

```bash
sourcefolio ask "какие подходы к RAG описаны в сохранённом" \
  --archive-dir data/archive \
  --derived-dir data/derived \
  --vault data/vault \
  --format markdown

sourcefolio ask "какие подходы к RAG описаны в сохранённом" \
  --no-llm \
  --limit 10 \
  --excerpt-limit 3
```

`--project <id>` подмешивает имя, описание и профиль проекта в промпт и помечает заметку, но не меняет ranking retrieval. Дополнительно `ask` подмешивает в промпт собственные решения пользователя из реестра: решённые кандидаты (любой статус кроме `inbox`) с их статусом и результатом, не более 20 строк. Это фоновый контекст, а не evidence: ranking retrieval не меняется, citations по-прежнему берутся только из найденных excerpts, а `search` и `evidence-pack` остаются чисто retrieval-поверхностями. Контекст решений входит в отпечаток промпта, поэтому при изменении решений кэшированные ответы инвалидируются. Каждый запуск пишет новую immutable заметку `answer/v1` в `<vault>/_generated/sourcefolio/answers/<UTC-stamp>-<slug>.md` (microsecond-stamped имя, `provenance: agent_inference`, warning-callout). Заметка пишется через `write_immutable_bytes`, а не через `replace_namespace`, поэтому `project-obsidian` её никогда не затирает. В заметке и в JSON-выводе есть copy-pasteable stub `sourcefolio decision-new ...`; human-решение командой не создаётся автоматически. `status: degraded` (модель недоступна) возвращает exit code 1 и оставляет retrieval excerpts.

`profile-draft` черновик human-профиля проекта из его собственного репозитория (README + `pyproject.toml`/`package.json`: name/description/dependency names/keywords). Один проект:

```bash
sourcefolio profile-draft \
  --repo /path/to/repo \
  --id my-project \
  --vault data/vault
```

Batch по всем проектам, у которых в `projects.json` задан `repo_path`:

```bash
sourcefolio profile-draft \
  --projects data/projects.json \
  --vault data/vault \
  --limit 10
```

Заметка пишется в `<vault>/projects/<id>.md` через `create_if_absent` и никогда не перезаписывает human-заметку. JSON-вывод: `{created, skipped, created_paths, projects_root, errors}`; нечитаемый репозиторий даёт exit code 1.

`refresh` — одна команда, которая последовательно переиспользует существующие handlers: `import-collections` (только при `--capture <file>`) → `project-fit` (только при `--fit`) → `registry-extract` (только при `--registry`, нужна настроенная модель) → `registry-build` (всегда) → `project-obsidian` (всегда) → `context` (всегда) → `render-ui` (всегда последним). `project-fit` идёт до `project-obsidian`, `context` и `render-ui`, поэтому эти views читают уже обновлённый индекс совпадений. stdout каждого шага захватывается, печатается один combined JSON `{"steps": [{"step", "exit", "output"}, ...]}`; шаг с ошибкой даёт `{"step", "error"}` и не останавливает остальные. Exit code ненулевой, если упал любой шаг. Отсутствие конфигурации модели для `--registry` даёт ошибку шага `registry-extract`, а не падение команды.

Шаг `registry-extract` внутри `refresh --registry` инкрементальный: он работает в режиме `--new`, который отсекает пары источник+проект, уже маршрутизированные текущей моделью, и берёт профили проектов из `data/vault/projects`, если `--profiles` не задан. Поэтому внутри `refresh --registry` переоценку запускает только смена модели: изменение профиля проекта, текста источника или промпта меняет `route_id`, но `--new` такие пары всё равно пропускает — для их переоценки нужен отдельный `registry-extract` без `--new`.

```bash
sourcefolio refresh \
  --capture /path/to/tiktok-collections-<stamp>.json \
  --archive-dir data/archive \
  --derived-dir data/derived \
  --vault data/vault

sourcefolio refresh \
  --fit \
  --collection Нейронки \
  --projects data/projects.json \
  --vault data/vault

sourcefolio refresh \
  --registry \
  --collection Нейронки \
  --projects data/projects.json \
  --vault data/vault
```

Daemon/watcher нет: расписание ручное — запускайте команду вручную или из планировщика с новым capture-файлом.

## Реестр кандидатов

### Описание элементов и теги

`item-note` описывает каждый сохранённый элемент и проставляет теги — это основа базы знаний, из которой потом читают карточки, теговый индекс и маршрутизация:

```bash
sourcefolio item-note \
  --collection нейронки \
  --archive-dir data/archive \
  --derived-dir data/derived \
  --limit 50 \
  --report data/reports/item-notes-001.json
```

На элемент пишется immutable запись `item-note/v1` в `data/derived/item-notes/<source_id>/<capture_id>__<hash>.json`: `summary` (о чём элемент, на языке исходного текста), `value` (что конкретно можно взять), `topics` (1–6 широких доменов вида `llm-orchestration`; имена продуктов, компаний и репозиториев в теги не идут — они живут в `value`), `kind` (`tool`/`library`/`technique`/`design-pattern`/`model`/`dataset`/`idea`/`news`/`entertainment`), `confidence`, `entities`, `mechanics` (как это работает), `facts` (цифры, ограничения, платформы), `links` и `repositories` (URL из текста, детерминированно; ссылка на сам источник исключена, `github.com/owner/repo` нормализуется), `evidence` — дословная цитата. Элементы идут в том же pre-ranked порядке, что и в `registry-extract`, поэтому `--limit N` описывает ровно те N, которые роутер возьмёт первыми. Вход модели: подпись, автор, комментарии, OCR-текст (обложка и кадры) и ASR-транскрипт, если они уже извлечены. Если для capture есть isual-note, в промпт добавляется блок Visual reading of the frames (компоновка, компоненты, типографика и переиспользуемые решения по кадрам и слайдам); блок входит в отпечаток промпта, поэтому появление визуального разбора перезапрашивает заметку, а у источников без него кэш остаётся валидным. `--concurrency` (по умолчанию 4) задаёт число параллельных запросов к модели, порядок в отчёте сохраняется. --batch-size (по умолчанию 1) описывает до N элементов одним вызовом: батч из 5 идёт 29 s против ~26 s на один элемент. Ответ обязан быть JSON-массивом с дословным id; элемент без валидного объекта или с чужим id уходит в обычный одиночный вызов. Рассуждения остаются включёнными, а для батча нужен --max-tokens 24000, иначе reasoning-токены упираются в 8192 и ответ обрезается. Ответы кэшируются в `data/derived/item-notes/`, повторный прогон пропускает неизменённые элементы, `--refresh` перезапрашивает, `--dry-run` печатает первые промпты в stderr и ничего не пишет. Ошибки не маскируются: ответ без JSON, без `summary` или с неизвестным `kind` делает элемент `failed`, запись и кэш не создаются, команда завершается с exit code 1; цитата, которой нет в исходном тексте, отбрасывается с limitation `evidence quote not found in source text`. --batch-size (по умолчанию 1) отправляет до N элементов одним вызовом: батч из 5 идёт 29 s против ~26 s на один элемент. Элемент без валидного объекта с дословным id уходит в обычный одиночный вызов; для батча нужен --max-tokens 24000.

`project-obsidian` подхватывает заметки: в карточке источника появляются секции `Summary`/`Value`/`Topics` и свойства `item_kind`/`item_confidence`/`item_topics`, а в `<vault>/_generated/sourcefolio/tags/` — `index.md` со счётчиками тегов и страница на каждый тег со ссылками на карточки. Это machine-inference, не `creator_claim`.

Реестр превращает сохранённые captures в per-project очередь разработок, которые можно пустить в дело. Единица учёта — кандидат (инструмент, библиотека, репозиторий, техника, паттерн, модель, датасет, тема), а не видео. Полный контракт и калибровка — в [docs/REGISTRY.md](docs/REGISTRY.md). `registry-extract` и `registry-build` требуют файл `--projects`; свежий клон начинает с шаблона `examples/projects.json` — скопируйте его в `data/projects.json` и заполните своими проектами, иначе команда упадёт с `projects file not found`.

Извлечь заякоренные упоминания из latest captures для проектов:

```bash
sourcefolio registry-extract \
  --projects data/projects.json \
  --profiles data/vault/projects \
  --collection Нейронки \
  --project sourcefolio \
  --archive-dir data/archive \
  --derived-dir data/derived \
  --limit 25
```

`registry-extract` на каждую пару (источник, проект) создаёт маршрут `registry-route/v1` с вердиктом `candidate`/`irrelevant`/`insufficient_signal`. Каждое упоминание обязано нести дословную цитату (8–500 символов), символьный span и типизированный локатор (`description`/`title`/`comment`+`comment_index`/`ocr`+`extraction_id`/`caption`+`artifact_id`); упоминание без валидного якоря отбрасывается и считается в `dropped_anchors`. Ошибки модели не маскируются: ответ без `verdict` или с нераспознанным `verdict` делает элемент `failed` — он считается в `failed`, не получает ни маршрута, ни записи кэша, а команда завершается с exit code 1; `insufficient_signal` означает только то, что исходный текст не позволяет судить. Конфигурация модели резолвится по приоритету: флаги `--base-url`/`--api-key`/`--model`, затем env `EV_LLM_BASE_URL`/`EV_LLM_API_KEY`/`EV_LLM_MODEL`, затем `data/llm.json`; ответы кэшируются в `data/derived/registry-llm/`. Повтор с тем же `route_id` пропускается, `--new` обрабатывает только пары без сохранённого маршрута для текущей модели — смена модели подхватывается, а слоты `--limit` достаются действительно новым парам, `--refresh` игнорирует только кэш ответов модели и заново запрашивает пары без сохранённого маршрута для текущих модели и промпта, `--dry-run` печатает первые два промпта в stderr и ничего не пишет. `--report <path>` дополнительно пишет immutable JSON-отчёт с теми же полями, что и stdout (в консольный вывод добавляется `report_path`); отчёт не перезаписывается, поэтому для каждого запуска указывайте новый путь. Если для capture уже есть `item-note`, в промпт добавляется структурированный блок `Summary`/`Value`/`Topics`/`Kind`: модель судит по готовому разбору, а не только по подписи, и этот блок входит в отпечаток промпта. --batch-size (по умолчанию 1) обрабатывает до N пар источник+проект одним вызовом с композитным id вида <source_id>|<project_id>. Цитата, спан и локатор каждого упоминания проверяются по тексту своей пары, поэтому сосед по батчу не может подтвердить чужую цитату; пара без валидного объекта или с нераспознанным verdict уходит в одиночный вызов. Для батча нужен --max-tokens 24000. Рядом с ним идёт Visual reading of the frames из isual-note, когда он есть: дизайн-кандидаты видны роутеру даже там, где OCR и подпись молчат.

Собрать снапшот, отрендерить очередь и записать решение:

```bash
sourcefolio registry-build \
  --projects data/projects.json \
  --archive-dir data/archive \
  --derived-dir data/derived \
  --vault data/vault

sourcefolio registry-queue \
  --projects data/projects.json \
  --archive-dir data/archive \
  --derived-dir data/derived \
  --vault data/vault \
  --project sourcefolio \
  --status inbox \
  --format markdown

sourcefolio candidate-decide \
  --candidate-id cand_<64-hex> \
  --status accepted \
  --approved-by Mind \
  --rationale "беру в пилот OCR" \
  --outcome "пилот запущен" \
  --vault data/vault \
  --derived-dir data/derived
```

`registry-build` дедуплицирует упоминания по детерминированным ключам (репозиторий — `repo:<host>/<owner>/<repo>`, остальное — slug имени) и пишет content-addressed append-only снапшот `registry-snapshot/v1` в `data/derived/registry/snapshots/` с атомарным указателем `latest.json`; повторный прогон не мутирует принятые записи, а исчезнувший кандидат с человеческим решением (`accepted`, `rejected` или `deferred`) выживает как `stale` и помечается так в очереди, заметках, браузере и context brief. `--archive-dir` добавляет freshness-счётчики: `routes_ignored` (старые маршруты, проигнорированные в пользу нового на ту же пару источник+проект) и `unrouted_captures` — число latest captures без маршрута хотя бы для одного проекта; флаг `--show-unrouted` дополнительно печатает список `unrouted_capture_ids`. Сохранённые маршруты неизменяемы: повторный прогон не переписывает их, а создаёт новые только при смене идентичности маршрута (модель, профиль проекта, текст источника или вход промпта, включая system prompt), а `registry-build` оставляет для каждой пары источник+проект самый новый маршрут. Ручное слияние двух ключей — через `candidate-decide --merge-into <candidate_id>`. `registry-queue` упорядочивает кандидатов только внутри проекта (status → fit → score → mention_count → свежесть), пишет generated-заметки `registry-view/v1` в `<vault>/_generated/sourcefolio/registry/` и через `--archive-dir` ссылается на source card последнего capture источника; межпроектного ранжирования нет. `--min-fit low|medium|high` скрывает кандидатов ниже порога (по умолчанию показываются все) и печатает их число в `hidden_by_fit` — на реальном корпусе большинство кандидатов идёт с `fit: low`, так что `--min-fit medium` даёт рабочую очередь, а не свалку. `candidate-decide` пишет human-заметку в `<vault>/candidates/<candidate_id>.md`: статус `inbox`/`accepted`/`rejected`/`deferred`, для любого кроме `inbox` обязателен `--approved-by` (auto-accept нет). `--outcome "<text>"` записывает результат и `outcome_at`, пустая строка очищает их, отсутствие флага сохраняет прежние значения; непустой результат вместе со `inbox` отклоняется. Результат показывается в очередях, заметках и browser-виде «Проекты». Те же решения доступны в browser-виде «Проекты» через `GET /api/registry` и `POST /api/candidate` (заголовок `X-Sourcefolio: 1`).

## Дизайн с кадров

`visual-note` читает кадры видео визуальной моделью и пишет `visual-note/v1` в `data/derived/visual-notes/`: `summary`, `layout`, `components`, `palette`, `typography`, `interactions`, `reusable`, `text_quotes`, `grounded`, `limitations`. Кадр в текст не сжимается: он остаётся в видео-артефакте, а заметка описывает компоновку, иерархию и типографику, которых OCR не видит.

```bash
sourcefolio visual-note \
  --collection дизайн \
  --interval 5 \
  --max-frames 8 \
  --concurrency 2
```

Видимый текст из `text_quotes` сверяется с OCR-записями того же кадра по пересечению TIMESTAMP-интервалов: несовпавшая цитата отбрасывается с limitation `visible text quote not found in this frame's ocr`, кадр без подтверждённого текста получает `grounded: false`. Так выдумка ловится механически: в замере `zqwen-vl-8b` придумал заголовок, которого на кадре нет, а `qwen3.5-omni-flash` и `qwen3.5-ocr` описали реальный экран за 5.4 и 3.7 s. Повтор пропускает кадры с той же моделью и отпечатком промпта, `--refresh` перезапрашивает, `--dry-run` печатает промпт в stderr. Нужен ключ модели: видео декодирует ffmpeg из PATH, а слайдшоу идёт по уже сохранённым изображениям без ffmpeg, с полем slide в заметке. --fallback-model задаёт вторую визуальную модель: при отказе первой запрос повторяется ей, а в заметке остаётся модель, которая реально ответила (заметки обеих моделей считаются уже прочитанными и не перезапрашиваются).

## Локальный браузер архива

`render-ui` пишет самодостаточную HTML-страницу без медиа. `serve` поднимает локальный HTTP-сервер и отдаёт тот же интерфейс вместе с артефактами (превью и видео через Range) и записывает triage прямо из браузера:

```bash
sourcefolio serve \
  --archive-dir data/archive \
  --derived-dir data/derived \
  --vault data/vault \
  --port 8765 \
  --open
```

Сервер слушает только `127.0.0.1`, печатает `{url, sources, vault}` и останавливается по Ctrl+C. `GET /` — та же проекция, что у `render-ui`; `GET /artifacts/<art_...>` — артефакт с `Accept-Ranges`; `POST /api/note` принимает `source_id`, `status` (`inbox`/`keep`/`drop`/`done`), `my_title`, `why_saved` и `clear` и требует заголовок `X-Sourcefolio: 1` (иначе 403) — это защита от записи со сторонних страниц. Правки идут в human-заметки `<vault>/ideas/<source_id>.md`, generated-зона не перезаписывается. После сохранения заголовок и статус на карточке и в drawer обновляются без перезагрузки; чтение заметки в Obsidian подхватывает изменения при следующем открытии.

Карточка и drawer читают `item-note`: в сетке видно одну строку разбора, теги-домены, тип и уверенность, а элементы без заметки помечены «не описано» и отсекаются фильтром «Описание». В drawer порядок такой: Суть → Что взять (с цитатой-основанием) → Теги → Куда (проект, fit и цитата из реестра) → дальше triage, описание, медиа, провенанс и артефакты. Если элемент не описан, drawer прямо предлагает команду `sourcefolio item-note`. Вид «Проекты» группирует кандидатов по fit, скрывает `low` по умолчанию (переключатель «Показывать low») и показывает причину и цитату, а не только URL.

## MCP-сервер

Установить extra и запустить сервер:

```bash
python -m pip install -e ".[mcp]"
sourcefolio-mcp
```

Сервер отдаёт CLI как MCP tools: `search`, `evidence_pack`, `import_collections`, `fetch_slides`, `project_obsidian`, `scaffold_ideas`, `llm_catalog`, `repo_catalog`, `project_fit`, `registry_extract`, `registry_build`, `registry_queue`, `candidate_decide`, `archive_audit`, `capture_report`, `schema`, `context`, `scaffold_projects`, `decision_new`, `decision_search`, `ask`, `profile_draft`, `visual_note`. Каждый tool принимает те же параметры, что и соответствующая команда, и возвращает её stdout или `error (exit N)`. Инструменты помечены read/write (`read_only_hint`, `destructive_hint`, `open_world_hint`); `decision_new` требует непустой `title`; список проектов передаётся параметром `project_ids`. Запускать сервер можно и консольным скриптом `sourcefolio-mcp`, и через `python -m sourcefolio.mcp_server`.

Пример регистрации в `opencode.json` (локальный сервер, machine-specific путь к venv; файл gitignored):

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "sourcefolio": {
      "type": "local",
      "command": [
        "D:/Sources/WhiteBite/Sourcefolio/.venv/Scripts/python.exe",
        "-m",
        "sourcefolio.mcp_server"
      ],
      "enabled": true
    }
  }
}
```

После правки `opencode.json` нужно перезапустить opencode, чтобы он подхватил сервер.

## Структура

```text
src/sourcefolio/
  domain/          # устойчивые контракты и инварианты; нет инфраструктуры
  application/     # use cases и порты; нет конкретных адаптеров
  adapters/        # filesystem, TikTok export + yt-dlp/gallery-dl, SQLite, OCR
  cli.py           # тонкий входной адаптер
contracts/         # экспортированные JSON Schema для внешних реализаций
docs/              # продукт, архитектура, исследование, пилот и ADR
examples/          # только synthetic-примеры
tests/             # домен, вертикальный срез, CLI и architecture fitness
```

## Кому это нужно / Who is it for

- Для тех, кто сохраняет много коротких видео и слайдшоу и хочет архив доказательств, а не свалку саммари.
- Для исследователей и knowledge workers, которым нужны провенанс, типизированные локаторы и проверяемая выдача.
- Для разработчиков, которым нужен local-first, contract-driven pipeline с возможностью добавить собственные extractor'ы.

## Сценарии использования / Use cases

- Архивировать сохранённые TikTok-видео, слайдшоу и коллекции как неизменяемые content-addressed captures.
- Извлекать OCR-текст из слайдов и искать по нему лексически с провенансом.
- Собирать evidence packs по вопросу с ранжированными источниками, сниппетами и типизированными локаторами.
- Генерировать Obsidian vault с карточками источников, индексами коллекций и triage-дашбордами.
- Сопоставлять сохранённое с собственными проектами и вести историю решений.

## Почему выбрать это / Why choose this

- Неизменяемые content-addressed captures со стабильным `source_id` и content-derived `capture_id`.
- Строгие evidence-контракты: `creator_claim`, `agent_inference`, `external_observation` и `user_outcome` не смешиваются.
- Local-first: архив, ID, контракты и решения принадлежат пользователю.

## Статус / Status

Ядро evidence, resumable ingestion, OCR-пайплайн, лексический поиск и его оценка, evidence packs с проверкой целостности, TikTok-collections pipeline, Obsidian-проекция, LLM-каталоги коллекций, реестр кандидатов и MCP-сервер реализованы и покрыты тестами. Открытые этапы — пилот на реальном export, human-reviewed OCR golden set и ASR/keyframes — перечислены в [дорожной карте](docs/ROADMAP.md).

## Документы

- [Продуктовая рамка](docs/PRODUCT.md)
- [Архитектура и границы данных](docs/ARCHITECTURE.md)
- [Доменные контракты](docs/DOMAIN.md)
- [Реестр кандидатов](docs/REGISTRY.md)
- [Дорожная карта и gates](docs/ROADMAP.md)
- [План сравнительного пилота](docs/PILOT.md)
- [Real Tesseract на synthetic golden slides](docs/pilots/synthetic-ocr/README.md)
- [Public surrogate live TikTok ingest](docs/pilots/public-ingest/README.md)
- [Производительность и ограничители](docs/PERFORMANCE.md)
- [Исследование инструментов](docs/RESEARCH.md)
- [ADR](docs/adr/)

## Следующий шаг

Нужен пилот на реальном export пользователя и representative личном backlog, включая недоступные элементы и interrupted live resume. Public surrogate video/photo уже проверен, но не закрывает collection coverage и failure mix. TikTok-collections pipeline и LLM-каталоги работают на synthetic/локальных данных; остаётся прогнать их на реальном личном export и collections и оценить качество каталогов и triage. Real Tesseract на known-text synthetic slides проверил OCR/resume/evaluation/integrity; остаётся разметить human-reviewed реальный OCR golden set и 10 реальных judged questions. ASR/keyframes подключаются через тот же derived contract после отдельных resource/quality gates. До измеренных результатов не добавляем GraphRAG и не запускаем два wiki-compiler в одном vault.
