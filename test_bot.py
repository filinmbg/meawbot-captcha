"""Сценарії на імітації Telegram: справжній токен не потрібен."""

import asyncio

import pytest
from aiogram.client.default import DefaultBotProperties
from aiogram.methods import BanChatMember, SendMessage, UnbanChatMember
from aiogram.test import Blueprint, BotTestEnvironment, administrator_rights
from aiogram.types import Chat, ChatMemberBanned, ChatMemberLeft, ChatMemberUpdated, Contact, Update, User

import bot as app
import texts
from storage import Storage


class World:
    pass


@pytest.fixture
async def w(monkeypatch):
    w = World()
    w.clock = 1_000_000.0
    monkeypatch.setattr(app.time, "time", lambda: w.clock)
    bp = Blueprint(default=DefaultBotProperties(parse_mode="HTML"))
    old, boss, new = bp.add_user("Оля"), bp.add_user("Бос"), bp.add_user("Нік")
    group = bp.add_supergroup("Група", members={old: "member", boss: "administrator"})
    bp.set_member(group, bp.bot, rights=administrator_rights(can_delete_messages=True, can_restrict_members=True))
    w.storage = Storage(":memory:")
    w.gate = app.Gate(w.storage, app.Settings())
    async with BotTestEnvironment(bp, app.build_dispatcher(w.gate)) as env:
        w.env, w.group = env, group
        w.chat = env.chat(group)
        w.old, w.boss, w.new = (env.user(u).in_(group) for u in (old, boss, new))
        w.old_id, w.new_id = old.id, new.id
        yield w


def texts_in(w):
    return [m.text for m in w.chat.messages if m.text]


async def press(w, actor, user_id, right=True):
    c = w.storage.get(w.group.id, user_id)
    picks = c.answer.split(",")
    if not right:
        picks = [next(str(i) for i in range(8) if str(i) not in picks)]
    for index in picks:
        await actor.click(f"cap:{c.token}:{index}")


async def share(w, phone, owner=None):
    private = w.env.add_private_chat(w.old)
    contact = Contact(phone_number=phone, first_name="Оля", user_id=owner or w.old_id)
    await w.old.in_(private).send(fields={"contact": contact})
    return private


async def test_existing_member_is_asked_privately_and_passes(w):
    await w.old.send("привіт <всім>")
    assert texts_in(w) == []  # ні повідомлення, ні питання в групі не видно
    assert len(w.chat.ephemeral_messages(w.old_id)) == 1
    await press(w, w.old, w.old_id)
    assert "привіт <всім>" in w.chat.ephemeral_messages(w.old_id)[-1].text
    await w.old.send("привіт ще раз")
    assert texts_in(w) == ["привіт ще раз"]


async def test_newcomer_passes(w):
    await w.new.join()
    assert len(w.chat.ephemeral_messages(w.new_id)) == 1
    await w.new.send("спам")
    assert "спам" not in texts_in(w)
    await press(w, w.new, w.new_id)
    await w.new.send("дякую")
    assert "дякую" in texts_in(w)


async def test_silent_newcomer_is_removed_but_may_return(w):
    await w.new.join()
    await w.gate.expire(w.env.bot)
    assert w.env.calls.count(BanChatMember) == 0
    w.clock += 121
    await w.gate.expire(w.env.bot)
    assert w.env.calls.count(BanChatMember) == w.env.calls.count(UnbanChatMember) == 1
    await w.new.join()
    assert w.storage.get(w.group.id, w.new_id)


async def test_silent_existing_member_is_never_removed(w):
    await w.old.send("раз")
    w.clock += 121
    await w.gate.expire(w.env.bot)
    assert w.env.calls.count(BanChatMember) == 0
    await w.old.send("два")
    assert texts_in(w) == [] and w.storage.get(w.group.id, w.old_id)


async def test_newcomer_with_three_mistakes_is_banned_for_a_while(w):
    await w.new.join()
    for _ in range(3):
        await press(w, w.new, w.new_id, right=False)
    assert w.env.calls.last(BanChatMember).until_date
    assert w.env.calls.count(UnbanChatMember) == 0


