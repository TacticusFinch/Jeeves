import re
import pandas as pd
import pdfplumber
from datetime import datetime
from typing import List, Dict, Optional

SELF_TRANSFER_KEYWORDS = [
    "перевод между счетами",
    "перевод собственных средств",
    "пополнение с карты",
    "внутренний перевод",
    "сбп самому себе",
    "перевод по сбп",  # добавьте сюда ваши Имя Отчество в нижнем регистре, если банки пишут их при переводе себе
]

TBANK_REQUIRED_COLUMNS = {"Дата операции", "Сумма операции"}

MINUS_CHARS = "\u2212\u2013\u2014"  # типографские минусы, которые встречаются в выписках
TBANK_MARKERS = ("т-банк", "тбанк", "тинькофф", "tinkoff", "tbank", "т банк")
SBER_MARKERS = ("сбербанк", "сбер", "sberbank")

_TEXT_CACHE: Dict[str, str] = {}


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
    """Приводит сумму из выписки к float: пробелы, неразрывные пробелы, минусы, валюта, запятая."""
    s = str(raw).replace("\xa0", "").replace("\u202f", "").replace(" ", "")
    for ch in MINUS_CHARS:
        s = s.replace(ch, "-")
    s = (
        s.replace("₽", "")
        .replace("RUB", "")
        .replace("RUB.", "")
        .replace("руб.", "")
        .replace("руб", "")
        .replace(",", ".")
        .strip()
    )
    return float(s)


def _pdf_text(file_path: str) -> str:
    """Извлекает весь текст PDF один раз и кэширует — парсеры вызываются по несколько раз."""
    if file_path in _TEXT_CACHE:
        return _TEXT_CACHE[file_path]
    with pdfplumber.open(file_path) as pdf:
        text = "\n".join((page.extract_text() or "") for page in pdf.pages)
    _TEXT_CACHE[file_path] = text
    return text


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


# ---------------------------------------------------------------- Т-Банк: PDF

TBANK_DATE_LINE = re.compile(r"^(?P<date>\d{2}\.\d{2}\.\d{4})\s+(?P<rest>.+)$")
TRAILING_AMOUNT = re.compile(
    r"(?P<amount>[+\-\u2212]?\d[\d\s\u00a0\u202f]*[.,]\d{2})\s*(?:₽|RUB|руб\.?)?\s*$"
)
LEADING_AMOUNT = re.compile(
    r"^(?P<amount>[+\-\u2212]?\d[\d\s\u00a0\u202f]*[.,]\d{2})\s*(?:₽|RUB|руб\.?)?\s+(?P<rest>.+)$"
)
DATE_CELL = re.compile(r"^\d{2}\.\d{2}\.\d{4}$")
AMOUNT_CELL = re.compile(r"^[+\-\u2212]?\d[\d\s\u00a0\u202f]*[.,]\d{2}\s*(?:₽|RUB|руб\.?)?$")


def _tbank_line_parse(text: str) -> List[Dict]:
    """Разбор по строкам: сумма ищется в конце или в начале строки операции."""
    transactions = []
    unmatched = 0

    for line in text.split("\n"):
        stripped = line.strip()
        m = TBANK_DATE_LINE.match(stripped)
        if not m:
            continue

        try:
            iso_date = datetime.strptime(m.group("date"), "%d.%m.%Y").strftime("%Y-%m-%d")
        except ValueError:
            continue

        rest = m.group("rest").strip()
        rest = re.sub(r"^\d{2}:\d{2}(?::\d{2})?\s*", "", rest)  # отрезаем время после даты

        amount_raw, desc = None, None
        tail = TRAILING_AMOUNT.search(rest)
        head = LEADING_AMOUNT.match(rest)
        if tail:
            amount_raw, desc = tail.group("amount"), rest[:tail.start()].strip()
        elif head:
            amount_raw, desc = head.group("amount"), head.group("rest").strip()

        if not amount_raw or not desc:
            unmatched += 1
            continue

        try:
            amount = _to_float(amount_raw)
        except ValueError:
            unmatched += 1
            continue

        clean_desc = anonymize_text(desc)
        transactions.append({
            "bank": "Т-Банк",
            "tx_date": iso_date,
            "amount": abs(amount),
            "tx_type": classify_tx_type(amount, clean_desc),
            "category": "Не определено",
            "merchant": clean_desc,
            "raw_description": clean_desc,
        })

    if unmatched:
        print(f"Т-Банк PDF (строки): не распознано строк с датой: {unmatched}")
    return transactions


