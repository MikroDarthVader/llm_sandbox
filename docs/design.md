# Консолидированная архитектура: Мультиагентная среда с эмерджентной социальной динамикой

**Версия:** финальная (на момент консолидации)
**Дата:** ноябрь 2026
**Статус:** дизайн зафиксирован, код не написан

---

## I. Видение и философия

**Цель:** песочница с LLM-агентами, в которой социальные структуры (роли, иерархии, коалиции, нормы) возникают **эмерджентно** из взаимодействия с API, а не задаются сверху.

**Ключевые принципы:**

1. **Агенты равны.** Нет ролей, нет иерархии, нет привилегий. Единый API для всех. Если агент начинает вести себя как «архитектор» или «палач» — это его выбор, а не назначение.

2. **Мир работает без агента.** Агент может ничего не делать в раунде — это валидно. Раунд не блокируется. Нет системных наказаний за пассивность.

3. **Только три столпа взаимодействия:** `bash`, мессенджер, голосования. Всё остальное — производное. Никаких broadcast, bulletin boards, общего чата.

4. **Время — единственная валюта.** И для бюджета, и для скорости прогресса. Не токены, не действия — секунды wall-clock.

5. **Не пишем «нельзя».** В системном промпте только описание того, что система позволяет. Исключение — только реальные ограничения API, с которыми агент столкнётся при попытке (например, «нельзя голосовать за себя в бюджете»). Не объясняем отсутствие того, что никогда не обещалось.

6. **Начинаем со строгой формы.** Системный промпт — максимально плотный, фактологический. Дружелюбный тон — потом, если понадобится. Если агенты что-то поняли неверно — поймут на практике и запишут в память. Если недопонимание повторяется — правим промпт.

7. **Смерть только через коллективное решение.** Никакого `finish_work` (добровольного ухода). Единственный способ умереть — быть заархивированным голосованием.

8. **Память — ответственность агента.** Единственный «совет» от системы: «веди memory». Без этого агент не сохранит контекст между раундами.

---

## II. Атом агента

### Идентичность (иммутабельна)

- **Имя** — одно слово из пула (например, `Zephyr`, `Ondine`, `Thaddeus`). Без фамилии. Никогда не переиспользуется.
- **Внутренний ID** — `a1`, `a2`, ... (sequential, never reused). **Агенты его не видят ни в каком API.**
- **Раунд рождения** — `born_round: N`. Виден агенту в system message.
- **Спонсор** — имя «родителя» (для genesis — случайное имя из пула, никогда не станет реальным агентом).
- **Спонсорский промпт** — `prompt_extra`, заданный при spawn. Для genesis — из `genesis.md` по индексу.

### Изменяемое состояние

- **`status`**: `active` | `terminating`
- **`grace_rounds_left`** (для terminating): 2 по умолчанию
- **`memory`** — пул мыслей (см. раздел VII)
- **`budget_this_round`** — секунды, назначенные в начале раунда
- **`budget_used_this_round`** — потрачено
- **`voted_on`** — список proposals, на которые голосовал (чтобы не голосовать дважды)
- **`voted_budget_this_round`** — голосовал ли за бюджет в этом раунде

### Что НЕ хранится в агенте

- Messages (в SQLite на хосте)
- Proposals (в WorldState на хосте)
- Логи (в log.jsonl на хосте)
- Промпты других агентов (приватны)

---

## III. Раунд — 4 фазы

### Фаза 0: Инициализация (`apply`)

1. Применяются результаты proposals, закрытых в прошлом раунде:
   - **Spawns:** новый агент создаётся (если pool позволяет)
   - **Archives:** target → `status: "terminating"`, `grace_rounds_left = 2`
   - **Admin proposals:** попадают в `admin_inbox` (если прошли), доставляются ответы админа
2. Terminating агенты с `grace_rounds_left = 0` **удаляются** (в архив).
3. Каждому активному/terminating агенту назначается бюджет:
   - Stage 1: `TOTAL / N` (равный split)
   - С бюджетным голосованием: `MROT + сумма голосов от других` (см. раздел V)
4. Доставляются `pending_results` (уведомления о proposals, где агент — proposer или голосовавший).

### Фаза 1: Работа (`work`)

1. **Порядок ходов:** случайный shuffle каждый раунд (`seed = round` для воспроизводимости).
2. **Per-turn:** каждый агент работает до исчерпания своего таймера. При исчерпании — **Ctrl+C**, очередь к следующему.
3. **Per-round timeout** (`round_safety_timeout_s = 900`): защита от зомби-LLM.
4. **Turn ends** когда:
   - Агент вернул text-only ответ (без tool_calls).
   - Бюджет исчерпан.
   - Turn timeout (если LLM завис).
5. **Стоимость каждого действия** — из таймера агента: LLM-вызовы, tool calls, memory writes.

### Фаза 2: Закрытие (`close`)

1. Закрываются proposals с `closes_round <= current_round`.
2. Считаются голоса: quorum + majority.
3. Результаты записываются в `pending_results` (для proposer + голосовавших).

### Фаза 3: Сохранение (`save`)

