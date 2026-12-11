"""Fixes from the Dec 2026 full review (one test block per fix)."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

OWNER, DEV = 111, 222


@pytest.fixture
def owner_only(monkeypatch):
    import src.core.config as cfg
    monkeypatch.setattr(cfg, "AUTHORIZED_USERS", [OWNER])


# ── broadcast: one at a time, owner/WIFU only ──────────────────────────────

def _bc():
    from src.bot.dev_broadcast import BroadcastCommandsMixin

    class B(BroadcastCommandsMixin):
        pass
    b = B()
    b.send_unauthorized_message = AsyncMock()
    return b


def _upd(uid):
    msg = MagicMock()
    msg.reply_text = AsyncMock()
    return SimpleNamespace(effective_user=SimpleNamespace(id=uid), message=msg)


async def test_double_confirm_sends_broadcast_once(owner_only):
    b = _bc()
    started = asyncio.Event()

    async def slow_run(update, context):
        started.set()
        await asyncio.sleep(0.05)
    b._broadcast_confirm_run = AsyncMock(side_effect=slow_run)
    first = asyncio.create_task(b.broadcast_confirm(_upd(OWNER), None))
    await started.wait()
    second = _upd(OWNER)
    await b.broadcast_confirm(second, None)            # tapped again while sending
    await first
    assert b._broadcast_confirm_run.await_count == 1
    assert "already being sent" in second.message.reply_text.await_args.args[0]
    await b.broadcast_confirm(_upd(OWNER), None)       # after it finished: allowed again
    assert b._broadcast_confirm_run.await_count == 2


async def test_broadcast_confirm_refuses_plain_admin(owner_only):
    b = _bc()
    b._broadcast_confirm_run = AsyncMock()
    await b.broadcast_confirm(_upd(DEV), None)
    b._broadcast_confirm_run.assert_not_awaited()
    b.send_unauthorized_message.assert_awaited_once()


async def test_busy_flag_resets_after_error(owner_only):
    b = _bc()
    b._broadcast_confirm_run = AsyncMock(side_effect=RuntimeError("boom"))
    with pytest.raises(RuntimeError):
        await b.broadcast_confirm(_upd(OWNER), None)
    assert b._bc_busy is False


# ── /quiz: never deletes the auto quiz, spam guard ─────────────────────────

def _quiz_bot():
    from src.bot.handlers_main import TelegramQuizBot
    qm = MagicMock()
    qm.get_random_question.return_value = {"id": 7, "question": "Q?", "options": ["a", "b"],
                                           "correct_answer": 1, "category": "GK"}
    b = TelegramQuizBot(qm, db_manager=MagicMock())
    b.db.get_group_open_thread.return_value = None
    b._reply = AsyncMock()
    return b


def _quiz_ctx(mid):
    bot = MagicMock()
    bot.send_poll = AsyncMock(return_value=SimpleNamespace(poll=SimpleNamespace(id="P"), message_id=mid))
    bot.delete_message = AsyncMock()
    return SimpleNamespace(args=[], bot=bot, bot_data={})


def _group_upd():
    chat = SimpleNamespace(id=-100, type="supergroup", title="G", username="")
    msg = SimpleNamespace(message_thread_id=None, is_topic_message=False)
    return SimpleNamespace(effective_chat=chat, effective_user=SimpleNamespace(id=5),
                           effective_message=msg, message=msg, callback_query=None, poll_answer=None)


async def test_quiz_does_not_touch_auto_quiz_state_and_has_cooldown(monkeypatch):
    import src.bot.commands.quiz_cmds as qc
    b = _quiz_bot()
    t = [1000.0]
    monkeypatch.setattr(qc.time, "monotonic", lambda: t[0])
    c1 = _quiz_ctx(50)
    await b.cmd_quiz(_group_upd(), c1)
    assert c1.bot.send_poll.await_count == 1
    b.db.get_active_quiz_state.assert_not_called()      # the hourly auto quiz is left alone
    b.db.save_active_quiz.assert_not_called()
    c1.bot.delete_message.assert_not_awaited()

    c2 = _quiz_ctx(51)
    t[0] += 3                                           # spam inside the cooldown → ignored
    await b.cmd_quiz(_group_upd(), c2)
    c2.bot.send_poll.assert_not_awaited()

    t[0] += qc.QUIZ_COOLDOWN_GROUP
    await b.cmd_quiz(_group_upd(), c2)                  # later: sends, removes only the last /quiz poll
    c2.bot.send_poll.assert_awaited_once()
    c2.bot.delete_message.assert_awaited_once_with(chat_id=-100, message_id=50)


def test_remember_is_bounded(monkeypatch):
    import src.bot.commands.quiz_cmds as qc
    monkeypatch.setattr(qc, "_MAX_TRACKED", 3)
    d = {}
    for i in range(10):
        qc._remember(d, i, i)
    assert list(d) == [7, 8, 9]


# ── MongoDB writes never run on the event loop thread ──────────────────────

async def test_auto_track_and_callback_tracking_run_off_the_event_loop():
    import threading
    from src.bot.handlers_main import TelegramQuizBot
    b = TelegramQuizBot(MagicMock(), db_manager=MagicMock())
    loop_thread = threading.get_ident()
    seen = []
    b.ensure_group_registered = lambda *a, **k: seen.append(threading.get_ident())
    b.ensure_user_registered = lambda *a, **k: seen.append(threading.get_ident())
    upd = _group_upd()
    await b._auto_track(upd, SimpleNamespace(bot_data={}))
    assert len(seen) == 2 and loop_thread not in seen


# ── user stats: no lost updates, no XP for a wrong single answer ────────────

def _stats_db():
    import mongomock
    from src.core.database import DatabaseManager
    db = DatabaseManager.__new__(DatabaseManager)
    db.users_col = mongomock.MongoClient().db.users
    db._check_achievements = lambda *a: None
    return db


class _SlowReads:
    """users collection whose reads take a moment, so a read-then-write race shows up."""
    def __init__(self, col):
        self._col = col

    def find_one(self, *a, **k):
        import time
        doc = self._col.find_one(*a, **k)
        time.sleep(0.002)
        return doc

    def __getattr__(self, name):
        return getattr(self._col, name)


def test_parallel_answers_do_not_lose_xp():
    from concurrent.futures import ThreadPoolExecutor
    db = _stats_db()
    db.users_col = _SlowReads(db.users_col)
    one = {"correct": 1, "wrong": 0, "skipped": 0, "total": 1, "score": 1, "category": "GK"}
    with ThreadPoolExecutor(8) as ex:
        list(ex.map(lambda _: db.record_quiz_result(9, one), range(40)))
    u = db.users_col.find_one({"user_id": 9})
    assert u["correct_answers"] == 40
    assert u["xp"] == 40 * 75                     # 5 + 20 + 50 each, none lost
    assert u["subject_stats"]["GK"] == {"attempted": 40, "correct": 40}


def test_wrong_single_answer_gives_no_xp():
    db = _stats_db()
    db.record_quiz_result(9, {"correct": 0, "wrong": 1, "skipped": 0, "total": 1, "score": 0, "category": "GK"})
    assert db.users_col.find_one({"user_id": 9})["xp"] == 0
    db.record_quiz_result(9, {"correct": 1, "wrong": 1, "skipped": 0, "total": 2, "score": 1, "category": "GK"})
    assert db.users_col.find_one({"user_id": 9})["xp"] == 25      # multi-question quiz keeps its +20


def test_closed_topic_does_not_delete_group_on_broadcast():
    from src.bot.dev_broadcast import _group_gone
    assert not _group_gone("Bad Request: forum topic is closed")
    assert _group_gone("Forbidden: bot was kicked from the supergroup chat")
    assert _group_gone("Bad Request: chat not found")


# ── memory stays flat ──────────────────────────────────────────────────────

def test_random_question_does_not_grow_last_question_time():
    from src.core.quiz import QuizManager
    import collections
    qm = QuizManager.__new__(QuizManager)
    qm.questions = [{"id": i, "question": f"Q{i}", "options": ["a", "b"], "correct_answer": 0} for i in range(100)]
    qm.recent_questions = collections.defaultdict(lambda: collections.deque(maxlen=50))
    qm.last_question_time = collections.defaultdict(dict)
    for _ in range(200):
        qm.get_random_question(chat_id=-5)
    assert not qm.last_question_time


def test_force_join_prunes_old_pending_and_expired_cache():
    import time as _t
    from src.bot import force_join as fj
    f = fj.ForceJoin(AsyncMock(return_value=False), chats=[(-1, "https://t.me/x")])
    old = _t.time() - fj.PENDING_S - 10
    f._pending = {i: (old, None, object()) for i in range(1500)}
    f._pending[99999] = (_t.time(), None, None)
    f._joined_until = {i: _t.time() - 1 for i in range(20001)}
    f._prune()
    assert list(f._pending) == [99999] and not f._joined_until


def test_seen_users_cache_is_pruned():
    from src.bot.handlers_main import TelegramQuizBot
    b = TelegramQuizBot(MagicMock(), db_manager=MagicMock())
    b._USER_CACHE_MAX = 10
    b._seen_users = {i: 0.0 for i in range(20)}             # all long expired
    b.ensure_user_registered(SimpleNamespace(id=777, username="u", first_name="A", last_name=None,
                                             full_name="A"), source="t")
    assert list(b._seen_users) == [777]


# ── WIFU, MODE, web panel, question edit ───────────────────────────────────

async def test_wifu_is_authorized(monkeypatch):
    import src.core.config as cfg
    from src.bot.handlers_main import TelegramQuizBot
    monkeypatch.setattr(cfg, "AUTHORIZED_USERS", [OWNER, 444])
    b = TelegramQuizBot(MagicMock(), db_manager=MagicMock())
    b.db.get_all_developers.return_value = []
    assert await b._is_authorized(444)
    assert not await b._is_authorized(555)


def test_mode_env_wins(monkeypatch):
    from src.core.config import Config
    c = Config.load(validate=False)
    c.webhook_url, c.render_url = "https://x.example", None
    monkeypatch.setenv("MODE", "polling")
    assert c.get_mode() == "polling"
    monkeypatch.setenv("MODE", "")
    assert c.get_mode() == "webhook"                 # old auto-detect still works
    c.webhook_url = None
    monkeypatch.setenv("MODE", "webhook")
    assert c.get_mode() == "webhook"


def test_api_metrics_route(monkeypatch):
    import src.web.app as web
    monkeypatch.setenv("ADMIN_API_KEY", "k" * 20)
    db = MagicMock()
    db.get_user_analytics.return_value = {"u_total": 12, "u_active_d": 3}
    db.get_activity_analytics.return_value = {"a_day": 40, "a_day_ok": 30}
    monkeypatch.setattr(web, "db_manager", db)
    c = web.app.test_client()
    assert c.get("/api/metrics").status_code == 401
    r = c.get("/api/metrics", headers={"X-Admin-Key": "k" * 20})
    assert r.status_code == 200
    assert r.get_json() == {"total_users": 12, "active_users_24h": 3,
                            "qs_d": {"attempts": 40, "correct": 30}}


def _qm_with_one_question():
    from src.core.quiz import QuizManager
    qm = QuizManager.__new__(QuizManager)
    qm.questions = [{"id": 5, "question": "Old?", "options": ["a", "b", "c"], "correct_answer": 1,
                     "category": "GK"}]
    qm.db = MagicMock()
    qm.db.update_question.return_value = True
    return qm


def test_partial_edit_keeps_other_fields():
    qm = _qm_with_one_question()
    assert qm.edit_question_by_db_id(5, {"question": "New?"})
    args = qm.db.update_question.call_args
    assert args.args == (5, "New?", ["a", "b", "c"], 1)
    assert qm.questions[0]["question"] == "New?" and qm.questions[0]["correct_answer"] == 1


@pytest.mark.parametrize("bad", [
    {"question": "  "}, {"options": ["only one"]}, {"options": "a,b"},
    {"correct_answer": 3}, {"correct_answer": -1}, {"correct_answer": True}, {"options": ["a", ""]},
])
def test_invalid_edit_is_refused(bad):
    qm = _qm_with_one_question()
    assert qm.edit_question_by_db_id(5, bad) is False
    qm.db.update_question.assert_not_called()


def test_edit_unknown_question_is_refused():
    qm = _qm_with_one_question()
    qm.db.get_question_by_id.return_value = None
    assert qm.edit_question_by_db_id(99, {"question": "x"}) is False


# ── risks: restart, random question, uploads, big quiz, report page ────────

async def test_restart_confirms_updates_before_exec(monkeypatch):
    import os
    from src.bot.handlers_main import TelegramQuizBot
    b = TelegramQuizBot(MagicMock(), db_manager=MagicMock())
    b._is_owner = lambda uid: True
    b._reply = AsyncMock()
    order = []
    updater = SimpleNamespace(running=True, stop=AsyncMock(side_effect=lambda: order.append("stop")))
    ctx = SimpleNamespace(application=SimpleNamespace(updater=updater))
    monkeypatch.setattr(os, "execv", lambda *a: order.append("exec"))
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    monkeypatch.chdir(__import__("tempfile").mkdtemp())
    await b.cmd_restart(SimpleNamespace(effective_user=SimpleNamespace(id=OWNER)), ctx)
    assert order == ["stop", "exec"]


def test_polling_keeps_pending_updates():
    src = open("main.py").read()
    assert "drop_pending_updates=False" in src and "drop_pending_updates=True,\n                allowed" not in src


def _qm(n):
    from src.core.quiz import QuizManager
    import collections
    qm = QuizManager.__new__(QuizManager)
    qm.questions = [{"id": i, "question": f"Q{i}", "options": ["a", "b"], "correct_answer": 0} for i in range(n)]
    qm.recent_questions = collections.defaultdict(lambda: collections.deque(maxlen=50))
    qm.last_question_time = collections.defaultdict(dict)
    return qm


@pytest.mark.parametrize("n", [60, 1000])
def test_random_question_never_repeats_recent(n):
    qm = _qm(n)
    for _ in range(400):
        recent = set(qm.recent_questions[-5])
        q = qm.get_random_question(chat_id=-5)
        assert q["question"] not in recent


def test_random_question_small_pool_still_works():
    qm = _qm(3)                       # fewer questions than the recent window
    got = {qm.get_random_question(chat_id=-5)["question"] for _ in range(30)}
    assert got <= {"Q0", "Q1", "Q2"} and got


async def test_one_user_cannot_read_many_files_at_once(monkeypatch):
    import src.bot.my_quiz as mq
    gate = asyncio.Event()

    async def slow_heavy(fn, *a):
        await gate.wait()
        return [], "", ""
    monkeypatch.setattr(mq, "run_heavy", slow_heavy)
    monkeypatch.setattr(mq, "_MQ_READING", {})

    class M(mq.MyQuizMixin):
        db = None
    m = M()
    f = SimpleNamespace(download_as_bytearray=AsyncMock(return_value=bytearray(b"x")))
    ctx = SimpleNamespace(bot=SimpleNamespace(get_file=AsyncMock(return_value=f)))
    user = SimpleNamespace(id=9)

    def doc_msg():
        return SimpleNamespace(poll=None, photo=None, text=None, caption=None,
                               document=SimpleNamespace(file_id="F", file_name="a.pdf", file_size=10))
    first = [asyncio.create_task(m._mq_read_msg(ctx, user, doc_msg())) for _ in range(2)]
    await asyncio.sleep(0)
    _, _, note, _ = await m._mq_read_msg(ctx, user, doc_msg())
    assert "still being read" in note
    gate.set()
    await asyncio.gather(*first)
    assert mq._MQ_READING == {}                       # counter released after reading


def _sets_db():
    import mongomock
    from src.core.database import DatabaseManager
    db = DatabaseManager.__new__(DatabaseManager)
    db.quiz_sets_col = mongomock.MongoClient().db.quiz_sets
    db.quiz_sets_col.create_index("id", unique=True)
    return db


def test_quiz_set_id_collision_retries(monkeypatch):
    import secrets
    db = _sets_db()
    ids = iter(["aaaa0000", "aaaa0000", "bbbb1111"])
    monkeypatch.setattr(secrets, "token_hex", lambda n: next(ids))
    q = [{"question": "Q", "options": ["a", "b"], "correct_answer": 0}]
    assert db.create_quiz_set(1, "one", q) == "aaaa0000"
    assert db.create_quiz_set(2, "two", q) == "bbbb1111"
    assert db.get_quiz_set("aaaa0000")["owner"] == 1


def test_too_big_quiz_set_is_refused(monkeypatch):
    import src.core.database as dbm
    db = _sets_db()
    monkeypatch.setattr(dbm, "QUIZ_SET_MAX_BYTES", 2000)
    big = [{"question": "x" * 300, "options": ["a", "b"], "correct_answer": 0}] * 20
    with pytest.raises(ValueError):
        db.create_quiz_set(1, "big", big)
    sid = db.create_quiz_set(1, "small", big[:1])
    assert db.update_quiz_set(sid, 1, {"questions": big}) is False
    assert db.get_quiz_set(sid)["count"] == 1


async def test_failed_save_keeps_the_draft():
    import src.bot.my_quiz as mq

    class M(mq.MyQuizMixin):
        pass
    m = M()
    m.db = MagicMock()
    m.db.create_quiz_set.side_effect = ValueError("quiz set is too big to save")
    m._mq_show = AsyncMock()
    d = {"qs": [{"question": "Q", "options": ["a", "b"], "correct_answer": 0}] * 3, "stage": "name"}
    ctx = SimpleNamespace(user_data={"mq_draft": d}, bot=SimpleNamespace(username="b"))
    await m._mq_save(ctx, SimpleNamespace(id=1), d, "Title")
    assert ctx.user_data["mq_draft"] is d and d["stage"] == "collect"
    assert "save this quiz" in m._mq_show.call_args.args[2]
    m.db.update_quiz_set.assert_not_called()


async def test_report_page_script_cannot_be_broken():
    from src.utils.quiz_report import render_quiz_html
    evil = "</script><img src=x onerror=alert(1)>"
    quiz = {"name": "T", "questions": [{"question": evil, "options": [evil, "b"], "correct_option_id": 0,
                                         "explanation": evil, "reply_text": ""}]}
    data, _ = await render_quiz_html(quiz)
    page = data.decode()
    assert "</script><img" not in page
