"""Customer exclusion for ServiceNow counts (pure logic, shared by the worker and the server).

A ticket's short description looks like `EDIC0010363_LENOVO_EDI Adjustment_Air & Sea IT_APAC`; the part
between the first and second `_` is the customer. The exclusion list holds one customer per line:

    Alphabet (Google) | Alphabet | @flagship

`name | alias | alias | @category` (aliases and category are optional; a plain name still works).
Besides the written aliases, more are derived from the name: the parts around `(...)` and `/`, the name
without legal suffixes (Corp., Inc., Company...), a leading acronym (`TSMC Taiwan ...`) and initials.

Matching the customer part is recall-first, in three confidence levels, ignoring case and punctuation:

- high:    the customer contains a name/alias (names of up to SHORT_NAME_LEN characters, and acronyms, must
           be a whole word, so `Acer` does not hit `Pacer`);
- review:  all the words of a multi-word name are there in another order or spelled slightly differently
           (`Seico Epson`, `Ericsoon`); still excluded, but listed for a second look;
- suspect: only one distinctive word of a multi-word name is there (`Western` of `Western Digital`);
           NOT excluded, listed for a second look.
"""
import re
from dataclasses import dataclass
from difflib import SequenceMatcher

SHORT_NAME_LEN = 4
MAX_ITEMS = 1000
CATEGORIES = ("flagship", "focus", "strategic")

# Legal forms and fillers: they carry no identity.
STOP_WORDS = frozenset(
    "corp corporation inc incorporated ltd limited llc co company comp plc gmbh ag sa nv bv kk lp pte pty "
    "group holdings holding industry industries ind the and of ab".split()
)
# Words that are too common to identify a customer on their own.
GENERIC_WORDS = STOP_WORDS | frozenset(
    "global digital materials semiconductor semiconductors manufacturing electronics electronic electric "
    "systems system technologies technology tech research precision instruments networks network solutions "
    "services service international intl america americas asia taiwan china japan korea europe usa na".split()
)
# Dropped from the end of a name to get the short form (`ab` stays: `Telefon AB` is a name, `Telefon` is not).
_TRAILING = STOP_WORDS - {"ab", "the", "and", "of"}

_FUZZY_PHRASE = 0.85
_FUZZY_WORD = 0.83

DEFAULT_TERMS = [
    # Focus accounts
    "AWS", "Cisco", "Apple", "Microsoft", "Applied materials", "ASML", "Dell", "Google", "Infineon",
    "Intel", "Nvidia", "Samsung", "HP", "Texas Instruments",
    # Tech accounts
    "Acer", "Canon", "Flex", "Global Foundries", "Hon Hai Precision Industry", "Huawei", "Jabil",
    "Kia Corporation", "Konica Minolta", "Koninklijke Philips", "Logitech", "Murata Manufacturing",
    "Nokia", "Panasonic", "Seico Epson Corporation", "Siltronic",
    "Taiwan Semiconductor Manufacturing Company limited", "Telefon Ab Lm Ericsoon", "Western Digital",
    "Lenovo", "KLA", "Lam Research", "Philips", "Sony", "TD Synnex",
]


def normalize(text: str) -> str:
    """Lowercase, `&` as `and`, punctuation as a space, spaces collapsed."""
    return re.sub(r"[\W_]+", " ", (text or "").casefold().replace("&", " and ")).strip()


# ---------------------------------------------------------------------------------------------------
# List entries


@dataclass(frozen=True)
class Entry:
    name: str
    aliases: tuple[str, ...] = ()
    category: str = ""

    def line(self) -> str:
        return " | ".join([self.name, *self.aliases, *([f"@{self.category}"] if self.category else [])])


_BARE_CATEGORY = re.compile(r"^(.*?)[\s,;]+(" + "|".join(CATEGORIES) + r")$", re.IGNORECASE)


def _squash(text: str) -> str:
    return re.sub(r"\s+", " ", str(text)).strip()


def parse_entry(raw, bare_category: bool = False) -> Entry:
    """`name | alias | @category`. With bare_category a trailing `focus`/`strategic`/`flagship` after the name
    (as pasted from a spreadsheet) is the category."""
    segments = [_squash(s) for s in str(raw).replace("\t", " ").split("|")]
    name, category, aliases = segments[0], "", []
    if bare_category:
        m = _BARE_CATEGORY.match(name)
        if m:
            name, category = _squash(m.group(1)), m.group(2).casefold()
    seen = {normalize(name)}
    for seg in segments[1:]:
        if seg.startswith("@") and seg[1:].casefold() in CATEGORIES:
            category = seg[1:].casefold()
        elif seg and normalize(seg) not in seen:
            seen.add(normalize(seg))
            aliases.append(seg)
    return Entry(name, tuple(aliases), category)


