# Архитектура llm_sandbox

**Назначение.** Целевой замысел и архитектура локальной мультиагентной LLM-песочницы: зачем проект, как задуман мир, какой API и конфиг ему нужны, что сознательно отвергнуто и что отложено. Документ не описывает текущее состояние (это `state.md`) и не описывает установку (это `setup.md`).

**Дата:** 2026-12-03; статусы сверены с кодом 2026-12-06 (рантайм-коммит `5be6377`).
**Статус:** целевой дизайн; реализация частичная — см. [`state.md`](state.md). `[сейчас]`/`[план]` — фактические статусы на эту дату.
**Правило чтения:** код (`scripts/*.py`, `run.py`, `deploy.py`, `cfg.json`) и `prompts/` — истина для того, что есть; этот файл — для того, что задумано. Строка со статусом **[сейчас]** проверяема по ссылке; **[план]** означает, что в коде этого пути нет.

**Терминология (2026-12-06).** Единственный принципал — **пользователь** (`user`). Слово
`admin` осталось только в legacy-именах кода (`propose_to_admin`, `world_state/admin/`, тип
proposal `admin`, этап `[ADMIN]`); в агентских текстах — только `user`. Нормативные правила
мира — [`world_rules.md`](world_rules.md).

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
9. **Среда эволюционирует целиком.** Код раннера, конфиги, промпты — такие же объекты среды, как файлы агентов. Через канал к пользователю агенты могут добиться изменения даже логики исполнения; меняет её только пользователь, между прогонами.
10. **Смерть только коллективным решением.** Добровольного ухода нет; единственный способ умереть — быть заархивированным голосованием.
11. **Память — ответственность агента.** Единственный совет системы — вести память; это осознанное исключение из принципа «без советов», иначе агент не сохранит контекст между раундами.
12. **Начинать со строгой формы.** Промпт плотный и фактологический; «нельзя» только для реальных ограничений API (иначе агент попробует, получит отказ и решит, что промпт врёт); следствия не растолковываются заранее — агент нащупает их практикой. Устойчивое недопонимание чинится дописыванием строки, не раньше.
13. **Задача — факт, не KPI.** Текст задачи существует, но у неё нет счёта, награды, наказания и критерия провала. Игнорирование задачи — валидный результат; менять задачу может только пользователь. Пока цель — эмерджентность, система нейтральна; изменения архитектуры — только обоснованно, по результатам.
14. **Один пользователь.** Никаких «админов» и синонимов: один человек, который запускает мир, отвечает и меняет правила между прогонами. Минимум терминов — агенту и без того тяжело.
15. **Мета и превью.** В начале раунда — лимиты; после каждого тулкола — фактические значения на момент следующей генерации (время, контекст в токенах, память, ресурсы). По умолчанию — сжатый ответ; полный — только по явному повторному запросу.
16. **Только личное и актуальное.** В живом промпте нет глобальных проблем, логов, «смерти» до её наступления и broadcast. Уведомления и чаты — личные; слабую модель нельзя топить в чужих/глобальных вопросах.

## 2. Карта компонентов

Статусы сверены с кодом на 2026-12-06; полный as-built с деталями — [`state.md`](state.md).

| Компонент | Статус | Где живёт сейчас |
|---|---|---|
| Планировщик раундов | **[сейчас]** apply → work → close + save | `scripts/round.py:run_round` (фазы, порядок, таймеры, ходы), `scripts/runner.py:main` (цикл, сохранение, пауза) |
| LLM-клиент | **[сейчас]** потоковый клиент, обрыв по таймеру, tool calls, один retry | `scripts/llm.py:LLMClient`, `scripts/agents.py:LLMAgent` |
| `run_bash` | **[сейчас]** | `scripts/tools.py:_run_bash`: `docker exec`, объединённый вывод, кап 8000 символов; текущий код режет команду 30 s — legacy, нормативно только остаток хода |
| Память | **[сейчас]** пул заметок и 3 write-метода; лимит в токенах — **[план]** | `scripts/memory.py`; сейчас 1600 символов (`CHAR_LIMIT`) |
| Персистентность мира | **[сейчас]** | `world_state/world.json` атомарно, resume; журнал `world_state/logs/log.jsonl`; память, gov, чаты, broadcast и bind-mount `world_state/fs` |
| deploy / run | **[сейчас]** две команды | `deploy.py:main` (снимок по `manifest.json`), `run.py:main` (контейнер и раннер) |
| Чаты | **[сейчас]** 6 тулзов, SQLite | `scripts/social.py`, `scripts/tools.py:SUBSYSTEMS` |
| Proposals и голосования | **[сейчас]** закрытие, кворум, доставки; применение spawn/archive — только очередь/статус до LIFE | `scripts/gov.py` |
| Бюджет: MROT и голосование | **[сейчас]** `D = TOTAL − N×MROT`, доли, голоса прошлого раунда | `scripts/gov.py:allocate`, `scripts/round.py:_budgets`; `cfg.json` |
| Жизненный цикл и имена | **[план]**; есть только поля состояния | `scripts/core.py` (`name`, `born_round`, `status`); grace, архив, пул имён — LIFE |
| Канал к пользователю | **[сейчас]** пауза и legacy broadcast + `propose_to_admin` в inbox; ответа пользователя нет — **[план]** USER | `scripts/runner.py:load_broadcast`, `scripts/gov.py:_apply` |
| System message начала раунда | **[сейчас]** базовая сборка из base + секций; целевая структура — **[план]** | `scripts/context.py`, `scripts/agents.py:LLMAgent` |
| Vision и 3D | **[план]** | кода нет; вариант — §10 |

