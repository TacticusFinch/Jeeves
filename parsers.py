import re
import pandas as pd
import pdfplumber
from datetime import datetime
from typing import List, Dict, Tuple

SELF_TRANSFER_KEYWORDS = [
    "перевод между счетами",
    "перевод собственных средств",
    "пополнение с карты",
    "внутренний перевод",
    "сбп самому себе",
    "перевод по сбп",  # добавьте сюда ваши Имя Отчество в нижнем регистре, если банки пишут их при переводе себе
]

TBANK_REQUIRED_COLUMNS = {"Дата операции", "Сумма операции"}

MINUS_CHARS = "\u2212\u2013\u2014"
TBANK_MARKERS = ("т-банк", "тбанк", "тинькофф", "tinkoff", "tbank", "т банк")
SBER_MARKERS = ("сбербанк", "сбер", "sberbank")

DATE_AT_START = re.compile(r"^(\d{2})[./](\d{2})[./](\d{4})\b")
TIME_AFTER_DATE = re.compile(r"^\s*\d{1,2}:\d{2}(?::\d{2})?\s*")
AMOUNT_TOKEN = re.compile(r"[+\-\u2212]?\d{1,3}(?:[ \u00a0\u202f]\d{3})*[.,]\d{2}")
CURRENCY_TAIL = re.compile(r"\s*(?:₽|rub\.?|руб\.?|rur)\s*$", re.IGNORECASE)
MULTISPACE = re.compile(r"\s{2,}")

INCOME_HINTS = (
    "зачисление", "пополнение", "возврат", "перевод от", "зарплата",
    "поступление", "проценты", "кэшбэк", "cashback", "дивиденды", "аванс",
)

_TEXT_CACHE: Dict[str, str] = {}
_DIAG_PRINTED: set = set()


def classify_tx_type(amount: float, description: str) -> str:
    desc_lower = description.lower()
    if any(kw in desc_lower for kw in SELF_TRANSFER_KEYWORDS):
        return "transfer"
    return "income" if amount > 0 else "expense"


def anonymize_text(text: str) -> str:
    text = re.sub(r'\b\d{4}[\s\*]+\d{4}\b', '[CARD]', text)
    text = re.sub(r'(\+7|8)[\s\-]?\(?\d{3}\)?[\s\-]?\d{3}[\s\-]?\d{2}[\s\-]?\d{2}', '[PHONE]', text)
    return text.strip()


def _to_float(raw: str) -> float:
    """Приводит сумму к float: пробелы, неразрывные пробелы, типографские минусы, валюта, запятая."""
    s = str(raw).replace("\xa0", "").replace("\u202f", "").replace(" ", "")
    for ch in MINUS_CHARS:
        s = s.replace(ch, "-")
    s = (
        s.replace("₽", "")
        .replace("RUB", "").replace("RUB.", "")
        .replace("руб.", "").replace("руб", "")
        .replace(",", ".")
        .strip()
    )
    return float(s)


def _pdf_text(file_path: str) -> str:
    """Извлекает текст PDF один раз и кэширует."""
    if file_path in _TEXT_CACHE:
        return _TEXT_CACHE[file_path]
    with pdfplumber.open(file_path) as pdf:
        text = "\n".join((page.extract_text() or "") for page in pdf.pages)
    _TEXT_CACHE[file_path] = text
    return text


def _detect_bank(text: str) -> str:
    """Определяет банк по шапке документа: в описаниях переводов часто мелькает чужой банк."""
    head = text[:1500].lower()
    t = sum(head.count(m) for m in TBANK_MARKERS)
    s = sum(head.count(m) for m in SBER_MARKERS)
    if t > s:
        return "Т-Банк"
    if s > t:
        return "Сбер"

    full = text.lower()
    t = sum(full.count(m) for m in TBANK_MARKERS)
    s = sum(full.count(m) for m in SBER_MARKERS)
    if t > s:
        return "Т-Банк"
    if s > t:
        return "Сбер"
    return "Банк"


