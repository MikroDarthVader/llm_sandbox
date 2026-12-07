# setup.py — установка окружения

**Снимок: 2026-12-07, рантайм-коммит `fcce69d`.** Установщик по умолчанию **заморожен**: любые
изменения — отдельным решением и с обновлением этого файла. Разрешённые исключения 2026-12-04:
`--smoke` (один реальный раунд + проверка изоляции) и пайплайн «setup едет в мир и провижнит
свой каталог» (§12); 2026-12-06 — smoke-задача вынесена в `SMOKE_TASK` в `setup.py`, чтобы
`prompts/user_task.md` оставался для реальной задачи; 2026-12-07 — model-specific фикс
chat-template Gemma 4 (§5.1, §12). Этот документ — единственный источник правды про `setup.py`: фазы, CLI,
схема `setup.json`, контракт вывода, проблемы, тесты, заморозка, известные дефекты.
Рантайм мира — [state.md](state.md), замысел — [architecture.md](architecture.md), правила
мира — [world_rules.md](world_rules.md), процесс — [working_notes.md](working_notes.md).

**Каталог мира:** `setup.py` провижнит каталог, в котором лежит: `setup.json`, `venv/`,
`resources/` и `logs/` создаются рядом с ним (плюс `worlds/`, если нужен). Поэтому `setup.py`
входит в `manifest.json`, и штатные порядки — `setup → deploy → run` и `deploy → setup → run`.

---

## 1. Что делает

