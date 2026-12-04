# setup.py — установка окружения

**Статус:** этап установки заморожен 2026-12-03. Код после заморозки не меняется без необходимости;
любые исправления — отдельным коммитом, см. [roadmap.md](roadmap.md). **Снимок:** 2026-12-03.
Исключения 2026-12-04 — `--smoke` и пайплайн (см. §12).
**Источник:** `setup.py` — единственный файл установки (только stdlib; запускается до
создания venv). Этот документ — единственный источник правды про setup.py: спецификация, CLI, схема
`setup.json`, контракт вывода, инструкция, проблемы, тесты, заморозка, известные дефекты.
Рантайм мира — [state.md](state.md), замысел — [architecture.md](architecture.md).
**Каталог мира:** setup.py провижнит каталог, в котором лежит: `setup.json`, `venv/`, `resources/`
и `logs/` создаются рядом с ним. Поэтому `setup.py` входит в `manifest.json`, и штатные порядки —
`setup → deploy → run` и `deploy → setup → run` (пайплайн — [README.md](README.md) §«Пайплайн запуска»).

---

## 1. Что делает

Девять фаз по порядку: `python → docker → llama → model → port → context → server → smoke → report`
(`PHASE_ORDER`, `setup.py:PHASE_ORDER`). Итог: окружение доведено до состояния «llama-server отвечает
на `/health`». Мир setup **не запускает** — это `deploy.py` + `run.py`.

| Фаза | Что делает | Что меняет на машине | Ключи `setup.json` |
|---|---|---|---|
| `python` | проверяет интерпретатор ≥3.10, ищет/ставит Python, создаёт и валидирует `venv/`, проверяет запись в `worlds/`, ставит `requirements.txt` (сейчас его нет) | создаёт `venv/`; может поставить `Python.Python.3.12` через winget (UAC); создаёт `worlds/`; может пересоздать сломанный venv | `python`, `venv`, `venv_unusable` |
| `docker` | находит `docker.exe`, различает «демон не отвечает» и «канал недоступен», при согласии запускает Docker Desktop, проверяет compose v2 и образ `ubuntu:22.04` | может поставить Docker Desktop через winget; запускает Docker Desktop; может скачать образ (~30 MiB) | `docker`, `docker_desktop`, `docker_autostart_ok`, `compose_version`, `image` |
| `llama` | ищет `llama-server.exe`/`llama.exe`, иначе ставит CUDA-сборку в `resources/llama.cpp`; читает `--version`/`--help`, требует `--jinja`, собирает множество флагов сборки, снимает GPU/VRAM/RAM | скачивает и распаковывает сборку (~730 MiB zip+cudart по подсказке кода) в `resources/llama.cpp`; PATH и реестр не трогает | `llama_exe`, `llama_subcmd`, `llama_exe_stamp`, `llama_flags`, `llama_version`, `llama_version_full`, `llama_help_hash`, `llama_tag`, `llama_cuda`, `gpu_name`, `vram_free_mib`, `vram_total_mib`, `ram_total_mib` |
| `model` | переиспользует валидный `.gguf` из кеша; иначе показывает локальные (`resources/models/` + Ollama-блоб) и спрашивает номер/путь/имя; для имени — поиск на HuggingFace, список квантов, чтение GGUF-заголовка по Range | может скачать GGUF в `resources/models/`; удаляет `.part` при несовпадении размера/`sha256` | `model_path`, `model_size_mib`, `model_arch`, `model_ctx_train`, `model_has_template`, `model_fingerprint`, `model_sha256`, `model_repo` |
| `port` | берёт кешированный порт, если он свободен или на нём отвечает сервер; на первом запуске ищет живой сервер с нашей моделью; иначе первый свободный из кандидатов вне диапазонов Hyper-V/winnat; спрашивает номер | ничего | `port` |
| `context` | если сервер с нашей моделью уже работает — берёт `n_ctx` из `/props`; иначе считает диапазон KV из метаданных GGUF и свободной VRAM, предлагает дефолт, спрашивает число | ничего | `ctx` (обновляет `vram_free_mib`) |
| `server` | переиспользует сервер с той же моделью; иначе собирает команду из флагов, найденных в `--help`, запускает отсоединённый процесс и ждёт `/health` до 180 с, логирует фактический `n_ctx` из `/props` | запускает процесс `llama-server`; пишет `logs/llama-server.log` | `server_pid`, `server_started_at`, `server_cmd` |
| `smoke` | **только L0**: `docker compose -f docker-compose.yml config -q` с именем `sbx-smoke`; мир не поднимает | ничего | — |
| `report` | печатает таблицу «component / state / value» словами, VRAM, URL/PID сервера и команду остановки, блок `next` (`deploy.py`, `run.py`), число предупреждений | пишет `logs/report.txt` | — |

