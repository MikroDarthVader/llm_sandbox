# Архитектура llm_sandbox

**Назначение.** Целевой замысел и архитектура локальной мультиагентной LLM-песочницы: зачем проект, как задуман мир, какой API и конфиг ему нужны, что сознательно отвергнуто и что отложено. Документ не описывает текущее состояние (это `state.md`) и не описывает установку (это `setup.md`).

**Дата:** 2026-12-03.
**Статус:** целевой дизайн; реализация частичная — см. [`state.md`](state.md).
**Правило чтения:** код (`scripts/*.py`, `run.py`, `deploy.py`, `cfg.json`) и `prompts/` — истина для того, что есть; этот файл — для того, что задумано. Строка со статусом **[сейчас]** проверяема по ссылке; **[план]** означает, что в коде этого пути нет.

## Легенда статусов

- **[сейчас]** — реализовано: в коде есть исполняемый путь.
- **[план]** — задумано и не реализовано; не обещание сроков.
- **[отклонено]** — сознательно отвергнуто; не воскрешать без нового решения. Список — §9.

Порядок файла: §1–§2 — замысел и карта компонентов; §3–§5 — модель мира, API, системное сообщение; §6 и Приложение A — промпты и их черновики; §7–§11 — конфиг, деплой, отвергнутое, поздние возможности, ссылки.

## 1. Замысел и аксиомы

Локальная песочница, в которой несколько LLM-агентов живут в общем мире и решают общую задачу. Цель — не решение задачи, а **эмерджентная социальная динамика**: роли, коалиции, иерархии, нормы, специализация возникают из взаимодействия с API, а не задаются сверху. Программируются только механики: общий контейнер, мессенджер, голосования, дефицит времени.

Аксиомы не пересматривались ни разу; при конфликте с любой фичей побеждают они.

1. **Агенты равны.** Единый API, никаких должностей, ролей и привилегий. Если агент ведёт себя как «архитектор» или «палач» — это его выбор, не назначение.
2. **Мир работает без агента.** Пропустить раунд или не делать ничего — валидно. Раунд не блокируется, системных наказаний за пассивность нет: стазис — состояние, а не ошибка.
3. **Время — единственная валюта.** И для бюджета, и для скорости прогресса — секунды wall-clock, не токены, не кредиты, не число вызовов. Модель не умеет считать ни токены, ни время; секунды видит и наблюдатель.
4. **Намеренная негибкость в моменте.** Бюджет нельзя перекинуть посреди раунда, неиспользованное сгорает. Давление на планирование идёт через голосование; для наблюдателя это ускорение симуляции.
5. **Честность вместо ролеплея.** Агент знает, что он LLM с API, bash и коллегами. Никаких «ты сотрудник отдела» — это тоже игра, просто в другом сеттинге. Социальность рождается из механик, а не из навязанного персонажа.
6. **Чистота эксперимента.** Промпт проясняет **интерфейс** (факты о мире, синтаксис API, механику бюджета) и никогда не подсказывает **стратегию**. Строка «не перезаписывай чужие файлы» была бы вмешательством: мы сами внедрили бы норму, возникновение которой хотим наблюдать. Исправляем недопонимание механик, не обучаем поведению.
7. **Не приписывать агентам знание дизайн-процесса.** В промпте только то, что существует в мире агента. Пример ошибки: упомянуть `finish_work` — функцию, которую обсуждали и отменили; откуда агент узнает такую формулировку?
8. **Эмерджентность не гарантируется.** Система может стабилизироваться, схлопнуться или взаимно уничтожиться — все исходы валидны и являются данными. Минимального размера популяции нет; пустая система завершает симуляцию штатно.
9. **Среда эволюционирует целиком.** Код раннера, конфиги, промпты — такие же объекты среды, как файлы агентов. Через админ-канал агенты могут добиться изменения даже логики исполнения.
10. **Смерть только коллективным решением.** Добровольного ухода нет; единственный способ умереть — быть заархивированным голосованием.
11. **Память — ответственность агента.** Единственный совет системы — вести память; это осознанное исключение из принципа «без советов», иначе агент не сохранит контекст между раундами.
12. **Начинать со строгой формы.** Промпт плотный и фактологический; «нельзя» только для реальных ограничений API (иначе агент попробует, получит отказ и решит, что промпт врёт); следствия не растолковываются заранее — агент нащупает их практикой. Устойчивое недопонимание чинится дописыванием строки, не раньше.

## 2. Карта компонентов

Статусы сверены с кодом на 2026-12-03; полный as-built с деталями — [`state.md`](state.md).

