"""Check this client's assumptions against a real 4D server. Reads only; changes no records.

    python3 -m orda.probe http://127.0.0.1:8111 [--class Employee] [--credentials creds.json] [--login authentify]

creds.json holds the object your authentify() expects, e.g. {"name": "Henry", "password": "123"}.
It opens one session, which may hold a 4D licence until it times out. The report contains no field values.
"""
import argparse
import json
import sys

import orda

ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
ap.add_argument("url")
ap.add_argument("--class", dest="cls")
ap.add_argument("--credentials")
ap.add_argument("--login", default="authentify")
a = ap.parse_args()
creds = json.load(open(a.credentials, encoding="utf-8")) if a.credentials else None
bad = 0

def check(name, f):
    global bad
    try:
        ok, note = f()
    except orda.Error as e:
        ok, note = False, "%s: %s (HTTP %s)" % (type(e).__name__, e, getattr(e, "http_status", None))
    except Exception as e:
        ok, note = False, "%s: %s" % (type(e).__name__, e)
    bad += ok is False
    print("%-5s %-46s %s" % ({True: "ok", False: "FAIL", None: "skip"}[ok], name, note))

try:
    db = orda.connect(a.url, credentials=creds, login=a.login)
    cat = db.catalog
except orda.Error as e:
    sys.exit("cannot connect: %s" % e)
print("ok    catalog: %d dataclasses; JSON entity keys: %s" % (len(cat), db._bracket))

def count(c):
    try:
        return db.prepare(c, limit=1).execute().rowcount
    except orda.Error as e:
        print("note  %s: %s" % (c, e))
        return 0

cls = a.cls or next((c for c in cat if count(c) >= 3), None)
if cls not in cat:
    sys.exit("no readable dataclass with 3 or more entities; name one with --class")
stored = {n: d for n, d in cat[cls]["attributes"].items() if d.get("kind") == "storage"}
def first(*types):
    return next((n for n, d in stored.items() if d.get("type") in types), None)
text, number, date = first("string"), first("long", "number", "word", "long64"), first("date")
key = cat[cls]["key"][0]
print("      using %s: key=%s text=%s number=%s date=%s" % (cls, key, text, number, date))
sample = db.query(cls, order=key, limit=3).fetchall()

def paging():
    st = db.prepare(cls, order=key, page=2, limit=3).execute()
    held = st._set
    rows = st.fetchall()
    return bool(held) and [r.key for r in rows] == [r.key for r in sample], "entity set returned: %s" % bool(held)

def release():
    st = db.prepare(cls, page=1, limit=3).execute()
    held = st._set
    st.close()
    try:
        db._request("GET", "%s/$entityset/%s" % (cls, held), ["$top=1"])
        return False, "the set can still be read after release"
    except orda.ServerError as e:
        return True, "$release supported: %s; released set gives HTTP %s" % (db._has_release, e.http_status)

def nonempty(name):
    return next((r[name] for r in db.query(cls, "%s != null" % name, columns=[name], limit=50) if r[name]), None)

def by_value(name):
    def f():
        if not name:
            return None, "no such attribute"
        v = nonempty(name)
        if v is None:
            return None, "no value to test with"
        n = db.query(cls, "%s = :v" % name, {"v": v}, limit=1).rowcount
        return n > 0, "%d matches" % n
    return f

def quotes():
    if not text:
        return None, "no text attribute"
    bound = db.query(cls, "%s = :1" % text, ["zz'\"\\zz"], limit=1).rowcount
    literal = db.query(cls, "%s = 'zz no such value'" % text, limit=1).rowcount
    return bound == literal == 0, "bound and literal quotes accepted"

def wildcard():
    if not text:
        return None, "no text attribute"
    loose = db.query(cls, "%s = :1" % text, ["@"], limit=1).rowcount
    exact = db.query(cls, "%s === :1" % text, ["@"], limit=1).rowcount
    return loose > 0 and exact < loose, "'=' matched %d, '===' matched %d" % (loose, exact)

def bad_filter():
    try:
        db.query(cls, "no_such_attribute = 1", limit=1)
        return False, "no error reported"
    except orda.ServerError as e:
        return True, "HTTP %s, errCode %s" % (e.http_status, e.code)

def selections():
    top = max(r[key] for r in sample)
    with db.select(cls, "%s <= :1" % key, [top], order=key) as few, few.order_by(key + " desc") as back, \
            few.filter("%s < :1" % key, [top]) as less, few - less as last, less & few as same, less | last as both:
        asc, desc = ([r.key for r in x.rows(key, limit=1000)] for x in (few, back))
        ok = (asc == desc[::-1] and len(less) == len(few) - 1 and len(last) == 1 and len(same) == len(less)
              and len(both) == len(few) and few.intersects(less) and not last.intersects(less))
        return ok, "sizes %s, intersects %s/%s" % ([len(x) for x in (few, less, last, same, both)],
                                                   few.intersects(less), last.intersects(less))

def explain():
    out = db.explain(cls, "%s = :1" % key, [sample[0][key]])
    return bool(out["plan"] and out["path"]), "plan: %s, path: %s" % (bool(out["plan"]), bool(out["path"]))

check("read by primary key", lambda: (db.get(cls, sample[0].key).key == sample[0].key, ""))
check("$attributes limits columns", lambda: (list(db.get(cls, sample[0].key, [key])) == [key], ""))
check("paging through an entity set", paging)
check("releasing an entity set", release)
check("bound text value", by_value(text))
check("bound number value", by_value(number))
check("bound date value (time zones!)", by_value(date))
check("quotes and backslashes", quotes)
check("@ is a wildcard for =, not for ===", wildcard)
check("selections: sort, filter, combine", selections)
check("query plan and path together", explain)
check("bad filter is reported as an error", bad_filter)
check("$compute", lambda: (db.compute(cls, number, "count") > 0, "") if number else (None, "no number attribute"))
check("$distinct", lambda: (isinstance(db.distinct(cls, text, limit=2), list), "") if text else (None, "no text attribute"))
print("\n%s" % ("all assumptions hold" if not bad else "%d assumption(s) to correct" % bad))
sys.exit(bool(bad))