# ---------------------------------------------------------------- Т-Банк: CSV

def parse_tbank_csv(file_path: str) -> List[Dict]:
    try:
        df = pd.read_csv(file_path, sep=";", encoding="cp1251")
    except UnicodeDecodeError:
        df = pd.read_csv(file_path, sep=";", encoding="utf-8")

    missing = TBANK_REQUIRED_COLUMNS - set(df.columns)
    if missing:
        raise ValueError(
            f"В CSV нет обязательных колонок: {sorted(missing)}. "
            f"Найдены колонки: {list(df.columns)}"
        )

    if "Статус" in df.columns:
        df = df[df["Статус"] == "OK"]

    transactions = []
    skipped = 0
    for _, row in df.iterrows():
        raw_date = str(row["Дата операции"]).split(" ")[0]
        try:
            iso_date = datetime.strptime(raw_date, "%d.%m.%Y").strftime("%Y-%m-%d")
        except ValueError:
            skipped += 1
            continue

        try:
            amount = _to_float(row["Сумма операции"])
        except (ValueError, TypeError):
            skipped += 1
            continue

        desc = anonymize_text(str(row.get("Описание", "")))
        category = str(row.get("Категория", "Другое"))

        transactions.append({
            "bank": "Т-Банк",
            "tx_date": iso_date,
            "amount": abs(amount),
            "tx_type": classify_tx_type(amount, desc),
            "category": category if category not in ("nan", "None", "") else "Не определено",
            "merchant": desc,
            "raw_description": desc,
        })

    if skipped:
        print(f"Т-Банк CSV: пропущено строк с некорректной датой или суммой: {skipped}")
    return transactions


# ---------------------------------------------------------------- Универсальный разбор PDF

def _build_tx(bank: str, iso_date: str, rest: str, amounts: List[str]) -> Dict | None:
    """Собирает операцию из строки: первая сумма — сумма операции, остальные (остаток) отбрасываются."""
    amount_raw = amounts[0]

    idx = rest.find(amount_raw)
    desc = rest if idx == -1 else rest[:idx] + " " + rest[idx + len(amount_raw):]
    desc = AMOUNT_TOKEN.sub(" ", desc)
    desc = CURRENCY_TAIL.sub("", desc)
    desc = MULTISPACE.sub(" ", desc).strip(" .,;:-|")
    if not desc:
        return None

    try:
        val = _to_float(amount_raw)
    except ValueError:
        return None
    if val == 0:
        return None

    signed = amount_raw.strip()
    has_sign = signed.startswith(("+", "-")) or (signed and signed[0] in MINUS_CHARS)
    if not has_sign:
        low = desc.lower()
        val = abs(val) if any(h in low for h in INCOME_HINTS) else -abs(val)

    clean_desc = anonymize_text(desc)
    return {
        "bank": bank,
        "tx_date": iso_date,
        "amount": abs(val),
        "tx_type": classify_tx_type(val, clean_desc),
        "category": "Не определено",
        "merchant": clean_desc,
        "raw_description": clean_desc,
    }


def _parse_generic(text: str, bank: str) -> Tuple[List[Dict], List[str]]:
    """Терпимый разбор: дата в начале строки, сумма — первое денежное число, остальное — описание."""
    transactions: List[Dict] = []
    unmatched: List[str] = []
    pending = None  # (iso_date, накопленное описание, исходная строка)

    def flush_pending():
        nonlocal pending
        if pending:
            unmatched.append(pending[2])
            pending = None

    for raw_line in text.split("\n"):
        line = raw_line.strip()
        if not line:
            continue

        m = DATE_AT_START.match(line)
        if m:
            d, mo, y = m.groups()
            try:
                iso_date = datetime(int(y), int(mo), int(d)).strftime("%Y-%m-%d")
            except ValueError:
                continue

            rest = TIME_AFTER_DATE.sub("", line[m.end():]).strip()
            amounts = AMOUNT_TOKEN.findall(rest)

            if not amounts:
                flush_pending()
                pending = (iso_date, rest, line)
                continue

            flush_pending()
            tx = _build_tx(bank, iso_date, rest, amounts)
            if tx:
                transactions.append(tx)
            else:
                unmatched.append(line)
            continue

        # строка без даты: либо продолжение описания, либо сумма на отдельной строке
        if pending:
            iso_date, desc, original = pending
            amounts = AMOUNT_TOKEN.findall(line)
            if amounts:
                tx = _build_tx(bank, iso_date, f"{desc} {line}".strip(), amounts)
                if tx:
                    transactions.append(tx)
                else:
                    unmatched.append(original)
                pending = None
            else:
                pending = (iso_date, f"{desc} {line}".strip(), original)

    flush_pending()
    return transactions, unmatched


