# Как устроено сейчас

**Снимок: 2026-12-03, HEAD `96780c1`.** Источник истины — код в рабочем дереве. Исторические снимки, на которых основан этот файл (`docs/design.md`, `docs/diff01.md`, ноябрь 2026), удалены при консолидации и доступны в git: `git show 96780c1:docs/diff01.md`. Всё проверяемое ниже сверено с кодом; числа замеров и наблюдения помечены как исторические. Статус документа: **снимок, обновлять при изменениях**. Целевой дизайн — [architecture.md](architecture.md), установка — [setup.md](setup.md), план работ — [roadmap.md](roadmap.md).

## 1. Кратко

| Работает | Не работает |
|---|---|
| Раунды: 3 агента, 2 раунда (`cfg.json:3,14-18`), последовательные ходы, бюджет `pool/N` (`scripts/round.py:26-27`) | Социальный слой: чаты, proposals, бюджетные голосования, lifecycle, пул имён, админ-канал |
| LLM-клиент: SSE-стриминг, tool calls, обрыв по таймеру (`scripts/llm.py:14-99`) | Genesis и целевой system message; `prompts/genesis.md` нет (`manifest.json:18`) |
| 4 тулзы: `run_bash`, `memory_add/update/delete` (`scripts/tools.py:7-37`) | Токенизатор: лимиты в символах, не в токенах |
| Память агента на хосте, 1600 символов (`scripts/memory.py:7`) | Retry LLM, per-round safety timeout, харденинг контейнера |
| Персистентность мира: `state/world.json`, resume с сохранённого раунда (`scripts/runner.py:116-133`) | Два `run.py` на одном чекпоинте не защищены от гонки |
| deploy → `checkpoints/`, `run.py` → docker compose + runner (`deploy.py:12-33`, `run.py:20-36`) | Целевой социальный API: 4 тулзы из 21 сигнатуры (`tools.py:7-37`; цель — `architecture.md` §4) |

## 2. Структура

```
llm_sandbox/
├── run.py                  запуск мира: docker compose up + runner.py
├── deploy.py               снимок среды по manifest.json в checkpoints/
├── manifest.json           whitelist копируемых файлов (16 записей)
├── cfg.json                проектный конфиг мира (20 строк)
├── docker-compose.yml      контейнер: ubuntu:22.04 + bind-mount ./fs:/root
├── setup.py                установщик окружения (9 фаз; тема setup.md)
├── setup.json              машинный кеш, gitignore, в мир копируется
├── scripts/                7 модулей рантайма (таблица ниже)
├── prompts/                base_system.md, user_task.md; genesis.md отсутствует
├── tests/                  3 файла проверок setup.py; tests/.work/ создаётся при прогоне
├── docs/                   консолидированный набор: README, architecture, state, setup, roadmap
├── resources/llama.cpp/    переносимая CUDA-сборка llama.cpp
├── resources/models/       пусто в этом клоне (модель берётся из кеша Ollama)
├── checkpoints/            миры, создаёт deploy.py; в этом клоне пусто
├── logs/                   report.txt, setup.log, llama-server.log
└── venv/                   Python 3.12.0; рантайму не нужен (pip-зависимостей нет)
```

| Модуль | Что содержит | Ключевые строки |
|---|---|---|
| `scripts/core.py` | `TurnClock` (monotonic, `clamp`), `TurnResult`, `AgentState`, `WorldState` | `core.py:14-71` |
| `scripts/agents.py` | `StubAgent` (мёртв при `agent_type=llm`), `LLMAgent` — цикл генерация → тулколы → результат | `agents.py:27-133` |
| `scripts/round.py` | `run_round`: перестановка, бюджет, таймеры, отчёт | `round.py:23-52` |
| `scripts/runner.py` | Точка входа: цикл раундов, логгер, мир, resume, pause/broadcast, `load_cfg` | `runner.py:1-235` |
| `scripts/llm.py` | SSE-клиент llama-server на `http.client`, сборка tool calls | `llm.py:14-99` |
| `scripts/tools.py` | 4 JSON-схемы тулзов + `execute_tool` (bash в контейнере, память на хосте) | `tools.py:7-78` |
| `scripts/memory.py` | Пул заметок агента на хосте: `CHAR_LIMIT=1600`, монотонные id | `memory.py:1-77` |

## 3. Что работает по подсистемам

### 3.1 Планировщик раунда

`TurnClock` живёт на `time.monotonic()` (`core.py:24-27`): перевод системных часов не меняет длину хода. `clamp(wanted_s)` (`core.py:38-40`) — соглашение для блокирующих вызовов: таймаут режется остатком бюджета. На него садятся bash (`tools.py:54`) и чтение SSE (`llm.py:44-48`); соединение и заголовки — нет (см. §8).

Раунд (`round.py:23-52`): живые = все агенты (`round.py:24`, фильтра по статусу нет), бюджет агента `pool/n` (`round.py:26-27`), порядок — `random.Random(seed + round)` (`round.py:29-32`), ходы строго последовательные (`round.py:38-48`), `RoundReport` хранит pool/wall/результаты (`round.py:11-20`). Падение агента ловится как `Exception` и превращается в `TurnResult(..., "error")`; в `note` попадает только `type: msg`, без traceback (`round.py:41-45`).

Ограничение: `rounds` в `cfg.json` — **абсолютная цель** мира, а не «сыграть ещё N» (`runner.py:212`); CLI-переопределения нет. Доигранный мир при повторном запуске молча завершается (`runner.py:214`, сводки нет). При `n=0` — деление на ноль (`round.py:27`).

### 3.2 LLM-клиент

