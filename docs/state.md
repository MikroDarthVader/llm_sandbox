# Как устроено сейчас

**Снимок: 2026-12-04, после слияния origin с веткой SOCIAL/GOV/SEC.** Источник истины — код в рабочем дереве. Исторические снимки, на которых основан этот файл (`docs/design.md`, `docs/diff01.md`, ноябрь 2026), удалены при консолидации и доступны в git: `git show 96780c1:docs/diff01.md`. Всё проверяемое ниже сверено с кодом; числа замеров и наблюдения помечены как исторические. Статус документа: **снимок, обновлять при изменениях**. Целевой дизайн — [architecture.md](architecture.md), установка — [setup.md](setup.md), план работ — [roadmap.md](roadmap.md).

## 1. Кратко

| Работает | Не работает |
|---|---|
| Раунды: apply → work → close; бюджеты из голосов прошлого раунда, fallback `pool/N` (`scripts/round.py:run_round`, `scripts/gov.py:allocate`) | LIFE: пул имён, grace-раунды, архив/спавн, трекинг ссылок |
| LLM-клиент: SSE-стриминг, tool calls, обрыв по таймеру, один retry, `--api-key` + проверка 401 (`scripts/llm.py:LLMClient`, `scripts/agents.py:LLMAgent`) | ADMIN: канал propose_to_admin → пауза → ответ (сейчас только inbox/broadcast) |
| 21 тулза: `run_bash`, memory×3, чаты×6, GOV×8, state×3 (`scripts/tools.py:TOOLS_SCHEMA`; реестр подсистем) | PROMPT: конституция и genesis; `prompts/genesis.md` нет |
| Память агента на хосте, 1600 символов, атомарная запись (`scripts/memory.py:CHAR_LIMIT`) | Токенизатор: лимиты в символах, не в токенах |
| SOCIAL: чаты в SQLite, приватность, лимит 2000 токенов, unread-уведомления (`scripts/social.py`) | Per-round safety timeout |
| GOV: `vote_budget`/`get_budget_votes`, proposals spawn/archive/admin, кворум, доставки результатов (`scripts/gov.py`) | Спавн/архивация агентов применяются частично: spawn только в очередь до LIFE |
| SEC: `cap_drop: ALL` + 9 add-back, `no-new-privileges`, LLM за `--api-key`, контейнер получает 401 (`docker-compose.yml`, `setup.py:phase_smoke`) | — |
| Персистентность мира: `world_state/world.json` + resume; lock на мир; preflight llama-server (`scripts/runner.py`, `run.py`) | — |
| deploy → `worlds/<имя>`, `run.py` запускает **текущий каталог** (`cd <world> && python run.py`), машинный конфиг из корня/копии (`deploy.py`, `run.py:current_world`) | — |

## 2. Структура

```
llm_sandbox/
├── run.py                  запуск мира: docker compose up + runner.py
├── deploy.py               снимок среды по manifest.json в worlds/<имя>
├── manifest.json           whitelist копируемых файлов (состав — manifest.json)
├── cfg.json                проектный конфиг мира (18 строк)
├── docker-compose.yml      контейнер: ubuntu:22.04 + bind-mount ./world_state/fs:/root
├── setup.py                установщик окружения (9 фаз; тема setup.md)
├── setup.json              машинный кеш, gitignore, в мир копируется
├── scripts/                14 модулей рантайма (core, stateio, agents, round, runner, runlog,
│                           llm, tools, context, memory, social, gov, status, worlds)
├── prompts/                base_system.md, user_task.md; genesis.md отсутствует
├── tests/                  8 офлайн-наборов + testkit.py (см. dev_guides/testing.md)
├── docs/                   README, architecture, state, setup, roadmap, dev_guides/
├── resources/llama.cpp/    переносимая CUDA-сборка llama.cpp
├── resources/models/       пусто в этом клоне (модель берётся из кеша Ollama)
├── worlds/                 миры, создаёт deploy.py (в git не входят)
├── world_state/            состояние мира, если играем в корне (логи, агенты, fs, lock)
├── logs/                   report.txt, setup.log, llama-server.log
└── venv/                   Python 3.12.0; рантайму не нужен (pip-зависимостей нет)
```

| Модуль | Что содержит | Ключевые строки |
|---|---|---|
| `scripts/core.py` | `TurnClock` (monotonic, `clamp`), `TurnResult`, `AgentState`, `WorldState` | `core.py:TurnClock` |
| `scripts/agents.py` | `LLMAgent` — цикл генерация → тулколы → результат, один retry; протокол `Agent` для тестов планировщика | `agents.py:LLMAgent` |
| `scripts/round.py` | `run_round`: перестановка, бюджет, таймеры, отчёт | `round.py:run_round` |
| `scripts/runner.py` | Точка входа: цикл раундов, логгер, мир, resume, pause/broadcast, `load_cfg` | `runner.py` |
| `scripts/runlog.py` | HTML-журнал прогона: системный промпт, вводные хода, события с цветовой семантикой | `runlog.py:Renderer` |
| `scripts/llm.py` | SSE-клиент llama-server на `http.client`, сборка tool calls | `llm.py:LLMClient` |
| `scripts/tools.py` | 4 JSON-схемы тулзов + `execute_tool` (bash в контейнере, память на хосте) | `tools.py:TOOLS_SCHEMA` |
| `scripts/memory.py` | Пул заметок агента на хосте: `CHAR_LIMIT=1600`, монотонные id | `memory.py` |