def _tidy(entry: Entry) -> Entry:
    """Squashed name, aliases without blanks or duplicates (of each other and of the name), a known category."""
    name = _squash(entry.name.replace("|", " "))
    seen = {normalize(name)}
    aliases = []
    for alias in entry.aliases:
        alias = _squash(str(alias).replace("|", " "))
        if normalize(alias) and normalize(alias) not in seen:
            seen.add(normalize(alias))
            aliases.append(alias)
    category = str(entry.category or "").casefold()
    return Entry(name, tuple(aliases), category if category in CATEGORIES else "")


def _as_entry(raw, bare_category: bool = False) -> Entry:
    if isinstance(raw, Entry):
        return raw
    if isinstance(raw, dict):
        return Entry(str(raw.get("name") or ""), tuple(raw.get("aliases") or ()), str(raw.get("category") or ""))
    return parse_entry(raw, bare_category)


def parse_entries(items, bare_category: bool = False) -> list[Entry]:
    """Entries (from lines, dicts or Entry objects) without blank or case-insensitive duplicate names, the first wins."""
    seen: set[str] = set()
    out: list[Entry] = []
    for raw in items or []:
        entry = _tidy(_as_entry(raw, bare_category))
        key = normalize(entry.name)
        if key and key not in seen:
            seen.add(key)
            out.append(entry)
    return out


def clean_terms(terms) -> list[str]:
    """Normalized entry lines without blank or duplicate names, original order and spelling kept."""
    return [e.line() for e in parse_entries(terms)]


def add_alias(entries, name: str, alias: str) -> list[Entry]:
    """The entries with `alias` added to the one called `name` (unchanged when there is none)."""
    key = normalize(name)
    return [
        _tidy(Entry(e.name, (*e.aliases, alias), e.category)) if normalize(e.name) == key else e
        for e in parse_entries(entries)
    ]


# ---------------------------------------------------------------------------------------------------
# Name forms: the name, its aliases and what is derived from them


@dataclass(frozen=True)
class _Form:
    text: str  # normalized
    whole: bool  # must be a whole word (short names, acronyms)
    core: tuple[str, ...]  # words without STOP_WORDS
    distinct: tuple[str, ...]  # words without GENERIC_WORDS
    why: str = ""  # how it was derived; empty for the name and the written aliases

    @property
    def key(self) -> str:
        return " ".join(self.core)


def _pieces(raw: str) -> list[str]:
    """The text outside the parentheses and each parenthesized part, split at `/`."""
    chunks = [re.sub(r"\([^)]*\)", " ", raw), *re.findall(r"\(([^)]*)\)", raw)]
    return [p for chunk in chunks for p in chunk.split("/") if p.strip()]


def _forms(entry: Entry) -> list[_Form]:
    found: dict[str, tuple[bool, str]] = {}

    def add(text: str, whole: bool = False, why: str = "") -> None:
        text = text.strip()
        if text and text not in found:
            found[text] = (whole or len(text) <= SHORT_NAME_LEN, why)

    for raw in (entry.name, *entry.aliases):
        add(normalize(raw))
        for piece in _pieces(raw):
            words = normalize(piece).split()
            kept = words[:]
            while kept and kept[-1] in _TRAILING:
                kept.pop()
            add(" ".join(words), why="括号或 / 拆分出的写法")
            add(" ".join(kept), why="去掉 Corp./Inc. 等后缀")
            original = re.findall(r"\w+", piece)
            lead = len(original) >= 3 and 3 <= len(original[0]) <= 6 and original[0].isupper() and original[0].isalpha()
            if lead:
                add(original[0].casefold(), True, "开头的缩写")  # `TSMC Taiwan Semiconductor ...`
            initials = [w for w in kept if w not in STOP_WORDS]
            if len(initials) >= 3 and not lead:
                for cand in (initials, initials + words[len(kept):][:1]):
                    acronym = "".join(w[0] for w in cand)
                    if 3 <= len(acronym) <= 6 and acronym.isalpha():
                        add(acronym, True, "各词首字母缩写")  # Taiwan Semiconductor Manufacturing Company -> tsmc
    forms = []
    for text, (whole, why) in found.items():
        core = tuple(w for w in text.split() if w not in STOP_WORDS)
        forms.append(_Form(text, whole, core, tuple(w for w in core if w not in GENERIC_WORDS), why))
    return forms


