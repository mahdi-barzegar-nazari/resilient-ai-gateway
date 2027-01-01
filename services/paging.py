"""Reading more rows than one Supabase request returns.

A Supabase project answers at most "Max rows" rows per request (1000 by default) and reports success, so a single ``limit=5000``
silently returns the first 1000. ``fetch_all`` asks page by page with ``offset`` until there is nothing left or the wanted number
is reached.
"""
PAGE_SIZE = 1000
SMALLEST_CAP = 100      # no project is assumed to cap below this: a shorter answer than that is the end


def fetch_all(page, limit):
    """``page(limit, offset)`` returns a list; returns up to ``limit`` items across as many pages as it takes."""
    items = []
    while len(items) < limit:
        asked = min(PAGE_SIZE, limit - len(items))
        got = page(asked, len(items))
        items.extend(got)
        if not got or len(got) < min(asked, SMALLEST_CAP):
            break
    return items[:limit]