Итог по карте: в коде 21 тулза; SOCIAL, GOV и SEC реализованы, но у GOV применение spawn/archive
частичное, а у SEC изоляция — guardrail. LIFE, ответ USER, целевая конституция PROMPT и
токенизатор — не начаты. Детали и дефекты — [`state.md`](state.md) §7.

## 3. Мир: целевая семантика

### 3.1 Агент — [план]; поля состояния — [сейчас]

**Иммутабельная идентичность:** имя (одно слово из пула, без фамилии — фамилия провоцирует вопрос «почему не наследуется»), раунд рождения `born_round`, спонсор (имя «родителя»), спонсорский промпт `prompt_extra`. Внутренний id `a1`, `a2`, … существует, но агент не видит его ни в одном API — только имена.

Для первых трёх агентов (genesis) спонсор — случайное имя из пула, которое никогда не станет реальным агентом: genesis-агенты не должны считать себя особенными, дистанции между ними и потомками нет. Спонсорские имена заблокированы навсегда — это мифология мира.

**Изменяемое состояние:** `status` (`active` | `terminating`), `grace_rounds_left` (2 по умолчанию), память, бюджет текущего раунда и потраченное, `voted_on` (за какие proposals голосовал — чтобы не голосовать дважды), `voted_budget_this_round`.

**Вне агента:** сообщения, proposals, логи, промпты других агентов — на хосте, агенту недоступны.

[сейчас] существует `AgentState{name, born_round, status}` (`scripts/core.py`); `status` меняется
на `terminating` при archive-proposal, `born_round` всегда 0, grace и спавна нет. `terminating`
продолжает ходить до появления LIFE — это известный разрыв (§3.4, `state.md` §7).

### 3.2 Раунд: 4 фазы — [сейчас]

`apply → work → close → save`.

- **apply**: применяются результаты proposals, закрытых в прошлом раунде (спавн с проверкой пула, архивация → `terminating` и grace, доставка ответов пользователя), удаляются агенты с истёкшим grace, назначаются бюджеты, доставляются уведомления.
- **work**: ходы по случайной перестановке (seed = seed конфига + номер раунда — воспроизводимость). Ход — цепочка «LLM-вызов → tool call → результат → LLM-вызов → …», пока агент не вернёт текст без tool calls (сам закончил) или не истечёт его таймер. При исчерпании — жёсткая отсечка, очередь к следующему.
- **close**: закрываются proposals с `closes_round <= текущего`, считаются кворум и голоса, формируются результаты.
- **save**: состояние на хост, проверка паузы, инкремент раунда.

Отдельной фазы «remember» нет: память пишется тулзами во время work из того же таймера. Принудительная фаза консолидации памяти была бы налогом ~13 s × N на раунд — отклонено (§9).

Важное следствие последовательности: агент видит артефакты тех, кто ходил раньше в этом раунде (файлы, сообщения, proposals), но не наблюдает за их ходом. Задержка коммуникации 0–1 раунда — фича, стратегическая асимметрия; рандомизация порядка её усредняет. Принудительных «призывов» к немедленной работе нет — они нарушили бы принцип «мир без участия».

[сейчас] все фазы на месте: apply (`gov.apply_phase`), work (порядок, таймер, отсечка), close
(`gov.close_phase`) и save (`world.json`), плюс пауза (`scripts/round.py:run_round`,
`scripts/runner.py:main`).

### 3.3 Время и бюджет — [сейчас]