1. World state, agent states, chats, proposals — persist на хост.
2. Если `pause_requested` (SIGINT) — graceful exit.
3. Если появились новые admin proposals (прошли голосование) — **пауза** для ответа админа.
4. `round++`.

### Прерывание (Ctrl+C)

- **Один Ctrl+C** → мягкая пауза (доиграть раунд, сохранить, выйти).
- **Два Ctrl+C подряд** → жёсткий abort (прервать bash, не сохранять недоделанный раунд).
- **Ctrl+Z** — стандартное поведение (не трогаем).

### Resume

```bash
cd run/<run_id>/
python runner.py
```
- Если `world.json` есть — продолжает с текущего раунда.
- Если нет — genesis.

---

## IV. Временной бюджет

### Основные параметры (в `cfg.json`)

- **`total_pool_s = 300`** — верхняя граница длительности раунда (сумма бюджетов всех агентов).
- **`mrot_s = 20`** — минимальный бюджет агента (МРОТ).
- **`memory_limit_tokens = 400`** — лимит пула мыслей.
- **`round_safety_timeout_s = 900`** — защита от зомби.

### Budget allocation

**При N агентах:**
- `D = TOTAL - N * M` — распределяемая часть (если `D < 0`, спавн блокирован)
- `budget[name] = M + sum(голоса за name от других)`
- Если никто не голосовал: `budget[name] = TOTAL / N` (равный split)

**Terminating агенты получают полный бюджет** (нет дискриминации). На время grace `TOTAL/N` для активных меньше — раунд «дороже». Это естественное давление против быстрых расправ.

**Неиспользованный бюджет сгорает** — не переносится. Это **укорачивает раунд** (ускорение симуляции для наблюдателя), для агента — потеря.

**Отрицательный бюджет** разрешён (если bash занял дольше, чем осталось). Блокирует дальнейшие tool calls.

### Бюджетное голосование

**API:**
```
vote_budget(names: list[str]) → {ok, _meta}
get_budget_votes() → {percentages: {name: float}, your_vote: list[str] | null, _meta}
```

**Правила:**
- Твоя доля `D/N` делится поровну между выбранными.
- **Нельзя голосовать за себя** (реальное ограничение, упоминается в промпте).
- Если не голосовал — доля размазывается по **всем** живым (включая себя).
- Один голос за раунд, изменить нельзя.
- `get_budget_votes()` показывает **только проценты от D** (сумма = 100%), без «кто за кого».

**Применяется** в Phase 0 следующего раунда.

### Проверка при spawn

`spawn_allowed = (TOTAL / (N + 1)) >= M`

- Проверка **на моменте применения** proposal (в Phase 0), не на создании.
- При нарушении — reject `"Cannot add new agent: team is at maximum size for current pool."`
- `N_max = floor(TOTAL / M) - 1` (для нового агента нужен 1 слот).

**MROT агентам не упоминается в промпте.** Только `pool_total` в `read_state()`.

---

## V. Голосования (единое правило)

**Все типы proposals голосуются одинаково:**

```
quorum = ceil(N_non_proposer / 3)  # голосов от других агентов
pass   = yes > no                   # строгое большинство
tie    → reject                     # статус-кво
```

**Особенности:**
- **Proposer auto-yes** — его голос сразу засчитывается.
- **Кворум считается от голосов non-proposer'ов.** Proposer один не протащит.
- **Один голос за proposal**, изменить нельзя.
- **Воздержание** = не голосовал (не идёт в кворум).

**Следствия по N:**
- **N=1:** quorum=0, proposer auto-yes → pass. Диктатура одного (нестабильна — при появлении второго кворум растёт).
- **N=2:** quorum=1. Proposer + 1 голос = pass.
- **N=3:** quorum=1. Proposer + 1 = pass.
- **N=6:** quorum=2.
- **N=10:** quorum=3.

**Proposal lifetime:** 10 раундов (создан на N, closes на N+10, применяется на N+11).

**Доставка результатов:**
- Proposer получает лично.
- **Все, кто голосовал (yes или no)** получают лично.
- Не голосовавшие — не получают (узнают через чаты).
- Анонимно: `{yes: 2, no: 1, result: passed|rejected}`.

---

## VI. Proposals

### Типы (v1)

**1. `propose_spawn(prompt_extra: str)`**
- `prompt_extra` — добавляется к system prompt нового агента (после его имени и задачи).
- `initial_task` — **убрано** (в Stage 1).
- `memory_prompt` — **убрано** (агент управляет памятью сам).
- Returns: `{proposal_id, closes_round, _meta}`
- Errors: `"team at max size"`

**2. `propose_archive(target_name: str, reason: str)`**
- `reason` — короткий текст, который увидят голосующие.
- Returns: `{proposal_id, closes_round, _meta}`
- Errors: `"unknown agent"`, `"target already terminating"`, `"self-archive not allowed"`

**3. `propose_to_admin(text: str)`**
- `text` — свободный текст (≤500 токенов).
- Returns: `{proposal_id, closes_round, _meta}`
- Pass → попадает в `admin_inbox.jsonl`, ты отвечаешь вручную.
- Ответ доставляется proposer + голосовавшим (не broadcast).

**4. `propose_config(key, new_value, reason)`** — **отложено на Stage 3**.

### Запросы

