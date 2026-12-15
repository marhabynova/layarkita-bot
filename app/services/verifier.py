"""Shopee product name verification with fuzzy and keyword matching."""

import re
from difflib import SequenceMatcher

_NON_ALNUM_RE = re.compile(r"[^a-z0-9\s]+")
_MULTI_SPACE_RE = re.compile(r"\s+")


def normalize_text(text: str) -> str:
    """Lowercase, strip punctuation, and collapse whitespace."""
    cleaned = _NON_ALNUM_RE.sub(" ", text.lower())
    return _MULTI_SPACE_RE.sub(" ", cleaned).strip()


def _token_fuzzy_in(token: str, target_tokens: list[str], threshold: float = 0.82) -> bool:
    for target in target_tokens:
        if (
            (token == target or token in target or target in token)
            and min(len(token), len(target)) >= 3
        ):
            return True
        if SequenceMatcher(None, token, target).ratio() >= threshold:
            return True
    return False


def verify_product_name(
    user_input: str,
    product_name: str,
    keywords: str = "",
) -> bool:
    """Return True if user_input reasonably matches the Shopee product name or keywords."""
    norm_input = normalize_text(user_input)
    if len(norm_input) < 4:
        return False

    input_tokens = [t for t in norm_input.split() if len(t) >= 2]
    if not input_tokens:
        return False

    norm_product = normalize_text(product_name)
    product_tokens = [t for t in norm_product.split() if len(t) >= 3]

    # 1. Check explicit admin-configured keywords if provided
    kw_list = [normalize_text(k) for k in keywords.split(",") if normalize_text(k)]
    if kw_list:
        matched_kw = 0
        for kw in kw_list:
            kw_tokens = kw.split()
            if all(_token_fuzzy_in(kt, input_tokens) for kt in kw_tokens):
                matched_kw += 1
        required_kw = 1 if len(kw_list) == 1 else min(2, len(kw_list))
        if matched_kw >= required_kw:
            return True

    # 2. Direct substring match (at least 6 chars so single short words don't bypass)
    if len(norm_input) >= 6 and (norm_input in norm_product or norm_product in norm_input):
        return True

    # 3. Token overlap against full product name
    if product_tokens:
        matched_tokens = sum(1 for tok in input_tokens if len(tok) >= 3 and _token_fuzzy_in(tok, product_tokens))
        required_tokens = 1 if len(product_tokens) <= 2 else 2
        if matched_tokens >= required_tokens:
            return True

    # 4. Overall fuzzy similarity for typos on full/near-full product names
    return SequenceMatcher(None, norm_input, norm_product).ratio() >= 0.58
