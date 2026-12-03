"""
Телеграм-бот для обліку внесків на випускний.

Щомісяця кожен учасник здає по 1000 грн (з вересня 2026 по травень 2027).
Адмін (ти) додає учасників і вносить платежі.
Кожен учасник вводить своє прізвище та ім'я і бачить ТІЛЬКИ свої внески.

Налаштування через змінні середовища:
    BOT_TOKEN  - токен від @BotFather
    ADMIN_ID   - твій Telegram ID (дізнатись можна в боті @userinfobot)
    DB_PATH    - (необов'язково) шлях до файлу бази, за замовчуванням fund.db

Список учасників можна покласти у файл students.txt поруч із bot.py
(одне «Прізвище Ім'я» на рядок) - бот сам додасть їх при запуску.
"""

import asyncio
import html
import logging
import os
import re
import sqlite3
from contextlib import closing
from datetime import datetime

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import KeyboardButton, Message, ReplyKeyboardMarkup

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
DB_PATH = os.getenv("DB_PATH", "fund.db")
STUDENTS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "students.txt")

# ------------------------------------------------------------ Параметри збору

MONTHLY_AMOUNT = 1000          # скільки здає кожен щомісяця (грн)
SCHEDULE_START = (2026, 9)     # вересень 2026
SCHEDULE_END = (2027, 5)       # травень 2027

BTN_BALANCE = "💰 Мій баланс"

MONTHS = {
    1: "Січень", 2: "Лютий", 3: "Березень", 4: "Квітень",
    5: "Травень", 6: "Червень", 7: "Липень", 8: "Серпень",
    9: "Вересень", 10: "Жовтень", 11: "Листопад", 12: "Грудень",
}


def build_schedule() -> list[str]:
    year, month = SCHEDULE_START
    result = []
    while (year, month) <= SCHEDULE_END:
        result.append(f"{year}-{month:02d}")
        month += 1
        if month > 12:
            year, month = year + 1, 1
    return result


SCHEDULE = build_schedule()
TOTAL_TARGET = MONTHLY_AMOUNT * len(SCHEDULE)   # 9 міс. x 1000 = 9000


def current_month() -> str:
    return datetime.now().strftime("%Y-%m")


def due_now() -> float:
    """Скільки кожен мав би внести станом на сьогодні (включно з поточним місяцем)."""
    cur = current_month()
    return float(MONTHLY_AMOUNT * sum(1 for ym in SCHEDULE if ym <= cur))


# ---------------------------------------------------------------- База даних


def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with closing(db()) as conn, conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS students (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                full_name TEXT NOT NULL UNIQUE,
                tg_id INTEGER UNIQUE
            );
            CREATE TABLE IF NOT EXISTS payments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                student_id INTEGER NOT NULL REFERENCES students(id),
                amount REAL NOT NULL,
                month TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            """
        )


def import_students_file() -> int:
    """Додає учасників зі students.txt (якщо файл є). Повертає кількість нових."""
    if not os.path.exists(STUDENTS_FILE):
        return 0
    with open(STUDENTS_FILE, encoding="utf-8-sig") as f:
        names = [re.sub(r"\s+", " ", line).strip() for line in f]
    added = 0
    with closing(db()) as conn, conn:
        for name in names:
            if not name or name.startswith("#") or len(name.split()) < 2:
                continue
            cur = conn.execute("INSERT OR IGNORE INTO students(full_name) VALUES(?)", (name,))
            added += cur.rowcount
    return added


def norm(text: str) -> str:
    text = text.lower()
    for ch in "’ʼ`´":
        text = text.replace(ch, "'")
    return re.sub(r"\s+", " ", text).strip()


def all_students() -> list[sqlite3.Row]:
    with closing(db()) as conn:
        return conn.execute("SELECT * FROM students ORDER BY full_name").fetchall()


def find_students(query: str, allow_partial: bool) -> list[sqlite3.Row]:
    """Шукає учня за прізвищем та ім'ям у будь-якому порядку."""
    q = set(norm(query).split())
    if not q:
        return []
    students = all_students()
    exact = [s for s in students if set(norm(s["full_name"]).split()) == q]
    if exact or not allow_partial:
        return exact
    return [s for s in students if q <= set(norm(s["full_name"]).split())]


def resolve_student(name: str) -> tuple[sqlite3.Row | None, str | None]:
    found = find_students(name, allow_partial=True)
    if not found:
        return None, "не знайдено у списку"
    if len(found) > 1:
        names = ", ".join(s["full_name"] for s in found)
        return None, f"кілька збігів ({names}), уточни"
    return found[0], None