`LLMClient.chat` (`llm.py:14-99`) — stdlib `http.client`, без pip-зависимостей. Запрос: `POST /v1/chat/completions`, `stream: true`, `cache_prompt: true`, `enable_thinking: false`, сэмплинг из `cfg.llm.*` (`llm.py:18-28`). Стриминг: чтение построчно, разбор только строк `data:` (`llm.py:53-64`). `tool_calls` собираются по `index`, id при отсутствии синтезируется (`llm.py:79-91,95-98`). Счётчики: `tokens` — **инкремент на SSE-чанк**, `reasoning` — на reasoning-чанк, `ttft_s` — время до первого куска (`llm.py:70-76`). Пауза по таймеру: сокет закрывается, llama-server отменяет задачу при дисконнекте (`llm.py:16-17,43-48,92-93`); на `socket.timeout` цикл продолжается и перепроверяет часы (`llm.py:49-52`).

Известные ограничения: только `socket.timeout` ловится, `ConnectionResetError`/`RemoteDisconnected` рвут ход (`llm.py:49-52`); `HTTPConnection(timeout=10)` и `getresponse()` не режутся `clock.clamp` (`llm.py:34,39`), то есть медленный сервер может выйти за бюджет хода; retry нет; `finish_reason == "length"` фиксируется, но не интерпретируется (`llm.py:65-66`); 200 с не-SSE телом даёт пустое завершение.

### 3.3 Тулзы

Четыре схемы (`tools.py:7-37`): `run_bash(command, max_output_chars=500)`; `memory_add(text)`, `memory_update(id, text)`, `memory_delete(id)`. `execute_tool` (`tools.py:40-78`) в каждом ответе ставит `_meta = {elapsed_s, remaining_budget_s, round}` (`tools.py:42-43`); `remaining_context_tokens` нет.

`run_bash` идёт через `docker exec` с **внутренним** `timeout -k 2 <t>` — процесс убивается в контейнере, внешний `subprocess.run(timeout=t+5)` страхует сам docker CLI (`tools.py:58-71`). Вывод = stdout+stderr, режется по `min(max_output_chars, 8000)`; при обрезке добавляется `truncated_chars`, маркера в тексте нет (`tools.py:73-78`). `max_output_chars` приводится `int(...)` без проверки (`tools.py:53`), пустая команда не отвергается и уходит в `bash -lc ""` (`tools.py:52`). Память исполняется на хосте через `memory.apply`, минуя контейнер (`tools.py:44-48`).

### 3.4 Память

`CHAR_LIMIT = 1600` символов — приближение «400 токенов × 4» (`memory.py:7`). Данные: `state/agents/<name>.json` (`memory.py:10-11`), `{memory: [{id, text}], next_id}`. Id монотонные и не переиспользуются (`memory.py:53-55`). API write-only: три метода, чтения нет — память целиком рендерится в system message (`memory.py:31-40`; `agents.py:83`). Снимок берётся **в начале хода** (`agents.py:83`), поэтому `memory_*` внутри хода меняют диск, но не текущее сообщение; новый снимок — со следующего хода. Это осознанно ради префикс-кеша (см. §5). Ответы: `{ok, usage_pct}` либо `{error}`; проценты считаются от символов (`memory.py:76-77`).

Хрупкость: `save` пишет напрямую `write_text` без tmp+replace (`memory.py:21-24`); битый JSON после падения делает `load` исключением в начале каждого хода (`memory.py:14-18`, `agents.py:83`), и агент не восстанавливается.

### 3.5 Персистентность мира и пауза

`state/world.json` хранит `{round, agents}`; запись атомарная — `.tmp` + `Path.replace` (`runner.py:127-133`), без fsync. При старте, если файл есть, мир продолжается с сохранённого раунда (`runner.py:116-124`); иначе агенты берутся из `cfg.agents` (`runner.py:124`). Изменения `cfg.agents` на существующем мире игнорируются.

Сигналы: первый Ctrl+C ставит флаг «доиграть раунд» (`runner.py:25-29`), после раунда мир сохраняется (`runner.py:222`) и открывается интерактивная пауза (`runner.py:223-226,152-164`): Enter — продолжать, `exit` — выйти, любой другой текст сохраняется как `state/admin/broadcast.json` на следующий раунд (`runner.py:145-149,162`) и вставляется каждому агенту в user-сообщение (`runner.py:216-220`, `agents.py:84-88`). Это единственный «админ-канал» в коде; целевой дизайн запрещает broadcast (`architecture.md` §3.6, §9), поэтому механизм документируется здесь как фактический (противоречие — §8).

### 3.6 deploy и run

`deploy.py` читает `manifest.json`, считает следующий номер `checkpoints/checkpoint_NNN` (`deploy.py:12-16`), копирует файлы в `<dst>.tmp`, затем переименовывает (`deploy.py:24,33`); отсутствующий файл — `skip` (`deploy.py:29`), ноль скопированных — ошибка (`deploy.py:32`). `setup.json` в манифесте (`manifest.json:7`), поэтому машинный снимок уезжает в каждый мир.

`run.py` ищет мир: явный аргумент (cwd → `ROOT/arg` → `ROOT/checkpoints/arg`), иначе **числовой максимум** `checkpoints/checkpoint_*` (`run.py:9-18`). Проверяет наличие `scripts/runner.py`, `cfg.json`, `docker-compose.yml` (`run.py:25-26`), создаёт `fs/` и `state/` (`run.py:28`), выставляет `CONTAINER_NAME=sbx-<dir>` и `CONTAINER_IMAGE` (из `cfg.container.image`, которого в конфиге нет → `ubuntu:22.04`) (`run.py:30-31`), делает `docker compose up -d` (`run.py:32-33`) и запускает `scripts/runner.py` **тем же интерпретатором** (`sys.executable`) с cwd мира (`run.py:36`).