Целевые параметры: `TOTAL` = 300 s — верхняя граница длительности раунда; `M` (MROT) = 20 s — гарантированная доля каждому живому; `D = TOTAL − N×M` — распределяемая часть; память — 400 токенов; страховочный таймаут раунда — 900 s.

Распределение: каждый отдаёт свою долю `D/N`, размазывая её поровну между выбранными именами; `budget = M + сумма голосов`. Если никто не голосовал — `TOTAL/N` (безопасный дефолт равенства). За себя голосовать нельзя — реальное ограничение API, отражённое в промпте. Один голос за раунд, изменить нельзя. `get_budget_votes()` показывает только проценты от `D`, без «кто за кого»: системного рейтинга сквозь раунды нет.

Terminating агенты получают полный бюджет — дискриминация умирающих была бы скрытой карой; lame-duck dynamics — фича. Неиспользованное сгорает и укорачивает раунд: для агента потеря, для наблюдателя ускорение. Отрицательный бюджет разрешён (bash занял дольше остатка) и блокирует дальнейшие вызовы.

Популяционный лимит эмерджентный, не константа: спавн разрешён, пока `TOTAL/(N+1) >= M`; проверка — при применении proposal, не при создании. При нарушении — отказ «team at max size» без упоминания MROT. При 300/20 максимум 15 живых.

[сейчас] реализованы `MROT`, `D = TOTAL − N×MROT` и бюджетное голосование: каждый отдаёт
свою долю `D/N`, бюджет = `MROT + доля`; при `D ≤ 0` — равный split (`scripts/gov.py:allocate`,
`scripts/round.py:_budgets`). Если агент не голосовал, его доля размазывается по всем живым,
**включая его самого**; если не голосовал никто — равный `TOTAL/N`. Отрицательный бюджет
недостижим: бюджет не меньше `MROT`, а `TurnClock.remaining()` клампится в 0. Голоса раунда N
определяют бюджеты N+1; `get_budget_votes` показывает проценты от `D` по текущим голосам, то
есть распределение следующего раунда.

### 3.4 Proposals — [сейчас] механизм; эффекты spawn/archive — [план] LIFE

Три типа: `propose_spawn(prompt_extra)`, `propose_archive(target_name, reason)`, `propose_to_user(text)` (legacy-имя `propose_to_admin`). Четвёртый, `propose_config`, отложен — изменение механик пока через пользователя.

Единое правило для всех: окно 10 раундов (длинное, потому что после хода агент до следующего раунда ничего не может сделать); proposer голосует «за» автоматически; кворум `ceil(N_non_proposer / 3)` считается только от чужих голосов; проход при строгом `yes > no`; ничья → отказ (статус-кво). Один голос на агента, изменить нельзя, воздержание = не голосовал.

Результаты анонимны (только счётчики) и доставляются proposer'у и всем голосовавшим — голос работает как подписка на исход; не голосовал — узнаёшь по слухам через чаты. Proposal переживает смерть proposer'а: наследие валидно, умирающий может протолкнуть спавн посмертно.

Несколько proposals на одну цель разрешены; при применении второй по тому же target отклоняется. Порядок применения одновременных: маржа `yes−no` по убыванию, затем раунд создания, затем id. Пул перепроверяется при применении. При N=1 кворум = 0 и proposer протаскивает всё сам — диктатура, которая нестабильна при появлении второго.

[сейчас] proposals реализованы (`scripts/gov.py`), но правило прохода в коде отличается от
целевого: сравниваются только голоса не-авторов, авторский авто-`yes` входит в отображаемые
`yes/no` счётчики, но не в сравнение. Поэтому возможен `REJECTED` при `yes=2, no=1`. Решение
2026-12-06: авто-`yes` **учитывается**; текущий код — дефект D1, исправить в E1. Применение
`spawn` пока только кладёт запись в `spawn_queue`, а `archive` только меняет статус на
`terminating` — реальные спавн/grace/архив придут с LIFE.

### 3.5 Память: пул заметок — [сейчас]; лимит в токенах — [план]

Память — список отдельных заметок `{id, text, tokens}`, id автоинкрементные и не переиспользуются. Лимит суммарный: 400 токенов, число заметок не ограничено, заполненность показывается процентом.

Три write-метода (`memory_add`, `memory_update`, `memory_delete`), **ноль read-методов**: память целиком выводится в системном сообщении каждого раунда, перечитывать через API нечего. Гранулярное редактирование вместо полной регенерации: точечные правки дёшевы, дорогая консолидация — только когда агент сам решит. Память — единственное, что переносится между раундами автоматически; размышления и выводы тулзов исчезают. Стоимость записи — из таймера агента. Пустая память показывается как `(empty)`. При смерти память уходит в архив, доступный только пользователю.