def _tbank_table_parse(file_path: str) -> List[Dict]:
    """Резервный разбор: ищем в таблицах ячейку с датой и ячейку с суммой."""
    transactions = []
    with pdfplumber.open(file_path) as pdf:
        for page in pdf.pages:
            for table in page.extract_tables() or []:
                for row in table:
                    cells = [(c or "").strip() for c in row]
                    if not cells:
                        continue

                    date_cell = next((c for c in cells if DATE_CELL.match(c)), None)
                    amount_cell = next((c for c in cells if AMOUNT_CELL.match(c)), None)
                    if not date_cell or not amount_cell:
                        continue

                    try:
                        iso_date = datetime.strptime(date_cell, "%d.%m.%Y").strftime("%Y-%m-%d")
                        amount = _to_float(amount_cell)
                    except ValueError:
                        continue

                    others = [c for c in cells if c and c not in (date_cell, amount_cell)]
                    desc = anonymize_text(max(others, key=len)) if others else ""
                    if not desc:
                        continue

                    transactions.append({
                        "bank": "Т-Банк",
                        "tx_date": iso_date,
                        "amount": abs(amount),
                        "tx_type": classify_tx_type(amount, desc),
                        "category": "Не определено",
                        "merchant": desc,
                        "raw_description": desc,
                    })
    return transactions


def parse_tbank_pdf(file_path: str) -> List[Dict]:
    """PDF-выписка Т-Банка: сначала по строкам, при неудаче — по таблицам."""
    txs = _tbank_line_parse(_pdf_text(file_path))
    if not txs:
        txs = _tbank_table_parse(file_path)
        if txs:
            print(f"Т-Банк PDF: операции восстановлены из таблиц: {len(txs)}")
    return txs


# ---------------------------------------------------------------- Сбер: PDF

def parse_sber_pdf(file_path: str) -> List[Dict]:
    transactions = []
    unmatched = 0
    tx_pattern = re.compile(
        r"^(\d{2}\.\d{2}\.\d{4})\s+\d{2}:\d{2}\s+(?:\d+\s+|(?:\*{4}\d{4}\s+)?)?(.+?)\s+([+-]?[\d\s]+,\d{2})(?:\s+[\d\s]+,\d{2})?$"
    )
    date_prefix = re.compile(r"^\d{2}\.\d{2}\.\d{4}")

    for line in _pdf_text(file_path).split("\n"):
        stripped = line.strip()
        match = tx_pattern.match(stripped)
        if match:
            date_str, desc, amount_str = match.groups()
            try:
                iso_date = datetime.strptime(date_str, "%d.%m.%Y").strftime("%Y-%m-%d")
                val = abs(_to_float(amount_str))
            except ValueError:
                unmatched += 1
                continue

            is_income = amount_str.strip().startswith("+")
            signed_val = val if is_income else -val
            clean_desc = anonymize_text(desc)

            transactions.append({
                "bank": "Сбер",
                "tx_date": iso_date,
                "amount": val,
                "tx_type": classify_tx_type(signed_val, clean_desc),
                "category": "Не определено",
                "merchant": clean_desc,
                "raw_description": clean_desc,
            })
        elif date_prefix.match(stripped):
            unmatched += 1

    if unmatched:
        print(f"Сбер PDF: не распознано строк с датой: {unmatched}")
    return transactions


# ---------------------------------------------------------------- Автоопределение

def parse_any_pdf(file_path: str) -> List[Dict]:
    """Определяет банк по содержимому и пробует оба парсера, оставляя более результативный."""
    text = _pdf_text(file_path).lower()

    if any(m in text for m in TBANK_MARKERS):
        order = (parse_tbank_pdf, parse_sber_pdf)
        print("PDF: определён как Т-Банк")
    elif any(m in text for m in SBER_MARKERS):
        order = (parse_sber_pdf, parse_tbank_pdf)
        print("PDF: определён как Сбер")
    else:
        order = (parse_tbank_pdf, parse_sber_pdf)
        print("PDF: банк не определён, пробую оба парсера")

    best: List[Dict] = []
    for parser in order:
        try:
            txs = parser(file_path)
        except Exception as e:
            print(f"{parser.__name__}: {type(e).__name__}: {e}")
            continue
        if len(txs) > len(best):
            best = txs
        if best:
            break

    if not best:
        print("PDF: ни один парсер не распознал операции. Первые строки документа:")
        for line in _pdf_text(file_path).split("\n")[:40]:
            print(f"  | {line}")
    return best