def student_by_tg(tg_id: int) -> sqlite3.Row | None:
    with closing(db()) as conn:
        return conn.execute("SELECT * FROM students WHERE tg_id=?", (tg_id,)).fetchone()


def paid_total(student_id: int) -> float:
    with closing(db()) as conn:
        row = conn.execute(
            "SELECT COALESCE(SUM(amount), 0) AS s FROM payments WHERE student_id=?",
            (student_id,),
        ).fetchone()
    return float(row["s"])


def add_payment(student_id: int, amount: float) -> None:
    with closing(db()) as conn, conn:
        conn.execute(
            "INSERT INTO payments(student_id, amount, month, created_at) VALUES(?,?,?,?)",
            (student_id, amount, current_month(), datetime.now().isoformat(timespec="seconds")),
        )


# ---------------------------------------------------------------- Оформлення


def fmt(x: float) -> str:
    if abs(x - round(x)) < 0.005:
        return f"{round(x):,}".replace(",", " ")
    return f"{x:,.2f}".replace(",", " ")


def month_label(ym: str) -> str:
    year, month = ym.split("-")
    return f"{MONTHS[int(month)]} {year}"


def progress_bar(paid: float, target: float, width: int = 10) -> str:
    ratio = 1.0 if target <= 0 else max(0.0, min(1.0, paid / target))
    filled = int(ratio * width)
    return "🟩" * filled + "⬜" * (width - filled) + f" {int(ratio * 100)}%"


def balance_text(st: sqlite3.Row) -> str:
    paid = paid_total(st["id"])
    due = due_now()
    cur = current_month()

    lines = [
        "🎓 <b>Збір на випускний</b>",
        f"👤 {html.escape(st['full_name'])}",
        "",
        progress_bar(paid, TOTAL_TARGET),
        "",
        f"💵 Внесено: <b>{fmt(paid)} грн</b> із {fmt(TOTAL_TARGET)} грн",
        f"📆 По {fmt(MONTHLY_AMOUNT)} грн щомісяця "
        f"({month_label(SCHEDULE[0])} – {month_label(SCHEDULE[-1])})",
    ]

    if paid >= TOTAL_TARGET:
        lines.append("✅ <b>Усе сплачено, дякуємо!</b>")
    else:
        lines.append(f"⏳ Залишилось до кінця збору: <b>{fmt(TOTAL_TARGET - paid)} грн</b>")
        if paid < due:
            lines.append(f"⚠️ Заборгованість на сьогодні: <b>{fmt(due - paid)} грн</b>")
        elif paid > due:
            lines.append(f"👍 Сплачено наперед: {fmt(paid - due)} грн")
        else:
            lines.append("✅ Усе вчасно")

    lines += ["", "📅 <b>По місяцях:</b>"]
    remaining = max(0.0, paid)
    for ym in SCHEDULE:
        part = min(remaining, float(MONTHLY_AMOUNT))
        remaining -= part
        if part >= MONTHLY_AMOUNT:
            icon = "✅"
        elif ym > cur:
            icon = "⬜"
        elif part > 0:
            icon = "🟡"
        elif ym == cur:
            icon = "⏳"
        else:
            icon = "❌"
        lines.append(f"{icon} {month_label(ym)}: {fmt(part)} / {fmt(MONTHLY_AMOUNT)}")
    return "\n".join(lines)


def user_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=BTN_BALANCE)]], resize_keyboard=True
    )


ADMIN_HELP = (
    "🛠 <b>Команди адміна</b>\n\n"
    "<code>/add</code> — додати учасників, кожен з нового рядка:\n"
    "<code>/add\nІваненко Іван\nПетренко Марія</code>\n\n"
    "<code>/pay Прізвище Ім'я сума</code> — додати внесок до того, що вже є.\n"
    "<code>/pay Іваненко Іван 1000</code>\n\n"
    "<code>/set Прізвище Ім'я сума</code> — встановити, <b>скільки всього</b> людина вже здала.\n"
    "Можна одразу для багатьох, кожен з нового рядка:\n"
    "<code>/set\nІваненко Іван 4000\nПетренко Марія 3000</code>\n\n"
    "<code>/all</code> — зведення по всіх\n"
    "<code>/undo Прізвище Ім'я</code> — скасувати останній запис людини\n"
    "<code>/unlink Прізвище Ім'я</code> — відв'язати Telegram-акаунт від учасника\n"
    "<code>/help</code> — ця підказка"
)


def parse_name_amount(line: str) -> tuple[str | None, float | None, str | None]:
    tokens = line.split()
    if len(tokens) < 3:
        return None, None, "формат: Прізвище Ім'я сума"
    try:
        amount = float(tokens[-1].replace(",", "."))
    except ValueError:
        return None, None, "суму не розпізнано"
    return " ".join(tokens[:-1]), amount, None