async def test_existing_member_with_three_mistakes_waits(w):
    await w.old.send("раз")
    for _ in range(3):
        await press(w, w.old, w.old_id, right=False)
    await w.old.send("два")
    assert w.storage.get(w.group.id, w.old_id) is None and texts_in(w) == []
    assert w.env.calls.count(BanChatMember) == 0
    w.clock += 601
    await w.old.send("три")
    assert w.storage.get(w.group.id, w.old_id)


async def test_admin_writes_freely_and_can_trust(w):
    await w.boss.send("оголошення")
    assert "оголошення" in texts_in(w)
    from aiogram.types import Message
    earlier = Message(message_id=9999, date=0, chat=Chat(id=w.group.id, type="supergroup"),
                      from_user=w.old.user.as_user(), text="давнє")
    await w.boss.send("/trust", fields={"reply_to_message": earlier})
    await w.old.send("я свій")
    assert "я свій" in texts_in(w)


async def test_member_cannot_trust(w):
    await w.old.send("/trust")
    assert not w.storage.is_verified(w.group.id, w.old_id)
    assert texts_in(w) == []


async def test_burst_makes_one_question(w):
    await asyncio.gather(*(w.old.send(f"спам {i}") for i in range(5)))
    assert w.env.calls.count(SendMessage) == 1 and texts_in(w) == []


async def test_falls_back_to_public_question_and_only_target_can_answer(w):
    await w.old.send("раз")
    for _ in range(2):
        w.clock += 31
        await w.old.send("ще")
    c = w.storage.get(w.group.id, w.old_id)
    assert c.message_id and len(texts_in(w)) == 1
    await w.boss.click(f"cap:{c.token}:{c.answer.split(',')[0]}")
    assert not w.storage.is_verified(w.group.id, w.old_id)
    await press(w, w.old, w.old_id)
    assert w.storage.is_verified(w.group.id, w.old_id) and texts_in(w) == []


async def test_channel_sender_is_deleted_but_group_and_linked_channel_are_not(w):
    foreign = Chat(id=-1009, type="channel", title="Спам")
    own = Chat(id=w.group.id, type="supergroup", title="Група")
    await w.old.send("реклама", fields={"sender_chat": foreign})
    await w.old.send("від групи", fields={"sender_chat": own})
    await w.old.send("пост", fields={"sender_chat": foreign, "is_automatic_forward": True})
    assert texts_in(w) == ["від групи", "пост"]


async def test_group_upgrade_keeps_verified(w):
    w.storage.verify(-5, w.old_id)
    w.storage.migrate(-5, w.group.id)
    assert w.storage.is_verified(w.group.id, w.old_id)


async def test_bot_reports_missing_rights(w):
    assert texts.READY != texts.NEED_RIGHTS
    await w.boss.remove_bot()
    await w.boss.add_bot()
    assert texts.NEED_RIGHTS in texts_in(w)


async def test_hard_by_default_needs_all_pictures_in_order(w):
    await w.old.send("раз")
    c = w.storage.get(w.group.id, w.old_id)
    first, second, *_ = c.answer.split(",")
    assert len(c.answer.split(",")) == 4
    await w.old.click(f"cap:{c.token}:{first}")
    await w.old.click(f"cap:{c.token}:{first}")  # подвійне натискання не є помилкою
    c = w.storage.get(w.group.id, w.old_id)
    assert (c.progress, c.attempts) == (1, 0)
    await w.old.click(f"cap:{c.token}:{c.answer.split(',')[2]}")  # не за порядком
    c = w.storage.get(w.group.id, w.old_id)
    assert (c.progress, c.attempts) == (0, 1)


@pytest.mark.parametrize("phone", ["+380501234567", "380501234567"])
async def test_own_ukrainian_number_switches_open_question_to_easy(w, phone):
    await w.old.send("раз")
    private = await share(w, phone)
    c = w.storage.get(w.group.id, w.old_id)
    assert c.easy and len(c.answer.split(",")) == 1
    assert not any(m.contact for m in private.messages)  # номер прибрано з чату
    question = w.chat.ephemeral_messages(w.old_id)[-1]
    assert not any(b.url for row in question.reply_markup.inline_keyboard for b in row)
    await press(w, w.old, w.old_id)
    assert w.storage.is_verified(w.group.id, w.old_id)