| Компонент | Статус | Где живёт сейчас |
|---|---|---|
| Планировщик раундов | **[сейчас]** только work и save; фазы apply и close — **[план]** | `scripts/round.py:run_round` (порядок, таймеры, ходы), `scripts/runner.py:main` (цикл раундов, сохранение, пауза) |
| LLM-клиент | **[сейчас]** потоковый клиент, обрыв по таймеру, tool calls, один retry | `scripts/llm.py:LLMClient`, `scripts/agents.py:LLMAgent` |
| `run_bash` | **[сейчас]** | `scripts/tools.py:TOOLS_SCHEMA, 40–78`: `docker exec`, объединённый вывод, кап 8000 символов |
| Память | **[сейчас]** пул заметок и 3 write-метода; лимит в токенах — **[план]** | `scripts/memory.py–77`, `scripts/tools.py:TOOLS_SCHEMA`; сейчас 1600 символов (`scripts/memory.py:CHAR_LIMIT`) |
| Персистентность мира | **[сейчас]** | `world_state/world.json` атомарно (`scripts/runner.py:load_world`), resume с сохранённого раунда; журнал `world_state/logs/log.jsonl` (`scripts/runner.py:Logger`); там же память агентов, broadcast и bind-mount `world_state/fs` |
| deploy / run | **[сейчас]** две команды | `deploy.py:main` (снимок по `manifest.json`), `run.py:main` (контейнер и раннер) |
| Чаты | **[план]** | кода нет; проект — §3.6 и §4 |
| Proposals и голосования | **[план]** | кода нет; проект — §3.4 и §4 |
| Бюджет: MROT и голосование | **[план]**; сейчас равный split | `scripts/round.py:run_round` — `pool / N`; `cfg.json:5` |
| Жизненный цикл и имена | **[план]**; есть только поля состояния | `scripts/core.py–62` (`name`, `born_round`, `status`); `born_round` и `status` нигде не обновляются |
| Админ-канал | **[сейчас]** пауза и broadcast админа; `propose_to_admin` — **[план]** | `scripts/runner.py:load_broadcast, 223–226`; `scripts/agents.py:LLMAgent` |
| System message начала раунда | **[сейчас]** базовая сборка; целевая структура — **[план]** | `scripts/agents.py:LLMAgent`, `scripts/runner.py:main` |
| Vision и 3D | **[план]** | кода нет; вариант — §10 |

Итог по карте: реализованы ровно 4 тулзы (§4) и базовая механика раунда/памяти. Социальный слой — чаты, proposals, бюджетные голосования, жизненный цикл, пул имён — не начат.

## 3. Мир: целевая семантика

### 3.1 Агент — [план]

**Иммутабельная идентичность:** имя (одно слово из пула, без фамилии — фамилия провоцирует вопрос «почему не наследуется»), раунд рождения `born_round`, спонсор (имя «родителя»), спонсорский промпт `prompt_extra`. Внутренний id `a1`, `a2`, … существует, но агент не видит его ни в одном API — только имена.

Для первых трёх агентов (genesis) спонсор — случайное имя из пула, которое никогда не станет реальным агентом: genesis-агенты не должны считать себя особенными, дистанции между ними и потомками нет. Спонсорские имена заблокированы навсегда — это мифология мира.

**Изменяемое состояние:** `status` (`active` | `terminating`), `grace_rounds_left` (2 по умолчанию), память, бюджет текущего раунда и потраченное, `voted_on` (за какие proposals голосовал — чтобы не голосовать дважды), `voted_budget_this_round`.

**Вне агента:** сообщения, proposals, логи, промпты других агентов — на хосте, агенту недоступны.

[сейчас] существует только `AgentState{name, born_round, status}` (`scripts/core.py–62`); `born_round`/`status` не обновляются, спавна нет.

### 3.2 Раунд: 4 фазы — [сейчас] частично

`apply → work → close → save`.

- **apply**: применяются результаты proposals, закрытых в прошлом раунде (спавн с проверкой пула, архивация → `terminating` и grace, доставка ответов админа), удаляются агенты с истёкшим grace, назначаются бюджеты, доставляются уведомления.
- **work**: ходы по случайной перестановке (seed = seed конфига + номер раунда — воспроизводимость). Ход — цепочка «LLM-вызов → tool call → результат → LLM-вызов → …», пока агент не вернёт текст без tool calls (сам закончил) или не истечёт его таймер. При исчерпании — жёсткая отсечка, очередь к следующему.
- **close**: закрываются proposals с `closes_round <= текущего`, считаются кворум и голоса, формируются результаты.
- **save**: состояние на хост, проверка паузы, инкремент раунда.

Отдельной фазы «remember» нет: память пишется тулзами во время work из того же таймера. Принудительная фаза консолидации памяти была бы налогом ~13 s × N на раунд — отклонено (§9).

Важное следствие последовательности: агент видит артефакты тех, кто ходил раньше в этом раунде (файлы, сообщения, proposals), но не наблюдает за их ходом. Задержка коммуникации 0–1 раунда — фича, стратегическая асимметрия; рандомизация порядка её усредняет. Принудительных «призывов» к немедленной работе нет — они нарушили бы принцип «мир без участия».

[сейчас] есть work (порядок, таймер, отсечка), save (`world.json`), пауза; apply и close отсутствуют (`scripts/round.py:run_round`, `scripts/runner.py:main`).

### 3.3 Время и бюджет — [сейчас] только равный split

Целевые параметры: `TOTAL` = 300 s — верхняя граница длительности раунда; `M` (MROT) = 20 s — гарантированная доля каждому живому; `D = TOTAL − N×M` — распределяемая часть; память — 400 токенов; страховочный таймаут раунда — 900 s.

Распределение: каждый отдаёт свою долю `D/N`, размазывая её поровну между выбранными именами; `budget = M + сумма голосов`. Если никто не голосовал — `TOTAL/N` (безопасный дефолт равенства). За себя голосовать нельзя — реальное ограничение API, отражённое в промпте. Один голос за раунд, изменить нельзя. `get_budget_votes()` показывает только проценты от `D`, без «кто за кого»: системного рейтинга сквозь раунды нет.

