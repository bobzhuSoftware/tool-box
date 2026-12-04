"""Customer exclusion for ServiceNow counts (pure logic, shared by the worker and the server).

A ticket's short description looks like `EDIC0010363_LENOVO_EDI Adjustment_Air & Sea IT_APAC`; the part
between the first and second `_` is the customer. A ticket is excluded when that customer part fuzzily
matches a name in the exclusion list, ignoring case:

- names of up to SHORT_NAME_LEN characters (HP, AWS, Dell...) must appear as a whole word, so `Acer`
  does not hit `Pacer`;
- longer names match anywhere in the customer part (`Lenovo` hits `XXX lenovo XXX`).
"""
import re

SHORT_NAME_LEN = 4
MAX_ITEMS = 1000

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
    return re.sub(r"\s+", " ", text or "").strip().casefold()


def clean_terms(terms) -> list[str]:
    """Trimmed, non-empty names without case-insensitive duplicates, original order and spelling kept."""
    seen: set[str] = set()
    out: list[str] = []
    for raw in terms or []:
        name = re.sub(r"\s+", " ", str(raw)).strip()
        key = normalize(name)
        if key and key not in seen:
            seen.add(key)
            out.append(name)
    return out


def customer_of(short_description: str):
    """The second `_`-separated part, or None when the description has no second part."""
    parts = (short_description or "").split("_")
    return parts[1].strip() if len(parts) >= 2 else None


def compile_terms(terms) -> list[tuple[str, re.Pattern]]:
    """(display name, pattern over the normalized customer part) for every name."""
    compiled = []
    for name in clean_terms(terms):
        key = normalize(name)
        body = re.escape(key)
        pattern = rf"(?<!\w){body}(?!\w)" if len(key) <= SHORT_NAME_LEN else body
        compiled.append((name, re.compile(pattern)))
    return compiled


def match_customer(customer, compiled) -> str | None:
    """The first list name the customer part matches, or None."""
    if not customer:
        return None
    text = normalize(customer)
    for name, pattern in compiled:
        if pattern.search(text):
            return name
    return None


def classify(records, terms) -> list[dict]:
    """One item per record: {number, short_description, customer, matched, excluded}.
    `customer` is None for a description without a second part (kept)."""
    compiled = compile_terms(terms)
    items = []
    for rec in records:
        sd = str(rec.get("short_description") or "")
        customer = customer_of(sd)
        matched = match_customer(customer, compiled)
        items.append({
            "number": str(rec.get("number") or ""),
            "short_description": sd,
            "customer": customer,
            "matched": matched,
            "excluded": matched is not None,
        })
    return items