@pytest.mark.parametrize("phone,owner", [("+48501234567", None), ("+380501234567", 424242), ("+3805012", None)])
async def test_foreign_or_someone_elses_number_stays_hard(w, phone, owner):
    await w.old.send("раз")
    await share(w, phone, owner)
    assert not w.storage.is_ukrainian(w.old_id)
    assert not w.storage.get(w.group.id, w.old_id).easy


async def test_number_is_not_stored(w, tmp_path):
    await share(w, "+380501234567")
    assert "501234567" not in "".join(w.storage.db.iterdump())


async def test_start_offers_share_button(w):
    private = w.env.add_private_chat(w.old)
    await w.old.in_(private).send("/start phone")
    assert private.messages[-1].text == texts.PHONE_ASK


def test_database_of_first_version_is_upgraded(tmp_path):
    import sqlite3
    path = str(tmp_path / "old.db")
    db = sqlite3.connect(path)
    db.executescript("CREATE TABLE challenges (chat_id, user_id, token);"
                     "CREATE TABLE verified (chat_id INTEGER, user_id INTEGER, PRIMARY KEY (chat_id, user_id));"
                     "INSERT INTO verified VALUES (-1, 7);")
    db.close()
    storage = Storage(path)
    assert storage.is_verified(-1, 7) and storage.of_user(7) == []


QUESTION = "/question Про що <група>?\n+ Про котів\n- Про крипту\n— Про роботу"


async def test_group_question_follows_pictures_for_newcomer(w):
    await w.boss.send(QUESTION)
    assert texts_in(w) == []  # правильної відповіді в групі не видно
    await w.new.join()
    await press(w, w.new, w.new_id)
    c = w.storage.get(w.group.id, w.new_id)
    assert c.extra and not w.storage.is_verified(w.group.id, w.new_id)
    shown = w.chat.ephemeral_messages(w.new_id)[-1]
    assert "Про що <група>?" in shown.text
    buttons = [row[0].text for row in shown.reply_markup.inline_keyboard]
    assert sorted(buttons) == ["Про котів", "Про крипту", "Про роботу"]
    assert buttons[int(c.answer)] == "Про котів"
    await w.new.click(f"cap:{c.token}:{c.answer}")
    assert w.storage.is_verified(w.group.id, w.new_id)


async def test_group_question_cannot_be_guessed_by_elimination(w):
    await w.boss.send(QUESTION)
    await w.new.join()
    await press(w, w.new, w.new_id)
    for _ in range(2):
        c = w.storage.get(w.group.id, w.new_id)
        await w.new.click(f"cap:{c.token}:{(int(c.answer) + 1) % 3}")
    assert w.env.calls.count(BanChatMember) == 1


async def test_group_question_is_not_for_members_from_before_the_bot(w):
    await w.boss.send(QUESTION)
    await w.old.send("раз")
    await press(w, w.old, w.old_id)
    assert w.storage.is_verified(w.group.id, w.old_id)


async def test_group_question_survives_reminder_and_being_switched_off(w):
    await w.boss.send(QUESTION)
    await w.new.join()
    await press(w, w.new, w.new_id)
    w.clock += 31
    await w.new.send("ау")
    assert w.storage.get(w.group.id, w.new_id).extra
    await w.boss.send("/question off")
    w.clock += 31
    await w.new.send("ау")
    assert not w.storage.get(w.group.id, w.new_id).extra
    await press(w, w.new, w.new_id)
    assert w.storage.is_verified(w.group.id, w.new_id)


async def test_only_admin_sets_question_and_only_for_own_group(w):
    await w.old.send(QUESTION)
    assert w.storage.questions(w.group.id) == []
    await w.boss.send(QUESTION, ephemeral=True)
    assert w.storage.questions(w.group.id)[0].right == ["Про котів"]
    assert w.storage.questions(-777) == []


@pytest.mark.parametrize("raw", ["", "Питання?", "Питання?\n- а\n- б", "Питання?\n+ а", "+ а\n- б",
                                 "Раз?\n+ а\n- б\nДва?\n+ а", "Питання?\n+ а\n- а", "Питання?\n+ " + "а" * 61 + "\n- б"])