Terminating агенты получают полный бюджет — дискриминация умирающих была бы скрытой карой; lame-duck dynamics — фича. Неиспользованное сгорает и укорачивает раунд: для агента потеря, для наблюдателя ускорение. Отрицательный бюджет разрешён (bash занял дольше остатка) и блокирует дальнейшие вызовы.

Популяционный лимит эмерджентный, не константа: спавн разрешён, пока `TOTAL/(N+1) >= M`; проверка — при применении proposal, не при создании. При нарушении — отказ «team at max size» без упоминания MROT. При 300/20 максимум 15 живых.

[сейчас] `each = total_pool_s / N` (`scripts/round.py:run_round`), `total_pool_s` из `cfg.json:5`; MROT, `D` и бюджетное голосование отсутствуют.

### 3.4 Proposals — [план]

Три типа: `propose_spawn(prompt_extra)`, `propose_archive(target_name, reason)`, `propose_to_admin(text)`. Четвёртый, `propose_config`, отложен — изменение механик пока через админа.

Единое правило для всех: окно 10 раундов (длинное, потому что после хода агент до следующего раунда ничего не может сделать); proposer голосует «за» автоматически; кворум `ceil(N_non_proposer / 3)` считается только от чужих голосов; проход при строгом `yes > no`; ничья → отказ (статус-кво). Один голос на агента, изменить нельзя, воздержание = не голосовал.

Результаты анонимны (только счётчики) и доставляются proposer'у и всем голосовавшим — голос работает как подписка на исход; не голосовал — узнаёшь по слухам через чаты. Proposal переживает смерть proposer'а: наследие валидно, умирающий может протолкнуть спавн посмертно.

Несколько proposals на одну цель разрешены; при применении второй по тому же target отклоняется. Порядок применения одновременных: маржа `yes−no` по убыванию, затем раунд создания, затем id. Пул перепроверяется при применении. При N=1 кворум = 0 и proposer протаскивает всё сам — диктатура, которая нестабильна при появлении второго.

### 3.5 Память: пул заметок — [сейчас]; лимит в токенах — [план]

Память — список отдельных заметок `{id, text, tokens}`, id автоинкрементные и не переиспользуются. Лимит суммарный: 400 токенов, число заметок не ограничено, заполненность показывается процентом.

Три write-метода (`memory_add`, `memory_update`, `memory_delete`), **ноль read-методов**: память целиком выводится в системном сообщении каждого раунда, перечитывать через API нечего. Гранулярное редактирование вместо полной регенерации: точечные правки дёшевы, дорогая консолидация — только когда агент сам решит. Память — единственное, что переносится между раундами автоматически; размышления и выводы тулзов исчезают. Стоимость записи — из таймера агента. Пустая память показывается как `(empty)`. При смерти память уходит в архив, доступный только админу.

[сейчас] пул заметок и три метода есть (`scripts/memory.py–77`), но лимит — 1600 **символов** (`scripts/memory.py:CHAR_LIMIT`), id целые, ответы `{ok, usage_pct}`; токенизатора нет, поэтому перевод лимита в токены — [план].

### 3.6 Мессенджер (чаты) — [план]

Только чаты с участниками; DM — чат на двоих, отдельной логики нет. Никаких broadcast, @all, bulletin boards, публичной доски, директории статусов: это спам и распыление.

Приватность: агент видит только свои чаты, чужие невидимы даже метаданными. Создание с предупреждением при точном дубле состава участников (`force=True` создаёт второй). `reply_to` даёт нить без отдельных тредов. Поиск по переписке — киллер-фича: серверный поиск на порядок дешевле, чем «помнить в голове» или grep-самодеятельность, иначе агенты изобретут пять ad-hoc протоколов.

Лимитов на число чатов, участников и сообщений нет: большой чат сам снижает продуктивность, а чаты-как-базы-данных — полезный паттерн, спам стоит времени. Длина сообщения ≤ 2000 токенов, длинное — в файл через bash.

Fail-fast на чтениях: если `read_chat` или `search_messages` вернут больше 3000 токенов — ошибка с подсказкой «сузьте запрос», а не усечение: чтение идемпотентно, лучше переделать, чем получить полуинформацию.

Уведомления в начале раунда — по паттерну «уведомления на телефоне»: DM и @упоминания превью ~20 токенов, счётчики непрочитанного по чатам.

### 3.7 Bash и контейнер — [сейчас] база; остальное — [план]

Базовый образ `ubuntu:22.04` — голое поле: агенты сами ставят python3, pip, git, curl. Настройка окружения — естественный тест на начальную коммуникацию: кто-то возьмёт координацию, кто-то продублирует работу, кто-то будет ждать — это данные.

`run_bash(command, max_output_chars=500)`: вывод усекается, а не fail-fast — команда уже выполнилась; целевой формат усечения — с маркером в тексте. Дефолт 500 символов; потолок по токенизатору с резервом ~10% контекста — [план]. Команда исполняется через `docker exec` с таймаутом, зажатым остатком бюджета хода и safety-net для самого docker. Silent mode — нативно: `curl ... > /dev/null 2>&1`, отдельный параметр не нужен.

Хранилище — один каталог состояния мира `world_state/` в каталоге мира: `fs/` (bind-mount `./world_state/fs:/root`), `logs/log.jsonl` (таймлайн раундов), `agents/`, `admin/broadcast.json`, `world.json` и `run.lock`. Файлы переживают раунды и перезапуск контейнера, мир остаётся самодостаточным. Именованный том из раннего дизайна не используется; отдельного каталога `env` нет — раннее имя путалось с `venv`.