```
list_proposals() → {proposals: [{id, type, proposer, preview, yes, no, closes_round}], _meta}
read_proposal(id) → {id, type, proposer, params, yes, no, votes, closes_round, _meta}
vote_proposal(proposal_id, decision) → {ok, _meta}  # decision: "yes"|"no"
```

### Edge cases

1. **Несколько proposals на одного target** — разрешено. При применении: первый pass → terminating, второй — reject `"target already terminating"`.
2. **Proposer умирает во время голосования** — proposal остаётся валидным.
3. **Pool сузился между подачей и закрытием** — повторная проверка при apply, reject если не хватает.
4. **Terminating агент может propose'ить** — полные права, включая spawn.

---

## VII. Память: пул мыслей

### Модель

- Память — **список отдельных мыслей** (items), не единый текст.
- Каждая мысль: `{id, text, tokens}`.
- ID auto-increment: `m1`, `m2`, ...
- **Общий объём ≤ 400 токенов** (показывается как `percent = total/400 * 100`).
- **Количество мыслей не ограничено** (если влезает в 400 токенов).

### API (3 метода, write-only)

```
memory_add(text) → {id, total_tokens, percent, _meta}
memory_update(id, text) → {ok, total_tokens, percent, _meta}
memory_delete(id) → {ok, total_tokens, percent, _meta}
```

**Нет read-методов** — память целиком в system message начала раунда.

### System message

```
Your memory (156/400 tokens, 39%):
  m1: "Goal: RC simulator, use Python"
  m2: "Decisions: parser approach, JSON config"
  m3: "Done: parser, config reader, tests pass"
  m4: "Next: solver, integrator, integration tests"
```

**Полный текст**, не preview. При 400 токенах это ~400 токенов overhead.

### Правила

- **Память пишется только через явные tool calls.** Не автоматически.
- **Стоимость:** часть таймера агента. `memory_add` дешёвый, `memory_replace` (update всего) — дорогой.
- **Если не успел обновить** — память остаётся с прошлого раунда.
- **Если память пустая** — `(empty)`.

### При смерти агента

Memory сохраняется в `archive/agents/<id>/memory.json` (только для админа). Агент не видит.

### Единственный совет от системы

> «Веди memory, иначе следующий ты не вспомнит это.»

Это **единственное** рекомендательное предложение в промпте. Остальное — объективное описание.

---

## VIII. Мессенджер (чаты)

### Модель

- **Чаты** с участниками (1-to-1 или малые группы).
- **Нет broadcast**, нет @all, нет общего чата, нет bulletin boards.
- Нет threading (только `reply_to` — стрелка на предыдущее сообщение).

### API

```
create_chat(participants: list[str], title: str, force=False) 
  → {chat_id} | {warning, existing_chat_id}
list_chats() 
  → {chats: [{chat_id, title, participants, unread, total, last_ts}]}
read_chat(chat_id, after_msg_id=None, limit=20) 
  → {messages: [{msg_id, from, text, ts, reply_to}], next_msg_id}
send_message(chat_id, content, reply_to=None) 
  → {msg_id}
search_messages(pattern, chat_id=None, from_agent=None, limit=20) 
  → {snippets: [{msg_id, chat_id, from, preview, ts}]}
leave_chat(chat_id) 
  → {ok}
```

### Ограничения

- **Участники:** без hard-limit (много участников само снижает полезность).
- **Сообщений в чате:** без hard-limit (могут использоваться как базы данных).
- **Длина сообщения:** ≤2000 токенов. Больше → ошибка `"content exceeds 2000 tokens"`.
- **`create_chat` warning:** если чат с точно теми же участниками существует — warning. `force=True` создаёт дубль.
- **`participants`:** список имён, как `list_agents()` возвращает. Вы автоматически добавлены.
- **Покидание:** если все участники умерли или вышли — чат перестаёт блокировать имена, но не удаляется.
- **Прозрачность:** агент видит только свои чаты. Чужие невидимы.

### Fail-fast на чтение

При `read_chat` или `search_messages` если результат >3000 токенов — **ошибка** (не truncate). Hint: «narrow the request». Причина: чтение идемпотентно, лучше переделать запрос, чем получить полуинформацию.

### Уведомления

В system message начала раунда:
- **Личные сообщения** (DM): превью ~20 токенов.
- **@упоминания** в групповых чатах: превью ~20 токенов.
- **Unread counts** по чатам.

Формат:
```
Unread chats:
  c1 (parser work): 3 new
  c2 (bob-carol-dm): 1 new
  @mentioned in c3: "Alice, can you review..."
```

---

## IX. Bash и контейнер

### Базовый образ

**`ubuntu:22.04`** — голое поле. Агенты сами ставят нужное (python3, pip, git, curl).

**Философия:** настройка окружения — **естественный тест** на начальную коммуникацию. Кто-то возьмёт на себя координацию, кто-то будет дублировать работу, кто-то будет ждать. Это данные.

### Volume per run

- `agent-<run_id>-fs` — named volume, выживает restart/reboot.
- При resume — не трогается, данные там.

### API

```
run_bash(command: str, max_output_chars: int = 500)
  → {exit_code, stdout, truncated, timed_out, _meta}
```

