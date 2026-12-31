"""MeawBot: капча для новачків і для наявних учасників при першому повідомленні."""

import asyncio
import logging
import os
import random
import secrets
import ssl
import time
from dataclasses import dataclass
from html import escape
from weakref import WeakValueDictionary

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ChatMemberStatus, ChatType, ContentType, ParseMode
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import (
    JOIN_TRANSITION,
    KICKED,
    LEAVE_TRANSITION,
    LEFT,
    ChatMemberUpdatedFilter,
    Command,
    CommandObject,
    CommandStart,
)
from aiogram.types import (
    BotCommand,
    BotCommandScopeAllChatAdministrators,
    CallbackQuery,
    ChatMemberUpdated,
    EphemeralMessageParameters,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    User,
)
from dotenv import load_dotenv

import texts
from storage import Challenge, ExtraQuestion, Storage

log = logging.getLogger("meawbot")

EASY_BUTTONS, EASY_PICKS = 8, 1
HARD_BUTTONS, HARD_PICKS = 12, 4  # натиснути чотири картинки по черзі
MAX_QUESTIONS = 5
RESEND_AFTER = 30  # с: не надсилати нове питання на кожне повідомлення
PRIVATE_SENDS = 2  # після стількох особистих питань без відповіді питаємо відкрито
MAX_SAVED_TEXT = 3500
ADMIN_CACHE_SECONDS = 300
ADMINS = {ChatMemberStatus.CREATOR, ChatMemberStatus.ADMINISTRATOR}
GROUPS = F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP})

# Службові повідомлення: людина їх не писала, тому капчі не потребують.
SERVICE = {
    ContentType.NEW_CHAT_MEMBERS, ContentType.LEFT_CHAT_MEMBER, ContentType.PINNED_MESSAGE,
    ContentType.NEW_CHAT_TITLE, ContentType.NEW_CHAT_PHOTO, ContentType.DELETE_CHAT_PHOTO,
    ContentType.GROUP_CHAT_CREATED, ContentType.SUPERGROUP_CHAT_CREATED,
    ContentType.MESSAGE_AUTO_DELETE_TIMER_CHANGED, ContentType.CHAT_OWNER_LEFT,
    ContentType.CHAT_OWNER_CHANGED, ContentType.MIGRATE_TO_CHAT_ID, ContentType.MIGRATE_FROM_CHAT_ID,
    ContentType.BOOST_ADDED, ContentType.VIDEO_CHAT_SCHEDULED, ContentType.VIDEO_CHAT_STARTED,
    ContentType.VIDEO_CHAT_ENDED, ContentType.VIDEO_CHAT_PARTICIPANTS_INVITED,
}


@dataclass
class Settings:
    answer_seconds: int = 120
    max_attempts: int = 3
    cooldown_seconds: int = 600
    kick_silent_newcomers: bool = True
    block_channel_senders: bool = True

    @classmethod
    def from_env(cls) -> "Settings":
        env = os.environ.get
        return cls(
            answer_seconds=int(env("ANSWER_SECONDS", "120")),
            max_attempts=int(env("MAX_ATTEMPTS", "3")),
            cooldown_seconds=int(env("COOLDOWN_SECONDS", "600")),
            kick_silent_newcomers=env("KICK_SILENT_NEWCOMERS", "1") == "1",
            block_channel_senders=env("BLOCK_CHANNEL_SENDERS", "1") == "1",
        )


def parse_questions(raw: str) -> list[ExtraQuestion]:
    """Розбирає «питання, + правильні, - неправильні» скільки завгодно разів; порожньо, якщо формат не той."""
    questions: list[ExtraQuestion] = []
    for line in filter(None, map(str.strip, raw.splitlines())):
        mark, option = line[0], line[1:].strip()
        current = questions[-1] if questions else None
        if mark in "+-–—":  # телефони міняють дефіс на тире
            if current is None:
                return []
            (current.right if mark == "+" else current.wrong).append(option)
        elif current and not current.right and not current.wrong:
            current.text += "\n" + line
        else:
            questions.append(ExtraQuestion(line, [], []))
    if len(questions) > MAX_QUESTIONS or not all(map(is_valid, questions)):
        return []
    return questions


def is_valid(question: ExtraQuestion) -> bool:
    options = question.right + question.wrong
    return bool(
        question.right and question.wrong and len(options) <= 8 and len(set(options)) == len(options)
        and all(0 < len(option) <= 60 for option in options) and len(question.text) <= 500
    )


