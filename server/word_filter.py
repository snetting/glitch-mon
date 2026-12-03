"""Choose ordinary, reasonably common English words for creative sentences."""
from functools import lru_cache
import os
from pathlib import Path
import re

from wordfreq import zipf_frequency


MIN_FREQUENCY = float(os.getenv("SENTENCE_MIN_ZIPF", "3.5"))
DICTIONARY = Path(os.getenv("SENTENCE_DICTIONARY", "/usr/share/dict/american-english"))
# The client lowercases all dictionary entries; here we retain the distinction
# between ordinary lowercase words and entries found only as names/acronyms.
LOWERCASE_WORDS = frozenset(
    word for word in DICTIONARY.read_text().splitlines()
    if re.fullmatch(r"[a-z]{4,}", word)
)


@lru_cache(maxsize=16384)
def assess_word(word):
    score = round(zipf_frequency(word, "en"), 2)
    if word not in LOWERCASE_WORDS:
        reason = "Not an ordinary lowercase dictionary word (may be a name or acronym)"
    elif score < MIN_FREQUENCY:
        reason = "Uncommon in everyday English"
    else:
        reason = None
    return {"word": word, "score": score, "reason": reason}


def sentence_vocabulary(anomalies):
    words = sorted({
        word.strip().lower()
        for anomaly in anomalies
        for word in (anomaly["detected_words"] or "").split(",")
        if re.fullmatch(r"[A-Za-z]{4,}", word.strip())
    })
    assessed = [assess_word(word) for word in words]
    return {
        "words": [item["word"] for item in assessed if item["reason"] is None],
        "qualified": [item for item in assessed if item["reason"] is None],
        "excluded": [item for item in assessed if item["reason"] is not None],
        "minimum_score": MIN_FREQUENCY,
    }
