import os
import json
import sqlite3
from datetime import datetime, timedelta
from openai import AsyncOpenAI
from database import DB_PATH, get_uncategorized_merchants, update_merchant_category, get_active_goal

LLM_API_KEY = os.getenv("LLM_API_KEY", "")
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://inference.waw0.amvera.ru/v1")
LLM_MODEL = os.getenv("LLM_MODEL", "deepseek-chat")

client = AsyncOpenAI(
    api_key=LLM_API_KEY,
    base_url=LLM_BASE_URL,
    timeout=60.0
)

CATEGORIES_LIST = [
    "Супермаркеты и продукты", "Кафе и доставка еды", "Транспорт и такси",
    "Связь и подписки", "Здоровье и аптеки", "Одежда и маркетплейсы",
    "Развлечения и хобби", "Переводы людям", "ЖКХ и дом", "Прочее"
]


async def categorize_new_merchants():
    merchants = get_uncategorized_merchants()
    if not merchants or not LLM_API_KEY:
        return

    prompt = (
        f"Распредели названия покупок по категориям из списка: {', '.join(CATEGORIES_LIST)}.\n"
        f"Верни ТОЛЬКО валидный JSON-объект формата {{\"название\": \"категория\"}}.\n"
        f"Список: {json.dumps(merchants[:50], ensure_ascii=False)}"
    )
    try:
        resp = await client.chat.completions.create(
            model=LLM_MODEL,
            messages=[{"role": "user", "content": prompt}],
            temperature=0.1,
            response_format={"type": "json_object"}
        )
        raw = resp.choices[0].message.content.strip()
        mapping = json.loads(raw)
        for m, cat in mapping.items():
            if cat in CATEGORIES_LIST:
                update_merchant_category(m, cat)
    except Exception as e:
        print(f"Ошибка категоризации: {e}")


def build_advanced_snapshot(days: int = 30) -> dict:
    """Глубокий математический срез: текущий период, сравнение с прошлым, подписки и цель."""
    now = datetime.now()
    curr_start = (now - timedelta(days=days)).strftime("%Y-%m-%d")
    prev_start = (now - timedelta(days=days * 2)).strftime("%Y-%m-%d")

    with sqlite3.connect(DB_PATH) as conn:
        income = conn.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM transactions WHERE tx_type='income' AND tx_date >= ?",
            (curr_start,)
        ).fetchone()[0]

        expense = conn.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM transactions WHERE tx_type='expense' AND tx_date >= ?",
            (curr_start,)
        ).fetchone()[0]

        prev_expense = conn.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM transactions WHERE tx_type='expense' AND tx_date >= ? AND tx_date < ?",
            (prev_start, curr_start)
        ).fetchone()[0]

        by_cat = conn.execute("""
            SELECT category, ROUND(SUM(amount), 2) as total, COUNT(*) as cnt
            FROM transactions
            WHERE tx_type='expense' AND tx_date >= ?
            GROUP BY category ORDER BY total DESC
        """, (curr_start,)).fetchall()

        prev_by_cat = dict(conn.execute("""
            SELECT category, ROUND(SUM(amount), 2)
            FROM transactions
            WHERE tx_type='expense' AND tx_date >= ? AND tx_date < ?
            GROUP BY category
        """, (prev_start, curr_start)).fetchall())

        subs_cutoff = (now - timedelta(days=65)).strftime("%Y-%m-%d")
        recurring = conn.execute("""
            SELECT merchant, amount, COUNT(*) as hits
            FROM transactions
            WHERE tx_type='expense' AND tx_date >= ?
            GROUP BY merchant, amount
            HAVING hits >= 2
            ORDER BY amount DESC LIMIT 10
        """, (subs_cutoff,)).fetchall()

        top_expenses = conn.execute("""
            SELECT tx_date, merchant, amount, category
            FROM transactions
            WHERE tx_type='expense' AND tx_date >= ?
            ORDER BY amount DESC LIMIT 5
        """, (curr_start,)).fetchall()

    categories_detail = []
    for cat, total, cnt in by_cat:
        prev_val = prev_by_cat.get(cat, 0)
        diff_pct = round(((total - prev_val) / prev_val) * 100, 1) if prev_val > 0 else None
        categories_detail.append({
            "category": cat,
            "sum": total,
            "count": cnt,
            "prev_period_sum": prev_val,
            "change_percent": diff_pct
        })

    return {
        "period_days": days,
        "total_income": round(income, 2),
        "total_expense": round(expense, 2),
        "net_savings": round(income - expense, 2),
        "savings_rate_percent": round(((income - expense) / income) * 100, 1) if income > 0 else 0,
        "prev_period_expense": round(prev_expense, 2),
        "categories": categories_detail,
        "recurring_payments_detected": [{"merchant": r[0], "amount": r[1], "times": r[2]} for r in recurring],
        "top_5_purchases": [{"date": r[0], "merchant": r[1], "sum": r[2], "category": r[3]} for r in top_expenses],
        "active_financial_goal": get_active_goal()
    }


async def ask_jeeves(user_question: str = None, days: int = 30) -> str:
    snapshot = build_advanced_snapshot(days=days)
    if snapshot["total_expense"] == 0 and snapshot["total_income"] == 0:
        return "Сэр, в гроссбухе пока пусто. Будьте добры, отправьте мне CSV-выписку из Т-Банка или PDF-выписку из Сбера."

    system_prompt = (
        "Ты — Дживс, персональный финансовый дворецкий и советник с безупречными манерами, "
        "невозмутимостью и тонкой британской иронией. Обращайся к пользователю «сэр».\n"
        "Твоя задача — анализировать переданные финансовые показатели и давать глубокие, практичные решения:\n"
        "1. Находи категории, где расходы выросли по сравнению с прошлым периодом (change_percent > 0), и мягко указывай на них.\n"
        "2. Обращай внимание на повторяющиеся платежи (recurring_payments_detected) — возможно, часть подписок пора отменить.\n"
        "3. Оценивай норму сбережений (savings_rate_percent) и привязывай советы к активной финансовой цели (active_financial_goal), если она задана.\n"
        "4. Предлагай конкретные шаги: сколько можно сэкономить в рублях и куда разумно направить свободный остаток.\n"
        "Опирайся СТРОГО на переданный JSON. Пиши структурированно, ясно и без лишней воды."
    )

    user_content = f"Актуальная финансовая сводка (в рублях):\n{json.dumps(snapshot, ensure_ascii=False, indent=2)}"
    if user_question:
        user_content += f"\n\nКонкретный вопрос сэра: {user_question}"
    else:
        user_content += "\n\nПроведи полный аудит бюджета, укажи на скрытые утечки и дай 3–4 точных финансовых решения."

    try:
        resp = await client.chat.completions.create(
            model=LLM_MODEL,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content}
            ],
            temperature=0.35
        )
        return resp.choices[0].message.content
    except Exception as e:
        return f"Прошу прощения, сэр, возникла временная заминка со связью с аналитическим центром ({e}). Попробуйте повторить запрос через минуту."
