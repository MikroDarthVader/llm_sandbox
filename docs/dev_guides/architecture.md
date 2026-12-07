# Архитектура llm_sandbox

Документ для следующего контекста: как устроен код, какие паттерны приняты, где что лежит
и как добавить новый этап (LIFE, USER, PROMPT) без переписывания существующего.

Связанные документы: [`code_style.md`](code_style.md), [`testing.md`](testing.md).
Остальное — в `docs/`: [`architecture.md`](../architecture.md) (замысел и целевая модель),
[`state.md`](../state.md) (что работает сейчас), [`setup.md`](../setup.md) (установка),
[`roadmap.md`](../roadmap.md) (порядок этапов).

---

## 1. Слои и направление зависимостей

```
entry points:  setup.py        deploy.py      run.py
                    │               │             │
                    └───────┬───────┴─────────────┘
                            ▼
                    scripts/worlds.py (layout: worlds/, world_state/, manifest)
                            │
                    runner.py (persistence, Logger, round loop, pause)
                            │
                       round.py (apply → work → close)
                            │
            agents.py ── llm.py (SSE, api-key) ── context.py (prompt sections)
                            │
                    tools.py (registry) ──── run_bash (inside container)
                            │
            subsystems: memory · social · gov · status
                            │
                    stateio.py (host I/O)        core.py (pure domain)
```

Зависимости идут **только вниз**, циклов нет:

- `core.py` — только время и состояние (без I/O).
- `stateio.py` — единственное место, где библиотечный код трогает диск.
- Подсистемы не знают про `runner.py`/`round.py` друг о друге (кроме `status`, который
  читает `gov`/`social` как read-only).
- `agents.py` не собирает промпт сам — это делает `context.py`.
- `tools.py` — реестр и `run_bash`; логика тулзов в модулях подсистем.
- `worlds.py` — layout мира, общий для `setup.py`, `deploy.py`, `run.py`.

### Модули

| Модуль | Ответственность | Запрещено |
|---|---|---|
| `scripts/core.py` | `TurnClock`, `TurnResult`, `AgentState`, `WorldState` | любой I/O |
| `scripts/stateio.py` | пути состояния, tolerant JSON, atomic write, `error()`, `as_int()`, `preview()` | знание о конкретных подсистемах |
| `scripts/worlds.py` | `WORLDS_DIR`/`STATE_DIR`/`WORLD_FILES`, manifest, копирование, имена, `looks_like_world` | запуск процессов |
| `scripts/memory.py` | пул заметок агента (`world_state/agents/<name>.json`) | контейнер, сеть |
| `scripts/social.py` | чаты (`world_state/chats.db`, SQLite) | контейнер, сеть |
| `scripts/gov.py` | бюджетные голоса и proposals (`world_state/gov.json`) + фазы apply/close | прямые LLM-вызовы |
| `scripts/status.py` | read-only: `list_agents`, `read_state`, `get_budget` | запись состояния |
| `scripts/tools.py` | реестр подсистем, `TOOLS_SCHEMA`, `execute_tool`, `run_bash` | бизнес-логика подсистем |
| `scripts/context.py` | system prompt из секций (`CONTEXT_MODULES`), user message хода | I/O подсистем |
| `scripts/agents.py` | протокол `Agent`, `LLMAgent` (tool loop, retry) | сборка промпта, файлы |
| `scripts/round.py` | фазы apply/work/close, бюджеты, порядок ходов | персистентность мира |
| `scripts/runner.py` | `world_state/world.json`, `Logger`, цикл, resume, pause/broadcast | логика раунда/тулзов |
| `scripts/runlog.py` | HTML-журнал прогона из тех же записей: промпты, события, цвет | логика раунда/тулзов |
| `scripts/llm.py` | SSE-клиент llama-server, `server_ok`, `--api-key` | знания о тулзах |
| `deploy.py`, `run.py` | тонкие CLI над `worlds.py`; `run.py` запускает текущий каталог | бизнес-логика |
| `setup.py` | установщик (stdlib, до venv): 9 фаз + опциональный `--smoke`; провижнит свой каталог | логика симуляции |

