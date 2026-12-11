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
