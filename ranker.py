import math
import re
from collections import Counter

from cache import ParsedSlice

TOKEN_RE = re.compile(r"[a-z0-9]+(?:[._/-][a-z0-9]+)*")
STOPWORDS = {
    "a",
    "an",
    "and",
    "are",
    "as",
    "at",
    "be",
    "by",
    "do",
    "does",
    "for",
    "from",
    "get",
    "how",
    "i",
    "in",
    "is",
    "it",
    "my",
    "of",
    "on",
    "or",
    "the",
    "this",
    "to",
    "we",
    "what",
    "when",
    "where",
    "which",
    "with",
}

TABLE_INTENT_RE = re.compile(
    r"\b(?:how\s+many|how\s+much|price|pricing|cost|rate|limit|quota|seats?|plan|tier|schedule|timetable|hours|departures?|table|number|max|min)\b",
    re.IGNORECASE,
)
CHART_INTENT_RE = re.compile(
    r"\b(?:chart|graph|plot|trend|histogram|latency|throughput|benchmark|sla|availability|percent|%)\b",
    re.IGNORECASE,
)

# High-value domain synonym groups for agent queries (schedule <-> departures, seats <-> users, etc.)
SYNONYM_GROUPS: list[set[str]] = [
    {"schedule", "timetable", "departure", "arrival", "hours", "times"},
    {"price", "pricing", "cost", "fee", "plan", "tier", "subscription"},
    {"limit", "quota", "rate", "throttle", "throttling", "maximum", "max", "allowance"},
    {"seat", "user", "member", "license"},
    {"upload", "ingest", "post"},
    {"install", "setup", "add", "configure", "init", "quickstart"},
    {"weekend", "saturday", "sunday", "sat", "sun"},
    {"warranty", "guarantee", "coverage"},
    {"fast", "faster", "speed", "latency", "boil"},
]

_SYNONYM_MAP: dict[str, set[str]] = {}
for _grp in SYNONYM_GROUPS:
    for _term in _grp:
        _SYNONYM_MAP[_term] = _grp - {_term}


def stem_token(tok: str) -> str:
    """Fast deterministic suffix normalizer (zero external dependencies)."""
    if len(tok) <= 3 or tok.isdigit():
        return tok
    if tok.endswith("ies") and len(tok) > 4:
        return tok[:-3] + "y"
    if tok.endswith("ing") and len(tok) > 5:
        base = tok[:-3]
        if len(base) >= 3 and base[-1] == base[-2]:
            base = base[:-1]
        return base
    if tok.endswith("ed") and len(tok) > 4:
        return tok[:-2]
    if tok.endswith("es") and len(tok) > 4 and tok[-3] in "sxzho":
        return tok[:-2]
    if tok.endswith("s") and not tok.endswith("ss") and len(tok) > 3:
        return tok[:-1]
    return tok


def tokenize(text: str, drop_stopwords: bool = True, include_stems: bool = True) -> list[str]:
    """Split text into lowercase alphanumeric tokens, optionally removing stopwords and adding stemmed forms."""
    raw_toks = TOKEN_RE.findall(text.lower())
    if drop_stopwords:
        filtered = [t for t in raw_toks if t not in STOPWORDS]
        if filtered:
            raw_toks = filtered
    if not include_stems:
        return raw_toks
    out: list[str] = []
    for t in raw_toks:
        out.append(t)
        st = stem_token(t)
        if st != t:
            out.append(st)
    return out


def expand_query_tokens(q_tokens: list[str]) -> list[str]:
    """Expand query tokens with domain synonyms (e.g. schedule <-> timetable/departures) to improve recall."""
    expanded = list(q_tokens)
    seen = set(expanded)
    for t in q_tokens:
        base = stem_token(t)
        for cand in (_SYNONYM_MAP.get(t, set()) | _SYNONYM_MAP.get(base, set())):
            if cand not in seen:
                expanded.append(cand)
                seen.add(cand)
            st_c = stem_token(cand)
            if st_c not in seen:
                expanded.append(st_c)
                seen.add(st_c)
    return expanded


