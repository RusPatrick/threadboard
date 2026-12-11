# Облачная доска: как треды с ней работают

Доска — страница на claude.ai со своей базой (artifact slug `a89425f5-9aa1-4f83-81ea-b13e2ee56451`,
<https://claude.ai/artifact/MpNmpHbse6hkn8WHmzwXvQ>). Исходник страницы: `cloud/board.html`.
Треды читают и пишут базу инструментами `db_query`, `db_get`, `db_write` и берут только нужное, а не всю доску.

## Коллекции

| Путь | Поля |
| --- | --- |
| `cards/{id}` (лёгкая строка) | `kind` task/brief/idea/decision/discussion, `status` idea/ready/queued/work/wait/answered/done/rejected/taken/note, `title` 2–5 слов, `summary`, `lane`, `parent`, `thread`, `needs` (ждёт владельца), `prio`, `at`, `upd` |
| `details/{id}` (тяжёлое) | `owner_words`, `origin`, `sections` [{h,text}], `checks` [{text,done}], `questions` [{id,text,options,recommended,why,asked_by,answer}], `reject_reason`, `history` [{at,actor,type,text}] не больше 40 |
| `lanes/{id}` | `title`, `branch`, `repo`, `folder`, `note`, `hidden`, `merged`, `thread`, `ord`, `at` |
| `inbox/{id}` | `card`, `from`, `to`, `kind` ok/redo/answer/start/revise/reject/question/note/message, `text`, `data`, `at`, `done`, `note` |

`id` = время в мс по основанию 36 плюс 2 случайных символа. Время везде в мс.
`thread` = название треда; координатор — `coordinator`; владелец — `owner`.

## Чтение (дёшево)

- Начало хода: `db_query inbox where to==<тред>, done==false` и `db_query cards where thread==<тред>`.
- Что ждёт владельца: `cards where needs==true`. Очередь: `cards where status==queued orderBy prio`.
- `details/{id}` читать только для карточки, с которой работаешь.

## Запись

- Новая карточка: один `db_write` с двумя `set` (`cards/{id}` и `details/{id}`). Растёт от карточки, где тема прозвучала (`parent`).
  Перед идеей или задачей: `db_query cards where kind==idea` (и task) и сверить заголовки, включая `rejected`.
- Начал работу по слову владельца: `kind task, status work, thread = я`, полоса `lanes/{id}` по ветке.
- На проверку: `cards` → `status wait, needs true`; `details` → разделы «Что было», «Что стало», 1–4 `checks` простыми словами.
- Вопрос владельцу: добавить в `details.questions` (с `ifVersion`), `cards.needs = true`. Статус не менять: `wait` бывает только у task/brief с шагами проверки, карточка-решение остаётся `note`. `recommended` — номер варианта с нуля.
- Выполнил входящее: `inbox/{id}` → `done true, note`. Только свои (`to` = я).
- Координатор раздаёт очередь: `cards` → `status work, thread, lane`; входящее `start`/`redo` → `done`.
- Сообщение другому треду: `inbox` с `from` = я, `to` = он.
- Нельзя: ставить `done`, `rejected`, `queued` (это делает только страница по кнопке владельца), трогать чужие входящие.
- Каждая запись в существующий документ — с `ifVersion` из последнего чтения; отказ = перечитать и повторить.

## Пробуждение

Страница объявляет capability `comments`. Каждое действие владельца (OK, доработка, ответ, «взять в работу»,
правки, вопрос, сообщение, идея) кроме записи в базу вызывает `comments.sendToClaude` в одной ветке комментариев
(её id лежит в `meta/wake`). Это будит чат, который следит за страницей: тред-диспетчер «Доска задач».
Диспетчер читает `inbox where done==false` и будит адресата: координатора или тред из реестра
`threads/<cmsg id треда>` `{name, role, at}` (пути в базе только ASCII, поэтому ключ — id треда, имя в поле).
Если отправить комментарий не вышло, страница пишет «Claude не разбужен», и входящее ждёт обычной проверки.
