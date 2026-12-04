# Архитектура llm_sandbox

Документ для следующего контекста: как устроен проект, какие паттерны приняты,
где что лежит и как добавить новый этап (LIFE, ADMIN, PROMPT) без переписывания
существующего.

Связанные гайды: [`code_style.md`](code_style.md), [`testing.md`](testing.md).
Дизайн самой симуляции — `docs/design.md` и `docs/diff01.md`; состояние
последнего захода — `docs/setup_WIP/session_2026-12-03.md`.

---

## 1. Слои и направление зависимостей

```
entry points:  setup.py        deploy.py      run.py
                    │               │             │
                    ▼               ▼             ▼
              scripts/worlds.py   runner.py (loop, persistence, Logger)
                                        │
                                   round.py (apply → work → close)
                                        │
                          agents.py ── llm.py
                                        │
                    tools.py (registry) ─┴─ run_bash (inside container)
                                        │
                    subsystems: memory · social · gov · status
                                        │
                    context.py (system-prompt assembly)
                                        │
                    stateio.py (host I/O)        core.py (pure domain)
```

Зависимости идут **только вниз**, циклов нет. Практические следствия:

- `core.py` не знает ни о файлах, ни о подсистемах — только время и состояние.
- `stateio.py` — единственное место, где библиотечный код трогает диск.
- Подсистемы не знают про `runner.py`, `round.py` и друг о друге (кроме
  `status`, который читает `gov`/`social` как read-only).
- `agents.py` не собирает промпт сам — это делает `context.py`.
- `tools.py` не содержит логики тулзов — только реестр и `run_bash`.

### Модули

| Модуль | Ответственность | Запрещено |
|---|---|---|
| `scripts/core.py` | `TurnClock`, `TurnResult`, `AgentState`, `WorldState` | любой I/O |
| `scripts/stateio.py` | пути состояния, tolerant JSON, atomic write, `error()`, `as_int()`, `preview()` | знание о конкретных подсистемах |
| `scripts/memory.py` | пул заметок агента (`state/agents/<name>.json`) | контейнер, сеть |
| `scripts/social.py` | чаты (`state/chats.db`, SQLite) | контейнер, сеть |
| `scripts/gov.py` | бюджетные голоса и proposals (`state/gov.json`) + фазы apply/close | прямые LLM-вызовы |
| `scripts/status.py` | read-only запросы: `list_agents`, `read_state`, `get_budget` | запись состояния |
| `scripts/tools.py` | реестр тулзов, схемы, `execute_tool`, `run_bash` | бизнес-логика подсистем |
| `scripts/context.py` | сборка system prompt из секций, порядок секций | I/O подсистем |
| `scripts/agents.py` | протокол `Agent`, `LLMAgent` (tool loop) | сборка промпта, работа с файлами |
| `scripts/round.py` | фазы apply/work/close, бюджеты, порядок ходов | персистентность мира |
| `scripts/runner.py` | загрузка/сохранение мира, `Logger`, цикл, resume, pause/broadcast | логика раунда/тулзов |
| `scripts/llm.py` | SSE-клиент llama-server (stdlib) | знания о тулзах |
| `scripts/worlds.py` | layout мира: manifest, копирование, поиск/имена/валидация | запуск процессов |
| `deploy.py`, `run.py` | тонкие CLI-обёртки | бизнес-логика |
| `setup.py` | сетап машины (stdlib, до venv): фазы python→…→report | логика симуляции |

---

## 2. Протокол подсистемы (главный паттерн расширения)

Каждая host-подсистема — обычный модуль `scripts/<name>.py`, экспортирующий
одинаковый набор:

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

- `apply` возвращает payload или `{"error": "<причина>"}`; исключения не
  бросаются на ожидаемых ошибках модели (см. `stateio.error`). `_meta` с
  таймингом добавляет `tools.execute_tool`, не сама подсистема.
- `state_dir` передаётся явно: подсистема не читает глобальных путей, поэтому
  её можно тестировать в любом временном каталоге.
- `render_section` возвращает блок для system message или `""` (молчит).
  Порядок секций задаёт `context.CONTEXT_MODULES`, а не подсистемы.
- `apply_phase`/`close_phase` возвращают строки для журнала (`Logger.gov`),
  которые `round.py` печатает и пишет в `state/log.jsonl`.
- Состояние подсистемы — её личные файлы под `state_dir`; форматы описаны в §4.

Текущие подсистемы: `memory`, `social`, `gov`, `status`. Когда появятся `life`
и `admin`, они подключаются тем же протоколом.

---

## 3. Реестры вместо длинных `if`-цепочек