def test_bad_question_format_is_refused(raw):
    assert app.parse_questions(raw) == []


TWO = "/question Хто нявкає?\n+ Кіт\n+ Кішка\n- Собака\n- Риба\nСкільки лап?\n+ 4\n- 2\n- 6"


@pytest.mark.parametrize("choice", ["Кіт", "Кішка"])
async def test_two_questions_in_a_row_and_any_right_answer_counts(w, choice):
    await w.boss.send(TWO)
    await w.new.join()
    await press(w, w.new, w.new_id)
    for number, answer in [(1, choice), (2, "4")]:
        shown = w.chat.ephemeral_messages(w.new_id)[-1]
        assert f"питання {number} з 2" in shown.text
        assert not w.storage.is_verified(w.group.id, w.new_id)
        await w.new.click(next(r[0] for r in shown.reply_markup.inline_keyboard if r[0].text == answer))
    assert w.storage.is_verified(w.group.id, w.new_id)
    assert len(w.chat.ephemeral_messages(w.new_id)) == 1  # усе в одному повідомленні


async def test_wrong_answer_repeats_the_same_question(w):
    await w.boss.send(TWO)
    await w.new.join()
    await press(w, w.new, w.new_id)
    shown = w.chat.ephemeral_messages(w.new_id)[-1]
    await w.new.click(next(r[0] for r in shown.reply_markup.inline_keyboard if r[0].text == "Собака"))
    c = w.storage.get(w.group.id, w.new_id)
    assert (c.extra, c.attempts) == (1, 1)


async def fail_entry(w, silent):
    """Один невдалий вхід; пауза після нього минає."""
    await w.new.join()
    if silent:
        w.clock += 121
        await w.gate.expire(w.env.bot)
    else:
        for _ in range(3):
            await press(w, w.new, w.new_id, right=False)
        if w.env.calls.last(BanChatMember).until_date:
            await w.env.bot.unban_chat_member(w.group.id, w.new_id, only_if_banned=True)
    w.clock += 601


def status(w):
    return w.chat.member(w.new_id).status


async def test_autoban_is_off_by_default(w):
    for _ in range(5):
        await fail_entry(w, silent=True)
    assert status(w) != "kicked"


@pytest.mark.parametrize("silent", [True, False])
async def test_autoban_after_chosen_number_of_failed_entries(w, silent):
    await w.boss.send("/autoban 2")
    assert not w.storage.autoban(w.group.id).enabled  # кількість не вмикає блокування
    await w.boss.send("/autoban on")
    assert texts_in(w) == []
    await fail_entry(w, silent)
    assert status(w) != "kicked"
    await fail_entry(w, silent)
    assert status(w) == "kicked"
    assert w.env.calls.last(BanChatMember).until_date is None


async def test_passing_resets_failed_entries(w):
    await w.boss.send("/autoban on")
    await fail_entry(w, silent=True)
    await w.new.join()
    await press(w, w.new, w.new_id)
    assert w.storage.add_failed_entry(w.group.id, w.new_id) == 1


async def test_leaving_after_mistake_counts_but_plain_leaving_does_not(w):
    await w.boss.send("/autoban on")
    await w.new.join()
    await w.new.leave()
    await w.new.join()
    await press(w, w.new, w.new_id, right=False)
    await w.new.leave()
    assert w.storage.add_failed_entry(w.group.id, w.new_id) == 2


async def test_admin_unban_resets_count_but_bots_own_unban_does_not(w):
    await w.boss.send("/autoban on")
    user = w.new.user.as_user()

    def unban(actor):
        return Update(update_id=10**6, chat_member=ChatMemberUpdated(
            chat=Chat(id=w.group.id, type="supergroup"), from_user=actor, date=0,
            old_chat_member=ChatMemberBanned(user=user, until_date=0), new_chat_member=ChatMemberLeft(user=user)))

    w.storage.add_failed_entry(w.group.id, w.new_id)
    await w.env.feed(unban(User(id=w.env.bot.id, is_bot=True, first_name="Bot")))
    assert w.storage.add_failed_entry(w.group.id, w.new_id) == 2
    await w.env.feed(unban(w.boss.user.as_user()))
    assert w.storage.add_failed_entry(w.group.id, w.new_id) == 1


