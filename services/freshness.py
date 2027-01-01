"""How fresh a search must be. Decided here, by code, from the words of the question; no model is asked.

A model that words the query does not reliably limit the date, and it may add a year from its training data. So the date
filter of a search comes from these rules, and a past year that nobody typed is taken out of the query again.
"""
import re
from collections import namedtuple
from datetime import date
from email.utils import parsedate_to_datetime

# What a search asks of Tavily: ``time_range`` and ``topic`` come from this module, ``site`` (the official domain of the
# subject, a preference and never a restriction) from the search planner. All empty: a plain search.
SearchOptions = namedtuple("SearchOptions", "time_range topic site", defaults=("", "", ""))

# Days a ``time_range`` covers; used for the Google News fallback, which has no such filter of its own.
RANGE_DAYS = {"week": 7, "month": 31, "year": 366}


def _words(persian, english, whole=""):
    """Persian words may carry a suffix ("خبرها"), except the ``whole`` ones ("ارز" is not "ارزش")."""
    parts = [rf"(?<!\w)(?:{persian})"] if persian else []
    if whole:
        parts.append(rf"(?<!\w)(?:{whole})(?!\w)")
    parts.append(rf"\b(?:{english})\b")
    return re.compile("|".join(parts), re.IGNORECASE)


NEWS = _words("اخبار|خبر", "news|headlines?")
# Live values. Tavily's documentation warns that pages which keep changing (prices, weather) carry old dates and are
# dropped by a date filter, so these get none.
LIVE = _words("هواشناسی|آب[\u200c ]?و[\u200c ]?هوا|بیت[\u200c ]?کوین", "prices?|exchange rates?|weather|forecast",
              whole="قیمت|نرخ|دلار|یورو|سکه|طلا|ارز|بورس|تتر|هوای|دمای")
TODAY = _words("", "today|yesterday|this week", whole="امروز|دیروز|امشب|این هفته")
RECENT = _words("اخیر|این ماه|تازگی", "recent|recently|this month")
# A year, not a month: the newest release of something is often older than a month.
LATEST = _words("آخرین|جدیدترین|تازه[\u200c ]?ترین|نسخه", "latest|newest|current version|releases?|released|version")

_PERSIAN_CHARS = re.compile("[\u0600-\u06ff]")
_YEAR = re.compile(r"(?<!\d)20\d\d(?!\d)")


def _normalize(text):
    return (text or "").replace("ي", "ی").replace("ك", "ک")


def has_persian(text):
    return bool(_PERSIAN_CHARS.search(text or ""))


def is_about_now(question, query=""):
    text = _normalize(f"{question}\n{query}")
    return any(pattern.search(text) for pattern in (NEWS, LIVE, TODAY, RECENT, LATEST))


def options_for(question, query="", site=""):
    """The filters for ``question`` as the user wrote it and the ``query`` it became (a follow-up only shows in the query)."""
    text = _normalize(f"{question}\n{query}")
    if NEWS.search(text):
        # Tavily's news topic is made of mainstream (mostly English) media, so a Persian query keeps the general one.
        return SearchOptions("week", "" if has_persian(query or question) else "news", site)
    if LIVE.search(text):
        return SearchOptions(site=site)
    if TODAY.search(text):
        return SearchOptions("week", "", site)
    if RECENT.search(text):
        return SearchOptions("month", "", site)
    if LATEST.search(text):
        return SearchOptions("year", "", site)
    return SearchOptions(site=site)


def drop_stale_years(query, question, this_year):
    """Take out past years that are in a query about something current although the user never typed them."""
    if not is_about_now(question, query):
        return query
    typed = {int(number) for number in re.findall(r"\d{4}", question or "")}  # int() reads Persian digits too
    cleaned = _YEAR.sub(lambda m: "" if int(m[0]) < this_year and int(m[0]) not in typed else m[0], query)
    return " ".join(cleaned.split()) or query


def parse_date(value):
    """The day of a source date (RFC 822 as Tavily and Google News write it, or ISO 8601); ``None`` when unknown."""
    if not isinstance(value, str) or not value.strip():
        return None
    value = value.strip()
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        pass
    try:
        return parsedate_to_datetime(value).date()
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
