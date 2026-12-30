import os

# .env должен загрузиться ДО импорта advisor: там переменные читаются на этапе импорта.
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

import asyncio
import tempfile
from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import Command
from aiogram.types import ReplyKeyboardMarkup, KeyboardButton
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from database import init_db, save_transactions, set_goal, get_active_goal
from parsers import parse_tbank_csv, parse_any_pdf, pdf_diagnostics
from advisor import (
    categorize_new_merchants, ask_jeeves, build_advanced_snapshot,
    build_range_snapshot, build_all_time_snapshot, format_summary,
    LLMUnavailable, LLM_API_KEY, LLM_BASE_URL, LLM_MODEL,
)

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ALLOWED_USER_ID = int(os.getenv("ALLOWED_USER_ID") or 0)
TIMEZONE = os.getenv("TZ", "Asia/Irkutsk")

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

main_kb = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="📊 Аудит за 30 дней"), KeyboardButton(text="💡 Решения Дживса")],
        [KeyboardButton(text="📅 Сводка за 7 дней"), KeyboardButton(text="🎯 Моя цель")],
        [KeyboardButton(text="📆 Всё время")],
    ],
    resize_keyboard=True
)

LLM_ERROR_TEXT = (
    "Прошу прощения, сэр. Аналитический центр недоступен: не удалось получить ответ от модели.\n"
    "Подробности записаны в лог приложения. Проверьте LLM_API_KEY, LLM_BASE_URL и LLM_MODEL."
)


def is_owner(message: types.Message) -> bool:
    if ALLOWED_USER_ID == 0:
        print("ВНИМАНИЕ: ALLOWED_USER_ID не задан — бот отвечает любому пользователю.")
        return True
    return message.from_user.id == ALLOWED_USER_ID


@dp.message(Command("start"))
async def cmd_start(message: types.Message):
    if not is_owner(message):
        return
    await message.answer(
        "Добрый день, сэр. Я Дживс — ваш личный финансовый поверенный.\n\n"
        "Как со мной работать:\n"
        "• Отправьте выписку из Т-Банка или Сбера — CSV или PDF. Я разберу операции, "
        "отсею переводы между вашими счетами и исключу дубликаты, а затем сразу пришлю сводку.\n"
        "• Задайте финансовую цель командой:\n/goal 150000 Накопить на отпуск\n"
        "• Кнопки меню дают разбор за 7 дней, 30 дней и за всё время.",
        reply_markup=main_kb
    )


@dp.message(Command("goal"))
async def cmd_goal(message: types.Message):
    if not is_owner(message):
        return
    parts = message.text.split(maxsplit=2)
    if len(parts) < 3 or not parts[1].isdigit():
        await message.answer(
            "Сэр, чтобы задать цель, укажите сумму и название через пробел. Например:\n"
            "/goal 200000 Финансовая подушка"
        )
        return
    amount = float(parts[1])
    title = parts[2]
    set_goal(title=title, target_amount=amount)
    await message.answer(
        f"Превосходно, сэр. Цель «{title}» на сумму {amount:,.0f} ₽ записана. "
        "Я буду учитывать её при каждом разборе ваших финансов."
    )


@dp.message(F.text == "🎯 Моя цель")
async def show_goal(message: types.Message):
    if not is_owner(message):
        return
    goal = get_active_goal()
    if not goal:
        await message.answer(
            "У вас пока не задана финансовая цель, сэр. Установите её командой:\n"
            "/goal 100000 Название цели"
        )
        return
    snap = build_advanced_snapshot(days=30)
    monthly_save = snap["net_savings"]
    if monthly_save > 0:
        months = round(goal["target_amount"] / monthly_save, 1)
        forecast = f"\nПри текущем темпе сбережений ({monthly_save:,.0f} ₽/мес) цель будет достигнута примерно за {months} мес."
    else:
        forecast = "\nВ текущем периоде расходы превышают доходы — нам потребуется скорректировать бюджет, сэр."

    await message.answer(
        f"🎯 Текущая цель: {goal['title']}\n"
        f"• Целевая сумма: {goal['target_amount']:,.0f} ₽{forecast}"
    )


@dp.message(F.document)
async def handle_document(message: types.Message):
    if not is_owner(message):
        return

    file_name = (message.document.file_name or "").lower()
    if not (file_name.endswith(".csv") or file_name.endswith(".pdf")):
        await message.answer("Прошу прощения, сэр, но я принимаю только файлы CSV и PDF.")
        return

    wait_msg = await message.answer("⏳ Изучаю выписку, сэр...")
    file_info = await bot.get_file(message.document.file_id)

    with tempfile.NamedTemporaryFile(delete=False, suffix=os.path.splitext(file_name)[1]) as tmp:
        await bot.download_file(file_info.file_path, tmp.name)
        tmp_path = tmp.name

    try:
        if file_name.endswith(".csv"):
            txs = parse_tbank_csv(tmp_path)
            bank_name = "Т-Банк (CSV)"
        else:
            txs = parse_any_pdf(tmp_path)
            bank_name = f"{txs[0]['bank']} (PDF)" if txs else "PDF"

        if not txs:
            diag = pdf_diagnostics(tmp_path) if file_name.endswith(".pdf") else ""
            text = (
                "Не удалось обнаружить операции в этом документе, сэр.\n"
                "Вот первые строки файла — перешлите их мне, и я подгоню разбор под вашу вёрстку:"
            )
            if diag:
                text += f"\n\n{diag}"
            await wait_msg.edit_text(text[:4000])
            return

        stats = save_transactions(txs)
        await categorize_new_merchants()

        # Сводка строится по периоду из самой выписки, а не по «последним 30 дням».
        dates = sorted(t["tx_date"] for t in txs)
        snap = build_range_snapshot(dates[0], dates[-1])

        header = (
            f"✅ Выписка {bank_name} подшита в дело, сэр.\n"
            f"• Новых записей: {stats['inserted']}\n"
            f"• Пропущено дубликатов: {stats['duplicates']}\n"
            f"• Исключено внутренних переводов: {stats['transfers']}\n\n"
        )
        if stats["inserted"] == 0 and stats["duplicates"] > 0:
            header += (
                "Все операции из этого файла уже были в деле — "
                "ниже сводка по ним, чтобы данные не остались без внимания.\n\n"
            )

        await wait_msg.edit_text(header + format_summary(snap, "📄 Сводка по выписке:"))
    except Exception as e:
        print(f"Ошибка разбора файла: {type(e).__name__}: {e}")
        await wait_msg.edit_text(f"Произошла досадная заминка при разборе файла: {e}")
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)