L1/L2-смоука и флагов LLM-проверок не существует: smoke — одна команда `docker compose config`.
`args` в `phase_smoke`/`phase_report` не используется (`setup.py:phase_smoke`, `setup.py:phase_report`).

---

## 2. Принципы

1. **Не решает важное за человека.** Модель, порт, контекст, квант, установка llama.cpp/Docker,
   скачивание модели — после ответа; дефолт в вопросе — предложение. Исключения зафиксированы честно:
   Python при отсутствии ставится через winget без отдельного вопроса (`setup.py:phase_python`), а
   `ask_choice` после трёх неудачных попыток молча возвращает дефолт (дефект, §11).
2. **Нет тихого режима.** `--yes` удалён намеренно; никакой «согласиться со всем» опции нет.
3. **Идемпотентность.** Всё прочитанное из `setup.json` дёшево ре-валидируется: файл существует?
   exe запускается? порт свободен? сервер отвечает? Кеш — подсказка, не истина (§5).
4. **Каскад — не провал.** `BLOCKED_BY`: если зависимость не готова (`fail`/`skip`, для некоторых
   фаз ещё и `todo`), фаза получает `skip`, а не `fail` — одна причина не выглядит как четыре поломки.
5. **`--check` — диагностика.** Не меняет окружение и не пишет `setup.json`, не удаляет файлы и
   не запускает процессов; **пишет** только `logs/setup.log` и `logs/report.txt` и делает
   локальные HTTP-пробы `/health`, `/props`.
6. **Провал установки блокирует зависимые фазы.** Исключение — `python`: от него ничего не зависит
   в графе, хотя остальные фазы без него не имеют смысла (`setup.py:BLOCKED_BY`).

---

## 3. CLI

Реальные флаги из `parse_args` (`setup.py:parse_args`) — ровно эти:

| Флаг | Действие | Примечание |
|---|---|---|
| `--check` | диагностика: не сохраняет кеш, не ставит и не скачивает, не удаляет файлы и не запускает процессов; не задаёт вопросов | где возможно — `todo`, где нет — `fail`/`ok` с пометкой «would take»; локальные HTTP-пробы есть |
| `--reset` | игнорировать `setup.json` | файл не удаляется, перезапишется после первой успешной фазы |
| `--model PATH\|NAME` | путь к `.gguf` или имя для поиска | путь пишется в кеш до фаз (`setup.py:apply_overrides`); имя имеет приоритет над валидной моделью в кеше и уходит в поиск на HF |
| `--port N` | порт сервера | валидируется `port_state`; занятый/зарезервированный → `fail`, без вопроса |
| `--ctx N` | контекст | применяется в `context`; при живом сервере с той же моделью только предупреждает — нужен рестарт сервера |
| `--device N` | индекс CUDA-устройства | проверяется по `--help`: без флага `--device` значение игнорируется с предупреждением |
| `--llama PATH` | путь к `llama-server.exe` или папке | папка ищет `llama-server.exe`; для унифицированного `llama.exe` подставляется подкоманда `serve` |
| `--llama-tag TAG` | тег сборки llama.cpp (например `b7075`) | действует только при свежей установке; при найденном бинарнике не влияет |
| `--no-start` | сервер не запускать | работает: при неготовом/чужом сервере логирует состояние и возвращает `ok` (`setup.py:phase_server`); при чужой модели на порту — `fail` (`setup.py:phase_server`) |
| `--smoke` | один реальный раунд в контейнере + проверка изоляции LLM | деплоит `worlds/setup_smoke`, поднимает compose через `run.py`, проверяет `gen`+`tool` в логе и что из контейнера без токена приходит 401 (`setup.py:phase_smoke`, `probe_container_llm`); под `--check` не запускается |
| `--color auto\|always\|never` | ANSI-цвета | `auto` = только терминал; `NO_COLOR` выключает |

Флагов `--deep`/`--yes` нет. Единственное расширение после заморозки — `--smoke` (этап C, проверка изоляции); docstring `setup.py` приведён в соответствие с `parse_args`.

**Коды выхода** (`setup.py:main`):

| Код | Когда |
|---|---|
| `0` | обычный прогон: все фазы `ok`/`fixed`, предупреждений нет |
| `1` | обычный прогон: есть `fail`; `--check`: есть `fail` **или** `todo` |
| `2` | обычный прогон: есть предупреждения (`warn`) и нет `fail`. Неизвестный флаг завершает argparse тоже с кодом 2 — это не «предупреждения» |
| `130` | Ctrl+C или EOF при ответе на вопрос (`setup.py:ask`); вне вопросов KeyboardInterrupt не перехватывается |

---

## 4. `setup.json`

Единственный владелец машинных полей; проектные поля — в `cfg.json`. Пишет только `setup.py`,
рантайм читает; пересечения полей нет, склейка — `scripts/runner.py:load_cfg`
(`scripts/runner.py:load_cfg`).

