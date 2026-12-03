import re
from hashlib import sha256
from unicodedata import normalize

import jieba

from app.modules.knowledge.chunking import HAN, IDENTIFIER

WORDS = re.compile(rf"{HAN}+|{IDENTIFIER}|[^\W_]", re.IGNORECASE)
ID_CHAR = r"[a-z0-9_]"
LEFT_ID = re.compile(r"[a-z0-9_][.-]*\Z")
RIGHT_ID = re.compile(r"^[.-]*[a-z0-9_]")


def normal(value):
    return normalize("NFKC", value).casefold().strip()


def token(value):
    data = normal(value).encode()
    if len(data) > 240:
        return "h" + sha256(data).hexdigest()
    # PostgreSQL's parser splits some punctuation before 'simple' sees a word.
    return "t" + data.hex()


def surface_matches(text, surface):
    value = normal(surface)
    if not value:
        return False
    source = normal(text)
    for match in re.finditer(re.escape(value), source):
        if re.match(ID_CHAR, value[0]) and LEFT_ID.search(source, 0, match.start()):
            continue
        if re.match(ID_CHAR, value[-1]) and RIGHT_ID.match(source[match.end() :]):
            continue
        return True
    return False


def lexemes(text, *, extra=()):
    result = []
    for match in WORDS.finditer(normal(text)):
        word = match[0]
        words = jieba.cut(word, cut_all=False) if re.match(HAN, word) else (word,)
        result.extend(token(value) for value in words if value.strip())
    result.extend(token(variant) for variant in extra if surface_matches(text, variant))
    return result


def query_expression(query, expansions):
    terms = list(lexemes(query))
    for value in expansions:
        pieces = lexemes(value)
        if pieces:
            terms.extend((token(value), "(" + " <-> ".join(pieces) + ")"))
    return " | ".join(dict.fromkeys(terms))