Расширение не требует правки диспетчеров:

- **Тулзы.** `tools.SUBSYSTEMS = (memory, social, gov, status)` — из этого
  кортежа собираются `TOOLS_SCHEMA` и `TOOL_NAMES`, а `execute_tool` ищет
  модуль по `TOOL_NAMES`. Добавить подсистему = добавить один элемент кортежа.
- **Промпт.** `context.CONTEXT_MODULES = (gov, memory, social)` — порядок
  секций system message задаётся здесь, один раз.
- **Фазы раунда.** `round.run_round` вызывает `gov.apply_phase` до ходов и
  `gov.close_phase` после. Новые фазовые модули добавляются в том же месте,
  сигнатура `(world, state_dir, cfg) -> list[str]` позволяет не менять раунд.

Преимущество: один источник правды для схем, имён и порядка; тесты проверяют
реестр целиком (`tests/test_runtime.py`, секция tools), а не каждый `if`.

---

## 4. Данные и владение

| Путь | Владелец | Формат | В git? |
|---|---|---|---|
| `cfg.json` | проект | JSON | да |
| `setup.json` | машина (пишет `setup.py`) | JSON, tolerant read | нет |
| `manifest.json` | проект | JSON whitelist | да |
| `worlds/<name>/` | `deploy.py` | копия среды + `state/` + `fs/` | нет |
| `checkpoints/` | старые миры | legacy | нет |
| `state/world.json` | `runner.py` | `{round, agents[]}` | нет |
| `state/log.jsonl` | `runner.Logger` | события по одному JSON/строку | нет |
| `state/agents/<name>.json` | `memory.py` | `{memory[], next_id}` | нет |
| `state/chats.db` | `social.py` | SQLite | нет |
| `state/gov.json` | `gov.py` | голоса, proposals, deliveries, events, spawn_queue | нет |
| `state/admin/inbox.jsonl` | `gov.py` (apply admin-proposal) | строки JSON | нет |
| `state/admin/broadcast.json` | admin/runner | `{for_round, text}` | нет |
| `fs/` | агенты (bind-mount в `/root`) | произвольные файлы | нет |

Правила:

- **Один владелец на файл.** Никто, кроме владельца, не пишет файл; читать
  можно (например, `status.read_state` читает `gov`/`social`).
- **Запись только атомарная** — `stateio.write_json_atomic` (tmp + replace).
- **Чтение только tolerant** — `stateio.read_json` (битый/отсутствующий/BOM →
  default). Никогда не падать на состоянии мира.
- **Машинное ≠ проектное.** Пути/порт/токен — в `setup.json` (gitignored);
  проектные настройки — в `cfg.json`. Пересечений полей нет.
- **Мир самодостаточен:** `deploy.py` копирует ровно `manifest.json`; `state/`
  и `fs/` в манифест не входят, поэтому деплой из живого мира даёт чистую среду.
- `setup.json` копируется в мир (`manifest.json` включает его) — мир переносим,
  но пути протухают при переносе на другую машину (известное ограничение).

---

## 5. Поток одного раунда

`runner.main`:

1. `world.round += 1`; читает `state/admin/broadcast.json` для раунда и кладёт
   текст в `agent.broadcast`.
2. `round.run_round(world, agents, cfg, log, state_dir)`:
   - **apply** — `gov.apply_phase`: применяются прошедшие proposals, результаты
     прошлого раунда превращаются в события этого раунда;
   - **budgets** — `gov.allocate` по голосам раунда `round-1`; если голосов нет
     или пул вырожден — равный split (см. `_budget_numbers`);
   - **work** — детерминированный shuffle `Random(seed + round)`, у каждого
     агента свой `TurnClock(budget)` и `LLMAgent.take_turn`;
   - **close** — `gov.close_phase`: закрытие proposals по кворуму/большинству,
     доставки на следующий раунд.
3. `save_world` (атомарно) после каждого раунда; Ctrl+C просит завершить текущий
   раунд; `pause_each_round` даёт возможность ввести broadcast.

Промпт агента на ход:

```
system = base_system.md
       + context sections (gov events/open proposals, memory snapshot, unread chats)
user   = "Your name: … Round N. Your budget: Xs." (+ broadcast) + task
```

`LLMClient.chat` → стриминг; при `tool_calls` вызывается
`tools.execute_tool` → подсистема или `run_bash` (`docker exec … timeout -k 2`);
результат (JSON, с `_meta`) добавляется в сообщения; цикл повторяется, пока
модель не ответит без тулзов или не кончится `TurnClock`.

---

## 6. Инварианты