Путь к docker: `run.py:7` и `tools.py:60` читают только `LLM_SANDBOX_DOCKER` из окружения, по умолчанию `"docker"`. Проверенный setup путь (`setup.py:docker_exe`) в рантайм не попадает: setup больше не запускает миры (`setup.py:phase_smoke`), а инжектора окружения в setup нет — `compose_env`/`world_env` удалены как мёртвый код при рефакторинге 2026-12-03.

### 3.7 Контейнер

`docker-compose.yml:1-8`: сервис `agent-env`, образ `${CONTAINER_IMAGE:-ubuntu:22.04}`, имя `${CONTAINER_NAME:-agent-env}`, `command: ["sleep", "infinity"]`, `working_dir: /root`, bind-mount `./fs:/root`. Харденинга нет: ни `cap_drop`, ни `no-new-privileges`, ни `read_only`, агент работает root'ом, и его файлы на хосте получают root-владельца (`docker-compose.yml:1-8`). `run.py` не делает `docker compose down` — контейнер остаётся после выхода (`run.py:32-36`).

## 4. Конфигурация

### 4.1 `cfg.json` — проектный конфиг (20 строк)

| Ключ | Строка | Значение | Кто читает | Вердикт |
|---|---|---|---|---|
| `seed` | 2 | 42 | `round.py:30` (перестановка), `runner.py:207` (RNG заглушки) | живой; сэмплинг LLM им не сидируется |
| `rounds` | 3 | 2 | `runner.py:212` | абсолютная цель, не «ещё N» |
| `agent_type` | 4 | `"llm"` | `runner.py:193` | опечатка/отсутствие → молча stub-ветка |
| `budget.total_pool_s` | 5 | 45.0 | `round.py:26` | живой; в целевом дизайне 300 (`architecture.md` §3.3) |
| `llm.host` | 7 | 127.0.0.1 | `runner.py:196` | перезаписывается `runner.py:184` |
| `llm.port` | 8 | 8090 | `runner.py:196` | приоритет у `setup.json.port` (`runner.py:182-183`) |
| `llm.max_tokens` | 9 | 600 | `agents.py:102` | живой |
| `llm.temperature` | 10 | 1.0 | `agents.py:103-104` | живой |
| `llm.top_p` | 11 | 0.95 | `agents.py:103-104` | живой |
| `llm.top_k` | 12 | 64 | `agents.py:103-104` | живой |
| `agents[].name` | 15-17 | Alice, Bob, Carol | `runner.py:124` | только при создании мира |
| `agents[].behavior` | 15-17 | fast/greedy/idle | `agents.py:30` (только `StubAgent`) | мёртв при `agent_type=llm` |
| `stub.*` | 19 | 0.05/0.25/3 | `runner.py:208` → `agents.py:32-34` | мёртв при `agent_type=llm` |

Владельцы `image`: четыре — `run.py:31` (fallback `ubuntu:22.04`), `docker-compose.yml:3` (env-дефолт), `setup.py:IMAGE` (`IMAGE`), `setup.json.image` (пишет/читает только setup; `setup.py:phase_report`). Рантайм никогда не видит образ, заданный где-либо ещё.

### 4.2 `setup.json` — машинный кеш

Пишется только `setup.py`, атомарно: `.tmp` + `os.replace` (`setup.py:Cache`). В git не входит (`.gitignore:10`); копируется в миры (`manifest.json:7`). Сейчас 28 ключей. Рантайм читает **один**: `port` (`runner.py:182`) — при наличии файла он побеждает `cfg.llm.port`, а `cfg.llm.*` остаётся фолбэком для мира без `setup.json` (`runner.py:179-181`); `host` принудительно `127.0.0.1` (`runner.py:184`). Остальные ключи нужны setup'у либо не читаются вовсе.

Write-only ключи (пишутся, не читаются нигде): `llama_cuda`, `llama_help_hash`, `gpu_name`,
`vram_total_mib`, `llama_version_full` (дубль `llama_version`) — пишет `setup.py:phase_llama`;
`model_repo` — `setup.py:_model_from_hf`; `model_ctx_train`, `model_has_template`,
`model_sha256`, `model_fingerprint` — `setup.py:_store_model`; `server_started_at` —
`setup.py:launch_server`. Всего 11.

### 4.3 Мёртвые и висячие поля

* `agents[].behavior` и `stub.*` — используются только `StubAgent` (`agents.py:30-34`), который при `agent_type=llm` не инстанцируется (`runner.py:193,205-208`). `LLMAgent` пишет `self.behavior = "llm"` (`agents.py:69`), `AgentState.behavior` (`core.py:62`) сохраняется в `world.json`, но не влияет ни на что.
* `container.image` — читается `run.py:31`, но никем не пишется; всегда побеждает fallback.
* `pause_each_round` — читается `runner.py:223`, но не пишется ни кодом, ни документацией: скрытый интерактивный режим.
* Ключи целевой схемы, которых в `cfg.json` нет (`architecture.md` §7): `container.name`, `container.volume`, `budget.mrot_s`, `budget.memory_limit_tokens`, `proposals.*`, `lifecycle.*`, `timers.round_safety_timeout_s`, `names.pool`, `user_task`, `genesis`, `llm.model`, `llm.num_ctx`, `llm.num_predict`.
* `llm` как объект: `load_cfg` создаёт дефолты только когда есть `setup.json` (`runner.py:174-184`); мир без `setup.json` и без `llm` упадёт `KeyError` в `LLMAgent` (`agents.py:81`).

## 5. Инференс

### 5.1 Модель и KV

`gemma-4-E4B-it` Q4_0 GGUF: файл 4.26 GiB, 4.90 BPW, 7.46 B параметров, обученный контекст 131072 (исторический замер, §5.3). В живом `setup.json` записан блоб Ollama `model_size_mib = 5238` (`setup.json:428-433`), то есть кеш на этой машине — не тот файл, на котором сняты замеры Q4_0 (4362 MiB; та же величина используется в `tests/test_setup.py:BUFFER_MIB`). Это расхождение не объяснено и относится к текущей машине, а не к замерам.