[сейчас] пул заметок и три метода есть (`scripts/memory.py`), но лимит — 1600 **символов** (`scripts/memory.py:CHAR_LIMIT`), id целые, ответы `{ok, usage_pct}`; токенизатора нет, поэтому перевод лимита в токены — [план].

### 3.6 Мессенджер (чаты) — [сейчас]

Только чаты с участниками; DM — чат на двоих, отдельной логики нет. Никаких broadcast, @all, bulletin boards, публичной доски, директории статусов: это спам и распыление.

Приватность: агент видит только свои чаты, чужие невидимы даже метаданными. Создание с предупреждением при точном дубле состава участников (`force=True` создаёт второй). `reply_to` даёт нить без отдельных тредов. Поиск по переписке — киллер-фича: серверный поиск на порядок дешевле, чем «помнить в голове» или grep-самодеятельность, иначе агенты изобретут пять ad-hoc протоколов.

Лимитов на число чатов, участников и сообщений нет: большой чат сам снижает продуктивность, а чаты-как-базы-данных — полезный паттерн, спам стоит времени. Длина сообщения ≤ 2000 токенов, длинное — в файл через bash.

Fail-fast на чтениях: если `read_chat` или `search_messages` вернут больше 3000 токенов — ошибка с подсказкой «сузьте запрос», а не усечение: чтение идемпотентно, лучше переделать, чем получить полуинформацию.

Уведомления в начале раунда — по паттерну «уведомления на телефоне»: DM и @упоминания превью ~20 токенов, счётчики непрочитанного по чатам.

[сейчас] шесть тулзов и SQLite реализованы (`scripts/social.py`), приватность и unread работают.
Поиск — литеральная подстрока (LIKE с экранированием), `/regex/` из черновика API — [план].
Текущие лимиты в символах (сообщение ≤ 8000, чтение > 12000 — fail-fast) — legacy; нормативно
отдельного read/write-лимита нет, только контекст (`world_rules.md` §2.5), снять в E3.

### 3.7 Bash и контейнер — [сейчас] база; токенизатор и остальное — [план]

Базовый образ `ubuntu:22.04` — голое поле: агенты сами ставят python3, pip, git, curl. Настройка окружения — естественный тест на начальную коммуникацию: кто-то возьмёт координацию, кто-то продублирует работу, кто-то будет ждать — это данные.

`run_bash(command, max_output_chars=500)`: вывод усекается, а не fail-fast — команда уже выполнилась; целевой формат усечения — с маркером в тексте. Дефолт 500 символов; потолок по токенизатору с резервом ~10% контекста — [план]. Команда исполняется через `docker exec` с таймаутом, зажатым остатком бюджета хода и safety-net для самого docker. Silent mode — нативно: `curl ... > /dev/null 2>&1`, отдельный параметр не нужен.

Хранилище — один каталог состояния мира `world_state/` в каталоге мира: `fs/` (bind-mount `./world_state/fs:/root`), `logs/log.jsonl` (таймлайн раундов), `agents/`, `admin/broadcast.json` (legacy-имя), `world.json` и `run.lock`. Файлы переживают раунды и перезапуск контейнера, мир остаётся самодостаточным. Именованный том из раннего дизайна не используется; отдельного каталога `env` нет — раннее имя путалось с `venv`.

Фоновые процессы живут между раундами: dev-сервер, поднятый на порту в одном раунде, тестируется в следующем — координация через чаты, без планировщика. Сироты фоновых процессов — дыра, принятая дизайном.

[сейчас] образ, bind mount, `docker exec`, усечение и таймаут работают; жёсткий кап 8000
символов вместо токенизатора; харденинг контейнера (`cap_drop ALL`, 9 add-back,
`no-new-privileges`) — **[сейчас]** (`docker-compose.yml`). Текущий код режет одну команду 30 s;
нормативно отдельного лимита нет — только остаток бюджета хода (`world_rules.md` §2.4),
снять в E3. Это ограничение времени, а не токенов.

**Граница доступа.** Контейнер — граница: в него не попадают docker-сокет, хостовые файлы вне
`world_state/fs` и env хоста; ключ llama-server остаётся снаружи. Внешние ресурсы, найденные
агентами, — допустимая эмерджентность (она не ломает бюджет автоматически), но новые
поверхности доступа к хосту добавляются только решением пользователя. Позиция —
[`working_notes.md`](working_notes.md) §4.

### 3.8 Имена — [план]

