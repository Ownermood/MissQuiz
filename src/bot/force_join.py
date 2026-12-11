"""Force-join (owner decision): in the bot's DM, people must join Villan Community before using it.

* Gate: a TypeHandler in the earliest handler group. A DM message or button from someone who is not
  in every force-join chat gets the join card (Join Villan Community + Verify Join) and nothing else runs.
* Auto-verify: when the bot is an admin of the channel, Telegram sends a chat_member update the moment
  the person joins. The card is deleted and what they asked for (e.g. /start or a deep link) runs by itself.
  "Verify Join" does the same by hand.
* Groups, polls and inline mode are never gated: group quizzes keep working for everyone.
* The owner and bot admins are never gated.
* If the bot cannot read the channel's members (not an admin / wrong ID) or Telegram is unreachable,
  people are let through and the problem is logged: a setup mistake must not lock everyone out.

Config (.env): FORCE_JOIN=-1004443904846|https://t.me/VillanCommunity  (several: comma separated)
               FORCE_JOIN=off   → no gate. Not set → Villan Community.
"""
from __future__ import annotations

import logging
import os
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatMemberStatus, ParseMode
from telegram.error import BadRequest, Forbidden, NetworkError, TimedOut
from telegram.ext import ApplicationHandlerStop, ContextTypes

logger = logging.getLogger(__name__)

DEFAULT = "-1004443904846|https://t.me/VillanCommunity"
VERIFY_CB = "fj_check"
JOIN_CACHE_S = 15 * 60          # a member is not asked again for 15 minutes (no API call per tap)
PENDING_S = 24 * 3600           # a join card waits this long for the auto-verify
SETUP_ERRORS = ("member list is inaccessible", "chat not found", "not enough rights",
                "bot is not a member", "chat_admin_required")
OK = {ChatMemberStatus.MEMBER, ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER,
      ChatMemberStatus.RESTRICTED}

CARD_TEXT = ("<b>👋 Welcome to Miss Quiz Bot</b>\n\n"
             "<blockquote>📢 Join <b>Villan Community</b> first to use the bot.</blockquote>\n"
             "<blockquote>✅ Then press <b>Verify Join</b> (or just come back: it opens by itself).</blockquote>")


def parse(raw: str | None) -> list[tuple[int, str]]:
    raw = DEFAULT if raw is None else raw.strip()
    if raw.lower() in ("", "off", "0", "none", "false"):
        return []
    out = []
    for item in raw.split(","):
        cid, _, url = item.strip().partition("|")
        try:
            out.append((int(cid), url.strip()))
        except ValueError:
            logger.warning(f"[force-join] bad FORCE_JOIN item {item!r}: skipped")
    return out