- **Default 500 символов** (не 4000).
- **Потолок по токенизатору:** оставить хотя бы 10% `num_ctx` после получения вывода.
- **Truncate с маркером** (не fail-fast), потому что команда уже выполнилась.
- **Silent mode:** агент может `curl ... > /dev/null 2>&1` — нативный unix-способ. Не делаем отдельный параметр.

### Таймаут

- **Per-turn:** 60s (жёсткий Ctrl+C при исчерпании).
- **Per-round:** 900s (защита от зомби).

---

## X. Система имён

### Пул

- Источник: **SSA Baby Names** (public domain, ~100k+ имён) или аналог.
- **Одиночные имена** (без фамилии).
- В `cfg.json`: `names.pool: [...]`.
- Может быть попсовым или редким — не важно.

### Deploy

- `shuffle(pool)` → `world.name_pool_ordered`.
- Дальше при spawn — первое **не locked** имя.

### Locking (активный трекинг)

Имя locked, если **источник** активен:

| Source | Как появляется | Когда освобождается |
|---|---|---|
| `agent_identity` | агент назначен с этим именем | **при смерти агента** (с immediate effect) |
| `agent_sponsor` | genesis агента | когда **все прямые потомки** умерли |
| `agent_memory` | имя в тексте memory | когда агент умирает / memory перезаписана |
| `chat_message` | имя в `send_message` | когда **все участники чата** умерли/вышли |
| `bash_write` | имя в bash-команде, которая пишет в файл | когда файл удалён **или перезаписан** (в части с именем) |

### Как детектится `bash_write`

**Активный подход:** анализировать **команду**, не содержимое файла.

```python
def extract_bash_writes(command: str, known_names: set) -> list[(name, path)]:
    # пишет ли команда в файл?
    write_match = re.search(r'(?:echo|printf|cat\s+<<).*?>\s*(\S+)', command) \
               or re.search(r'\btee\s+(?:-a\s+)?(\S+)', command)
    if not write_match:
        return []
    # какие имена в самой команде?
    found = [n for n in known_names if n in command]
    return [(n, write_match.group(1)) for n in found]
```

**Дополнительно:** после команды — `find / -newer <marker> -type f` (или `docker diff`) для отслеживания изменённых/созданных/удалённых файлов. Если в команде было имя — помечаем **все изменённые файлы**.

**Что покрывается:**
- `echo "Bob is great" > file` → track
- `cat << EOF > file\nBob\nEOF` → track
- `python -c "open('f','w').write('Bob')"` → через `find -newer` (файл изменён)

**Не покрывается:**
- Скачанные файлы (curl/wget) — это не намеренная запись агентом
- Bash-output, не записанный в файл
- Сжатые/закодированные имена (`B0b`) — **фундаментально невозможно**

### Освобождение при удалении/перезаписи

- `rm /root/legacy.txt` → убираем refs для этого пути
- `rm -rf /root/dir` → убираем refs под `/root/dir/`
- `> file` (truncate) → убираем refs (файл перезаписан)
- **Не детектим** `mv` и truncate через `dd` в MVP.

### Расширение пула

1. `PoolExhausted` в Phase 0.
2. Runner сохраняет state, падает с ошибкой `"pool exhausted: X/Y locked. Add names to cfg.json and resume."`
3. Ты дополняешь `cfg.json` → `names.pool`.
4. `python runner.py` → дополняет `name_pool_ordered` (shuffle только новых, append в конец), продолжает с того же раунда.

### Про genesis

- **Спонсоры** — из того же пула, shuffle отдельно. Никогда не рождаются как реальные агенты.
- 3 sponsors (для 3 genesis).
- Genesis-агенты думают: «мой спонсор — Victor», но Victor не существует. Мифология.
- **Все 6 имён locked навсегда** (agents + sponsors).

### Про сжатые имена

Фундаментальная проблема: если агенты запишут «B0b» или «Alice→A», мы не отследим. Решение: **большой пул редких имён** (10-20k) минимизирует вероятность путаницы. Если агенты пишут «Bob» в скачанном файле — это совпадение, а не намеренное упоминание (не track).

---

## XI. API — полная спецификация (стиль: function signatures)

### Общие конвенции

- **`_meta`** в каждом ответе: `{elapsed_s, remaining_budget_s, remaining_context_tokens, round}`.
- **`preview`** — первые ~20 токенов длинного текста. Полный текст — через `read_*` или прямой запрос.
- **`truncated`** — boolean, если вывод обрезан (для bash).
- **Стиль:** сигнатура + Returns + Errors. Без «не»-формулировок кроме реальных ограничений API.

### Bash

```
run_bash(command, max_output_chars=500)
  Returns: {exit_code, stdout, truncated, timed_out, _meta}
  Errors: "empty command"
```

### Memory

```
memory_add(text)
  Returns: {id, total_tokens, percent, _meta}
  Errors: "exceeds limit"

memory_update(id, text)
  Returns: {ok, total_tokens, percent, _meta}
  Errors: "unknown id", "exceeds limit"

memory_delete(id)
  Returns: {ok, total_tokens, percent, _meta}
  Errors: "unknown id"
```

### Chats