def arg_lines(command: CommandObject) -> list[str]:
    return [ln.strip() for ln in (command.args or "").splitlines() if ln.strip()]


# ---------------------------------------------------------------- Адмін

admin = Router()
admin.message.filter(F.from_user.id == ADMIN_ID)


@admin.message(Command("help"))
async def admin_help(m: Message):
    await m.answer(ADMIN_HELP)


@admin.message(Command("add"))
async def admin_add(m: Message, command: CommandObject):
    lines = arg_lines(command)
    if not lines:
        await m.answer("Надішли список: кожен учасник з нового рядка.\n\n" + ADMIN_HELP)
        return
    added, skipped = [], []
    with closing(db()) as conn, conn:
        for line in lines:
            name = re.sub(r"\s+", " ", line).strip()
            if len(name.split()) < 2:
                skipped.append(f"{name} (потрібні прізвище та ім'я)")
                continue
            try:
                conn.execute("INSERT INTO students(full_name) VALUES(?)", (name,))
                added.append(name)
            except sqlite3.IntegrityError:
                skipped.append(f"{name} (вже є)")
    text = f"✅ Додано: {len(added)}"
    if skipped:
        text += "\n⚠️ Пропущено:\n" + "\n".join(f"• {html.escape(s)}" for s in skipped)
    await m.answer(text)


@admin.message(Command("pay"))
async def admin_pay(m: Message, command: CommandObject):
    lines = arg_lines(command)
    if not lines:
        await m.answer("Формат: <code>/pay Прізвище Ім'я сума</code>")
        return

    results = []
    last = None
    for line in lines:
        name, amount, err = parse_name_amount(line)
        if err:
            results.append(f"❌ {html.escape(line)} — {err}")
            continue
        if amount <= 0:
            results.append(f"❌ {html.escape(line)} — сума має бути більшою за нуль")
            continue
        st, err = resolve_student(name)
        if err:
            results.append(f"❌ {html.escape(name)} — {html.escape(err)}")
            continue
        add_payment(st["id"], amount)
        results.append(
            f"✅ {html.escape(st['full_name'])}: +{fmt(amount)} грн, "
            f"разом {fmt(paid_total(st['id']))} грн"
        )
        last = (st, amount)

    await m.answer("\n".join(results))

    # Сповіщення лише при одному внеску (щоб не спамити при масовому введенні)
    if len(lines) == 1 and last and last[0]["tg_id"]:
        st, amount = last
        left = max(0.0, TOTAL_TARGET - paid_total(st["id"]))
        try:
            await m.bot.send_message(
                st["tg_id"],
                f"🎓 Тобі записано внесок <b>{fmt(amount)} грн</b>.\n"
                f"Залишилось до кінця збору: <b>{fmt(left)} грн</b>",
            )
        except Exception:
            logging.info("Не вдалося надіслати сповіщення учаснику %s", st["full_name"])


@admin.message(Command("set"))
async def admin_set(m: Message, command: CommandObject):
    lines = arg_lines(command)
    if not lines:
        await m.answer(
            "Формат: <code>/set Прізвище Ім'я сума</code>\n"
            "Можна кілька рядків одразу — кожна людина з нового рядка."
        )
        return

    results = []
    for line in lines:
        name, amount, err = parse_name_amount(line)
        if err:
            results.append(f"❌ {html.escape(line)} — {err}")
            continue
        if amount < 0:
            results.append(f"❌ {html.escape(line)} — сума не може бути від'ємною")
            continue
        st, err = resolve_student(name)
        if err:
            results.append(f"❌ {html.escape(name)} — {html.escape(err)}")
            continue
        diff = amount - paid_total(st["id"])
        if abs(diff) > 0.001:
            add_payment(st["id"], diff)
        results.append(f"✅ {html.escape(st['full_name'])}: тепер {fmt(amount)} грн")
    await m.answer("\n".join(results))