## 3. Что работает по подсистемам

### 3.1 Планировщик раунда

`TurnClock` живёт на `time.monotonic()` (`core.py:TurnClock`): перевод системных часов не меняет длину хода. `clamp(wanted_s)` (`core.py:TurnClock`) — соглашение для блокирующих вызовов: таймаут режется остатком бюджета. На него садятся bash (`tools.py:execute_tool`), чтение SSE и даже рукопожатие с сервером (`llm.py:LLMClient`).

Раунд (`round.py:run_round`): живые = все агенты (`round.py:run_round`, фильтра по статусу нет), бюджет агента `pool/n` (`round.py:run_round`), порядок — `random.Random(seed + round)` (`round.py:run_round`), ходы строго последовательные (`round.py:run_round`), `RoundReport` хранит pool/wall/результаты (`round.py`). Падение агента ловится как `Exception` и превращается в `TurnResult(..., "error")`; в `note` попадает только `type: msg`, без traceback (`round.py:run_round`).

Ограничение: `rounds` в `cfg.json` — **абсолютная цель** мира, а не «сыграть ещё N» (`runner.py:main`); CLI-переопределения нет. Доигранный мир при повторном запуске молча завершается (`runner.py:main`, сводки нет). Пустой мир — валидный конец: `run_round` возвращает пустой отчёт без деления на ноль (`round.py:run_round`), раннер печатает `[done] no agents left`.

### 3.2 LLM-клиент

`LLMClient.chat` (`llm.py:LLMClient`) — stdlib `http.client`, без pip-зависимостей. Запрос: `POST /v1/chat/completions`, `stream: true`, `cache_prompt: true`, `enable_thinking: false`, сэмплинг из `cfg.llm.*` (`llm.py:LLMClient`). Стриминг: чтение построчно, разбор только строк `data:` (`llm.py:LLMClient`). `tool_calls` собираются по `index`, id при отсутствии синтезируется (`llm.py:LLMClient`). Счётчики: `tokens` — **инкремент на SSE-чанк**, `reasoning` — на reasoning-чанк, `ttft_s` — время до первого куска (`llm.py:LLMClient`). Пауза по таймеру: сокет закрывается, llama-server отменяет задачу при дисконнекте (`llm.py:LLMClient,92-93`); на `socket.timeout` цикл продолжается и перепроверяет часы (`llm.py:LLMClient`).

Известные ограничения: счётчики `tokens`/`reasoning` — это SSE-чанки, а не токены (`llm.py:LLMClient`); `finish_reason == "length"` фиксируется, но не интерпретируется (`llm.py:LLMClient`); 200 с не-SSE телом даёт пустое завершение. Сетевые ошибки (`ConnectionError`, `RemoteDisconnected`, `socket.timeout`) превращаются в `RuntimeError`; `LLMAgent` делает один повтор через ≤2 s, затем ход завершается ошибкой (`agents.py:LLMAgent`).

### 3.3 Тулзы

Четыре схемы (`tools.py:TOOLS_SCHEMA`): `run_bash(command, max_output_chars=500)`; `memory_add(text)`, `memory_update(id, text)`, `memory_delete(id)`. `execute_tool` (`tools.py:execute_tool`) в каждом ответе ставит `_meta = {elapsed_s, remaining_budget_s, round}` (`tools.py:execute_tool`); `remaining_context_tokens` нет.

`run_bash` идёт через `docker exec` с **внутренним** `timeout -k 2 <t>` — процесс убивается в контейнере, внешний `subprocess.run(timeout=t+5)` страхует сам docker CLI (`tools.py:execute_tool`). Вывод = stdout+stderr, режется по `min(max_output_chars, 8000)`; при обрезке добавляется `truncated_chars`, маркера в тексте нет (`tools.py:execute_tool`). Пустая команда отвергается, нечисловой `max_output_chars` заменяется дефолтом, ошибки `docker` возвращаются как `{error}` (`tools.py:execute_tool`). `LLMAgent` дополнительно оборачивает любой вызов тулзы в try/except: упавшая тулза не рвёт ход (`agents.py:LLMAgent`). Память исполняется на хосте через `memory.apply`, минуя контейнер (`tools.py:execute_tool`).

### 3.4 Память

`CHAR_LIMIT = 1600` символов — приближение «400 токенов × 4» (`memory.py:CHAR_LIMIT`). Данные: `world_state/agents/<name>.json` (`memory.py:_path`), `{memory: [{id, text}], next_id}`. Id монотонные и не переиспользуются (`memory.py:apply`). API write-only: три метода, чтения нет — память целиком рендерится в system message (`memory.py:render`; `agents.py:LLMAgent`). Снимок берётся **в начале хода** (`agents.py:LLMAgent`), поэтому `memory_*` внутри хода меняют диск, но не текущее сообщение; новый снимок — со следующего хода. Это осознанно ради префикс-кеша (см. §5). Ответы: `{ok, usage_pct}` либо `{error}`; проценты считаются от символов (`memory.py:apply`).

Хрупкость: `save` атомарна (`.tmp` + `os.replace`, `memory.py:save`), но битый JSON после ручного вмешательства делает `load` исключением в начале каждого хода (`memory.py:load`, `agents.py:LLMAgent`), и агент не восстанавливается.