class Gate:
    """Уся логіка перевірки."""

    def __init__(self, storage: Storage, settings: Settings) -> None:
        self.storage = storage
        self.settings = settings
        self._admins: dict[tuple[int, int], float] = {}
        # Повідомлення обробляються паралельно; замок не дає поставити два питання одразу.
        self._locks: WeakValueDictionary[tuple[int, int], asyncio.Lock] = WeakValueDictionary()

    def lock(self, chat_id: int, user_id: int) -> asyncio.Lock:
        key = (chat_id, user_id)
        lock = self._locks.get(key)
        if lock is None:
            lock = self._locks[key] = asyncio.Lock()
        return lock

    async def is_admin(self, bot: Bot, chat_id: int, user_id: int) -> bool:
        key = (chat_id, user_id)
        if self._admins.get(key, 0) > time.time():
            return True
        member = await bot.get_chat_member(chat_id, user_id)
        if member.status not in ADMINS:
            return False
        self._admins[key] = time.time() + ADMIN_CACHE_SECONDS
        return True

    # --- події ---

    async def on_message(self, message: Message) -> None:
        chat, user, bot = message.chat, message.from_user, message.bot
        if message.ephemeral_message_id is not None:
            return  # його й так бачить лише бот
        if message.is_automatic_forward or message.content_type in SERVICE:
            return
        if message.sender_chat:
            # Від імені самої групи пишуть лише анонімні адміністратори.
            if message.sender_chat.id != chat.id and self.settings.block_channel_senders:
                await quiet(bot.delete_message(chat.id, message.message_id))
            return
        if user is None or user.is_bot:
            return

        async with self.lock(chat.id, user.id):
            if self.storage.is_verified(chat.id, user.id) or await self.is_admin(bot, chat.id, user.id):
                return
            await quiet(bot.delete_message(chat.id, message.message_id))
            now = time.time()
            if self.storage.is_locked(chat.id, user.id, now):
                return
            challenge = self.storage.get(chat.id, user.id)
            if challenge is None:
                challenge = self._new_challenge(chat.id, user.id, newcomer=False)
                challenge.held = True
                challenge.saved_text = (message.text or "")[:MAX_SAVED_TEXT]
                challenge.thread_id = message.message_thread_id if message.is_topic_message else None
                await self._send(bot, challenge, user, held=True)
                return
            challenge.held = True
            if message.text:
                joined = f"{challenge.saved_text}\n\n{message.text}".strip()
                challenge.saved_text = joined[:MAX_SAVED_TEXT]
            if now - challenge.sent_at >= RESEND_AFTER and challenge.message_id is None:
                await self._remove_question(bot, challenge)
                challenge.sends += 1
                if not challenge.newcomer:
                    challenge.expires_at = now + self.settings.answer_seconds
                await self._send(bot, challenge, user, held=True)
            else:
                self.storage.save(challenge)

    async def on_join(self, event: ChatMemberUpdated) -> None:
        user = event.new_chat_member.user
        # Кого додав чи схвалив хтось інший, той може бути офлайн і не побачити питання,
        # тож його перевіримо при першому повідомленні.
        if user.is_bot:
            return
        if not self.storage.is_verified(event.chat.id, user.id):
            self.storage.mark_joined(event.chat.id, user.id)
        if event.from_user.id != user.id:
            if event.old_chat_member.status == ChatMemberStatus.KICKED:
                self.storage.forgive(event.chat.id, user.id)  # адміністратор повернув заблокованого
            return
        async with self.lock(event.chat.id, user.id):
            if self.storage.is_verified(event.chat.id, user.id) or self.storage.get(event.chat.id, user.id):
                return
            if self.storage.is_locked(event.chat.id, user.id, time.time()):
                return
            await self._send(event.bot, self._new_challenge(event.chat.id, user.id, newcomer=True), user)

    async def on_leave(self, event: ChatMemberUpdated) -> None:
        user = event.new_chat_member.user
        async with self.lock(event.chat.id, user.id):
            challenge = self.storage.get(event.chat.id, user.id)
            if challenge is None:
                return
            await self._remove_question(event.bot, challenge)
            self.storage.remove(event.chat.id, user.id)
            # Вихід після помилок теж невдала спроба, інакше виходом можна скидати лічильник помилок.
            if challenge.newcomer and challenge.attempts and event.from_user.id == user.id:
                if self._entry_failed(challenge):
                    await quiet(event.bot.ban_chat_member(event.chat.id, user.id))

    async def on_unban(self, event: ChatMemberUpdated) -> None:
        """Адміністратор розблокував людину: рахуємо її спроби заново."""
        if event.from_user.id not in {event.bot.id, event.new_chat_member.user.id}:
            self.storage.forgive(event.chat.id, event.new_chat_member.user.id)

    async def on_check(self, query: CallbackQuery) -> None:
        """Кнопка «Пройти перевірку» під повідомленням бота."""
        chat, user, bot = query.message.chat, query.from_user, query.bot
        async with self.lock(chat.id, user.id):
            # Адміністратор може проходити перевірку скільки завгодно разів, щоб побачити її цілком.
            admin = await self.is_admin(bot, chat.id, user.id)
            now = time.time()
            challenge = self.storage.get(chat.id, user.id)
            if self.storage.is_verified(chat.id, user.id) and not admin:
                await quiet(query.answer(texts.CHECK_DONE, show_alert=True))
                return
            if self.storage.is_locked(chat.id, user.id, now) and not admin:
                await quiet(query.answer(texts.CHECK_LOCKED, show_alert=True))
                return
            if challenge and (now - challenge.sent_at < RESEND_AFTER or challenge.message_id is not None):
                await quiet(query.answer(texts.CHECK_WAIT, show_alert=True))
                return
            if challenge:
                await self._remove_question(bot, challenge)
                challenge.sends += 1
                if not challenge.newcomer:
                    challenge.expires_at = now + self.settings.answer_seconds
            else:
                if admin:
                    self.storage.mark_joined(chat.id, user.id)  # щоб побачити й питання групи
                challenge = self._new_challenge(chat.id, user.id, newcomer=False)
                challenge.thread_id = query.message.message_thread_id if query.message.is_topic_message else None
            await self._send(bot, challenge, user, query_id=query.id)
            await quiet(query.answer())

    async def on_answer(self, query: CallbackQuery) -> None:
        _, token, choice = query.data.split(":")
        found = self.storage.by_token(token)
        if found is None:
            await quiet(query.answer(texts.STALE, show_alert=True))
            return
        if found.user_id != query.from_user.id:
            await quiet(query.answer(texts.NOT_YOURS, show_alert=True))
            return
        async with self.lock(found.chat_id, found.user_id):
            challenge = self.storage.by_token(token)  # могло змінитися, поки чекали
            if challenge is None:
                await quiet(query.answer(texts.STALE))
                return
            picks = challenge.answer.split(",")
            if challenge.extra:
                if choice in picks:
                    await self._next(query, challenge)
                else:
                    await self._wrong(query, challenge)
            elif choice == picks[challenge.progress]:
                challenge.progress += 1
                if challenge.progress == len(picks):
                    await self._next(query, challenge)
                else:
                    self.storage.save(challenge)
                    done = texts.PROGRESS.format(done=challenge.progress, total=len(picks))
                    await quiet(query.answer(done))
            elif challenge.progress and choice == picks[challenge.progress - 1]:
                await quiet(query.answer())  # випадкове подвійне натискання
            else:
                await self._wrong(query, challenge)

    async def on_contact(self, message: Message) -> None:
        """Номер, надісланий боту в особистому чаті."""
        contact, user, bot = message.contact, message.from_user, message.bot
        await quiet(bot.delete_message(message.chat.id, message.message_id))
        # user_id збігається, лише коли людина ділиться власним номером.
        if contact.user_id != user.id or message.forward_origin:
            await quiet(message.answer(texts.PHONE_NOT_OWN))
            return
        digits = "".join(filter(str.isdigit, contact.phone_number))
        if not (digits.startswith("380") and len(digits) == 12):
            await quiet(message.answer(texts.PHONE_FOREIGN, reply_markup=ReplyKeyboardRemove()))
            return
        self.storage.mark_ukrainian(user.id)
        for chat_id, user_id in self.storage.of_user(user.id):
            async with self.lock(chat_id, user_id):
                challenge = self.storage.get(chat_id, user_id)
                if challenge is None or challenge.easy or challenge.extra:
                    continue
                challenge.expires_at = time.time() + self.settings.answer_seconds
                keyboard, task = await self._new_question(bot, challenge)
                self.storage.save(challenge)
                await self._edit(bot, challenge, self._question_text(challenge, user, task), keyboard)
        await quiet(message.answer(texts.PHONE_OK, reply_markup=ReplyKeyboardRemove()))

    async def expire(self, bot: Bot) -> None:
        """Закриває питання, на які не відповіли вчасно."""
        for chat_id, user_id in self.storage.expired(time.time()):
            async with self.lock(chat_id, user_id):
                challenge = self.storage.get(chat_id, user_id)
                if challenge is None or challenge.expires_at > time.time():
                    continue
                self.storage.remove(chat_id, user_id)
                await self._remove_question(bot, challenge)
                if challenge.newcomer and self.settings.kick_silent_newcomers:
                    # Без остаточного блокування одразу розблоковуємо: людина може зайти ще раз.
                    forever = self._entry_failed(challenge)
                    if await quiet(bot.ban_chat_member(chat_id, user_id)) and not forever:
                        await quiet(bot.unban_chat_member(chat_id, user_id, only_if_banned=True))

    # --- кроки перевірки ---

    async def _passed(self, query: CallbackQuery, c: Challenge) -> None:
        self.storage.verify(c.chat_id, c.user_id)
        await quiet(query.answer("✅"))
        if c.ephemeral_id is None:
            await self._remove_question(query.bot, c)
        if c.saved_text:
            text = texts.PASSED_WITH_TEXT.format(text=escape(c.saved_text))
        else:
            text = texts.PASSED_RESEND if c.held else texts.PASSED
        await self._tell(query, c, text)

    def _extra_question(self, c: Challenge) -> ExtraQuestion | None:
        questions = self.storage.questions(c.chat_id)
        return questions[c.extra - 1] if 0 < c.extra <= len(questions) else None

    async def _next(self, query: CallbackQuery, c: Challenge) -> None:
        """Поточний крок пройдено: наступне питання групи або кінець перевірки."""
        joined = self.storage.has_joined(c.chat_id, c.user_id)
        if not joined or c.extra >= len(self.storage.questions(c.chat_id)):
            await self._passed(query, c)
            return
        c.extra, c.attempts = c.extra + 1, 0
        c.expires_at = time.time() + self.settings.answer_seconds
        keyboard, task = await self._new_question(query.bot, c)
        self.storage.save(c)
        await quiet(query.answer("✅"))
        await self._edit(query.bot, c, self._question_text(c, query.from_user, task), keyboard)

    async def _wrong(self, query: CallbackQuery, c: Challenge) -> None:
        c.attempts += 1
        allowed = self.settings.max_attempts
        if question := self._extra_question(c):
            # Інакше правильну відповідь можна знайти простим перебором.
            allowed = min(allowed, len(question.wrong))
        left = allowed - c.attempts
        await quiet(query.answer("❌"))
        if left > 0:
            keyboard, task = await self._new_question(query.bot, c)
            text = texts.WRONG.format(left=left) + self._question_text(c, query.from_user, task)
            self.storage.save(c)
            await self._edit(query.bot, c, text, keyboard)
            return
        now = time.time()
        until = now + max(60, self.settings.cooldown_seconds)  # бан коротший за 30 с Telegram вважає вічним
        self.storage.remove(c.chat_id, c.user_id)
        self.storage.lock(c.chat_id, c.user_id, until)
        if c.ephemeral_id is None:
            await self._remove_question(query.bot, c)
        forever = c.newcomer and self._entry_failed(c)
        minutes = max(1, round(self.settings.cooldown_seconds / 60))
        await self._tell(query, c, texts.BANNED if forever else texts.FAILED.format(minutes=minutes))
        if c.newcomer:
            until_date = None if forever else int(until)
            await quiet(query.bot.ban_chat_member(c.chat_id, c.user_id, until_date=until_date))

    def _entry_failed(self, c: Challenge) -> bool:
        """Рахує невдалий вхід; True, якщо людину час заблокувати назавжди."""
        autoban = self.storage.autoban(c.chat_id)
        return autoban.enabled and self.storage.add_failed_entry(c.chat_id, c.user_id) >= autoban.limit

    def _new_challenge(self, chat_id: int, user_id: int, newcomer: bool) -> Challenge:
        now = time.time()
        return Challenge(
            chat_id=chat_id, user_id=user_id, token="", answer="", newcomer=newcomer, easy=False,
            expires_at=now + self.settings.answer_seconds, sent_at=now,
        )

    async def _new_question(self, bot: Bot, c: Challenge) -> tuple[InlineKeyboardMarkup, str]:
        question = self._extra_question(c)
        if question:
            return self._extra_keyboard(c, question), question.text
        c.extra = 0  # питання могли вимкнути, поки людина відповідала
        c.easy = self.storage.is_ukrainian(c.user_id)
        count, picks = (EASY_BUTTONS, EASY_PICKS) if c.easy else (HARD_BUTTONS, HARD_PICKS)
        pictures = random.sample(list(texts.PICTURES), count)
        order = secrets.SystemRandom().sample(range(count), picks)
        c.token = secrets.token_hex(8)
        c.answer = ",".join(map(str, order))
        c.progress = 0
        buttons = [
            InlineKeyboardButton(text=picture, callback_data=f"cap:{c.token}:{i}")
            for i, picture in enumerate(pictures)
        ]
        rows = [buttons[i : i + 4] for i in range(0, count, 4)]
        if not c.easy:
            link = f"https://t.me/{(await bot.me()).username}?start=phone"
            rows.append([InlineKeyboardButton(text=texts.PHONE_BUTTON, url=link)])
        words = ", ".join(texts.PICTURES[pictures[i]] for i in order)
        task = (texts.TASK_EASY if c.easy else texts.TASK_HARD).format(words=words)
        return InlineKeyboardMarkup(inline_keyboard=rows), task

    def _extra_keyboard(self, c: Challenge, question: ExtraQuestion) -> InlineKeyboardMarkup:
        options = question.right + question.wrong
        secrets.SystemRandom().shuffle(options)
        c.token, c.progress = secrets.token_hex(8), 0
        c.answer = ",".join(str(i) for i, option in enumerate(options) if option in question.right)
        rows = [
            [InlineKeyboardButton(text=option, callback_data=f"cap:{c.token}:{i}")]
            for i, option in enumerate(options)
        ]
        return InlineKeyboardMarkup(inline_keyboard=rows)

    def _question_text(self, c: Challenge, user: User, task: str) -> str:
        name = f'<a href="tg://user?id={user.id}">{escape(user.full_name)}</a>'
        seconds = max(1, round(c.expires_at - time.time()))
        if c.extra:
            total = len(self.storage.questions(c.chat_id))
            return texts.EXTRA.format(
                name=name, question=escape(task), seconds=seconds, number=c.extra, total=total
            )
        return texts.QUESTION.format(name=name, task=task, seconds=seconds)

    async def _send(
        self, bot: Bot, c: Challenge, user: User, held: bool = False, query_id: str | None = None
    ) -> None:
        keyboard, task = await self._new_question(bot, c)
        text = self._question_text(c, user, task) + (texts.HELD_NOTE if held else "")
        c.sent_at = time.time()
        c.ephemeral_id = c.message_id = None
        # Зберігаємо до надсилання, щоб швидка відповідь знайшла питання.
        self.storage.save(c)
        if c.sends <= PRIVATE_SENDS:
            sent = await quiet(
                bot.send_message(
                    c.chat_id, text, reply_markup=keyboard, message_thread_id=c.thread_id,
                    ephemeral_message_parameters=EphemeralMessageParameters(
                        receiver_user_id=c.user_id, callback_query_id=query_id
                    ),
                )
            )
            if sent:
                c.ephemeral_id = sent.ephemeral_message_id
        if c.ephemeral_id is None:
            # Старий застосунок міг не показати особисте повідомлення: питаємо відкрито.
            sent = await quiet(
                bot.send_message(c.chat_id, text, reply_markup=keyboard, message_thread_id=c.thread_id)
            )
            if sent:
                c.message_id = sent.message_id
        if c.ephemeral_id is None and c.message_id is None:
            # Питання не дійшло, тож карати за мовчання не можна.
            self.storage.remove(c.chat_id, c.user_id)
            return
        self.storage.save(c)

    async def _edit(self, bot: Bot, c: Challenge, text: str, keyboard: InlineKeyboardMarkup | None = None) -> None:
        if c.ephemeral_id is not None:
            await quiet(
                bot.edit_ephemeral_message_text(
                    chat_id=c.chat_id, receiver_user_id=c.user_id, ephemeral_message_id=c.ephemeral_id,
                    text=text, reply_markup=keyboard,
                )
            )
        elif c.message_id is not None:
            await quiet(
                bot.edit_message_text(text=text, chat_id=c.chat_id, message_id=c.message_id, reply_markup=keyboard)
            )

    async def _tell(self, query: CallbackQuery, c: Challenge, text: str) -> None:
        """Показує підсумок лише цій людині."""
        if c.ephemeral_id is not None:
            await self._edit(query.bot, c, text)
        else:
            await quiet(
                query.bot.send_message(
                    c.chat_id, text, message_thread_id=c.thread_id,
                    ephemeral_message_parameters=EphemeralMessageParameters(
                        receiver_user_id=c.user_id, callback_query_id=query.id
                    ),
                )
            )

    async def _remove_question(self, bot: Bot, c: Challenge) -> None:
        if c.ephemeral_id is not None:
            await quiet(bot.delete_ephemeral_message(c.chat_id, c.user_id, c.ephemeral_id))
        elif c.message_id is not None:
            await quiet(bot.delete_message(c.chat_id, c.message_id))


