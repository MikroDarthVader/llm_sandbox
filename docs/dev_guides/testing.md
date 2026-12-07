# Тестирование

Тесты проекта — офлайн-скрипты на stdlib: без pytest, без Docker, без сети и без LLM.
Они проверяют контракты модулей и поведение на фейках; живой стек проверяется отдельным
ручным протоколом (§5). Документация проекта: [`../README.md`](../README.md),
[`../state.md`](../state.md), [`../setup.md`](../setup.md).

---

## 1. Принципы

- **Тест — контракт, а не зеркало реализации.** Наборы пишутся по `docs/state.md`,
  `docs/architecture.md` и интерфейсам модулей, а не по внутренностям. Независимый автор
  тестов находит расхождения (так были найдены 4 бага в `gov.py`).
- **Никаких ослаблений.** Если тест падает — сначала выясняем, виноват код или контракт;
  «подкрутить ассерт» нельзя.
- **Детерминизм.** Никаких `sleep` без нужды, зависимости от реальных часов и порядка
  файловой системы; где нужно — фейковые часы/лог/агенты.
- **Offline.** Сеть, Docker, GPU и llama-server в автотестах запрещены; HTTP и контейнеры
  заменяются фейками (`FakeHTTPConnection`, `mock.patch("llm.http.client.HTTPConnection")`).
  Исключение — `tests/test_setup.py`: он делает реальные локальные пробы (`nvidia-smi`,
  `netsh`, Ollama-блоб), потому что проверяет сам детектор окружения. Это исключение, а не
  норма для новых наборов.
- **Зелёный перед коммитом.** Применимые наборы ниже должны завершаться кодом 0; если они не
  запускались, это явно говорится в отчёте/коммите.

## 2. Наборы

| Набор | Что проверяет |
|---|---|
| `tests/test_setup.py` | чистые функции `setup.py`: GGUF, контекст, порты, зеркала, сборка команды сервера, `--api-key`/маскирование, auth-пробы, изоляция контейнера, кеш/BOM, `is_our_llama`, venv-пробы |
| `tests/test_setup_flows.py` | поведение `setup.py` с моками: диалоги, флаги, переиспользование/восстановление ключа, docker-ветки, порядок фаз, `--smoke`-ветки, отчёт smoke L0/L1, коды выхода |
| `tests/test_setup_scenarios.py` | сценарии «чистая/тёплая машина», каскад блокировок фаз, `--check` |
| `tests/test_runtime.py` | `core`/`round`/`agents`/`llm`/`memory`/`tools`/`runner`/`context` + интеграция: реестр тулзов, `_meta` после тулкола, лимит bash = остаток хода, инициатор хода и повтор после пустого ответа, чаты, голоса, бюджеты раунда, api-key заголовок, 401-подсказка, событие reasoning, worlds/lock |
| `tests/test_worlds.py` | `scripts/worlds.py`, `deploy.py`, `run.py`: manifest, имена, атомарный деплой, cwd-only запуск, lock, машинный конфиг, keyless-проба открытого сервера (E4) |
| `tests/test_social.py` | контракт чатов: создание/список/чтение/отправка/поиск/выход, приватность, лимиты, уведомления |
| `tests/test_gov.py` | бюджетные голоса (формулы), proposals: окно, кворум, большинство с авто-`yes`, применение, доставки |
| `tests/test_compose.py` | статический аудит `docker-compose.yml`: `cap_drop ALL`, разрешённые `cap_add`, `no-new-privileges`, отсутствие escape-путей, bind-mount `world_state/fs` |

Запуск из корня репозитория:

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

Каждый набор печатает `[ok  ]`/`[FAIL]`, в конце — итог; при падении — код 1 и список
проваленных проверок. Точное число проверок не документируется: оно меняется, важны
команды запуска и покрытие.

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
- `workdir(name=None)` — свежий каталог под `.test_tmp_<pid>` внутри репозитория,
  автоматически удаляется на выходе (atexit);- `quiet()` — подавить stdout/stderr для «шумного» кода;
- `chdir(path)` — временная смена cwd;
- `FakeLog` — логгер, записывающий события (`round_start`, `turn_start`, `gov`, …);
- `FakeAgent` — минимальный агент планировщика с часами/падением/sleep.

**Почему `.test_tmp_<pid>`, а не `%TEMP%`:** каталог, созданный `tempfile.mkdtemp`, может
получить DACL, запрещающий запись песочному процессу; тогда sqlite падает с `unable to
open database file`. `testkit.workdir()` создаёт каталог через `Path.mkdir` внутри
репозитория, что работает и изолируется `.gitignore`. Наборы `setup.py` используют
`tests/.work/` — он тоже в `.gitignore`, но, в отличие от `testkit.workdir`, **не удаляется**
после прогона; это известная гигиеническая задача, а не пример для новых наборов.

## 4. Как писать новый набор

1. `tests/test_<area>.py`, в начале — bootstrap `sys.path` на `tests/`, затем
   `from testkit import ...`.
2. Импорт тестируемого модуля: для `setup.py` — через `importlib`
   (`spec_from_file_location`), для `scripts/*` — `sys.path.insert(0, REPO/"scripts")`.