### 3.5 Персистентность мира и пауза

`world_state/world.json` хранит `{round, agents}`; запись атомарная — `.tmp` + `Path.replace` (`runner.py:save_world`), без fsync. При старте, если файл есть, мир продолжается с сохранённого раунда (`runner.py:load_world`); иначе агенты берутся из `cfg.agents` (`runner.py:load_world`). Изменения `cfg.agents` на существующем мире игнорируются. Всё состояние мира живёт в одном каталоге `world_state/`: `world.json`, `logs/log.jsonl` (таймлайн раундов), `agents/` (память), `admin/broadcast.json`, `run.lock`, `fs/` (bind-mount контейнера).

Сигналы: первый Ctrl+C ставит флаг «доиграть раунд» (`runner.py:_sigint`), после раунда мир сохраняется (`runner.py:main`) и открывается интерактивная пауза (`runner.py:pause`): Enter — продолжать, `exit` — выйти, любой другой текст сохраняется как `world_state/admin/broadcast.json` на следующий раунд (`runner.py:save_broadcast`) и вставляется каждому агенту в user-сообщение (`runner.py:main`, `agents.py:LLMAgent`). Второй Ctrl+C — жёсткий выход: **недоигранный раунд не засчитывается** и повторится при resume (`runner.py:main`). Broadcast-файл пишется атомарно. Это единственный «админ-канал» в коде; целевой дизайн запрещает broadcast (`architecture.md` §3.6, §9), поэтому механизм документируется здесь как фактический (решение — `roadmap.md` §4).

### 3.6 deploy и run

`deploy.py` читает `manifest.json` (21 файл, включая `setup.py`) **текущего каталога** и создаёт мир: без аргумента — `worlds/world_NNN` с наименьшим свободным номером, `python deploy.py <имя>` — `worlds/<имя>`, `--to <имя>` — то же самое, `--to <путь>` — ровно этот путь, где последняя папка и есть имя мира (пустая или отсутствующая). Источник — любой мир: манифест едет в мире, поэтому `cd <мир> && python deploy.py` снимает копию этого мира, а `world_state/` не копируется никогда. Копирование атомарное (`<dst>.tmp` → переименование); отсутствующий файл — `skip`, ноль скопированных — ошибка, запуск поверх текущего каталога отвергается. `setup.json` в манифесте: машинный кеш на момент снимка уезжает в мир, но владелец кеша — `setup.py` этого мира, поэтому после смены ключа или порта мир до-провижнят повторным `setup` в нём (пайплайн — [README.md](README.md) §«Пайплайн запуска»).

`run.py` запускает **только текущий каталог**: он не принимает имени мира и не ищет «последний» — `cd worlds/<имя> && python run.py` или `python run.py` прямо в корне репозитория. Корень — допустимый мир: его `world_state/` перечислен в `.gitignore`, поэтому прогон на месте не пачкает коммит. Проверяется только наличие `cfg.json` и `scripts/runner.py`; чужой каталог отвергается. Машинный конфиг берётся из `setup.json` рядом с `run.py` (в мире — его собственный кеш) и из env. Перед `docker compose up` — чекап окружения: `api_status` (`llm.py:api_status`, `GET /v1/models` с ключом из кеша) различает «нет setup.json», «нет порта», «сервер недоступен», «ключ отвергнут» и «сервер принимает запросы без ключа»; при проблеме `run.py` печатает `[env] …` и однократно запускает `setup.py` в этом каталоге (коды 0 и 2 — успех, 2 = предупреждения; если установщика нет или выставлен `LLM_SANDBOX_NO_SETUP=1`, как в `setup.py --smoke`, — ошибка). Затем создаётся `world_state/fs`, `docker compose up -d`, запуск `scripts/runner.py` тем же интерпретатором с cwd мира. На время прогона ставится `world_state/run.lock` — второй `run.py` в том же мире отказывается.

### 3.7 Контейнер

`docker-compose.yml`: сервис `agent-env`, образ `${CONTAINER_IMAGE:-ubuntu:22.04}`, имя `${CONTAINER_NAME:-agent-env}`, `command: ["sleep", "infinity"]`, `working_dir: /root`, bind-mount `./world_state/fs:/root`. Харденинг: `cap_drop: [ALL]`, 9 точечных add-back (CHOWN/DAC_OVERRIDE/FOWNER/FSETID/MKNOD/NET_RAW/SETFCAP/SETGID/SETUID), `no-new-privileges:true`; `read_only` нет — агентам нужен apt, они root в своём контейнере. `run.py` не делает `docker compose down` — контейнер остаётся после выхода (`run.py:main`); это известный B19.

### 3.8 Журнал прогона