@dp.message(F.text == "📊 Аудит за 30 дней")
async def report_30(message: types.Message):
    if not is_owner(message):
        return
    snap = build_advanced_snapshot(days=30)
    if snap["total_expense"] == 0 and snap["total_income"] == 0:
        await message.answer(
            "За последние 30 дней записей нет, сэр.\n"
            "Возможно, выписка относится к более раннему периоду — "
            "нажмите «📆 Всё время», чтобы увидеть все данные."
        )
        return

    lines = []
    for c in snap["categories"]:
        trend = ""
        if c["change_percent"] is not None:
            sign = "+" if c["change_percent"] > 0 else ""
            trend = f" ({sign}{c['change_percent']}%)"
        lines.append(f"• {c['category']}: {c['sum']:,.0f} ₽{trend}")

    cats_text = "\n".join(lines)
    text = (
        f"📊 Бухгалтерский отчет за 30 дней:\n"
        f"• Поступления: {snap['total_income']:,.0f} ₽\n"
        f"• Траты: {snap['total_expense']:,.0f} ₽\n"
        f"• Чистый остаток: {snap['net_savings']:,.0f} ₽ (норма сбережений: {snap['savings_rate_percent']}%)\n\n"
        f"Структура расходов (в скобках — динамика к прошлым 30 дням):\n{cats_text}"
    )
    await message.answer(text)


@dp.message(F.text == "📆 Всё время")
async def report_all_time(message: types.Message):
    if not is_owner(message):
        return
    snap = build_all_time_snapshot()
    if not snap:
        await message.answer("В деле пока нет ни одной операции, сэр. Загрузите выписку.")
        return
    await message.answer(format_summary(snap, "📆 Сводка за всё время:"))


@dp.message(F.text == "📅 Сводка за 7 дней")
async def report_7(message: types.Message):
    if not is_owner(message):
        return
    wait_msg = await message.answer("⏳ Подвожу итоги недели, сэр...")
    try:
        advice = await ask_jeeves(
            "Сделай сжатый разбор трат за последние 7 дней и укажи, на чем можно сэкономить на следующей неделе.",
            days=7
        )
        await wait_msg.edit_text(advice)
    except LLMUnavailable:
        await wait_msg.edit_text(LLM_ERROR_TEXT)


@dp.message(F.text == "💡 Решения Дживса")
async def get_advice(message: types.Message):
    if not is_owner(message):
        return
    wait_msg = await message.answer("🧐 Изучаю ваши привычки и ищу точки экономии, сэр...")
    try:
        advice = await ask_jeeves(days=30)
        await wait_msg.edit_text(advice)
    except LLMUnavailable:
        await wait_msg.edit_text(LLM_ERROR_TEXT)


@dp.message(F.text)
async def handle_question(message: types.Message):
    if not is_owner(message):
        return
    wait_msg = await message.answer("🤔 Сверяюсь с расчетами, сэр...")
    try:
        advice = await ask_jeeves(user_question=message.text, days=30)
        await wait_msg.edit_text(advice)
    except LLMUnavailable:
        await wait_msg.edit_text(LLM_ERROR_TEXT)


async def weekly_digest():
    if ALLOWED_USER_ID == 0:
        return
    try:
        advice = await ask_jeeves(
            "Воскресный вечерний отчет. Подведи итоги недели, напомни о цели и дай один мудрый совет на новую неделю.",
            days=7
        )
        await bot.send_message(ALLOWED_USER_ID, f"🎩 Воскресный доклад Дживса:\n\n{advice}")
    except LLMUnavailable as e:
        print(f"Воскресный доклад не отправлен: {e}")


async def main():
    init_db()
    if not BOT_TOKEN:
        print("ОШИБКА: BOT_TOKEN не задан — бот не запустится.")
        return
    if not LLM_API_KEY:
        print("ВНИМАНИЕ: LLM_API_KEY не задан — Дживс будет отвечать сообщением об ошибке.")
    else:
        print(f"LLM: base_url={LLM_BASE_URL}, model={LLM_MODEL}")

    scheduler = AsyncIOScheduler(timezone=TIMEZONE)
    scheduler.add_job(weekly_digest, "cron", day_of_week="sun", hour=20, minute=0)
    scheduler.start()
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