---

## 2. Протокол подсистемы (главный паттерн расширения)

Каждая host-подсистема — модуль `scripts/<name>.py` с одинаковым набором:

```python
TOOL_NAMES: tuple[str, ...]          # имена, которые она обслуживает
TOOLS_SCHEMA: list[dict]             # OpenAI-схемы этих тулзов
def apply(state_dir, agent, op, args, *, round_n=0, known_agents=None,
          agent_states=None, cfg=None, clock=None) -> dict
def render_section(state_dir, agent, round_n=0, cfg=None) -> str
# опционально, если подсистеме нужны фазы раунда:
def apply_phase(world, state_dir, cfg) -> list[str]
def close_phase(world, state_dir, cfg) -> list[str]
```

Правила:

- `apply` возвращает payload или `{"error": "<причина>"}` (`stateio.error`);
  `_meta` с таймингом добавляет `tools.execute_tool`, не сама подсистема.
- `state_dir` передаётся явно (`world_state`): подсистема не читает глобальных путей,
  поэтому тестируется в любом временном каталоге.
- `render_section` возвращает блок system message или `""`; порядок — в
  `context.CONTEXT_MODULES`.
- `apply_phase`/`close_phase` возвращают строки для журнала (`Logger.gov`), которые
  `round.py` печатает и пишет в `world_state/logs/log.jsonl`.
- Состояние подсистемы — её файлы под `state_dir` (форматы в §4).

Текущие подсистемы: `memory`, `social`, `gov`, `status`. Базовый `run_bash` живёт в
`tools.py` и в реестр подсистем не входит.

---

## 3. Реестры вместо длинных `if`-цепочек

- **Тулзы.** `tools.SUBSYSTEMS = (memory, social, gov, status)` — из него собираются
  `TOOLS_SCHEMA`/`TOOL_NAMES`, `execute_tool` ищет модуль по `TOOL_NAMES`. Новая
  подсистема = один элемент кортежа.
- **Промпт.** `context.CONTEXT_MODULES = (gov, memory, social)` — порядок секций.
- **Фазы раунда.** `round.run_round` вызывает `gov.apply_phase` до ходов и
  `gov.close_phase` после; сигнатура `(world, state_dir, cfg) -> list[str]` позволяет
  добавлять LIFE/USER-хуки, не меняя раунд.

Один источник правды для схем, имён и порядка; тесты проверяют реестр целиком
(`tests/test_runtime.py`), а не каждый `if`.

---

## 4. Данные и владение

| Путь | Владелец | Формат | В git? |
|---|---|---|---|
| `cfg.json` | проект | JSON | да |
| `setup.json` | машина (`setup.py`) | JSON, tolerant read, токен маскируется в `server_cmd` | нет |
| `manifest.json` | проект | JSON whitelist | да |
| `worlds/<name>/` | `deploy.py` | копия среды + `world_state/` | нет |
| `world_state/world.json` | `runner.py` | `{round, agents[]}` | нет |
| `world_state/logs/log.jsonl` | `runner.Logger` | события по строке JSON | нет |
| `world_state/agents/<name>.json` | `memory.py` | `{memory[], next_id}` | нет |
| `world_state/chats.db` | `social.py` | SQLite | нет |
| `world_state/gov.json` | `gov.py` | голоса, proposals, deliveries, events | нет |
| `world_state/admin/inbox.jsonl` | `gov.py` (request-to-user; legacy `admin`) | строки JSON | нет |
| `world_state/admin/broadcast.json` | `runner.py` (legacy broadcast) | `{for_round, text}` | нет |
| `world_state/fs/` | агенты (bind-mount `/root`) | произвольные файлы | нет |
| `world_state/run.lock` | `run.py` | PID писателя | нет |

Правила:

- **Один владелец на файл.** Читать можно (`status.read_state` читает `gov`/`social`),
  писать — только владельцу.
- **Запись только атомарная** — `stateio.write_json_atomic` (tmp + replace).
- **Чтение только tolerant** — `stateio.read_json` (битый/отсутствующий/BOM → default);
  состояние мира не должно ронять код.
