import os
import json
import sqlite3
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from openai import AsyncOpenAI
from database import DB_PATH, get_uncategorized_merchants, update_merchant_category, get_active_goal

# --- Конфигурация LLM (Amvera LLM Inference, OpenAI-совместимый API) ---
# Документация: https://docs.amvera.ru/LLM/doc-inference-ru.html
# Токен берётся в ЛК Amvera: раздел LLM -> карточка любой модели -> токен доступа.
LLM_API_KEY = os.getenv("LLM_API_KEY", "").strip()
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://inference.waw0.amvera.ru/v1").strip().rstrip("/")
LLM_MODEL = os.getenv("LLM_MODEL", "deepseek-V3").strip()
TIMEZONE = os.getenv("TZ", "Asia/Irkutsk")

client = AsyncOpenAI(
    api_key=LLM_API_KEY or "missing-key",  # пустая строка ломает клиент на этапе создания
    base_url=LLM_BASE_URL,
    timeout=60.0,
    max_retries=1,
)

CATEGORIES_LIST = [
    "Супермаркеты и продукты", "Кафе и доставка еды", "Транспорт и такси",
    "Связь и подписки", "Здоровье и аптеки", "Одежда и маркетплейсы",
    "Развлечения и хобби", "Переводы людям", "ЖКХ и дом", "Прочее"
]

# Модели, которые не принимают temperature (reasoning-модели)
_NO_TEMPERATURE = ("R1", "gpt-5", "o1", "o3")


def _supports_temperature(model: str) -> bool:
    return not any(tag in model for tag in _NO_TEMPERATURE)


def _extract_json(raw: str) -> dict:
    """Достаёт JSON-объект из ответа модели, даже если он обёрнут в ```json ... ```."""
    if not raw:
        raise ValueError("Пустой ответ модели")
    text = raw.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1 or end < start:
        raise ValueError(f"В ответе модели нет JSON-объекта: {raw[:200]}")
    return json.loads(text[start:end + 1])


def _log_llm_error(prefix: str, exc: Exception) -> None:
    """Печатает в лог не только код, но и тело ответа — там прямая причина."""
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    body = getattr(response, "text", None)
    print(f"{prefix}: {type(exc).__name__}: {exc} | status={status} | body={body}")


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
        # response_format не используется: не все модели Amvera его поддерживают,
        # JSON извлекаем из текста сами.
        kwargs = {"temperature": 0.1} if _supports_temperature(LLM_MODEL) else {}
        resp = await client.chat.completions.create(
            model=LLM_MODEL,
            messages=[{"role": "user", "content": prompt}],
            max_tokens=800,
            **kwargs
        )

        mapping = _extract_json(resp.choices[0].message.content)
        normalized = {c.lower().strip(): c for c in CATEGORIES_LIST}
        known = set(merchants)
        for merchant, cat in mapping.items():
            canon = normalized.get(str(cat).lower().strip())
            if canon and merchant in known:
                update_merchant_category(merchant, canon)
    except Exception as e:
        _log_llm_error("Ошибка категоризации", e)


def build_advanced_snapshot(days: int = 30) -> dict:
    """Глубокий математический срез: текущий период, сравнение с прошлым, подписки и цель."""
    now = datetime.now(ZoneInfo(TIMEZONE))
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


class LLMUnavailable(Exception):
    """LLM недоступен — вызывающий код должен показать пользователю понятное сообщение."""