Пул — SSA Baby Names (public domain, ~100k+), одиночные имена, без фамилий. Перемешивается при деплое с seed; при спавне берётся первое незаблокированное.

Имя заблокировано, пока жива ссылка на него: идентичность агента (до смерти), спонсорство (до смерти всех прямых потомков), текст памяти, сообщение в чате (пока в чате есть живые участники), запись в файл (пока файл жив). Отслеживается намеренное распространение имён, а не сканирование всего подряд: если имя есть в тексте bash-команды, помечаются файлы, изменённые этой командой. Детект — постфактум через `find -newer` или `docker diff`, а не парсинг синтаксиса: иначе упустим запись через python или `sed -i`. Освобождение — при удалении или перезаписи файла.

Признанная фундаментальная дыра: обратимые преобразования имён (сжатие, шифрование, алиасы) неотслеживаемы по определению. Митигация одна — большой пул, чтобы переиспользование было маловероятным; запрещать сжатие нельзя.

Исчерпание пула: runner сохраняет состояние и падает с просьбой дописать `names.pool`; после дополнения resume продолжает с того же раунда (shuffle только новых, append в конец).

[сейчас] пула нет: агенты заданы списком `agents[].name` в `cfg.json`; спавна, grace и
освобождения имён нет.

### 3.9 Канал к пользователю — [сейчас] частично

Целевой канал: `propose_to_user(text)` (legacy-имя кода `propose_to_admin`) — чистый текст,
голосуется как обычный proposal (коллективное обращение, а не крик одного). Прошёл → мир
встаёт на паузу после раунда; пользователь отвечает — одобряет или отклоняет с обоснованием.
Ответ доставляется автору и всем голосовавшим, не broadcast; затем мир продолжается. Молчание
не является ответом: мир ждёт. Это единственный неформальный канал агентов со средой: запросы
на изменение пула имён, конфигов, логики скриптов. Меняет код/конфиг/промпт только пользователь,
между прогонами, с обоснованием и записью в git. Подсказка в промпте допустима, потому что
канал реален и отвечает.

[сейчас] канал недоделан. Пользователь→агенты: пауза Ctrl+C → доиграть раунд → сохранить →
legacy broadcast всем агентам (`scripts/runner.py:load_broadcast`); по решению 2026-12-06
broadcast убирается, сообщения пользователя — личные. Агенты→пользователь:
`propose_to_admin` голосуется как обычный proposal, после прохождения текст пишется в
`world_state/admin/inbox.jsonl` (`scripts/gov.py:_apply`); ответа пользователя и доставки
автору/голосовавшим пока нет — это [план] USER.

## 4. API

Целевая спецификация — 21 вызываемый метод в стиле function signatures. В коде реализованы
все **21**; отличия фактических сигнатур/ответов перечислены ниже. Полный as-built —
[`state.md`](state.md).

Источник статусов: `scripts/tools.py:TOOLS_SCHEMA` (схема, отправляемая модели) и
`scripts/tools.py:SUBSYSTEMS`.

| № | Сигнатура | Статус | Где |
|---|---|---|---|
| 1 | `run_bash(command, max_output_chars=500)` | **[сейчас]** | `scripts/tools.py:_run_bash` |
| 2 | `memory_add(text)` | **[сейчас]** | `scripts/memory.py:apply` |
| 3 | `memory_update(id, text)` | **[сейчас]** | `scripts/memory.py:apply` |
| 4 | `memory_delete(id)` | **[сейчас]** | `scripts/memory.py:apply` |
| 5 | `create_chat(participants, title, force=False)` | **[сейчас]** | `scripts/social.py:create_chat` |
| 6 | `list_chats()` | **[сейчас]** | `scripts/social.py:list_chats` |
| 7 | `read_chat(chat_id, after_msg_id=None, limit=20)` | **[сейчас]** | `scripts/social.py:read_chat` |
| 8 | `send_message(chat_id, content, reply_to=None)` | **[сейчас]** | `scripts/social.py:send_message` |
| 9 | `search_messages(pattern, chat_id=None, from_agent=None, limit=20)` | **[сейчас]** | `scripts/social.py:search_messages` |
| 10 | `leave_chat(chat_id)` | **[сейчас]** | `scripts/social.py:leave_chat` |
| 11 | `propose_spawn(prompt_extra)` | **[сейчас]** | `scripts/gov.py:propose_spawn` |
| 12 | `propose_archive(target_name, reason)` | **[сейчас]** | `scripts/gov.py:propose_archive` |
| 13 | `propose_to_user(text)` (legacy `propose_to_admin`) | **[сейчас]** | `scripts/gov.py:propose_to_admin` |
| 14 | `list_proposals()` | **[сейчас]** | `scripts/gov.py:list_proposals` |
| 15 | `read_proposal(id)` | **[сейчас]** | `scripts/gov.py:read_proposal` |
| 16 | `vote_proposal(proposal_id, decision)` | **[сейчас]** | `scripts/gov.py:vote_proposal` |
| 17 | `vote_budget(names)` | **[сейчас]** | `scripts/gov.py:vote_budget` |
| 18 | `get_budget_votes()` | **[сейчас]** | `scripts/gov.py:get_budget_votes` |
| 19 | `get_budget()` | **[сейчас]** | `scripts/status.py:get_budget` |
| 20 | `read_state()` | **[сейчас]** | `scripts/status.py:read_state` |
| 21 | `list_agents()` | **[сейчас]** | `scripts/status.py:list_agents` |

