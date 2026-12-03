"""Force-join Villan Community: DM gate, join card, Verify Join, auto-verify on channel join."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from telegram import CallbackQuery, Chat, ChatMemberLeft, ChatMemberMember, ChatMemberUpdated, Message, Update, User
from telegram.error import BadRequest, NetworkError
from telegram.ext import ApplicationHandlerStop

from src.bot import force_join as fj

CH = -1004443904846
UID = 777
U = User(UID, "Tester", False)


def run(c):
    return asyncio.run(c)


def ctx(statuses):
    """statuses: uid → status in the channel (missing = left)."""
    bot = MagicMock()

    async def gcm(chat_id, uid):
        st = statuses.get(uid, "left")
        if isinstance(st, Exception):
            raise st
        return SimpleNamespace(status=st)
    bot.get_chat_member = AsyncMock(side_effect=gcm)
    bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=55))
    bot.delete_message = AsyncMock()
    app = MagicMock()
    app.process_update = AsyncMock()
    return SimpleNamespace(bot=bot, application=app)


def dm(text="/start", uid=UID):
    chat = Chat(uid, "private")
    m = Message(1, None, chat, from_user=User(uid, "T", False), text=text)
    return Update(1, message=m)


class _Q(CallbackQuery):
    """Records answer() instead of calling Telegram."""
    async def answer(self, *a, **kw):
        self.__dict__.setdefault("_answers", []).append(kw)


def cb(data, uid=UID):
    q = _Q("1", User(uid, "T", False), "i", data=data,
                      message=Message(2, None, Chat(uid, "private"), from_user=User(1, "bot", True), text="x"))
    return Update(2, callback_query=q)


def gate(f, update, c):
    try:
        run(f.gate(update, c))
        return "pass"
    except ApplicationHandlerStop:
        return "stop"


def make(admin=False, chats=None):
    async def is_auth(uid):
        return admin
    return fj.ForceJoin(is_auth, [(CH, "https://t.me/VillanCommunity")] if chats is None else chats)


def test_parse_env():
    assert fj.parse(None) == [(CH, "https://t.me/VillanCommunity")]
    assert fj.parse("off") == [] and fj.parse("") == []
    assert fj.parse("-1001|https://t.me/a, -1002|https://t.me/b") == [(-1001, "https://t.me/a"), (-1002, "https://t.me/b")]
    assert fj.parse("abc|x,-1003|u") == [(-1003, "u")]


def test_non_member_gets_card_and_nothing_else_runs():
    f, c = make(), ctx({})
    assert gate(f, dm(), c) == "stop"
    args, kw = c.bot.send_message.call_args
    assert args[0] == UID and "Villan Community" in args[1]
    rows = kw["reply_markup"].inline_keyboard
    assert rows[0][0].url == "https://t.me/VillanCommunity" and rows[-1][0].callback_data == fj.VERIFY_CB


def test_member_passes_and_is_cached():
    f, c = make(), ctx({UID: "member"})
    assert gate(f, dm(), c) == "pass"
    assert gate(f, dm("hi"), c) == "pass"
    assert c.bot.get_chat_member.await_count == 1                  # cached: no second API call


def test_admin_and_groups_are_never_gated():
    f, c = make(admin=True), ctx({})
    assert gate(f, dm(), c) == "pass"
    f, c = make(), ctx({})
    grp = Update(3, message=Message(3, None, Chat(-100, "supergroup"), from_user=U, text="/quiz"))
    assert gate(f, grp, c) == "pass" and not c.bot.get_chat_member.await_count


def test_off_means_no_gate():
    f, c = make(chats=[]), ctx({})
    assert gate(f, dm(), c) == "pass"


def test_verify_button_not_joined_alerts_joined_replays_start():
    f, c = make(), ctx({})
    start = dm("/start bt_abc")
    assert gate(f, start, c) == "stop"
    u = cb(fj.VERIFY_CB)
    assert gate(f, u, c) == "stop"
    assert u.callback_query.__dict__["_answers"][-1].get("show_alert")
    assert not c.application.process_update.await_count
    c2 = ctx({UID: "member"})
    assert gate(f, cb(fj.VERIFY_CB), c2) == "stop"
    c2.bot.delete_message.assert_awaited_with(UID, 55)              # the card goes
    c2.application.process_update.assert_awaited_once_with(start)   # the deep link runs by itself
    assert gate(f, dm("hi"), c2) == "pass"


def test_auto_verify_on_channel_join_and_leaving_asks_again():
    f, c = make(), ctx({})
    start = dm()
    gate(f, start, c)
    joined = Update(9, chat_member=ChatMemberUpdated(Chat(CH, "channel"), U, 0, ChatMemberLeft(U), ChatMemberMember(U)))
    c2 = ctx({UID: "member"})
    run(f.on_join(joined, c2))
    c2.application.process_update.assert_awaited_once_with(start)
    left = Update(10, chat_member=ChatMemberUpdated(Chat(CH, "channel"), U, 0, ChatMemberMember(U), ChatMemberLeft(U)))
    run(f.on_join(left, c2))
    assert gate(f, dm(), ctx({})) == "stop"                         # left the channel: card again


def test_join_without_a_card_or_other_chat_does_nothing():
    f, c = make(), ctx({UID: "member"})
    other = Update(9, chat_member=ChatMemberUpdated(Chat(-1009, "channel"), U, 0, ChatMemberLeft(U), ChatMemberMember(U)))
    run(f.on_join(other, c))
    joined = Update(9, chat_member=ChatMemberUpdated(Chat(CH, "channel"), U, 0, ChatMemberLeft(U), ChatMemberMember(U)))
    run(f.on_join(joined, c))
    assert not c.application.process_update.await_count and not c.bot.send_message.await_count


def test_bot_not_admin_or_network_error_lets_people_through():
    f, c = make(), ctx({UID: BadRequest("Member list is inaccessible")})
    assert gate(f, dm(), c) == "pass"
    f, c = make(), ctx({UID: NetworkError("timeout")})
    assert gate(f, dm(), c) == "pass"
    f, c = make(), ctx({UID: BadRequest("User not found")})
    assert gate(f, dm(), c) == "stop"


def test_registered_first_and_chat_member_updates_on():
    from telegram.ext import ChatMemberHandler, TypeHandler
    from src.bot.handlers_main import ALLOWED_UPDATES, TelegramQuizBot
    b = TelegramQuizBot(MagicMock(), db_manager=MagicMock())
    added = []
    b.application = MagicMock()
    b.application.add_handler.side_effect = lambda h, group=0: added.append((group, h))
    b._register_handlers()
    first = min(g for g, _ in added)
    assert any(g == first and isinstance(h, TypeHandler) for g, h in added)
    assert any(isinstance(h, ChatMemberHandler) and h.chat_member_types == ChatMemberHandler.CHAT_MEMBER for _, h in added)
    assert "chat_member" in ALLOWED_UPDATES
