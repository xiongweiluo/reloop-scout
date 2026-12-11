"""Normalize printed furniture article numbers."""


def normalize_article(raw: str) -> str:
    text = raw.strip().replace(" ", "")
    digits = text.replace(".", "")
    if digits.isdigit() and len(digits) == 8:
        return f"{digits[:3]}.{digits[3:6]}.{digits[6:]}"
    return text