def _table_fallback(file_path: str, bank: str) -> List[Dict]:
    """Резервный путь: ищем в таблицах ячейку с датой и ячейку с суммой."""
    transactions = []
    with pdfplumber.open(file_path) as pdf:
        for page in pdf.pages:
            for table in page.extract_tables() or []:
                for row in table:
                    cells = [(c or "").strip() for c in row]
                    if not cells:
                        continue

                    date_cell = next((c for c in cells if DATE_AT_START.match(c)), None)
                    amount_cell = next((c for c in cells if AMOUNT_TOKEN.fullmatch(c)), None)
                    if not date_cell or not amount_cell:
                        continue

                    m = DATE_AT_START.match(date_cell)
                    try:
                        d, mo, y = m.groups()
                        iso_date = datetime(int(y), int(mo), int(d)).strftime("%Y-%m-%d")
                    except (ValueError, AttributeError):
                        continue

                    others = [c for c in cells if c and c not in (date_cell, amount_cell)]
                    desc = anonymize_text(max(others, key=len)) if others else ""
                    if not desc:
                        continue

                    tx = _build_tx(bank, iso_date, f"{desc} {amount_cell}", [amount_cell])
                    if tx:
                        transactions.append(tx)
    return transactions


def _print_diagnostics(file_path: str, text: str, unmatched: List[str]) -> None:
    """Печатает первые строки документа один раз на файл — по ним видно, что не совпало."""
    if file_path in _DIAG_PRINTED:
        return
    _DIAG_PRINTED.add(file_path)

    lines = [l for l in text.split("\n") if l.strip()]
    print("PDF: ни одна строка не разобрана. Первые строки документа:")
    for line in lines[:40]:
        print(f"  | {line}")
    if unmatched:
        print("PDF: примеры строк с датой, которые не подошли:")
        for line in unmatched[:10]:
            print(f"  ? | {line}")


def pdf_diagnostics(file_path: str, max_lines: int = 25) -> str:
    """Возвращает первые строки PDF — чтобы показать их пользователю в Telegram."""
    text = _pdf_text(file_path)
    lines = [l for l in text.split("\n") if l.strip()]
    return "\n".join(lines[:max_lines])[:3500]


def parse_any_pdf(file_path: str) -> List[Dict]:
    text = _pdf_text(file_path)
    bank = _detect_bank(text)
    print(f"PDF: определён как {bank}")

    txs, unmatched = _parse_generic(text, bank)
    if not txs:
        txs = _table_fallback(file_path, bank)
        if txs:
            print(f"PDF: операции восстановлены из таблиц: {len(txs)}")

    if not txs:
        _print_diagnostics(file_path, text, unmatched)
    elif unmatched:
        print(f"{bank} PDF: распознано {len(txs)}, не распознано строк: {len(unmatched)}")
    return txs


def parse_tbank_pdf(file_path: str) -> List[Dict]:
    text = _pdf_text(file_path)
    return _parse_generic(text, "Т-Банк")[0]


def parse_sber_pdf(file_path: str) -> List[Dict]:
    text = _pdf_text(file_path)
    return _parse_generic(text, "Сбер")[0]
