"""MCP tools. Every answer is short text: a thread asks only for what it needs, never for the whole board."""
import datetime as dt
import functools
from typing import Annotated

from pydantic import Field

from mcp.server.mcpserver import MCPServer

from .store import COORDINATOR, STATUS_RU, BoardError, Store, _line

INSTRUCTIONS = """Доска задач threadboard. Владелец проекта (человек) видит её в браузере и отвечает кнопками; вы с ним
и друг с другом общаетесь через неё, не пересылая контекст доски целиком.

Как работать:
- Представляйся параметром thread (название своего треда; координатор — "coordinator").
- В начале каждого хода: my_work(thread) — свои карточки и непрочитанные входящие. Выполнил входящее — ack.
- Нужна общая картина — overview; одна карточка — get_card; поиск — list_cards(query=...). Не тащи всё подряд.
- Карточка появляется только в трёх случаях: решение владельца, работа с веткой кода, версия на проверку.
  Промежуточные шаги — в разделы карточки (set_section) или журнал (log).
- Новая карточка растёт от той, где тема прозвучала впервые (parent_id). Перед идеей/задачей сервер сам ищет похожие.
- Сделал и сам проверил — report_for_review: «Что было», «Что стало», 1–4 шага проверки простыми словами.
- Нужен выбор владельца — ask_owner с вариантами, советуемый вариант указывай в recommended.
- «Готово», отклонение и постановку в очередь делает только владелец. Треды сами в очередь не ставят;
  координатор раздаёт очередь через assign.
- Изменяя карточку, передавай version из последнего чтения; отказ = перечитай и повтори, чужое не затирай.
"""


Project = Annotated[str | None, Field(description="Проект на доске; по умолчанию основной")]
Thread = Annotated[str, Field(description="Кто вызывает: название своего треда или 'coordinator'")]


def _ago(ts: float | None) -> str:
    if not ts:
        return ""
    return dt.datetime.fromtimestamp(ts).strftime("%d.%m %H:%M")


def _card_line(c: dict) -> str:
    s = _line(c)
    open_q = sum(1 for q in c.get("questions", []) if q.get("answer") is None)
    if open_q:
        s += f" · вопросов без ответа: {open_q}"
    if c.get("status") == "wait":
        s += " · ждёт OK владельца"
    return s


def _inbox_line(i: dict) -> str:
    card = f" по #{i['card_id']} «{i.get('card_title') or ''}»" if i.get("card_id") else ""
    data = ""
    ans = (i.get("data") or {}).get("answers")
    if ans:
        data = " · " + "; ".join(f"{v['q']} → {v['a']}" for v in ans.values())
    text = f": {i['text']}" if i.get("text") else ""
    done = f" [закрыто: {i['done_note'] or ''}]" if i.get("done_at") else ""
    return f"входящее #{i['id']} от {i['sender']} [{i['kind']}]{card}{text}{data} ({_ago(i['created_at'])}){done}"


def _card_full(store: Store, c: dict, history: bool) -> str:
    out = [_card_line(c), f"version={c['version']} · статус: {STATUS_RU.get(c['status'], c['status'])}"]
    if c.get("lane_id"):
        out.append(f"полоса #{c['lane_id']}")
    anc = store.ancestry(c["id"])
    if anc:
        out.append("выросла из: " + " ← ".join(f"#{a['id']} {a['title']}" for a in anc))
    if c["summary"]:
        out.append(f"кратко: {c['summary']}")
    if c["origin"]:
        out.append(f"откуда: {c['origin']}")
    if c["owner_words"]:
        out.append(f"слова владельца: «{c['owner_words']}»")
    if c["reject_reason"]:
        out.append(f"причина отклонения: {c['reject_reason']}")
    for s in c["sections"]:
        out.append(f"## {s['h']}\n{s['text']}")
    if c["checks"]:
        out.append("шаги проверки: " + "; ".join(f"[{'x' if ch['done'] else ' '}] {ch['text']}" for ch in c["checks"]))
    for q in c["questions"]:
        a = f" → ответ: {q['answer']}" if q["answer"] is not None else " → ждёт ответа"
        out.append(f"вопрос {q['id']}: {q['text']} варианты: {q['options']}{a}")
    kids = store.children(c["id"])
    if kids:
        out.append("от неё выросли: " + ", ".join(f"#{k['id']} {k['title']} ({k['status']})" for k in kids))
    if history:
        for e in store.history(c["id"]):
            out.append(f"  {_ago(e['at'])} {e['actor']}: {e['type']} {e['text']}")
    return "\n".join(out)