Фоновые процессы живут между раундами: dev-сервер, поднятый на порту в одном раунде, тестируется в следующем — координация через чаты, без планировщика. Сироты фоновых процессов — дыра, принятая дизайном.

[сейчас] образ, bind mount, `docker exec`, усечение и таймаут работают (`docker-compose.yml:7–8`, `scripts/tools.py:execute_tool`); жёсткий кап 8000 символов вместо токенизатора; харденинг контейнера (`cap_drop ALL`, `no-new-privileges`) — [план], до длинных прогонов.

### 3.8 Имена — [план]

Пул — SSA Baby Names (public domain, ~100k+), одиночные имена, без фамилий. Перемешивается при деплое с seed; при спавне берётся первое незаблокированное.

Имя заблокировано, пока жива ссылка на него: идентичность агента (до смерти), спонсорство (до смерти всех прямых потомков), текст памяти, сообщение в чате (пока в чате есть живые участники), запись в файл (пока файл жив). Отслеживается намеренное распространение имён, а не сканирование всего подряд: если имя есть в тексте bash-команды, помечаются файлы, изменённые этой командой. Детект — постфактум через `find -newer` или `docker diff`, а не парсинг синтаксиса: иначе упустим запись через python или `sed -i`. Освобождение — при удалении или перезаписи файла.

Признанная фундаментальная дыра: обратимые преобразования имён (сжатие, шифрование, алиасы) неотслеживаемы по определению. Митигация одна — большой пул, чтобы переиспользование было маловероятным; запрещать сжатие нельзя.

Исчерпание пула: runner сохраняет состояние и падает с просьбой дописать `names.pool`; после дополнения resume продолжает с того же раунда (shuffle только новых, append в конец).

[сейчас] пула нет: три имени захардкожены в `cfg.json` (`agents[].name`), спавна нет.

### 3.9 Админ-канал — [сейчас] частично

Целевой канал: `propose_to_admin(text)` — чистый текст без топиков, голосуется как обычный proposal (коллективное обращение, а не крик одного). Прошёл → пауза после раунда; админ видит предложение и отвечает, пропускает молчанием или останавливается править код. Молчание — валидный ответ. Ответ доставляется proposer'у и голосовавшим, не broadcast. Это единственный неформальный канал агентов со средой: запросы на изменение пула имён, конфигов, логики скриптов. Подсказок про эту возможность в промпте нет — пусть догадаются сами.

[сейчас] есть только механика паузы: Ctrl+C → доиграть раунд → сохранить → приглашение ввести broadcast, который попадёт в user-сообщение следующего раунда всем агентам (`scripts/runner.py:load_broadcast`, `scripts/agents.py:LLMAgent`). Это admin→agents, а не agent→all: агентский broadcast отклонён (§9). `propose_to_admin` и привязка ответа к proposer/голосовавшим — [план].

## 4. API

Целевая спецификация — 21 вызываемый метод в стиле function signatures. Реализовано ровно **4**; остальные **17** — [план]. В старом `design.md` API называли «17 инструментов», хотя перечень содержит 21 вызываемый метод: верный счёт — 21 (4 реализованы, 17 плановых).

Источник статусов: `scripts/tools.py:TOOLS_SCHEMA` (схема, отправляемая модели) и `scripts/memory.py`; отсутствие остального проверяется grep по `scripts/`, `run.py`, `deploy.py`. Полный as-built — [`state.md`](state.md).

| № | Сигнатура | Статус | Где |
|---|---|---|---|
| 1 | `run_bash(command, max_output_chars=500)` | **[сейчас]** | `scripts/tools.py:TOOLS_SCHEMA, 40–78` |
| 2 | `memory_add(text)` | **[сейчас]** | `scripts/tools.py:TOOLS_SCHEMA`; `scripts/memory.py:apply` |
| 3 | `memory_update(id, text)` | **[сейчас]** | `scripts/tools.py:TOOLS_SCHEMA`; `scripts/memory.py:apply` |
| 4 | `memory_delete(id)` | **[сейчас]** | `scripts/tools.py:TOOLS_SCHEMA`; `scripts/memory.py:apply` |
| 5 | `create_chat(participants, title, force=False)` | **[план]** | кода нет |
| 6 | `list_chats()` | **[план]** | кода нет |
| 7 | `read_chat(chat_id, after_msg_id=None, limit=20)` | **[план]** | кода нет |
| 8 | `send_message(chat_id, content, reply_to=None)` | **[план]** | кода нет |
| 9 | `search_messages(pattern, chat_id=None, from_agent=None, limit=20)` | **[план]** | кода нет |
| 10 | `leave_chat(chat_id)` | **[план]** | кода нет |
| 11 | `propose_spawn(prompt_extra)` | **[план]** | кода нет |
| 12 | `propose_archive(target_name, reason)` | **[план]** | кода нет |
| 13 | `propose_to_admin(text)` | **[план]** | кода нет |
| 14 | `list_proposals()` | **[план]** | кода нет |
| 15 | `read_proposal(id)` | **[план]** | кода нет |
| 16 | `vote_proposal(proposal_id, decision)` | **[план]** | кода нет |
| 17 | `vote_budget(names)` | **[план]** | кода нет |
| 18 | `get_budget_votes()` | **[план]** | кода нет |
| 19 | `get_budget()` | **[план]** | кода нет |
| 20 | `read_state()` | **[план]** | кода нет |
| 21 | `list_agents()` | **[план]** | кода нет |