async def quiet(call):
    """Виконує запит; помилку Telegram пише в журнал, щоб одна невдача не зупинила перевірку."""
    try:
        return await call
    except TelegramAPIError as error:
        log.warning("Telegram: %s", error)
        return None


async def answer_admin(message: Message, text: str) -> None:
    """Прибирає команду з групи (у ній може бути правильна відповідь) і відповідає лише адміністратору."""
    bot, chat_id = message.bot, message.chat.id
    if message.ephemeral_message_id is None:
        await quiet(bot.delete_message(chat_id, message.message_id))
    thread_id = message.message_thread_id if message.is_topic_message else None
    sent = None
    if not message.sender_chat:
        sent = await quiet(
            bot.send_message(
                chat_id, text, message_thread_id=thread_id,
                ephemeral_message_parameters=EphemeralMessageParameters(receiver_user_id=message.from_user.id),
            )
        )
    if sent is None:  # анонімному адміністратору особисте повідомлення не надіслати
        await quiet(bot.send_message(chat_id, text, message_thread_id=thread_id))


def build_dispatcher(gate: Gate) -> Dispatcher:
    router = Router()

    @router.my_chat_member(GROUPS)
    async def on_my_rights(event: ChatMemberUpdated) -> None:
        me = event.new_chat_member
        if me.status in {ChatMemberStatus.LEFT, ChatMemberStatus.KICKED}:
            return
        ok = me.status == ChatMemberStatus.ADMINISTRATOR and me.can_delete_messages and me.can_restrict_members
        await quiet(event.bot.send_message(event.chat.id, texts.READY if ok else texts.NEED_RIGHTS))

    router.chat_member(GROUPS, ChatMemberUpdatedFilter(JOIN_TRANSITION))(gate.on_join)
    router.chat_member(GROUPS, ChatMemberUpdatedFilter(LEAVE_TRANSITION))(gate.on_leave)
    router.chat_member(GROUPS, ChatMemberUpdatedFilter(KICKED >> LEFT))(gate.on_unban)
    router.callback_query(F.data == "check", F.message.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}))(
        gate.on_check
    )
    router.callback_query(F.data.startswith("cap:"))(gate.on_answer)

    private = F.chat.type == ChatType.PRIVATE
    router.message(private, F.contact)(gate.on_contact)

    @router.message(private, CommandStart())
    async def on_start(message: Message) -> None:
        button = KeyboardButton(text=texts.PHONE_SHARE, request_contact=True)
        keyboard = ReplyKeyboardMarkup(keyboard=[[button]], resize_keyboard=True, one_time_keyboard=True)
        await quiet(message.answer(texts.PHONE_ASK, reply_markup=keyboard))

    @router.message(GROUPS, F.migrate_to_chat_id)
    async def on_migrate(message: Message) -> None:
        gate.storage.migrate(message.chat.id, message.migrate_to_chat_id)

    async def from_admin(message: Message) -> bool:
        if message.sender_chat:
            return message.sender_chat.id == message.chat.id
        return bool(message.from_user) and await gate.is_admin(message.bot, message.chat.id, message.from_user.id)

    @router.message(GROUPS, Command("trust"), from_admin)
    async def on_trust(message: Message) -> None:
        target = message.reply_to_message and message.reply_to_message.from_user
        if target is None or target.is_bot:
            await message.answer(texts.TRUST_HELP)
            return
        async with gate.lock(message.chat.id, target.id):
            gate.storage.verify(message.chat.id, target.id)
        await message.answer(texts.TRUSTED.format(name=escape(target.full_name)))

    @router.message(GROUPS, Command("question"), from_admin)
    async def on_question(message: Message, command: CommandObject) -> None:
        chat_id = message.chat.id
        raw = (command.args or "").strip()
        if raw.lower() in {"on", "off"}:
            gate.storage.enable_questions(chat_id, raw.lower() == "on")
        elif questions := parse_questions(raw):
            gate.storage.set_questions(chat_id, questions)
        elif raw:
            await answer_admin(message, texts.EXTRA_HELP)
            return
        saved = gate.storage.saved_questions(chat_id)
        if saved:
            state = texts.STATE_ON if gate.storage.questions_enabled(chat_id) else texts.STATE_OFF
            listed = "\n".join(f"{i}. <b>{escape(q.text)}</b>" for i, q in enumerate(saved, 1))
            reply = texts.EXTRA_STATUS.format(state=state, questions=listed)
        else:
            reply = texts.EXTRA_HELP
        await answer_admin(message, reply)

    @router.message(GROUPS, Command("autoban"), from_admin)
    async def on_autoban(message: Message, command: CommandObject) -> None:
        autoban = gate.storage.autoban(message.chat.id)
        arg = (command.args or "").strip().lower()
        if arg in {"on", "off"}:
            autoban.enabled = arg == "on"
        elif arg.isascii() and arg.isdigit() and 1 <= int(arg) <= 100:
            autoban.limit = int(arg)
        gate.storage.set_autoban(message.chat.id, autoban)
        state = texts.STATE_ON if autoban.enabled else texts.STATE_OFF
        await answer_admin(message, texts.AUTOBAN_STATUS.format(state=state, limit=autoban.limit))

    @router.message(GROUPS, Command("check"), from_admin)
    async def on_check_command(message: Message, command: CommandObject) -> None:
        """Публікує від імені бота запрошення пройти перевірку; текст можна задати свій."""
        if message.ephemeral_message_id is None:
            await quiet(message.bot.delete_message(message.chat.id, message.message_id))
        button = InlineKeyboardButton(text=texts.CHECK_BUTTON, callback_data="check")
        await quiet(
            message.bot.send_message(
                message.chat.id, escape((command.args or "").strip()) or texts.CHECK_TEXT,
                message_thread_id=message.message_thread_id if message.is_topic_message else None,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[button]]),
            )
        )

    # Останнім: усе інше, що пишуть у групі.
    router.message(GROUPS)(gate.on_message)

    dispatcher = Dispatcher()
    dispatcher.include_router(router)
    return dispatcher