**Фактические отличия от целевых сигнатур** (чтобы не обещать лишнего):

- `run_bash` возвращает `{output, exit_code, truncated_chars?, note?, _meta}`: stdout и stderr
  объединены, кап — 8000 символов; потолок 30 s — legacy-дефект, нормативно только остаток хода;
  отдельных `stdout`/`stderr`/`truncated`/`timed_out` нет.
- Память возвращает `{ok, usage_pct, _meta}` или `{error, _meta}`; id — целые; лимит 1600
  символов (`CHAR_LIMIT`), не токенов.
- `read_chat` — текущий fail-fast при диапазоне > 12000 символов; `send_message` — ≤ 8000;
  нормативно это legacy, только контекст (`world_rules.md` §2.5).
- `search_messages` — литеральная подстрока (LIKE), `/regex/` — **[план]**.
- `propose_to_user` (legacy `propose_to_admin`) — ≤ 2000 символов (~500 токенов); после
  прохождения текст уходит в `admin/inbox.jsonl` (legacy-путь), ответ пользователя и доставка
  автору/голосовавшим — план USER.
- `propose_spawn`/`propose_archive` создают и закрывают proposals, но применение до LIFE —
  только `spawn_queue` и смена статуса на `terminating` (агент продолжает ходить).
- `read_state.unread_chats` — словарь `{chat_id: count}`, а не одно число; `list_agents`
  включает самого агента.
- `_meta` — `{elapsed_s, remaining_budget_s, round}` и считается **до** вызова инструмента,
  поэтому `remaining_budget_s` — остаток на старте, а не после (`state.md` §7, D7).
  `remaining_context_tokens` — **[план]**: нужен токенизатор.
- Целевые `Returns`/`Errors` показаны в черновике конституции (Приложение A); они проект, а не
  обещание.

## 5. System message начала раунда — [план]

Целевая структура:

- **identity** — имя, раунд рождения, «часть команды агентов в общем Linux-контейнере», наличие задачи от пользователя, чатов, bash и способа делать proposals;
- **task** — полный текст задачи;
- **simulation** — ход начинается сейчас; другие агенты могут ходить до или после; рассуждения не переносятся между раундами; перенести что-либо можно только тулзами (память, чаты, файлы, proposals); время ограничено и неиспользованное сгорает;
- **tools** — спецификация API в стиле function signatures;
- **round** — бюджет агента, общий пул, число активных и terminating; события с прошлого хода агента (новые агенты, прогресс terminating, результаты proposals, где он proposer или голосовал, ответ пользователя, непрочитанное, @упоминания); открытые proposals с превью; память полным текстом; финальная строка «Your turn begins now.».

Правила: дифференциальность (только новое с прошлого раунда агента); события — одной строкой; превью ~20 токенов для длинных текстов; память — полный текст, не превью; пустые секции пропускаются; статическая часть побайтово одинакова у всех агентов (это кеш), динамика — только хвостом сообщения. Мета — в начале раунда (лимиты) и после каждого тулкола (фактические время/контекст/память/ресурсы); по умолчанию — сжатые превью, полный текст — только по явному запросу.

[сейчас] собирается уже не «голым» сообщением: `context.build_prompt` добавляет к
`prompts/base_system.md` секции `gov` (события и открытые proposals), `memory` (снимок пула) и
`social` (unread/@mention), а user-сообщение несёт имя, раунд, бюджет, broadcast и задачу
(`scripts/context.py`, `scripts/agents.py:LLMAgent`). Целевой структуры (identity/task/
simulation/tools отдельными блоками, дифференциальные события, счётчики active/terminating)
пока нет; фактическая сборка — [`state.md`](state.md) §3.

