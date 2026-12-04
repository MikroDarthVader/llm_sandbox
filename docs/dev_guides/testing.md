# Тестирование

Тесты проекта — офлайн-скрипты на stdlib: без pytest, без Docker, без сети и
без LLM. Они проверяют контракты модулей и поведение на фейках; живой стек
проверяется отдельным ручным протоколом (§5).

---

## 1. Принципы

- **Тест — контракт, а не зеркало реализации.** Наборы писались (и пишутся) по
  `docs/design.md` и интерфейсам, а не по внутренностям; независимый автор
  тестов находит расхождения (так были найдены 4 бага в `gov.py`).
- **Никаких ослаблений.** Если тест падает — сначала выясняем, виноват код или
  контракт; «подкрутить ассерт» нельзя.
- **Детерминизм.** Никаких `sleep` без нужды, никакой зависимости от реальных
  часов; где нужно — фейковые часы/лог/агенты.
- **Offline.** Сеть, Docker, GPU и llama-server в автотестах запрещены; HTTP и
  контейнеры заменяются фейками (см. `test_runtime.py` — FakeHTTPConnection,
  SSE-строки).
- **Зелёный перед коммитом.** Все наборы ниже должны завершаться кодом 0.

## 2. Наборы

| Набор | Что проверяет |
|---|---|
| `tests/test_setup.py` | чистые функции `setup.py`: GGUF, контекст, порты, зеркала, сборка команды сервера, токен/маскирование, кеш |
| `tests/test_setup_flows.py` | поведение `setup.py` с моками: диалоги, флаги, переиспользование сервера, docker-ветки, порядок фаз, коды выхода, пробник изоляции |
| `tests/test_runtime.py` | `core`/`round`/`memory`/`tools`/`llm`/`runner` + интеграция подсистем (схемы тулзов, промпт, бюджеты, события) |
| `tests/test_worlds.py` | `deploy.py`/`run.py`: имена миров, атомарность, манифест, запуск по cwd/имени |
| `tests/test_social.py` | контракт чатов: создание/список/чтение/отправка/поиск/выход, приватность, лимиты, уведомления |
| `tests/test_gov.py` | бюджетные голоса (формулы), proposals: окно, кворум, большинство, применение, доставки |
| `tests/test_compose.py` | статический аудит `docker-compose.yml`: `cap_drop ALL`, разрешённые `cap_add`, `no-new-privileges`, отсутствие escape-путей |

Запуск:

```powershell
python tests\test_setup.py
python tests\test_setup_flows.py
python tests\test_runtime.py
python tests\test_worlds.py
python tests\test_social.py
python tests\test_gov.py
python tests\test_compose.py
```

Каждый набор печатает `[ok  ]`/`[FAIL]`, в конце — `all <label> passed (N
checks)`; при падении — код 1 и список имён проваленных проверок.

## 3. `tests/testkit.py`

Общий модуль, чтобы наборы не дублировали boilerplate:

```python
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
from testkit import check, finish, workdir, quiet, chdir, FakeLog, FakeAgent

check("social: create returns c1", result == {"chat_id": "c1"}, result)
finish("social checks")          # exit 1 при ошибках
```

- `check(name, condition, detail="")` — печать и учёт проверки;
- `finish(label="checks")` — итог и `SystemExit(1)` при падениях;
- `workdir(name=None)` — свежий каталог под `.test_tmp_<pid>`, автоматически
  удаляется на выходе (atexit);
- `quiet()` — подавить stdout/stderr для «шумного» кода;
- `chdir(path)` — временная смена cwd (тесты `load_cfg`, `deploy`/`run`);
- `FakeLog` — логгер, записывающий события (`round_start`, `turn`, `gov`, …);
- `FakeAgent` — минимальный агент планировщика с часами/падением/sleep.

**Почему `.test_tmp_<pid>`, а не `%TEMP%`:** в этом окружении каталог,
созданный `tempfile.mkdtemp`, может получить DACL, который запрещает запись
песочному процессу; тогда sqlite падает с `unable to open database file`.
`testkit.workdir()` создаёт каталог через `Path.mkdir` внутри репозитория, что
работает и изолируется `.gitignore`.