async def watch_expired(gate: Gate, bot: Bot) -> None:
    while True:
        await asyncio.sleep(5)
        try:
            await gate.expire(bot)
        except Exception:
            log.exception("Не вдалося закрити прострочені питання")


def make_session() -> AiohttpSession:
    """З'єднання, що довіряє ще й сертифікатам системи: їх підставляють антивіруси, як-от Avast."""
    session = AiohttpSession()
    context: ssl.SSLContext = session._connector_init["ssl"]
    context.load_default_certs()
    return session


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    load_dotenv()
    token = os.environ.get("BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("Вкажіть BOT_TOKEN у файлі .env (дивіться README.md)")
    settings = Settings.from_env()
    storage = Storage(os.environ.get("DB_PATH", "meawbot.db"))
    storage.extend_all(time.time() + settings.answer_seconds)
    gate = Gate(storage, settings)
    dispatcher = build_dispatcher(gate)
    async with Bot(token, session=make_session(), default=DefaultBotProperties(parse_mode=ParseMode.HTML)) as bot:
        await quiet(
            bot.set_my_commands(
                [
                    BotCommand(command="question", description="Додаткові питання для новачків", is_ephemeral=True),
                    BotCommand(command="autoban", description="Блокування після невдалих входів", is_ephemeral=True),
                    BotCommand(command="check", description="Повідомлення з кнопкою перевірки", is_ephemeral=True),
                    BotCommand(command="trust", description="Пропустити людину без перевірки"),
                ],
                scope=BotCommandScopeAllChatAdministrators(),
            )
        )
        watcher = asyncio.create_task(watch_expired(gate, bot))
        try:
            # chat_member Telegram надсилає, лише якщо його явно попросити.
            await dispatcher.start_polling(bot, allowed_updates=dispatcher.resolve_used_update_types())
        finally:
            watcher.cancel()


if __name__ == "__main__":
    asyncio.run(main())