- `_version = 3` (`CACHE_VERSION`, `setup.py:CACHE_VERSION`). Несовпадение версии очищает кеш в памяти, но файл
  не перезаписывается до первого `save` (`setup.py:Cache`).
- Запись атомарная: `setup.json.tmp` + `os.replace`, без `fsync` (`setup.py:Cache`), после каждой
  фазы обычного прогона — сохраняется всё, что фаза успела положить в кеш, даже если она упала
  (`setup.py:main`).
- Схема выводится из кода, а не из рукописного списка: полный состав — все `cache.set(...)` в
  `setup.py`; число ключей меняется от фазы к фазе и намеренно не фиксируется здесь.
- `setup.json` целиком копируется в каталог мира (строка `setup.json` в `manifest.json`), поэтому
  у мира есть своя копия машинного кеша. Владелец этой копии — `setup.py` мира: именно он обновляет
  её при до-провижне (`cd <мир> && python setup.py`), а `run.py` читает кеш своего каталога.

| Группа | Ключи (все, что пишет код) |
|---|---|
| python | `python`, `venv`, `venv_unusable` |
| docker | `docker`, `docker_desktop`, `docker_autostart_ok`, `compose_version`, `image` |
| llama | `llama_exe`, `llama_subcmd`, `llama_exe_stamp`, `llama_flags`, `llama_version`, `llama_version_full`, `llama_help_hash`, `llama_tag`, `llama_cuda`, `gpu_name`, `vram_free_mib`, `vram_total_mib`, `ram_total_mib` |
| model | `model_path`, `model_size_mib`, `model_arch`, `model_ctx_train`, `model_has_template`, `model_fingerprint`, `model_sha256`, `model_repo` |
| port | `port` |
| context | `ctx` |
| server | `server_pid`, `server_started_at`, `server_cmd` |
| sec | `api_key`, `api_auth`, `api_auth_unverified` |
| smoke | `smoke_level`, `smoke_at` |
| переопределения | `device` (только `--device`); остальные флаги пишут ключи из групп выше |
| служебный | `_version` |

**Кто читает:** `port` и `api_key` — лаунчер `run.py` (через env `LLM_SANDBOX_LLM_PORT` /
`LLM_SANDBOX_API_KEY` их читает `scripts/runner.py:load_cfg`; `cfg.json.llm` остаётся фолбэком для
мира без `setup.json`). Остальные ключи читает только `setup.py`.

**Write-only ключи (11):** `gpu_name`, `llama_cuda`, `llama_help_hash`, `llama_version_full`,
`model_ctx_train`, `model_fingerprint`, `model_has_template`, `model_repo`, `model_sha256`,
`server_started_at`, `vram_total_mib`; `server_cmd` — фактически write-only (читается только самим
setup при переиспользовании сервера, `setup.py:phase_server`). Ключ `server_cmd` при переиспользовании
записывается как `""`, если его не было (`setup.py:phase_server`).

---

## 5. Порядок фаз и зависимости

```
python → docker → llama → model → port → context → server → smoke → report
```

**`BLOCKED_BY`** (`setup.py:BLOCKED_BY`): `model←llama`, `port←llama,model`, `context←model`,
`server←llama,model,port,context`, `smoke←docker`. Блокирующие статусы — `fail`,`skip`; для
`context`,`server`,`smoke` (`TODO_BLOCKS`, `setup.py:TODO_BLOCKS`) ещё и `todo`.

- **`report`** не блокируется никем и всегда возвращает `ok`; показывает чужие `skip`.
- **Падение фазы** (или исключение, перехваченное `main`, `setup.py:main`) → `fail` → зависимые
  получают `skip`; причина видна в `logs/setup.log`.
- **`--check`** проходит по тому же графу, но `todo` блокирует только `context`,`server`,`smoke`
  (`TODO_BLOCKS`): `docker→todo` даёт `smoke skip`, `llama→todo`/`model→todo` — `context/server skip`,
  а `model` и `port` при `todo` у зависимостей всё равно проверяются (поэтому диагностика на чистой
  машине не прячет их за каскадом).
- **Исключение** — `python` не входит ни в один `BLOCKED_BY`; его падение не останавливает
  docker/llama/model.

**Идемпотентность: что проверяется, когда спрашивает, что чинит.**