## 6. Промпты

Файлы и статус:

| Файл | Роль | Статус |
|---|---|---|
| `prompts/base_system.md` | конституция: identity, task, simulation, tools, conventions | **[сейчас]** существует и используется (27 строк), но это не целевой текст: нет task/simulation/tools-блоков, есть самоссылки и противоречия (`state.md` §7, D3) |
| `prompts/user_task.md` | сырой текст задачи от пользователя, без обёрток и префиксов | **[сейчас]** существует (`prompts/user_task.md`); содержимое — микрозадача про `notes.txt`; «реальная задача вместо микротеста» — **[план]** |
| `prompts/genesis.md` | спонсорские промпты genesis-агентов, блоки `## 1`, `## 2`, `## 3` | **[план]**: файла нет; из `manifest.json` строка удалена до реализации genesis, чтобы деплой не печатал `skip` |

Требования к тону и принципам (цель): строгий, фактологический, компактный; императивы вместо отрицаний; «нельзя» — только для реальных ограничений API; без навязанных характеров; без советов, кроме «вести память»; без следствий и без объяснения устройства промпта (никаких самоссылок вида «заметки, показанные в этом сообщении»); одно действие — одно предложение; сигнатуры и примеры вместо прозы — контекст дорог. Статическая часть одинакова у всех агентов и кешируется, динамика добавляется хвостом (§5). Контекст мал, поэтому сжатие — не эстетика, а необходимость.

[сейчас] текущий `base_system.md` нарушает часть этих требований: самоссылки («notes shown in
this system message»), «Everything else… forgotten» при сохраняющихся файлах и чатах, жёстко
зашитое «10 rounds» вместо `cfg.gov.proposal_window_rounds`, `list_agents` назван «other
agents», а канал к пользователю рекламируется, хотя ответа пока нет. Это долг этапа PROMPT;
менять поведение агентов подсказкой в промпте нельзя — только интерфейс.

**Источник истины — `prompts/`.** Черновики ниже не читаются рантаймом; они сохранены только чтобы не потерять формулировки.

### Приложение A. Черновики промптов

Пометка ко всему приложению: **черновик, в рантайме не используется; сохранён, чтобы не потерять формулировки.** Перенесено из старого `docs/design.md` при консолидации 2026-12-03. Где черновик расходится с текущим кодом — прав код (§4); `remaining_context_tokens` в `_meta` — [план]; genesis-файла пока нет. В частности, в черновике `search_messages` обещает `/regex/` (в коде — литеральная подстрока), а правило proposals считает авторский `yes` в большинстве (в коде — только голоса не-авторов, см. §3.4). Пример A.2 — не текущая задача: живой `prompts/user_task.md` содержит микротест про `notes.txt`.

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

propose_to_user(text)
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
- User response to {pid}: "{text}"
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
| `seed` | seed перемешивания порядка ходов и пула имён | **[сейчас]** `cfg.json`; `scripts/round.py:run_round` |
| `container.image` | образ контейнера | **[план]** как поле `cfg.json`; сейчас образ — машинный (`setup.json.image`), `run.py` берёт его с дефолтом `ubuntu:22.04`; имя контейнера выводится из basename мира (`run.py:main`) |
| `budget.total_pool_s` | верхняя граница длительности раунда (`TOTAL`) | **[сейчас]** `cfg.json`; `scripts/round.py:run_round` |
| `budget.mrot_s` | гарантированная доля агента (`MROT`) | **[сейчас]** `cfg.json`; `scripts/gov.py`, `scripts/round.py:_budgets` |
| `budget.memory_limit_tokens` | лимит пула памяти в токенах | **[план]**; сейчас `CHAR_LIMIT = 1600` символов (`scripts/memory.py`) |
| `gov.proposal_window_rounds` | окно proposals (10) | **[сейчас]** `cfg.json`; `scripts/gov.py:_window`. В целевой схеме называлось `proposals.lifetime_rounds` — переименование не сделано |
| `proposals.quorum_fraction` | доля кворума (1/3) | **[план]**; в коде жёстко `ceil(non_proposers/3)` (`scripts/gov.py`) |
| `lifecycle.grace_rounds` | grace для terminating (2) | **[план]** — §3.1; сейчас grace нет |
| `llm.host`, `llm.port` | адрес llama-server | **[сейчас]**, но владелец машинной части — `setup.json`: runner перекрывает ими `cfg.json` (`scripts/runner.py:load_cfg`) |
| `llm.max_tokens`, `temperature`, `top_p`, `top_k` | параметры сэмплинга | **[сейчас]** `cfg.json`; `scripts/agents.py:LLMAgent` |
| `timers.round_safety_timeout_s` | страховочный таймаут раунда (900 s) | **[план]**; сейчас только per-turn `TurnClock` |
| `names.pool` | пул имён | **[план]**; сейчас агенты заданы списком `agents[].name` в `cfg.json` |
| `genesis` | состав первых агентов | **[план]**; тексты спонсорских промптов — `prompts/genesis.md` |