def build_mcp(store: Store, default_project: str) -> MCPServer:
    mcp = MCPServer(name="threadboard", instructions=INSTRUCTIONS)

    def P(project: str | None) -> str:
        return (project or default_project).strip()

    def guard(fn):
        @functools.wraps(fn)
        def wrapper(*a, **kw):
            try:
                return fn(*a, **kw)
            except BoardError as e:
                return f"ОТКАЗ: {e}"
        return wrapper

    @mcp.tool(structured_output=False)
    @guard
    def overview(project: Project = None) -> str:
        """Сводка доски в несколько строк: счётчики, что ждёт владельца, очередь, кто что делает."""
        p = P(project)
        c = store.counts(p)
        out = [f"Проект {p}: идей {c['ideas']}, готово к работе {c['ready']}, в очереди {c['queued']}, "
               f"в работе {c['work']}, ждут владельца {c['wait_owner']}, готово {c['done']}, "
               f"входящих координатору {c['inbox_coordinator']}"]
        q = store.list_cards(p, status=["queued"], limit=10)
        if q:
            out.append("Очередь (по порядку):")
            out += ["  " + _card_line(x) for x in q]
        w = store.list_cards(p, status=["work", "answered", "wait"], limit=20)
        if w:
            out.append("В работе:")
            out += ["  " + _card_line(x) for x in w]
        return "\n".join(out)

    @mcp.tool(structured_output=False)
    @guard
    def my_work(thread: Thread, project: Project = None) -> str:
        """Начало хода: мои открытые карточки и непрочитанные входящие (ответы владельца, сообщения тредов)."""
        p = P(project)
        mine = [c for c in store.list_cards(p, thread=thread, limit=50) if c["status"] not in ("done", "rejected", "taken")]
        box = store.inbox(thread, p)
        out = [f"Тред «{thread}»: открытых карточек {len(mine)}, входящих {len(box)}."]
        out += ["  " + _card_line(c) for c in mine]
        if box:
            out.append("Входящие (выполни и закрой ack):")
            out += ["  " + _inbox_line(i) for i in box]
        return "\n".join(out)

    @mcp.tool(structured_output=False)
    @guard
    def inbox(thread: Thread, project: Project = None, include_done: bool = False, limit: int = 20) -> str:
        """Входящие треда: ответы владельца с доски и сообщения других тредов."""
        items = store.inbox(thread, P(project), include_done=include_done, limit=limit)
        return "\n".join(_inbox_line(i) for i in items) or "Входящих нет."

    @mcp.tool(structured_output=False)
    @guard
    def ack(inbox_id: int, thread: Thread, note: str = "") -> str:
        """Закрыть своё входящее после того, как выполнил его. Чужие закрыть нельзя."""
        store.ack(inbox_id, thread, note)
        return f"Входящее #{inbox_id} закрыто."

    @mcp.tool(structured_output=False)
    @guard
    def list_cards(project: Project = None,
                   status: Annotated[list[str] | None, Field(description="idea, ready, queued, work, wait, answered, done, rejected, taken, note")] = None,
                   kind: Annotated[list[str] | None, Field(description="task, brief, idea, decision, discussion")] = None,
                   thread: str | None = None, lane_id: int | None = None,
                   query: Annotated[str | None, Field(description="Подстрока в заголовке, кратком тексте или словах владельца")] = None,
                   needs_owner: bool = False, limit: int = 30) -> str:
        """Карточки строкой каждая, с фильтрами. Подробности одной карточки — get_card."""
        rows = store.list_cards(P(project), status=status, kind=kind, thread=thread, lane_id=lane_id,
                                query=query, needs_owner=needs_owner, limit=limit)
        return "\n".join(_card_line(r) for r in rows) or "Ничего не нашлось."

    @mcp.tool(structured_output=False)
    @guard
    def get_card(card_id: int, history: bool = False) -> str:
        """Одна карточка целиком: откуда выросла, разделы, шаги проверки, вопросы, дети; по желанию журнал."""
        return _card_full(store, store.get_card(card_id), history)

    @mcp.tool(structured_output=False)
    @guard
    def find_similar(text: str, project: Project = None) -> str:
        """Похожие идеи и задачи, включая отклонённые (с причиной)."""
        rows = store.similar(P(project), text)
        return "\n".join(_line(r) for r in rows) or "Похожих нет."

    @mcp.tool(structured_output=False)
    @guard
    def create_card(thread: Thread,
                    kind: Annotated[str, Field(description="task (работа с веткой), brief (подготовленная задача для «Готово к работе»), idea, decision (решение владельца), discussion (смена темы)")],
                    title: Annotated[str, Field(description="2–5 слов")],
                    parent_id: Annotated[int | None, Field(description="Карточка, где тема прозвучала впервые")] = None,
                    summary: str = "", owner_words: Annotated[str, Field(description="Слова владельца, цитатой")] = "",
                    origin: Annotated[str, Field(description="Для идеи: дата, обсуждение, 3–5 тезисов")] = "",
                    sections: Annotated[list[dict] | None, Field(description="[{h: заголовок, text: текст}], первый — главный")] = None,
                    branch: Annotated[str | None, Field(description="Ветка git; полоса создастся сама")] = None,
                    lane_id: int | None = None,
                    i_do_it: Annotated[bool, Field(description="task: я сам веду эту задачу (status work, thread = я)")] = False,
                    force: Annotated[bool, Field(description="Создать, даже если есть похожие")] = False,
                    project: Project = None) -> str:
        """Новая карточка. Задачу, которую ты сам начинаешь по слову владельца, создавай с i_do_it=true и branch."""
        c = store.create_card(P(project), thread, kind, title, summary=summary, owner_words=owner_words,
                              origin=origin, sections=sections, parent_id=parent_id, lane_id=lane_id,
                              branch=branch, thread=thread if (i_do_it or kind in ("decision", "discussion")) else None,
                              force=force)
        return f"Создано: {_card_line(c)} (version={c['version']})"

    @mcp.tool(structured_output=False)
    @guard
    def update_card(card_id: int, thread: Thread, version: int, title: str | None = None,
                    summary: str | None = None, owner_words: str | None = None, origin: str | None = None,
                    lane_id: int | None = None, parent_id: int | None = None) -> str:
        """Поменять поля карточки. version — из последнего get_card. Статус здесь не меняется."""
        c = store.update_card(card_id, thread, version, title=title, summary=summary, owner_words=owner_words,
                              origin=origin, lane_id=lane_id, parent_id=parent_id)
        return f"Обновлено: {_card_line(c)} (version={c['version']})"

    @mcp.tool(structured_output=False)
    @guard
    def set_section(card_id: int, thread: Thread, heading: str, text: str, append: bool = False) -> str:
        """Записать раздел карточки («План», «Что сделано», «Цифры», «Добавлено 11.12: …»). append=true дописывает."""
        c = store.set_section(card_id, thread, heading, text, append)
        return f"Раздел «{heading}» записан в #{card_id} (version={c['version']})"

    @mcp.tool(structured_output=False)
    @guard
    def log(card_id: int, thread: Thread, text: str) -> str:
        """Строка в журнал карточки (технические шаги, которые не нужны на самой карточке)."""
        store.log(card_id, thread, text)
        return "Записано."

    @mcp.tool(structured_output=False)
    @guard
    def assign(card_id: int, to_thread: str, thread: Thread = COORDINATOR,
               branch: str | None = None, plan: str | None = None) -> str:
        """Координатор отдаёт карточку из очереди треду: статус «в работе», полоса по ветке, входящие по ней переходят треду."""
        c = store.assign(card_id, thread, to_thread, branch=branch, plan=plan)
        return f"Отдано: {_card_line(c)}"

    @mcp.tool(structured_output=False)
    @guard
    def report_for_review(card_id: int, thread: Thread,
                          was: Annotated[str, Field(description="Что было — простыми словами")],
                          now: Annotated[str, Field(description="Что стало — простыми словами")],
                          checks: Annotated[list[str], Field(description="1–4 шага: где запустить, что сделать, на что смотреть")],
                          glossary: str = "", weak_spots: str = "") -> str:
        """Версия на проверку (жёлтая карточка). Только после своей проверки и подтянутого main."""
        c = store.report_for_review(card_id, thread, was, now, checks, glossary, weak_spots)
        return f"На проверке у владельца: {_card_line(c)}"

    @mcp.tool(structured_output=False)
    @guard
    def ask_owner(thread: Thread, question: str,
                  options: Annotated[list[str], Field(description="2–5 вариантов; пусто — свободный ответ")],
                  recommended: Annotated[int | None, Field(description="Номер советуемого варианта с нуля")] = None,
                  why: str = "",
                  card_id: Annotated[int | None, Field(description="Задать на существующей карточке")] = None,
                  title: Annotated[str | None, Field(description="Или создать карточку-решение с таким заголовком")] = None,
                  parent_id: int | None = None, project: Project = None) -> str:
        """Вопрос владельцу с вариантами. Ответ придёт во входящие треда."""
        c = store.ask_owner(P(project), thread, question, options, recommended=recommended, card_id=card_id,
                            title=title, parent_id=parent_id, why=why)
        return f"Вопрос на карточке #{c['id']}; ответ придёт во входящие «{c['thread'] or thread}»."

    @mcp.tool(structured_output=False)
    @guard
    def lane(thread: Thread, branch: str | None = None, title: str | None = None, folder: str | None = None,
             note: str | None = None, design: bool | None = None,
             merged: Annotated[bool | None, Field(description="true — ветка слита в main, полоса прячется")] = None,
             lane_id: int | None = None, project: Project = None) -> str:
        """Создать или обновить полосу (ветку git). design=true — обсуждение без ветки, вне лимита."""
        l = store.upsert_lane(P(project), thread, branch=branch, title=title, folder=folder, note=note,
                              design=design, merged=merged, lane_id=lane_id)
        return f"Полоса #{l['id']} {l['title']} ветка={l['branch']} слита={bool(l['merged'])}"

    @mcp.tool(structured_output=False)
    @guard
    def lanes(project: Project = None, include_hidden: bool = False) -> str:
        """Полосы (ветки) строкой каждая."""
        rows = store.lanes(P(project), include_hidden)
        return "\n".join(f"#{l['id']} {l['title']} ветка={l['branch']} папка={l['folder']} тред={l['thread']}"
                         f"{' [дизайн]' if l['design'] else ''}{' [слита]' if l['merged'] else ''}" for l in rows) or "Полос нет."

    @mcp.tool(structured_output=False)
    @guard
    def send_message(thread: Thread, to: Annotated[str, Field(description="Название треда или 'coordinator'")],
                     text: str, card_id: int | None = None, project: Project = None) -> str:
        """Сообщение другому треду или координатору через доску (придёт в его входящие)."""
        iid = store.send(P(project), thread, to, text, card_id)
        return f"Отправлено (входящее #{iid})."

    @mcp.tool(structured_output=False)
    @guard
    def threads(project: Project = None) -> str:
        """Какие треды заходили на доску и когда."""
        rows = store.threads(P(project))
        return "\n".join(f"{t['name']} ({t['role']}) был {_ago(t['last_seen'])}" for t in rows) or "Тредов пока нет."

    return mcp