class ForceJoin:
    def __init__(self, is_authorized, chats: list[tuple[int, str]] | None = None):
        self.is_authorized = is_authorized              # async (uid) -> bool: owner / bot admins
        self.chats = parse(os.getenv("FORCE_JOIN")) if chats is None else chats
        self._joined_until: dict[int, float] = {}
        self._pending: dict[int, tuple[float, int | None, Update | None]] = {}   # uid → (since, card id, update)
        self._alerted: dict[int, float] = {}

    # ── membership ────────────────────────────────────────────────

    async def _in_chat(self, bot, chat_id: int, uid: int) -> bool:
        try:
            m = await bot.get_chat_member(chat_id, uid)
            return m.status in OK
        except (BadRequest, Forbidden) as e:
            text = str(e).lower()
            if any(x in text for x in SETUP_ERRORS):
                if time.time() - self._alerted.get(chat_id, 0) > 3600:
                    self._alerted[chat_id] = time.time()
                    logger.error(f"[force-join] cannot check {chat_id}: {e}. Make the bot an ADMIN of that "
                                 "channel (or fix FORCE_JOIN). Users are let through meanwhile.")
                return True
            return False                                     # user not found / never joined
        except (NetworkError, TimedOut) as e:
            logger.warning(f"[force-join] {uid} in {chat_id}: {e} → let through (could not check)")
            return True

    async def missing(self, bot, uid: int) -> list[tuple[int, str]]:
        return [(cid, url) for cid, url in self.chats if not await self._in_chat(bot, cid, uid)]

    def _prune(self) -> None:
        """Drop expired entries: _pending keeps whole Update objects, so users who
        never join used to stay in RAM forever."""
        now = time.time()
        if len(self._pending) > 1000:
            for uid in [u for u, v in list(self._pending.items()) if now - v[0] > PENDING_S]:
                self._pending.pop(uid, None)
        if len(self._joined_until) > 20000:
            for uid in [u for u, t in list(self._joined_until.items()) if t < now]:
                self._joined_until.pop(uid, None)

    def forget(self, uid: int) -> None:
        self._joined_until.pop(uid, None)

    # ── the card ──────────────────────────────────────────────────

    def card_markup(self, todo: list[tuple[int, str]]) -> InlineKeyboardMarkup:
        rows = [[InlineKeyboardButton("Join Villan Community" if len(todo) == 1 else f"Join channel {i + 1}", url=url)]
                for i, (_, url) in enumerate(todo) if url]
        rows.append([InlineKeyboardButton("Verify Join", callback_data=VERIFY_CB)])
        return InlineKeyboardMarkup(rows)

    async def _send_card(self, bot, uid: int, todo, update: Update | None) -> None:
        old = self._pending.get(uid)
        if old and old[1]:
            try:
                await bot.delete_message(uid, old[1])        # one card at a time
            except Exception:
                pass
        msg = await bot.send_message(uid, CARD_TEXT, parse_mode=ParseMode.HTML,
                                     reply_markup=self.card_markup(todo))
        keep = update if update is not None and update.message is not None else (old[2] if old else None)
        self._pending[uid] = (time.time(), getattr(msg, "message_id", None), keep)

    async def _verified(self, context: ContextTypes.DEFAULT_TYPE, uid: int) -> None:
        """Joined: delete the card and run what they asked for (their message), else /start."""
        self._joined_until[uid] = time.time() + JOIN_CACHE_S
        item = self._pending.pop(uid, None)
        if item and item[1]:
            try:
                await context.bot.delete_message(uid, item[1])
            except Exception:
                pass
        replay = item[2] if item and time.time() - item[0] < PENDING_S else None
        if replay is not None:
            await context.application.process_update(replay)
        else:
            await context.bot.send_message(uid, "<b>✅ Verified! Send /start to begin.</b>", parse_mode=ParseMode.HTML)

    # ── handlers ──────────────────────────────────────────────────

    async def gate(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """TypeHandler(Update), earliest group. Raises ApplicationHandlerStop to block."""
        if not self.chats:
            return
        chat, user = update.effective_chat, update.effective_user
        if chat is None or user is None or chat.type != "private" or user.is_bot:
            return
        if update.message is None and update.callback_query is None:
            return
        uid = user.id
        self._prune()
        cq = update.callback_query
        is_verify = cq is not None and cq.data == VERIFY_CB
        if not is_verify and self._joined_until.get(uid, 0) > time.time():
            return
        if await self.is_authorized(uid):
            self._joined_until[uid] = time.time() + JOIN_CACHE_S
            if is_verify:
                await cq.answer()
                await self._verified(context, uid)
                raise ApplicationHandlerStop
            return
        todo = await self.missing(context.bot, uid)
        if not todo:
            if is_verify:
                await cq.answer("✅ Verified")
                await self._verified(context, uid)
                raise ApplicationHandlerStop
            self._joined_until[uid] = time.time() + JOIN_CACHE_S
            return
        self.forget(uid)
        if cq is not None:
            try:
                await cq.answer("Please join Villan Community first, then press Verify Join.", show_alert=True)
            except Exception:
                pass
            if not is_verify or uid not in self._pending:
                await self._send_card(context.bot, uid, todo, None)
        else:
            await self._send_card(context.bot, uid, todo, update)
        raise ApplicationHandlerStop

    async def on_join(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """ChatMemberHandler(CHAT_MEMBER): someone joined a force-join channel (bot must be admin there)."""
        cm = update.chat_member
        if cm is None or cm.chat.id not in {cid for cid, _ in self.chats}:
            return
        uid = cm.new_chat_member.user.id
        if cm.new_chat_member.status not in OK:
            self.forget(uid)                                 # left: asked again next time
            return
        if uid not in self._pending:
            return
        if await self.missing(context.bot, uid):             # several channels: all of them first
            return
        try:
            await self._verified(context, uid)
        except Exception as e:
            logger.warning(f"[force-join] auto-verify for {uid} failed: {e}")