`Logger` пишет два стока из одного потока событий (`runner.py:Logger._j`): `world_state/logs/log.jsonl` — машинный журнал и `world_state/logs/run.html` — человеческий документ прогона (`scripts/runlog.py:Renderer`). В HTML `run_start` один раз показывает настройки мира и **общий system prompt** (`prompts/base_system.md`); перед каждым ходом событие `prompt` печатает личные вводные агента — секции контекста (`gov`/`memory`/`social`) и user-сообщение; дальше идут reasoning, генерация, каждый tool call с аргументами, результатом и `_meta`, строки gov и предупреждения. Цвета: у каждого агента свой стабильный оттенок (хеш имени), секции подписаны модулем, tool/result — оранжевый/зелёный, ошибки — красный, gov — циан, reasoning — фиолетовый. Документ дописывается в конец и не закрывается `</body>` (жёсткий kill оставляет читаемый файл), перезагружается раз в 4 с и держит хвост, пока страница не прокручена вверх. Токен в журнал не попадает: `Logger._redacted` вырезает `llm.api_key`.

## 4. Конфигурация

### 4.1 `cfg.json` — проектный конфиг (18 строк)

| Ключ | Значение | Кто читает | Вердикт |
|---|---|---|---|
| `seed` | 42 | `round.py:run_round` (перестановка) | живой; сэмплинг LLM им не сидируется |
| `rounds` | 2 | `runner.py:main` | абсолютная цель, не «ещё N» |
| `budget.total_pool_s` | 300.0 | `round.py:run_round` | живой; совпадает с целевым (`architecture.md` §3.3) |
| `llm.host` | 127.0.0.1 | `runner.py:load_cfg` | принудительно loopback |
| `llm.port` | 8090 | `runner.py:load_cfg` | фолбэк: env от `run.py` и `setup.json` важнее |
| `llm.max_tokens`, `temperature`, `top_p`, `top_k` | 600 / 1.0 / 0.95 / 64 | `agents.py:LLMAgent` | живые |
| `agents[].name` | Alice, Bob, Carol | `runner.py:load_world` | только при создании мира |

Мёртвых ключей в `cfg.json` больше нет: `agent_type`, `agents[].behavior` и `stub` удалены вместе
со `StubAgent`; скрытый `pause_each_round` и чтение `cfg.container` тоже убраны.

**Образ:** владелец — машинная часть. `run.py` берёт `setup.json.image`, если файла нет —
`ubuntu:22.04`; `docker-compose.yml` даёт тот же env-дефолт. Проектный `cfg.container.image`
больше не читается (в целевую схему `architecture.md` §7 входит как [план]).

### 4.2 `setup.json` — машинный кеш

Пишется только `setup.py` того каталога, который он провижнит, атомарно: `.tmp` + `os.replace` (`setup.py:Cache`). В git не входит (`.gitignore`); строка `setup.json` в `manifest.json` копирует кеш в мир на момент снимка. **Порядок владения адресом сервера** (`runner.py:load_cfg`): `LLM_SANDBOX_LLM_PORT` от `run.py` → `setup.json.port` мира → `cfg.json.llm.port`; `host` всегда `127.0.0.1`. Env от `run.py` — производная от кеша этого же мира, «живого» источника в цепочке нет: если мир снят до генерации ключа или ключ сменился, `run.py` обнаруживает это чекапом (`api_status`) и до-провижнит мир через `setup.py` (§3.6). Остальные ключи нужны setup'у либо не читаются вовсе.

Write-only ключи (пишутся, не читаются нигде): `llama_cuda`, `llama_help_hash`, `gpu_name`,
`vram_total_mib`, `llama_version_full` (дубль `llama_version`) — пишет `setup.py:phase_llama`;
`model_repo` — `setup.py:_model_from_hf`; `model_ctx_train`, `model_has_template`,
`model_sha256`, `model_fingerprint` — `setup.py:_store_model`; `server_started_at` —
`setup.py:launch_server`. Всего 11.

### 4.3 Мёртвые и висячие поля

* Ключи целевой схемы, которых в `cfg.json` нет (`architecture.md` §7): `container.name`, `container.volume`, `budget.mrot_s`, `budget.memory_limit_tokens`, `proposals.*`, `lifecycle.*`, `timers.round_safety_timeout_s`, `names.pool`, `user_task`, `genesis`, `llm.model`, `llm.num_ctx`, `llm.num_predict`.
* `cfg.json` без `llm.port` и без `setup.json` упадёт `KeyError` при запуске клиента (`runner.py:main`): проект обязан содержать `llm.port` как фолбэк.
* `setup.json.image` — единственный источник образа для рантайма; `docker-compose.yml:3` только дефолт, если env не передан.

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

При C = 128k: 18.9 s линейного члена + 22.6 s квадратичного = 41.5 s; экстраполяция R(128k) ≈ 2100 tok/s, decode ≈ 30–35 tok/s. Экономика хода даёт потолок ~91k токенов, то есть 128k — 40% запаса над реальным потолком. Оговорка: потолок посчитан для бюджета 100 s; исторические прогоны шли с пулом 45 s (15 s на ход при 3 агентах), поэтому к ним число напрямую не применялось; текущий `cfg.json` даёт пул 300 s.

### 5.5 Флаги сервера

Команда не хранится в коде константой — её строит `build_server_cmd` (`setup.py:build_server_cmd`) из кеша и `llama_flags`:

* `-m <model> --host 127.0.0.1 --port <port> --jinja` — всегда; сервер слушает только loopback, чтобы контейнер не мог обойти бюджет через `curl host.docker.internal` (`setup.py:LLAMA_HOST`);
* `-c <ctx>` (если флаг поддерживается), `-fa on`, `-np 1`, `-ngl 999`, `--no-mmproj` (`setup.py:build_server_cmd`) — `--no-mmproj` отключает vision-проектор, иначе llama.cpp выключает переиспользование кеша;
* `--reasoning-budget 0` (или `--reasoning off`, если первого флага нет) — **применяется автоматически** (`setup.py:build_server_cmd`); это закрывает старую утечку thinking (исторический замер), хотя клиент по-прежнему шлёт `enable_thinking: false` (`llm.py:LLMClient`) и считает reasoning-чанки (`llm.py:LLMClient`);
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
| Чаты | 6 методов, приватность, unread, поиск (`architecture.md` §3.6) | нет; в `TOOLS_SCHEMA` нет чатов (`tools.py:TOOLS_SCHEMA`) | не начато |
| Proposals | spawn/archive/to_admin + голосование, кворум, окно (`architecture.md` §3.4) | нет | не начато |
| Бюджет-голосование | `M=20`, `D=TOTAL−N·M`, `vote_budget` (`architecture.md` §3.3) | только равное `pool/n` (`round.py:run_round`) | не начато |
| Lifecycle и имена | статусы, grace 2, архив, пул имён (`architecture.md` §3.1, §3.8) | 3 имени в `cfg.json:14-18`; `born_round/status/behavior` не меняются (`core.py`), `alive()` не вызывается (`core.py:WorldState`) | не начато |
| Админ-канал | `propose_to_admin`, пауза для ответа (`architecture.md` §3.9) | интерактивная пауза → `broadcast.json` → реплика в user-сообщении (`runner.py:load_broadcast`); направление админ→агенты, не агент→админ | заменено другим механизмом |
| Тулзы | 21 сигнатура (`architecture.md` §4) | 4: `run_bash` + 3 memory (`tools.py:TOOLS_SCHEMA`) | 4 из 21 |
| Память | 400 токенов, `total_tokens/percent` (`architecture.md` §3.5) | 1600 символов, `usage_pct` (`memory.py:CHAR_LIMIT`) | другая единица |
| Токенизатор | нужен для памяти, капа bash и `remaining_context_tokens` | нет; всё в символах | не начато |
| `_meta` | `{elapsed_s, remaining_budget_s, remaining_context_tokens, round}` (`architecture.md` §4) | три поля из четырёх (`tools.py:execute_tool`) | нет `remaining_context_tokens` |
| Retry LLM | 1 повтор через 2 s, затем forfeit хода (`architecture.md` §2) | один повтор в `LLMAgent`, затем ход завершается ошибкой (`agents.py:LLMAgent`) | сделано |
| Per-round safety timeout | 900 s (`architecture.md` §3.3) | нет; только per-turn `TurnClock` | не начато |
| Харденинг контейнера | `cap_drop`, `no-new-privileges` (`architecture.md` §3.7) | голый compose (`docker-compose.yml:1-8`) | не начато |
| Genesis | `genesis.md`, парсинг `## N` (`architecture.md` §6) | файла нет, в манифест не входит; рантайм читает только два промпта (`runner.py:main`) | нет файла, нет загрузчика |
| System message | идентичность, мир, тулзы, события, память (`architecture.md` §5) | заглушка + снимок памяти + task (`agents.py:LLMAgent`; `prompts/base_system.md:1-9`) | минимальная версия |
| Фазы раунда | apply → work → close → save (`architecture.md` §3.2) | work (`round.py:run_round`) + save (`runner.py:save_world`) | только work/save |
| Учёт изменений среды | sha256 файлов раннера в `log.jsonl` | нет; git частично заменяет | отложено |
| Fail-fast чтений | ошибка чтения вместо тихого нуля (`architecture.md` §3.6) | нечего читать, пока нет SOCIAL | придёт с SOCIAL |

## 8. Исправлено и известные дефекты

Сверено с `.refactor/runtime_audit.md` §8 (P0/P1/P2). Здесь разделены **сделанное в этапе B**,
**оставшиеся баги** и **принятые ограничения**.

### 8.1 Исправлено в этапе B (2026-12-03)