async def ask_jeeves(user_question: str = None, days: int = 30) -> str:
    snapshot = build_advanced_snapshot(days=days)
    if snapshot["total_expense"] == 0 and snapshot["total_income"] == 0:
        return "Сэр, в гроссбухе пока пусто. Будьте добры, отправьте мне CSV-выписку из Т-Банка или PDF-выписку из Сбера."

    if not LLM_API_KEY:
        raise LLMUnavailable("LLM_API_KEY не задан в переменных окружения")

    system_prompt = (
        "Ты — Дживс, персональный финансовый дворецкий и советник с безупречными манерами, "
        "невозмутимостью и тонкой британской иронией. Обращайся к пользователю «сэр».\n"
        "Твоя задача — анализировать переданные финансовые показатели и давать глубокие, практичные решения:\n"
        "1. Находи категории, где расходы выросли по сравнению с прошлым периодом (change_percent > 0), и мягко указывай на них.\n"
        "2. Обращай внимание на повторяющиеся платежи (recurring_payments_detected) — возможно, часть подписок пора отменить.\n"
        "3. Оценивай норму сбережений (savings_rate_percent) и привязывай советы к активной финансовой цели (active_financial_goal), если она задана.\n"
        "4. Предлагай конкретные шаги: сколько можно сэкономить в рублях и куда разумно направить свободный остаток.\n"
        "Опирайся СТРОГО на переданный JSON. Пиши структурированно, ясно и без лишней воды. "
        "Не используй Markdown-разметку (звёздочки, подчёркивания) — только обычный текст и переносы строк."
    )

    user_content = f"Актуальная финансовая сводка (в рублях):\n{json.dumps(snapshot, ensure_ascii=False, separators=(',', ':'))}"

    if user_question:
        user_content += f"\n\nКонкретный вопрос сэра: {user_question}"
    else:
        user_content += "\n\nПроведи полный аудит бюджета, укажи на скрытые утечки и дай 3–4 точных финансовых решения."

    try:
        kwargs = {"temperature": 0.35} if _supports_temperature(LLM_MODEL) else {}
        resp = await client.chat.completions.create(
            model=LLM_MODEL,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content}
            ],
            max_tokens=1200,
            **kwargs
        )

        content = resp.choices[0].message.content
        if not content:
            raise LLMUnavailable("Модель вернула пустой ответ")
        return content.strip()
    except LLMUnavailable:
        raise
    except Exception as e:
        _log_llm_error("Ошибка LLM", e)
        raise LLMUnavailable(str(e)) from e

def build_range_snapshot(start_date: str, end_date: str) -> dict:
    """Срез по произвольному диапазону дат — используется для сводки по загруженной выписке."""
    with sqlite3.connect(DB_PATH) as conn:
        income = conn.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM transactions "
            "WHERE tx_type='income' AND tx_date BETWEEN ? AND ?",
            (start_date, end_date)
        ).fetchone()[0]

        expense = conn.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM transactions "
            "WHERE tx_type='expense' AND tx_date BETWEEN ? AND ?",
            (start_date, end_date)
        ).fetchone()[0]

        tx_count = conn.execute(
            "SELECT COUNT(*) FROM transactions WHERE tx_date BETWEEN ? AND ?",
            (start_date, end_date)
        ).fetchone()[0]

        by_cat = conn.execute("""
            SELECT category, ROUND(SUM(amount), 2) as total, COUNT(*) as cnt
            FROM transactions
            WHERE tx_type='expense' AND tx_date BETWEEN ? AND ?
            GROUP BY category ORDER BY total DESC LIMIT 8
        """, (start_date, end_date)).fetchall()

        top_merchants = conn.execute("""
            SELECT merchant, ROUND(SUM(amount), 2) as total, COUNT(*) as cnt
            FROM transactions
            WHERE tx_type='expense' AND tx_date BETWEEN ? AND ?
            GROUP BY merchant ORDER BY total DESC LIMIT 5
        """, (start_date, end_date)).fetchall()

    return {
        "start": start_date,
        "end": end_date,
        "total_income": round(income, 2),
        "total_expense": round(expense, 2),
        "net_savings": round(income - expense, 2),
        "tx_count": tx_count,
        "categories": [
            {"category": c, "sum": t, "count": n} for c, t, n in by_cat
        ],
        "top_merchants": [
            {"merchant": m, "sum": t, "count": n} for m, t, n in top_merchants
        ],
    }


def build_all_time_snapshot() -> dict | None:
    """Срез по всей базе — не зависит от текущей даты."""
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute("SELECT MIN(tx_date), MAX(tx_date) FROM transactions").fetchone()
    if not row or not row[0]:
        return None
    return build_range_snapshot(row[0], row[1])


def format_summary(snap: dict, title: str) -> str:
    """Текстовая сводка для Telegram — без Markdown, чтобы не ломаться на спецсимволах."""
    lines = [
        title,
        f"• Период: {snap['start']} — {snap['end']}",
        f"• Операций: {snap['tx_count']}",
        f"• Поступления: {snap['total_income']:,.0f} ₽",
        f"• Траты: {snap['total_expense']:,.0f} ₽",
        f"• Чистый остаток: {snap['net_savings']:,.0f} ₽",
    ]
    if snap["categories"]:
        lines.append("")
        lines.append("Крупнейшие категории расходов:")
        for c in snap["categories"][:5]:
            lines.append(f"• {c['category']}: {c['sum']:,.0f} ₽ ({c['count']} шт.)")
    if snap["top_merchants"]:
        lines.append("")
        lines.append("Самые дорогие получатели:")
        for m in snap["top_merchants"][:3]:
            lines.append(f"• {m['merchant'][:40]}: {m['sum']:,.0f} ₽ ({m['count']} шт.)")
    return "\n".join(lines)