@pytest.mark.parametrize("arg", ["0", "101", "багато", "-1", "²"])
async def test_autoban_ignores_bad_numbers(w, arg):
    await w.boss.send(f"/autoban {arg}")
    assert w.storage.autoban(w.group.id).limit == 3


async def test_member_cannot_change_autoban(w):
    await w.old.send("/autoban on")
    assert not w.storage.autoban(w.group.id).enabled


async def test_existing_member_is_never_autobanned(w):
    await w.boss.send("/autoban 1")
    await w.boss.send("/autoban on")
    await w.old.send("раз")
    for _ in range(3):
        await press(w, w.old, w.old_id, right=False)
    assert w.env.calls.count(BanChatMember) == 0


async def test_connection_still_verifies_certificates():
    import ssl
    context = app.make_session()._connector_init["ssl"]
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname


async def test_questions_can_be_switched_off_and_on_without_retyping(w):
    await w.boss.send(TWO)
    await w.boss.send("/question off")
    assert w.storage.questions(w.group.id) == [] and len(w.storage.saved_questions(w.group.id)) == 2
    await w.new.join()
    await press(w, w.new, w.new_id)
    assert w.storage.is_verified(w.group.id, w.new_id)  # лише картинки
    await w.boss.send("/question on")
    assert len(w.storage.questions(w.group.id)) == 2
    status = w.chat.ephemeral_messages(w.boss.user.id)[-1].text
    assert "увімкнено" in status and "Скільки лап?" in status


async def test_bad_format_and_empty_group_show_help_and_keep_questions(w):
    await w.boss.send("/question on")
    assert "Хто нявкає?" in w.chat.ephemeral_messages(w.boss.user.id)[-1].text
    await w.boss.send(TWO)
    await w.boss.send("/question щось не те")
    assert len(w.storage.questions(w.group.id)) == 2


def test_saved_questions_survive_upgrade(tmp_path):
    import sqlite3
    path = str(tmp_path / "old.db")
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE group_questions (chat_id INTEGER PRIMARY KEY, data TEXT)")
    db.execute("INSERT INTO group_questions VALUES (-1, ?)", ('[{"text": "a", "right": ["b"], "wrong": ["c"]}]',))
    db.commit()
    db.close()
    for _ in range(2):  # повторний запуск теж нічого не ламає
        assert Storage(path).questions(-1)[0].text == "a"


async def test_check_button_lets_existing_member_pass_ahead(w):
    await w.boss.send("/check")
    assert texts_in(w) == [texts.CHECK_TEXT]
    await w.old.click("check")
    assert len(w.chat.ephemeral_messages(w.old_id)) == 1
    await w.old.click("check")  # друге натискання не дублює питання
    assert len(w.chat.ephemeral_messages(w.old_id)) == 1
    await press(w, w.old, w.old_id)
    assert w.chat.ephemeral_messages(w.old_id)[-1].text == texts.PASSED
    await w.old.send("привіт")
    assert "привіт" in texts_in(w)
    await w.old.click("check")
    assert w.storage.get(w.group.id, w.old_id) is None


async def test_check_accepts_own_text_and_only_from_admin(w):
    await w.boss.send("/check Тест <1>")
    assert texts_in(w) == ["Тест <1>"]
    await w.old.send("/check Спам")
    assert texts_in(w) == ["Тест <1>"]


async def test_admin_sees_whole_check_every_time(w):
    await w.boss.send(TWO)
    await w.boss.send("/check")
    boss = w.boss.user.id
    for _ in range(2):
        await w.boss.click("check")
        await press(w, w.boss, boss)
        for _ in range(2):
            c = w.storage.get(w.group.id, boss)
            assert c.extra
            await w.boss.click(f"cap:{c.token}:{c.answer.split(',')[0]}")
        assert w.storage.get(w.group.id, boss) is None


async def test_check_button_does_not_bypass_pause(w):
    await w.boss.send("/check")
    await w.old.click("check")
    for _ in range(3):
        await press(w, w.old, w.old_id, right=False)
    await w.old.click("check")
    assert w.storage.get(w.group.id, w.old_id) is None