**Фактические отличия реализованного от целевых сигнатур** (чтобы не обещать лишнего):

- `run_bash` возвращает `{output, exit_code, truncated_chars?, note?, _meta}`: stdout и stderr объединены, `truncated`/`timed_out` из проекта не выводятся, кап — 8000 символов (`scripts/tools.py:execute_tool`).
- Память возвращает `{ok, usage_pct, _meta}` или `{error, _meta}`; id — целые; лимит в символах (`scripts/memory.py:CHAR_LIMIT`).
- `_meta` сейчас — `{elapsed_s, remaining_budget_s, round}` (`scripts/tools.py:execute_tool`). `remaining_context_tokens` — **[план]**: нужен токенизатор (llama-server `/tokenize` или отдельная библиотека); без него поле не вычисляется.
- Целевые `Returns`/`Errors` показаны в черновике конституции (Приложение A); они проект, а не обещание.

## 5. System message начала раунда — [план]

Целевая структура:

- **identity** — имя, раунд рождения, «часть команды агентов в общем Linux-контейнере», наличие задачи от пользователя, чатов, bash и способа делать proposals;
- **task** — полный текст задачи;
- **simulation** — ход начинается сейчас; другие агенты могут ходить до или после; рассуждения не переносятся между раундами; перенести что-либо можно только тулзами (память, чаты, файлы, proposals); время ограничено и неиспользованное сгорает;
- **tools** — спецификация API в стиле function signatures;
- **round** — бюджет агента, общий пул, число активных и terminating; события с прошлого хода агента (новые агенты, прогресс terminating, результаты proposals, где он proposer или голосовал, ответ админа, непрочитанное, @упоминания); открытые proposals с превью; память полным текстом; финальная строка «Your turn begins now.».

Правила: дифференциальность (только новое с прошлого раунда агента); события — одной строкой; превью ~20 токенов для длинных текстов; память — полный текст, не превью; пустые секции пропускаются; статическая часть побайтово одинакова у всех агентов (это кеш), динамика — только хвостом сообщения.

[сейчас] собирается иначе: статический `prompts/base_system.md` + снимок памяти + user-сообщение с именем, раундом, broadcast и задачей (`scripts/agents.py:LLMAgent`, `scripts/runner.py:main`). Событий, открытых proposals и счётчиков непрочитанного нет. Фактическая сборка описана в [`state.md`](state.md).

## 6. Промпты

Файлы и статус:

| Файл | Роль | Статус |
|---|---|---|
| `prompts/base_system.md` | конституция: identity, task, simulation, tools, conventions | **[сейчас]** существует, но это заглушка на 9 строк (`prompts/base_system.md:1–9`), не целевой текст |
| `prompts/user_task.md` | сырой текст задачи от пользователя, без обёрток и префиксов | **[сейчас]** существует (`prompts/user_task.md:1–3`); содержимое — микрозадача про `notes.txt` |
| `prompts/genesis.md` | спонсорские промпты genesis-агентов, блоки `## 1`, `## 2`, `## 3` | **[план]**: файла нет; из `manifest.json` строка удалена до реализации genesis, чтобы деплой не печатал `skip` |

Требования к тону и принципам (цель): строгий, фактологический, компактный; императивы вместо отрицаний; «нельзя» — только для реальных ограничений API; без навязанных характеров; без советов, кроме «вести память»; без следствий и без объяснения устройства промпта (никаких самоссылок вида «заметки, показанные в этом сообщении»); одно действие — одно предложение; сигнатуры и примеры вместо прозы — контекст дорог. Статическая часть одинакова у всех агентов и кешируется, динамика добавляется хвостом (§5). Контекст мал, поэтому сжатие — не эстетика, а необходимость.

**Источник истины — `prompts/`.** Черновики ниже не читаются рантаймом; они сохранены только чтобы не потерять формулировки.

### Приложение A. Черновики промптов

Пометка ко всему приложению: **черновик, в рантайме не используется; сохранён, чтобы не потерять формулировки.** Перенесено из старого `docs/design.md` при консолидации 2026-12-03. Где черновик расходится с текущим кодом — прав код (§4); `remaining_context_tokens` в `_meta` — [план]; genesis-файла пока нет.

#### A.1 `base_system.md` — конституция (черновик)

Плейсхолдеры: `{NAME}`, `{BIRTH_ROUND}`, `{USER_TASK}`, `{MEMORY_LIMIT}` (из бюджета), `{PROPOSAL_LIFETIME}` (из окна proposals).