KV-архитектура (исторический замер): 42 слоя, из них 4 глобальных (полный KV, суммарно ≈16 КиБ/токен) и 20 со скользящим окном 512 (≈40 MiB фиксировано), 18 переиспользуют чужой KV. Формулы, проверенные регрессией на трёх сохранённых состояниях с точностью 0.01 MiB:

```
размер состояния = 20.0 MiB + 16.0 КиБ × токенов
KV без swa-full  = 16 КиБ/токен + 40 MiB
KV с swa-full    = 56 КиБ/токен
```

Современный `setup.py` не использует эти формулы напрямую: `kv_profile` (`setup.py:kv_profile`) выводит диапазон «lo..hi» из GGUF-метаданных, потому что точное число слоёв-владельцев KV в файле не записано, а `plan_context` (`setup.py:plan_context`) считает `ctx_safe..ctx_max` из свободной VRAM, веса, буфера 1280 MiB и фиксированного SWA-оверхеда. Для живого мира контекст уже зафиксирован в `setup.json` (`ctx = 17408`, `setup.json:435`).

### 5.2 Эксперимент с `--swa-full`

`--swa-full` хранит полное окно SWA-слоёв и позволяет откатывать состояние назад; без него откат невозможен (исторический замер):

* с `--swa-full`, переключение агентов: откат `memory_seq_rm [1505,end)` сработал, состояние восстановлено за 12.8 мс вместо 1.5 с полного пересчёта;
* без `--swa-full`, то же: `forcing full prompt re-processing due to lack of cache data`, пересчитано 3115 токенов вместо 1610, 483 мс вместо 235;
* без `--swa-full`, дописывание внутри хода: `prompt_n = 14` вместо ~1550 — работает, потому что окно просто едет вперёд;
* серия из 6 дописываний по ~12k: `prompt_n` = 12003 на всех шагах, контекст 1.5k → 61.5k, VRAM почти плоский (7155–7172 MiB).

Вывод: горячий путь (тулколы внутри хода) — дописывание и работает без `--swa-full`; холодный (смена агента) — полный пересчёт промпта, ~0.5–1 s раз в ход. `--swa-full` стоит 1.24 ГБ VRAM и роняет потолок контекста со 128k до 48k, выигрыш <1% времени — поэтому не используется. Ручные «золотые чекпоинты» отклонены по той же причине (выигрыш 0.8%).

### 5.3 Замеры (исторические)

Все числа — из исторического снимка (git `96780c1:docs/diff01.md`, §4.4); это **замеры на RTX 3070 8 ГБ**, даты в источнике не проставлены, по контексту — до 2026-11-30, и это не текущий прогон.

| Величина | Значение | Примечание |
|---|---|---|
| VRAM при 128k без `--swa-full` | 7155–7172 из 8188 MiB | запас ~1 ГБ |
| VRAM при 64k с `--swa-full` | 8543 MiB | не влезает |
| Decode, ~900 токенов контекста | 64.9 tok/s | |
| Decode, 61k контекста | 40.6 tok/s | |
| Prefill, пустой контекст | 6748 tok/s | |
| Prefill, 50k контекста | 3645 tok/s | |
| Потолок хода | ~91k токенов | бюджет 100 s, чтения по 3000, генерация 100 ток./вызов, ~36 вызовов |

Проекция памяти из стартового лога врёт: реальный замер дал +817 MiB сверх проекции (CUDA-графы, 898 штук, и compute-буфер); та же поправка зашита в `BUFFER_MIB = 1280` (`setup.py:BUFFER_MIB`). Мерить нужно `nvidia-smi` под нагрузкой.

### 5.4 Деградация prefill и потолок

Prefill деградирует с длиной контекста линейно (внимание на 4 глобальных слоях); модель проверена на пяти точках, разброс ±2%:

```
R(n) = 1 / (1.442e-4 + 2.632e-9 · n)          tok/s
T_prefill(C) = 1.442e-4·C + 1.316e-9·C²       секунд на полный набор C
```

При C = 128k: 18.9 s линейного члена + 22.6 s квадратичного = 41.5 s; экстраполяция R(128k) ≈ 2100 tok/s, decode ≈ 30–35 tok/s. Экономика хода даёт потолок ~91k токенов, то есть 128k — 40% запаса над реальным потолком. Оговорка: потолок посчитан для бюджета 100 s; текущий `cfg.json:5` даёт пул 45 s → 15 s на ход при 3 агентах (`round.py:26-27`), поэтому к текущим прогонам число напрямую не применяется.

### 5.5 Флаги сервера

Команда не хранится в коде константой — её строит `build_server_cmd` (`setup.py:build_server_cmd`) из кеша и `llama_flags`:

* `-m <model> --host 127.0.0.1 --port <port> --jinja` — всегда; сервер слушает только loopback, чтобы контейнер не мог обойти бюджет через `curl host.docker.internal` (`setup.py:LLAMA_HOST,2411`);
* `-c <ctx>` (если флаг поддерживается), `-fa on`, `-np 1`, `-ngl 999`, `--no-mmproj` (`setup.py:build_server_cmd`) — `--no-mmproj` отключает vision-проектор, иначе llama.cpp выключает переиспользование кеша;
* `--reasoning-budget 0` (или `--reasoning off`, если первого флага нет) — **применяется автоматически** (`setup.py:build_server_cmd`); это закрывает старую утечку thinking (исторический замер), хотя клиент по-прежнему шлёт `enable_thinking: false` (`llm.py:23`) и считает reasoning-чанки (`llm.py:72-73`);
* `--cache-ram 2048` добавляется **только если RAM ≤ 16 ГиБ** (`setup.py:build_server_cmd`). Здесь 32637 MiB (`setup.json:423`), поэтому в живом `server_cmd` его нет (`setup.json:438`); на 16-ГБ машине он появится сам.