3. Все state-каталоги — `workdir()`; функции, пишущие состояние (`run_round`, `deploy.main`),
   получают `state_dir=str(workdir())` или `mock.patch.object(module, "ROOT", fake_repo)`,
   чтобы не трогать `world_state/` и `worlds/` репозитория.
4. Фейки — локальные, если специфичны (SSE, compose), общие — в `testkit`.
5. Никаких сетевых/докер-вызовов, никаких `print` без `check`.
6. Убедиться, что в конце `finish("... checks")` и набор выходит с кодом 0.
7. Обновить список наборов в этом файле и, если контракт новый, `docs/state.md`.

## 5. Живой протокол (ручной, Docker + LLM)

Автотесты не поднимают контейнер и модель; живой прогон — отдельный шаг, его делает человек
или агент с полным доступом. Если Docker/LLM нет, полный раунд можно прогнать на фейках:
`tests/test_runtime.py` собирает `FakeAgent`/`FakeLog`; отдельного CLI-режима «фейковый мир»
пока нет.

1. **Стек:** `python setup.py` — фазы `python → docker → llama → model → port → context →
   server → smoke → report`. Установщик сам ставит Python/Docker/llama.cpp, скачивает модель,
   поднимает llama-server с `--api-key`. `--smoke` добавляет один реальный раунд в контейнере
   и диагностику изоляции: без токена из контейнера ожидается **HTTP 401** (Docker Desktop
   пробрасывает `host.docker.internal` на loopback хоста — без ключа агент обойдёт бюджет).
   Если приходит 2xx, это предупреждение `ISOLATION`, а не автоматический провал: изоляция —
   guardrail, не крепость (`working_notes.md` §4).
2. **Мир:** `python deploy.py` → `worlds/world_NNN` (наименьший свободный номер), `python deploy.py <name>`
   или `--to <name|путь>`; настройки — `worlds/<name>/cfg.json`; сообщение пользователя —
   `world_state/admin/broadcast.json` (legacy-путь) внутри мира. Источник снимка — текущий каталог, поэтому
   снять копию можно и с уже развёрнутого мира.
3. **Провижн и прогон:** `cd worlds/<name> && python setup.py` — копия настраивается под эту
   машину (ключ, порт, ctx); затем `python run.py` запускает **текущий каталог** (аргументов не
   принимает), поднимает compose и вызывает `scripts/runner.py`. Пропущенный setup не страшен:
   `run.py` напечатает `[env] …` и один раз запустит установщик сам.
   В консоли и `world_state/logs/log.jsonl` события `round_start/turn/gen/tool/gov/reasoning`.
4. **Проверить:**
   - `world_state/world.json` (раунд, статусы агентов),
   - `world_state/gov.json` (`budget_votes`, proposals, events),
   - `world_state/chats.db` (чаты/сообщения/участники),
   - `world_state/admin/inbox.jsonl` (legacy-путь; прошедшие user-requests),
   - отсутствие токена в `logs/` и `setup.json.server_cmd` (маскирование `***`),
   - изоляцию: `docker exec sbx-<мир> bash -c 'exec 3<>/dev/tcp/host.docker.internal/<port>; printf "GET /v1/models HTTP/1.0\r\n\r\n" >&3; head -1 <&3'`
     → `401` (или HTTP-пробник из `setup.py:probe_container_llm`); 2xx — увидеть
     предупреждение `ISOLATION` и зафиксировать как дефект/решение, а не молча игнорировать.
5. **SEC:** `docker inspect` — `CapDrop=["ALL"]`, ровно 9 add-back, `no-new-privileges`;
   `apt-get install -y curl` внутри контейнера проходит; `run_bash`-путь (`timeout -k 2`) работает.
6. **Resume:** увеличить `cfg.rounds`, повторить `run.py` — `[resume] world.json found`:
   состояние чатов/gov сохраняется; `run.lock` не остаётся.
7. **Уборка:** `docker rm -f sbx-*`; при необходимости остановить llama-server
   (`taskkill /PID <pid> /T /F` из `setup.json: server_pid`) и Docker Desktop.

Песочница DSH с режимом `workspace-write` запускает процессы с низкой целостностью:
Docker-канал и запись в `.git` при этом запрещены. Живые шаги требуют полного доступа;
обходить отказ нельзя — только эскалация или человек. Запрос на эскалацию — отдельный и
минимальный: только команды, которым действительно нужны полные права
([`../working_notes.md`](../working_notes.md) §2.7).

## 6. Что считается «проверенным»

- Код готов к коммиту, когда применимые офлайн-наборы зелёные и `py_compile` проходит по
  изменённым файлам. Если наборы не запускались (docs-only, среда без Docker/GPU), это
  сказано явно; слово «зелёные» без прогона не используется.
- Поведение, которое нельзя проверить офлайн (установки winget/CUDA, UAC, compose up, apt
  внутри контейнера, реальная модель), проверяется только живым протоколом; в `docs/state.md`
  это отмечается отдельно.
- Новый этап (LIFE/USER/…) не считается готовым без: кода, офлайн-тестов на контракт,
  обновлённого `manifest.json`, обновлённых `docs/` и зелёного прогона.