| Было | Как теперь |
|---|---|
| B1: жёсткий Ctrl+C сохранял недоигранный раунд | `round` не засчитывается, при resume раунд повторяется (`runner.py:main`) |
| B2: мир доверял скопированному `setup.json` без проверки | порт от `run.py` через env важнее снимка; `/health` проверяется до запуска мира и в раннере (`run.py:main`, `runner.py:load_cfg`) |
| B3: проверенный setup docker-путь не доходил до рантайма | `run.py` читает корневой `setup.json` и передаёт `LLM_SANDBOX_DOCKER` раннеру и тулзам (`run.py:main`) |
| B5: `StubAgent` и его конфиг мертвы | удалены; `AgentState` больше не содержит `behavior`, старый `world.json` читается с игнорированием лишних ключей (`runner.py:_agent_state`); протокол `Agent` остался для тестов |
| B6: манифест ссылался на отсутствующий `genesis.md` | строка удалена; деплой копирует всё, что есть в манифесте, а отсутствующее печатает как `skip` |
| B7: `deploy.py --to` падал на существующей пустой папке | пустая папка принимается, файл-цель отвергается, подсказка запуска верна и для внешней папки (`deploy.py:main`) |
| B8: `run.py` видел только `checkpoint_<число>` | быстрый изолированный прогон — `python deploy.py` (без имени) → `worlds/world_NNN`; именованный — `deploy.py <имя>`; запуск — `cd <мир> && python run.py` без аргументов (`deploy.py:next_world`, `run.py:current_world`) |
| B9: обрыв рвал ход без retry, рукопожатие не резалось таймером | один retry в `LLMAgent`, `clock.clamp` на рукопожатие, сетевые ошибки оборачиваются (`agents.py:LLMAgent`, `llm.py:LLMClient`) |
| B10: аргументы тулзов не валидировались | пустая команда, не-объект аргументов, мусорный `max_output_chars` и ошибки docker возвращаются как `{error}` (`tools.py:execute_tool`); исключение тулзы не рвёт ход (`agents.py:LLMAgent`) |
| B11: запись памяти не атомарна | `.tmp` + `os.replace` (`memory.py:save`); битый JSON по-прежнему фатален (осталось) |
| B13: `n=0` делил на ноль | пустой раунд — валидный no-op (`round.py:run_round`), пустой мир завершает прогон штатно (`runner.py:main`) |
| B14: битый `world.json`/`broadcast.json` убивал прогон трейсбеком | `world.json` — понятная ошибка и просьба починить/удалить; битый broadcast игнорируется с предупреждением (`runner.py:load_world`, `runner.py:load_broadcast`) |
| B15: fallback-промпты маскировали сломанный деплой | промпты обязательны; при отсутствии — ошибка с подсказкой запускать через `deploy.py` (`runner.py:read_required`) |
| B18: `run.py .` мог принять мастер-дерево за мир | это разрешено осознанно: корень — валидный мир, `world_state/` в `.gitignore` (`run.py:current_world`) |
| B12: два `run.py` на одном мире гонялись | lock `world_state/run.lock` (`O_CREAT|O_EXCL`): второй запуск отказывается, lock снимается в `finally` (`run.py:acquire_lock`); после аварии lock удаляется вручную |
| утечка настроек: `pause_each_round`, `cfg.container`, `agent_type` | удалены; образ — из `setup.json.image` с дефолтом `ubuntu:22.04` (`run.py:main`) |

### 8.2 Оставшиеся баги

| # | Уровень | Дефект | Улика |
|---|---|---|---|
| B4 | P2 (решение) | Админ-broadcast противоречит дизайну («нет broadcast») и не имеет конфига/теста | `runner.py:load_broadcast`, `agents.py:LLMAgent`; решение — `roadmap.md` §4 |
| B16 | P2 | «Токены» в логе — счётчики SSE-чанков, не токены | `llm.py:LLMClient`; лог `runner.py:Logger` |
| B17 | P2 | `finish_reason == "length"` игнорируется: обрезанный ответ без тулколов завершает ход как `done` | `llm.py:LLMClient`, `agents.py:LLMAgent` |
| B19 | P2 | Контейнер не гасится после выхода: `up -d` без `down`/`finally` | `run.py:main` |

### 8.3 Ограничения и принятые дыры

* **Нет токенизатора** — лимит памяти в символах (`memory.py:CHAR_LIMIT`), кап bash в символах (`tools.py:execute_tool`), `remaining_context_tokens` отсутствует; точный endpoint llama-server не задействован.
* **Нет per-round safety timeout 900 s** — только per-turn `TurnClock` (`core.py:TurnClock`).
* **Нет харденинга контейнера** — агент root внутри, `world_state/fs` на хосте получает root-владельца (`docker-compose.yml:1-8`).
* **Нет конфиг-валидации** — `deploy.py` не открывает `cfg.json`, проверка `TOTAL/N >= M` не реализована (эта проверка — [план], `architecture.md` §7).
* **Промпты — заглушки**, genesis отсутствует; system message собирается из двух файлов и снимка памяти (`runner.py:main`, `agents.py:LLMAgent`).
* **Три агента хардкодом** — спавна, архивации и пула имён нет; `world.agents` не меняется.
* **Утечка thinking** гасится серверным флагом, но клиент не различает reasoning при подсчёте «токенов» (`llm.py:LLMClient`).
* **Traceback упавшего агента не пишется** — только `type: msg` в `note` (`round.py:run_round`).
* **Нет ротации логов** — `logs/setup.log` и `world_state/logs/log.jsonl` растут без ограничения.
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
* **UTF-8.** Консоль обоих процессов переводится в UTF-8 через `reconfigure` с ошибкой-заменой: `runner.py`, `setup.py:_init_console`.
* **Low integrity.** Репозиторий может быть Low-labelled (так делает песочница); venv внутри наследует метку и не может писать в `worlds/` или достучаться до Docker — setup проверяет это пробой (`setup.py:_venv_worlds_problem`), кладёт `venv_unusable` в кеш и советует системный Python (`setup.py:phase_python`). Рантайм запускается тем интерпретатором, которым вызван `run.py` (`run.py:main`), а setup миры больше не запускает (`setup.py:phase_smoke`).
* **TLS и зеркала.** GitHub может отдавать цепочку без промежуточного сертификата; клиент пробует проверенный TLS, затем непроверенный контекст с предупреждением, а целостность проверяет структурно (zip/GGUF) и по sha256 (`setup.py:_verified_ctx`). Для `github.com`/`api.github.com` перебираются зеркала (`setup.py:GH_API`).
* **CUDA-сборка переносима.** `resources/llama.cpp` — распакованный релиз: `llama-server.exe` вместе с `cudart64_12.dll`, `cublas64_12.dll`, `cublasLt64_12.dll`, `ggml-cuda.dll`; отдельный CUDA Toolkit для запуска не нужен. Setup скачивает main-архив и cudart-архив подходящей версии (`setup.py:pick_llama_assets`).
* **Драйвер против CUDA-версии.** Сборка выбирается по максимальной CUDA, которую поддерживает установленный драйвер (`setup.py:pick_llama_assets`); старый драйвер не загрузит новый runtime.