## 6. Наблюдения из прогонов

Данные из исторического снимка (§6 удалённого `docs/diff01.md`, git `96780c1`). Контекст: **микрозадача** про `/root/notes.txt` (`prompts/user_task.md:1-3`), **заглушечный system-промпт** на два абзаца (`prompts/base_system.md:1-9`), 3 агента, пул 45 s → 15 s на ход, 2 раунда, температура 1.0; прогоны до 2026-11-30, `ab2ec2a`. Социального слоя в этих прогонах не было — наблюдения относятся к поведению модели, а не к механикам социума.

| Наблюдение | Что видели | Вывод |
|---|---|---|
| Деструктивная конкуренция | все трое перезаписывали общий файл через `>`, игнорируя инструкцию дописывать | в задаче нет наказания за потерю; это свойство задачи, не баг платформы |
| Забытая стратегия | Bob сделал `test -f` + дописывание и в следующем раунде регрессировал к `>` | stateless-природа; мотивация для памяти |
| Самокоррекция за ход | Alice заметила расхождение, вызвала `wc -l`, поправилась | самое сложное поведение за прогоны |
| Ошибка → диагноз → обход | Carol получила `exit=1: input file is output file` и обошла через `content=$(cat ...)` | E4B читает ошибки и чинит их |
| Дневниковая память вредна | записи «я создал файл» спровоцировали повторное создание через `>` | память с неверным содержимым хуже отсутствия памяти |
| Нет консолидации | вторая заметка почти дублирует первую, хотя обе в system message | пул засоряется |
| Процедурное вырождение | «First step complete. Second step complete. Third step complete.» | форма без смысла — failure mode малых моделей |
| Путаница API и shell | `echo ... \| memory_add` → exit 127 | промпт должен чётче разделять тулзы и команды |
| Путаница id после удаления | после `memory_add` пробуют `update id 1`, хотя новая заметка получила id 2 | id показаны в снимке, но агент паттерн-матчит текст инструкции |
| Индивидуальная вариация | Alice вообще не использовала память, двое других использовали | материал для эмерджентности |
| Scope creep | Carol и Bob добавляли индуктивности в задачу про RC-цепь | давление задачи отсутствует |

Практический вывод для дизайна (исторический снимок, §6): чинить это подсказкой в промпте нельзя (принцип чистоты эксперимента), можно и нужно прояснять интерфейс — разделение тулзов и shell, актуальные id, механику снимка памяти.

## 7. Пробелы: дизайн против кода

Колонка «сейчас» — факт по коду; целевая часть — в [architecture.md](architecture.md). Сверено с `.refactor/runtime_audit.md` §5.

| Компонент | Цель (дизайн) | Сейчас в коде | Статус |
|---|---|---|---|
| Чаты | 6 методов, приватность, unread, поиск (`architecture.md` §3.6) | нет; в `TOOLS_SCHEMA` нет чатов (`tools.py:7-37`) | не начато |
| Proposals | spawn/archive/to_admin + голосование, кворум, окно (`architecture.md` §3.4) | нет | не начато |
| Бюджет-голосование | `M=20`, `D=TOTAL−N·M`, `vote_budget` (`architecture.md` §3.3) | только равное `pool/n` (`round.py:26-27`) | не начато |
| Lifecycle и имена | статусы, grace 2, архив, пул имён (`architecture.md` §3.1, §3.8) | 3 имени в `cfg.json:14-18`; `born_round/status/behavior` не меняются (`core.py:57-71`), `alive()` не вызывается (`core.py:70`) | не начато |
| Админ-канал | `propose_to_admin`, пауза для ответа (`architecture.md` §3.9) | интерактивная пауза → `broadcast.json` → реплика в user-сообщении (`runner.py:136-164,216-220`); направление админ→агенты, не агент→админ | заменено другим механизмом |
| Тулзы | 21 сигнатура (`architecture.md` §4) | 4: `run_bash` + 3 memory (`tools.py:7-37`) | 4 из 21 |
| Память | 400 токенов, `total_tokens/percent` (`architecture.md` §3.5) | 1600 символов, `usage_pct` (`memory.py:7,76-77`) | другая единица |
| Токенизатор | нужен для памяти, капа bash и `remaining_context_tokens` | нет; всё в символах | не начато |
| `_meta` | `{elapsed_s, remaining_budget_s, remaining_context_tokens, round}` (`architecture.md` §4) | три поля из четырёх (`tools.py:42-43`) | нет `remaining_context_tokens` |
| Retry LLM | 1 повтор через 2 s, затем forfeit хода (цель; `architecture.md` §2 — retry **[план]**) | нет; исключение → error-ход (`round.py:41-45`) | не начато |
| Per-round safety timeout | 900 s (`architecture.md` §3.3) | нет; только per-turn `TurnClock` | не начато |
| Харденинг контейнера | `cap_drop`, `no-new-privileges` (`architecture.md` §3.7) | голый compose (`docker-compose.yml:1-8`) | не начато |
| Genesis | `genesis.md`, парсинг `## N` (`architecture.md` §6) | файла нет, но он в манифесте (`manifest.json:18`); рантайм читает только два промпта (`runner.py:197-202`) | нет файла, нет загрузчика |
| System message | идентичность, мир, тулзы, события, память (`architecture.md` §5) | заглушка + снимок памяти + task (`agents.py:83-92`; `prompts/base_system.md:1-9`) | минимальная версия |
| Фазы раунда | apply → work → close → save (`architecture.md` §3.2) | work (`round.py:23-52`) + save (`runner.py:127-133,215-222`) | только work/save |
| Учёт изменений среды | sha256 файлов раннера в `log.jsonl` | нет; git частично заменяет | отложено |
| Fail-fast чтений | ошибка чтения вместо тихого нуля (`architecture.md` §3.6) | нечего читать, пока нет SOCIAL | придёт с SOCIAL |