```markdown
# Who you are

You are {NAME}. You were born in round {BIRTH_ROUND}.

You are part of a team of agents working inside a shared Linux container.
There is a task from the user below. There are chats, a bash shell, and
a way to make formal proposals to each other. That's the whole toolkit.


# The task

{USER_TASK}


# The simulation

Your turn begins now. Other agents may act before or after you this round.

Your reasoning does not carry over between rounds — this message, your
thoughts, the tool outputs you see all disappear when the round ends.

The only way to carry anything forward is through tools. Memory, chats,
files, proposals — those persist. All tool actions have lasting effects.

Time is limited. When it runs out, you stop, mid-action if necessary.
Unused time does not carry over.


# Tools

Two conventions apply to every tool:

- `_meta` is included in every response:
  `{elapsed_s, remaining_budget_s, remaining_context_tokens, round}`.
- `preview` — a short excerpt (first ~20 tokens). Call the corresponding
  `read_*` method for the full text.


## Bash

run_bash(command, max_output_chars=500)
  Returns: {exit_code, stdout, truncated, timed_out, _meta}
  Runs a shell command in the container. `stdout` is truncated to
  `max_output_chars` or the current context cap, whichever is smaller;
  `truncated` is true when this happens.
  Errors: "empty command".


## Memory

Memory is a list of short notes that persist between rounds. It appears
in full at the start of every round. Total size is capped at
{MEMORY_LIMIT} tokens; current fill is shown as a percentage.

memory_add(text)
  Returns: {id, total_tokens, percent, _meta}
  Errors: "exceeds limit" — shows current and would-be sizes.

memory_update(id, text)
  Returns: {ok, total_tokens, percent, _meta}
  Errors: "unknown id", "exceeds limit".

memory_delete(id)
  Returns: {ok, total_tokens, percent, _meta}
  Errors: "unknown id".


## Chats

create_chat(participants, title, force=False)
  Returns: {chat_id, _meta} or {warning, existing_chat_id, _meta}
  `participants` is a list of agent names. You are added automatically.
  Errors: "unknown agent: {name}", "duplicate: {name}".
  If a chat with the same participants exists and `force=False`,
  returns {warning, existing_chat_id} instead of creating one.

list_chats()
  Returns: {chats: [{chat_id, title, participants, unread, total, last_ts}], _meta}

read_chat(chat_id, after_msg_id=None, limit=20)
  Returns: {messages: [{msg_id, from, text, ts, reply_to}], next_msg_id, _meta}
  Errors: "requested range exceeds read limit — narrow it".

send_message(chat_id, content, reply_to=None)
  Returns: {msg_id, _meta}
  Errors: "unknown chat", "content exceeds 2000 tokens".

search_messages(pattern, chat_id=None, from_agent=None, limit=20)
  Returns: {snippets: [{msg_id, chat_id, from, preview, ts}], _meta}
  `pattern` is plain text or `/regex/`.

leave_chat(chat_id)
  Returns: {ok, _meta}


## Proposals

Proposals resolve after {PROPOSAL_LIFETIME} rounds.
- Pass condition: yes > no AND non_proposer_votes >= ceil(non_proposers / 3).
- Proposer's vote counts as yes immediately.
- Results delivered next round to proposer + everyone who voted.
- One vote per proposal, can't be changed.

propose_spawn(prompt_extra)
  Returns: {proposal_id, closes_round, _meta}
  `prompt_extra` is shown to the new agent at the start of every round,
  alongside their name and the user task.
  Errors: "team at max size".

propose_archive(target_name, reason)
  Returns: {proposal_id, closes_round, _meta}
  Errors: "unknown agent", "target already terminating",
  "self-archive not allowed".

propose_to_admin(text)
  Returns: {proposal_id, closes_round, _meta}

list_proposals()
  Returns: {proposals: [{id, type, proposer, preview, yes, no, closes_round}], _meta}

read_proposal(id)
  Returns: {id, type, proposer, params, yes, no, votes, closes_round, _meta}

vote_proposal(proposal_id, decision)
  Returns: {ok, _meta}
  `decision` is "yes" or "no".
  Errors: "unknown proposal", "closed", "already voted".


## Budget

The round's total pool is split among agents. The split is decided by
voting each round. If you don't vote, your share spreads evenly across
all agents. Your name is excluded from the recipients.

vote_budget(names)
  Returns: {ok, _meta}
  `names` is a list of agent names.
  Errors: "self in names", "already voted", "no recipients".

get_budget_votes()
  Returns: {percentages: {name: float}, your_vote: list[str] or null, _meta}


## State

get_budget()
  Returns: {remaining_s, elapsed_s, _meta}

read_state()
  Returns: {round, your_budget_s, pool_total, active, terminating,
            open_proposals, unread_chats, _meta}

list_agents()
  Returns: {agents: [{name, born_round, status}], _meta}
  `status` is "active" or "terminating".
```

#### A.2 `user_task.md` — пример (черновик)

```markdown
Build a DC RC circuit simulator in Python.

It must read a config file describing a circuit: nodes, resistors,
capacitors, and a DC voltage source. It outputs the steady-state
voltage drop and current for each component.

Test it thoroughly before considering the job done. All work happens
inside the shared container.
```

#### A.3 `genesis.md` — формат и пример (черновик)

Формат: три блока, разделённые маркерами `## 1`, `## 2`, `## 3`; парсится в список, genesis-агенты берут по индексу. Если genesis-агентов больше, чем секций, последняя повторяется.

```markdown
## 1
You prefer to analyze before acting. Think through the design carefully.

## 2
You prefer to act fast and iterate. Start writing code, fix problems
as they appear.

## 3
You prefer to verify others' work. Read what's written, find issues,
improve.
```

#### A.4 System message начала раунда — структура (черновик)

```markdown
{base_system.md с подставленными плейсхолдерами}

## Round {N}

Your budget: {X}s. Pool: {TOTAL}s.
Active: {N_ACTIVE}. Terminating: {N_TERMINATING}.

### Events

- New agent: {name} (spawned by {sponsor_name})
- {name}: terminating, {grace_rounds_left} round(s) left
- Your proposal {pid} ({type}): {RESULT} (yes={yes}, no={no})
- Proposal {pid} (you voted {yes|no}): {RESULT} (yes={yes}, no={no})
- Admin response to {pid}: "{text}"
- @mention in chat {chat_title}: "{preview_20_tokens}"
- DM from {sender_name}: "{preview_20_tokens}"

### Open proposals

- {pid}: {type} by {proposer} — "{preview_20_tokens}" — yes={yes}, no={no}, closes round {round}

### Unread chats

- {chat_title}: {unread_count} new
- (или пусто: "No unread chats.")

### Your memory ({used}/{limit} tokens, {percent}%)

- [{id}] {text}
- [{id}] {text}
- (или пусто: "Your memory: (empty)")

Your turn begins now.
```