| Фаза | Что проверяется | Когда спрашивает | Что чинит |
|---|---|---|---|
| python | кешированный python существует и запускается; venv-python работает; запись в `worlds/`; `requirements.txt` | никогда (winget-установка Python — без вопроса) | сбрасывает кешированный python, если он перестал запускаться; ставит Python через winget; создаёт/пересоздаёт venv; помечает `venv_unusable`; ставит requirements |
| docker | путь `*.exe`; `docker version --format {{.Server.Version}}` → `up/denied/down`; compose v2; `docker image inspect ubuntu:22.04` | установка Docker (`y/n`), автозапуск (один раз, согласие кешируется), pull образа (`y/n`) | ставит Docker Desktop; запускает Desktop и ждёт демон до 300 с; качает образ |
| llama | `llama_exe` существует; отпечаток `stamp(exe)+llama_flags`; `--version`, `--help`; наличие GPU/VRAM | установка CUDA-сборки (`y/n`) | скачивает/распаковывает сборку; при провале сбрасывает `llama_exe/subcmd/stamp/flags` |
| model | `model_path` существует и это GGUF; иначе таблица локальных (имя, размер, arch, вердикты влезания) | модель (номер/путь/имя, без дефолта), квант, скачивание с HF (дефолт `n`) | сохраняет запись модели; качает файл с Range-докачкой и `sha256` |
| port | `1024..65535`, не в диапазонах winnat/Hyper-V, `bind 127.0.0.1`; либо `/health` на порту | номер порта, если валидного кеша нет | подбирает свободный порт; переиспользует порт живого сервера с нашей моделью (только при пустом кеше) |
| context | живой сервер с нашей моделью → `n_ctx` из `/props`; иначе `plan_context` по GGUF+VRAM | контекст, если кешированный больше не влезает/нет | ставит `ctx`; при `--ctx` — значение флага |
| server | `/health` + совпадение модели (`/props`, фолбэк `/v1/models`) | рестарт сервера на занятом порту, если модель другая (чужой процесс не убивается) | запускает сервер, ждёт `/health`; пишет PID/время/команду |
| smoke | `docker compose config -q` | никогда | ничего |
| report | всегда | никогда | пишет `logs/report.txt` |

---

### 5.1 Сервер и изоляция LLM

`phase_server` генерирует токен (`setup.py:secrets`, 32 hex-символа) или восстанавливает его
из командной строки уже запущенного сервера (потеря `setup.json` не должна поднимать второй
сервер и не должна оставлять VRAM занятой). Токен уходит в `build_server_cmd` как `--api-key`,
маскируется в `logs/setup.log`, `setup.json:server_cmd` и выводе (`mask_cmd`,
`mask_server_cmd`). После запуска `server_auth_state` проверяет: без токена сервер обязан
отвечать 401; открытый сервер — предупреждение `ISOLATION`, потому что Docker Desktop
пробрасывает `host.docker.internal` на loopback хоста. Мир получает токен от `run.py` через
`LLM_SANDBOX_API_KEY` (живой `setup.json` важнее копии в мире).

## 6. Контракт вывода (UX)

**Шаг.** Перед каждой фазой: пустая строка, линейка `── N/9 · имя ──` (дополнена `─` до 64 символов,
`setup.py:banner`) и строка назначения из `STEP_INFO` (`setup.py:STEP_INFO`) приглушённым цветом.
Пример: `── 4/9 · model ───────────────────────────────────────────────────────`.
Назначение smoke в `STEP_INFO` — «checks that docker compose accepts the world config» — совпадает
с фазой (проверяется только compose config).

**Статусы в консоли — словами** (`RESULT_TEXT`, `setup.py:RESULT_TEXT`); коды — внутренние значения
возврата фаз:

| Внутренний код | Что видит человек |
|---|---|
| `ok` | `works` |
| `fixed` | `configured` |
| `todo` | `will ask on a run` |
| `fail` | `failed` |
| `skip` | `skipped` |

Коды статусов **нигде не персистятся**: в `setup.json` их нет, в `logs/setup.log` и `logs/report.txt`
попадают английские слова, а не коды.

**Вопрос** (`ask`, `setup.py:ask`): заголовок `? <вопрос>`, ниже варианты и что каждый делает,
затем одна строка `default - <значение>` (или `default - none, an answer is required`), приглашение
`> `. У `ask` без дефолта три пустых ответа подряд → возвращает пустую строку (фаза сама решает:
модель → `fail`). `ask_choice` переспрашивает до трёх раз, после чего **молча возвращает дефолт**
(дефект §11). Ctrl+C/EOF в вопросе → выход 130.

```
? Model to run
  number - a model from the table above (no download)
  path   - your own .gguf file
  name   - search on HuggingFace; sharded files are skipped
  default - none, an answer is required
>
```

**Два канала.** Консоль — гид: вопросы, таблицы, вердикты, итог. `logs/setup.log` — техническая
хроника: `log()` печатает строку и дублирует её в файл с датой (`setup.py:log`); файл растёт без
ротации. Таблицы и вопросы в лог не попадают. `logs/llama-server.log` — stdout/stderr сервера.