def analyze(entries) -> list[dict]:
    """For each entry (same order, blanks included): {auto_aliases: [{text, why}], warnings: [str]}.
    The auto aliases are what is derived beyond the name and the written aliases; the warnings point at
    duplicate names, too common or too short aliases and writings shared with another customer."""
    items = [_tidy(_as_entry(e)) for e in entries or []]
    forms = [_forms(e) for e in items]
    name_keys = [normalize(e.name) for e in items]
    owners: dict[str, set[int]] = {}
    for i, fs in enumerate(forms):
        for f in fs:
            owners.setdefault(f.text, set()).add(i)
    result = []
    for i, e in enumerate(items):
        written = {name_keys[i], *(normalize(a) for a in e.aliases)}
        auto = [{"text": f.text, "why": f.why} for f in forms[i] if f.why and f.text not in written]
        warnings = []
        if not name_keys[i]:
            warnings.append("名字是空的，保存时会被忽略")
        elif name_keys.count(name_keys[i]) > 1:
            warnings.append("名字和另一个客户重复，保存时只保留第一个")
        for alias in e.aliases:
            if not [w for w in normalize(alias).split() if w not in GENERIC_WORDS] or len(normalize(alias)) <= 2:
                warnings.append(f"别名「{alias}」太通用或太短，可能误伤其他客户")
        shared: dict[int, str] = {}
        for f in forms[i]:
            for j in owners[f.text] - {i}:
                if name_keys[j] != name_keys[i]:
                    shared.setdefault(j, f.text)
        for j, text in list(shared.items())[:3]:
            warnings.append(f"「{text}」也是「{items[j].name}」的写法，会同时指向两个客户")
        result.append({"auto_aliases": auto, "warnings": warnings})
    return result


def _similar(a: str, b: str, limit: float) -> bool:
    m = SequenceMatcher(None, a, b, autojunk=False)
    return m.real_quick_ratio() >= limit and m.quick_ratio() >= limit and m.ratio() >= limit


# ---------------------------------------------------------------------------------------------------
# Matching a customer part against the list


@dataclass
class _Compiled:
    entry: Entry
    forms: list[_Form]
    patterns: list[tuple[_Form, re.Pattern]]
    ambiguous: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Hit:
    entry: Entry
    confidence: str  # high | review | suspect
    reason: str


_RANK = {"high": 0, "review": 1, "suspect": 2}


def compile_terms(terms) -> list[_Compiled]:
    compiled = []
    for entry in parse_entries(terms):
        forms = _forms(entry)
        patterns = [
            (f, re.compile(rf"(?<!\w){re.escape(f.text)}(?!\w)" if f.whole else re.escape(f.text)))
            for f in forms
        ]
        compiled.append(_Compiled(entry, forms, patterns))
    owners: dict[str, set[int]] = {}
    for i, c in enumerate(compiled):
        for f in c.forms:
            for w in f.distinct:
                owners.setdefault(w, set()).add(i)
    ambiguous = frozenset(w for w, idx in owners.items() if len(idx) > 1)
    for c in compiled:
        c.ambiguous = ambiguous
    return compiled


def _match_entry(c: _Compiled, text: str, words: list[str], word_set: set[str]) -> Hit | None:
    for form, pattern in c.patterns:
        if pattern.search(text):
            return Hit(c.entry, "high", f"命中「{form.text}」")
    core_words = [w for w in words if w not in STOP_WORDS]
    for form in c.forms:
        if form.whole or not form.core:
            continue
        n = len(form.core)
        if n >= 2 and word_set.issuperset(form.core):
            return Hit(c.entry, "review", f"包含「{form.key}」的所有词，顺序/分隔不同")
        for i in range(len(core_words) - n + 1):
            window = core_words[i:i + n]
            if window == list(form.core):
                continue
            if n >= 2 and _similar(" ".join(window), form.key, _FUZZY_PHRASE):
                return Hit(c.entry, "review", f"拼写相近：{' '.join(window)} ≈ {form.key}")
            if n == 1 and len(form.key) >= 6 and window[0][0] == form.key[0] and _similar(window[0], form.key, _FUZZY_WORD):
                return Hit(c.entry, "review", f"拼写相近：{window[0]} ≈ {form.key}")
    for form in c.forms:
        if form.whole or len(form.core) < 2:
            continue
        for w in form.distinct:
            if len(w) >= 4 and w in word_set and w not in c.ambiguous:
                return Hit(c.entry, "suspect", f"只有一个词相同：{w}（来自「{form.key}」）")
    return None


def match_customer(customer, compiled) -> Hit | None:
    """The best hit of the list for the customer part: high before review before suspect, list order within."""
    if not customer:
        return None
    text = normalize(customer)
    words = text.split()
    word_set = set(words)
    best: Hit | None = None
    for c in compiled:
        hit = _match_entry(c, text, words, word_set)
        if hit and (best is None or _RANK[hit.confidence] < _RANK[best.confidence]):
            best = hit
            if hit.confidence == "high":
                break
    return best


def customer_of(short_description: str):
    """The second `_`-separated part, or None when the description has no second part."""
    parts = (short_description or "").split("_")
    return parts[1].strip() if len(parts) >= 2 else None