## 10. Тесты

Владелец темы — [`dev_guides/testing.md`](dev_guides/testing.md): восемь офлайн-наборов
(`test_setup`, `test_setup_flows`, `test_setup_scenarios`, `test_runtime`, `test_worlds`,
`test_social`, `test_gov`, `test_compose`), общий `tests/testkit.py`, правила и живой протокол.
Здесь только факт: все наборы запускаются напрямую, без pytest, Docker и сети; `test_setup.py`
использует локальный Ollama-блоб, если он есть на машине.

Что **не** покрыто офлайн: интеграционный прогон с Docker/GPU/настоящей моделью — это живой
протокол (`testing.md` §5).

Рабочие папки: `tests/.test_tmp_<pid>/` (`testkit.workdir`, удаляется `atexit`) и
`tests/.work/<pid>/` у наборов установщика; оба пути в `.gitignore`.

## 11. Артефакты и раскладка

| Путь | Что это | В git | Состояние |
|---|---|---|---|
| `resources/llama.cpp/` | Переносимая CUDA-сборка llama.cpp (exe + dll) | нет (`.gitignore`) | работает, нужна setup'у |
| `resources/models/` | Место для GGUF | нет (`.gitignore`) | пусто; модель берётся из кеша Ollama (`setup.json:428`) |
| `worlds/` | Миры, создаются `deploy.py` | нет (`.gitignore`) | живут здесь; в git не входят |
| `logs/` | `report.txt`, `setup.log`, `llama-server.log` | нет (`.gitignore`) | только рабочие логи установщика |
| `setup.json` | Машинный кеш | нет (`.gitignore`) | пишется атомарно, строка `setup.json` в `manifest.json` копирует его в мир |
| `venv/` | Python 3.12.0 | нет (`.gitignore`) | рантайму не нужен: pip-зависимостей нет |
| `tests/.work/` | Рабочие папки тестов | нет (`.gitignore`) | создаётся прогоном |
| `/world_state/` (корень) | Всё состояние мира, когда корень репозитория работает миром: `world.json`, `logs/log.jsonl`, `logs/run.html`, `agents/`, `admin/`, `fs/`, `run.lock` | нет (`.gitignore`) | создаётся `run.py` на месте |
| `.refactor/` | Временные отчёты аудита | нет | удалены 2026-12-03 |

В git: `run.py`, `deploy.py`, `manifest.json`, `cfg.json`, `docker-compose.yml`, `setup.py`, `scripts/`, `prompts/`, `tests/`, `docs/`; всё остальное из таблицы — машинное или сгенерированное.

Исторические остатки: `.gitignore`-записи `kv/`, `long.txt`, `Modelfile`, `llama.cpp/`, `models/` удалены при чистке 2026-12-03; актуальны `worlds/`, `world_state/`, `resources/`, `setup.json`, `logs/`, `venv/`, `tests/.work/`. Самые свежие `logs/report.txt` и `setup.json` — источник фактов о машине, их не нужно дублировать в документации.

## 12. Второй ПК

`setup.py` теперь сам поднимает окружение: ставит Python (через `winget`, при отсутствии — с python.org), Docker Desktop и запускает его, llama.cpp (скачивание релиза с зеркалами), модель (локальные файлы/Ollama/HuggingFace) — фазы `python → docker → llama → model → port → context → server → smoke → report` (`setup.py:PHASE_ORDER`, `setup.py:PHASES`, `setup.py:parse_args`). Ручная установка CUDA Toolkit не нужна: сборка приходит вместе с cudart-архивом (`setup.py:install_llama`), а драйвер только ограничивает максимальную CUDA-версию сборки.

Специфика 8/16 ГБ:

* **8 ГБ VRAM.** Контекст вычисляется планировщиком из свободной VRAM, весов, буфера 1280 MiB и SWA-оверхеда (`setup.py:plan_context`); на этой машине итог — 17408 (`setup.json:435`). Ожидать 128k от 8-ГБ карты при текущем кеше модели (5238 MiB) нельзя; исторические 128k получены на Q4_0 4362 MiB (см. §5.1, §5.3).
* **16 ГБ RAM.** При `ram_total_mib <= 16384` сервер автоматически получает `--cache-ram 2048`, иначе дефолтный prompt-cache вместе с WSL2 выдавит систему (`setup.py:build_server_cmd`). На текущей машине 32637 MiB, поэтому флага нет (`setup.json:438`).
* **Порты.** Выбираются из кандидатов `8090, 8080, 8091, 8181, 18090` (`setup.py:PORT_CANDIDATES`) с учётом зарезервированных winnat-диапазонов и занятости (`setup.py:excluded_port_ranges`, `setup.py:phase_port`).
* **Целевой профиль из старого плана** — RTX 3070 8 ГБ, i5 10-го поколения, 16 ГБ RAM (исторический снимок, git `96780c1:docs/diff01.md` §12); это план, а не проверенная конфигурация второго ПК.