Девять фаз по порядку: `python → docker → llama → model → port → context → server → smoke →
report` ([setup.py:2981-2982](../setup.py#L2981-L2982)). Итог: окружение доведено до состояния
«llama-server отвечает на `/health`». Мир setup **не запускает**, кроме явного `--smoke`.
`--smoke` — единственное исключение: один реальный раунд в `worlds/setup_smoke` через
`run.py` и диагностика изоляции: без токена ожидается 401, 2xx даёт предупреждение `ISOLATION`.

| Фаза | Что делает | Что меняет на машине | Ключи `setup.json` |
|---|---|---|---|
| `python` | проверяет интерпретатор ≥3.10, ищет/ставит Python, создаёт и валидирует `venv/`, проверяет запись в `worlds/`, ставит `requirements.txt` (сейчас его нет) | создаёт `venv/`; может поставить Python через winget (UAC); создаёт `worlds/`; может пересоздать сломанный venv | `python`, `venv`, `venv_unusable` |
| `docker` | находит `docker.exe`, различает «демон не отвечает» и «канал недоступен», при согласии запускает Docker Desktop, проверяет compose v2 и образ `ubuntu:22.04` | может поставить Docker Desktop через winget; запускает Desktop; может скачать образ (~30 MiB) | `docker`, `docker_desktop`, `docker_autostart_ok`, `compose_version`, `image` |
| `llama` | ищет `llama-server.exe`/`llama.exe`, иначе ставит CUDA-сборку в `resources/llama.cpp`; читает `--version`/`--help`, требует `--jinja`, собирает флаги, снимает GPU/VRAM/RAM | скачивает и распаковывает сборку в `resources/llama.cpp`; PATH и реестр не трогает | `llama_exe`, `llama_subcmd`, `llama_exe_stamp`, `llama_flags`, `llama_version`, `llama_version_full`, `llama_help_hash`, `llama_tag`, `llama_cuda`, `gpu_name`, `vram_free_mib`, `vram_total_mib`, `ram_total_mib` |
| `model` | переиспользует валидный `.gguf` из кеша; иначе показывает локальные (`resources/models/` + Ollama-блоб) и спрашивает номер/путь/имя; для имени — поиск на HuggingFace, список квантов, чтение GGUF-заголовка по Range | может скачать GGUF в `resources/models/`; удаляет `.part` при несовпадении размера/`sha256` | `model_path`, `model_size_mib`, `model_arch`, `model_ctx_train`, `model_has_template`, `model_fingerprint`, `model_sha256`, `model_repo` |
| `port` | берёт кешированный порт, если он свободен или на нём отвечает сервер; на первом запуске ищет живой сервер с нашей моделью; иначе первый свободный из кандидатов вне диапазонов Hyper-V/winnat; спрашивает номер | ничего | `port` |
| `context` | если сервер с нашей моделью уже работает — берёт `n_ctx` из `/props`; иначе считает диапазон KV из метаданных GGUF и свободной VRAM, предлагает дефолт, спрашивает число | ничего | `ctx` (обновляет `vram_free_mib`) |
| `server` | переиспользует сервер с той же моделью; иначе собирает команду из флагов, найденных в `--help`, запускает отсоединённый процесс и ждёт `/health` до 180 с, логирует фактический `n_ctx` из `/props` | запускает процесс `llama-server`; пишет `logs/llama-server.log` | `server_pid`, `server_started_at`, `server_cmd`, `api_key`, `api_auth`, `api_auth_unverified` |
| `smoke` | по умолчанию L0: `docker compose -f docker-compose.yml config -q` с именем `sbx-smoke`. С `--smoke` — L1: копирует манифест в `worlds/setup_smoke`, пишет туда `SMOKE_TASK` из `setup.py` вместо `prompts/user_task.md`, запускает один раунд через `run.py`, проверяет события `gen`/`tool`, пробует `401` из контейнера, гасит compose | создаёт/удаляет `worlds/setup_smoke`, контейнер; пишет его `world_state/` | `smoke_level`, `smoke_at` |
| `report` | печатает таблицу «component / state / value» словами, VRAM, URL/PID сервера и команду остановки, блок `next`, число предупреждений; строка `smoke` — `compose only` для L0 или `L1: round + isolation` после реального раунда | пишет `logs/report.txt` | — |

`args` используется в `phase_smoke` (`args.smoke`, `args.check`); в `phase_report` — нет.
L1-прогон не заменяет L0: compose-валидация выполняется всегда.

## 2. Принципы

1. **Не решает важное за человека.** Модель, порт, контекст, квант, установка llama.cpp/Docker,
   скачивание модели — после ответа; дефолт в вопросе — предложение. Исключения зафиксированы
   честно: Python при отсутствии ставится через winget без отдельного вопроса
   ([setup.py:phase_python](../setup.py#L1395)), а `ask_choice` после трёх неудачных попыток
   молча возвращает дефолт (дефект, §11).
2. **Нет тихого режима.** `--yes` удалён намеренно; никакой «согласиться со всем» опции нет.
3. **Идемпотентность.** Всё прочитанное из `setup.json` дёшево ре-валидируется: файл существует?
   exe запускается? порт свободен? сервер отвечает? Кеш — подсказка, не истина (§5).
4. **Каскад — не провал.** `BLOCKED_BY`: если зависимость не готова (`fail`/`skip`, для
   некоторых фаз ещё и `todo`), фаза получает `skip`, а не `fail`.
5. **`--check` — диагностика.** Не меняет окружение и не пишет `setup.json`, не удаляет файлы и
   не запускает процессов; **пишет** только `logs/setup.log` и `logs/report.txt` и делает
   локальные HTTP-пробы `/health`, `/props`.
6. **Изоляция LLM — guardrail, не крепость.** Ключ генерируется и хранится в `setup.py`/кеше,
   в контейнер не передаётся; открытый сервер setup перезапускает с ключом, сборка без
   `--api-key` и 2xx из контейнера дают предупреждение. Позиция — [working_notes.md](working_notes.md) §4.

## 3. CLI

Реальные флаги из `parse_args` ([setup.py:3012-3027](../setup.py#L3012-L3027)) — ровно эти:

| Флаг | Действие | Примечание |
|---|---|---|
| `--check` | диагностика: не сохраняет кеш, не ставит и не скачивает, не удаляет файлы и не запускает процессов; не задаёт вопросов | где возможно — `todo`, где нет — `fail`/`ok`; локальные HTTP-пробы есть |
| `--reset` | игнорировать `setup.json` | файл не удаляется, перезапишется после первой успешной фазы |
| `--model PATH\|NAME` | путь к `.gguf` или имя для поиска | путь пишется в кеш до фаз; имя имеет приоритет над валидной моделью в кеше и уходит в поиск на HF |
| `--port N` | порт сервера | валидируется `port_state`; занятый/зарезервированный → `fail`, без вопроса |
| `--ctx N` | контекст | применяется в `context`; при живом сервере с той же моделью только предупреждает — нужен рестарт сервера |
| `--device N` | индекс CUDA-устройства | проверяется по `--help`: без флага `--device` значение игнорируется с предупреждением |
| `--llama PATH` | путь к `llama-server.exe` или папке | папка ищет `llama-server.exe`; для унифицированного `llama.exe` подставляется подкоманда `serve` |
| `--llama-tag TAG` | тег сборки llama.cpp (например `b7075`) | действует только при свежей установке; при найденном бинарнике не влияет |
| `--no-start` | сервер не запускать | при неготовом/чужом сервере логирует состояние и возвращает `ok`; при чужой модели на порту — `fail` |
| `--smoke` | L1: один реальный раунд в контейнере + проверка изоляции LLM | деплоит `worlds/setup_smoke`, поднимает compose через `run.py`, проверяет `gen`+`tool`, пробует 401 из контейнера, гасит compose; под `--check` не запускается |
| `--color auto\|always\|never` | ANSI-цвета | `auto` = только терминал; `NO_COLOR` выключает |

Флагов `--deep`/`--yes` нет. `--smoke` — разрешённое расширение после заморозки; docstring
`setup.py` приведён в соответствие с `parse_args`.

**Коды выхода** ([setup.py:main](../setup.py#L3058)):

| Код | Когда |
|---|---|
| `0` | обычный прогон: все фазы `ok`/`fixed`, предупреждений нет |
| `1` | обычный прогон: есть `fail`; `--check`: есть `fail` **или** `todo` |
| `2` | обычный прогон: есть предупреждения (`warn`) и нет `fail`. Неизвестный флаг завершает argparse тоже с кодом 2 — это не «предупреждения» |
| `130` | Ctrl+C или EOF при ответе на вопрос; вне вопросов KeyboardInterrupt не перехватывается |

## 4. `setup.json`

Единственный владелец машинных полей; проектные поля — в `cfg.json`. Пишет только `setup.py`,
рантайм читает; пересечения полей нет, склейка — `scripts/runner.py:load_cfg`.

- `_version = 3` (`CACHE_VERSION`). Несовпадение версии очищает кеш в памяти; файл
  перезаписывается после первой успешной фазы.
- Запись атомарная: `setup.json.tmp` + `os.replace`, без `fsync`, после каждой фазы обычного
  прогона — сохраняется всё, что фаза успела положить в кеш, даже если она упала.
- Схема выводится из кода: полный состав — все `cache.set(...)`; число ключей не фиксируется.
- `setup.json` целиком копируется в каталог мира (строка в `manifest.json`), поэтому у мира
  есть своя копия. Владелец копии — `setup.py` мира: после смены ключа/порта мир до-провижнят
  повторным `setup`.

**Кто читает.** `port`, `api_key` и `ctx` — `run.py` и `scripts/runner.py:load_cfg` (через env
`LLM_SANDBOX_LLM_PORT`/`LLM_SANDBOX_API_KEY`/`LLM_SANDBOX_LLM_CTX`); `docker` и `image` —
`run.py`; `server_cmd` и `chat_template_path` — сам `setup.py` (`phase_server`/`build_server_cmd`);
остальные ключи — `setup.py`. `cfg.json.llm` остаётся фолбэком для мира без `setup.json`.

| Группа | Ключи (все, что пишет код) |
|---|---|
| python | `python`, `venv`, `venv_unusable` |
| docker | `docker`, `docker_desktop`, `docker_autostart_ok`, `compose_version`, `image` |
| llama | `llama_exe`, `llama_subcmd`, `llama_exe_stamp`, `llama_flags`, `llama_version`, `llama_version_full`, `llama_help_hash`, `llama_tag`, `llama_cuda`, `gpu_name`, `vram_free_mib`, `vram_total_mib`, `ram_total_mib` |
| model | `model_path`, `model_size_mib`, `model_arch`, `model_ctx_train`, `model_has_template`, `model_fingerprint`, `model_sha256`, `model_repo` |
| port | `port` |
| context | `ctx` |
| server | `server_pid`, `server_started_at`, `server_cmd`, `chat_template_path` (только Gemma 4) |
| sec | `api_key`, `api_auth`, `api_auth_unverified` |
| smoke | `smoke_level`, `smoke_at` |
| переопределения | `device` (только `--device`) |
| служебный | `_version` |

**Write-only ключи (15):** `api_auth`, `api_auth_unverified`, `gpu_name`, `llama_cuda`,
`llama_help_hash`, `llama_version_full`, `model_ctx_train`, `model_fingerprint`,
`model_has_template`, `model_repo`, `model_sha256`, `server_started_at`, `smoke_at`,
`smoke_level`, `vram_total_mib`. `server_cmd` — фактически write-only (читается только самим
setup при переиспользовании сервера) и хранится с `***` вместо ключа. `smoke_level`/`smoke_at`
могут остаться от старой версии (например, `L2`) — они не читаются и ни на что не влияют.

## 5. Порядок фаз и зависимости

```
python → docker → llama → model → port → context → server → smoke → report
```

**`BLOCKED_BY`**: `model←llama`, `port←llama,model`, `context←model`,
`server←llama,model,port,context`, `smoke←docker`. Блокирующие статусы — `fail`,`skip`; для
`context`,`server`,`smoke` (`TODO_BLOCKS`) ещё и `todo`.

- **`report`** не блокируется никем и всегда возвращает `ok`; показывает чужие `skip`.
- **Падение фазы** (или исключение, перехваченное `main`) → `fail` → зависимые получают `skip`.
- **`--check`** проходит по тому же графу, но `todo` блокирует только `context`,`server`,
  `smoke`: `docker→todo` даёт `smoke skip`, `llama→todo`/`model→todo` — `context/server skip`,
  а `model` и `port` при `todo` у зависимостей всё равно проверяются.
- **Исключение** — `python` не входит ни в один `BLOCKED_BY`; его падение не останавливает
  docker/llama/model.

**Что проверяется, когда спрашивает, что чинит.**

| Фаза | Что проверяется | Когда спрашивает | Что чинит |
|---|---|---|---|
| python | кешированный python существует и запускается; venv-python работает; запись в `worlds/`; `requirements.txt` | никогда (winget-установка Python — без вопроса) | сбрасывает кешированный python; ставит Python через winget; создаёт/пересоздаёт venv; помечает `venv_unusable`; ставит requirements |
| docker | путь `*.exe`; `docker version --format {{.Server.Version}}` → `up/denied/down`; compose v2; образ | установка Docker (`y/n`), автозапуск (согласие кешируется), pull образа | ставит Docker Desktop; запускает Desktop и ждёт демон до 300 с; качает образ |
| llama | `llama_exe` существует; отпечаток `stamp(exe)+llama_flags`; `--version`, `--help`; GPU/VRAM | установка CUDA-сборки (`y/n`) | скачивает/распаковывает сборку; при провале сбрасывает `llama_exe/subcmd/stamp/flags` |
| model | `model_path` существует и это GGUF; иначе таблица локальных (имя, размер, arch, вердикты) | модель (номер/путь/имя, без дефолта), квант, скачивание с HF (дефолт `n`) | сохраняет запись; качает файл с Range-докачкой и `sha256` |
| port | `1024..65535`, не в диапазонах winnat/Hyper-V, `bind 127.0.0.1`; либо `/health` на порту | номер порта, если валидного кеша нет | подбирает порт; переиспользует порт живого сервера с нашей моделью |
| context | живой сервер с нашей моделью → `n_ctx` из `/props`; иначе `plan_context` по GGUF+VRAM | контекст, если кешированный больше не влезает/нет | ставит `ctx`; при `--ctx` — значение флага |
| server | `/health` + совпадение модели (`/props`, фолбэк `/v1/models`) | рестарт на занятом порту, если модель другая (чужой процесс не убивается) | запускает сервер, ждёт `/health`; пишет PID/время/команду |
| smoke | `docker compose config -q`; с `--smoke` — раунд, `gen`/`tool`, 401 из контейнера | никогда | ничего (L0); L1 создаёт/гасит временный мир |
| report | всегда | никогда | пишет `logs/report.txt` |

### 5.1 Сервер и изоляция LLM

`phase_server` генерирует токен (`secrets.token_hex(16)`) или восстанавливает его из командной
строки уже запущенного сервера (потеря `setup.json` не должна поднимать второй сервер и
оставлять VRAM занятой). Токен уходит в `build_server_cmd` как `--api-key`, маскируется в
`logs/setup.log`, `setup.json:server_cmd` и выводе. После запуска `server_auth_state` проверяет:
без токена сервер обязан отвечать 401; открытый сервер — предупреждение `ISOLATION`, потому что
Docker Desktop пробрасывает `host.docker.internal` на loopback хоста.

Практические нюансы:
- Ключ можно восстановить, если кеш пуст; `phase_port` дополнительно пробует восстановить
  отвергнутый ключ при здоровом сервере на кешированном порту.
- `open`: `phase_server` предупреждает и, если позволяют `--no-start`/`--check`, перезапускает
  сервер с ключом; при `--check`/`--no-start` — `fail`; если процесс чужой — `fail`.
- `wrong-key`/`unknown`: предупреждение и `ok`; при `--port` и некоторых ветках `loading`
  восстановление ключа может не сработать — это известное ограничение (§11).
- Сборка без `--api-key` — предупреждение, сервер всё равно запускается.
- `--smoke` при 2xx из контейнера пишет `ISOLATION` и всё равно может вернуть `fixed`.
- Позиция: это guardrail для бюджетной механики, а не крепость; внешние ресурсы — допустимая
  эмерджентность, но неопределённый доступ к хосту не добавляется
  ([working_notes.md](working_notes.md) §4).

Мир получает токен от `run.py` через `LLM_SANDBOX_API_KEY` (живой `setup.json` важнее копии в
мире), длину контекста — через `LLM_SANDBOX_LLM_CTX`.

**Gemma 4: фикс chat-template (model-specific, 2026-12-07).** Перед запуском `phase_server`
вызывает `prepare_gemma4_template`: только для `model_arch == gemma4`, только с
`model_has_template` и только если сборка знает `--chat-template-file`. Из GGUF читается
`tokenizer.chat_template`, к известному фрагменту (ветка `tool_response` при выключенном
thinking) применяется патч, открывающий `<|turn>model`; результат пишется в
`resources/chat_templates/gemma4-<sha12>.jinja` и передаётся серверy через `--chat-template-file`.
Неизвестная версия шаблона не патчится: предупреждение, фикс выключается (empty-final nudge
остаётся как resilience). Если на порту уже работает наш keyed-сервер без этого флага,
`phase_server` перезапускает его в обычном прогоне; при `--check`/`--no-start` — `fail`.
Блок в `setup.py` помечен как model-specific и не меняет остальной установщик. Причина:
canonical-шаблон Gemma 4 не открывает ход модели после `tool_response` при
`enable_thinking: false`, сервер отдаёт один EOS-токен; фикс позволил убрать фразу-инициатор
из user-сообщения (`scripts/context.py`).

## 6. Контракт вывода (UX)

**Шаг.** Перед каждой фазой: пустая строка, линейка `── N/9 · имя ──` (дополнена `─` до 64
символов) и строка назначения из `STEP_INFO` приглушённым цветом. Пример:
`── 4/9 · model ───────────────────────────────────────────────────────`.
Назначение smoke в `STEP_INFO` — «checks that docker compose accepts the world config» — это
L0-часть; при `--smoke` фактически выполняется ещё и L1.

**Статусы в консоли — словами** (`RESULT_TEXT`); коды — внутренние значения возврата фаз:

| Внутренний код | Что видит человек |
|---|---|
| `ok` | `works` |
| `fixed` | `configured` |
| `todo` | `will ask on a run` |
| `fail` | `failed` |
| `skip` | `skipped` |

Коды статусов **нигде не персистятся**: в `setup.json` их нет, в `logs/setup.log` и
`logs/report.txt` попадают английские слова, а не коды.

**Вопрос** (`ask`): заголовок `? <вопрос>`, варианты и что каждый делает, затем одна строка
`default - <значение>` (или `default - none, an answer is required`), приглашение `> `. У `ask`
без дефолта три пустых ответа подряд → возвращает пустую строку (фаза сама решает: модель →
`fail`). `ask_choice` переспрашивает до трёх раз, после чего **молча возвращает дефолт**
(дефект §11). Ctrl+C/EOF в вопросе → выход 130.

**Два канала.** Консоль — гид: вопросы, таблицы, вердикты, итог. `logs/setup.log` — техническая
хроника: `log()` печатает строку и дублирует её в файл с датой; файл растёт без ротации.
Таблицы и вопросы в лог не попадают. `logs/llama-server.log` — stdout/stderr сервера.

**Итоговый отчёт** (`phase_report`): таблица `component | state | value` (слова-статусы), блок
VRAM, URL/PID сервера и команда остановки, блок `next:` с `python deploy.py <name>` и
`cd <world> && python run.py`, число предупреждений. `logs/report.txt` пишется всегда, включая
`--check`. Строка smoke показывает `compose only` после L0 и `L1: round + isolation` после
реального L1-прогона (E3); строка server показывает `pid N` лишь пока сервер отвечает на
`/health` (иначе `pid N (not responding)`).

## 7. Внешние ресурсы

Всё скачанное — внутри проекта, в `resources/` (`RESOURCES_DIR`), целиком в `.gitignore`;
корень репозитория остаётся чистым (код, тесты, доки, конфиги, `venv/`, `logs/`).

| Ресурс | Путь | Политика |
|---|---|---|
| llama.cpp | `resources/llama.cpp/` (`TOOLS_DIR`) | переносимая CUDA-сборка: zip + `cudart`, распаковка на месте; **не системная установка** — PATH, реестр, меню «Пуск» не трогаются |
| модели | `resources/models/` (`MODELS_DIR`) | скачанные GGUF; старые модели не удаляются при смене модели |
| chat-templates | `resources/chat_templates/` | патченный Gemma 4 шаблон (`gemma4-<sha12>.jinja`), пишется блоком фикса; gitignored |
| ollama-блобы | `~/.ollama/models/` | читаются как источник готовых GGUF (manifest → blob); ничего не копируется |
| venv | `venv/` | создаётся в репозитории; gitignored |
| логи | `logs/` | `setup.log` (append), `report.txt` (перезапись), `llama-server.log` (append) |

`.gitignore` содержит `resources/`, `models/`, `llama.cpp/`, `venv/`, `logs/`, `setup.json`,
`worlds/`, `world_state/`, `tests/.work/`, `.tmp/`, `.smoke_*/`. Корневые `llama.cpp/`/`models/`
не используются, но остаются в ignore как исторические записи.

**Откуда берётся модель:** локальный `.gguf` в `resources/models/` (пропускаются `mmproj-*`),
Ollama-блоб, либо поиск/скачивание на HuggingFace. Шардированные GGUF (`-NNNNN-of-NNNNN`) не
поддерживаются — ошибка с предложением однофайлового кванта.

**Скачивание.** С подтверждением; докачка через `Range` (`.part` продолжается при следующем
запуске); заголовок GGUF читается частично (128 КиБ через `Range`) до скачивания — у трёх самых
лёгких квантов. Целостность: структурная (zip/GGUF magic) и `sha256` модели из LFS-метаданных
HF, плюс сверка размера ±1 MiB.

**GitHub и зеркала.** `api.github.com`/`github.com` ходят напрямую, затем через зеркала
`GH_MIRRORS`; при ошибке цепочки сертификатов кандидат повторяется без проверки TLS —
предупреждение в лог выводится один раз за прогон. Если API недоступен — закреплённая сборка
`PINNED_LLAMA_TAG = b7075`, имена ассетов по шаблону. CUDA-сборка выбирается под версию
драйвера из `nvidia-smi`, чтобы драйвер её принял.

## 8. Использование

### 8.1 Чистая машина

Заранее нужно: Windows 10/11 x64, NVIDIA-карта с драйвером, интернет, и **запускаемый Python** —
скрипт стартует на нём (если интерпретатор старше 3.10, setup поставит `Python.Python.3.12`
через winget, но запустить `setup.py` всё равно нужно существующим Python). Git Bash не
требуется: всё делается средствами Python (`subprocess`, `http.client`, stdlib).

```powershell
git clone <repo> llm_sandbox
cd llm_sandbox
python setup.py --check     # диагностика: ничего не ставит и не качает
python setup.py --smoke    # + один раунд в контейнере и проверка изоляции (401)
python setup.py             # установка: спрашивает недостающее
```

Ожидаемый `--check` на чистой машине с чистым клоном (нет venv, Docker, llama.cpp и модели):
`python will ask on a run` (`todo`), `docker/llama/model will ask on a run`, `port works`,
`context/server/smoke skipped`, итог `--check: broken 0, not configured 4, skipped 3`, exit 1
(потому что есть `todo`). Это нормальное состояние неготовой машины, а не сломанный клон.

Что произойдёт при обычном запуске:

1. `python` — создаст `venv/`, проверит запись в `worlds/`; при отсутствии Python 3.10+ поставит
   его через winget (UAC может показать Windows).
2. `docker` — если CLI нет, спросит и поставит Docker Desktop через winget; если демон не
   запущен, с согласия поднимет Desktop и подождёт до 300 с; проверит compose v2 и при согласии
   скачает `ubuntu:22.04` (~30 MiB).
3. `llama` — без сборки проверит NVIDIA-драйвер и спросит установку CUDA-сборки; скачает через
   зеркала, распакует в `resources/llama.cpp`, потребует `--jinja`.
4. `model` — покажет локальные модели таблицей, попросит номер/путь/имя (без дефолта); для HF —
   покажет кванты и вердикт влезания, спросит скачивание (дефолт `n`), скачает с докачкой и
   `sha256`.
5. `port` — предложит свободный порт (обычно 8090), проверит диапазоны Hyper-V/winnat.
6. `context` — посчитает диапазон под свободную VRAM, предложит дефолт, спросит число.
7. `server` — соберёт команду из найденных флагов, запустит процесс, дождётся `/health`,
   покажет фактический `n_ctx`.
8. `smoke` — `docker compose config -q`; с `--smoke` — ещё один реальный раунд и проба 401.
9. `report` — итоговая таблица и `logs/report.txt`.

### 8.2 Тёплая машина

```powershell
python setup.py
```

Ожидаемо: ни одного вопроса, всё берётся из `setup.json`; сервер с той же моделью
переиспользуется (вместе с контекстом из `/props`), второй не поднимается; секунды, exit 0
(или 2 при предупреждениях). Спросить может: установку/автозапуск Docker (если согласие не
кешировано), исчезнувшую модель, контекст, который перестал влезать, чужой процесс на порту.

### 8.3 Полезные команды

```powershell
python setup.py                          # установка/проверка
python setup.py --check                  # диагностика; exit 1 при fail или todo
python setup.py --reset                  # игнорировать setup.json (кеш не подставляется)
python setup.py --no-start               # ничего не запускать, только проверить
python setup.py --model D:\models\x.gguf # конкретная модель (путь работает всегда)
python setup.py --port 8090 --ctx 65536  # смена порта/контекста
python setup.py --llama D:\llama.cpp     # своя сборка (папка или exe)
python setup.py --llama-tag b7075        # только для свежей установки
python setup.py --device 0               # индекс CUDA-устройства
python setup.py --color always           # auto | always | never
```

- Смена контекста при уже запущенном сервере применится только после его остановки
  (`taskkill /PID <pid> /T /F` из отчёта) и повторного запуска setup: живой сервер setup
  переиспользует, а `--ctx` в этом случае лишь предупреждает.
- `--reset` не удаляет `setup.json`; файл перезапишется после первой успешной фазы.
- `setup.json` можно удалить руками — это полный сброс машинного кеша.

### 8.4 Что проверяется только живым прогоном

- установка Python и Docker Desktop через winget с UAC и первый старт WSL2;
- скачивание CUDA-сборки llama.cpp через зеркало и её запуск на конкретном драйвере;
- полное скачивание модели с HuggingFace и проверка `sha256`;
- машина без Python 3.10+ и без Docker «с нуля»;
- поведение после перезагрузки: сервер мёртв, порт свободен, контекст из кеша, автозапуск;
- отказ/рестарт при чужом сервере на порту и проверка владения процессом.

## 9. Типовые проблемы

| Симптом | Причина | Что делать |
|---|---|---|
| `Docker is running, but its pipe is not reachable` | нет прав на именованный канал | добавить пользователя в `docker-users`, перелогиниться; не запускать Docker Desktop «от администратора» при обычной консоли; в песочнице канал может блокироваться |
| `daemon did not come up within 300s` | первый старт: обновление WSL2 или лицензия | дощёлкать диалоги Docker Desktop и перезапустить setup |
| `no NVIDIA GPU found` | нет `nvidia-smi`/драйвера | поставить драйвер NVIDIA; AMD и CPU не поддерживаются |
| `this build has no --jinja` | старая сборка llama.cpp | обновить сборку: удалить `resources/llama.cpp` и запустить setup, либо `--llama <путь>`/`--llama-tag` |
| ошибка TLS на `api.github.com` | провайдер режет цепочку сертификатов | setup идёт через зеркала, затем fallback без проверки TLS с предупреждением |
| `the model does not fit` / `~N MiB of VRAM short` | VRAM занята или квант велик | закрыть лишнее, `--ctx` поменьше, квант меньше |
| сервер падает с OOM при старте | контекст больше, чем выдержала карта | `--ctx` поменьше; смотреть хвост `logs/llama-server.log` |
| `venv has reduced integrity` | папка проекта помечена Low (песочница) | миры пойдут системным Python; для полноценного venv: `icacls <путь> /setintegritylevel (OI)(CI)Medium`, удалить `venv`, `python setup.py --reset` |
| порт занят/зарезервирован | диапазон Hyper-V/winnat после старта Docker | setup подберёт другой порт или `--port`; **не** останавливать winnat |
| `cached docker is not an exe` | `shutil.which` нашёл bash-обёртку | setup переищет путь с приоритетом `.exe`; иначе починить PATH |
| `setup.json names a model, but the file is missing or not GGUF` | модель перенесли/удалили | setup попросит выбрать заново; можно `--model <путь>` |
| `sha256 mismatch` / `size mismatch` | битая докачка/неверный файл | `.part` удаляется, повторный запуск качает заново |
| `the server did not answer within 180s` | сборка/драйвер/DLL/VRAM | смотреть `logs/llama-server.log`; setup печатает подсказку по хвосту |
| ключ отвергнут (`401`) | `setup.json` от другого мира/после ротации | `python setup.py` в мире; при `wrong-key` проверить `server_cmd` и не поднимать второй сервер |

## 10. Тесты

Три файла, запускаются напрямую (без pytest); сеть и Docker не нужны, но `test_setup.py`
реально обращается к `nvidia-smi`, `netsh` и Ollama-блоку, если он есть на машине. Проверки
печатают `[ok]`/`[FAIL]`; при провале — ненулевой код. Фиксированных чисел проверок нет.

```powershell
python tests\test_setup.py
python tests\test_setup_flows.py
python tests\test_setup_scenarios.py
```

| Команда | Что покрывает |
|---|---|
| `test_setup.py` | чистые функции: GGUF-парсер на реальном Ollama-блобе (если есть), формула KV/контекста, порты и netsh, зеркала, выбор CUDA-ассета, парсинг `--help`, сборка команды, пути, RAM/VRAM |
| `test_setup_flows.py` | поведение: `ask`/`ask_choice` (EOF → 130), флаги, переиспользование сервера, первый запуск модели/контекста, Docker `up/denied/down`, согласие на winget, сброс кеша по версии, порядок фаз и коды выхода |
| `test_setup_scenarios.py` | сквозные сценарии с моками: чистая/тёплая машина, `--check`, провал скачивания llama.cpp |

Мокается всё внешнее: `run`/subprocess, `docker_state`, `find_docker`/`install_docker_desktop`,
`find_llama`/`install_llama`, `local_models`, `ask`/`ask_choice`, `launch_server`,
`server_health`, `http_get_json`, `gguf_meta`, `port_state`, `nvidia-smi`. Это относится к
`test_setup_flows.py`/`test_setup_scenarios.py`; `test_setup.py` делает реальные локальные
пробы. Рабочие папки — `tests/.work/<pid>/` (в `.gitignore`; **тесты их не убирают**).
`test_setup_flows.py` и `test_setup_scenarios.py` перенаправляют логи в рабочую папку,
`test_setup.py` пишет в корневой `logs/setup.log`.

## 11. Исправлено и что осталось

### 11.1 Исправлено в рефакторинге 2026-12-03

| Уровень | Что было | Как теперь |
|---|---|---|
| P0 | `phase_context` падал `KeyError: overhead_mib` | `plan_context` возвращает `overhead_mib`; ветка покрыта тестом |
| P0 | `--check` удалял сломанный `venv/` | в `--check` ничего не удаляется; `todo` |
| P0 | `--check` мог запустить реальный сервер | `--check` возвращает `fail` до сборки команды |
| P0 | `--check` давал `python fail` на чистом клоне | отсутствующий venv — `todo`; `fail` только если нет Python 3.10+ |
| P0 | `--model <имя>` игнорировался при валидной модели | явный `--model` перекрывает кеш |
| P0 | `is_our_llama` мог убить чужой процесс | владение = образ llama **и** порт в командной строке |
| P1 | `launch_server` оставлял сироту | процесс завершается, ключи `server_*` сбрасываются |
| P1 | GGUF-парсер не сдвигал поток на длинном массиве | поток сдвигается всегда |
| P1 | `_store_model` наследовал `model_sha256`/`model_repo` | устаревшие ключи удаляются |
| P1 | `_PHASE_STATUS`/`_WARNINGS` не сбрасывались | сброс в начале `main` |
| P1 | `--llama llama.exe` терял `serve`; `--device` не проверялся | подставляется `serve`; без флага — предупреждение |
| P1 | отчёт печатал `componentstate`, протухший pid | ширина колонок; pid только при ответе сервера |
| P1 | дубли и мёртвый код | HTTP-fallback/GPU-снимок сведены; удалены `world_python`/`system_python`, `compose_env`/`world_env`, `CFG_JSON`, `kv_bytes_per_token`, `if False` |

### 11.2 Осталось (P1/P2)

| Область | Дефект | Где |
|---|---|---|
| Smoke | `--check --smoke` возвращает `ok`, хотя раунд не запускался; smoke-мир имеет `D=0` (`pool=20`, `mrot=20`) | [setup.py:2844-2846](../setup.py#L2844-L2846), [setup.py:2863-2865](../setup.py#L2863-L2865) |
| Изоляция | сборка без `--api-key` — предупреждение; `wrong-key`/`unknown` — предупреждение и `ok`; `open` перезапускается с ключом, но при `--check`/`--no-start` — `fail`; 2xx из контейнера — предупреждение, не остановка | [setup.py:2711-2713](../setup.py#L2711-L2713), [setup.py:2723-2737](../setup.py#L2723-L2737), [setup.py:2776-2782](../setup.py#L2776-L2782), [setup.py:2898-2904](../setup.py#L2898-L2904) |
| Ключ | при `--port`/некоторых `loading`-ветках отвергнутый ключ не восстанавливается, `phase_server` возвращает `ok` | [setup.py:2723-2737](../setup.py#L2723-L2737) |
| CLI | `--llama-tag` действует только при свежей установке | `install_llama`, `apply_overrides` |
| Вопросы | `ask_choice` после трёх неудач молча возвращает дефолт | `ask_choice` |
| Кеш | 15 write-only ключей; `smoke_level` может быть устаревшим | `Cache` |
| Контекст | `plan_context`-фактор `layer_bytes` умножает `(k+v)` на 2.0 дважды; не чинить без замера | `kv_profile` |
| Граф | `python` не входит в зависимости | `BLOCKED_BY` |
| Отчёт | таблица собирается вручную, не через `render_table` | `phase_report` |

## 12. Заморозка

Решения, зафиксированные 2026-12-03 (менять только осознанно, отдельным коммитом):

| Вопрос | Решение |
|---|---|
| Конфиги | `cfg.json` — проект (git), `setup.json` — машина (gitignore); пересечения полей нет, склейка в рантайме |
| Ресурсы | всё скачанное — в `resources/` (`llama.cpp/`, `models/`), целиком в `.gitignore`; корень чистый |
| Статусы | в консоли и логах — словами; коды внутренние и не персистятся |
| Смоук | по умолчанию L0 `docker compose config`; `--smoke` — одобренное исключение: L1-раунд + проба 401 |
| Флаги проверок | тихого режима нет; setup доводит до `/health`; LLM проверяется только `--smoke` |
| llama.cpp | переносимая zip-сборка, не системная установка |
| Модель | шардированные GGUF не поддерживаем; выбор всегда за человеком |
| Не влезает | явное предупреждение с цифрами; VRAM занята — ошибка с подсказкой |
| Reasoning | гасится серверным флагом (`--reasoning-budget 0` или `--reasoning off`), если сборка знает |
| Порт/контекст | живут в `setup.json`; рантайм читает `port`, `cfg.json.llm` — фолбэк |
| Совместимость | старые модели не удаляются; смена модели не трогает скачанное |
| Безопасность | граница — контейнер; ключ LLM снаружи; внешние ресурсы допустимы; новые поверхности доступа — только решением пользователя ([working_notes.md](working_notes.md) §4) |

**Исключения 2026-12-04.** (1) `--smoke` — один реальный раунд + проверка изоляции LLM.
(2) Пайплайн: `setup.py` добавлен в `manifest.json` и документирован как установщик текущего
каталога-мира; `phase_smoke` выставляет `LLM_SANDBOX_NO_SETUP=1`, чтобы `run.py` в smoke-мире не
запускал установщик повторно.
**Исключение 2026-12-06.** Smoke-задача живёт в `SMOKE_TASK` в `setup.py` и перезаписывает
`prompts/user_task.md` только в `worlds/setup_smoke`; мастер-файл `prompts/user_task.md`
принадлежит эксперименту и на smoke не влияет. Второе исключение того же дня (E3): строка
`smoke` в `phase_report` различает L0 (`compose only`) и L1 (`L1: round + isolation`) по статусу
фазы; логика фаз не менялась.
**Исключение 2026-12-07.** Model-specific фикс chat-template Gemma 4 в `setup.py`: один явно
помеченный блок (`GEMMA4_*`, `gguf_chat_template`, `patch_gemma4_template`,
`prepare_gemma4_template`) плюс две точки встраивания (`build_server_cmd`, `phase_server`).
Guard — архитектура `gemma4` и известный фрагмент canonical-шаблона; другое не патчится.
Остальной установщик не менялся; причина — баг шаблона (EOS-only финал после tool result).
Остальные изменения установщика по-прежнему требуют отдельного решения и обновления этого
документа.

## 13. Ссылки

- [state.md](state.md) — текущее состояние рантайма, дефекты, тесты, артефакты.
- [architecture.md](architecture.md) — замысел и целевая модель.
- [roadmap.md](roadmap.md) — что дальше, включая исправления setup по §11.
- [working_notes.md](working_notes.md) — процесс, пайплайны, замечания пользователя.
