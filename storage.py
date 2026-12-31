"""Пам'ять бота в SQLite: хто перевірений, кому поставлене питання, хто на паузі."""

import json
import sqlite3
from dataclasses import asdict, dataclass, fields


@dataclass
class Challenge:
    chat_id: int
    user_id: int
    token: str  # ідентифікатор питання, він же в кнопках
    # Номери правильних кнопок через кому. На картинках їх натискають по черзі,
    # у додатковому питанні досить однієї.
    answer: str
    newcomer: bool
    easy: bool  # легка перевірка: людина підтвердила український номер
    expires_at: float
    sent_at: float
    sends: int = 1
    extra: int = 0  # 0 = картинки, далі номер додаткового питання групи
    attempts: int = 0
    progress: int = 0  # скільки картинок уже натиснуто правильно
    ephemeral_id: int | None = None  # особисте повідомлення
    message_id: int | None = None  # звичайне повідомлення (запасний варіант)
    thread_id: int | None = None
    held: bool = False  # бот видалив повідомлення цієї людини
    saved_text: str = ""


@dataclass
class ExtraQuestion:
    text: str
    right: list[str]
    wrong: list[str]


@dataclass
class Autoban:
    enabled: bool = False
    limit: int = 3  # після стількох невдалих входів людина блокується назавжди


COLUMNS = [f.name for f in fields(Challenge)]