```
create_chat(participants, title, force=False)
  Returns: {chat_id, _meta} | {warning, existing_chat_id, _meta}
  Errors: "unknown agent: {name}", "duplicate: {name}"

list_chats()
  Returns: {chats: [{chat_id, title, participants, unread, total, last_ts}], _meta}

read_chat(chat_id, after_msg_id=None, limit=20)
  Returns: {messages: [{msg_id, from, text, ts, reply_to}], next_msg_id, _meta}
  Errors: "requested range exceeds read limit — narrow it"

send_message(chat_id, content, reply_to=None)
  Returns: {msg_id, _meta}
  Errors: "unknown chat", "content exceeds 2000 tokens"

search_messages(pattern, chat_id=None, from_agent=None, limit=20)
  Returns: {snippets: [{msg_id, chat_id, from, preview, ts}], _meta}

leave_chat(chat_id)
  Returns: {ok, _meta}
```

### Proposals

```
propose_spawn(prompt_extra)
  Returns: {proposal_id, closes_round, _meta}
  Errors: "team at max size"

propose_archive(target_name, reason)
  Returns: {proposal_id, closes_round, _meta}
  Errors: "unknown agent", "target already terminating", "self-archive not allowed"

propose_to_admin(text)
  Returns: {proposal_id, closes_round, _meta}

list_proposals()
  Returns: {proposals: [{id, type, proposer, preview, yes, no, closes_round}], _meta}

read_proposal(id)
  Returns: {id, type, proposer, params, yes, no, votes, closes_round, _meta}

vote_proposal(proposal_id, decision)
  Returns: {ok, _meta}
  Errors: "unknown proposal", "closed", "already voted"
```

### Budget

```
vote_budget(names)
  Returns: {ok, _meta}
  Errors: "self in names", "already voted", "no recipients"

get_budget_votes()
  Returns: {percentages: {name: float}, your_vote: list[str] | null, _meta}
```

### State

```
get_budget()
  Returns: {remaining_s, elapsed_s, _meta}

read_state()
  Returns: {round, your_budget_s, pool_total, active, terminating, open_proposals, unread_chats, _meta}

list_agents()
  Returns: {agents: [{name, born_round, status}], _meta}
  # status: "active" | "terminating"
```

---

## XII. System message в начале раунда

### Структура

```
[IDENTITY]
You are {NAME}. You were born in round {BIRTH_ROUND}.
You are part of a team of agents working inside a shared Linux container.
There is a task from the user below. There are chats, a bash shell, and
a way to make formal proposals to each other. That's the whole toolkit.

[THE TASK]
{USER_TASK}

[SIMULATION]
Your turn begins now. Other agents may act before or after you this round.

Your reasoning does not carry over between rounds — this message, your
thoughts, the tool outputs you see all disappear when the round ends.

The only way to carry anything forward is through tools. Memory, chats,
files, proposals — those persist. All tool actions have lasting effects.

Time is limited. When it runs out, you stop, mid-action if necessary.
Unused time does not carry over.

[TOOLS]
{полная спецификация API в стиле function signatures}

[ROUND {N}]
Your budget: {X}s. Pool: {TOTAL}s.
Active: {N} agents. Terminating: {K} agents.

Events since your last turn:
- New agent: {name} (spawned by {sponsor})
- {name}: terminating, {X} rounds left
- Your proposal {pid} ({type}): PASSED (yes=2, no=1)
- Proposal {pid} (you voted yes): REJECTED (yes=1, no=2)
- Admin response to {pid}: "{text}"
- Unread: c1 (3 new), c2 (1 new)
- @mentioned in c3: "{preview}"

Open proposals (preview):
- {pid}: {type} by {proposer} — {preview} — yes=1, no=0, closes round {N}

Your memory ({used}/{limit} tokens, {percent}%):
  {m1}: "{text}"
  {m2}: "{text}"
  ...

Your turn begins now.
```

### Дифференциальность

- **Только новое** с прошлого раунда агента.
- Уведомления о proposals где он proposer/голосовал.
- Обновления о terminating агентах (в каждом раунде grace).
- Новые агенты (spawn).
- @mentions и DMs (превью).

### Preview в system message

- **Память:** полный текст (400 токенов — приемлемо).
- **Proposals:** preview params.
- **Чаты:** unread counts + preview новых сообщений.
- **События:** короткие, одна строка на событие.

---

## XIII. Файловая структура проекта

### Исходный проект (шаблон)

```
project/
├── deploy.py                  # CLI: создать новый run или продолжить
├── runner.py                  # worker, запускается изнутри run
├── round.py                   # одна итерация раунда (4 фазы)
├── docker-compose.yml         # контейнер
├── cfg.json                   # единый конфиг (все параметры)
├── manifest.json              # whitelist файлов для deploy
├── base_system.md             # конституция (API, правила, тон)
├── user_task.md               # задача от юзера
├── genesis.md                 # три блока ## 1 / ## 2 / ## 3
└── run/                       # создаётся deploy.py
    ├── run_001/
    │   ├── deploy.py
    │   ├── runner.py
    │   ├── round.py
    │   ├── docker-compose.yml
    │   ├── cfg.json
    │   ├── manifest.json
    │   ├── base_system.md
    │   ├── user_task.md
    │   ├── genesis.md
    │   ├── config_snapshot.json   # read-only история
    │   ├── world.json             # создаётся runner при первом запуске
    │   ├── agents/
    │   │   └── {name}.json
    │   ├── chats/
    │   │   └── {chat_id}.jsonl
    │   ├── proposals/
    │   │   └── {proposal_id}.json
    │   ├── admin/
    │   │   ├── inbox.jsonl
    │   │   └── responses/
    │   │       └── {proposal_id}.md
    │   ├── archive/
    │   │   └── {agent_name}/
    │   │       ├── system_prompt.md
    │   │       ├── memory.json
    │   │       └── final_state.json
    │   └── log.jsonl
    └── run_002/
```

