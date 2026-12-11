import pytest

from threadboard.store import COORDINATOR, BoardError, Store


@pytest.fixture
def s(tmp_path):
    return Store(str(tmp_path / "b.db"))


def test_idea_needs_origin_and_dedup(s):
    with pytest.raises(BoardError, match="Откуда"):
        s.create_card("p", "t1", "idea", "Тёмная тема")
    a = s.create_card("p", "t1", "idea", "Тёмная тема интерфейса", origin="чат")
    assert a["status"] == "idea"
    with pytest.raises(BoardError, match="Похожие"):
        s.create_card("p", "t2", "idea", "Тёмная тема для интерфейса", origin="чат")
    b = s.create_card("p", "t2", "idea", "Тёмная тема для интерфейса", origin="чат", force=True)
    assert b["id"] != a["id"]


def test_thread_cannot_queue_or_finish(s):
    brief = s.create_card("p", "t1", "brief", "Экспорт в CSV")
    assert brief["status"] == "ready"
    own = s.create_card("p", "t1", "task", "Починить логин", thread="t1", branch="fix-login")
    assert own["status"] == "work" and own["lane_id"]
    # threads have no tool to set done; owner OK requires review + ticked checks
    with pytest.raises(BoardError, match="ждёт проверки"):
        s.owner_action(own["id"], "ok")


def test_full_cycle_queue_assign_review_ok(s):
    idea = s.create_card("p", "t1", "idea", "Фильтр новостей по теме", origin="чат 11.12")
    s.owner_action(idea["id"], "start", "давай")
    assert s.get_card(idea["id"])["status"] == "taken"
    task = s.children(idea["id"])[0]
    assert task["status"] == "queued"
    box = s.inbox(COORDINATOR, "p")
    assert [i["kind"] for i in box] == ["start"]
    with pytest.raises(BoardError):
        s.assign(idea["id"], COORDINATOR, "t9")
    s.assign(task["id"], COORDINATOR, "t9", branch="feat-filter", plan="1. сделать")
    assert s.inbox(COORDINATOR, "p") == []
    c = s.get_card(task["id"])
    assert c["status"] == "work" and c["thread"] == "t9"
    with pytest.raises(BoardError, match="шаг"):
        s.report_for_review(task["id"], "t9", "было", "стало", [])
    with pytest.raises(BoardError, match="ведёт тред"):
        s.report_for_review(task["id"], "other", "было", "стало", ["шаг"])
    s.report_for_review(task["id"], "t9", "Фильтра не было", "Есть фильтр", ["Открой сайт", "Выбери тему"])
    with pytest.raises(BoardError, match="отметь"):
        s.owner_action(task["id"], "ok")
    s.owner_check(task["id"], 0, True)
    s.owner_check(task["id"], 1, True)
    s.owner_action(task["id"], "ok")
    assert s.get_card(task["id"])["status"] == "done"
    box = s.inbox("t9", "p")
    assert box[0]["kind"] == "ok"
    with pytest.raises(BoardError, match="чужие"):
        s.ack(box[0]["id"], "t1")
    s.ack(box[0]["id"], "t9", "слито")
    assert s.inbox("t9", "p") == []


def test_redo_creates_feedback_and_queued_child(s):
    t = s.create_card("p", "t1", "task", "Кнопка экспорта", thread="t1")
    s.report_for_review(t["id"], "t1", "было", "стало", ["нажми"])
    with pytest.raises(BoardError):
        s.owner_action(t["id"], "redo", "")
    s.owner_action(t["id"], "redo", "Кнопка не видна на телефоне")
    assert s.get_card(t["id"])["status"] == "answered"
    fb = s.children(t["id"])[0]
    child = s.children(fb["id"])[0]
    assert child["status"] == "queued" and child["title"].startswith("Доработка")
    item = s.inbox(COORDINATOR, "p")[0]
    assert item["kind"] == "redo" and item["data"]["previous_thread"] == "t1"
    s.assign(child["id"], COORDINATOR, "t1")
    assert s.get_card(child["id"])["status"] == "work"


def test_questions_answer_goes_to_asking_thread(s):
    c = s.ask_owner("p", "t1", "Какую базу?", ["Postgres", "SQLite"], recommended=1, title="Выбор базы")
    assert c["questions"][0]["options"][0] == "SQLite"
    assert s.needs_owner(c)
    s.owner_action(c["id"], "answer", answers={"1": "SQLite"})
    c = s.get_card(c["id"])
    assert not s.needs_owner(c)
    item = s.inbox("t1", "p")[0]
    assert item["kind"] == "answer" and item["data"]["answers"]["1"]["a"] == "SQLite"


def test_version_conflict(s):
    c = s.create_card("p", "t1", "decision", "Решение")
    s.update_card(c["id"], "t1", c["version"], summary="a")
    with pytest.raises(BoardError, match="Перечитай"):
        s.update_card(c["id"], "t2", c["version"], summary="b")


def test_reject_and_restore_idea_and_queue_order(s):
    i = s.create_card("p", "t1", "idea", "Голосовой ввод", origin="чат")
    s.owner_action(i["id"], "reject", "не сейчас")
    assert s.get_card(i["id"])["reject_reason"] == "не сейчас"
    assert s.similar("p", "голосовой ввод")[0]["status"] == "rejected"
    s.owner_action(i["id"], "restore")
    assert s.get_card(i["id"])["status"] == "idea"
    a = s.create_card("p", "owner", "task", "Первая задача")
    b = s.create_card("p", "owner", "task", "Вторая работа")
    assert [c["id"] for c in s.list_cards("p", status=["queued"])] == [a["id"], b["id"]]
    s.owner_move(b["id"], "top")
    assert [c["id"] for c in s.list_cards("p", status=["queued"])] == [b["id"], a["id"]]


def test_messages_between_threads(s):
    with pytest.raises(BoardError):
        s.send("p", "t1", "owner", "привет")
    s.send("p", "t1", "t2", "я меняю схему базы, подожди")
    assert s.inbox("t2", "p")[0]["text"].startswith("я меняю")


def test_lane_merge_hides(s):
    l = s.upsert_lane("p", "t1", branch="feat-x", folder="/w/x")
    assert not l["hidden"]
    l = s.upsert_lane("p", "t1", branch="feat-x", merged=True, note="слито abc123")
    assert l["hidden"] and l["merged"]