## 4. Как писать новый набор

1. `tests/test_<area>.py`, в начале — bootstrap `sys.path` на `tests/`, затем
   `from testkit import ...`.
2. Импорт тестируемого модуля: для `setup.py` — через `importlib`
   (`spec_from_file_location`), для `scripts/*` — `sys.path.insert(0, REPO/"scripts")`.
3. Все state-каталоги — `workdir()`; `run_round(...)` и подобные функции,
   пишущие состояние, получают `state_dir=str(workdir())`, чтобы не трогать
   `state/` репозитория.
4. Фейки — локальные, если специфичны (SSE, compose), общие — в `testkit`.
5. Никаких сетевых/докер-вызовов, никаких `print` без `check`.
6. Убедиться, что в конце `finish("... checks")` и `python tests\test_<area>.py`
   → exit 0.
7. Обновить список наборов в этом файле и (если набор проверяет новый контракт)
   `docs/diff01.md`/handoff.

## 5. Живой протокол (ручной, Docker + LLM)

Автотесты не поднимают контейнер и модель; живой прогон — отдельный шаг, его
делает человек или агент с полным доступом.

1. **Стек:** `python setup.py --deep --ctx <ctx>` — Docker Desktop
   автозапускается (согласие хранится в `setup.json: docker_autostart_ok`),
   llama-server поднимается с `--api-key`, L2-смоук должен показать
   `gen`+`tool` и **isolation holds (HTTP 401)**.
2. **Мир:** `python deploy.py <name>`; при необходимости — `worlds/<name>/cfg.json`
   (например, `rounds`, `gov.proposal_window_rounds`) и
   `state/admin/broadcast.json` для admin-сообщения раунда.
3. **Прогон:** `cd worlds/<name>; python run.py` — exit 0, в консоли и
   `state/log.jsonl` события `round_start/turn/gen/tool/gov`.
4. **Проверить:**
   - `state/world.json` (раунд, статусы агентов),
   - `state/gov.json` (`budget_votes`, proposals, events, spawn_queue),
   - `state/chats.db` (чаты/сообщения/участники),
   - `state/admin/inbox.jsonl` (прошедшие admin-proposals),
   - отсутствие токена в `logs/` (маскирование),
   - изоляцию: `docker exec <c> bash -c '</dev/tcp/host.docker.internal/8090'`
     без токена → 401 (или HTTP-пробник).
5. **SEC:** `docker inspect <c> --format '{{json .HostConfig.CapDrop}} ...'` —
   `["ALL"]`, ровно 9 add-back, `no-new-privileges`; `apt-get install -y curl`
   внутри контейнера проходит; `run_bash`-путь (`timeout -k 2`) работает.
6. **Resume:** увеличить `cfg.rounds`, повторить `run.py` — должно быть
   `[resume] world.json found: continuing after round N`, состояние чатов/gov
   сохраняется.
7. **Уборка:** `docker rm -f sbx-*`; при необходимости остановить llama-server
   (`taskkill /PID <pid> /T /F` из `setup.json: server_pid`) и Docker Desktop.

Песочница DSH с режимом `workspace-write` запускает процессы с низкой
целостностью: Docker-канал и запись в `.git` при этом запрещены. Живые шаги
требуют разового полного доступа; обходить отказ нельзя — только эскалация или
человек.

## 6. Что считается «проверенным»

- Код готов к коммиту, когда **все офлайн-наборы** зелёные и `py_compile`
  проходит по изменённым файлам.
- Поведение, которое нельзя проверить офлайн (установки winget/CUDA, UAC,
  compose up, apt внутри контейнера, реальная модель), проверяется только живым
  протоколом; в handoff это отмечается отдельно.
- Новый этап (LIFE/ADMIN/…) не считается готовым без: кода, офлайн-тестов на
  контракт, обновлённого `manifest.json`, обновлённых `docs/` и зелёного прогона.