## 13. 2026-12-04: SOCIAL/GOV/SEC и консолидация рантайма

Ветка с фичами и рефакторингом слита с консолидированным `setup.py` и структурой docs.
Изменения относительно снимка 2026-12-03:

- **Общие модули.** `scripts/stateio.py` — единый хост-IO (атомарная запись, tolerant JSON,
  `error()`/`as_int()`/`preview()`); `scripts/context.py` — сборка system message из секций
  (`CONTEXT_MODULES`); `scripts/worlds.py` — layout мира, общий для `deploy.py`, `run.py`,
  `setup.py` (`worlds/`, `world_state/`, manifest); `scripts/status.py` — read-only тулзы.
- **Реестр тулзов.** `scripts/tools.py:SUBSYSTEMS` — `memory`, `social`, `gov`, `status`;
  модуль подсистемы объявляет `TOOL_NAMES`/`TOOLS_SCHEMA`/`apply(...)`/`render_section(...)`.
  Итого 21 тулза против 4 на прошлом снимке.
- **Раунд.** `round.run_round` владеет тремя фазами: `gov.apply_phase` (применение proposals,
  доставки) → работа агентов с бюджетами из `gov.allocate` → `gov.close_phase` (кворум).
- **SOCIAL.** Чаты в `world_state/chats.db` (SQLite): `create_chat`, `list_chats`,
  `read_chat` (fail-fast на диапазоне >3000 токенов), `send_message` (≤2000 токенов,
  `reply_to`), `search_messages`, `leave_chat`; превью unread в system message.
- **GOV.** `vote_budget` (равный разделитель D, МРОТ 20 с из `cfg.budget.mrot_s`),
  `get_budget_votes`, `propose_spawn`/`propose_archive`/`propose_to_admin`, `list_proposals`,
  `read_proposal`, `vote_proposal`; окно `cfg.gov.proposal_window_rounds`; результаты
  анонимны и доставляются следующей фазой apply. `spawn` кладёт в `spawn_queue` до LIFE.
- **SEC.** `cap_drop: ALL`, точечные add-back (CHOWN/DAC_OVERRIDE/FOWNER/FSETID/MKNOD/NET_RAW/
  SETFCAP/SETGID/SETUID), `no-new-privileges`; `setup.py` поднимает llama-server с
  `--api-key`, токен маскируется в логах и `server_cmd`, смоук проверяет, что из контейнера
  без токена приходит 401; `--smoke` — один реальный раунд с этой проверкой.
- **LLM/раннер.** `LLMClient(api_key=...)`, событие `reasoning` отдельно от `gen`,
  `run.py` передаёт раннеру порт и ключ из кеша этого мира через env; lock на писателя.
- **Пайплайн (позже 2026-12-04).** `setup.py` входит в `manifest.json`; установщик провижнит
  каталог, в котором лежит, поэтому равнозначны `setup → deploy → run` и `deploy → setup → run`.
  `deploy.py`: источник — текущий каталог, без аргумента — наименьший свободный `world_NNN`,
  `--to <имя>` — `worlds/<имя>`, `--to <путь>` — ровно путь (последняя папка = имя мира, пустая
  или отсутствующая). `run.py` перед compose делает чекап `api_status` и при проблеме однократно
  запускает `setup.py` в мире; `setup.py --smoke` гасит это через `LLM_SANDBOX_NO_SETUP`.
  Подробности — [README.md](README.md) §«Пайплайн запуска».
- **Журнал прогона (позже 2026-12-04).** `scripts/runlog.py` пишет `world_state/logs/run.html` из
  тех же записей, что и `log.jsonl`: общий system prompt один раз (`run_start`), личные вводные
  перед каждым ходом (`prompt`: секции + user), затем reasoning, генерация, тулзы с результатами,
  gov-строки и итог. Цветовая семантика, авто-обновление, токен редактируется (`Logger._redacted`).

Живые прогоны (2026-12-04): `setup.py --smoke` — зелёный, изоляция 401; миры на 3–5 агентов
прошли 2–5 раундов: SOCIAL (чаты, приватность, @mention), GOV (голоса 180/60/60, proposal
lifecycle, кворум-отказ, spawn/archive, resume), все 21 тулза вызваны хотя бы раз.
**Найдено живым тестом и исправлено:** агенты выдумывали имена (`Agent_A`, `OtherAgent1`) →
добавлены `list_agents`/`read_state`/`get_budget` и строка в промпте.

Известные ограничения: бюджеты в консоли `round_start` показывают среднее (сами `turn_start`
верные); `spawn` не создаёт агента до LIFE; `propose_to_admin` кладёт запрос в inbox, ответа
админа пока нет (ADMIN); лимиты в символах, не токенах.

## Ссылки

* [architecture.md](architecture.md) — зачем проект, целевая модель мира, целевой API, отвергнутые решения.
* [setup.md](setup.md) — установщик, фазы, флаги, схема `setup.json`, типовые проблемы, тесты установки.
* [roadmap.md](roadmap.md) — порядок работ, открытые решения, ближайшие задачи.
* [README.md](README.md) — карта документации и правила достоверности.