**Таблицы.** `render_table`/`show_table` выравнивают колонки глобально (`setup.py:render_table`); длинные
пути выводятся отдельной таблицей «paths», чтобы не растягивать основную (фаза `model`).

**Итоговый отчёт** (`phase_report`, `setup.py:phase_report`): таблица `component | state | value`
(слова-статусы), блок VRAM «свободно/всего, занято» (список процессов-держателей печатает фаза
`model` через `show_vram`), URL/PID сервера и команда остановки, блок `next:` с
`python deploy.py <name>` и `cd <world> && python run.py`, число предупреждений. `logs/report.txt` пишется всегда, включая `--check`.
«Что изменилось» читается по словам `configured` и значениям таблицы; отдельного блока «что
осталось» нет — вместо него число предупреждений, а «что дальше» — блок `next:`. Строка smoke
показывает `compose only` только если фаза действительно отработала; строка server показывает
`pid N` лишь пока сервер отвечает на `/health` (иначе `pid N (not responding)`).

---

## 7. Внешние ресурсы

Всё скачанное — внутри проекта, в `resources/` (`setup.py:RESOURCES_DIR`), целиком в `.gitignore`; корень
репозитория остаётся чистым (код, тесты, доки, конфиги, `venv/`, `logs/`).

| Ресурс | Путь | Политика |
|---|---|---|
| llama.cpp | `resources/llama.cpp/` (`TOOLS_DIR`) | переносимая CUDA-сборка: zip + `cudart`, распаковка на месте; **не системная установка** — PATH, реестр, меню «Пуск» не трогаются; корневые `llama.cpp/` и `models/` не используются и в `.gitignore` не входят |
| модели | `resources/models/` (`MODELS_DIR`) | скачанные GGUF; старые модели не удаляются при смене модели |
| ollama-блобы | `~/.ollama/models/` | читаются как источник готовых GGUF (manifest → blob); ничего не копируется |
| venv | `venv/` | создаётся в репозитории; gitignored |
| логи | `logs/` | `setup.log` (append), `report.txt` (перезапись), `llama-server.log` (append) |

Каталог `resources/` в `.gitignore` вместе с `setup.json`, `logs/`, `venv/`, `tests/.work/`.

**Откуда берётся модель** (фаза `model`): локальный `.gguf` в `resources/models/` (пропускаются
`mmproj-*`), Ollama-блоб, либо поиск/скачивание на HuggingFace. Шардированные GGUF (`-NNNNN-of-NNNNN`)
не поддерживаются — ошибка с предложением однофайлового кванта (`setup.py:hf_quants`,
`setup.py:_model_from_hf`).

**Скачивание.** С подтверждением; докачка через `Range` (незавершённый файл остаётся `.part` и
продолжается при следующем запуске, `setup.py:download_to`); заголовок GGUF читается частично (128 КиБ
через `Range`) до скачивания — у трёх самых лёгких квантов (`hf_peek_meta`, `setup.py:hf_peek_meta`).
Целостность: структурная (zip/GGUF magic) и `sha256` модели из LFS-метаданных HF (`setup.py:download_hf`),
плюс сверка размера ±1 MiB.

**GitHub и зеркала.** `api.github.com`/`github.com` ходят напрямую, затем через зеркала
`GH_MIRRORS` (`v4.gh-proxy.org`, `gh-proxy.com`, `ghfast.top`, `ghproxy.net`, `gh.llkk.cc`,
`gh.ddlc.top`, `setup.py`). При ошибке цепочки сертификатов кандидат повторяется без проверки
TLS — предупреждение в лог выводится один раз за прогон (`_unverified_ctx`, `setup.py:_unverified_ctx`).
Если API недоступен — закреплённая сборка `PINNED_LLAMA_TAG = b7075` (`setup.py:PINNED_LLAMA_TAG`), имена ассетов
по шаблону. CUDA-сборка выбирается под версию драйвера из `nvidia-smi`, чтобы драйвер её принял
(`pick_llama_assets`, `setup.py:pick_llama_assets`).

---

## 8. Использование

### 8.1 Чистая машина

Заранее нужно: Windows 10/11 x64, NVIDIA-карта с драйвером, интернет, и **запускаемый Python** —
скрипт стартует на нём (если интерпретатор старше 3.10, setup поставит `Python.Python.3.12` через
winget, но запустить `setup.py` всё равно нужно существующим Python). Git Bash не требуется: всё
делается средствами Python (`subprocess`, `http.client`, stdlib).

```powershell
git clone <repo> llm_sandbox
cd llm_sandbox
python setup.py --check     # диагностика: ничего не ставит и не качает
python setup.py --smoke    # + один раунд в контейнере и проверка изоляции (401)
python setup.py             # установка: спрашивает недостающее
```