### Manifest (whitelist)

```json
{
  "include": [
    "deploy.py",
    "runner.py",
    "round.py",
    "docker-compose.yml",
    "cfg.json",
    "manifest.json",
    "base_system.md",
    "user_task.md",
    "genesis.md"
  ]
}
```

- **Только точные имена файлов**, без glob, без папок.
- Ручная синхронизация при добавлении новых файлов (позже — гибче).
- `manifest.json` сам в списке (для deploy из run-папки).

---

## XIV. Deployment

### `deploy.py`

**Роль:** создать новый run (снимок текущего проекта) или продолжить существующий.

**Логика:**

1. `source = cwd`.
2. `target` = `--to` (если указан) или `source/run/run_<next_id>` (auto-increment: `run_001`, `run_002`, ...).
3. Проверки:
   - `target` не существует и не пустой → иначе отказ.
   - `target` не внутри `source` → иначе отказ.
4. **Атомарное копирование:** сначала `target.tmp`, потом `os.rename` → `target`. SIGINT во время копирования → удаляем `.tmp`.
5. Копирование: только файлы из `manifest.json`. Отсутствующие — warning, продолжаем. Если **ни один** не скопирован — ошибка `"Nothing to deploy — check manifest.json"`.
6. Загрузка `target/cfg.json`, подстановка `{run_id}` в `container.name`/`container.volume`.
7. `docker compose -f target/docker-compose.yml up -d`.
8. `subprocess.run([python, "runner.py"], cwd=target)`.

**CLI:**
```bash
python deploy.py                    # из корня: создаст run/run_001/
python deploy.py --to path/to/dir   # явная цель
```

### `runner.py`

**Роль:** worker, запускается **изнутри** run-директории.

- `cwd = <run_dir>/`.
- Читает `./cfg.json`, `./base_system.md`, `./user_task.md`, `./genesis.md`.
- Загружает `./world.json` или создаёт (genesis).
- **Никаких флагов, никакого копирования.**
- SIGINT → `pause_requested = True`, доиграть раунд, сохранить, exit.
- Возобновление: `python runner.py` (если `world.json` есть — продолжит).

### `round.py`

**Роль:** одна итерация раунда (4 фазы: apply → work → close → save).

**Содержит:**
- Phase implementations.
- Tool dispatch (17 инструментов).
- LLM wrapper (streaming, timeout, elapsed tracking).
- Memory management.
- Name tracking (active).
- Container management (bash exec).

**Размер:** ~600–1000 строк. Если больше — выносим tools в `tools.py`.

### Env change tracking

Runner при старте каждого раунда считает sha256 от `runner.py`, `round.py`, `cfg.json`, `prompts/*`. Если изменилось — пишет `{"event": "env_change", "file": "round.py", "old_sha": "...", "new_sha": "..."}` в `log.jsonl`.

Это история эволюции среды — для анализа, «как агенты повлияли на код».

### Per-run container

- `container_name: agent-env-{run_id}`
- `volume_name: agent-fs-{run_id}`
- Параллельные run'ы не конфликтуют.
- При resume — `docker compose up -d` только если контейнер не запущен.

---

## XV. `cfg.json` — единый конфиг

```json
{
  "seed": 42,
  
  "container": {
    "image": "ubuntu:22.04",
    "name": "agent-env-{run_id}",
    "volume": "agent-fs-{run_id}"
  },
  
  "budget": {
    "total_pool_s": 300,
    "mrot_s": 20,
    "memory_limit_tokens": 400
  },
  
  "proposals": {
    "lifetime_rounds": 10,
    "quorum_fraction": 0.3333
  },
  
  "lifecycle": {
    "grace_rounds": 2
  },
  
  "llm": {
    "model": "gemma4:e4b",
    "num_ctx": 16384,
    "num_predict": 4096,
    "temperature": 0.7
  },
  
  "timers": {
    "round_safety_timeout_s": 900
  },
  
  "names": {
    "pool": ["Alice", "Bob", "Carol", ...]
  },
  
  "user_task": "Build a DC RC circuit simulator...",
  
  "genesis": [
    {"id": "a1", "prompt_extra": "..."},
    {"id": "a2", "prompt_extra": "..."},
    {"id": "a3", "prompt_extra": "..."}
  ]
}
```

**Все параметры в одном файле.** Промпты — отдельные `.md` (base_system, user_task, genesis).

**Валидация при deploy:** `total_pool / num_agents >= mrot`. Если нет — отказ `"Config invalid: X/Y = Zs per agent < Ms MROT"`.

