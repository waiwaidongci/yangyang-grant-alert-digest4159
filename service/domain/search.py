"""Page through the candidates and ranking fixed by the first search query.

The first query records the eligible grants and their rank order as a snapshot.
Later pages revalidate each recorded position against the latest subscription
and the currently effective announcement version: withdrawn, expired or newly
ineligible entries are skipped, the page is refilled in the original rank
order, and skipped positions are never revisited. Recorded pages are replayed
as first committed, so concurrent or repeated reads of one page agree.
"""
import json

from . import notices, profiles, ranking


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS grant_searches(
            search TEXT PRIMARY KEY,
            subscriber TEXT NOT NULL REFERENCES grant_profiles(subscriber),
            as_of TEXT NOT NULL,
            profile_version INTEGER NOT NULL,
            page_size INTEGER NOT NULL,
            candidates TEXT NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS grant_search_pages(
            search TEXT NOT NULL REFERENCES grant_searches(search),
            page INTEGER NOT NULL,
            as_of TEXT NOT NULL,
            grants TEXT NOT NULL,
            offset_after INTEGER NOT NULL,
            next_page INTEGER,
            PRIMARY KEY(search,page)
        )
    """)


def load(db, identifier):
    row = db.execute("SELECT * FROM grant_searches WHERE search=?", (identifier,)).fetchone()
    if row is None:
        raise ValueError("Unknown search")
    return row


def stored_page(db, identifier, number):
    return db.execute("SELECT * FROM grant_search_pages WHERE search=? AND page=?",
                      (identifier, number)).fetchone()


def record_page(db, identifier, number, moment, grants, offset, following):
    db.execute("INSERT INTO grant_search_pages VALUES(?,?,?,?,?,?)",
               (identifier, number, moment, json.dumps(grants), offset, following))
    return stored_page(db, identifier, number)


def still_eligible(db, profile, grant_ids, moment):
    items = []
    for grant_id in grant_ids:
        rows = notices.current(db, moment, grant_id)
        if rows and not profiles.eligibility(profile, rows[0], moment):
            record = rows[0]
            items.append({**ranking.source(record), "opportunity": ranking.opportunity(record),
                          "ranking": ranking.score(record, profile, moment)})
    return items


def view(db, search, page, moment, replayed):
    profile = profiles.read(db, {"subscriber": search["subscriber"]})
    return {"search": search["search"], "subscriber": search["subscriber"], "page": page["page"],
            "searched_at": search["as_of"], "as_of": moment, "profile_version": profile["version"],
            "candidates": len(json.loads(search["candidates"])),
            "items": still_eligible(db, profile, json.loads(page["grants"]), moment),
            "next_page": page["next_page"], "replayed": replayed}


def start(db, data):
    subscriber = notices.key(data.get("subscriber"), "subscriber")
    identifier = notices.key(data.get("search"), "search")
    size = notices.integer(data.get("limit", 10), "limit", 1, 50)
    moment = notices.now_value(data)
    existing = db.execute("SELECT * FROM grant_searches WHERE search=?", (identifier,)).fetchone()
    if existing:
        if existing["subscriber"] != subscriber:
            raise ValueError("Search identifier belongs to a different subscriber")
        if "limit" in data and size != existing["page_size"]:
            raise ValueError("Search identifier already uses a different page size")
        return view(db, existing, stored_page(db, identifier, 1), moment, replayed=True)
    profile = profiles.read(db, {"subscriber": subscriber})
    fresh = [ranking.discovery(row, profile, moment) for row in notices.current(db, moment)
             if not profiles.eligibility(profile, row, moment)]
    fresh.sort(key=ranking.sort_key)
    candidates = [item["grant"] for item in fresh]
    db.execute("INSERT INTO grant_searches VALUES(?,?,?,?,?,?)",
               (identifier, subscriber, moment, profile["version"], size, json.dumps(candidates)))
    following = 2 if len(candidates) > size else None
    page = record_page(db, identifier, 1, moment, candidates[:size], min(size, len(candidates)), following)
    return view(db, load(db, identifier), page, moment, replayed=False)


def turn(db, data):
    identifier = notices.key(data.get("search"), "search")
    number = notices.integer(data.get("page"), "page", 1, 1_000_000)
    moment = notices.now_value(data)
    search = load(db, identifier)
    recorded = stored_page(db, identifier, number)
    if recorded:
        return view(db, search, recorded, moment, replayed=True)
    latest = db.execute("SELECT * FROM grant_search_pages WHERE search=? ORDER BY page DESC LIMIT 1",
                        (identifier,)).fetchone()
    if number != latest["page"] + 1:
        raise ValueError("Search pages must be fetched in order")
    candidates = json.loads(search["candidates"])
    profile = profiles.read(db, {"subscriber": search["subscriber"]})
    grants = []
    position = latest["offset_after"]
    while position < len(candidates) and len(grants) < search["page_size"]:
        rows = notices.current(db, moment, candidates[position])
        position += 1
        if rows and not profiles.eligibility(profile, rows[0], moment):
            grants.append(rows[0]["grant"])
    following = number + 1 if position < len(candidates) else None
    page = record_page(db, identifier, number, moment, grants, position, following)
    return view(db, search, page, moment, replayed=False)
