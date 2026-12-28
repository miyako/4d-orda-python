# ORDA for Python

Query and update a 4D datastore from Python, over REST. PDO-style API, 4D query syntax, no SQL.
**Unofficial; not affiliated with 4D.** Prototype: not yet verified against a real 4D server.

Standard library only.

```python
import orda

db = orda.connect("https://host", credentials={"name": "Henry", "password": "..."},
                  session=orda.FileSession("4d-session.json"))
st = db.prepare("Employee", "salary > :min AND employer.name === :co",
                columns="ID, lastName, employer.name", order="lastName")
for row in st.execute({"min": 20000, "co": "Acme"}):
    print(row["lastName"], row["employer.name"])

row = db.get("Employee", 42)
row = db.update(row, {"salary": 52000})          # StaleEntityError if someone saved it first
db.save_many("Employee", [(row, {"salary": 1}), {"lastName": "New"}])   # all or nothing
total = db.compute("Employee", "salary", "sum")
city = db.call("City.getCity", "Aguada")         # exposed 4D function
```

Keep a result on the server and use it more than once:

```python
with db.select("Employee", "salary > :1", [20000]) as rich, db.select("Employee", "city = :1", ["Paris"]) as paris:
    with rich & paris as both:                    # also | and -, .filter(), .order_by(), .intersects()
        print(len(both), [r["lastName"] for r in both.rows("lastName", limit=20, offset=40)])
```

Large files, and query plans:

```python
with open("scan.pdf", "rb") as f:
    row = db.update(row, {"document": db.upload(f)})
with open("copy.pdf", "wb") as f:
    db.fetch_deferred(row["document"], to=f)
print(db.explain("Employee", "salary > :1", [20000])["path"])
```

- In 4D: enable *Expose as REST server*, use force login, and write an exposed `authentify()` that calls
  `Session.setPrivileges()`. Without force login, every exposed table is open to anyone.
- `=` treats `@` as a wildcard, even in bound values. Use `===` for exact matches.
- 4D has no standard "wrong password" reply. Check `db.login_result`, or expect `AuthError` on the first read.
- Pass a `FileSession` in web applications, so workers share one 4D session and licence. Each server and
  login gets its own file beside the path you give. Keep that folder private: the files are logins.
- With a `FileSession`, the login happens at the first request that needs it, not in `connect()`.
- Use one connection per thread.

## Check it against your server

    pip install .
    python3 -m orda.probe https://host --credentials creds.json

It changes no records and prints no field values. It opens one session.

## Tests

    python3 tests/test_orda.py

`tests/spec/` is a copy of `conformance/` from [`4d-orda-spec`](https://github.com/miyako/4d-orda-spec), where the protocol rules and limits are described.
