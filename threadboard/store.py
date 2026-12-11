"""Board state in SQLite and every rule that guards it.

All writes go through Store methods. Rules live here, not in agent prompts:
- only the owner (web UI) can mark a card done, reject an idea or put work in the queue;
- a review card needs 1-4 check steps;
- new ideas/briefs/tasks are compared with existing ones (incl. rejected) before creation;
- updates carry the card version they were based on, so nobody overwrites someone else's edit.
"""
from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from dataclasses import dataclass
from typing import Any

OWNER = "owner"
COORDINATOR = "coordinator"

KINDS = {"task", "brief", "idea", "decision", "discussion"}
# task/brief lifecycle: ready -> queued -> work -> wait -> answered|done
STATUSES = {"idea", "ready", "queued", "work", "wait", "answered", "done", "rejected", "taken", "note"}
OPEN_STATUSES = {"ready", "queued", "work", "wait", "answered"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
  name TEXT PRIMARY KEY,
  created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS lanes (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  project TEXT NOT NULL,
  title TEXT NOT NULL,
  branch TEXT,
  folder TEXT,
  note TEXT,
  design INTEGER NOT NULL DEFAULT 0,
  merged INTEGER NOT NULL DEFAULT 0,
  hidden INTEGER NOT NULL DEFAULT 0,
  thread TEXT,
  ord INTEGER NOT NULL DEFAULT 0,
  created_at REAL NOT NULL,
  UNIQUE(project, branch)
);
CREATE TABLE IF NOT EXISTS cards (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  project TEXT NOT NULL,
  kind TEXT NOT NULL,
  status TEXT NOT NULL,
  title TEXT NOT NULL,
  summary TEXT NOT NULL DEFAULT '',
  owner_words TEXT NOT NULL DEFAULT '',
  origin TEXT NOT NULL DEFAULT '',
  sections TEXT NOT NULL DEFAULT '[]',
  checks TEXT NOT NULL DEFAULT '[]',
  questions TEXT NOT NULL DEFAULT '[]',
  lane_id INTEGER REFERENCES lanes(id),
  parent_id INTEGER REFERENCES cards(id),
  thread TEXT,
  priority REAL NOT NULL DEFAULT 0,
  reject_reason TEXT NOT NULL DEFAULT '',
  version INTEGER NOT NULL DEFAULT 1,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS cards_status ON cards(project, status);
CREATE INDEX IF NOT EXISTS cards_thread ON cards(thread);
CREATE INDEX IF NOT EXISTS cards_parent ON cards(parent_id);
CREATE TABLE IF NOT EXISTS inbox (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  project TEXT NOT NULL,
  card_id INTEGER REFERENCES cards(id),
  sender TEXT NOT NULL,
  recipient TEXT NOT NULL,
  kind TEXT NOT NULL,
  text TEXT NOT NULL DEFAULT '',
  data TEXT NOT NULL DEFAULT '{}',
  created_at REAL NOT NULL,
  done_at REAL,
  done_note TEXT
);
CREATE INDEX IF NOT EXISTS inbox_to ON inbox(recipient, done_at);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  project TEXT NOT NULL,
  card_id INTEGER,
  actor TEXT NOT NULL,
  type TEXT NOT NULL,
  text TEXT NOT NULL DEFAULT '',
  at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS events_card ON events(card_id);
CREATE TABLE IF NOT EXISTS threads (
  name TEXT NOT NULL,
  project TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT 'worker',
  note TEXT NOT NULL DEFAULT '',
  last_seen REAL NOT NULL,
  PRIMARY KEY(name, project)
);
"""


class BoardError(Exception):
    """A rule was broken; the message tells the caller what to do instead."""


@dataclass
class Store:
    path: str

    def __post_init__(self) -> None:
        self._lock = threading.RLock()
        self.db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(SCHEMA)

    # ------------------------------------------------------------------ helpers
    def _tx(self):
        store = self

        class _Tx:
            def __enter__(self_inner):
                store._lock.acquire()
                store.db.execute("BEGIN IMMEDIATE")
                return store.db

            def __exit__(self_inner, exc_type, exc, tb):
                try:
                    store.db.execute("ROLLBACK" if exc_type else "COMMIT")
                finally:
                    store._lock.release()
                return False

        return _Tx()

    def _event(self, db, project: str, card_id: int | None, actor: str, type_: str, text: str = "") -> None:
        db.execute(
            "INSERT INTO events(project, card_id, actor, type, text, at) VALUES (?,?,?,?,?,?)",
            (project, card_id, actor, type_, text, time.time()),
        )

    def _ensure_project(self, db, project: str) -> None:
        db.execute("INSERT OR IGNORE INTO projects(name, created_at) VALUES (?,?)", (project, time.time()))

    def _touch_thread(self, db, project: str, thread: str | None) -> None:
        if not thread or thread == OWNER:
            return
        role = "coordinator" if thread == COORDINATOR else "worker"
        db.execute(
            "INSERT INTO threads(name, project, role, last_seen) VALUES (?,?,?,?) "
            "ON CONFLICT(name, project) DO UPDATE SET last_seen=excluded.last_seen",
            (thread, project, role, time.time()),
        )

    def _card(self, db, card_id: int) -> sqlite3.Row:
        row = db.execute("SELECT * FROM cards WHERE id=?", (card_id,)).fetchone()
        if row is None:
            raise BoardError(f"Карточки #{card_id} нет.")
        return row

    def _inbox(self, db, project: str, card_id: int | None, sender: str, recipient: str, kind: str,
               text: str = "", data: dict | None = None) -> int:
        cur = db.execute(
            "INSERT INTO inbox(project, card_id, sender, recipient, kind, text, data, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (project, card_id, sender, recipient, kind, text, json.dumps(data or {}, ensure_ascii=False), time.time()),
        )
        return cur.lastrowid

    def rev(self) -> int:
        """Monotonic number that changes on every write (used by the UI to poll cheaply)."""
        with self._lock:
            a = self.db.execute("SELECT COALESCE(MAX(id),0) FROM events").fetchone()[0]
            b = self.db.execute("SELECT COALESCE(MAX(id),0) FROM inbox").fetchone()[0]
            return int(a) + int(b)

    @staticmethod
    def card_dict(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        for k in ("sections", "checks", "questions"):
            d[k] = json.loads(d[k])
        return d

    @staticmethod
    def needs_owner(card: dict) -> bool:
        if card["status"] == "wait":
            return True
        return any(q.get("answer") is None for q in card["questions"]) and card["status"] not in ("done", "rejected")

    # ------------------------------------------------------------------ lanes
    def upsert_lane(self, project: str, actor: str, branch: str | None = None, title: str | None = None,
                    folder: str | None = None, note: str | None = None, design: bool | None = None,
                    merged: bool | None = None, lane_id: int | None = None) -> dict:
        with self._tx() as db:
            self._ensure_project(db, project)
            self._touch_thread(db, project, actor)
            row = None
            if lane_id is not None:
                row = db.execute("SELECT * FROM lanes WHERE id=? AND project=?", (lane_id, project)).fetchone()
                if row is None:
                    raise BoardError(f"Полосы #{lane_id} нет в проекте {project}.")
            elif branch:
                row = db.execute("SELECT * FROM lanes WHERE project=? AND branch=?", (project, branch)).fetchone()
            if row is None:
                if not (title or branch):
                    raise BoardError("Для новой полосы нужен branch или title.")
                ord_ = db.execute("SELECT COALESCE(MAX(ord),0)+1 FROM lanes WHERE project=?", (project,)).fetchone()[0]
                cur = db.execute(
                    "INSERT INTO lanes(project, title, branch, folder, note, design, merged, thread, ord, created_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (project, title or branch, branch, folder, note, int(bool(design)), int(bool(merged)),
                     actor if actor not in (OWNER, COORDINATOR) else None, ord_, time.time()),
                )
                lid = cur.lastrowid
                self._event(db, project, None, actor, "lane", f"полоса #{lid} {title or branch}")
            else:
                lid = row["id"]
                fields = {"title": title, "folder": folder, "note": note, "branch": branch if lane_id else None}
                for k, v in fields.items():
                    if v is not None:
                        db.execute(f"UPDATE lanes SET {k}=? WHERE id=?", (v, lid))
                if design is not None:
                    db.execute("UPDATE lanes SET design=? WHERE id=?", (int(design), lid))
                if merged is not None:
                    # a merged lane leaves the board but stays in "hidden lanes"
                    db.execute("UPDATE lanes SET merged=?, hidden=? WHERE id=?", (int(merged), int(merged), lid))
                self._event(db, project, None, actor, "lane", f"полоса #{lid} обновлена")
            return dict(db.execute("SELECT * FROM lanes WHERE id=?", (lid,)).fetchone())

    def set_lane_hidden(self, lane_id: int, hidden: bool) -> dict:
        with self._tx() as db:
            row = db.execute("SELECT * FROM lanes WHERE id=?", (lane_id,)).fetchone()
            if row is None:
                raise BoardError(f"Полосы #{lane_id} нет.")
            db.execute("UPDATE lanes SET hidden=? WHERE id=?", (int(hidden), lane_id))
            self._event(db, row["project"], None, OWNER, "lane", f"полоса #{lane_id} {'скрыта' if hidden else 'показана'}")
            return dict(db.execute("SELECT * FROM lanes WHERE id=?", (lane_id,)).fetchone())

    # ------------------------------------------------------------------ similarity
    @staticmethod
    def _stems(text: str) -> set[str]:
        words = re.findall(r"[a-zа-яё0-9]+", text.lower())
        return {w[:5] for w in words if len(w) >= 3}

    def similar(self, project: str, text: str, limit: int = 5, kinds: set[str] | None = None) -> list[dict]:
        probe = self._stems(text)
        if not probe:
            return []
        kinds = kinds or {"idea", "brief", "task"}
        with self._lock:
            rows = self.db.execute(
                f"SELECT id, kind, status, title, summary, owner_words, reject_reason FROM cards WHERE project=? "
                f"AND kind IN ({','.join('?' * len(kinds))})",
                (project, *kinds),
            ).fetchall()
        scored = []
        for r in rows:
            other = self._stems(f"{r['title']} {r['summary']} {r['owner_words']}")
            if not other:
                continue
            title_stems = self._stems(r["title"])
            overlap = len(probe & other)
            score = overlap / max(1, min(len(probe), len(other)))
            title_hit = len(probe & title_stems) / max(1, len(title_stems))
            s = max(score, title_hit)
            if overlap >= 2 and s >= 0.5:
                scored.append((s, dict(r)))
        scored.sort(key=lambda x: -x[0])
        return [r for _, r in scored[:limit]]

    # ------------------------------------------------------------------ cards
    def create_card(self, project: str, actor: str, kind: str, title: str, *, summary: str = "",
                    owner_words: str = "", origin: str = "", sections: list[dict] | None = None,
                    parent_id: int | None = None, lane_id: int | None = None, branch: str | None = None,
                    thread: str | None = None, force: bool = False) -> dict:
        if kind not in KINDS:
            raise BoardError(f"kind должен быть одним из {sorted(KINDS)}.")
        title = title.strip()
        if not title:
            raise BoardError("Нужен заголовок (2–5 слов).")
        if len(title) > 80:
            raise BoardError("Заголовок длиннее 80 знаков. На карточке 2–5 слов, остальное в summary/sections.")
        if kind == "idea" and not (origin.strip() or owner_words.strip()):
            raise BoardError("У идеи должно быть «Откуда»: передай origin (дата, обсуждение, тезисы) или owner_words (исходная фраза).")
        if kind in ("idea", "brief", "task") and not force:
            dup = self.similar(project, f"{title} {summary} {owner_words}")
            if dup:
                lines = "\n".join(_line(d) for d in dup)
                raise BoardError(
                    "Похожие карточки уже есть (включая отклонённые):\n" + lines +
                    "\nДопиши в найденную через add_section('Добавлено <дата>', ...), "
                    "спроси владельца через ask_owner («Это то же, что …? Объединить / Отдельная») "
                    "или повтори с force=true, если это точно другое."
                )
        if actor == OWNER:
            status = {"idea": "idea", "task": "queued", "brief": "queued"}.get(kind, "note")
        elif kind == "idea":
            status = "idea"
        elif kind in ("task", "brief"):
            # threads never put work in the queue themselves; a task created by the thread that does it starts in work
            status = "work" if (kind == "task" and thread) else "ready"
        else:
            status = "note"
        with self._tx() as db:
            self._ensure_project(db, project)
            self._touch_thread(db, project, actor)
            if parent_id is not None:
                p = self._card(db, parent_id)
                if p["project"] != project:
                    raise BoardError(f"Родитель #{parent_id} из другого проекта ({p['project']}).")
            if branch and lane_id is None:
                row = db.execute("SELECT id FROM lanes WHERE project=? AND branch=?", (project, branch)).fetchone()
                if row is None:
                    ord_ = db.execute("SELECT COALESCE(MAX(ord),0)+1 FROM lanes WHERE project=?", (project,)).fetchone()[0]
                    lane_id = db.execute(
                        "INSERT INTO lanes(project, title, branch, thread, ord, created_at) VALUES (?,?,?,?,?,?)",
                        (project, branch, branch, thread, ord_, time.time()),
                    ).lastrowid
                else:
                    lane_id = row["id"]
            if lane_id is None and parent_id is not None:
                lane_id = self._card(db, parent_id)["lane_id"]
            now = time.time()
            prio = now if status == "queued" else 0
            cur = db.execute(
                "INSERT INTO cards(project, kind, status, title, summary, owner_words, origin, sections, lane_id, "
                "parent_id, thread, priority, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (project, kind, status, title, summary, owner_words, origin,
                 json.dumps(_clean_sections(sections), ensure_ascii=False), lane_id, parent_id, thread, prio, now, now),
            )
            cid = cur.lastrowid
            self._event(db, project, cid, actor, "create", f"{kind}/{status}: {title}")
            if status == "queued":
                self._inbox(db, project, cid, OWNER, COORDINATOR, "start", f"Взять в работу: {title}")
            return self.card_dict(self._card(db, cid))

    def update_card(self, card_id: int, actor: str, version: int, *, title: str | None = None,
                    summary: str | None = None, owner_words: str | None = None, origin: str | None = None,
                    lane_id: int | None = None, parent_id: int | None = None) -> dict:
        with self._tx() as db:
            c = self._card(db, card_id)
            self._check_version(c, version)
            self._touch_thread(db, c["project"], actor)
            for k, v in {"title": title, "summary": summary, "owner_words": owner_words, "origin": origin,
                         "lane_id": lane_id, "parent_id": parent_id}.items():
                if v is not None:
                    if k == "parent_id" and v == card_id:
                        raise BoardError("Карточка не может расти сама из себя.")
                    db.execute(f"UPDATE cards SET {k}=? WHERE id=?", (v, card_id))
            self._bump(db, card_id)
            self._event(db, c["project"], card_id, actor, "update", "поля обновлены")
            return self.card_dict(self._card(db, card_id))

    def set_section(self, card_id: int, actor: str, heading: str, text: str, append: bool = False) -> dict:
        heading = heading.strip()
        if not heading:
            raise BoardError("Нужен заголовок раздела.")
        with self._tx() as db:
            c = self._card(db, card_id)
            self._touch_thread(db, c["project"], actor)
            secs = json.loads(c["sections"])
            for s in secs:
                if s["h"].lower() == heading.lower():
                    s["text"] = (s["text"] + "\n" + text) if append and s["text"] else text
                    break
            else:
                secs.append({"h": heading, "text": text})
            db.execute("UPDATE cards SET sections=? WHERE id=?", (json.dumps(secs, ensure_ascii=False), card_id))
            self._bump(db, card_id)
            self._event(db, c["project"], card_id, actor, "section", heading)
            return self.card_dict(self._card(db, card_id))

    def log(self, card_id: int, actor: str, text: str) -> None:
        with self._tx() as db:
            c = self._card(db, card_id)
            self._touch_thread(db, c["project"], actor)
            self._event(db, c["project"], card_id, actor, "log", text)

    def assign(self, card_id: int, actor: str, thread: str, branch: str | None = None,
               lane_id: int | None = None, plan: str | None = None) -> dict:
        """Coordinator hands a queued card to a thread: queued -> work."""
        with self._tx() as db:
            c = self._card(db, card_id)
            if c["status"] not in ("queued", "answered", "work"):
                raise BoardError(
                    f"#{card_id} в статусе {c['status']}. Отдать треду можно только то, что владелец поставил в очередь "
                    "(queued) или вернул на доработку."
                )
            self._touch_thread(db, c["project"], actor)
            self._touch_thread(db, c["project"], thread)
            if branch and lane_id is None:
                row = db.execute("SELECT id FROM lanes WHERE project=? AND branch=?", (c["project"], branch)).fetchone()
                if row is None:
                    ord_ = db.execute("SELECT COALESCE(MAX(ord),0)+1 FROM lanes WHERE project=?", (c["project"],)).fetchone()[0]
                    lane_id = db.execute(
                        "INSERT INTO lanes(project, title, branch, thread, ord, created_at) VALUES (?,?,?,?,?,?)",
                        (c["project"], branch, branch, thread, ord_, time.time()),
                    ).lastrowid
                else:
                    lane_id = row["id"]
            db.execute("UPDATE cards SET status='work', thread=?, lane_id=COALESCE(?, lane_id) WHERE id=?",
                       (thread, lane_id, card_id))
            if plan:
                secs = json.loads(c["sections"])
                secs = [s for s in secs if s["h"] != "План"] + [{"h": "План", "text": plan}]
                db.execute("UPDATE cards SET sections=? WHERE id=?", (json.dumps(secs, ensure_ascii=False), card_id))
            # hand over any owner replies about this card that are still waiting for the coordinator
            db.execute("UPDATE inbox SET recipient=? WHERE card_id=? AND recipient=? AND done_at IS NULL AND kind != 'start'",
                       (thread, card_id, COORDINATOR))
            db.execute("UPDATE inbox SET done_at=?, done_note=? WHERE card_id=? AND kind='start' AND done_at IS NULL",
                       (time.time(), f"отдано треду {thread}", card_id))
            self._bump(db, card_id)
            self._event(db, c["project"], card_id, actor, "assign", f"→ {thread}")
            return self.card_dict(self._card(db, card_id))

    def report_for_review(self, card_id: int, actor: str, was: str, now: str, checks: list[str],
                          glossary: str = "", weak_spots: str = "") -> dict:
        checks = [c.strip() for c in checks if c and c.strip()]
        if not 1 <= len(checks) <= 4:
            raise BoardError("Нужно 1–4 шага проверки: где запустить, что сделать, на что смотреть.")
        if not was.strip() or not now.strip():
            raise BoardError("Заполни «Что было» и «Что стало» простыми словами.")
        banned = ("посмотри ниже", "реши сам", "see below")
        for t in [was, now, *checks]:
            if any(b in t.lower() for b in banned):
                raise BoardError("Фразы вида «посмотри ниже и реши» запрещены: напиши конкретный шаг.")
        with self._tx() as db:
            c = self._card(db, card_id)
            if c["kind"] not in ("task", "brief"):
                raise BoardError("На проверку отдаётся задача (kind=task).")
            if c["status"] not in ("work", "answered", "wait"):
                raise BoardError(f"#{card_id} в статусе {c['status']}; на проверку отдаётся задача в работе.")
            if c["thread"] and actor not in (c["thread"], COORDINATOR):
                raise BoardError(f"#{card_id} ведёт тред «{c['thread']}», а не «{actor}».")
            secs = [s for s in json.loads(c["sections"]) if s["h"] not in ("Что было", "Что стало", "Словарь", "Слабые места")]
            secs = [{"h": "Что было", "text": was}, {"h": "Что стало", "text": now}] + secs
            if weak_spots:
                secs.append({"h": "Слабые места", "text": weak_spots})
            if glossary:
                secs.append({"h": "Словарь", "text": glossary})
            db.execute(
                "UPDATE cards SET status='wait', sections=?, checks=?, thread=COALESCE(thread, ?) WHERE id=?",
                (json.dumps(secs, ensure_ascii=False),
                 json.dumps([{"text": t, "done": False} for t in checks], ensure_ascii=False), actor, card_id),
            )
            self._bump(db, card_id)
            self._event(db, c["project"], card_id, actor, "review", "отдано на проверку")
            return self.card_dict(self._card(db, card_id))

    def ask_owner(self, project: str, actor: str, question: str, options: list[str], *,
                  recommended: int | None = None, card_id: int | None = None, title: str | None = None,
                  parent_id: int | None = None, why: str = "") -> dict:
        """Put a multiple-choice question in front of the owner, on an existing card or a new decision card."""
        options = [o.strip() for o in options if o and o.strip()]
        if not question.strip():
            raise BoardError("Нужен текст вопроса.")
        if len(options) == 1 or len(options) > 5:
            raise BoardError("Вариантов 2–5 (или ни одного для свободного ответа).")
        if recommended is not None and not 0 <= recommended < len(options):
            raise BoardError("recommended — номер варианта с нуля.")
        if card_id is None:
            if not title:
                raise BoardError("Нужен card_id существующей карточки или title новой карточки-решения.")
            card = self.create_card(project, actor, "decision", title, parent_id=parent_id, thread=actor, force=True)
            card_id = card["id"]
        with self._tx() as db:
            c = self._card(db, card_id)
            self._touch_thread(db, c["project"], actor)
            qs = json.loads(c["questions"])
            if recommended is not None and recommended > 0:
                # the recommended option always goes first
                options = [options[recommended]] + options[:recommended] + options[recommended + 1:]
                recommended = 0
            qid = (max((q["id"] for q in qs), default=0) + 1)
            qs.append({"id": qid, "text": question.strip(), "options": options, "recommended": recommended,
                       "why": why, "asked_by": actor, "answer": None})
            db.execute("UPDATE cards SET questions=? WHERE id=?", (json.dumps(qs, ensure_ascii=False), card_id))
            if c["thread"] is None:
                db.execute("UPDATE cards SET thread=? WHERE id=?", (actor, card_id))
            self._bump(db, card_id)
            self._event(db, c["project"], card_id, actor, "ask", question.strip())
            return self.card_dict(self._card(db, card_id))

    # ------------------------------------------------------------------ owner actions (web UI only)
    def owner_action(self, card_id: int, action: str, text: str = "", answers: dict | None = None) -> dict:
        text = (text or "").strip()
        with self._tx() as db:
            c = self.card_dict(self._card(db, card_id))
            p = c["project"]
            to = c["thread"] or COORDINATOR
            if action == "ok":
                if c["status"] != "wait":
                    raise BoardError("OK ставится только карточке, которая ждёт проверки.")
                if not all(ch["done"] for ch in c["checks"]):
                    raise BoardError("Сначала отметь все шаги проверки.")
                db.execute("UPDATE cards SET status='done' WHERE id=?", (card_id,))
                self._inbox(db, p, card_id, OWNER, to, "ok", text or "OK")
            elif action == "redo":
                if c["status"] not in ("wait", "answered", "done"):
                    raise BoardError("«Нужна доработка» — для карточки на проверке.")
                if not text:
                    raise BoardError("Напиши, что доработать.")
                db.execute("UPDATE cards SET status='answered' WHERE id=?", (card_id,))
                now = time.time()
                fb = db.execute(
                    "INSERT INTO cards(project, kind, status, title, owner_words, lane_id, parent_id, created_at, updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (p, "decision", "note", "Отзыв: " + c["title"][:60], text, c["lane_id"], card_id, now, now),
                ).lastrowid
                child = db.execute(
                    "INSERT INTO cards(project, kind, status, title, owner_words, lane_id, parent_id, thread, priority, "
                    "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (p, "task", "queued", "Доработка: " + c["title"][:60], text, c["lane_id"], fb, c["thread"], now, now, now),
                ).lastrowid
                self._event(db, p, fb, OWNER, "create", "отзыв")
                self._event(db, p, child, OWNER, "create", "доработка в очереди")
                self._inbox(db, p, child, OWNER, COORDINATOR, "redo", text,
                            {"review_card": card_id, "previous_thread": c["thread"]})
            elif action == "answer":
                answers = answers or {}
                qs = c["questions"]
                hit = False
                for q in qs:
                    a = answers.get(str(q["id"]))
                    if a is not None and q["answer"] is None:
                        q["answer"] = str(a)
                        q["answered_at"] = time.time()
                        hit = True
                if not hit:
                    raise BoardError("Нет ответа ни на один открытый вопрос.")
                db.execute("UPDATE cards SET questions=? WHERE id=?", (json.dumps(qs, ensure_ascii=False), card_id))
                self._inbox(db, p, card_id, OWNER, to, "answer", text,
                            {"answers": {str(q["id"]): {"q": q["text"], "a": q["answer"]} for q in qs
                                         if str(q["id"]) in answers}})
            elif action == "start":
                if c["kind"] == "idea":
                    if c["status"] not in ("idea", "rejected"):
                        raise BoardError("Эту идею уже взяли.")
                    db.execute("UPDATE cards SET status='taken' WHERE id=?", (card_id,))
                    now = time.time()
                    child = db.execute(
                        "INSERT INTO cards(project, kind, status, title, owner_words, lane_id, parent_id, priority, created_at, updated_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (p, "task", "queued", c["title"], text, c["lane_id"], card_id, now, now, now),
                    ).lastrowid
                    self._event(db, p, child, OWNER, "create", "из идеи в очередь")
                    self._inbox(db, p, child, OWNER, COORDINATOR, "start", text or f"Взять в работу: {c['title']}")
                elif c["status"] == "ready":
                    db.execute("UPDATE cards SET status='queued', priority=? WHERE id=?", (time.time(), card_id))
                    self._inbox(db, p, card_id, OWNER, COORDINATOR, "start", text or f"Взять в работу: {c['title']}")
                else:
                    raise BoardError("«Взять в работу» — для идеи или подготовленной задачи.")
            elif action == "revise":
                if not text:
                    raise BoardError("Напиши правки.")
                self._inbox(db, p, card_id, OWNER, to, "revise", text)
            elif action == "reject":
                if c["status"] in ("work", "wait"):
                    raise BoardError("Задачу в работе не отклоняют: сначала «Нужна доработка» или скажи об этом в карточке.")
                db.execute("UPDATE cards SET status='rejected', reject_reason=? WHERE id=?", (text, card_id))
                self._inbox(db, p, card_id, OWNER, COORDINATOR, "reject", text)
            elif action == "restore":
                if c["status"] != "rejected":
                    raise BoardError("Вернуть можно только отклонённое.")
                back = "idea" if c["kind"] == "idea" else "ready"
                db.execute("UPDATE cards SET status=? WHERE id=?", (back, card_id))
            elif action == "dequeue":
                if c["status"] != "queued":
                    raise BoardError("Карточки нет в очереди.")
                db.execute("UPDATE cards SET status='ready' WHERE id=?", (card_id,))
                db.execute("UPDATE inbox SET done_at=?, done_note='убрано из очереди' WHERE card_id=? AND done_at IS NULL "
                           "AND kind IN ('start','redo')", (time.time(), card_id))
            elif action == "question":
                if not text:
                    raise BoardError("Напиши вопрос.")
                self._inbox(db, p, card_id, OWNER, to, "question", text)
            else:
                raise BoardError(f"Неизвестное действие {action}.")
            self._bump(db, card_id)
            self._event(db, p, card_id, OWNER, action, text)
            return self.card_dict(self._card(db, card_id))

    def owner_check(self, card_id: int, index: int, done: bool) -> dict:
        with self._tx() as db:
            c = self._card(db, card_id)
            checks = json.loads(c["checks"])
            if not 0 <= index < len(checks):
                raise BoardError("Нет такого шага.")
            checks[index]["done"] = bool(done)
            db.execute("UPDATE cards SET checks=? WHERE id=?", (json.dumps(checks, ensure_ascii=False), card_id))
            self._bump(db, card_id)
            self._event(db, c["project"], card_id, OWNER, "check", f"{index}:{int(done)}")
            return self.card_dict(self._card(db, card_id))

    def owner_move(self, card_id: int, direction: str) -> None:
        """Reorder the queue: up / down / top."""
        with self._tx() as db:
            c = self._card(db, card_id)
            q = db.execute("SELECT id, priority FROM cards WHERE project=? AND status='queued' ORDER BY priority",
                           (c["project"],)).fetchall()
            ids = [r["id"] for r in q]
            if card_id not in ids:
                raise BoardError("Карточки нет в очереди.")
            i = ids.index(card_id)
            ids.pop(i)
            j = {"up": max(0, i - 1), "down": min(len(ids), i + 1), "top": 0}.get(direction)
            if j is None:
                raise BoardError("direction: up, down или top.")
            ids.insert(j, card_id)
            for n, cid in enumerate(ids):
                db.execute("UPDATE cards SET priority=? WHERE id=?", (n + 1, cid))
            self._event(db, c["project"], card_id, OWNER, "move", direction)

    def owner_note(self, project: str, text: str, card_id: int | None = None, to: str | None = None) -> int:
        text = text.strip()
        if not text:
            raise BoardError("Пустое сообщение.")
        with self._tx() as db:
            self._ensure_project(db, project)
            recipient = to or COORDINATOR
            if card_id is not None and to is None:
                recipient = self._card(db, card_id)["thread"] or COORDINATOR
            iid = self._inbox(db, project, card_id, OWNER, recipient, "note", text)
            self._event(db, project, card_id, OWNER, "note", text)
            return iid

    # ------------------------------------------------------------------ messages
    def send(self, project: str, sender: str, to: str, text: str, card_id: int | None = None) -> int:
        if to == OWNER:
            raise BoardError("Владельцу пишут не сюда: вопрос — ask_owner, результат — report_for_review.")
        with self._tx() as db:
            self._ensure_project(db, project)
            self._touch_thread(db, project, sender)
            return self._inbox(db, project, card_id, sender, to, "message", text)

    def inbox(self, recipient: str, project: str | None = None, include_done: bool = False, limit: int = 20) -> list[dict]:
        sql = "SELECT i.*, c.title AS card_title FROM inbox i LEFT JOIN cards c ON c.id=i.card_id WHERE i.recipient=?"
        args: list[Any] = [recipient]
        if project:
            sql += " AND i.project=?"
            args.append(project)
        if not include_done:
            sql += " AND i.done_at IS NULL"
        sql += " ORDER BY i.id LIMIT ?"
        args.append(limit)
        with self._lock:
            if project:
                self.db.execute("UPDATE threads SET last_seen=? WHERE name=? AND project=?", (time.time(), recipient, project))
            rows = self.db.execute(sql, args).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["data"] = json.loads(d["data"])
            out.append(d)
        return out

    def ack(self, inbox_id: int, actor: str, note: str = "") -> None:
        with self._tx() as db:
            r = db.execute("SELECT * FROM inbox WHERE id=?", (inbox_id,)).fetchone()
            if r is None:
                raise BoardError(f"Записи #{inbox_id} нет.")
            if r["recipient"] != actor:
                raise BoardError(f"Запись #{inbox_id} адресована «{r['recipient']}», чужие записи не закрывают.")
            if r["done_at"] is not None:
                return
            db.execute("UPDATE inbox SET done_at=?, done_note=? WHERE id=?", (time.time(), note, inbox_id))
            self._event(db, r["project"], r["card_id"], actor, "ack", f"входящее #{inbox_id}: {note}")

    # ------------------------------------------------------------------ reads
    def get_card(self, card_id: int) -> dict:
        with self._lock:
            return self.card_dict(self._card(self.db, card_id))

    def children(self, card_id: int) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self.db.execute(
                "SELECT id, kind, status, title, thread, lane_id FROM cards WHERE parent_id=? ORDER BY id", (card_id,))]

    def ancestry(self, card_id: int, depth: int = 6) -> list[dict]:
        out = []
        with self._lock:
            cur = self._card(self.db, card_id)["parent_id"]
            while cur is not None and len(out) < depth:
                r = self.db.execute("SELECT id, kind, status, title, parent_id FROM cards WHERE id=?", (cur,)).fetchone()
                if r is None:
                    break
                out.append(dict(r))
                cur = r["parent_id"]
        return out

    def history(self, card_id: int, limit: int = 30) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self.db.execute(
                "SELECT actor, type, text, at FROM events WHERE card_id=? ORDER BY id DESC LIMIT ?", (card_id, limit))]

    def list_cards(self, project: str, *, status: list[str] | None = None, kind: list[str] | None = None,
                   thread: str | None = None, lane_id: int | None = None, query: str | None = None,
                   needs_owner: bool = False, limit: int = 30) -> list[dict]:
        sql = "SELECT * FROM cards WHERE project=?"
        args: list[Any] = [project]
        if status:
            sql += f" AND status IN ({','.join('?' * len(status))})"
            args += status
        if kind:
            sql += f" AND kind IN ({','.join('?' * len(kind))})"
            args += kind
        if thread:
            sql += " AND thread=?"
            args.append(thread)
        if lane_id is not None:
            sql += " AND lane_id=?"
            args.append(lane_id)
        if query:
            sql += " AND (title LIKE ? OR summary LIKE ? OR owner_words LIKE ?)"
            args += [f"%{query}%"] * 3
        sql += " ORDER BY CASE status WHEN 'queued' THEN priority ELSE -id END"
        with self._lock:
            rows = [self.card_dict(r) for r in self.db.execute(sql, args)]
        if needs_owner:
            rows = [r for r in rows if self.needs_owner(r)]
        return rows[:limit]

    def lanes(self, project: str, include_hidden: bool = True) -> list[dict]:
        sql = "SELECT * FROM lanes WHERE project=?" + ("" if include_hidden else " AND hidden=0") + " ORDER BY ord"
        with self._lock:
            return [dict(r) for r in self.db.execute(sql, (project,))]

    def projects(self) -> list[str]:
        with self._lock:
            return [r[0] for r in self.db.execute("SELECT name FROM projects ORDER BY created_at")]

    def threads(self, project: str) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self.db.execute(
                "SELECT * FROM threads WHERE project=? ORDER BY last_seen DESC", (project,))]

    def counts(self, project: str) -> dict[str, int]:
        cards = self.list_cards(project, limit=100000)
        c = {"ideas": 0, "ready": 0, "queued": 0, "work": 0, "wait_owner": 0, "done": 0}
        for r in cards:
            if r["status"] == "idea":
                c["ideas"] += 1
            elif r["status"] == "ready":
                c["ready"] += 1
            elif r["status"] == "queued":
                c["queued"] += 1
            elif r["status"] in ("work", "answered"):
                c["work"] += 1
            elif r["status"] == "done":
                c["done"] += 1
            if self.needs_owner(r):
                c["wait_owner"] += 1
        with self._lock:
            c["inbox_coordinator"] = self.db.execute(
                "SELECT COUNT(*) FROM inbox WHERE project=? AND recipient=? AND done_at IS NULL", (project, COORDINATOR)
            ).fetchone()[0]
        return c

    def recent_inbox(self, project: str, limit: int = 30) -> list[dict]:
        with self._lock:
            rows = self.db.execute(
                "SELECT i.*, c.title AS card_title FROM inbox i LEFT JOIN cards c ON c.id=i.card_id "
                "WHERE i.project=? ORDER BY i.id DESC LIMIT ?", (project, limit)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["data"] = json.loads(d["data"])
            out.append(d)
        return out

    # ------------------------------------------------------------------ internals
    @staticmethod
    def _check_version(c: sqlite3.Row, version: int) -> None:
        if version != c["version"]:
            raise BoardError(
                f"Карточку #{c['id']} уже изменили (у тебя версия {version}, сейчас {c['version']}). "
                "Перечитай get_card и повтори, чужое не затирай."
            )

    def _bump(self, db, card_id: int) -> None:
        db.execute("UPDATE cards SET version=version+1, updated_at=? WHERE id=?", (time.time(), card_id))


STATUS_RU = {
    "idea": "идея", "ready": "готово к работе", "queued": "в очереди", "work": "в работе", "wait": "ждёт проверки",
    "answered": "ответ дан, дорабатывается", "done": "готово", "rejected": "отклонено", "taken": "взята в работу",
    "note": "решение/обсуждение",
}


def _line(d: dict) -> str:
    extra = []
    if d.get("thread"):
        extra.append(f"тред: {d['thread']}")
    if d.get("status") == "rejected" and d.get("reject_reason"):
        extra.append(f"отклонено: {d['reject_reason'][:60]}")
    tail = (" · " + " · ".join(extra)) if extra else ""
    return f"#{d['id']} [{d['kind']}/{d['status']}] {d['title']}{tail}"


def _clean_sections(sections: list[dict] | None) -> list[dict]:
    out = []
    for s in sections or []:
        h = str(s.get("h") or s.get("heading") or "").strip()
        t = str(s.get("text") or "").strip()
        if h:
            out.append({"h": h, "text": t})
    return out
