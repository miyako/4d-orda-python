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

- In 4D: enable *Expose as REST server*, use force login, and write an exposed `authentify()` that calls
  `Session.setPrivileges()`. Without force login, every exposed table is open to anyone.
- `=` treats `@` as a wildcard, even in bound values. Use `===` for exact matches.
- 4D has no standard "wrong password" reply. Check `db.login_result`, or expect `AuthError` on the first read.
- Pass a `FileSession` in web applications, so workers share one 4D session and licence.
- Use one connection per thread.

## Check it against your server

    pip install .
    python3 -m orda.probe https://host --credentials creds.json

It changes no records and prints no field values. It opens one session.

## Tests

    python3 tests/test_orda.py

`tests/spec/` is a copy of `conformance/` from `orda-spec`, where the protocol rules and limits are described.
