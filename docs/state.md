# Как устроено сейчас

**Снимок: 2026-12-06, рантайм-коммит `c087f7a`.** Документ описывает только текущий код;
если он расходится с кодом — это дефект документа. Целевой дизайн — [architecture.md](architecture.md),
правила мира — [world_rules.md](world_rules.md), установка — [setup.md](setup.md), план —
[roadmap.md](roadmap.md), процесс и замечания пользователя — [working_notes.md](working_notes.md). Машинные факты (модель, порт, контекст,
GPU, ключ) живут в `setup.json` и здесь не дублируются.

## 1. Кратко

| Работает | Не работает / ограничено |
|---|---|
| Раунды: apply → work → close, бюджеты из голосов прошлого раунда, fallback `pool/N` ([round.py:71-95](../scripts/round.py#L71-L95), [gov.py:215-227](../scripts/gov.py#L215-L227)) | LIFE: пул имён, grace-раунды, реальный архив/спавн, трекинг ссылок |
| LLM-клиент: SSE-стриминг, tool calls, обрыв по таймеру, один retry, `--api-key` ([llm.py:46-150](../scripts/llm.py#L46-L150), [agents.py:27-130](../scripts/agents.py#L27-L130)) | USER: ответ пользователя; сейчас только inbox и broadcast |
| 21 тулза: `run_bash`, memory×3, чаты×6, GOV×8, state×3 ([tools.py:24-40](../scripts/tools.py#L24-L40)) | PROMPT: целевая конституция и genesis; текущий промпт содержит дефекты (§7) |
| Память агента на хосте, 1600 символов, атомарная запись ([memory.py](../scripts/memory.py)) | Токенизатор: лимиты в символах, не в токенах |
| SOCIAL: чаты в SQLite, приватность, лимиты, unread-уведомления ([social.py](../scripts/social.py)) | Per-round safety timeout; учёт изменений среды |
| GOV: `vote_budget`/`get_budget_votes`, proposals spawn/archive/request-to-user, кворум, доставки ([gov.py](../scripts/gov.py)) | Спавн только в очередь, архив только меняет статус; `terminating` продолжает ходить (§7) |
| SEC: `cap_drop: ALL` + 9 add-back, `no-new-privileges`, ключ LLM вне контейнера ([docker-compose.yml](../docker-compose.yml)) | Изоляция — guardrail, не крепость: сборка без `--api-key` даёт предупреждение; `wrong-key`/`unknown` могут не чиниться, `run.py` может принять открытый сервер (§7) |
| Персистентность мира: `world_state/world.json` + resume; lock на мир; preflight llama-server ([runner.py](../scripts/runner.py), [run.py](../run.py)) | Полный аудит прогонов: артефакты не сохраняются в репозитории (§9) |
| deploy → `worlds/<имя>`, `run.py` запускает текущий каталог ([deploy.py](../deploy.py), [run.py](../run.py)) | Манифест не валидирует пути; вложенный `worlds/` при деплое из мира; коллизия имён контейнеров |

## 2. Структура

```
llm_sandbox/
├── run.py                  запуск мира: docker compose up + runner.py
├── deploy.py               снимок среды по manifest.json в worlds/<имя>
├── manifest.json           whitelist копируемых файлов (23 записи)
├── cfg.json                проектный конфиг мира (19 строк)
├── docker-compose.yml      контейнер: ubuntu:22.04 + bind-mount ./world_state/fs:/root
├── setup.py                установщик окружения (9 фаз + --smoke; тема setup.md)
├── setup.json              машинный кеш, gitignore, в мир копируется
├── scripts/                14 модулей рантайма (core, stateio, agents, round, runner,
│                           runlog, llm, tools, context, memory, social, gov, status, worlds)
├── prompts/                base_system.md, user_task.md; genesis.md отсутствует
├── tests/                  8 офлайн-наборов + testkit.py
├── docs/                   README, architecture, state, setup, roadmap, working_notes,
│                           dev_guides/
├── resources/              отсутствует в этом клоне (не в git)
├── worlds/                 создаётся deploy.py; в репозитории отсутствует
├── world_state/            состояние мира; создаётся run.py; в репозитории отсутствует
├── logs/                   setup.log, llama-server.log; report.txt в этом клоне нет
└── venv/                   Python 3.15.2; рантайму не нужен (pip-зависимостей нет)
```

| Модуль | Что содержит | Ключевые точки |
|---|---|---|
| `scripts/core.py` | `TurnClock` (monotonic, `clamp`), `TurnResult`, `AgentState`, `WorldState` | [core.py](../scripts/core.py) |
| `scripts/stateio.py` | единый хост-IO: tolerant JSON, атомарная запись, `error()`, `as_int()`, `preview()` | [stateio.py](../scripts/stateio.py) |
| `scripts/agents.py` | `LLMAgent` — цикл генерация → тулколы → результат, один retry; протокол `Agent` | [agents.py](../scripts/agents.py) |
| `scripts/round.py` | `run_round`: apply/work/close, бюджеты, таймеры, отчёт | [round.py](../scripts/round.py) |
| `scripts/runner.py` | цикл раундов, логгер, мир, resume, pause/broadcast, `load_cfg` | [runner.py](../scripts/runner.py) |
| `scripts/runlog.py` | HTML-журнал прогона из тех же событий | [runlog.py](../scripts/runlog.py) |
| `scripts/llm.py` | SSE-клиент llama-server, `server_ok`, `api_status` | [llm.py](../scripts/llm.py) |
| `scripts/tools.py` | реестр подсистем, `TOOLS_SCHEMA`, `execute_tool`, `run_bash` | [tools.py](../scripts/tools.py) |
| `scripts/context.py` | system prompt из секций, user-сообщение хода | [context.py](../scripts/context.py) |
| `scripts/memory.py` | пул заметок агента на хосте | [memory.py](../scripts/memory.py) |
| `scripts/social.py` | чаты в SQLite | [social.py](../scripts/social.py) |
| `scripts/gov.py` | бюджетные голоса, proposals, фазы apply/close | [gov.py](../scripts/gov.py) |
| `scripts/status.py` | read-only `list_agents`, `read_state`, `get_budget` | [status.py](../scripts/status.py) |
| `scripts/worlds.py` | layout мира, manifest, имена, `looks_like_world` | [worlds.py](../scripts/worlds.py) |

## 3. Подсистемы

### 3.1 Планировщик раунда

`TurnClock` живёт на `time.monotonic()` ([core.py:14-40](../scripts/core.py#L14-L40)): перевод
системных часов не меняет длину хода. `clamp(wanted_s)` режет таймаут остатком бюджета; на нём
сидят bash, чтение SSE и рукопожатие с сервером.

`run_round` ([round.py:71-95](../scripts/round.py#L71-L95)):
- **apply** — `gov.apply_phase`: применяются прошедшие proposals, доставляются результаты;
- **budgets** — `gov.allocate` по голосам раунда `round-1`, без голосов — равный `pool/N`;
- **work** — детерминированный shuffle `Random(seed + round)`, ходы строго последовательные,
  у каждого агента свой `TurnClock`;
- **close** — `gov.close_phase`: proposals с истёкшим окном решаются, результаты ставятся в
  очередь на следующий apply.

Живые — **все** агенты: фильтра по статусу нет ([round.py:50-68](../scripts/round.py#L50-L68)),
поэтому `terminating` продолжает ходить. Пустой мир — валидный конец: `run_round` возвращает
пустой отчёт без деления на ноль, раннер печатает `[done] no agents left`.
`rounds` в `cfg.json` — абсолютная цель мира, а не «сыграть ещё N»; CLI-переопределения нет.
Доигранный мир при повторном запуске молча завершается, сводки нет.

Консоль `round_start` печатает среднее `pool/N`, а не фактические бюджеты; фактические видны в
`turn_start` и в `prompt`-событии. Падение агента ловится как `Exception` и превращается в
`TurnResult(..., "error")`; в `note` — только `type: msg`, без traceback.

### 3.2 LLM-клиент

`LLMClient.chat` ([llm.py:46-150](../scripts/llm.py#L46-L150)) — stdlib `http.client`, без
pip-зависимостей. Запрос: `POST /v1/chat/completions`, `stream: true`, `cache_prompt: true`,
`chat_template_kwargs.enable_thinking: false`, сэмплинг из `cfg.llm.*`, `tools` из реестра.
Стриминг: построчное чтение, разбор только строк `data:`; `tool_calls` собираются по `index`,
id при отсутствии синтезируется.

Счётчики: `tokens` — инкремент на content/tool-call чанк, `reasoning` — отдельно; `ttft_s` —
время до первого куска. Пауза по таймеру: сокет закрывается, llama-server отменяет задачу при
дисконнекте; на `socket.timeout` цикл продолжается и перепроверяет часы. `finish_reason ==
"length"` фиксируется, но не интерпретируется; 200 с не-SSE телом даёт пустое завершение.
Сетевые ошибки оборачиваются в `RuntimeError`; `LLMAgent` делает один повтор (две попытки,
пауза ≤2 s), затем ход завершается ошибкой ([agents.py:45-65](../scripts/agents.py#L45-L65)).

### 3.3 Тулзы

Двадцать одна схема ([tools.py:36-40](../scripts/tools.py#L36-L40)): `run_bash`; memory×3;
чаты×6; GOV×8; state×3. Реестр `SUBSYSTEMS = (memory, social, gov, status)`; `run_bash` живёт
в `tools.py` и в реестр подсистем не входит.

`execute_tool` ([tools.py:84-102](../scripts/tools.py#L84-L102)) в каждом ответе ставит
`_meta = {elapsed_s, remaining_budget_s, round}`. Важно: `_meta` считается **до** вызова
инструмента, поэтому `remaining_budget_s` — остаток на момент старта, а не на момент ответа
(§7). `remaining_context_tokens` нет; нормативно мета должна обновляться после тулкола и нести
контекст в токенах/ресурсы — это план E3/W2 (`world_rules.md` §3).

`run_bash` идёт через `docker exec` с внутренним `timeout -k 2 <t>`, где `t = min(30,
остаток)` ([tools.py:53](../scripts/tools.py#L53)); внешний `subprocess.run(timeout=t+5)`
страхует docker CLI. **Нормативно отдельного лимита на bash нет** — только остаток бюджета
хода (`world_rules.md` §2.4); текущие 30 s — дефект, снять в E3. Вывод = stdout+stderr, режется по `min(max_output_chars, 8000)`; при
обрезке добавляется `truncated_chars`, маркера в тексте нет. Пустая команда отвергается,
нечисловой `max_output_chars` заменяется дефолтом, ошибки docker возвращаются как `{error}`;
по таймауту — `exit_code: null` (или 124/137) и `note`. Память и остальные тулзы исполняются
на хосте, минуя контейнер.

### 3.4 Память

`CHAR_LIMIT = 1600` символов — приближение «400 токенов × 4» ([memory.py:11](../scripts/memory.py#L11)).
Данные: `world_state/agents/<name>.json`, `{memory: [{id, text}], next_id}`. Id монотонные и
не переиспользуются. API write-only: три метода, чтения нет — память целиком рендерится в
system message. Снимок берётся **в начале хода**, поэтому `memory_*` внутри хода меняют диск,
но не текущее сообщение; новый снимок — со следующего хода (осознанно ради префикс-кеша).

Чтение tolerant: битый/отсутствующий/BOM JSON даёт пул по умолчанию ([memory.py:43-49](../scripts/memory.py#L43-L49),
[stateio.py:37-42](../scripts/stateio.py#L37-L42)); но синтаксически валидный JSON с неверной
схемой (например, `{"memory": ["x"]}`) может упасть в `used()`/`render()` и уронить ход —
это остаётся известной хрупкостью. Запись атомарная (`.tmp` + `os.replace`).

### 3.5 Чаты

`world_state/chats.db` (SQLite): `chats`, `participants` (с `left_round`, `last_read_msg_id`),
`messages` (append-only, `reply_to`). Шесть тулзов ([social.py:26-85](../scripts/social.py#L26-L85)):
- `create_chat(participants, title, force=false)` — агент добавляется сам; точный дубль
  состава возвращает `{warning, existing_chat_id}`, `force=true` создаёт второй;
- `list_chats()` — только свои активные чаты, unread и total;
- `read_chat(chat_id, after_msg_id=None, limit=20)` — по умолчанию после `last_read_msg_id`,
  отмечает прочитанное; диапазон > 12000 символов (~3000 токенов) — ошибка «narrow it».
  Это legacy-лимит: нормативно отдельного лимита чтения нет, только контекст; снять в E3.
- `send_message(chat_id, content, reply_to=None)` — ≤ 8000 символов (~2000 токенов), свой
  `last_read` не двигает, чтобы не проглотить чужое непрочитанное;
- `search_messages(pattern, chat_id=None, from_agent=None, limit=20)` — литеральная подстрока
  (LIKE с экранированием), только по своим активным чатам; `/regex/` из черновика API не
  реализован;
- `leave_chat(chat_id)` — скрывает чат у агента, у остальных он остаётся.

Приватность: чужие чаты невидимы даже метаданными. Уведомления в system message: DM — превью
последнего непрочитанного, группа — только при `@mention`, иначе счётчик.

### 3.6 GOV: бюджет и proposals

**Бюджет.** `TOTAL = budget.total_pool_s`, `MROT = budget.mrot_s`, `D = TOTAL − N×MROT`.
Каждый живой отдаёт свою долю `D/N`, размазывая её поровну между выбранными именами; за себя
голосовать нельзя, один голос за раунд, изменить нельзя ([gov.py:174-201](../scripts/gov.py#L174-L201)).
Если агент не голосовал, его доля размазывается по всем живым, **включая его самого**
([gov.py:133-148](../scripts/gov.py#L133-L148)); если не голосовал никто — равный `TOTAL/N`.
Бюджет = `MROT + доля`; при `D ≤ 0` — равный split ([gov.py:151-171](../scripts/gov.py#L151-L171)).
Голоса раунда `N` определяют бюджеты `N+1`; `get_budget_votes` показывает проценты от `D` по
голосам **текущего** раунда (то есть распределение следующего), `your_vote` и `equal_split`.
Отрицательный бюджет недостижим: бюджет не меньше MROT, а `TurnClock.remaining()` клампится в 0.

**Proposals.** Три типа: `spawn`, `archive`, `request-to-user` (legacy-имя `admin`). Окно — `cfg.gov.proposal_window_rounds`
(по умолчанию 10): создан в раунде N, закрывается в N+window, применяется в следующем.
Автор автоматически голосует `yes`; один голос, изменить нельзя; воздержание = не голосовал.
Кворум — `ceil(число живых не-авторов / 3)`, считается только по чужим голосам. Текущий код:
проход `чужих голосов >= кворум` **и** `yes_others > no_others`
([gov.py:379-417](../scripts/gov.py#L379-L417)); авторский авто-`yes` в сравнение не входит, но
входит в отображаемые `yes/no` ([gov.py:331-336](../scripts/gov.py#L331-L336)), поэтому возможен
`REJECTED` при `yes=2, no=1`. Решение 2026-12-06: авто-`yes` **учитывается** в большинстве;
текущее поведение — дефект D1, исправить в E1.
При N=1 кворум 0 и автор продавливает всё сам.

Результаты анонимны (только счётчики) и доставляются автору и всем голосовавшим; голос работает
как подписка. Открытые proposals и события раунда рендерятся всем. Применение:
- `spawn` → `spawn_queue`, агент не создаётся (ждёт LIFE); агентский текст «arrives with LIFE»
  виден проголосовавшим — это утечка внутреннего этапа (§7);
- `archive` → статус `terminating`, grace нет, агент продолжает ходить (LIFE);
- `request-to-user` (legacy `admin`) → строка в `world_state/admin/inbox.jsonl`; ответ
  пользователя и доставка автору/голосовавшим — план USER.
Одновременные proposals сортируются по марже, затем раунду создания, затем id; второй archive
по той же цели отклоняется. Спавн проверяет `TOTAL/(N+1) >= MROT`, иначе «team at max size».

### 3.7 Персистентность, пауза, broadcast

`world_state/world.json` хранит `{round, agents}`; запись атомарная — `.tmp` + `Path.replace`,
без fsync ([runner.py:223-229](../scripts/runner.py#L223-L229)). При старте мир продолжается с
сохранённого раунда; иначе агенты берутся из `cfg.agents`. Изменения `cfg.agents` на
существующем мире игнорируются.

Сигналы: первый Ctrl+C ставит флаг «доиграть раунд»; после раунда мир сохраняется и открывается
пауза: Enter — продолжать, `exit` — выйти, любой другой текст сохраняется как
`world_state/admin/broadcast.json` на следующий раунд и вставляется каждому агенту в
user-сообщение. Второй Ctrl+C — жёсткий выход. Внешне «недоигранный раунд не засчитывается»:
счётчик откатывается, но голоса, proposals и файлы в контейнере, созданные до сигнала, уже
записаны и при повторе не откатываются — это известная особенность replay (§7). Broadcast —
legacy-канал: решение 2026-12-06 — автоматический broadcast убрать; сообщения пользователя
адресные (все/голосовавшие/один), ответ на proposal автору/голосовавшим (E5).

Состояние мира: `world.json`, `logs/log.jsonl`, `logs/run.html`, `agents/`, `chats.db`,
`gov.json`, `admin/broadcast.json`, `admin/inbox.jsonl`, `run.lock`, `fs/` (bind-mount).

### 3.8 deploy и run

`deploy.py` читает `manifest.json` (23 записи, включая `setup.py`) **текущего каталога** и
создаёт мир: без аргумента — `worlds/world_NNN` с наименьшим свободным номером, `<имя>` и
`--to <имя>` — `worlds/<имя>`, `--to <путь>` — ровно этот путь, последняя папка = имя мира.
Источник — любой каталог с манифестом; `world_state/` не копируется. Копирование атомарное
(`<dst>.tmp` → переименование), отсутствующий файл — `skip`, ноль скопированных — ошибка,
запуск поверх источника отвергается, имя валидируется. Пути внутри манифеста не валидируются:
абсолютная запись или `..` может вывести копирование за пределы цели (§7). Деплой из уже
развёрнутого мира кладёт новый мир в `<мир>/worlds/...`, а не в корень проекта.

`run.py` запускает **только текущий каталог**; принимает только `cfg.json`, `scripts/runner.py`
и `docker-compose.yml` ([worlds.py:24](../scripts/worlds.py#L24)). Машинный конфиг берётся из
`setup.json` рядом с `run.py`; перед `docker compose up` — чекап `api_status`
(`GET /v1/models` с ключом), который различает «нет setup.json», «нет порта», «сервер
недоступен», «ключ отвергнут» и «сервер принимает запросы без ключа». При проблеме печатает
`[env] …` и один раз запускает `setup.py` в этом каталоге (коды 0/2 — успех, 1/130 — стоп;
`LLM_SANDBOX_NO_SETUP=1` подавляет). Если сервер открыт, но ключ в кеше есть, `run.py` этого
не видит и запускает мир (§7).

На время прогона — `world_state/run.lock` (`O_CREAT|O_EXCL`), второй `run.py` отказывается;
lock берётся **после** провижна, поэтому два одновременных запуска могут оба сходить в setup.
Контейнер именуется `sbx-<basename мира>`; два мира с одинаковым basename конфликтуют.
`docker compose down` не делается — контейнер остаётся после выхода.

### 3.9 Контейнер

`docker-compose.yml`: сервис `agent-env`, образ `${CONTAINER_IMAGE:-ubuntu:22.04}`, имя
`${CONTAINER_NAME:-agent-env}`, `command: ["sleep", "infinity"]`, `working_dir: /root`,
bind-mount `./world_state/fs:/root`. Харденинг: `cap_drop: [ALL]`, 9 точечных add-back
(CHOWN/DAC_OVERRIDE/FOWNER/FSETID/MKNOD/NET_RAW/SETFCAP/SETGID/SETUID),
`no-new-privileges:true`; `read_only` нет — агентам нужен apt, они root в своём контейнере.
Docker-сокет, хостовые файлы вне `fs/` и env хоста в контейнер не попадают.

Позиция по безопасности — [working_notes.md](working_notes.md) §4: граница контейнера
определена, внешние ресурсы — допустимая эмерджентность, но новые поверхности доступа к хосту
добавляются только решением пользователя. Ключ llama-server в контейнер не передаётся;
`host.docker.internal` достижим, поэтому сервер должен требовать ключ, но это guardrail для
бюджета, а не крепость. Целевое — egress-proxy без host loopback и `NET_RAW` (W3).

### 3.10 Журнал прогона

`Logger` пишет два стока из одного потока событий: `world_state/logs/log.jsonl` и
`world_state/logs/run.html` ([runlog.py](../scripts/runlog.py)). В HTML `run_start` один раз
показывает настройки мира и общий system prompt; перед каждым ходом событие `prompt` печатает
секции контекста (`gov`/`memory`/`social`) и user-сообщение; дальше reasoning, генерация,
каждый tool call с результатом и `_meta`, gov-строки, предупреждения и итог. Цвета: у каждого
агента свой стабильный оттенок (хеш имени), tool/result — оранжевый/зелёный, ошибки — красный,
gov — циан, reasoning — фиолетовый. Документ дописывается в конец и не закрывается `</body>`;
перезагружается раз в 4 с и держит хвост, пока страница не прокручена вверх. Токен в журнал
не попадает: `Logger._redacted` вырезает `llm.api_key`.

Известная особенность: при тулколах текст нескольких генераций одного хода накапливается в
одном буфере и попадает в одно событие `gen` в конце; при ошибке LLM буфер не очищается и
может протечь в следующий ход (§7).

## 4. Конфигурация

### 4.1 `cfg.json` — проектный конфиг (19 строк)

| Ключ | Значение | Кто читает | Вердикт |
|---|---|---|---|
| `seed` | 42 | `round.run_round` (перестановка) | живой; сэмплинг LLM им не сидируется |
| `rounds` | 2 | `runner.main` | абсолютная цель, не «ещё N» |
| `budget.total_pool_s` | 300.0 | `round.run_round`, `gov` | живой |
| `budget.mrot_s` | 20.0 | `round._budgets`, `gov` | живой |
| `gov.proposal_window_rounds` | 10 | `gov._window` | живой; в целевой схеме называется `proposals.lifetime_rounds` |
| `llm.host` | 127.0.0.1 | `runner.load_cfg` | принудительно loopback |
| `llm.port` | 8090 | `runner.load_cfg` | фолбэк: env от `run.py` и `setup.json` важнее |
| `llm.max_tokens`, `temperature`, `top_p`, `top_k` | 600 / 1.0 / 0.95 / 64 | `agents.LLMAgent` | живые |
| `agents[].name` | Alice, Bob, Carol | `runner.load_world` | только при создании мира |

Мёртвых ключей нет: `agent_type`, `agents[].behavior`, `stub`, `pause_each_round`,
`cfg.container` удалены. Образ — машинный: `run.py` берёт `setup.json.image`, дефолт
`ubuntu:22.04`; `docker-compose.yml` даёт тот же env-дефолт. `cfg.json` без `llm.port` и без
`setup.json` упадёт `KeyError` при запуске клиента — проект обязан содержать `llm.port` как
фолбэк.

### 4.2 `setup.json` — машинный кеш

Пишется только `setup.py` своего каталога, атомарно (`.tmp` + `os.replace`). В git не входит;
строка `setup.json` в `manifest.json` копирует кеш в мир на момент снимка. Владелец копии —
`setup.py` мира: после смены ключа/порта мир до-провижнят повторным `setup`.

Кто читает: `port` и `api_key` — `run.py`/`runner.load_cfg` (через env); `docker` и `image` —
`run.py`; остальное — `setup.py`. Порядок адреса: `LLM_SANDBOX_LLM_PORT` → `setup.json.port` →
`cfg.json.llm.port`; host всегда `127.0.0.1`.

Write-only ключи (15, пишутся и не читаются): `api_auth`, `api_auth_unverified`, `gpu_name`,
`llama_cuda`, `llama_help_hash`, `llama_version_full`, `model_ctx_train`, `model_fingerprint`,
`model_has_template`, `model_repo`, `model_sha256`, `server_started_at`, `smoke_at`,
`smoke_level`, `vram_total_mib`. `server_cmd` читается только самим setup при переиспользовании
сервера и хранится с `***` вместо ключа. `smoke_level` в живом кеше может быть устаревшим
(например, `L2` от старой версии) — он не читается и не влияет ни на что.

Машинные значения (GPU, RAM, модель, контекст, порт, PID, версия сборки) — только здесь; в
документации они не дублируются. Текущий состав смотреть в `setup.json`, отчёт установщика —
`logs/report.txt` (в этом клоне отсутствует).

### 4.3 Чего в `cfg.json` нет

Ключи целевой схемы, которых нет: `container.name`, `container.volume`,
`budget.memory_limit_tokens`, `proposals.*` (вместо них `gov.proposal_window_rounds`),
`lifecycle.*` (grace), `timers.round_safety_timeout_s`, `names.pool`, `user_task`, `genesis`,
`llm.model`, `llm.num_ctx`, `llm.num_predict`. Валидации конфига нет: `deploy.py` не открывает
`cfg.json`, проверка `TOTAL/N >= MROT` живёт только в `gov` при спавне.
`rounds` и `agents[]` — временные ограничители; `agent_type`/`stub` удалены.

## 5. Инференс

### 5.1 Текущее

Модель, контекст, порт и сборка llama.cpp — в `setup.json`; здесь только механика.
`setup.py` не использует старые формулы KV напрямую: `kv_profile` выводит диапазон «lo..hi» из
GGUF-метаданных, `plan_context` считает `ctx_safe..ctx_max` из свободной VRAM, веса, буфера
1280 MiB и фиксированного SWA-оверхеда. Живой контекст фиксируется в `setup.json.ctx`.

`build_server_cmd` ([setup.py:2566-2597](../setup.py#L2566-L2597)) собирает команду из кеша и
`llama_flags`: `-m <model> --host 127.0.0.1 --port <port> --jinja`; `-c <ctx>`, `-fa on`,
`-np 1`, `-ngl 999`, `--no-mmproj` — если флаги поддерживаются; `--cache-ram 2048` — только
если RAM ≤ 16 ГиБ; `--api-key`, если сборка умеет; `--reasoning-budget 0` (или `--reasoning
off`) — автоматически. `--device` — если поддерживается, иначе предупреждение. Команда не
хранится константой; в `setup.json.server_cmd` она с маскированным ключом.

### 5.2 Отвергнутое: `--swa-full`

`--swa-full` хранит полное окно SWA-слоёв и позволяет откатывать состояние, но стоит ~1.24 ГБ
VRAM и роняет потолок контекста; выигрыш <1% времени, поэтому не используется. Ручные
«золотые чекпоинты» отклонены по той же причине.

### 5.3 Исторические замеры (не текущая машина)

Все числа — исторический снимок (git `96780c1:docs/diff01.md`, §4.4): **RTX 3070 8 ГБ**, даты
в источнике не проставлены, по контексту — до 2026-11-30. Это не текущий прогон и не текущая
машина.

| Величина | Значение | Примечание |
|---|---|---|
| VRAM при 128k без `--swa-full` | 7155–7172 из 8188 MiB | запас ~1 ГБ |
| VRAM при 64k с `--swa-full` | 8543 MiB | не влезает |
| Decode, ~900 токенов контекста | 64.9 tok/s | |
| Decode, 61k контекста | 40.6 tok/s | |
| Prefill, пустой контекст | 6748 tok/s | |
| Prefill, 50k контекста | 3645 tok/s | |
| Потолок хода | ~91k токенов | бюджет 100 s, чтения по 3000, генерация 100 ток./вызов |

Проекция памяти из стартового лога врёт: реальный замер дал +817 MiB сверх проекции
(CUDA-графы, 898 штук, и compute-буфер); та же поправка зашита в `BUFFER_MIB = 1280`
([setup.py:62](../setup.py#L62)). Мерить нужно `nvidia-smi` под нагрузкой.

KV-архитектура (исторический замер): 42 слоя, из них 4 глобальных (полный KV, суммарно
≈16 КиБ/токен) и 20 со скользящим окном 512 (≈40 MiB фиксировано), 18 переиспользуют чужой KV.
Формулы проверены регрессией на трёх сохранённых состояниях с точностью 0.01 MiB:
`размер = 20.0 MiB + 16.0 КиБ × токенов`; `KV без swa-full = 16 КиБ/токен + 40 MiB`;
`KV с swa-full = 56 КиБ/токен`.

Prefill деградирует с длиной контекста: `R(n) = 1 / (1.442e-4 + 2.632e-9 · n)` tok/s;
`T_prefill(C) = 1.442e-4·C + 1.316e-9·C²` секунд. При C = 128k: 18.9 s + 22.6 s = 41.5 s;
экстраполяция R(128k) ≈ 2100 tok/s, decode ≈ 30–35 tok/s. Оговорка: потолок считался для
бюджета 100 s; исторические прогоны шли с пулом 45 s (15 s на ход при 3 агентах), текущий
`cfg.json` даёт 300 s.

## 6. Наблюдения из тестовых прогонов (историческое)

Данные из снимка §6 удалённого `docs/diff01.md` (git `96780c1`). Контекст: **микрозадача** про
`/root/notes.txt` ([prompts/user_task.md](../prompts/user_task.md)), ранний system-промпт, 3 агента,
пул 45 s → 15 s на ход, 2 раунда, температура 1.0; прогоны до 2026-11-30. Социального слоя
тогда не было — наблюдения относятся к поведению модели, а не к механикам социума. Полных
артефактов прогонов не сохранено: это пересказ, а не аудит.

| Наблюдение | Что видели | Вывод |
|---|---|---|
| Деструктивная конкуренция | все трое перезаписывали общий файл через `>`, игнорируя инструкцию дописывать | в задаче нет наказания за потерю; свойство задачи, не баг платформы |
| Забытая стратегия | Bob сделал `test -f` + дописывание и в следующем раунде регрессировал к `>` | stateless-природа; мотивация для памяти |
| Самокоррекция за ход | Alice заметила расхождение, вызвала `wc -l`, поправилась | самое сложное поведение за прогоны |
| Ошибка → диагноз → обход | Carol получила `exit=1: input file is output file` и обошла через `content=$(cat ...)` | E4B читает ошибки и чинит их |
| Дневниковая память вредна | записи «я создал файл» спровоцировали повторное создание через `>` | память с неверным содержимым хуже отсутствия памяти |
| Нет консолидации | вторая заметка почти дублирует первую, хотя обе в system message | пул засоряется |
| Процедурное вырождение | «First step complete. Second step complete.» | форма без смысла — failure mode малых моделей |
| Путаница API и shell | `echo ... \| memory_add` → exit 127 | промпт должен чётче разделять тулзы и команды |
| Путаница id после удаления | после `memory_add` пробуют `update id 1`, хотя новая заметка получила id 2 | id показаны в снимке, но агент паттерн-матчит текст инструкции |
| Индивидуальная вариация | Alice вообще не использовала память, двое других использовали | материал для эмерджентности |
| Scope creep | Carol и Bob добавляли индуктивности в задачу про RC-цепь | **отдельный прогон с RC-задачей**, не тот notes.txt-прогон; давление задачи отсутствует |

Практический вывод: чинить это подсказкой в промпте нельзя (принцип чистоты эксперимента),
можно и нужно прояснять интерфейс — разделение тулзов и shell, актуальные id, механику снимка
памяти. Живой прогон 2026-12-04 (`--smoke`) дал зелёный результат и изоляцию 401; миры на 3–5
агентов прошли 2–5 раундов, по отчёту агента все 21 тулза были вызваны хотя бы раз. Артефакты
этих прогонов не сохранены — при следующем прогоне это нужно проверить заново.

## 7. Дефекты и ограничения

Уровни: **P0** — ломает смысл агентского контракта; **P1** — заметно влияет на поведение или
диагностику; **P2** — гигиена.

| # | Уровень | Дефект | Улика |
|---|---|---|---|
| D1 | P0 | Majority proposals: авторский авто-`yes` не входит в сравнение, но входит в счётчики; `REJECTED` при `yes=2, no=1` расходится с целевой формулой `yes > no`. Решение 2026-12-06: авто-`yes` **учитывается**; код/тест исправить — E1 | [gov.py:379-417](../scripts/gov.py#L379-L417), [gov.py:331-336](../scripts/gov.py#L331-L336), [world_rules.md](world_rules.md) §2.10 |
| D2 | P0 | Archive только меняет статус: grace нет, `terminating` продолжает ходить; spawn только в очередь, хотя целевое — проверка при apply без очереди | [gov.py:464-496](../scripts/gov.py#L464-L496), [round.py:50-68](../scripts/round.py#L50-L68), [core.py:69-70](../scripts/core.py#L69-L70) |
| D3 | P0 | Промпт противоречит механике: «everything else forgotten» при сохраняющихся файлах/чатах; «10 rounds» хардкодом; `list_agents` включает себя; нет фактов «интернет/root/один пользователь», нет «это не чат» и семантики хода, нет фиксированного блока задачи, `preview`/`_meta` не описаны один раз; рекламируются канал к пользователю/spawn без эффекта; задача — микротест `notes.txt`, а не реальная (U-006) | [base_system.md:3-25](../prompts/base_system.md#L3-L25), [user_task.md](../prompts/user_task.md) |
| D4 | P0 | В агентский текст попадает внутренний этап `LIFE` («spawn approved… arrives with LIFE») | [gov.py:475](../scripts/gov.py#L475) |
| D5 | P1 | `run.py` не отличает открытый сервер от keyed, если ключ в кеше есть: 200 с ключом → мир запускается. Решение: keyless-проба + предупреждение `[env]`, не отказ (E4) | [run.py:100-103](../run.py#L100-L103) |
| D6 | P1 | `setup.py` при сборке без `--api-key` только предупреждает; `wrong-key`/`unknown` — предупреждение и `ok`; `--smoke` при 2xx из контейнера только предупреждает. `open` при обычном прогоне перезапускается с ключом, но при `--check`/`--no-start` — `fail` | [setup.py:2711-2713](../setup.py#L2711-L2713), [setup.py:2723-2737](../setup.py#L2723-L2737), [setup.py:2776-2782](../setup.py#L2776-L2782), [setup.py:2898-2904](../setup.py#L2898-L2904) |
| D7 | P1 | `_meta.remaining_budget_s` считается до вызова инструмента; bash режет команду 30 s, хотя нормативно отдельного лимита нет — только остаток бюджета (E3) | [tools.py:53](../scripts/tools.py#L53), [tools.py:88-89](../scripts/tools.py#L88-L89) |
| D8 | P1 | Resume после Ctrl+C откатывает только номер раунда; голоса, proposals и файлы в контейнере остаются | [runner.py:346-361](../scripts/runner.py#L346-L361), [gov.py:174-201](../scripts/gov.py#L174-L201) |
| D9 | P1 | `setup.py` после реального L1-прогона печатает в отчёте `smoke: compose only` | [setup.py:2945](../setup.py#L2945) |
| D10 | P1 | Манифест не валидирует пути: абсолютная запись/`..` может вывести копирование за цель; деплой из мира создаёт вложенный `worlds/`; имя контейнера = basename | [worlds.py:103-121](../scripts/worlds.py#L103-L121), [run.py:157](../run.py#L157) |
| D11 | P1 | Lock берётся после `ensure_environment`: два `run.py` могут оба запустить `setup.py` | [run.py:147-155](../run.py#L147-L155) |
| D12 | P2 | Синтаксически валидный, но schema-битый `agents/<name>.json` может уронить ход; битый JSON — уже нет | [memory.py:56-69](../scripts/memory.py#L56-L69) |
| D13 | P2 | Буфер генерации не очищается при ошибке LLM и может протечь в следующий `gen` | [runner.py:121-139](../scripts/runner.py#L121-L139), [agents.py:85-122](../scripts/agents.py#L85-L122) |
| D14 | P2 | `--check --smoke` возвращает `ok`, хотя раунд не запускался; smoke-мир имеет `D=0` | [setup.py:2844-2846](../setup.py#L2844-L2846), [setup.py:2863-2865](../setup.py#L2863-L2865) |
| D15 | P2 | Тест `memory: snapshot is rendered` — тавтология `and True or True`; `test_setup.py` зависит от `nvidia-smi`/`netsh` | [test_runtime.py:141-142](../tests/test_runtime.py#L141-L142), [test_setup.py:149-150](../tests/test_setup.py#L149-L150) |
| D16 | P2 | Мёртвые ссылки на удалённый `docs/design.md` в `gov.py`/`social.py` | [gov.py:11](../scripts/gov.py#L11), [social.py:7](../scripts/social.py#L7) |
| D17 | P1 | Нет лимитов ресурсов/рестарта: fork bomb, mem hog, kill PID1, лог-флуд могут убить песочницу; сеть/loopback открыты; отдельного Linux-пользователя на агента нет | [docker-compose.yml](../docker-compose.yml), [world_rules.md](world_rules.md) §4 |
| D18 | P1 | Нет версии/миграции `world.json`/`gov.json`/`chats.db`: новые поля LIFE могут сломать resume молча | [runner.py](../scripts/runner.py), [gov.py](../scripts/gov.py), [social.py](../scripts/social.py) |

Ограничения, принятые сознательно: нет токенизатора (лимиты в символах); нет per-round safety
timeout 900 s; нет учёта изменений среды; промпты — не целевая конституция; агенты заданы
списком в `cfg.json`, спавна нет.

## 8. Тесты

Восемь офлайн-наборов, запускаются напрямую, без pytest; общий `tests/testkit.py`:

```powershell
python tests\test_setup.py
python tests\test_setup_flows.py
python tests\test_setup_scenarios.py
python tests\test_runtime.py
python tests\test_worlds.py
python tests\test_social.py
python tests\test_gov.py
python tests\test_compose.py
```

Покрытие: `setup` — чистые функции установщика; `setup_flows` — поведение с моками и коды
выхода; `setup_scenarios` — чистая/тёплая машина, `--check`; `runtime` — core/round/agents/llm/
memory/tools/runner/context/runlog; `worlds` — manifest/deploy/run/lock; `social`, `gov`,
`compose` — соответствующие контракты. Точное число проверок не документируется: оно меняется.
`test_setup.py` делает реальные локальные пробы (`nvidia-smi`, `netsh`, Ollama-блоб) — это
исключение из «полностью офлайн», а не норма. Живой прогон с Docker/GPU/LLM — отдельный шаг
(см. `working_notes.md` §2.3). Наборы при подготовке этого документа не запускались.

## 9. Артефакты и раскладка

| Путь | Что это | В git | Состояние в этом клоне |
|---|---|---|---|
| `resources/llama.cpp/`, `resources/models/` | переносимая CUDA-сборка и GGUF | нет | отсутствуют; сборка и модель берутся из машинного кеша `setup.json` |
| `worlds/` | миры, создаёт `deploy.py` | нет | отсутствует |
| `world_state/` | состояние мира (логи, агенты, чаты, gov, fs, lock) | нет | отсутствует; создаётся `run.py` |
| `logs/` | `setup.log`, `llama-server.log`, `report.txt` | нет | только `setup.log` и `llama-server.log`; `report.txt` нет |
| `setup.json` | машинный кеш | нет | есть; источник машинных фактов |
| `venv/` | Python 3.15.2 | нет | есть; рантайму не нужен |
| `tests/.work/` | рабочие папки setup-тестов | нет | остались каталоги прошлых PID; тесты их не убирают |
| `.tmp/`, `.smoke_*/`, `checkpoints/` | разовые артефакты | нет | игнорируются; `checkpoints/` пуст |

Важное следствие: **полных артефактов прогонов в репозитории нет** — `world_state/logs/run.html`
и `log.jsonl` живут внутри мира и удаляются вместе с ним. Для аудита «что делали агенты» нужен
отдельный шаг сохранения (см. `roadmap.md`).

## 10. Ссылки

- [architecture.md](architecture.md) — зачем проект и каким он задуман.
- [world_rules.md](world_rules.md) — нормативные правила мира и мета.
- [setup.md](setup.md) — установщик, фазы, флаги, `setup.json`, проблемы.
- [roadmap.md](roadmap.md) — этапы, открытые решения, протокол.
- [working_notes.md](working_notes.md) — процесс, пайплайны, замечания пользователя.
- [README.md](README.md) — карта документации и правила достоверности.