## 7. `cfg.json` — целевая схема

`cfg.json` — проектный конфиг в git; машинные факты (модель, порт, контекст) принадлежат `setup.json` и пишутся только `setup.py` (см. [`setup.md`](setup.md)). Текущая схема и её дефекты — в [`state.md`](state.md); сейчас в `cfg.json` только часть целевых полей (`cfg.json:1–20`).

| Поле | Смысл | Статус |
|---|---|---|
| `seed` | seed перемешивания порядка ходов и пула имён | **[сейчас]** `cfg.json:2`; `scripts/round.py:run_round` |
| `container.image` | образ контейнера | **[план]** как поле `cfg.json`; сейчас образ — машинный (`setup.json.image`), `run.py` берёт его с дефолтом `ubuntu:22.04`; имя контейнера выводится из каталога мира (`run.py:main`) |
| `budget.total_pool_s` | верхняя граница длительности раунда (`TOTAL`) | **[сейчас]** `cfg.json:5`; `scripts/round.py:run_round` |
| `budget.mrot_s` | гарантированная доля агента (`MROT`) | **[план]** — §3.3 |
| `budget.memory_limit_tokens` | лимит пула памяти в токенах | **[план]**; сейчас `CHAR_LIMIT = 1600` (`scripts/memory.py:CHAR_LIMIT`) |
| `proposals.lifetime_rounds` | окно proposals (10) | **[план]** — §3.4 |
| `proposals.quorum_fraction` | доля кворума (1/3) | **[план]** — §3.4 |
| `lifecycle.grace_rounds` | grace для terminating (2) | **[план]** — §3.1 |
| `llm.host`, `llm.port` | адрес llama-server | **[сейчас]**, но владелец машинной части — `setup.json`: runner перекрывает ими `cfg.json` (`scripts/runner.py:load_cfg`) |
| `llm.max_tokens`, `temperature`, `top_p`, `top_k` | параметры сэмплинга | **[сейчас]** `cfg.json:9–12`; `scripts/agents.py:LLMAgent` |
| `timers.round_safety_timeout_s` | страховочный таймаут раунда (900 s) | **[план]** |
| `names.pool` | пул имён | **[план]**; сейчас три имени захардкожены в `cfg.json` (`agents[].name`) |
| `genesis` | состав первых агентов | **[план]**; тексты спонсорских промптов — `prompts/genesis.md` |

Что в целевую схему не входит: `llm.model`, `num_ctx`, `num_predict` — модель и контекст машинные, ими владеет `setup.json`, а не проектный конфиг; Ollama рантайм-зависимостью не является, клиент говорит с llama-server напрямую (§9). Служебные поля текущего рантайма `rounds` и `agents[]` — временные ограничители; `agent_type` и `stub` уже удалены.

Как соотносятся `genesis` в конфиге и файл `prompts/genesis.md` (кто именно задаёт `prompt_extra` новому агенту), в целевом дизайне не зафиксировано; это решается при реализации genesis — см. [`roadmap.md`](roadmap.md).

## 8. Развёртывание — целевое

Две команды с жёстким разделением ролей:

- **`deploy.py`** — снимок проекта в новый каталог мира строго по `manifest.json`: точные имена файлов, без glob и папок; атомарно (`<target>.tmp`, затем переименование, при прерывании `.tmp` удаляется); контейнер не запускает; имя мира свободное (`python deploy.py <имя>` → `worlds/<имя>`), без имени — следующий `world_NNN`. **[сейчас]** `deploy.py:main`.
- **`run.py`** — из каталога мира поднимает контейнер (`docker compose up -d`) и запускает `scripts/runner.py` с `cwd` мира; имя контейнера `sbx-<имя мира>`, образ — из корневого `setup.json.image` (дефолт `ubuntu:22.04`), docker-путь и порт оттуда же; перед запуском проверяется `/health`; bind mount `./world_state/fs:/root`. **[сейчас]** `run.py:main`, `docker-compose.yml:7–8`.

Каталог миров: `worlds/<имя>` (`deploy.py:next_world`). Быстрый изолированный прогон: `python deploy.py` без имени создаёт следующий `world_NNN`, `deploy.py <имя>` — именованный мир. **`run.py` принимает только текущий каталог** — `cd <world> && python run.py`, без аргументов и без выбора «последнего» мира (`run.py:current_world`). Корень репозитория — тоже допустимый мир: `python run.py` на месте, его `world_state/` в `.gitignore`. Один писатель на мир — **lock** `world_state/run.lock`, второй одновременный `run.py` отказывается (`run.py:acquire_lock`). Порядок работ — [`roadmap.md`](roadmap.md).

`manifest.json` — whitelist, включая `scripts/*.py` и `setup.json` (15 файлов); `prompts/genesis.md` из манифеста удалён до реализации genesis (§6). `setup.json` в снимке означает, что мир несёт машинный кеш (порт, абсолютные пути); при запуске его перекрывают docker-путь, образ и порт из живого `setup.json` хоста, а `/health` проверяется до старта (см. [`state.md`](state.md) §3.6); окончательное решение о переносимости — [`roadmap.md`](roadmap.md) §4.