- **Время — единственная валюта.** Бюджет — wall-clock секунды; `TurnClock` на
  `time.monotonic`; все блокирующие вызовы получают `clock.clamp(...)`.
- **Промпт не подсказывает стратегию.** Только интерфейс: факты о мире, синтаксис
  API, механика бюджета. MROT агентам не упоминается.
- **Агенты равны.** Никаких ролей в коде; различия только в истории/памяти.
- **Ошибка — данные, не исключение.** `{"error": …}` для ожидаемых отказов;
  исключение агента изолируется раундом (`ended_by="error"`).
- **Приватность и лимиты.** Агент видит только свои чаты; чужие — `unknown
  chat`. Сообщение ≤ 2000 токенов, память ≤ 400, чтение > 3000 токенов —
  fail-fast «narrow it».
- **Бюджет безопасен при вырожденном конфиге:** при `D ≤ 0` — равный split,
  отрицательных бюджетов нет.
- **Детерминизм:** порядок агентов и голосование воспроизводимы при том же
  `seed`/состоянии; случайность только из `cfg["seed"]`.
- **Английский в коде,** русский — только в `docs/`. См. `code_style.md`.
- **Секреты не логируются:** токен llama-server маскируется (`--api-key ***`).

---

## 7. Рецепты для следующих этапов

### LIFE (имена, спавн, grace)
1. Новый `scripts/life.py` с протоколом подсистемы (§2):
   - имя из пула, `spawn_queue` из `gov.json` → новый `AgentState`;
   - `grace_rounds_left`, удаление terminating, трекер `chat_message`.
2. Подключить: `tools.SUBSYSTEMS += (life,)`; при необходимости добавить
   `render_section`; в `round.run_round` — фазовый хук (`begin_round`/`close`)
   или расширить `gov.apply_phase` через свой модуль по тому же протоколу.
3. `manifest.json` += `scripts/life.py`; `prompts/base_system.md` — только
   интерфейс (если появились новые тулзы); `docs/diff01.md` — статус.

### ADMIN (ответы админа)
1. `scripts/admin.py`: чтение `state/admin/inbox.jsonl`, доставка ответов
   proposer'у и голосовавшим, пауза после раунда (`round`/`runner` хук).
2. Тулзы `list_admin_requests`/`answer_admin_request` — по протоколу.
3. Паузу в `runner.py` реализовать как «остановиться после раунда», не блокируя
   остальные миры.

### Новая тулза в существующей подсистеме
1. `TOOL_NAMES` += имя; `TOOLS_SCHEMA` += схема; ветка в `apply`;
2. тест: unit в `tests/test_<area>.py` + реестр в `test_runtime` (если тулзов
   стало больше — обнови ожидаемый набор имён там).

### Новая секция system message
1. `render_section(...) -> str` в подсистеме;
2. добавить модуль в `context.CONTEXT_MODULES` (порядок = приоритет);
3. интеграционный тест в `test_runtime`: подстрока секции в system prompt.

### Изменение layout мира
Только через `scripts/worlds.py` + `manifest.json`; `deploy.py`, `run.py`,
smoke в `setup.py` берут правила оттуда. Правки в копии мира не переносятся —
меняй мастер и делай `python deploy.py <name>`.

### Новая фаза setup.py
Функция `phase_<name>(cache, args) -> "ok"|"fixed"|"todo"|"fail"|"skip"` в
`PHASES`, зависимости — в `BLOCKED_BY`; `--check` не мутирует; только stdlib.

---

## 8. Принятые архитектурные решения

- **`setup.py` — один файл stdlib.** Запускается до venv, поэтому не может
  зависеть от структуры проекта; это осознанное исключение из модульности.
  Общие правила миров при этом вынесены в `scripts/worlds.py`, которым
  пользуются и setup, и entry points.
- **SQLite для чатов, JSON для мелкого состояния.** Чаты — потенциальные базы
  данных с поиском; `LIKE`/индексы дешевле самодельного поиска. Бюджет/proposals
  малы и удобны как один JSON.
- **Хост хранит всё, что должно переживать раунды;** контейнер — только `fs/` и
  установленные агентами пакеты (эфемерны). Модель видит только тулзы.
- **Агент не знает внутренних id** (`a1`), только имена; `list_agents` — способ
  узнать имена соседей (добавлен после живого теста, где агенты их выдумывали).
- **Изоляция LLM от контейнера обязательна:** сервер на `127.0.0.1` + `--api-key`;
  смоук проверяет, что из контейнера без токена приходит 401. Это не опция.
- **Тесты — контракт, а не зеркало кода:** независимые наборы пишутся по
  `docs/design.md` и проверяют интерфейс (см. `testing.md`).
