"""Policy search: BM25 keywords + character-n-gram vectors, merged with RRF.

The vectors are TF-IDF over 3-letter pieces. That needs no model download and
survives typos and word endings ("restocked" ~ "restocking").
"""
import math
import re
from collections import Counter
from dataclasses import dataclass, field

from . import config

STOP = set("a an and any are as at be been by can could did do does for from get give had has have how i if in into is it "
           "its me my no not of on or our please so tell that the their them then there these they this to us was we were "
           "what when where which who why will with would you your about after before than much many long offer just am "
           "above should may might also all policy policies order orders".split())


@dataclass
class Section:
    cite: str            # "POL-01 §2"
    title: str
    text: str
    links: list[str]     # sections that change or limit this one
    overrides: str       # the general rule this section beats, or ""
    words: Counter = field(default_factory=Counter)
    grams: Counter = field(default_factory=Counter)


def stem(word: str) -> str:
    for end in ("ations", "ation", "ments", "ment", "ings", "ing", "ied", "ies", "ed", "es", "s", "y", "e"):
        if word.endswith(end) and len(word) - len(end) >= 3:
            return word[: -len(end)]
    return word


def tokens(text: str) -> list[str]:
    return [stem(w) for w in re.findall(r"[a-z0-9]+", text.lower()) if w not in STOP]


def grams(text: str) -> list[str]:
    out = []
    for w in re.findall(r"[a-z0-9]+", text.lower()):
        if w not in STOP:
            padded = f" {w} "
            out += [padded[i:i + 3] for i in range(len(padded) - 2)]
    return out


def load_sections() -> dict[str, Section]:
    sections = {}
    for path in sorted((config.ROOT / "app" / "policies").glob("*.md")):
        head, *parts = path.read_text(encoding="utf-8").split("\n## ")
        doc_id, doc_title = head.splitlines()[0][2:].split(" ", 1)
        for part in parts:
            heading, body = part.split("\n", 1)
            number, title = heading.split(" ", 1)
            links = re.findall(r"POL-\d\d §\d", " ".join(re.findall(r"^Links: (.*)$", body, re.M)))
            overrides = "".join(re.findall(r"^Overrides: (.*)$", body, re.M))
            text = re.sub(r"^(Links|Overrides): .*$", "", body, flags=re.M).strip()
            s = Section(f"{doc_id} {number}", f"{doc_title}: {title}", text, links, overrides)
            s.words, s.grams = Counter(tokens(s.title + " " + text)), Counter(grams(s.title + " " + text))
            sections[s.cite] = s
    return sections


SECTIONS = load_sections()
# old rule -> the dated addendum section that replaces part of it
REPLACED_BY = {s.overrides: c for c, s in SECTIONS.items() if s.overrides and "Addendum" in s.title}
N = len(SECTIONS)
AVG_LEN = sum(sum(s.words.values()) for s in SECTIONS.values()) / N


def _idf(term: str, attr: str) -> float:
    df = sum(1 for s in SECTIONS.values() if term in getattr(s, attr))
    return math.log(1 + (N - df + 0.5) / (df + 0.5))


WORD_IDF = {t: _idf(t, "words") for s in SECTIONS.values() for t in s.words}
GRAM_IDF = {t: _idf(t, "grams") for s in SECTIONS.values() for t in s.grams}
UNSEEN_IDF = math.log(1 + (N + 0.5) / 0.5)


def bm25(query: list[str], s: Section, k1=1.5, b=0.75) -> float:
    size = sum(s.words.values())
    return sum(WORD_IDF[t] * s.words[t] * (k1 + 1) / (s.words[t] + k1 * (1 - b + b * size / AVG_LEN))
               for t in set(query) if t in s.words)


def cosine(query: Counter, s: Section) -> float:
    q = {t: c * GRAM_IDF[t] for t, c in query.items() if t in GRAM_IDF}
    d = {t: c * GRAM_IDF[t] for t, c in s.grams.items()}
    norm = math.sqrt(sum(v * v for v in q.values())) * math.sqrt(sum(v * v for v in d.values()))
    return sum(v * d.get(t, 0) for t, v in q.items()) / norm if norm else 0.0


def similar(a: str, b: str) -> bool:
    """Same word apart from a typo: most of their 3-letter pieces match."""
    x, y = set(grams(a)), set(grams(b))
    return bool(x and y) and 2 * len(x & y) / (len(x) + len(y)) >= 0.6


def coverage(query: str, found: list[Section], fuzzy: bool) -> float:
    """Share of the question's important words that the found sections contain.

    Plain numbers are left out: "after 20 days" is covered by a rule about 14 days.
    """
    words = {w: stem(w) for w in re.findall(r"[a-z0-9]+", query.lower()) if w not in STOP and not w.isdigit()}
    seen = {t for s in found for t in s.words}
    raw = {w for s in found for w in re.findall(r"[a-z]+", (s.title + " " + s.text).lower())} if fuzzy else set()
    total = hit = 0.0
    for word, term in words.items():
        weight = WORD_IDF.get(term, UNSEEN_IDF)
        total += weight
        if term in seen or any(similar(word, r) for r in raw):
            hit += weight
    return hit / total if total else 0.0


def search(query: str, k: int = 3, mode: str | None = None) -> dict:
    mode = mode or config.RETRIEVAL_MODE
    q_words, q_grams = tokens(query), Counter(grams(query))
    keyword = {c: bm25(q_words, s) for c, s in SECTIONS.items()}
    vector = {c: cosine(q_grams, s) for c, s in SECTIONS.items()} if mode == "hybrid" else {}
    fused: Counter = Counter()
    for scores in (keyword, vector):
        ranked = sorted((c for c in scores if scores[c] > 0), key=lambda c: -scores[c])
        for rank, cite in enumerate(ranked):
            fused[cite] += 1 / (60 + rank + 1)  # reciprocal rank fusion
    top = [c for c, _ in fused.most_common(k)]
    # A section that changes the top hit always comes along, so a conflict can't be missed.
    related = SECTIONS[top[0]].links + [SECTIONS[top[0]].overrides] if top else []
    # Whatever we found, also bring the dated addendum that replaced part of it.
    related += [REPLACED_BY[c] for c in top + related if c in REPLACED_BY]
    linked = [c for c in dict.fromkeys(related) if c and c not in top]
    hits = [{"cite": c, "title": SECTIONS[c].title, "text": SECTIONS[c].text,
             "bm25": round(keyword[c], 2), "vector": round(vector.get(c, 0), 2),
             "rrf": round(fused[c], 4), "linked": c in linked, "overrides": SECTIONS[c].overrides} for c in top + linked]
    cover = round(coverage(query, [SECTIONS[c] for c in top], mode == "hybrid"), 2)
    return {"hits": hits, "coverage": cover, "weak_match": cover < 0.4}