- **Машинное ≠ проектное.** Пути/порт/токен — в `setup.json`; проектные параметры — в
  `cfg.json` (включая `gov.proposal_window_rounds` и `budget.mrot_s`).
- **Один каталог состояния.** `run.py` создаёт `world_state/` (в мире или в корне
  репозитория, если корень сам работает миром) и передаёт `STATE_DIR` дальше.
- **Мир самодостаточен:** `deploy.py` копирует ровно `manifest.json`; `world_state/`
  в манифест не входит. `run.py` запускает **текущий каталог** (без аргументов);
  машинные факты берёт из корневого `setup.json`, fallback — копия в мире.

---

## 5. Поток одного раунда

`runner.main`:

1. `world.round += 1`; читает `world_state/admin/broadcast.json` для раунда и кладёт текст
   в `agent.broadcast`.
2. `round.run_round(world, agents, cfg, log, state_dir=world_state)`:
   - **apply** — `gov.apply_phase`: применяются прошедшие proposals (spawn → очередь,
     archive → статус, request-to-user → inbox), доставляются результаты прошлого раунда;
   - **budgets** — `gov.allocate` по голосам раунда `round-1`; без голосов — равный split;
   - **work** — детерминированный shuffle `Random(seed + round)`, у каждого агента свой
     `TurnClock(budget)` и `LLMAgent.take_turn`;
   - **close** — `gov.close_phase`: proposals с истёкшим окном решаются по кворуму.
3. `save_world` после каждого раунда; Ctrl+C завершает текущий раунд; `pause` даёт ввести
   broadcast.

Промпт хода:

```
system = prompts/base_system.md
       + context sections (gov events/open proposals, memory snapshot, unread chats)
user   = "Your name: … Round N. Your budget: Xs." (+ broadcast) + task
```

`LLMClient.chat` (Bearer-токен, SSE) → при `tool_calls` вызывается `tools.execute_tool`
→ подсистема или `run_bash` (`docker exec … timeout -k 2`); результат JSON (с `_meta`)
добавляется в сообщения; цикл до ответа без тулзов / исчерпания `TurnClock`.

---

## 6. Инварианты

- **Время — единственная валюта.** Бюджет — wall-clock секунды; `TurnClock` на
  `time.monotonic`; блокирующие вызовы получают `clock.clamp(...)`.
- **Промпт не подсказывает стратегию.** Только интерфейс: факты о мире, синтаксис API,
  механика бюджета. MROT агентам не упоминается.
- **Промпт — английский и фактический.** Всё, что видит агент, — по-английски; только факты и
  реальные ограничения API; никакого знания дизайн-процесса и офисного персонажа; задача —
  отдельный фиксированный блок, родительский промпт её не заменяет.
- **Агенты равны.** Никаких ролей в коде; различия только в истории/памяти.
- **Ошибка — данные, не исключение.** `{"error": …}` для ожидаемых отказов; исключение
  агента изолируется раундом (`ended_by="error"`).
- **Приватность и лимиты.** Агент видит только свои чаты; текущие лимиты в символах
  (сообщение ≤ 8000, память — доля живого контекста в символах-оценке, чтение > 12000 — fail-fast) — legacy; нормативно только
  контекст в токенах и лимит заметок (`world_rules.md` §2.5).
- **Бюджет безопасен при вырожденном конфиге:** при `D ≤ 0` — равный split.
- **Ключ LLM — снаружи контейнера, 401 — guardrail.** Сервер на `127.0.0.1` с `--api-key`;
  из контейнера без токена ожидается 401. Это защита бюджетной механики, а не крепость:
  открытый сервер и сборка без `--api-key` диагностируются предупреждением, а не
  «изоляцией любой ценой». Внешние ресурсы — допустимая эмерджентность; неопределённый доступ
  к хосту не добавляется без решения ([`../working_notes.md`](../working_notes.md) §4).