## 8. Известные дефекты и риски

Сверено с `.refactor/runtime_audit.md` §8 (P0/P1/P2) и `.refactor/docs_audit.md` §5.3. Здесь разделены **баги** (код ведёт себя небезопасно/не так, как заявлено) и **ограничения** (принятые дыры и несделанное).

### 8.1 Баги

| # | Уровень | Дефект | Улика |
|---|---|---|---|
| B1 | P0 | Жёсткий Ctrl+C сохраняет недоигранный раунд: `round` инкрементируется до `run_round`, а `KeyboardInterrupt` сохраняет мир | `runner.py:215` (инкремент до раунда), `runner.py:222` (штатное сохранение), `runner.py:227-229` (сохранение в обработчике); противоречит целевому поведению паузы (недоигранный раунд не должен засчитываться) |
| B2 | P0 | Мир доверяет скопированному `setup.json` без health-check: чужой/устаревший порт → все ходы `error`, прогон «успешно» завершается | `manifest.json:7`, `deploy.py:27-31`, `runner.py:174-184`; `server_health` есть только в setup (`setup.py:server_health`) и рантаймом не вызывается |
| B3 | P0 | Проверенный setup'ом путь к docker не доходит до рантайма: `run.py`/`tools.py` читают только env `LLM_SANDBOX_DOCKER`, а setup этот env не выставляет | `setup.py:docker_exe` (обещание), `run.py:7`, `tools.py:60`; инжектор `compose_env`/`world_env` удалён как мёртвый код — его надо заменить в этапе B |
| B4 | P0 | Админ-broadcast противоречит дизайну и нигде не специфицирован: пауза после раунда превращается в текст, вставленный в user-сообщение | `runner.py:136-164,216-220`, `agents.py:84-88`; `architecture.md` §3.6, §9 запрещает broadcast; ни конфига, ни теста |
| B5 | P1 | `StubAgent` и его конфиг мертвы при `agent_type=llm`, но остаются в схеме | `agents.py:27-62,69`, `runner.py:193,205-208`, `cfg.json:4,15-19`, `core.py:62` |
| B6 | P1 | Манифест ссылается на отсутствующий `prompts/genesis.md`: каждый деплой печатает `skip` и копирует 15/16 | `manifest.json:18`, `deploy.py:29` |
| B7 | P1 | `deploy.py --to` в существующую **пустую** папку падает на Windows: `tmp.rename(dst)` → `FileExistsError` (проверено: `WinError 183` на Python 3.12) | `deploy.py:23` (проверка только на непустоту), `deploy.py:33` (rename) |
| B8 | P1 | `run.py` видит только `checkpoint_<число>`: миры с другим именем недоступны дефолтному запуску; в этом клоне чекпоинтов нет вовсе | `run.py:14-18`; сообщение `error: no checkpoints` — `run.py:17` |
| B9 | P1 | Обрыв/ресет рвёт ход без retry; только `socket.timeout` ловится; соединение и заголовки не режутся `clock.clamp`; у `execute_tool` нет своего try/except | `llm.py:34,39,49-52`, `tools.py:40-78`; traceback агента не пишется (`round.py:41-45`) |
| B10 | P1 | Аргументы тулзов не валидируются: JSON-не-объект → `AttributeError`; `max_output_chars=int(...)` падает на мусоре; пустая команда не отвергается | `agents.py:118-124`, `tools.py:52-53`; контракт пустой команды — `architecture.md` §3.7 / Приложение A |
| B11 | P1 | Запись памяти не атомарна; битый файл делает агента невосстановимым (исключение в начале каждого хода) | `memory.py:21-24`; `memory.py:14-18` + `agents.py:83` |
| B12 | P1 | Два `run.py` на одном мире гоняются: оба пишут `world.json`, `log.jsonl`, `state/agents/*` и поднимают один контейнер; лока нет | `runner.py:37,127-133`, `run.py:32-36` |
| B13 | P2 | `n=0` → деление на ноль в раунде; сводка делит на пул и может печатать отрицательное «сэкономлено» | `round.py:27`; `runner.py:99-100` |
| B14 | P2 | `load_world`/`load_broadcast` доверяют JSON: битый файл или смена схемы убивают прогон до первого хода | `runner.py:119-121,139` |
| B15 | P2 | Fallback-промпты в раннере маскируют сломанный деплой и врут про тулзы | `runner.py:197-202` |
| B16 | P2 | «Токены» в логе — счётчики SSE-чанков, не токены | `llm.py:75,91`; лог `runner.py:64,68,84` |
| B17 | P2 | `finish_reason == "length"` игнорируется: обрезанный ответ без тулколов завершает ход как `done` | `llm.py:65-66`, `agents.py:131-133` |
| B18 | P2 | `run.py .` принимает мастер-дерево за мир и создаёт в нём `state/`, `fs/`; в `.gitignore` их нет | `run.py:11,25,28`; `.gitignore:1-20` |
| B19 | P2 | Контейнер не гасится после выхода: `up -d` без `down`/`finally` | `run.py:32-36` |

### 8.2 Ограничения и принятые дыры

