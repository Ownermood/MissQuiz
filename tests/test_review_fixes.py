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