Ожидаемый `--check` на чистой машине с чистым клоном (нет venv, Docker, llama.cpp и модели):
`python will ask on a run` (`todo`: venv создастся при обычном запуске), `docker/llama/model
will ask on a run`, `port works`, `context/server/smoke skipped`,
итог `--check: broken 0, not configured 4, skipped 3`, exit 1 (потому что есть `todo`).
Это нормальное состояние неготовой машины, а не сломанный клон.

Что произойдёт при обычном запуске:

1. `python` — создаст `venv/`, проверит запись в `worlds/`; при отсутствии Python 3.10+ поставит
   его через winget (UAC может показать Windows).
2. `docker` — если CLI нет, спросит и поставит Docker Desktop через winget; если демон не запущен,
   с согласия поднимет Desktop и подождёт до 300 с (первый старт WSL2/лицензия требует ручных
   подтверждений); проверит compose v2 и при согласии скачает `ubuntu:22.04` (~30 MiB).
3. `llama` — без сборки проверит NVIDIA-драйвер и спросит установку CUDA-сборки (~730 MiB); скачает
   через зеркала, распакует в `resources/llama.cpp`, потребует `--jinja`.
4. `model` — покажет локальные модели таблицей, попросит номер/путь/имя (без дефолта); для HF —
   покажет кванты и вердикт влезания, спросит скачивание (дефолт `n`), скачает с докачкой и `sha256`.
5. `port` — предложит свободный порт (обычно 8090), проверит диапазоны Hyper-V/winnat.
6. `context` — посчитает диапазон под свободную VRAM, предложит дефолт (обычно середину диапазона),
   спросит число.
7. `server` — соберёт команду из найденных флагов, запустит процесс, дождётся `/health`, покажет
   фактический `n_ctx`.
8. `smoke` — `docker compose config -q`.
9. `report` — итоговая таблица и `logs/report.txt`.

### 8.2 Тёплая машина

```powershell
python setup.py
```

Ожидаемо: ни одного вопроса, всё берётся из `setup.json`; сервер с той же моделью переиспользуется
(вместе с контекстом из `/props`), второй не поднимается; секунды, exit 0 (или 2 при предупреждениях).
Спросить может: установку/автозапуск Docker (если согласие не кешировано), исчезнувшую модель,
контекст, который перестал влезать, чужой процесс на порту.

### 8.3 Полезные команды

