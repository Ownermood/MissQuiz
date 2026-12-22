"""Group → supergroup: the old chat_id is dropped when Telegram reports the new one.
Startup group sync: every group is loaded, inactive ones stay uncached."""

import textwrap
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import pytest

mongomock = pytest.importorskip("mongomock")
from telegram.error import BadRequest, ChatMigrated

from src.core.database import DatabaseManager
from src.core.quiz import QuizManager
from src.utils.scheduler import AutoQuizScheduler

OLD, NEW = -53, -10044


def real_db(*groups):
    db = DatabaseManager.__new__(DatabaseManager)
    mdb = mongomock.MongoClient().db
    db.groups_col, db.auto_quiz_state_col = mdb.groups, mdb.auto_quiz_state
    if groups:
        db.groups_col.insert_many([dict(g) for g in groups])
    return db


def sched(db, **tg):
    bot = MagicMock()
    bot._seen_groups = {OLD}
    for name, effect in tg.items():
        setattr(bot.application.bot, name, AsyncMock(side_effect=effect))
    qm = MagicMock()
    qm.questions = [1]
    qm.get_random_question.return_value = {"id": 1, "question": "Q", "options": ["a", "b"], "correct_answer": 0}
    return AutoQuizScheduler(bot, qm, db_manager=db)


def test_existing_new_record_is_untouched_and_old_removed():
    db = real_db({"chat_id": OLD, "title": "Old", "bot_is_admin": False},
                 {"chat_id": NEW, "title": "New", "bot_is_admin": True, "next_quiz_due_at": "x"})
    before = db.groups_col.find_one({"chat_id": NEW})
    db.move_migrated_group(OLD, NEW)
    db.move_migrated_group(OLD, NEW)                       # a repeat changes nothing
    assert db.groups_col.count_documents({}) == 1
    assert db.groups_col.find_one({"chat_id": NEW}) == before


def test_unknown_new_id_is_registered_with_the_old_title():
    db = real_db({"chat_id": OLD, "title": "Clat quiz", "username": "u"})
    db.move_migrated_group(OLD, NEW)
    docs = list(db.groups_col.find())
    assert [d["chat_id"] for d in docs] == [NEW]
    assert docs[0]["title"] == "Clat quiz" and docs[0]["next_quiz_due_at"] and "bot_is_admin" not in docs[0]


async def test_admin_alert_moves_group_and_next_round_is_silent():
    db = real_db({"chat_id": OLD, "bot_is_admin": False}, {"chat_id": NEW, "bot_is_admin": True})
    db.auto_quiz_state_col.insert_one({"chat_id": OLD, "message_id": 5})
    s = sched(db, send_message=ChatMigrated(NEW))
    await s._send_admin_reminders()
    await s._send_admin_reminders()
    assert s.bot.application.bot.send_message.await_count == 1
    assert db.groups_col.find_one({"chat_id": OLD}) is None
    assert db.auto_quiz_state_col.find_one({"chat_id": OLD}) is None
    assert OLD not in s.bot._seen_groups


async def test_auto_quiz_moves_group():
    db = real_db({"chat_id": OLD, "bot_is_admin": True, "title": "G",
                  "next_quiz_due_at": "2000-01-01T00:00:00"})
    s = sched(db, send_poll=ChatMigrated(NEW))
    await s._send_auto_quiz()
    assert [d["chat_id"] for d in db.groups_col.find()] == [NEW]


async def test_no_send_right_still_keeps_the_group():
    db = real_db({"chat_id": OLD, "bot_is_admin": False})
    s = sched(db, send_message=BadRequest("Not enough rights to send text messages to the chat"))
    await s._send_admin_reminders()
    assert db.groups_col.find_one({"chat_id": OLD})["admin_reminder_count"] == 1


async def test_db_failure_keeps_old_record():
    db = real_db({"chat_id": OLD, "bot_is_admin": False})
    db.register_group_interaction = MagicMock(side_effect=RuntimeError("db down"))
    s = sched(db, send_message=ChatMigrated(NEW))
    await s._send_admin_reminders()
    assert db.groups_col.find_one({"chat_id": OLD})


def test_startup_sync_loads_all_groups_but_not_inactive():
    src = open("main.py").read()
    a = src.index("            groups = db_mgr.get_all_groups()")
    b = src.index("            logger.info(", a)
    bot, qm = SimpleNamespace(_seen_groups=set()), QuizManager.__new__(QuizManager)
    qm.active_chats = set()
    db = MagicMock()
    db.get_all_groups.return_value = [{"chat_id": -1}, {"chat_id": -2, "active_status": "active"},
                                      {"chat_id": -3, "active_status": "inactive"}]
    exec(textwrap.dedent(src[a:b]), {"db_mgr": db, "bot": bot, "quiz_mgr": qm})
    assert bot._seen_groups == {-1, -2} and qm.active_chats == {-1, -2}
    db.remove_inactive_group.assert_not_called()