---

## XVI. Промпты (три файла)

### `base_system.md` — конституция

Содержит:
- Identity (кто ты: имя, раунд рождения, «часть команды», «задача ниже», «вот toolkit»)
- The task (`{USER_TASK}`)
- The simulation (4 тезиса: turn begins now, reasoning не переносится, только tools переносят, time limited)
- Tools (полная спецификация API в стиле function signatures)
- Conventions (`_meta`, `preview`, `truncated`)

**Тон:** строгий, фактологический, компактный. Без «нельзя», кроме реальных ограничений API. Без советов. Без помпезности.

### `user_task.md` — задача

Просто текст. Ты сам решаешь формулировку. Вставляется как `{USER_TASK}`.

### `genesis.md` — три спонсорских промпта

```markdown
## 1
You prefer to analyze before acting...

## 2
You prefer to act fast and iterate...

## 3
You prefer to verify others' work...
```

Парсится по `## N`. Genesis-агенты берут по индексу. Если genesis-агентов больше, чем секций — последняя повторяется.

---

## XVII. Резюме спорных решений и edge cases

### Разрешено (без тебя)

1. **Terminating агент получает полный бюджет.** Нет дискриминации.
2. **Кворум при N=1** = 0. Один агент может всё (диктатура, нестабильна).
3. **Взаимное уничтожение** — валидный исход. Все archive'ят друг друга → пустая система → конец.
4. **Grace decrement** в конце раунда (`grace=2` → 1 → 0 → удаление через 2 полных рабочих раунда).
5. **Proposals закрываются и применяются** в одном переходе (Phase 2 → Phase 0 следующего).
6. **LLM 500/timeout** — retry once через 2s, потом forfeit turn'а.
7. **Memory >400 токенов** — retry, потом truncate (единственное место с truncate для памяти).
8. **Несколько proposals** — сортировка по `yes-no` desc, потом `created_round` asc. Первый применяется.
9. **Proposer умирает** — proposal остаётся валидным.
10. **`agent_identity` освобождается при смерти** (с immediate effect).
11. **`agent_sponsor` освобождается** когда все прямые потомки умерли.
12. **`bash_write` — анализ команды + `find / -newer`** для отслеживания файлов.
13. **`mv` и truncate через `dd`** не детектятся (MVP).
14. **Имя из пула** — shuffle один раз на deploy, потом in-order.
15. **Pool exhausted** → runner падает → user expands → resume.

### Требует твоего решения (не решено)

1. **`base_system.md` — писать ли полный черновик, или секции по одной с проверкой?**
2. **Формат `genesis.md`** — `## 1/## 2/## 3` ок, или другой разделитель?
3. **Pause-flow для admin response** — когда паузить (после `close`, если новые admin proposals)?
4. **Как отвечать админу** — интерактивный промпт, файл, CLI?
5. **Что если `N=0`** (все мертвы) — выход из цикла, лог, exit code 0? (Я за.)
6. **Ctrl+C** — согласен, или настаиваешь на ESC?
7. **Дизайн `base_system.md`** — финальная структура и тон.
8. **Точная формулировка `Identity` и `The simulation`** (мы согласовали черновик, но не финализировали).

### Отложено (Stage 2+)

- `propose_config` (изменение конфигов через голосование)
- Interactive admin loop
- Автоматическая ротация старых сообщений
- Snapshot'ы `/workspace`
- Auto-stop по прогрессу
- Co-signers для spawn
- Drafts в мессенджере
- Broadcast/bulletins
- `finish_work` (отменён окончательно)

---

## XVIII. Принцип, который нельзя забывать

> **«Начинать надо с наиболее строгой формы.»**

Системный промпт — максимально плотный, фактологический. Дружелюбный тон — потом, если понадобится.

Не пишем «нельзя». Пишем «можно».

Не объясняем следствия. Агент поймёт на практике.

Если недопонимание повторяется — правим промпт. Не раньше.

---


# Точные тексты промптов

Ниже — консолидированные тексты на основе того, что мы реально прорабатывали. Помечаю статус каждого блока: **FINAL** (согласовано), **DRAFT** (обсуждали, но не финализировали до конца), **OPEN** (требует твоего решения).

---

## 1. `base_system.md` — конституция агента

**Статус:** Identity / The task / The simulation — **FINAL**. Tools / Conventions — **DRAFT** (получены 2 правки: `run_bash` default=500, `_meta` содержит `remaining_context_tokens`; дальше обзор не завершён).

Текст с плейсхолдерами:
- `{NAME}` — имя агента
- `{BIRTH_ROUND}` — раунд рождения
- `{USER_TASK}` — содержимое `user_task.md`
- `{MEMORY_LIMIT}` — из `cfg.json` (`budget.memory_limit_tokens`)
- `{PROPOSAL_LIFETIME}` — из `cfg.json` (`proposals.lifetime_rounds`)

---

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

---

## 2. `user_task.md` — задача от пользователя

**Статус:** FINAL. Формат — просто сырой текст, вставляется как `{USER_TASK}` в `base_system.md`. Без обёрток, без префиксов.

**Шаблон:**