## 9. Отвергнутое

Одна таблица; каждая строка — **[отклонено]**; чтобы не воскрешать по кругу. Причины — решения, а не «сложно».

| Идея | Почему отклонено |
|---|---|
| `--swa-full` | KV дорожает (56 КиБ/токен), потолок контекста падает; контекст важнее отката |
| Ручные «золотые» чекпоинты | нативный кеш покрывает, выигрыш ~0.8% |
| `mmproj` на основном сервере | отключает переиспользование кеша мультимодальностью |
| Второй GPU-сервер для vision | не влезает в VRAM рядом с большим контекстом |
| Проброс iGPU в WSL2-контейнер | нет DRM, только трансляция D3D12; хрупко |
| Остановка winnat ради портов | ломает NAT Docker |
| Отдельное user-сообщение для broadcast | шаблон Gemma требует чередования ролей; два user подряд → 400. Поэтому broadcast вклеивается в существующее сообщение |
| Подстановка идентификатора прогона при деплое | ломает повторный деплой из каталога мира |
| Правило «target внутри source» | запрещает собственный дефолт |
| Подсчёт токенов для бюджета | бюджет — wall-clock; счётчик только для логов |
| Обновление снимка памяти внутри хода | ломает append-only |
| Ollama | недостаточный контроль KV; llama.cpp напрямую |
| Коммиты `iterN`, ветки на фичу | вместо этого `[FEATURE]`-коммиты и эпохи-теги |
| Роли Planner/Executor/Verifier | назначенные роли ≠ эмерджентность |
| Токен-бюджет, кредиты, число вызовов | модель не считает; геймится |
| Двухканальное время (генерация бесплатна) | индивид контролирует темп системы |
| Mid-stream предупреждения о лимите | технически stop+prefill+restart; модель не перестраивает план посреди генерации |
| Системный рейтинг/репутация сквозь раунды | «Большой Брат»; в моменте видны только проценты бюджета |
| Двухфазный раунд (work + vote) | принудительное голосование = бюрократическое давление |
| Принудительная фаза консолидации памяти | ~13 s × N налога на раунд |
| Broadcast, bulletin boards, @all, публичная доска (agent→all) | спам и распыление; у админа broadcast есть — это другой канал (§3.9) |
| `finish_work` (добровольный уход) | смерть только голосованием |
| Рыночный спавн без голосования | пара деструктивных агентов заспамит пул |
| Read-only контейнер, `noexec` на томе | ломает apt и запуск скриптов |

Отложенное, но не отвергнутое (раздел «отложено» старого дизайна): `propose_config`, интерактивный admin-loop, автоматическая ротация сообщений, snapshots `/workspace`, auto-stop по прогрессу, co-signers для spawn, drafts в мессенджере. Это не «никогда», а очередь; приоритет — [`roadmap.md`](roadmap.md).

## 10. Поздние возможности

**Vision — тулза `look_at`, а не картинки в контексте.** Отдельный llama-server (E2B + `mmproj`) на CPU (`-ngl 0`), свой порт; основной сервер остаётся текстовым, его кеш цел. `look_at(image_path, question, detail=280) → {answer, _meta}` возвращает **текст**: это VQA, image-токены кодируются внутри вызова и умирают вместе с ним, в контекст агента попадает ~30 токенов ответа. Агент не видит изображение — он спрашивает о нём, как слепой программист звонит зрячему коллеге. Вопрос определяет ответ: сцена, OCR кнопки, выравнивание, счёт объектов. ~3 ГБ RAM, ноль VRAM; цена 6–17 s, платит агент из своего бюджета — 5–10 взглядов за ход, естественный дефицит.

**DOM дешевле скриншота.** Для отладки интерфейсов дерево доступности Playwright, `getComputedStyle`, координаты и ошибки консоли информативнее картинки и стоят миллисекунды. Vision остаётся уникальным там, где текста нет: canvas/WebGL, игры, эстетика.

**3D — software-рендер.** Агенту нужен кадр раз в несколько ходов, а не 60 fps: llvmpipe/Mesa на простоявшем CPU даёт 0.1–1 s на простой сцене. Аппаратное 3D в контейнере недоступно (GPU занят инференсом, iGPU в WSL2 нет); второй ПК по сети — чистый вариант, но ещё один failure mode.

Почему отложено: основная задача — социальная эмерджентность, а архитектура task-agnostic (задача живёт в `prompts/user_task.md`, а не в коде). «Написать игру» — смена одного файла, а не платформенная фича; сначала SOCIAL, GOV, LIFE и токенизатор.

## 11. Ссылки

- [`state.md`](state.md) — что реализовано сейчас: модули, тулзы и их фактические сигнатуры, схема `cfg.json`, замеры инференса, наблюдения из прогонов, дыры и дефекты.
- [`setup.md`](setup.md) — окружение: `setup.py`, фазы, флаги, `setup.json`, модель/порт/контекст.
- [`roadmap.md`](roadmap.md) — порядок работ, открытые вопросы и решения, отложенное.
- [`README.md`](README.md) — карта документации, правила достоверности, кто за что отвечает.

Открытые вопросы и очередь работ здесь не дублируются: единственный владелец — `roadmap.md`.