def classify(records, terms) -> list[dict]:
    """One item per record:
    {number, short_description, customer, matched, excluded, confidence, reason, category}.
    `customer` is None for a description without a second part (kept). `excluded` is true for high and
    review hits; a suspect hit is kept but names the entry it resembles."""
    compiled = compile_terms(terms)
    cache: dict[str, Hit | None] = {}
    items = []
    for rec in records:
        sd = str(rec.get("short_description") or "")
        customer = customer_of(sd)
        key = normalize(customer or "")
        if key not in cache:
            cache[key] = match_customer(customer, compiled)
        hit = cache[key]
        items.append({
            "number": str(rec.get("number") or ""),
            "short_description": sd,
            "customer": customer,
            "matched": hit.entry.name if hit else None,
            "excluded": bool(hit) and hit.confidence != "suspect",
            "confidence": hit.confidence if hit else None,
            "reason": hit.reason if hit else "",
            "category": hit.entry.category if hit else "",
        })
    return items


# ---------------------------------------------------------------------------------------------------
# Comparing a new list with the current one

_PAIR_MIN = 0.8


def _pair_score(a: Entry, b: Entry) -> tuple[float, str]:
    """How likely two entries are the same customer: (score, why)."""
    fa, fb = _forms(a), _forms(b)
    texts_b = {f.text for f in fb}
    for f in fa:
        if f.text in texts_b:
            return 1.0, f"同名或别名相同：{f.text}"
    for x in fa:
        for y in fb:
            for small, big in ((x, y), (y, x)):
                if small.distinct and f" {small.text} " in f" {big.text} " and (len(small.text) >= 5 or len(small.core) >= 2):
                    return 0.9, f"一方包含另一方：{small.text}"
    for x in fa:
        for y in fb:
            for short, long_ in ((x, y), (y, x)):
                if 2 <= len(short.text) <= SHORT_NAME_LEN and len(long_.text) == len(short.text) + 1 and long_.text.startswith(short.text) and " " not in long_.text:
                    return 0.8, f"缩写相近：{short.text} ≈ {long_.text}"
    for x in fa:
        for y in fb:
            if not x.whole and not y.whole and len(x.key) >= 6 and len(y.key) >= 6 and _similar(x.key, y.key, 0.88):
                return 0.8, f"拼写相近：{x.key} ≈ {y.key}"
    return 0.0, ""


def merge_entries(current: Entry, new: Entry) -> Entry:
    """The new entry's name and category, keeping what the current entry knew as aliases."""
    known = {f.text for f in _forms(new)}
    aliases: list[str] = []
    for alias in (*new.aliases, *current.aliases, current.name):
        key = normalize(alias)
        if key and key != normalize(new.name) and key not in known and all(key != normalize(a) for a in aliases):
            aliases.append(alias)
    return Entry(new.name, tuple(aliases), new.category or current.category)


def entry_dict(entry: Entry) -> dict:
    return {"name": entry.name, "aliases": list(entry.aliases), "category": entry.category}


def diff_lists(current_entries, new_text: str) -> dict:
    """Compare a pasted list (`name`, `name<TAB>category`, `name | alias`...) with the current entries.

    {matched: [{current, new, score, reason, changed, entry, new_entry}],  same customer on both sides:
                                       `entry` is the merged one, `new_entry` the new one as pasted
     added:   [{name, category, entry}],                                   only in the new list
     removed: [{name, category, entry}]}                                   only in the current list
    Each current entry pairs with at most one new entry."""
    current = parse_entries(current_entries)
    lines = [
        ln for ln in new_text.splitlines()
        if ln.strip() and not re.fullmatch(r"\s*customer[\s,;\t]+category\s*", ln, re.IGNORECASE)
    ]
    new = parse_entries(lines, bare_category=True)
    scored = []
    for ni, n in enumerate(new):
        for ci, c in enumerate(current):
            score, why = _pair_score(n, c)
            if score >= _PAIR_MIN:
                scored.append((-score, ni, ci, why))
    scored.sort()
    pairs: dict[int, tuple[int, float, str]] = {}
    used_current: set[int] = set()
    for neg, ni, ci, why in scored:
        if ni not in pairs and ci not in used_current:
            pairs[ni] = (ci, -neg, why)
            used_current.add(ci)
    matched, added = [], []
    for ni, n in enumerate(new):
        if ni in pairs:
            ci, score, why = pairs[ni]
            merged = merge_entries(current[ci], n)
            matched.append({
                "current": current[ci].name, "new": n.name, "score": score, "reason": why,
                "changed": merged != current[ci], "entry": entry_dict(merged), "new_entry": entry_dict(n),
            })
        else:
            added.append({"name": n.name, "category": n.category, "entry": entry_dict(n)})
    removed = [
        {"name": c.name, "category": c.category, "entry": entry_dict(c)}
        for ci, c in enumerate(current) if ci not in used_current
    ]
    return {"matched": matched, "added": added, "removed": removed}