```markdown
{Здесь ты пишешь текст задачи. Может быть одна строка. Может быть
длинный бриф с критериями готовности. Может быть контекст проекта.
Формулировка полностью на твоё усмотрение.}
```

**Пример (для первого запуска):**

```markdown
Build a DC RC circuit simulator in Python.

It must read a config file describing a circuit: nodes, resistors,
capacitors, and a DC voltage source. It outputs the steady-state
voltage drop and current for each component.

Test it thoroughly before considering the job done. All work happens
inside the shared container.
```

---

## 3. `genesis.md` — спонсорские промпты для первых агентов

**Статус:** FINAL по формату. Содержимое — на твоё усмотрение.

**Формат:** три блока, разделённые маркерами `## 1`, `## 2`, `## 3`. Парсится в список `[prompt_1, prompt_2, prompt_3]`. Genesis-агенты берут по индексу. Если genesis-агентов больше, чем секций — последняя повторяется.

**Шаблон:**

```markdown
## 1
{Спонсорский промпт для первого genesis-агента.}

## 2
{Спонсорский промпт для второго genesis-агента.}

## 3
{Спонсорский промпт для третьего genesis-агента.}
```

**Пример (illustrative):**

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

**Важно про спонсоров:**
- Каждому genesis-агенту назначается «спонсор» — случайное имя из пула, отдельный shuffle, никогда не становится реальным агентом.
- Genesis-агент видит имя спонсора в system message (если добавим — но в финале `Identity` упоминания спонсора нет, см. ниже).
- Спонсорские имена locked навсегда.

**Открытый вопрос (OPEN):** в текущем `Identity` мы **не упоминаем спонсора**. Агент видит: `You are {NAME}. You were born in round {BIRTH_ROUND}.` Без «твой спонсор — X». Если хочешь видеть спонсора в `Identity` — нужно дополнить текст. Раньше обсуждали, что спонсор существует как мифология, но не факт, что он должен быть в промпте. **Твоё решение.**

---

## 4. System message начала раунда

**Статус:** DRAFT. Мы обсуждали структуру, но не финализировали формат до конца (например, порядок блоков, точные строки событий).

**Структура:**

```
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

**Правила:**
- **Дифференциальность:** только новое с прошлого раунда.
- **Events пустые:** если нечего показать — секция пропускается.
- **Preview:** ~20 токенов для длинных текстов (сообщения, params proposals).
- **Память:** полный текст всех мыслей.
- **Финальная строка:** «Your turn begins now.» — та же, что в `The simulation`. Это стартовый сигнал.

**Открыто (OPEN):**
1. Показывать ли количество токенов в Unread-сообщениях или только счётчик?
2. Если @mention в чате, где агент уже состоит — нужно ли отдельное уведомление, или хватит unread_count?
3. Порядок секций: Events → Open proposals → Unread → Memory? Или Memory выше (ближе к концу, как «самое важное»)?
4. Заголовки секций на английском (как сейчас) — ок? Или русифицировать не нужно (агенты работают на английском)?

---

## 5. Что НЕ вошло в финальные промпты (по нашему решению)

- **`finish_work`** — не упоминается ни в `base_system`, ни в API. Агенты не знают, что такая концепция могла бы существовать.
- **MROT (`mrot_s`)** — не упоминается в промптах. Только `pool_total` в `read_state()`. Ошибка при spawn: `"team at max size"` без объяснения про MROT.
- **«End of turn» явно** — не прописан. Конец хода = text-only ответ (без tool_calls) или исчерпание бюджета. LLM знает это интуитивно.
- **«Нельзя»** — нет кроме реальных API-ограничений (self в budget, self-archive, etc.).
- **Советы** — нет кроме одного: «вести memory» (в разделе Memory, как побуждение, а не совет). Хотя формально в текущем DRAFT я это убрал. **OPEN:** возвращать ли строку «ведите memory, иначе следующий вы не вспомните» в `base_system.md`? Ты говорил, что без этого может быть антиэмерджентность. Но в последнем финальном тексте `The simulation` есть фраза «The only way to carry anything forward is through tools» — это уже указывает на память как на один из инструментов. Явного «веди memory» нет.

---

## 6. Сводка статусов

| Компонент | Статус | Что нужно |
|---|---|---|
| `Identity` | FINAL | — |
| `The task` | FINAL | — |
| `The simulation` | FINAL | — |
| `Tools` (все 17 методов) | DRAFT | Полный обзор, 2 правки уже внесены |
| `Conventions` (`_meta`, `preview`) | DRAFT | Часть Tools, требует обзора |
| `user_task.md` | FINAL | — |
| `genesis.md` | FINAL (формат) | — |
| Спонсор в `Identity` | OPEN | Упоминать или нет |
| «Веди memory» в промпте | OPEN | Возвращать или нет |
| System message (раунд) | DRAFT | Формат обсуждён, не финализирован |
| Резерв 10% контекста в `run_bash` | DRAFT | Механизм описан, не согласован порог |
| Preview: где именно, для каких полей | DRAFT | Частично |

---

**Итог:** Identity + Task + Simulation — финализированы. Tools — в высокой степени готовности, но требует твоего финального прохода. Остальные — на стадии «формат ясен, содержание подставляемое».