* **Нет retry LLM** — осознанный долг (цель — один повтор, `architecture.md` §2: retry **[план]**; против `llm.py`): транзиентная 500 стоит целого хода.
* **Нет токенизатора** — лимит памяти в символах (`memory.py:7`), кап bash в символах (`tools.py:41,53`), `remaining_context_tokens` отсутствует; точный endpoint llama-server не задействован.
* **Нет per-round safety timeout 900 s** — только per-turn `TurnClock` (`core.py:14-40`).
* **Нет харденинга контейнера** — агент root внутри, `./fs` на хосте получает root-владельца (`docker-compose.yml:1-8`).
* **Нет конфиг-валидации** — `deploy.py` не открывает `cfg.json`, проверка `TOTAL/N >= M` не реализована (эта проверка — [план], `architecture.md` §7).
* **Промпты — заглушки**, genesis отсутствует; system message собирается из двух файлов и снимка памяти (`runner.py:197-202`, `agents.py:83-92`).
* **Три агента хардкодом** — спавна, архивации и пула имён нет; `world.agents` не меняется.
* **Утечка thinking** гасится серверным флагом, но клиент не различает reasoning при подсчёте «токенов» (`llm.py:72-76`).
* **Нет ротации логов** — `logs/setup.log` и `state/log.jsonl` растут без ограничения.
* **Нет учёта изменений среды** (`sha256` файлов раннера) — заменяется git'ом.

## 9. Окружение: Windows и текущая машина

Текущая машина по `logs/report.txt` (отчёт 2026-12-03 15:16:59) и `setup.json`:

| Параметр | Значение | Источник |
|---|---|---|
| GPU / VRAM | NVIDIA GeForce RTX 3070, 8192 MiB (6828 свободно на момент отчёта) | `setup.json:420-422`; `report.txt:13` |
| RAM | 32637 MiB | `setup.json:423` |
| Python | 3.12.0 (`venv/Scripts/python.exe`; системный — `Python312`) | `venv/pyvenv.cfg`; `setup.json:2-3` |
| Docker / compose | Docker Desktop, compose 2.18.1, образ `ubuntu:22.04` | `setup.json:5-7` |
| llama.cpp | 1.1.0-dev, build 12939, commit `0df40737c`; `llama-server.exe` в `resources/llama.cpp` | `setup.json:8,424-427` |
| Сервер | `http://127.0.0.1:8090`, ctx 17408, pid 11668, reasoning выключен | `setup.json:434-438`; `report.txt:16-17` |

Операционные факты:

* **winnat/Hyper-V.** Служба резервирует диапазоны TCP-портов, и bind падает при пустом `netstat` (порт 9931 попадал в `[9850-9949]` после старта Docker — исторический замер). `setup.py` спрашивает `netsh ... show excludedportrange` и исключает диапазоны из выбора порта (`setup.py:excluded_port_ranges`), с явным предупреждением, что остановка winnat ломает NAT Docker (`setup.py:port_state`). Порт 8090 выбран свободным.
* **Git Bash / MSYS.** Пути вида `/c/Users/...` нормализуются в `C:/...` (`setup.py:normalize_path`); `shutil.which` отдаёт приоритет `.exe`, потому что рядом с `docker.exe` лежит bash-обёртка (`setup.py:which_exe`). В Git Bash флаги на `/` конвертируются в пути — нужны двойные слэши (историческое наблюдение), а setup печатает `taskkill /PID ...` для ручного копирования (`setup.py:phase_report`) — в Git Bash такая строка как есть не сработает. Прогресс-строки не перерисовываются под mintty/pipe (`setup.py:Progress`).
* **UTF-8.** Консоль обоих процессов переводится в UTF-8 через `reconfigure` с ошибкой-заменой: `runner.py:16-19`, `setup.py:_init_console`.
* **Low integrity.** Репозиторий может быть Low-labelled (так делает песочница); venv внутри наследует метку и не может писать в `checkpoints/` или достучаться до Docker — setup проверяет это пробой (`setup.py:_venv_worlds_problem,1352-1366`), кладёт `venv_unusable` в кеш и советует системный Python (`setup.py:phase_python,1356-1362`). Рантайм запускается тем интерпретатором, которым вызван `run.py` (`run.py:36`), а setup миры больше не запускает (`setup.py:phase_smoke`).
* **TLS и зеркала.** GitHub может отдавать цепочку без промежуточного сертификата; клиент пробует проверенный TLS, затем непроверенный контекст с предупреждением, а целостность проверяет структурно (zip/GGUF) и по sha256 (`setup.py:_verified_ctx`). Для `github.com`/`api.github.com` перебираются зеркала (`setup.py:GH_API,389-393`).
* **CUDA-сборка переносима.** `resources/llama.cpp` — распакованный релиз: `llama-server.exe` вместе с `cudart64_12.dll`, `cublas64_12.dll`, `cublasLt64_12.dll`, `ggml-cuda.dll`; отдельный CUDA Toolkit для запуска не нужен. Setup скачивает main-архив и cudart-архив подходящей версии (`setup.py:pick_llama_assets,1690-1746`).
* **Драйвер против CUDA-версии.** Сборка выбирается по максимальной CUDA, которую поддерживает установленный драйвер (`setup.py:pick_llama_assets,1663-1672,1693-1698`); старый драйвер не загрузит новый runtime.

## 10. Тесты

Три независимые команды (запускаются из корня):

```powershell
python tests\test_setup.py
python tests\test_setup_flows.py
python tests\test_setup_scenarios.py
```