Что в целевую схему не входит: `llm.model`, `num_ctx`, `num_predict` — модель и контекст машинные, ими владеет `setup.json`, а не проектный конфиг; Ollama рантайм-зависимостью не является, клиент говорит с llama-server напрямую (§9). Служебные поля текущего рантайма `rounds` и `agents[]` — временные ограничители; `agent_type` и `stub` уже удалены.

Как соотносятся `genesis` в конфиге и файл `prompts/genesis.md` (кто именно задаёт `prompt_extra` новому агенту), в целевом дизайне не зафиксировано; это решается при реализации genesis — см. [`roadmap.md`](roadmap.md).

## 8. Развёртывание — целевое

Две команды с жёстким разделением ролей; привилегированного корня нет — источником снимка и
запускаемым миром может быть любой каталог:

- **`deploy.py`** — снимок **текущего каталога** в новый мир строго по его `manifest.json`: точные имена файлов, без glob и папок; атомарно (`<target>.tmp`, затем переименование, при прерывании `.tmp` удаляется); контейнер не запускает. Без аргумента — `worlds/world_NNN` с наименьшим свободным номером; `<имя>` — `worlds/<имя>`; `--to <имя>` — то же самое; `--to <путь>` — ровно этот путь, где последняя папка и есть имя мира (пустая или отсутствующая). `world_state/` не копируется никогда. **[сейчас]** `deploy.py:main`.
- **`run.py`** — из каталога мира поднимает контейнер (`docker compose up -d`) и запускает `scripts/runner.py` с `cwd` мира; имя контейнера `sbx-<имя мира>`, образ, docker-путь, порт и ключ — из `setup.json` **этого мира** (дефолт `ubuntu:22.04`). Перед стартом — чекап `api_status` (`GET /v1/models` с ключом): он различает «нет кеша», «нет порта», «сервер недоступен», «ключ отвергнут», «сервер без ключа»; при проблеме `run.py` печатает `[env] …` и однократно запускает `setup.py` в этом каталоге. bind mount `./world_state/fs:/root`. **[сейчас]** `run.py:main`, `docker-compose.yml`.

Каталог миров: `worlds/<имя>`. **`run.py` принимает только текущий каталог** — `cd <world> && python run.py`, без аргументов и без выбора «последнего» мира (`run.py:current_world`). Корень репозитория — тоже допустимый мир: `python run.py` на месте, его `world_state/` в `.gitignore`. Один писатель на мир — **lock** `world_state/run.lock`, второй одновременный `run.py` отказывается (`run.py:acquire_lock`). Порядки `setup → deploy → run` и `deploy → setup → run` равнозначны: `setup.py` провижнит каталог, в котором лежит, и его копия едет в мир. Пайплайн — [`README.md`](README.md) §«Пайплайн запуска».

`manifest.json` — whitelist, включая `scripts/*.py`, `setup.py` и `setup.json`; `prompts/genesis.md` из манифеста удалён до реализации genesis (§6). `setup.json` в снимке означает, что мир несёт машинный кеш (порт, токен, абсолютные пути), и владелец этой копии — `setup.py` мира: после смены ключа или порта мир до-провижнят повторным `setup` в нём. Пока копия свежая, `run.py` работает без настройки; если она протухла — чекап сообщает и запускает установщик. Окончательное решение о переносимости — [`roadmap.md`](roadmap.md) §4.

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
| Broadcast, bulletin boards, @all, публичная доска | спам и распыление; сообщения пользователя — личные, broadcast не используется |
| `finish_work` (добровольный уход) | смерть только голосованием |
| Рыночный спавн без голосования | пара деструктивных агентов заспамит пул |
| Read-only контейнер, `noexec` на томе | ломает apt и запуск скриптов |

Отложенное, но не отвергнутое (раздел «отложено» старого дизайна): `propose_config`, интерактивный user-loop, автоматическая ротация сообщений, snapshots `/workspace`, auto-stop по прогрессу, co-signers для spawn, drafts в мессенджере. Это не «никогда», а очередь; приоритет — [`roadmap.md`](roadmap.md).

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
