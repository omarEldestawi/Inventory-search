"""
Text rules for reading supplier catalogs only. `normalizer.py` is shared with order matching and
is protected, so catalog-specific handling of direction, digits and discounts lives here.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Any, Iterable, Optional

try:
    from . import normalizer as _norm
except ImportError:
    import normalizer as _norm

_LETTER = r"a-zA-Z\u0600-\u065f\u066e-\u06ef\u06fa-\u06ff\ufb50-\ufdff\ufe70-\ufeff"
_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹٫٪", "01234567890123456789.%")
_ARABIC = r"\u0621-\u065f\u066e-\u06ef\u06fa-\u06ff\ufb50-\ufdff\ufe70-\ufefc"


def has_forward_pharma_word(text: Any) -> bool:
    """True when a whole word (not a fragment of a backwards word) is a known forward term."""
    norm = unicodedata.normalize("NFKC", str(text or "")).replace("ی", "ي").replace("ک", "ك")
    return any(w in _norm.FORWARD_PHARMA_TOKENS for w in re.findall(r"[\u0621-\u064a]+", norm))


def normalize_number_marks(text: str) -> str:
    """Drops thousands separators ("10,500", "١٠٬٥٠٠"), then writes any decimal mark as a point."""
    text = re.sub(r"(?<![\d.,٫٬])[1-9١-٩۱-۹]\d{0,2}(?:[,٬]\d{3})+(?!\d)", lambda m: re.sub("[,٬]", "", m.group()), text)
    return text.replace(",", ".").replace("٫", ".")


def count_pharma_cells(cells: Iterable[Any]) -> int:
    """Counts cells holding a dosage-form or medicine word, read in either direction."""
    count = 0
    for cell in cells:
        words = re.findall(r"[\u0621-\u064a]+", unicodedata.normalize("NFKC", str(cell or "")))
        if any(w in _norm.FORWARD_PHARMA_TOKENS or w in _norm.REVERSED_PHARMA_TOKENS for w in words):
            count += 1
    return count


def unreverse_mixed_name(text: str, column_reversed: bool = False) -> str:
    """
    Flips backwards Arabic words in a mostly Latin name, leaving Latin words and numbers in place.
    Needs evidence: a known backwards word in the name, or a name column that is stored backwards.
    """
    words = re.findall(r"[\u0621-\u064a]+", unicodedata.normalize("NFKC", str(text or "")))
    if any(w in _norm.FORWARD_PHARMA_TOKENS for w in words):
        return text
    if not column_reversed and not any(w in _norm.REVERSED_PHARMA_TOKENS for w in words):
        return text
    return re.sub(rf"[{_ARABIC}]+(?:\s+[{_ARABIC}]+)*", lambda m: m.group()[::-1], text)


def is_name_column_reversed(names: Iterable[Any]) -> bool:
    """
    Decides whether a whole name column was extracted backwards. Rows of one table share one
    extraction order, so clear rows settle the direction of names with no recognisable word.
    """
    rev = fwd = 0
    for name in names:
        text = _norm.decode_custom_catalog_glyphs(str(name or "").strip())
        if len(text) < 2:
            continue
        if _norm.is_arabic_text_reversed(text):
            rev += 1
        elif has_forward_pharma_word(text):
            fwd += 1
    return (rev >= 2 and fwd == 0) or (rev >= 3 and rev > fwd * 4)


def unreverse_catalog_text(text: Any, force_reverse: Optional[bool] = None) -> str:
    """
    `unreverse_arabic_text`, keeping numbers joined to a backwards word by punctuation
    ("25.نيرتينوي") in order. Such a word is flipped as a whole, so its numbers are flipped first.
    """
    if not text or not isinstance(text, str):
        return ""
    if force_reverse is False or not (force_reverse or _norm.is_arabic_text_reversed(text)):
        return _norm.unreverse_arabic_text(text, force_reverse=force_reverse)

    # Same separations unreverse_arabic_text applies before it flips words
    spaced = _norm.decode_custom_catalog_glyphs(_norm.strip_illegal_characters(text)).translate(_DIGITS)
    spaced = re.sub(rf"([)\]}}>(])([{_LETTER}])", r"\1 \2", spaced)
    spaced = re.sub(rf"([{_LETTER}])([)\]}}>(/\-])", r"\1 \2", spaced)
    spaced = re.sub(rf"([/\-])([{_LETTER}])", r"\1 \2", spaced)
    spaced = re.sub(rf"([{_LETTER}])(\d)", r"\1 \2", spaced)
    spaced = re.sub(rf"(\d)([{_LETTER}])", r"\1 \2", spaced)

    latin = len(re.findall(r"[a-zA-Z]", spaced))
    arabic = len(re.findall(r"[\u0600-\u06ff\ufb50-\ufdff\ufe70-\ufeff]", spaced))
    if latin and (latin >= arabic or latin >= 4):
        fixed = unreverse_mixed_name(text, column_reversed=bool(force_reverse))
        if fixed != text:
            return _norm.unreverse_arabic_text(fixed, force_reverse=False)
        return _norm.unreverse_arabic_text(text, force_reverse=force_reverse)

    changed = False
    words = spaced.split()
    for i, word in enumerate(words):
        core = re.sub(r"^[^\w]+|[^\w]+$", "", word)
        letters = re.findall(r"[\u0600-\u06ff\ufb50-\ufeff]", word)
        if (
            re.search(r"\d{2}|\d[.,/]\d", word)
            and len(letters) > len(word) * 0.5
            and core not in _norm.REVERSED_TOKEN_MAP
            and core not in _norm.FORWARD_PHARMA_TOKENS
        ):
            words[i] = re.sub(r"\d[\d.,/]*\d", lambda m: m.group()[::-1], word)
            changed = True
    return _norm.unreverse_arabic_text(" ".join(words) if changed else text, force_reverse=force_reverse)


def parse_catalog_discount(val: Any) -> float:
    """`parse_discount` for a printed value: "1" means 1%, and the Arabic decimal sign is honoured."""
    if val is None or isinstance(val, (int, float)):
        return _norm.parse_discount(val)
    text = str(val).strip().translate(_DIGITS)
    if re.fullmatch(r"1(?:\.0+)?\s*%?", text):
        return 0.01
    return _norm.parse_discount(text)