class Storage:
    def __init__(self, path: str) -> None:
        self.db = sqlite3.connect(path, isolation_level=None)
        old = [row[1] for row in self.db.execute("PRAGMA table_info(challenges)")]
        if old and old != COLUMNS:
            self.db.execute("DROP TABLE challenges")  # лише поточні питання зі старої версії
        self.db.executescript(
            f"""
            CREATE TABLE IF NOT EXISTS verified (
                chat_id INTEGER, user_id INTEGER, PRIMARY KEY (chat_id, user_id));
            CREATE TABLE IF NOT EXISTS locked (
                chat_id INTEGER, user_id INTEGER, until REAL, PRIMARY KEY (chat_id, user_id));
            CREATE TABLE IF NOT EXISTS joined (
                chat_id INTEGER, user_id INTEGER, PRIMARY KEY (chat_id, user_id));
            CREATE TABLE IF NOT EXISTS group_questions (
                chat_id INTEGER PRIMARY KEY, data TEXT, enabled INTEGER DEFAULT 1);
            CREATE TABLE IF NOT EXISTS autoban (chat_id INTEGER PRIMARY KEY, enabled INTEGER, attempts INTEGER);
            CREATE TABLE IF NOT EXISTS failed_entries (
                chat_id INTEGER, user_id INTEGER, count INTEGER, PRIMARY KEY (chat_id, user_id));
            CREATE TABLE IF NOT EXISTS ukrainian (user_id INTEGER PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS challenges (
                {", ".join(COLUMNS)}, PRIMARY KEY (chat_id, user_id));
            """
        )

        if len(self.db.execute("PRAGMA table_info(group_questions)").fetchall()) == 2:
            # База попередньої версії: збережені питання лишаються й увімкнені.
            self.db.execute("ALTER TABLE group_questions ADD COLUMN enabled INTEGER DEFAULT 1")

    def is_verified(self, chat_id: int, user_id: int) -> bool:
        return self._one("SELECT 1 FROM verified WHERE chat_id=? AND user_id=?", chat_id, user_id) is not None

    def verify(self, chat_id: int, user_id: int) -> None:
        self.db.execute("INSERT OR IGNORE INTO verified VALUES (?, ?)", (chat_id, user_id))
        self.forgive(chat_id, user_id)
        self.db.execute("DELETE FROM joined WHERE chat_id=? AND user_id=?", (chat_id, user_id))
        self.remove(chat_id, user_id)

    def lock(self, chat_id: int, user_id: int, until: float) -> None:
        self.db.execute("INSERT OR REPLACE INTO locked VALUES (?, ?, ?)", (chat_id, user_id, until))

    def is_locked(self, chat_id: int, user_id: int, now: float) -> bool:
        row = self._one("SELECT until FROM locked WHERE chat_id=? AND user_id=?", chat_id, user_id)
        return row is not None and row[0] > now

    def mark_joined(self, chat_id: int, user_id: int) -> None:
        """Людина зайшла вже при боті, тож їй належить і додаткове питання."""
        self.db.execute("INSERT OR IGNORE INTO joined VALUES (?, ?)", (chat_id, user_id))

    def has_joined(self, chat_id: int, user_id: int) -> bool:
        return self._one("SELECT 1 FROM joined WHERE chat_id=? AND user_id=?", chat_id, user_id) is not None

    def autoban(self, chat_id: int) -> Autoban:
        row = self._one("SELECT enabled, attempts FROM autoban WHERE chat_id=?", chat_id)
        return Autoban(bool(row[0]), row[1]) if row else Autoban()

    def set_autoban(self, chat_id: int, autoban: Autoban) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO autoban VALUES (?, ?, ?)", (chat_id, autoban.enabled, autoban.limit)
        )

    def add_failed_entry(self, chat_id: int, user_id: int) -> int:
        self.db.execute(
            "INSERT INTO failed_entries VALUES (?, ?, 1) ON CONFLICT DO UPDATE SET count = count + 1",
            (chat_id, user_id),
        )
        return self._one("SELECT count FROM failed_entries WHERE chat_id=? AND user_id=?", chat_id, user_id)[0]

    def forgive(self, chat_id: int, user_id: int) -> None:
        """Забуває невдалі входи та паузу."""
        self.db.execute("DELETE FROM failed_entries WHERE chat_id=? AND user_id=?", (chat_id, user_id))
        self.db.execute("DELETE FROM locked WHERE chat_id=? AND user_id=?", (chat_id, user_id))

    def questions(self, chat_id: int) -> list[ExtraQuestion]:
        """Питання, які зараз ставляться новачкам: порожньо, якщо їх вимкнено."""
        return self.saved_questions(chat_id) if self.questions_enabled(chat_id) else []

    def questions_enabled(self, chat_id: int) -> bool:
        return self._one("SELECT 1 FROM group_questions WHERE chat_id=? AND enabled=1", chat_id) is not None

    def enable_questions(self, chat_id: int, enabled: bool) -> None:
        self.db.execute("UPDATE group_questions SET enabled=? WHERE chat_id=?", (enabled, chat_id))

    def saved_questions(self, chat_id: int) -> list[ExtraQuestion]:
        row = self._one("SELECT data FROM group_questions WHERE chat_id=?", chat_id)
        return [ExtraQuestion(**item) for item in json.loads(row[0])] if row else []

    def set_questions(self, chat_id: int, questions: list[ExtraQuestion]) -> None:
        data = json.dumps([asdict(question) for question in questions], ensure_ascii=False)
        self.db.execute("INSERT OR REPLACE INTO group_questions VALUES (?, ?, 1)", (chat_id, data))

    def is_ukrainian(self, user_id: int) -> bool:
        return self._one("SELECT 1 FROM ukrainian WHERE user_id=?", user_id) is not None

    def mark_ukrainian(self, user_id: int) -> None:
        """Зберігаємо лише сам факт, номер не записуємо ніде."""
        self.db.execute("INSERT OR IGNORE INTO ukrainian VALUES (?)", (user_id,))

    def save(self, c: Challenge) -> None:
        marks = ", ".join("?" for _ in COLUMNS)
        self.db.execute(
            f"INSERT OR REPLACE INTO challenges ({', '.join(COLUMNS)}) VALUES ({marks})",
            [getattr(c, name) for name in COLUMNS],
        )

    def get(self, chat_id: int, user_id: int) -> Challenge | None:
        return self._challenge("chat_id=? AND user_id=?", chat_id, user_id)

    def by_token(self, token: str) -> Challenge | None:
        return self._challenge("token=?", token)

    def of_user(self, user_id: int) -> list[tuple[int, int]]:
        return self.db.execute("SELECT chat_id, user_id FROM challenges WHERE user_id=?", (user_id,)).fetchall()

    def remove(self, chat_id: int, user_id: int) -> None:
        self.db.execute("DELETE FROM challenges WHERE chat_id=? AND user_id=?", (chat_id, user_id))

    def expired(self, now: float) -> list[tuple[int, int]]:
        return self.db.execute("SELECT chat_id, user_id FROM challenges WHERE expires_at<=?", (now,)).fetchall()

    def extend_all(self, expires_at: float) -> None:
        """Після перезапуску дає всім новий час: поки бот не працював, відповісти було неможливо."""
        self.db.execute("UPDATE challenges SET expires_at=?", (expires_at,))

    def migrate(self, old_id: int, new_id: int) -> None:
        """Telegram змінює id групи, коли вона стає супергрупою."""
        for table in ("verified", "locked", "joined", "group_questions", "autoban", "failed_entries"):
            self.db.execute(f"UPDATE OR REPLACE {table} SET chat_id=? WHERE chat_id=?", (new_id, old_id))
        self.db.execute("DELETE FROM challenges WHERE chat_id=?", (old_id,))

    def _one(self, sql: str, *args):
        return self.db.execute(sql, args).fetchone()

    def _challenge(self, where: str, *args) -> Challenge | None:
        row = self._one(f"SELECT {', '.join(COLUMNS)} FROM challenges WHERE {where}", *args)
        return Challenge(*row) if row else None
