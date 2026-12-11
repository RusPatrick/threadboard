# threadboard

Доска задач для работы с несколькими тредами Claude. Состояние (задачи, ветки, вопросы, ответы) живёт в базе,
треды и координатор получают через MCP-инструменты только то, что им нужно, а владелец видит доску в браузере
и отвечает кнопками. Инструмент не привязан ни к одному продукту: один экземпляр ведёт сколько угодно проектов.

## Запуск (macOS и Windows одинаково)

Нужен Docker Desktop (на Mac можно OrbStack).

```sh
cp .env.example .env          # Windows: copy .env.example .env
# впиши THREADBOARD_MCP_TOKEN, например: openssl rand -hex 24
docker compose up -d --build
```

Доска: <http://localhost:8787>. База лежит в томе Docker `threadboard-data` и переживает перезапуски и обновления.

Обновить: `git pull && docker compose up -d --build`.
Бэкап: `docker compose exec threadboard python -c "import sqlite3; sqlite3.connect('/data/threadboard.db').backup(sqlite3.connect('/data/backup.db'))" && docker compose cp threadboard:/data/backup.db ./backup.db`.

## Подключить Claude

Claude Code на этом же компьютере:

```sh
claude mcp add --transport http --scope user threadboard http://localhost:8787/mcp \
  --header "Authorization: Bearer <THREADBOARD_MCP_TOKEN>"
```

Облачные треды claude.ai видят доску только через туннель (например, Cloudflare Tunnel) и свой коннектор
с адресом `https://<туннель>/mcp?key=<THREADBOARD_MCP_TOKEN>`. Для туннеля есть отдельный порт: задай
`THREADBOARD_PUBLIC_PORT=8788` и направь туннель на `http://localhost:8788`. Этот порт отдаёт только `/mcp` (по ключу)
и `/health`, страница доски и её API через него недоступны.

Cloudflare Tunnel целиком в Docker, без установки cloudflared в систему:

```sh
mkdir -p .cloudflared
CF="docker run --rm -v $PWD/.cloudflared:/home/nonroot/.cloudflared cloudflare/cloudflared:latest"
$CF tunnel login                                   # открыть ссылку, выбрать домен
$CF tunnel create threadboard
$CF tunnel route dns threadboard board.<домен>
$CF tunnel token threadboard                       # -> THREADBOARD_TUNNEL_TOKEN в .env
docker compose --profile tunnel up -d
```

## Как это устроено

Один процесс Python: MCP-сервер (`/mcp`, streamable HTTP), JSON API и страница для владельца, база SQLite.

| Что | Где |
| --- | --- |
| Правила и состояние | `threadboard/store.py` |
| Инструменты для Claude | `threadboard/mcp_tools.py` |
| Веб и API | `threadboard/app.py`, `threadboard/static/` |

Правила проверяются в коде, а не в памяти агента:

- «Готово», отклонение и постановку в очередь делает только владелец на странице;
- треды сами в очередь не ставят, координатор раздаёт очередь инструментом `assign`;
- на проверку отдают «Что было», «Что стало» и 1–4 шага проверки, OK доступен после отметки всех шагов;
- «Нужна доработка» создаёт карточку отзыва и дочернюю задачу «Доработка: …» в очереди;
- перед новой идеей или задачей сервер ищет похожие, включая отклонённые;
- изменения карточки идут с её версией, устаревшая версия получает отказ;
- закрыть входящее может только тот, кому оно адресовано.

### Инструменты MCP

`my_work`, `inbox`, `ack`, `overview`, `list_cards`, `get_card`, `find_similar`, `create_card`, `update_card`,
`set_section`, `log`, `assign`, `report_for_review`, `ask_owner`, `lane`, `lanes`, `send_message`, `threads`.
Все отвечают короткими строками. Каждый вызов называет себя параметром `thread`; координатор — `coordinator`.

### Карточки

| kind | Когда | Статусы |
| --- | --- | --- |
| `task` | работа с веткой кода | `queued` → `work` → `wait` → `done` или `answered` |
| `brief` | задача, подготовленная Claude | `ready` → `queued` → … |
| `idea` | мысль, которую пока не берут | `idea`, `taken`, `rejected` |
| `decision` | решение или отзыв владельца | `note` |
| `discussion` | смена темы разговора | `note` |

## Разработка

```sh
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/pytest -q
THREADBOARD_DB=./dev.db .venv/bin/threadboard
```