@admin.message(Command("all"))
async def admin_all(m: Message):
    students = all_students()
    if not students:
        await m.answer("Список порожній. Додай учасників через /add.")
        return

    due = due_now()
    total_paid = 0.0
    debtors = 0
    lines = []
    for i, st in enumerate(students, 1):
        paid = paid_total(st["id"])
        total_paid += paid
        if paid >= TOTAL_TARGET:
            mark = "🏁"
        elif paid >= due:
            mark = "🟢"
        else:
            mark = "🔴"
            debtors += 1
        row = f"{i}. {mark} {html.escape(st['full_name'])}: {fmt(paid)} / {fmt(TOTAL_TARGET)}"
        if paid < due:
            row += f" (борг {fmt(due - paid)})"
        if not st["tg_id"]:
            row += " 🔕"
        lines.append(row)

    n = len(students)
    expected_now = due * n
    lines += [
        "",
        f"💰 Зібрано: <b>{fmt(total_paid)}</b> грн",
        f"📍 Мало б бути на сьогодні: {fmt(expected_now)} грн",
        f"🎯 Усього за збір: {fmt(TOTAL_TARGET * n)} грн",
        progress_bar(total_paid, TOTAL_TARGET * n),
        f"🔴 З боргом: {debtors} з {n}",
        "",
        "🟢 вчасно · 🔴 є борг · 🏁 усе сплачено · 🔕 ще не підключився до бота",
    ]
    await m.answer("🎓 <b>Зведення</b>\n\n" + "\n".join(lines))


@admin.message(Command("undo"))
async def admin_undo(m: Message, command: CommandObject):
    found = find_students(command.args or "", allow_partial=True)
    if len(found) != 1:
        await m.answer("Вкажи одного учасника: <code>/undo Прізвище Ім'я</code>")
        return
    st = found[0]
    with closing(db()) as conn, conn:
        row = conn.execute(
            "SELECT id, amount FROM payments WHERE student_id=? ORDER BY id DESC LIMIT 1",
            (st["id"],),
        ).fetchone()
        if not row:
            await m.answer("У цього учасника немає записів.")
            return
        conn.execute("DELETE FROM payments WHERE id=?", (row["id"],))
    await m.answer(
        f"↩️ Скасовано запис {fmt(row['amount'])} грн для {html.escape(st['full_name'])}. "
        f"Тепер внесено: {fmt(paid_total(st['id']))} грн"
    )


@admin.message(Command("unlink"))
async def admin_unlink(m: Message, command: CommandObject):
    found = find_students(command.args or "", allow_partial=True)
    if len(found) != 1:
        await m.answer("Вкажи одного учасника: <code>/unlink Прізвище Ім'я</code>")
        return
    with closing(db()) as conn, conn:
        conn.execute("UPDATE students SET tg_id=NULL WHERE id=?", (found[0]["id"],))
    await m.answer(f"🔓 {html.escape(found[0]['full_name'])} відв'язано від акаунта.")


# ---------------------------------------------------------------- Учасники

user = Router()

ASK_NAME = "✍️ Напиши своє <b>прізвище та ім'я</b>, наприклад: <i>Іваненко Іван</i>"


@user.message(CommandStart())
async def cmd_start(m: Message):
    st = student_by_tg(m.from_user.id)
    if st:
        await m.answer(balance_text(st), reply_markup=user_keyboard())
        return
    text = "👋 Привіт! Це бот обліку внесків на випускний.\n\n" + ASK_NAME
    if m.from_user.id == ADMIN_ID:
        text += "\n\n" + ADMIN_HELP
    await m.answer(text)


@user.message(F.text & ~F.text.startswith("/"))
async def on_text(m: Message):
    st = student_by_tg(m.from_user.id)

    if st:
        if m.text == BTN_BALANCE:
            await m.answer(balance_text(st), reply_markup=user_keyboard())
        else:
            await m.answer("Натисни кнопку «Мій баланс» 👇", reply_markup=user_keyboard())
        return

    query = m.text.strip()
    if len(query.split()) < 2:
        await m.answer("Потрібні і прізвище, і ім'я.\n\n" + ASK_NAME)
        return

    found = find_students(query, allow_partial=False)
    if not found:
        await m.answer(
            "😕 Не знайшов таку людину у списку. Перевір написання "
            "або напиши тому, хто веде збір.\n\n" + ASK_NAME
        )
        return

    target = found[0]
    if target["tg_id"] and target["tg_id"] != m.from_user.id:
        await m.answer(
            "🔒 Цей запис уже підключено до іншого акаунта. "
            "Якщо це помилка — напиши тому, хто веде збір."
        )
        return

    with closing(db()) as conn, conn:
        conn.execute("UPDATE students SET tg_id=? WHERE id=?", (m.from_user.id, target["id"]))
    await m.answer(balance_text(target), reply_markup=user_keyboard())


# ---------------------------------------------------------------- Запуск


async def main() -> None:
    if not BOT_TOKEN or not ADMIN_ID:
        raise SystemExit("Задай змінні середовища BOT_TOKEN та ADMIN_ID.")
    logging.basicConfig(level=logging.INFO)
    init_db()
    added = import_students_file()
    if added:
        logging.info("Додано учасників зі students.txt: %s", added)
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_router(admin)  # спершу адмін, щоб його команди мали пріоритет
    dp.include_router(user)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
```[cite: 13]
