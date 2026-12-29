"""Finds the broker, the kind of statement, the ISINs and the date in the text of a PDF.

The statements are German, so the search patterns are too. The names of the kinds
become part of the file name and stay German on purpose.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path


@dataclass(frozen=True)
class Broker:
    """An entry of brokers.json; the patterns are regular expressions."""

    name: str
    # Marks the issuer of the document: legal name, web address, BIC.
    strong: re.Pattern[str] | None
    # The bare brand, which also occurs as a counterparty or a security name.
    weak: re.Pattern[str] | None
    # Only counts if no other broker is found, for a bank that keeps the
    # accounts of other brands and appears on their documents.
    fallback: bool


def load_brokers(path: Path) -> list[Broker]:
    """Raises ValueError if the file is not usable. Without a file nothing is recognised."""
    if not path.exists():
        return []
    try:
        entries = json.loads(path.read_text("utf-8-sig"))
        for name, entry in entries.items():
            check_broker(name, entry)
        return [
            Broker(name, pattern(entry.get("strong")), pattern(entry.get("weak")),
                   bool(entry.get("fallback")))
            for name, entry in entries.items()
        ]
    except (ValueError, AttributeError, TypeError, re.error) as exc:
        raise ValueError(f"{path.name} cannot be used: {exc}") from exc


def check_broker(name: str, entry: dict) -> None:
    if unknown := entry.keys() - {"strong", "weak", "fallback"}:
        raise ValueError(f"{name} has an unknown entry: {', '.join(sorted(unknown))}")
    if not isinstance(entry.get("fallback", False), bool):
        raise ValueError(f"{name}: \"fallback\" must be true or false")
    for key in ("strong", "weak"):
        for text in entry.get(key) or []:
            if re.search(text, ""):
                raise ValueError(f"{name}: the pattern \"{text}\" in \"{key}\" matches everything")


def pattern(texts: list[str] | None) -> re.Pattern[str] | None:
    if isinstance(texts, str):
        raise TypeError("\"strong\" and \"weak\" must be lists")
    return re.compile("|".join(f"(?:{text})" for text in texts), re.IGNORECASE) if texts else None


# The first title at the top of the text wins, in case of a tie the first one here.
# Titles also count further down if there is nothing at the top. Single words only
# count at the top and without a title, because security names, tax notes and legal
# text contain them as well.
TITLES: list[tuple[str, str]] = [
    ("Storno", r"storno(?:abrechnung|rechnung)|stornierung (?:der|ihrer|einer) "),
    ("Kosteninformation", r"ex-?(?:ante|post)[- ]kosten|kosteninformation"),
    ("Steuerbescheinigung", r"(?:jahres)?steuerbescheinigung f(?:ü|ue)r|^\W*jahressteuerbescheinigung"),
    ("Depotwechsel", r"depot(?:ü|ue)bertrag|depotwechsel|depotumzug|wertpapier(?:ü|ue)bertrag"
                     r"|bestands(?:ü|ue)bertrag|wertpapier(?:ein|aus)(?:gang|lieferung)"),
    ("Sparplan", r"abrechnung\W+(?:kauf\W+(?:aus\W+)?)?(?:wertpapier)?sparplan"
                 r"|sparplanausf(?:ü|ue)hrung|sparplanabrechnung|kauf aus (?:wertpapier)?sparplan"),
    ("Verkauf", r"abrechnung\W+(?:\w+\W+)?verkauf\b|(?:order|auftrag)\W+verkauf\b|verkauf am\b"
                r"|\bverkaufsabrechnung|\bwertpapierverkauf\b"),
    ("Kauf", r"abrechnung\W+(?:\w+\W+)?kauf\b|(?:order|auftrag)\W+kauf\b|\bkauf am\b"
             r"|\bkaufabrechnung|\bwertpapierkauf\b"),
    ("Dividende", r"dividenden(?:gutschrift|abrechnung|zahlung)"),
    ("Ausschüttung", r"ertragsgutschrift|ertr(?:ä|ae)gnisgutschrift|ertragsabrechnung"
                     r"|aussch(?:ü|ue)ttungsanzeige"),
    ("Zinsen", r"zinsgutschrift|zinsabrechnung"),
    ("Steuerkorrektur", r"steuerkorrektur"),
    ("Depotauszug", r"depotauszug|depot(?:ü|ue)bersicht|verm(?:ö|oe)gens(?:ü|ue)bersicht"),
]
# "Eine Kosteninformation erhalten Sie separat" is not a title.
ARTICLE = re.compile(r"\bk?ein(?:e[rnms]?)?\W+$", re.IGNORECASE)
WORDS: list[tuple[str, str]] = [
    ("Vorabpauschale", r"vorabpauschale"),
    ("Storno", r"\bstorno\b"),
    ("Dividende", r"\bdividende\b|\bbardividende\b"),
    ("Ausschüttung", r"\b(?:fonds)?aussch(?:ü|ue)ttung\b"),
    ("Zinsen", r"zinszahlung|\bzinsen\b"),
    ("Rückzahlung", r"r(?:ü|ue)ckzahlung|einl(?:ö|oe)sung|tilgung"),
    ("Kapitalmaßnahme", r"kapitalma(?:ß|ss)nahme|aktiensplit|\bsplit\b|fusion|verschmelzung"
                        r"|spin-?off|bezugsrecht|umtausch"),
    ("Steuerkorrektur", r"steuerliche optimierung|steuerausgleich"),
    ("Depotauszug", r"depotbestand"),
    ("Sparplan", r"spar(?:- ?)?plan"),  # also divided at the end of a line
    ("Verkauf", r"\bverkauf\b"),
    ("Kauf", r"\bkauf\b"),
]
# Other kinds that belong to it: a sale also names the purchase, for the tax.
USUAL = {"Sparplan": {"Kauf", "Sparplan"}, "Verkauf": {"Kauf"}}
# "Storno" right before a title, but not "Storno-Hinweise auf Seite 2 ..."
STORNO_TITLE = re.compile(r"storno(?:\W+(?:der|des|einer|ihrer|zur?))?\W+\w*", re.IGNORECASE)
OTHER = "Sonstiges"
KINDS = [
    "Kauf", "Verkauf", "Sparplan", "Depotwechsel", "Dividende", "Ausschüttung", "Zinsen",
    "Vorabpauschale", "Kapitalmaßnahme", "Rückzahlung", "Storno", "Steuerkorrektur",
    "Steuerbescheinigung", "Depotauszug", "Kosteninformation", OTHER,
]
ISIN = re.compile(r"(?<![A-Z0-9])[A-Z]{2}[A-Z0-9]{9}[0-9](?![A-Z0-9])")
# Country codes of ISO 3166, and the others that ISINs use (EU, X...).
COUNTRIES = frozenset("""
AD AE AF AG AI AL AM AN AO AQ AR AS AT AU AW AX AZ BA BB BD BE BF BG BH BI BJ BL BM BN BO BQ BR BS
BT BV BW BY BZ CA CC CD CF CG CH CI CK CL CM CN CO CR CU CV CW CX CY CZ DE DJ DK DM DO DZ EC EE EG
EH ER ES ET EU FI FJ FK FM FO FR GA GB GD GE GF GG GH GI GL GM GN GP GQ GR GS GT GU GW GY HK HM HN
HR HT HU ID IE IL IM IN IO IQ IR IS IT JE JM JO JP KE KG KH KI KM KN KP KR KW KY KZ LA LB LC LI LK
LR LS LT LU LV LY MA MC MD ME MF MG MH MK ML MM MN MO MP MQ MR MS MT MU MV MW MX MY MZ NA NC NE NF
NG NI NL NO NP NR NU NZ OM PA PE PF PG PH PK PL PM PN PR PS PT PW PY QA RE RO RS RU RW SA SB SC SD
SE SG SH SI SJ SK SL SM SN SO SR SS ST SV SX SY SZ TC TD TF TG TH TJ TK TL TM TN TO TR TT TV TW TZ
UA UG UM US UY UZ VA VC VE VG VI VN VU WF WS YE YT ZA ZM ZW
XA XB XC XD XF XK XS XX
""".split())
MONTHS = ["januar", "februar", "märz", "april", "mai", "juni", "juli", "august", "september",
          "oktober", "november", "dezember"]
DATE = (r"(?<!\d)(?:(?P<y>\d{4})-(?P<m>\d\d)-(?P<d>\d\d)"
        r"|(?P<d2>\d{1,2})\. ?(?:(?P<m2>\d{1,2})\. ?|(?P<name>" + "|".join(MONTHS) + r") )"
        r"(?P<y2>\d{4}|\d\d))(?![\d])")
# Only a date behind one of these words counts, never just any date: it could be
# the date of birth. HEADING may stand above the date or some words before it,
# DIRECT only right before it.
TRADE_HEADING = (r"\bschlusstag|\bhandels(?:tag|datum)|\bausf(?:ü|ue)hrungs(?:tag|datum)"
                 r"|\bgesch(?:ä|ae)fts(?:tag|datum)")
TRADE_DIRECT = r"ausf(?:ü|ue)hrung(?: am| vom)?"
PAY_HEADING = (r"\bzahl(?:ungs|barkeits)?(?:tag|datum)|\bvaluta|\bwertstellung"
               r"|\bbuchungs(?:tag|datum)")
PAY_DIRECT = r"\bzahlbar(?: am| ab)?|\b(?:ein|aus)buchung(?: am)?"
DOCUMENT_HEADING = r"\b(?:beleg|rechnungs|erstellungs|abrechnungs)?datum\b"
DOCUMENT_DIRECT = r"\berstellt am|\bvom|\bper|\bzum"
REPORT_DIRECT = r"\bstand(?: vom| am| zum)?|(?:auszug|(?:ü|ue)bersicht|bestand)(?: zum| per| vom)"
# Any heading of a column with dates, to find the date that belongs to it.
DATE_HEADING = re.compile(r"\b[a-zäöüß-]*(?:tag|datum)\b|\bvaluta\b|\bwertstellung\b"
                          r"|\bausf(?:ü|ue)hrung\b|\bf(?:ä|ae)lligkeit\b", re.IGNORECASE)
# "Nächste Ausführung", "Letzter Handelstag": not the day of this transaction
OTHER_DAY = re.compile(r"\b(?:n(?:ä|ae)chste|letzte|erste|vorherige|vorige)\w*\W+(?:\w+\W+)?$",
                       re.IGNORECASE)
PAYMENTS = {"Dividende", "Ausschüttung", "Zinsen", "Vorabpauschale", "Rückzahlung", "Depotwechsel",
            "Steuerkorrektur"}
REPORTS = {"Steuerbescheinigung", "Depotauszug", "Kosteninformation"}
HEAD = 1500
MAX_ISINS = 12
MAX_STEM = 200  # Windows allows 255 characters per name, some paths are long


@dataclass
class Detection:
    bank: str = ""
    kind: str = OTHER
    isins: list[str] = field(default_factory=list)
    date: str = ""
    # Field that is not certain -> what to tell the user.
    doubts: dict[str, str] = field(default_factory=dict)


def valid_isin(code: str) -> bool:
    if code[:2] not in COUNTRIES:
        return False
    digits = "".join(str(int(char, 36)) for char in code)
    total = 0
    for index, char in enumerate(reversed(digits)):
        number = int(char) * (2 if index % 2 else 1)
        total += number // 10 + number % 10
    return total % 10 == 0


def find_isins(text: str) -> list[str]:
    return list(dict.fromkeys(code for code in ISIN.findall(text) if valid_isin(code)))


def find_bank(text: str, brokers: list[Broker]) -> tuple[str, bool]:
    """(name, certain)"""
    scores: dict[str, int] = {}
    issuers = set()
    for broker in brokers:
        score = 5 * len(broker.strong.findall(text)) if broker.strong else 0
        if score:
            issuers.add(broker.name)
        score += len(broker.weak.findall(text)) if broker.weak else 0
        if score:
            scores[broker.name] = score
    fallbacks = {broker.name for broker in brokers if broker.fallback}
    scores = {n: s for n, s in scores.items() if n not in fallbacks} or scores
    if not scores:
        return "", False
    ranked = sorted(scores.items(), key=lambda item: -item[1])
    certain = ranked[0][0] in issuers and (len(ranked) == 1 or ranked[1][1] * 2 <= ranked[0][1])
    return ranked[0][0], certain


def find_kind(text: str) -> tuple[str, bool]:
    """(name, certain)"""
    def places(rules: list[tuple[str, str]], scope: str) -> list[tuple[int, str]]:
        found = []
        for name, rule in rules:
            for hit in re.finditer(rule, scope, re.IGNORECASE):
                if not ARTICLE.search(scope[max(0, hit.start() - 12) : hit.start()]):
                    found.append((hit.start(), name))
                    break
        return found

    head = text[:HEAD]
    titles, words = places(TITLES, head), places(WORDS, head)
    if not titles and words:
        kind = min(words, key=lambda place: place[0])[1]
        # The first word may as well be a part of the name of a security.
        return kind, not {name for _start, name in words} - {kind} - USUAL.get(kind, set())
    if not titles:
        # "Sparplan" is the only single word that is telling enough further down.
        titles = (places(TITLES, text)
                  or places([rule for rule in WORDS if rule[0] == "Sparplan"], text))
        return (titles[0][1], False) if titles else (OTHER, False)
    start, kind = min(titles, key=lambda place: place[0])
    storno = [at for at, name in words if name == "Storno"]
    if storno and STORNO_TITLE.fullmatch(head[storno[0] : start]):
        return "Storno", True
    others = {name for _start, name in titles} - {kind}
    if kind == "Kauf" and "Sparplan" in others:
        kind = "Sparplan"  # a purchase as well, but the more exact name
    return kind, not (others - USUAL.get(kind, set()) or storno)


def read_date(hit: re.Match[str]) -> str:
    """As 2026-01-31, or nothing if there is no such day."""
    if hit["y"]:
        year, month, day = int(hit["y"]), int(hit["m"]), int(hit["d"])
    else:
        year = int(hit["y2"]) + (
            0 if len(hit["y2"]) == 4 else 2000 if int(hit["y2"]) < 60 else 1900)
        month = MONTHS.index(hit["name"].lower()) + 1 if hit["name"] else int(hit["m2"])
        day = int(hit["d2"])
    try:
        return date(year, month, day).isoformat() if 1990 <= year < 2100 else ""
    except ValueError:
        return ""


def parse_date(text: str) -> str:
    hit = re.fullmatch(DATE, text.strip(), re.IGNORECASE)
    return read_date(hit) if hit else ""


def all_dates(text: str) -> list[tuple[int, int, str]]:
    return [(hit.start(), hit.end(), day) for hit in re.finditer(DATE, text, re.IGNORECASE)
            if (day := read_date(hit))]


def dates_behind(text: str, heading: str, direct: str) -> list[tuple[str, bool]]:
    """(day, certain) for every place where one of the words has a date"""
    dates, found = all_dates(text), []
    rule = re.compile("|".join(f"(?P<{name}>{words})" for name, words in
                               (("heading", heading), ("direct", direct)) if words), re.IGNORECASE)
    for label in rule.finditer(text):
        first = next((n for n, (start, _end, _day) in enumerate(dates) if start >= label.end()), None)
        if first is None:
            continue
        gap = text[label.end() : dates[first][0]]
        near = re.fullmatch(r"\W{0,5}", gap) is not None
        if not near and (label.lastgroup == "direct" or len(gap) > 60 or re.search(r"\d", gap)):
            continue
        # Back to the last number: other headings, or whose date it is.
        before = re.search(r"\D{0,60}$", text[: label.start()])[0]
        if (re.search(r"geb(?:\b|oren|urt)", before[-25:] + label[0] + gap, re.IGNORECASE)
                or gap.rstrip().endswith("*")
                or OTHER_DAY.search(before)):
            continue
        if label.lastgroup == "direct":
            found.append((dates[first][2], True))
            continue
        row = [dates[first][2]]  # dates side by side belong to headings side by side
        for (_s, end, _d), (start, _e, day) in zip(dates[first:], dates[first + 1 :]):
            if not re.fullmatch(r"(?: \d\d:\d\d(?::\d\d)?(?: Uhr)?)?[\s/|–-]{1,5}", text[end:start]):
                break
            row.append(day)
        place = len(DATE_HEADING.findall(before))
        count = place + 1 + len(DATE_HEADING.findall(re.sub(r"^\w*", "", gap)))
        if place < len(row):
            found.append((row[place], count == len(row)))
        else:
            found.append((row[0], False))
    return found


def find_date(text: str, kind: str) -> tuple[str, bool]:
    """(day of the transaction, certain)"""
    bought = {"Verkauf": r"|\bverkauf am", "Storno": r"|kauf am"}.get(kind, r"|\bkauf am")
    trade = (TRADE_HEADING, TRADE_DIRECT + bought)
    pay, document = (PAY_HEADING, PAY_DIRECT), (DOCUMENT_HEADING, DOCUMENT_DIRECT)
    if kind in REPORTS:
        rules = [("", REPORT_DIRECT), (DOCUMENT_HEADING, r"\berstellt am"), ("", DOCUMENT_DIRECT)]
    else:
        rules = [pay, trade, document] if kind in PAYMENTS else [trade, pay, document]
    for number, rule in enumerate(rules):
        if days := dates_behind(text, *rule):
            day = days[0][0]
            certain = all(sure for _day, sure in days) and len({day for day, _sure in days}) == 1
            # Much older than the rest: a law, an earlier purchase, a date of birth.
            past = [other for _s, _e, other in all_dates(text) if other <= date.today().isoformat()]
            old = past and (date.fromisoformat(max(past)) - date.fromisoformat(day)).days > 400
            # The last rule has words such as "vom", which also stand before other days.
            return day, certain and not old and number < (2 if kind in REPORTS else 1)
    return "", False


def detect(text: str, brokers: list[Broker]) -> Detection:
    flat = re.sub(r"\s+", " ", text)
    bank, certain = find_bank(flat, brokers)
    kind, kind_certain = find_kind(flat)
    day, day_certain = find_date(flat, kind)
    found = Detection(bank, kind, find_isins(text), day)
    if not bank:
        found.doubts["bank"] = "broker not recognised"
    elif not certain:
        found.doubts["bank"] = "broker uncertain"
    if found.kind == OTHER:
        found.doubts["kind"] = "kind not recognised"
    elif not kind_certain:
        found.doubts["kind"] = "kind uncertain"
    if not found.isins:
        found.doubts["isins"] = "no ISIN found"
    if not day:
        found.doubts["date"] = "no date found"
    elif not day_certain:
        found.doubts["date"] = "date uncertain"
    return found


def date_spellings(day: str) -> str:
    """How the date in a file name may be written in the word list."""
    if not day:
        return ""
    value = date.fromisoformat(day)
    return "\n".join([f"{value:%d.%m.%Y}", f"{value:%d.%m.%y}", f"{value.day}.{value.month}.{value:%Y}",
                      f"{value.day}. {MONTHS[value.month - 1]} {value:%Y}"])


def file_stem(bank: str, kind: str, isins: list[str], day: str = "") -> str:
    start = [part for part in (clean_part(bank), clean_part(kind)) if part]
    count = min(len(isins), MAX_ISINS)
    while True:
        rest = [f"+{len(isins) - count}"] if len(isins) > count else []
        stem = "_".join([*start, *isins[:count], *rest, *([day] if day else [])])
        if len(stem) <= MAX_STEM or not count:
            return stem
        count -= 1


def clean_part(text: str) -> str:
    return re.sub(r'[<>:"/\\|?*_\x00-\x1f\s]+', " ", text).strip(" .")[:60]
