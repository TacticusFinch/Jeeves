import re
import pandas as pd
import pdfplumber
from datetime import datetime
from typing import List, Dict

SELF_TRANSFER_KEYWORDS = [
    "перевод между счетами",
    "перевод собственных средств",
    "пополнение с карты",
    "внутренний перевод",
    "сбп самому себе",
    "перевод по сбп",  # добавьте сюда ваши Имя Отчество в нижнем регистре, если банки пишут их при переводе себе
]

TBANK_REQUIRED_COLUMNS = {"Дата операции", "Сумма операции"}


def classify_tx_type(amount: float, description: str) -> str:
    desc_lower = description.lower()
    if any(kw in desc_lower for kw in SELF_TRANSFER_KEYWORDS):
        return "transfer"
    return "income" if amount > 0 else "expense"


def anonymize_text(text: str) -> str:
    text = re.sub(r'\b\d{4}[\s\*]+\d{4}\b', '[CARD]', text)
    text = re.sub(r'(\+7|8)[\s\-]?\(?\d{3}\)?[\s\-]?\d{3}[\s\-]?\d{2}[\s\-]?\d{2}', '[PHONE]', text)
    return text.strip()


def _parse_amount(value) -> float:
    """Приводит сумму из выписки к float: убирает пробелы, неразрывные пробелы, меняет запятую на точку."""
    cleaned = (
        str(value)
        .replace("\xa0", "")
        .replace("\u202f", "")
        .replace(" ", "")
        .replace(",", ".")
        .replace("₽", "")
        .strip()
    )
    return float(cleaned)


def parse_tbank_csv(file_path: str) -> List[Dict]:
    try:
        df = pd.read_csv(file_path, sep=";", encoding="cp1251")
    except UnicodeDecodeError:
        df = pd.read_csv(file_path, sep=";", encoding="utf-8")

    # Проверка схемы: без неё при смене формата выписки получим KeyError без объяснений.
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
            amount = _parse_amount(row["Сумма операции"])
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
            "raw_description": desc
        })

    if skipped:
        print(f"Т-Банк CSV: пропущено строк с некорректной датой или суммой: {skipped}")
    return transactions


def parse_sber_pdf(file_path: str) -> List[Dict]:
    transactions = []
    unmatched = 0
    # Поддерживает как выписку по 1 карте, так и сводную выписку по нескольким счетам (с номером карты ****1234)
    tx_pattern = re.compile(
        r"^(\d{2}\.\d{2}\.\d{4})\s+\d{2}:\d{2}\s+(?:\d+\s+|(?:\*{4}\d{4}\s+)?)?(.+?)\s+([+-]?[\d\s]+,\d{2})(?:\s+[\d\s]+,\d{2})?$"
    )
    date_prefix = re.compile(r"^\d{2}\.\d{2}\.\d{4}")

    with pdfplumber.open(file_path) as pdf:
        for page in pdf.pages:
            text = page.extract_text()
            if not text:
                continue
            for line in text.split("\n"):
                stripped = line.strip()
                match = tx_pattern.match(stripped)
                if match:
                    date_str, desc, amount_str = match.groups()
                    try:
                        iso_date = datetime.strptime(date_str, "%d.%m.%Y").strftime("%Y-%m-%d")
                        clean_amount = amount_str.replace("\xa0", "").replace(" ", "").replace(",", ".")
                        is_income = clean_amount.startswith("+")
                        val = abs(float(clean_amount))
                    except ValueError:
                        unmatched += 1
                        continue

                    signed_val = val if is_income else -val
                    clean_desc = anonymize_text(desc)

                    transactions.append({
                        "bank": "Сбер",
                        "tx_date": iso_date,
                        "amount": val,
                        "tx_type": classify_tx_type(signed_val, clean_desc),
                        "category": "Не определено",
                        "merchant": clean_desc,
                        "raw_description": clean_desc
                    })
                elif date_prefix.match(stripped):
                    # Строка похожа на операцию, но не разобралась — считаем, чтобы не терять молча.
                    unmatched += 1

    if unmatched:
        print(f"Сбер PDF: не распознано строк с датой: {unmatched}")
    return transactions