- **Детерминизм:** порядок агентов/голосование воспроизводимы при том же `seed`.
- **Английский в коде,** русский — в `docs/`. См. `code_style.md`.
- **Секреты не логируются:** токен маскируется (`--api-key ***`).
- **Документация — часть изменения:** документы описывают текущий коммит; устаревшее удаляется,
  история остаётся в git; схема «исходное состояние + диффы» не используется; замечания
  пользователя — в [`../working_notes.md`](../working_notes.md).

---

## 7. Рецепты для следующих этапов

### LIFE (имена, спавн, grace)
1. `scripts/life.py` по протоколу §2: имена из пула, passed spawn/archive из `gov.json` →
   `AgentState` в `world_state/world.json`, `grace_rounds_left`, архив terminating; проверка
   `TOTAL/(N+1) >= MROT` при применении spawn.
2. Подключить: `tools.SUBSYSTEMS += (life,)` (если нужны тулзы), при необходимости
   `context.CONTEXT_MODULES`; фазовый хук (`apply_phase`/`close_phase`) в `round.py`.
3. `manifest.json` += `scripts/life.py`; `prompts/base_system.md` — только интерфейс;
   `docs/state.md` и `docs/roadmap.md` — статус.

### USER (ответы пользователя)
1. `scripts/user.py`: `world_state/admin/inbox.jsonl` (legacy-путь), доставка ответа proposer'у и
   голосовавшим; пауза после раунда.
2. Тулзы `list_user_requests`/`answer_user_request` — по протоколу.

### Новая тулза в существующей подсистеме
1. `TOOL_NAMES` += имя; `TOOLS_SCHEMA` += схема; ветка в `apply`;
2. unit-тест в `tests/test_<area>.py` + реестр в `test_runtime` (при изменении набора).

### Новая секция system message
1. `render_section(...) -> str` в подсистеме;
2. модуль в `context.CONTEXT_MODULES` (порядок = приоритет);
3. интеграционный тест в `test_runtime`.

### Изменение layout мира
Только `scripts/worlds.py` + `manifest.json`; `deploy.py`, `run.py`, smoke в `setup.py`
берут правила оттуда. Правки в копии мира не переносятся — меняй мастер и делай
`python deploy.py <name>`.

### setup.py
Установщик **заморожен**: правки — только с отдельным решением и обновлением
`docs/setup.md`. Разрешённые расширения 2026-12-04: флаг `--smoke` (реальный раунд +
проверка изоляции) и пайплайн — `setup.py` едет в мир и провижнит свой каталог
(`manifest.json`, `LLM_SANDBOX_NO_SETUP=1` для smoke). Новый функционал добавлять в
`worlds.py`/рантайм, а не в фазы.

---

## 8. Принятые архитектурные решения

- **`setup.py` — один файл stdlib** (запускается до venv) и **заморожен** после этапа A;
  исключения 2026-12-04 — `--smoke` и пайплайн (установщик провижнит свой каталог и едет в мир).
  Общие правила миров вынесены в `scripts/worlds.py`.
- **Один каталог `world_state/`** на мир: логи, агенты, чаты, gov, legacy `admin/`, fs, lock.
  `run.py` запускает текущий каталог; корень репозитория — тоже валидный мир.
- **SQLite для чатов, JSON для мелкого состояния.** Чаты — потенциальная база с поиском;
  бюджет/proposals малы и удобны одним JSON.
- **Хост хранит всё, что переживает раунды;** контейнер — только `world_state/fs` и
  установленные агентами пакеты.
- **Агент не знает внутренних id** (`a1`), только имена; `list_agents` — способ узнать
  соседей (добавлен после живого теста, где агенты их выдумывали).
- **Ключ LLM — снаружи контейнера:** `--api-key` + проба 401; это guardrail бюджета, не
  обещание абсолютной изоляции.
- **Документация с одним владельцем темы** (`docs/README.md` §«Кто за что отвечает»);
  новые правила кода/тестов — в `docs/dev_guides/`.
- **Тесты — контракт, а не зеркало кода:** независимые наборы пишутся по `docs/state.md`
  и интерфейсам (см. `testing.md`).