def _bm25_scores(corpus_tokens: list[list[str]], query_tokens: list[str]) -> list[float]:
    """
    Lucene-style BM25 (log(1 + (N - df + 0.5)/(df + 0.5))) so IDF is strictly positive
    even on small 2-5 slice pages where standard rank_bm25 produces negative IDFs.
    """
    if not corpus_tokens or not query_tokens:
        return [0.0] * len(corpus_tokens)
    n_docs = len(corpus_tokens)
    avgdl = sum(len(d) for d in corpus_tokens) / max(1, n_docs)
    df: Counter[str] = Counter()
    for doc in corpus_tokens:
        for term in set(doc):
            df[term] += 1
    k1, b = 1.5, 0.75
    scores: list[float] = []
    for doc in corpus_tokens:
        tf = Counter(doc)
        dl = len(doc)
        s = 0.0
        for q in query_tokens:
            if tf[q] == 0:
                continue
            idf = math.log(1.0 + (n_docs - df[q] + 0.5) / (df[q] + 0.5))
            denom = tf[q] + k1 * (1.0 - b + b * dl / max(1.0, avgdl))
            s += idf * (tf[q] * (k1 + 1.0)) / denom
        scores.append(s)
    return scores


def rank_slices(slices: list[ParsedSlice], query: str, limit: int = 200) -> list[ParsedSlice]:
    """
    Score and rank page slices against `query` using Lucene BM25 (exact + stemmed + domain synonyms),
    distinct query-stem coverage, heading/breadcrumb overlap, and table/chart intent boosts.
    """
    if not slices:
        return []
    q_clean = query.strip()
    if not q_clean:
        return slices[:limit]

    raw_q_words = tokenize(q_clean, drop_stopwords=True, include_stems=False)
    if not raw_q_words:
        return slices[:limit]
    q_stems = {stem_token(w) for w in raw_q_words}

    exact_q_tokens = tokenize(q_clean, drop_stopwords=True, include_stems=True)
    expanded_q_tokens = expand_query_tokens(exact_q_tokens)

    corpus = [
        tokenize(f"{s.title} {s.breadcrumb} {s.content}", drop_stopwords=True, include_stems=True)
        for s in slices
    ]
    exact_scores = _bm25_scores(corpus, exact_q_tokens)
    syn_scores = (
        _bm25_scores(corpus, expanded_q_tokens)
        if len(expanded_q_tokens) > len(exact_q_tokens)
        else exact_scores
    )

    wants_table = bool(TABLE_INTENT_RE.search(q_clean))
    wants_chart = bool(CHART_INTENT_RE.search(q_clean))
    q_lower = q_clean.lower()
    expanded_set = set(expanded_q_tokens)

    scored: list[tuple[float, int, ParsedSlice]] = []
    for idx, (sl, doc_toks, s_exact, s_syn) in enumerate(
        zip(slices, corpus, exact_scores, syn_scores)
    ):
        score = max(0.0, 0.78 * s_exact + 0.22 * s_syn)
        doc_tok_set = set(doc_toks)

        # Query-stem coverage reward: slices covering ALL core query concepts beat partial matches
        covered_stems = len(q_stems & doc_tok_set)
        if q_stems and covered_stems > 0:
            coverage_ratio = covered_stems / len(q_stems)
            score += coverage_ratio * 3.0

        title_l = f"{sl.title} {sl.breadcrumb}".lower()
        content_l = sl.content.lower()

        title_stems = {stem_token(w) for w in tokenize(title_l, drop_stopwords=True, include_stems=False)}
        exact_title_overlap = len(q_stems & title_stems)
        syn_title_overlap = len((expanded_set - q_stems) & set(tokenize(title_l, drop_stopwords=True, include_stems=True)))
        if exact_title_overlap:
            score += exact_title_overlap * 1.6
        if syn_title_overlap and score > 0:
            score += min(2, syn_title_overlap) * 0.45

        if len(q_lower) >= 4 and q_lower in title_l:
            score += 4.0
        elif len(q_lower) >= 4 and q_lower in content_l:
            score += 2.5

        if wants_table and sl.kind == "table" and score > 0:
            score = score * 1.3 + 1.0
        if wants_chart and sl.kind == "chart" and score > 0:
            score = score * 1.3 + 1.0
        if (wants_table or wants_chart) and score > 0 and re.search(r"\b\d+\b", sl.content):
            score += 0.35

        scored.append((score, idx, sl))

    if any(sc > 0.0 for sc, _, _ in scored):
        scored.sort(key=lambda item: (-item[0], item[1]))

    return [sl for _, _, sl in scored[:limit]]