| Файл | Что проверяет | Границы |
|---|---|---|
| `tests/test_setup.py` | чистые функции: разбор GGUF, порты, зеркала и выбор релиза, `--help`/server command, оценка KV, пресеты контекста | зависит от локального блоба Ollama `~/.ollama/models/blobs/sha256-370c...`; при отсутствии — `[skip]` (`tests/test_setup.py`); кеш пишется в `%TEMP%` (`tests/test_setup.py`) |
| `tests/test_setup_flows.py` | диалоги, флаги, переиспользование сервера, модель/контекст, диагностика docker, поведение `--check`/владение процессом, кеш, порядок фаз и коды выхода | без Docker, GPU и сети (docstring, `tests/test_setup_flows.py:1-7`) |
| `tests/test_setup_scenarios.py` | полная цепочка фаз с замоканными внешними эффектами: чистая машина, тёплая, `--check`, падение llama | 4 сценария (`tests/test_setup_scenarios.py:163,199,234,275`); всё внешнее замокано (`tests/test_setup_scenarios.py:1-7`) |

Что **не** покрыто: ни один тест не импортирует рантайм (`scripts/*.py`, `run.py`, `deploy.py`); все три файла грузят только `setup.py` через `importlib` (`tests/test_setup.py`, `tests/test_setup_flows.py:14-18`, `tests/test_setup_scenarios.py:16-20`). Поэтому планировщик, LLM-клиент, тулзы, память, персистентность, deploy/run и broadcast тестами не проверяются. Нет интеграционного прогона с Docker/GPU/настоящей моделью. Тесты сетапа не запускают Docker, GPU и сеть.

Рабочие папки тестов — `tests/.work/<pid>/...` (`tests/test_setup_flows.py:23-24`, `tests/test_setup_scenarios.py:23-24`), gitignore (`.gitignore:20`). Сами тесты их не удаляют; каталог чистится вручную (снимок 2026-12-03: очищен).

## 11. Артефакты и раскладка

| Путь | Что это | В git | Состояние |
|---|---|---|---|
| `resources/llama.cpp/` | Переносимая CUDA-сборка llama.cpp (exe + dll) | нет (`.gitignore:15`) | работает, нужна setup'у |
| `resources/models/` | Место для GGUF | нет (`.gitignore:12`) | пусто; модель берётся из кеша Ollama (`setup.json:428`) |
| `checkpoints/` | Миры, создаются `deploy.py` | нет (`.gitignore:1`) | пусто; `checkpoint_NNN` нет ни одного. Остаток `setup_smoke/` удалён 2026-12-03 |
| `logs/` | `report.txt`, `setup.log`, `llama-server.log` | нет (`.gitignore:13`) | только рабочие логи; разовые скрипты-пробы удалены 2026-12-03 |
| `setup.json` | Машинный кеш, 28 ключей | нет (`.gitignore:10`) | пишется атомарно, копируется в миры (`manifest.json:7`) |
| `venv/` | Python 3.12.0 | нет (`.gitignore:14`) | рантайму не нужен: pip-зависимостей нет |
| `tests/.work/` | Рабочие папки тестов | нет (`.gitignore:20`) | создаётся прогоном; на снимке 2026-12-03 очищен |
| `.refactor/` | Отчёты аудита и скрипт переноса ссылок | нет (untracked, локальный exclude) | временный материал рефакторинга; удаляется по завершении этапов A/B |

В git: `run.py`, `deploy.py`, `manifest.json`, `cfg.json`, `docker-compose.yml`, `setup.py`, `scripts/`, `prompts/`, `tests/`, `docs/`; всё остальное из таблицы — машинное или сгенерированное.

Исторические остатки: `.gitignore`-записи `worlds/`, `kv/`, `long.txt`, `Modelfile`, `llama.cpp/`, `models/` (планировавшийся переезд/старые пути). Самые свежие `logs/report.txt` и `setup.json` — источник фактов о машине, их не нужно дублировать в документации.

## 12. Второй ПК

`setup.py` теперь сам поднимает окружение: ставит Python (через `winget`, при отсутствии — с python.org), Docker Desktop и запускает его, llama.cpp (скачивание релиза с зеркалами), модель (локальные файлы/Ollama/HuggingFace) — фазы `python → docker → llama → model → port → context → server → smoke → report` (`setup.py:PHASE_ORDER`, `setup.py:PHASES`, `setup.py:parse_args`). Ручная установка CUDA Toolkit не нужна: сборка приходит вместе с cudart-архивом (`setup.py:install_llama`), а драйвер только ограничивает максимальную CUDA-версию сборки.

Специфика 8/16 ГБ:

* **8 ГБ VRAM.** Контекст вычисляется планировщиком из свободной VRAM, весов, буфера 1280 MiB и SWA-оверхеда (`setup.py:plan_context`); на этой машине итог — 17408 (`setup.json:435`). Ожидать 128k от 8-ГБ карты при текущем кеше модели (5238 MiB) нельзя; исторические 128k получены на Q4_0 4362 MiB (см. §5.1, §5.3).
* **16 ГБ RAM.** При `ram_total_mib <= 16384` сервер автоматически получает `--cache-ram 2048`, иначе дефолтный prompt-cache вместе с WSL2 выдавит систему (`setup.py:build_server_cmd`). На текущей машине 32637 MiB, поэтому флага нет (`setup.json:438`).
* **Порты.** Выбираются из кандидатов `8090, 8080, 8091, 8181, 18090` (`setup.py:PORT_CANDIDATES`) с учётом зарезервированных winnat-диапазонов и занятости (`setup.py:excluded_port_ranges`, фаза порта 2134-2198).
* **Целевой профиль из старого плана** — RTX 3070 8 ГБ, i5 10-го поколения, 16 ГБ RAM (исторический снимок, git `96780c1:docs/diff01.md` §12); это план, а не проверенная конфигурация второго ПК.

## Ссылки

* [architecture.md](architecture.md) — зачем проект, целевая модель мира, целевой API, отвергнутые решения.
* [setup.md](setup.md) — установщик, фазы, флаги, схема `setup.json`, типовые проблемы, тесты установки.
* [roadmap.md](roadmap.md) — порядок работ, открытые решения, ближайшие задачи.
* [README.md](README.md) — карта документации и правила достоверности.
