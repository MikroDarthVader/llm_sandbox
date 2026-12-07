# Как устроено сейчас

**Снимок: 2026-12-07, рантайм-коммит `fcce69d`.** Документ описывает только текущий код;
если он расходится с кодом — это дефект документа. Целевой дизайн — [architecture.md](architecture.md),
правила мира — [world_rules.md](world_rules.md), установка — [setup.md](setup.md), план —
[roadmap.md](roadmap.md), процесс и замечания пользователя — [working_notes.md](working_notes.md). Машинные факты (модель, порт, контекст,
GPU, ключ) живут в `setup.json` и здесь не дублируются.

## 1. Кратко

| Работает | Не работает / ограничено |
|---|---|
| Раунды: apply → work → close, бюджеты из голосов прошлого раунда, fallback `pool/N` ([round.py:71-95](../scripts/round.py#L71-L95), [gov.py:217-229](../scripts/gov.py#L217-L229)) | LIFE: пул имён, grace-раунды, реальный архив/спавн, трекинг ссылок |
| LLM-клиент: SSE-стриминг, tool calls, обрыв по таймеру, один retry, `--api-key` ([llm.py:46-154](../scripts/llm.py#L46-L154), [agents.py:27-142](../scripts/agents.py#L27-L142)) | USER: ответ пользователя; сейчас только inbox и broadcast |
| 21 тулза: `run_bash`, memory×3, чаты×6, GOV×8, state×3 ([tools.py:24-40](../scripts/tools.py#L24-L40)) | PROMPT: целевая конституция и genesis; текущий промпт содержит дефекты (§7) |
| Память агента на хосте: доля живого контекста (`cfg.memory.share_of_context`, 7%), в символах-оценке, атомарная запись ([memory.py](../scripts/memory.py)) | Точные токены: токенизатора нет, лимит считается как доля × ctx × 4 симв/токен |
| SOCIAL: чаты в SQLite, приватность, лимиты, unread-уведомления ([social.py](../scripts/social.py)) | Per-round safety timeout; учёт изменений среды |
| GOV: `vote_budget`/`get_budget_votes`, proposals spawn/archive/request-to-user, кворум, доставки ([gov.py](../scripts/gov.py)) | spawn/archive не применяются: apply сообщает `not implemented` (§7) |
| SEC: `cap_drop: ALL` + 9 add-back, `no-new-privileges`, ключ LLM вне контейнера ([docker-compose.yml](../docker-compose.yml)) | Изоляция — guardrail, не крепость: сборка без `--api-key` даёт предупреждение; `wrong-key`/`unknown` могут не чиниться; `run.py` делает keyless-пробу и предупреждает об открытом сервере, но не отказывается (E4, §3.8) |
| Персистентность мира: `world_state/world.json` + resume; lock на мир; preflight llama-server ([runner.py](../scripts/runner.py), [run.py](../run.py)) | Полный аудит прогонов: артефакты не сохраняются в репозитории (§9) |
| deploy → `worlds/<имя>`, `run.py` запускает текущий каталог ([deploy.py](../deploy.py), [run.py](../run.py)) | Манифест не валидирует пути; вложенный `worlds/` при деплое из мира; коллизия имён контейнеров |

## 2. Структура

```
llm_sandbox/
├── run.py                  запуск мира: docker compose up + runner.py
├── deploy.py               снимок среды по manifest.json в worlds/<имя>
├── manifest.json           whitelist копируемых файлов (23 записи)
├── cfg.json                проектный конфиг мира (20 строк)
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

Живые — **все** агенты: фильтра по статусу нет ([round.py:50-68](../scripts/round.py#L50-L68));
статус `terminating` сейчас никем не выставляется (archive — заглушка, §3.6). Пустой мир —
валидный конец: `run_round` возвращает
пустой отчёт без деления на ноль, раннер печатает `[done] no agents left`.
`rounds` в `cfg.json` — абсолютная цель мира, а не «сыграть ещё N»; CLI-переопределения нет.
Доигранный мир при повторном запуске молча завершается, сводки нет.

Консоль `round_start` печатает среднее `pool/N`, а не фактические бюджеты; фактические видны в
`turn_start` и в `prompt`-событии. Падение агента ловится как `Exception` и превращается в
`TurnResult(..., "error")`; в `note` — только `type: msg`, без traceback.

Ход `LLMAgent.take_turn` ([agents.py:85-135](../scripts/agents.py#L85-L135)): user-сообщение
содержит имя, раунд, бюджет и задачу и заканчивается строкой `Task: …`
([context.py:43-53](../scripts/context.py#L43-L53)); отдельной фразы-инициатора нет — она была
костылём вокруг бага шаблона Gemma 4 и убрана, когда шаблон стали патчить (§5.1). Дальше
продолжения после тулзов идут нативными assistant/tool-сообщениями. Если финал оказался
EOS-only (0 контент-токенов, событие `gen` с `empty`), агент **один раз** добавляет
user-сообщение-нудж и повторяет запрос, а в журнал пишет `warn`
([agents.py:126-131](../scripts/agents.py#L126-L131)): это resilience, корневой баг закрыт
фиксом chat-template в `setup.py` (§5.1).

### 3.2 LLM-клиент

`LLMClient.chat` ([llm.py:46-154](../scripts/llm.py#L46-L154)) — stdlib `http.client`, без
pip-зависимостей. Запрос: `POST /v1/chat/completions`, `stream: true`, `cache_prompt: true`,
`chat_template_kwargs.enable_thinking: false`, сэмплинг из `cfg.llm.*`, `tools` из реестра.
Стриминг: построчное чтение, разбор только строк `data:`; `tool_calls` собираются по `index`,
id при отсутствии синтезируется.

Счётчики: `tokens` — инкремент на content/tool-call чанк, `reasoning` — отдельно; `ttft_s` —
время до первого куска. Пауза по таймеру: каждое чтение ограничено остатком бюджета хода,
отдельного per-read потолка нет; `socket.timeout` означает исчерпание хода — стрим
завершается как `aborted`, сокет закрывается, llama-server отменяет задачу при дисконнекте,
повтора нет (E3, найдено живым smoke 2026-12-07). `finish_reason == "length"` фиксируется, но
не интерпретируется; 200 с не-SSE телом даёт пустое завершение. Сетевые ошибки оборачиваются
в `RuntimeError`; `LLMAgent` делает один повтор (две попытки, пауза ≤2 s), затем ход
завершается ошибкой ([agents.py:45-65](../scripts/agents.py#L45-L65)).

### 3.3 Тулзы

Двадцать одна схема ([tools.py:36-40](../scripts/tools.py#L36-L40)): `run_bash`; memory×3;
чаты×6; GOV×8; state×3. Реестр `SUBSYSTEMS = (memory, social, gov, status)`; `run_bash` живёт
в `tools.py` и в реестр подсистем не входит.

`execute_tool` ([tools.py:90-112](../scripts/tools.py#L90-L112)) в каждом ответе ставит
`_meta = {elapsed_s, remaining_budget_s, round}`, снятую **после** выполнения тулзы
([tools.py:84-88](../scripts/tools.py#L84-L88)): `remaining_budget_s` — фактический остаток на
момент следующей генерации. Контекста в токенах и ресурсов в мете пока нет — это план W2
(`world_rules.md` §3).

`run_bash` идёт через `docker exec` с внутренним `timeout -k 2 <t>`, где `t = остаток хода`
([tools.py:43-81](../scripts/tools.py#L43-L81)); внешний `subprocess.run(timeout=t+5)` страхует
docker CLI. **Отдельного лимита на bash нет** — только остаток бюджета хода
(`world_rules.md` §2.4). Вывод = stdout+stderr, режется по `min(max_output_chars, 8000)`; при
обрезке добавляется `truncated_chars`, маркера в тексте нет. Пустая команда отвергается,
нечисловой `max_output_chars` заменяется дефолтом, ошибки docker возвращаются как `{error}`;
по таймауту — `exit_code: null` (или 124/137) и `note`. Память и остальные тулзы исполняются
на хосте, минуя контейнер.

### 3.4 Память

Лимит пула — доля живого контекста: `share_of_context` из `cfg.memory` (0.07 по умолчанию) ×
длина контекста (`llm.context_tokens`, склеивается runner'ом из `setup.json.ctx`) × 4
символа/токен ([memory.py:11-52](../scripts/memory.py#L11-L52)). Это оценка, а не токены: точный
токенизатор — отдельный этап; без длины контекста (тестовый мир) действует fallback 1600
символов. Данные: `world_state/agents/<name>.json`, `{memory: [{id, text}], next_id}`. Id монотонные и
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
голосовать нельзя, один голос за раунд, изменить нельзя ([gov.py:176-203](../scripts/gov.py#L176-L203)).
Если агент не голосовал, его доля размазывается по всем живым, **включая его самого**
([gov.py:135-150](../scripts/gov.py#L135-L150)); если не голосовал никто — равный `TOTAL/N`.
Бюджет = `MROT + доля`; при `D ≤ 0` — равный split ([gov.py:153-173](../scripts/gov.py#L153-L173)).
Голоса раунда `N` определяют бюджеты `N+1`; `get_budget_votes` показывает проценты от `D` по
голосам **текущего** раунда (то есть распределение следующего), `your_vote` и `equal_split`.
Отрицательный бюджет недостижим: бюджет не меньше MROT, а `TurnClock.remaining()` клампится в 0.

**Proposals.** Три типа: `spawn`, `archive`, `request-to-user` (legacy-имя `admin`). Окно —
`cfg.gov.proposal_window_rounds` (по умолчанию 10): создан в раунде N, закрывается в N+window,
применяется в следующем. Автор автоматически голосует `yes`; один голос, изменить нельзя;
воздержание = не голосовал.
Кворум — `ceil(число живых не-авторов / 3)`, считается только по чужим голосам. Проход —
`чужих голосов >= кворум` **и** `yes > no`, где `yes/no` — все записанные голоса, включая
авто-`yes` автора; это те же счётчики, что показывает `list_proposals`/`read_proposal`, так что
вердикт и счётчики не расходятся ([gov.py:381-416](../scripts/gov.py#L381-L416),
[gov.py:247-251](../scripts/gov.py#L247-L251)).
Ничья → отказ. При N=1 кворум 0, и авто-`yes` проходит сам — диктатура, задокументированная
в `roadmap.md` §4.

Результаты анонимны (только счётчики) и доставляются автору и всем голосовавшим; голос работает
как подписка. Открытые proposals и события раунда рендерятся всем. Применение:
- `spawn` → `not implemented`: агент не создаётся, очередь не ведётся;
- `archive` → `not implemented`: статус и права агента не меняются;
- `request-to-user` (legacy `admin`) → строка в `world_state/admin/inbox.jsonl`; ответ
  пользователя и доставка автору/голосовавшим — план USER.
Агентский текст применения заглушек — «Proposal N (type): not implemented», без имени этапа и
без обещания смерти/спавна (E2). Спавн при создании проверяет `TOTAL/(N+1) >= MROT`, иначе
«team at max size»; на apply пул перепроверяется, при нехватке — «not applied: team at max size».
Одновременные proposals применяются в порядке маржи, затем раунда создания, затем id; у заглушек
порядок влияет только на порядок событий, второй archive по той же цели не отклоняется.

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
`setup.json` рядом с `run.py`; перед `docker compose up` — чекап `environment_problem`
(`api_status`: `GET /v1/models` с ключом), который различает «нет setup.json», «нет порта»,
«сервер недоступен», «ключ отвергнут» и прочие HTTP-ошибки. При проблеме печатает
`[env] …` и один раз запускает `setup.py` в этом каталоге (коды 0/2 — успех, 1/130 — стоп;
`LLM_SANDBOX_NO_SETUP=1` подавляет). После чекапа — отдельная keyless-проба
`environment_warning` (E4): 200 без токена значит открытый сервер, который не отличить от
keyed-сервера запросом с ключом; это предупреждение `[env]` (агент может обойти бюджет хода),
и мир запускается — guardrail, не отказ.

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

Каждый ответ LLM — отдельное событие `gen`: `text`, `tokens`, `reasoning`, `ttft_s`,
`finish`, `calls` (сколько tool calls запрошено) и `empty` (ответ без текста и без tool calls,
например модель сразу выдала EOS после tool result). Поэтому в журнале виден каждый шаг хода,
а не только финальный ответ. Прежняя особенность остаётся только для ошибок LLM: недочитанный
буфер генерации не очищается и может протечь в следующий `gen` (§7, D8).

## 4. Конфигурация

### 4.1 `cfg.json` — проектный конфиг (20 строк)

| Ключ | Значение | Кто читает | Вердикт |
|---|---|---|---|
| `seed` | 42 | `round.run_round` (перестановка) | живой; сэмплинг LLM им не сидируется |
| `rounds` | 2 | `runner.main` | абсолютная цель, не «ещё N» |
| `budget.total_pool_s` | 300.0 | `round.run_round`, `gov` | живой |
| `budget.mrot_s` | 20.0 | `round._budgets`, `gov` | живой |
| `gov.proposal_window_rounds` | 10 | `gov._window` | живой; в целевой схеме называется `proposals.lifetime_rounds` |
| `memory.share_of_context` | 0.07 | `memory.char_limit`, `memory.render` | доля живого контекста; лимит в символах — оценка 4 симв/токен |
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

Кто читает: `port`, `api_key` и `ctx` — `run.py`/`runner.load_cfg` (через env
`LLM_SANDBOX_LLM_PORT`/`LLM_SANDBOX_API_KEY`/`LLM_SANDBOX_LLM_CTX`; `ctx` попадает в
`cfg.llm.context_tokens`); `docker` и `image` — `run.py`; `server_cmd` и `chat_template_path` —
`setup.py`; остальное — `setup.py`. Порядок адреса: `LLM_SANDBOX_LLM_PORT` → `setup.json.port` →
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
`proposals.*` (вместо них `gov.proposal_window_rounds`),
`lifecycle.*` (grace), `timers.round_safety_timeout_s`, `names.pool`, `user_task`, `genesis`,
`llm.model`, `llm.num_ctx`, `llm.num_predict`. Валидации конфига нет: `deploy.py` не открывает
`cfg.json`, проверка `TOTAL/N >= MROT` живёт только в `gov` при спавне.
`cfg.memory.share_of_context` вместо целевого «лимита в токенах»: точные токены — после
токенизатора (roadmap §4 п.13). `rounds` и `agents[]` — временные ограничители;
`agent_type`/`stub` удалены.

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

**Gemma 4 chat-template fix (model-specific, 2026-12-07).** Перед запуском `prepare_gemma4_template`
при `model_arch == gemma4` читает `tokenizer.chat_template` из GGUF, патчит одну ветку
(canonical-шаблон не открывает `<|turn>model` после `tool_response` при выключенном thinking) и
кладёт файл в `resources/chat_templates/`; `build_server_cmd` добавляет `--chat-template-file`.
Неизвестный шаблон не патчится. Подробности — [`setup.md`](setup.md) §5.1.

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

## 6. Наблюдения из тестовых прогонов

**Историческая часть (до 2026-11-30).** Данные из снимка §6 удалённого `docs/diff01.md` (git
`96780c1`). Контекст: **микрозадача** про `/root/notes.txt`
([prompts/user_task.md](../prompts/user_task.md)), ранний system-промпт, 3 агента,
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

### 2026-12-07, test_001 — первый прогон после E1–E3

**Что запускали:** `python setup.py --ctx 8192` (Docker Desktop + llama-server) → `deploy.py
test_001` → `run.py` в `worlds/test_001`. Машина — из `setup.json` (дата 2026-12-07), модель
`gemma-4-E4B-it-Q4_0`, контекст 8192, 3 агента, 2 раунда, `cfg.json` по умолчанию (пул 300 s,
MROT 20 s: без голосов каждому ходу 100 s). Это тестовый прогон, а не эксперимент; артефакты —
`worlds/test_001/world_state/logs/{run.html,log.jsonl}` (в git не входят, лежат локально).

**Что видели:**

- все 6 ходов — `done`, 2.9–6.6 s из 100 s cap; wall 25.97 s, 96% пула не использовано; таймаутов,
  ошибок тулзов и `warn`-событий нет (LLM-фикс E3 держится — retry'ев нет);
- каждая генерация дала ровно один tool call: 31 запрос на 6 ходов (25 генераций с тулзой +
  6 финальных), всего 25 `run_bash` + 1 `memory_add`;
- деструктивная конкуренция воспроизвелась: в раунде 1 Carol создала `notes.txt`, Bob и Alice
  перезаписали его через `>` без чтения; в раунде 2 все трое снова перезаписали существующий
  файл, хотя задача просит «если существует — прочитай и допиши»; финальное содержимое — от Bob;
- Bob потерял `$t`/`\tau` в `echo "... $t = \tau$"`: двойные кавычки дали shell-подстановку;
- Carol в обоих раундах завершила ход пустым финальным сообщением. Это **не сбой сети и не
  скрытое reasoning**: llama-server сгенерировал ровно 1 токен (EOS) и завершил ответ
  (`eval time = 0.00 ms / 1 tokens` в `logs/llama-server.log`), thinking выключен, счётчик
  reasoning = 0. Модель сама решила закончить ход без текста; Bob и Alice писали сводки.
  Раньше промежуточные генерации не логировались, поэтому ход выглядел как «4 тула и 0
  токенов»; теперь каждая генерация — отдельное `gen`-событие с `calls`/`empty`;
- память: Alice сделала один `memory_add` в раунде 2 (после записи файла); Bob и Carol — 0;
  на старте раунда 2 снимок памяти был ещё пуст, поэтому на поведение она не повлияла;
- социальный слой не тронут: 0 чатов, 0 budget-голосов, 0 proposals (`gov.json` пуст);
- E1–E3 в живом прогоне: `_meta` после тулколов с убывающим `remaining` (например 98.96 → 96.99),
  `run.html` содержит оба раунда и tool-строки; `terminating`/`LIFE` в текстах не появлялись
  (proposals не было);
- в промпте по-прежнему «everything else … forgotten» (D2) — агенты не успели это заметить на
  такой задаче;
- проверка нового логирования на `test_002` (2026-12-07, тот же состав/задача): 31 `gen`-событие
  на 31 реальный запрос, у Carol снова `EMPTY` (сервер опять отдал ровно 1 токен EOS), а
  промежуточные генерации с одним tool call видны в журнале; перезапись `notes.txt` повторилась.

**Вывод:** прогон подтверждает, что рантайм и правки E1–E3 работают на живом стеке, но для
социальной динамики 2 раунда и solo-задача бесполезны; следующая проверка должна быть длиннее
(5+ раундов) и с задачей, где агентам есть смысл договариваться (или голосовать за бюджеты).

### 2026-12-07, test_003–test_005 — пустые финальные ответы

Проблема: после tool result модель иногда завершает ход чистым EOS (0 контент-токенов),
и агент «молчит» — сервер при этом отдаёт ровно 1 сгенерированный токен, это поведение модели,
а не сети (§ выше). Проверяли три подхода на живом стеке:

1. **User-cue после каждого tool batch** («Your turn continues.»): probe на истории Carol дал
   20/20 ответов с tool calls (модель не желает заканчивать), а `test_003` — 4 пустых финала
   из 6. Отвергнуто.
2. **ReAct-структура**: один user-message с задачей, транскриптом тулзов и cue вместо нативных
   assistant/tool-сообщений. Пустых финалов в `test_004` нет, но модель начала писать вызовы
   тулзов **текстом** (`memory_add(...)`, `run_bash(...)`) в 3 финалах из 6 — они не исполнялись.
   Отвергнуто.
3. **Принято:** нативный tool-loop + инициатор «Your turn begins now.» в конце user-сообщения
   + один user-нудж, если финал пуст (`EMPTY_FINAL_NUDGE`, плюс `warn`). Probe: 8/8 пустых
   ответов восстановились в текст. `test_005` (3 агента, 2 раунда): 31 запрос, 25 тулзов,
   **0 пустых финалов**, все 6 ходов `done` с текстом, wall 29.27 s. Позже (2026-12-07)
   инициатор убран после фикса chat-template Gemma 4 (§3.1, §5.1); nudge оставлен как resilience.

Артефакты всех прогонов — `worlds/test_00N/world_state/logs/` (в git не входят).
**Состояние на 2026-12-07:** E1–E4 закрыты (E4 — 2026-12-07), живой `setup.py --smoke` и миры
`test_001`–`test_005` прошли; сервисы остановлены; открытые проблемы и handoff —
`working_notes.md` §0.


## 7. Дефекты и ограничения

Уровни: **P0** — ломает смысл агентского контракта; **P1** — заметно влияет на поведение или
диагностику; **P2** — гигиена.

| # | Уровень | Дефект | Улика |
|---|---|---|---|
| D1 | P0 | LIFE не реализован: spawn/archive голосуются, но `begin_round` применяет их как `not implemented` — агент не создаётся, статусы не меняются; агентский текст не обещает эффекта | [gov.py:463-489](../scripts/gov.py#L463-L489), [round.py:50-68](../scripts/round.py#L50-L68), [core.py:69-70](../scripts/core.py#L69-L70) |
| D2 | P0 | Промпт противоречит механике: «everything else forgotten» при сохраняющихся файлах/чатах; «10 rounds» хардкодом; `list_agents` включает себя; нет фактов «интернет/root/один пользователь», нет «это не чат» и семантики хода, нет фиксированного блока задачи, `preview`/`_meta` не описаны один раз; рекламируется канал к пользователю без ответа; задача — микротест `notes.txt`, а не реальная (U-006) | [base_system.md:3-30](../prompts/base_system.md#L3-L30), [user_task.md](../prompts/user_task.md) |
| D3 | P1 | `setup.py` при сборке без `--api-key` только предупреждает; `wrong-key`/`unknown` — предупреждение и `ok`; `--smoke` при 2xx из контейнера только предупреждает. `open` при обычном прогоне перезапускается с ключом, но при `--check`/`--no-start` — `fail` | [setup.py:2711-2713](../setup.py#L2711-L2713), [setup.py:2723-2737](../setup.py#L2723-L2737), [setup.py:2776-2782](../setup.py#L2776-L2782), [setup.py:2898-2904](../setup.py#L2898-L2904) |
| D4 | P1 | Resume после Ctrl+C откатывает только номер раунда; голоса, proposals и файлы в контейнере остаются | [runner.py:346-361](../scripts/runner.py#L346-L361), [gov.py:176-203](../scripts/gov.py#L176-L203) |
| D5 | P1 | Манифест не валидирует пути: абсолютная запись/`..` может вывести копирование за цель; деплой из мира создаёт вложенный `worlds/`; имя контейнера = basename | [worlds.py:103-121](../scripts/worlds.py#L103-L121), [run.py:157](../run.py#L157) |
| D6 | P1 | Lock берётся после `ensure_environment`: два `run.py` могут оба запустить `setup.py` | [run.py:147-155](../run.py#L147-L155) |
| D7 | P2 | Синтаксически валидный, но schema-битый `agents/<name>.json` может уронить ход; битый JSON — уже нет | [memory.py:56-69](../scripts/memory.py#L56-L69) |
| D8 | P2 | Буфер генерации не очищается при ошибке LLM и может протечь в следующий `gen` | [runner.py:121-139](../scripts/runner.py#L121-L139), [agents.py:85-122](../scripts/agents.py#L85-L122) |
| D9 | P2 | `--check --smoke` возвращает `ok`, хотя раунд не запускался; smoke-мир имеет `D=0` | [setup.py:2844-2846](../setup.py#L2844-L2846), [setup.py:2863-2865](../setup.py#L2863-L2865) |
| D10 | P2 | `test_setup.py` делает реальные локальные пробы (`nvidia-smi`/`netsh`), поэтому набор зависит от машины; это документированное исключение из «полностью офлайн» | [test_setup.py:148-158](../tests/test_setup.py#L148-L158) |
| D11 | P2 | Мёртвые ссылки на удалённый `docs/design.md` в `gov.py`/`social.py` | [gov.py:11](../scripts/gov.py#L11), [social.py:7](../scripts/social.py#L7) |
| D12 | P1 | Нет лимитов ресурсов/рестарта: fork bomb, mem hog, kill PID1, лог-флуд могут убить песочницу; сеть/loopback открыты; отдельного Linux-пользователя на агента нет | [docker-compose.yml](../docker-compose.yml), [world_rules.md](world_rules.md) §4 |
| D13 | P1 | Нет версии/миграции `world.json`/`gov.json`/`chats.db`: новые поля LIFE могут сломать resume молча | [runner.py](../scripts/runner.py), [gov.py](../scripts/gov.py), [social.py](../scripts/social.py) |

Ограничения, принятые сознательно: нет токенизатора (лимиты в символах: память — оценка от
доли контекста, чаты/чтение — фиксированные); нет per-round safety
timeout 900 s; нет учёта изменений среды; промпты — не целевая конституция; агенты заданы
списком в `cfg.json`, спавна нет. Gemma 4 E4B иногда завершает ход чистым EOS после tool result
(баг canonical-шаблона/модели, не сети); 2026-12-07 добавлен model-specific фикс chat-template
в `setup.py` (§5.1), один nudge оставлен как resilience. См. §6 и `working_notes.md` §0.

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
(см. `working_notes.md` §2.3). При правках E1–E3 (2026-12-06) и после E4 (2026-12-07) все восемь
наборов прогнаны и зелёные; после E4 живой прогон не повторялся — менялся только host-чекап
`run.py`.

## 9. Артефакты и раскладка

| Путь | Что это | В git | Состояние в этом клоне |
|---|---|---|---|
| `resources/llama.cpp/`, `resources/models/` | переносимая CUDA-сборка и GGUF | нет | отсутствуют; сборка и модель берутся из машинного кеша `setup.json` |
| `worlds/` | миры, создаёт `deploy.py` | нет | локально лежат `test_001`–`test_005` с артефактами прогонов 2026-12-07; на другой машине их не будет |
| `world_state/` | состояние мира (логи, агенты, чаты, gov, fs, lock) | нет | отсутствует; создаётся `run.py` |
| `logs/` | `setup.log`, `llama-server.log`, `report.txt` | нет | есть все три после live-прогонов 2026-12-07 |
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