```powershell
python setup.py                          # установка/проверка, вопросы только о недостающем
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
- полное скачивание модели с HuggingFace и проверка `sha256` (живьём проверен только заголовок по Range);
- машина без Python 3.10+ и без Docker «с нуля»;
- поведение после перезагрузки: сервер мёртв, порт свободен, контекст из кеша, автозапуск Docker;
- отказ/рестарт при чужом сервере на порту и проверка владения процессом (`is_our_llama`).

---

## 9. Типовые проблемы

| Симптом | Причина | Что делать |
|---|---|---|
| `Docker is running, but its pipe is not reachable` | нет прав на именованный канал | добавить пользователя в группу `docker-users` (`net localgroup docker-users`), перелогиниться; не запускать Docker Desktop «от администратора», если консоль обычная; в песочнице канал может блокироваться |
| `daemon did not come up within 300s` | первый старт: обновление WSL2 или лицензия | дощёлкать диалоги Docker Desktop и перезапустить setup; автозапуск повторно спросит только при отсутствии согласия |
| `no NVIDIA GPU found` | нет `nvidia-smi`/драйвера | поставить драйвер NVIDIA; AMD и CPU не поддерживаются |
| `this build has no --jinja` | старая сборка llama.cpp | обновить сборку: удалить `resources/llama.cpp` и запустить setup, либо `--llama <путь>`/`--llama-tag` на свежей установке |
| ошибка TLS на `api.github.com` | провайдер режет цепочку сертификатов | setup сам идёт через зеркала, затем fallback без проверки TLS с предупреждением; при полностью закрытом GitHub — `--llama <путь>` |
| `the model does not fit` / `~N MiB of VRAM short` | VRAM занята браузером/играми или квант велик | закрыть лишнее, `--ctx` поменьше, квант меньше; в отчёте смотреть строку `VRAM: … (N MiB in use)` |
| сервер падает с OOM при старте | контекст больше, чем выдержала карта | `--ctx` поменьше; setup покажет хвост `logs/llama-server.log` |
| `venv has reduced integrity` | папка проекта помечена Low (песочница) | миры пойдут системным Python; для полноценного venv: `icacls <путь> /setintegritylevel (OI)(CI)Medium`, удалить `venv`, `python setup.py --reset` |
| порт занят/зарезервирован | диапазон Hyper-V/winnat после старта Docker | setup подберёт другой порт или `--port`; **не** останавливать winnat (сломает NAT Docker) |
| `cached docker is not an exe` | `shutil.which` нашёл bash-обёртку вместо `docker.exe` | setup уже переищет путь с приоритетом `.exe` (`which_exe`); если не помогло — починить PATH/переустановить Docker Desktop |
| `setup.json names a model, but the file is missing or not GGUF` | модель перенесли/удалили | setup попросит выбрать модель заново; можно сразу `--model <путь>` |
| `sha256 mismatch` / `size mismatch` при скачивании HF | битая докачка/неверный файл | `.part` удаляется, повторный запуск скачивает заново; проверить место на диске |
| `the server did not answer within 180s` | сборка/драйвер/DLL/VRAM | смотреть `logs/llama-server.log`; setup печатает подсказку по хвосту лога (OOM, DLL, неизвестный флаг) |

---

## 10. Тесты

Три файла, запускаются напрямую (без pytest); сеть и Docker не нужны, но `test_setup.py` реально
обращается к `nvidia-smi`, `netsh` и Ollama-блобу, если он есть на машине. Проверки печатают
`[ok]`/`[FAIL]`; при провале — ненулевой код выхода. Фиксированных чисел проверок нет (они меняются).

```powershell
python tests\test_setup.py
python tests\test_setup_flows.py
python tests\test_setup_scenarios.py
```

| Команда | Что покрывает |
|---|---|
| `test_setup.py` | чистые функции: GGUF-парсер на реальном Ollama-блобе (если он есть на машине), формула KV/контекста и вердикты влезания, порты и диапазоны netsh, зеркала GitHub, выбор CUDA-ассета под драйвер, парсинг `--help`, сборка команды сервера, нормализация путей, RAM/VRAM |
| `test_setup_flows.py` | поведение: `ask`/`ask_choice` (включая EOF → 130), флаги (`--port` без вопроса, `--model`, `--device`), переиспользование сервера, первый запуск модели/контекста, состояния Docker (`up/denied/down`), согласие на winget-установку, `world_python`, сброс кеша по версии, порядок фаз и коды выхода `main` |
| `test_setup_scenarios.py` | сквозные сценарии с моками внешнего мира, 4 случая: чистая машина, тёплая машина, `--check`, провал скачивания llama.cpp (зависимые фазы не спрашивают и не скачивают) |

Мокается всё внешнее: `run`/subprocess, `docker_state`, `find_docker`/`install_docker_desktop`,
`find_llama`/`install_llama`, `local_models`, `ask`/`ask_choice`, `launch_server`, `server_health`,
`http_get_json`, `gguf_meta`, `port_state`, `nvidia-smi`. Рабочие папки — `tests/.work/<pid>/`
(в `.gitignore`); `test_setup_flows.py` и `test_setup_scenarios.py` перенаправляют логи в рабочую
папку, а `test_setup.py` пишет через `log()` в корневой `logs/setup.log` (файл gitignored).

Живым прогоном проверяется то, что моками не заменить: реальные winget/UAC/WSL2, скачивание и запуск
CUDA-сборки, полная загрузка модели с HF и `sha256`, первый запуск на чистой машине, поведение после
перезагрузки, реальные `docker compose up`/`docker exec` (это уже рантайм, не setup).

---

## 11. Исправлено и что осталось

### 11.1 Исправлено в рефакторинге 2026-12-03

| Уровень | Что было | Как теперь |
|---|---|---|
| P0 | `phase_context` падал `KeyError: overhead_mib` на ветке «модель не влезает» | `plan_context` возвращает `overhead_mib`; печатается «~N MiB не хватает», ветка покрыта тестом |
| P0 | `--check` удалял сломанный `venv/` | в `--check` ничего не удаляется; статус `todo` |
| P0 | `--check` мог запустить реальный сервер при `/health` 503 | `--check` возвращает `fail` до сборки команды; сервер не запускается |
| P0 | `--check` давал `python fail` на чистом клоне без venv | отсутствующий/сломанный venv — `todo`; настоящий `fail` только если нет Python 3.10+ |
| P0 | `--model <имя>` игнорировался при валидной модели в кеше | явный `--model` перекрывает кеш и уходит в поиск на HF |
| P0 | `is_our_llama` мог убить чужой процесс при нечитаемой командной строке | владение = образ llama **и** командная строка содержит порт; иначе отказ |
| P1 | `launch_server` оставлял сироту при таймауте `/health` | процесс завершается, ключи `server_*` сбрасываются |
| P1 | GGUF-парсер не сдвигал поток на массиве длиннее 1024 | поток сдвигается всегда |
| P1 | `_store_model` наследовал `model_sha256`/`model_repo` прошлой модели | при локальном GGUF устаревшие ключи удаляются |
| P1 | `_PHASE_STATUS`/`_WARNINGS` не сбрасывались между вызовами `main()` | сброс в начале `main` |
| P1 | `--llama llama.exe` терял подкоманду `serve`; `--device` не проверялся | подставляется `serve`; без флага `--device` в сборке — предупреждение и игнор |
| P1 | отчёт печатал `componentstate`, `compose only` при skip и протухший pid | ширина колонок исправлена; smoke — только при реальной проверке; pid — только пока сервер отвечает |
| P1 | дубли и мёртвый код | HTTP-fallback и GPU-снимок сведены, docker-пути — одна константа; удалены `world_python`/`system_python`, `compose_env`/`world_env`, `CFG_JSON`, `kv_bytes_per_token`, `if False`; docstring без `--deep` |

### 11.2 Осталось (P1)

| Область | Дефект | Где |
|---|---|---|
| CLI | `--llama-tag` действует только при свежей установке | `setup.py:install_llama`, `setup.py:apply_overrides` |
| Вопросы | `ask_choice` после трёх неудачных попыток молча возвращает дефолт → возможное автосогласие (дефолт установки часто `y`) | `setup.py:ask_choice` |
| Кеш | 11 write-only ключей (см. §4); несовпадение `_version` очищает кеш только в памяти | `setup.py:Cache` |
| Контекст | `plan_context`-фактор `layer_bytes` умножает `(k+v)` на 2.0 дважды (эффективно 4 байта/элемент); не «чинить» без отдельного замера — заморожено | `setup.py:kv_profile` |
| Граф | `python` не входит в зависимости, хотя без него не работают остальные фазы | `setup.py:BLOCKED_BY` |
| Отчёт | таблица отчёта по-прежнему собирается вручную (не через `render_table`); прогресс-рендереров несколько | `setup.py:phase_report`, `setup.py:Progress` |

---

## 12. Заморозка

Решения, зафиксированные на 2026-12-03 (менять только осознанно, отдельным коммитом):

| Вопрос | Решение |
|---|---|
| Конфиги | `cfg.json` — проект (git), `setup.json` — машина (gitignore); пересечения полей нет, склейка в рантайме (`scripts/runner.py:load_cfg`) |
| Ресурсы | всё скачанное — в `resources/` (`llama.cpp/`, `models/`), целиком в `.gitignore`; корень чистый; корневые `llama.cpp/`/`models/` не используются |
| Статусы | в консоли и логах — словами (`works/configured/will ask on a run/failed/skipped`); коды внутренние и не персистятся |
| Смоук | только L0 `docker compose config`; setup не запускает мир |
| Флаги проверок | тихого режима и проверок работы LLM нет: setup доводит до `/health`, дальше `deploy.py` + `run.py` |
| llama.cpp | переносимая zip-сборка, не системная установка: PATH, реестр, меню «Пуск» не трогаются |
| Модель | шардированные GGUF не поддерживаем; выбор всегда за человеком |
| Не влезает | модель не влезает → явное предупреждение с цифрами; VRAM занята → ошибка с подсказкой, сколько освободить |
| Reasoning | гасится серверным флагом (`--reasoning-budget 0`, альтернатива `--reasoning off`), если сборка его знает |
| Порт/контекст | живут в `setup.json`; рантайм читает оттуда `port`, `cfg.json.llm` — фолбэк |
| Совместимость | старые модели не удаляются; смена модели не трогает скачанное |

**Осталось непроверенным (живой прогон):**

- [ ] установка Python и Docker Desktop через winget с UAC, первый старт WSL2;
- [ ] скачивание CUDA-сборки llama.cpp через зеркало и запуск на конкретном драйвере;
- [ ] полное скачивание модели с HuggingFace и проверка `sha256` (живьём проверен только заголовок);
- [ ] чистая машина без Python 3.10+ и без Docker;
- [ ] поведение после перезагрузки: сервер мёртв, порт свободен, контекст из кеша;
- [ ] отказ/рестарт при чужом сервере на порту (живой прогон);
- [ ] `--check` на чистом клоне: все `todo`, exit 1, файлы не создаются (после фикса проверено тестом, живьём — на второй машине).

---

**Исключения 2026-12-04.** (1) `--smoke` — один реальный раунд + проверка изоляции LLM.
(2) Пайплайн: `setup.py` добавлен в `manifest.json` и документирован как установщик текущего
каталога-мира; `phase_smoke` выставляет `LLM_SANDBOX_NO_SETUP=1`, чтобы `run.py` в smoke-мире не
запускал установщик повторно. Остальные изменения установщика по-прежнему требуют отдельного
решения и обновления этого документа.

## 13. Ссылки

- [state.md](state.md) — текущее состояние рантайма: мир, модули, измерения, известные ограничения.
- [architecture.md](architecture.md) — замысел: зачем проект, мир, целевой API; setup здесь не описан.
- [roadmap.md](roadmap.md) — что дальше, включая отдельный коммит исправлений setup по §11.
