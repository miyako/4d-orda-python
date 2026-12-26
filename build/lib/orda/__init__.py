"""ORDA for Python: query and update a 4D datastore over REST. Unofficial. Standard library only.

    db = orda.connect("http://127.0.0.1:8111", credentials={"name": "Henry", "password": "123"})
    st = db.prepare("Employee", "salary > :min AND employer.name = :co",
                    columns="ID, lastName, employer.name", order="lastName")
    for row in st.execute({"min": 20000, "co": "Acme"}):
        print(row["lastName"], row["employer.name"])

A Connection owns one socket and one 4D session. Do not share it between threads.
"""
import contextlib
import datetime as _dt
import hashlib
import http.client
import json
import os
import re
import ssl
import tempfile
from urllib.parse import quote, urlsplit
try:
    import fcntl
except ImportError:         # Windows
    fcntl = None

__all__ = ["connect", "Connection", "Selection", "Statement", "Row", "Ref", "Deferred", "FileSession",
           "Error", "InterfaceError", "NotSupportedError", "NetworkError", "ServerError",
           "AuthError", "NoLicenseError", "StaleEntityError", "LockedError"]


# ---------------------------------------------------------------- errors

class Error(Exception):
    pass

class InterfaceError(Error):
    """The call was wrong; nothing was sent."""

class NotSupportedError(InterfaceError):
    """4D's REST server has no equivalent."""

class NetworkError(Error):
    """No usable response. A write may or may not have been applied."""

class ServerError(Error):
    def __init__(self, message, http_status=None, code=None, errors=None, payload=None):
        super().__init__(message)
        self.http_status, self.code = http_status, code
        self.errors, self.payload = errors or [], payload

class AuthError(ServerError):
    """401: guest session, expired session, or missing privilege."""

class NoLicenseError(ServerError):
    """402: no free session/licence on the server."""

class StaleEntityError(ServerError):
    """Someone else saved the entity first (optimistic lock)."""

class LockedError(ServerError):
    """The entity is locked by another session or process."""


def check_response(status, body):
    """Raise if a response reports failure. An HTTP 200 can still carry __ERROR."""
    for item in _items(body):
        errors = item.get("__ERROR") or []
        st = item.get("__STATUS") or {}
        if not errors and st.get("success", "status" not in st):
            continue
        codes = {e.get("errCode") for e in errors}
        cls = ServerError
        if st.get("status") == 2 or 1263 in codes:
            cls = StaleEntityError
        elif st.get("status") == 3:
            cls = LockedError
        elif status == 401:
            cls = AuthError
        elif status == 402:
            cls = NoLicenseError
        message = "; ".join(str(e.get("message")) for e in errors) or st.get("statusText") or "4D error"
        raise cls(message, status, errors[0].get("errCode") if errors else None, errors, body)
    if status != 200:
        cls = {401: AuthError, 402: NoLicenseError}.get(status, ServerError)
        raise cls("HTTP %s from 4D" % status, status, payload=body)


def _items(body):
    out = body if isinstance(body, list) else [body]
    if isinstance(body, dict) and isinstance(body.get("__ENTITIES"), list):
        out = out + body["__ENTITIES"]
    return [i for i in out if isinstance(i, dict)]


# ---------------------------------------------------------------- wire encoding

def _pct(text):
    return quote(text, safe="")

def _json(value):
    text = json.dumps(value, separators=(",", ":"), default=_param)
    # 4D wraps $params in '...', so quotes inside strings must be \u escapes.
    text = re.sub(r"\\.", lambda m: "\\u0022" if m.group() == '\\"' else m.group(), text)
    return text.replace("'", "\\u0027")

def _param(value):
    if isinstance(value, _dt.datetime):
        if value.tzinfo:
            value = value.astimezone(_dt.timezone.utc)
        return value.strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(value, _dt.date):
        return value.strftime("%Y-%m-%dT00:00:00Z")
    raise InterfaceError("cannot bind a %s" % type(value).__name__)

_TOKEN = re.compile(r"'[^']*'|\"[^\"]*\"|:([A-Za-z_]\w*|\d+)")

def bind(where, params=None):
    """Return the $filter/$params query string for a filter and its values."""
    named = isinstance(params, dict)
    values = [] if named or params is None else list(params)
    slots, used = {}, set()

    def slot(m):
        name = m.group(1)
        if name is None:
            return m.group()
        if name.isdigit():
            if named or not 1 <= int(name) <= len(values):
                raise InterfaceError("no value for placeholder :%s" % name)
            used.add(int(name))
            return m.group()
        if not named or name not in params:
            raise InterfaceError("no value for placeholder :%s" % name)
        if name not in slots:
            values.append(params[name])
            slots[name] = len(values)
        return ":%d" % slots[name]

    text = _TOKEN.sub(slot, where)
    if len(slots) != len(params) if named else len(used) != len(values):
        raise InterfaceError("some bound values are not used by the filter")
    text = text.replace("'", "\\u0027").replace('"', "\\u0022")
    out = "$filter='%s'" % _pct(text)
    if values:
        out += "&$params='%s'" % _pct(_json(values))
    return out

def entity_path(dataclass, key, style="bracket"):
    _name(dataclass)
    if style == "paren":
        return "%s(%s)" % (dataclass, _pct(str(key)))
    esc = "".join("\\u%04X" % ord(c) if c in "'&\"()[]/\\" or ord(c) < 32 or ord(c) == 127 else c
                  for c in str(key))
    return "%s[%s]" % (dataclass, _pct(esc))

def _name(name, what="name", pattern=r"[^\W\d][\w]*"):
    if not isinstance(name, str) or not re.fullmatch(pattern, name):
        raise InterfaceError("invalid %s: %r" % (what, name))
    return _pct(name)

def _columns(columns):
    if columns is None:
        return []
    if isinstance(columns, str):
        columns = columns.split(",")
    columns = [c.strip() for c in columns]
    for c in columns:
        _name(c, "column", r"\*|[^\W\d]\w*(\.[^\W\d]\w*)*(\.\*)?")
    return [] if columns == ["*"] else columns

def _order(order):
    for part in order.split(","):
        _name(part.strip(), "order", r"(?i)[^\W\d]\w*(\.[^\W\d]\w*)*( +(asc|desc))?")
    return "$orderby='%s'" % _pct(order)

def decode_date(text):
    if not text:
        return None
    m = re.fullmatch(r"(\d+)!(\d+)!(\d+)", text)
    if m:
        d, mo, y = map(int, m.groups())
    else:
        m = re.match(r"(\d{4})-(\d\d)-(\d\d)", text.strip("!"))
        if not m:
            return None
        y, mo, d = map(int, m.groups())
    return _dt.date(y, mo, d) if y and mo and d else None

def encode_date(d):
    return "%d!%d!%d" % (d.day, d.month, d.year)


# ---------------------------------------------------------------- results

class Ref:
    """An N->1 relation that was not fetched: only the related key is known."""
    def __init__(self, dataclass, key):
        self.dataclass, self.key = dataclass, key
    def __repr__(self):
        return "Ref(%r, %r)" % (self.dataclass, self.key)

class Deferred:
    """An image, BLOB or 1->N relation left on the server. Read with db.fetch_deferred()."""
    def __init__(self, uri):
        self.uri = uri
    def __repr__(self):
        return "Deferred(%r)" % self.uri

class Row(dict):
    """A dict of column -> value, plus what 4D needs to write it back."""
    dataclass = key = stamp = None


class Statement:
    """A prepared query, then a forward-only cursor over its result.

    Pages after the first come from an entity set held by the server, so the
    result does not shift while it is being read.
    """
    def __init__(self, db, dataclass, where, columns, order, limit, page, timeout, source=None, offset=0):
        if page < 1 or (limit is not None and limit < 1):
            raise InterfaceError("page and limit must be at least 1")
        if offset < 0:
            raise InterfaceError("offset must not be negative")
        self.db, self.dataclass, self.where = db, dataclass, where
        self.columns = _columns(columns)
        self._path = _name(dataclass)
        self._attrs = "$attributes=" + ",".join(map(_pct, self.columns)) if self.columns else None
        self._order = _order(order) if order else None
        self.limit, self.page, self.timeout = limit, page, timeout
        self._source, self._offset = source, offset     # a Selection to read from, which stays open
        self.rowcount, self._set, self._buf, self._next, self._end = -1, None, [], 0, 0

    def execute(self, params=None):
        self.close()
        query = [bind(self.where, params)] if self.where else []
        if not self.where and params:
            raise InterfaceError("values were bound but there is no filter")
        query += [q for q in (self._order, self._attrs) if q]
        size = self._size(0, self.limit)
        if self._source:
            path = self._source._path
        else:
            path = self._path
            query += ["$method=entityset", "$timeout=%d" % self.timeout]
        body = self.db._request("GET", path, query + ["$skip=%d" % self._offset, "$top=%d" % size])
        self._set = self._source.id if self._source else _set_id(body)
        self.rowcount = body.get("__COUNT", 0)
        self._next = self._offset
        self._end = self.rowcount if self.limit is None else min(self.rowcount, self._offset + self.limit)
        self._take(body, size)
        return self

    def _size(self, start, end):
        return self.page if end is None else max(0, min(self.page, end - start))

    def _take(self, body, asked):
        rows = body.get("__ENTITIES") or []
        self._next += len(rows) or asked or 1
        # Entities deleted since the set was built come back empty.
        self._buf = [self.db._row(self.dataclass, r, self.columns)
                     for r in rows if r and r.get("__KEY") is not None][::-1]
        if not rows or self._next >= self._end:
            self._next = self._end
            self._release()

    def fetchone(self):
        while not self._buf:
            if self._next >= self._end:
                return None
            if not self._set:
                raise NotSupportedError("the server did not return an entity set; use limit/page")
            size = self._size(self._next, self._end)
            self._take(self.db._request("GET", "%s/$entityset/%s" % (self._path, self._set),
                       [q for q in (self._attrs,) if q] + ["$skip=%d" % self._next, "$top=%d" % size]), size)
        return self._buf.pop()

    def fetchall(self):
        return list(self)

    def fetchcolumn(self, column=0):
        row = self.fetchone()
        return None if row is None else row[column] if isinstance(column, str) else list(row.values())[column]

    def __iter__(self):
        return iter(self.fetchone, None)

    def _release(self):
        held, self._set = self._set, None
        if held and not self._source:
            self.db._release_set(self._path, held)

    def close(self):
        self._release()
        self._buf, self._next, self._end = [], 0, 0

    def __enter__(self):
        return self
    def __exit__(self, *exc):
        self.close()


def _set_id(body):
    uri = body.get("__ENTITYSET")
    return uri.split("?")[0].rstrip("/").rsplit("/", 1)[-1] if uri else None


class Selection:
    """A result held on the server, to be read, narrowed, sorted and combined many times.

        with db.select("Employee", "salary > :1", [20000]) as rich:
            print(len(rich))
            for row in rich.order_by("lastName desc").rows("lastName", limit=20): ...

    Every operation returns a new Selection and leaves this one as it was. Release each of them
    (or use `with`): it holds server memory until it has been unused for `timeout` seconds.
    """
    def __init__(self, db, dataclass, body, timeout):
        self.db, self.dataclass, self.timeout = db, dataclass, timeout
        self.id, self._count = _set_id(body), body.get("__COUNT", 0)
        if not self.id:
            raise NotSupportedError("the server did not return an entity set")
        self._path = "%s/$entityset/%s" % (_name(dataclass), self.id)

    def __len__(self):
        """Number of entities when the selection was made. Includes any deleted since; see clean()."""
        return self._count

    def __bool__(self):
        return self._count > 0

    def _derive(self, query):
        return Selection(self.db, self.dataclass, self.db._request("GET", self._live(), query + [
            "$method=entityset", "$timeout=%d" % self.timeout, "$skip=0", "$top=1"]), self.timeout)

    def _live(self):
        if not self.id:
            raise InterfaceError("this selection has been released")
        return self._path

    def filter(self, where, params=None):
        return self._derive([bind(where, params)])

    def order_by(self, order):
        return self._derive([_order(order)])

    def clean(self):
        """Without the entities deleted since it was made."""
        return self._derive(["$clean=true"])

    def _with(self, operator, other):
        self._live(), other._live()
        if other.db is not self.db or other.dataclass != self.dataclass:
            raise InterfaceError("both selections must come from this connection and from %s" % self.dataclass)
        return ["$logicOperator=" + operator, "$otherCollection=" + other.id]

    def intersection(self, other):
        return self._derive(self._with("AND", other))

    def union(self, other):
        return self._derive(self._with("OR", other))

    def difference(self, other):
        return self._derive(self._with("EXCEPT", other))

    __and__, __or__, __sub__ = intersection, union, difference

    def intersects(self, other):
        """True if both hold at least one common entity. Nothing is created on the server."""
        out = self.db._request("GET", self._live(), self._with("INTERSECT", other))
        return bool(out.get("result") if isinstance(out, dict) else out)

    def rows(self, columns=None, limit=None, offset=0, page=100):
        """A cursor over the entities, in the selection's order."""
        self._live()
        return Statement(self.db, self.dataclass, None, columns, None, limit, page, self.timeout, self, offset).execute()

    def __iter__(self):
        return iter(self.rows())

    def release(self):
        held, self.id = self.id, None
        if held:
            self.db._release_set(_name(self.dataclass), held)

    def __enter__(self):
        return self
    def __exit__(self, *exc):
        self.release()


# ---------------------------------------------------------------- sessions and connection

class FileSession:
    """Keeps 4D session cookies between processes, so each process does not take a licence.

    Every server + login pair gets its own file, `path`.<id>. The id is derived from the full
    credentials with a random key kept in `path`.key, so a wrong password can never find someone
    else's session. A session is only written once 4D has accepted a request made with it.
    """
    def __init__(self, path):
        self.path = path

    def open(self, identity):
        """The store for one login. `identity` is a string naming the server and credentials."""
        with _locked(self.path + ".lock"):
            try:
                with open(self.path + ".key", "rb") as f:
                    key = f.read()
            except FileNotFoundError:
                key = os.urandom(32)
                _write(self.path + ".key", key)
        name = hashlib.pbkdf2_hmac("sha256", identity.encode(), key, 20000, 16).hex()
        return _SessionFile("%s.%s" % (self.path, name), "%s.lock%s" % (self.path, name[0]))


class _SessionFile:
    def __init__(self, path, lock_path):
        self.path, self._lock_path = path, lock_path
    def lock(self):
        """Held while logging in, so that one worker logs in and the others reuse its session."""
        return _locked(self._lock_path)
    def load(self):
        try:
            with open(self.path) as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}
    def save(self, cookies):
        _write(self.path, json.dumps(cookies).encode())
    def clear(self):
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self.path)


@contextlib.contextmanager
def _locked(path):
    with open(path, "a") as f:
        if fcntl:
            fcntl.flock(f, fcntl.LOCK_EX)
        yield

def _write(path, data):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(path)))      # mode 0600
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def connect(url, **options):
    return Connection(url, **options)


class Connection:
    """login="authentify" calls that datastore function with `credentials` as its argument.
    login="directory" uses the deprecated $directory/login (username, password).

    Without `session` the login happens at once. With one, it happens at the first request that
    needs it, and only if no usable session is stored; login_result stays None if there was one.
    """
    def __init__(self, url, credentials=None, login="authentify", session=None,
                 timeout=30, ssl_context=None):
        u = urlsplit(url)
        if u.scheme not in ("http", "https") or not u.hostname or u.username:
            raise InterfaceError("url must look like https://host:port, without credentials in it")
        if u.scheme == "https":
            self._http = http.client.HTTPSConnection(u.hostname, u.port, timeout=timeout,
                                                     context=ssl_context or ssl.create_default_context())
        else:
            self._http = http.client.HTTPConnection(u.hostname, u.port, timeout=timeout)
        self._base = u.path.rstrip("/") + "/rest/"
        self._credentials, self._login = credentials, login
        self._store = session.open(json.dumps([u.scheme, u.hostname, u.port, self._base, login, credentials],
                                              sort_keys=True)) if session else None
        self._saved = self._store.load() if self._store else None
        self._cookies = dict(self._saved or {})
        self._catalog, self._locks, self._has_release = None, set(), True
        self.login_result = None
        if credentials is not None and not self._store:
            self.login()

    # -- transport

    def _send(self, method, path, query=(), body=None, headers=None, raw=False, sink=None):
        target = self._base + path + ("?" + "&".join(query) if query else "")
        headers = dict(headers or {}, Accept="*/*" if raw else "application/json")
        if self._cookies:
            headers["Cookie"] = "; ".join("%s=%s" % kv for kv in self._cookies.items())
        if body is not None and not isinstance(body, bytes) and not hasattr(body, "read"):
            body = json.dumps(body, separators=(",", ":"), default=_param).encode()
            headers["Content-Type"] = "application/json"
        started = False
        for attempt in (0, 1):
            try:
                self._http.request(method, target, body, headers)
                r = self._http.getresponse()
                if sink is not None and r.status == 200:
                    data = b""
                    while chunk := r.read(65536):
                        started = True
                        sink.write(chunk)
                else:
                    data = r.read()
                break
            except (OSError, http.client.HTTPException) as e:
                self._http.close()
                # A kept-alive socket may have been dropped. Only a read is safe to repeat,
                # and not once part of it has been written to the caller's file.
                if attempt or method != "GET" or started or isinstance(e, TimeoutError):
                    raise NetworkError("%s /rest/%s: %s" % (method, path, e)) from e
        for line in r.headers.get_all("Set-Cookie") or []:
            name, _, value = line.split(";", 1)[0].strip().partition("=")
            self._cookies[name] = value
        if raw and r.status == 200:
            return r.status, data
        try:
            return r.status, json.loads(data) if data.strip() else {}
        except ValueError:
            return r.status, data.decode("utf-8", "replace")

    def _request(self, method, path, query=(), body=None, headers=None, raw=False, retry=True, sink=None):
        start = body.tell() if hasattr(body, "read") else None

        def go():
            if start is not None:
                body.seek(start)
            status, out = self._send(method, path, query, body, headers, raw, sink)
            # Save a session only after a request that a guest could not have made. A 401 hands out
            # a guest cookie, and $catalog answers guests too; neither proves the login worked.
            if (self._store and retry and status == 200 and self._cookies != self._saved
                    and not path.startswith("$catalog/$")):
                self._store.save(self._cookies)
                self._saved = dict(self._cookies)
            return status, out

        status, out = go()
        if status == 401 and retry and self._credentials is not None:
            if self._locks:
                self._locks.clear()
                raise AuthError("the 4D session ended and its record locks are gone", 401, payload=out)
            status, out = self._renew(go)
        check_response(status, out)
        return out

    def _renew(self, again):
        """Get a logged-in session, preferring one another worker has just opened."""
        with self._store.lock() if self._store else contextlib.nullcontext():
            shared = self._store.load() if self._store else {}
            if shared and shared != self._cookies:
                self._cookies, self._saved = dict(shared), shared
                status, out = again()
                if status != 401:
                    return status, out
            self.login()
            self._saved = None
            return again()

    def login(self):
        if self._login == "directory":
            head = {"username-4D": self._credentials["username"], "password-4D": self._credentials["password"]}
            self.login_result = self._request("POST", "$directory/login", headers=head, retry=False)
        else:
            self.login_result = self.call(self._login, self._credentials, _retry=False)
        return self.login_result

    def close(self):
        """Close the socket. The server session stays open, for reuse, until it times out."""
        self._http.close()

    def logout(self):
        """End the server session. UNDOCUMENTED: the request 4D's own web client sends."""
        self._request("POST", "$infos", retry=False)
        self._cookies, self._saved = {}, None
        if self._store:
            self._store.clear()

    def __enter__(self):
        return self
    def __exit__(self, *exc):
        self.close()

    # -- schema

    @property
    def catalog(self):
        """{dataclass: {"attributes": {name: definition}, "key": [names]}}"""
        if self._catalog is None:
            raw = self._request("GET", "$catalog/$all")
            self._bracket = bool((raw.get("properties") or {}).get("supportJSONEntityKey"))
            self._catalog = {d["name"]: {"attributes": {a["name"]: a for a in d.get("attributes", [])},
                                         "key": [k["name"] for k in d.get("key", [])]}
                             for d in raw.get("dataClasses", [])}
        return self._catalog

    def _entity(self, dataclass, key):
        self.catalog
        return entity_path(dataclass, key, "bracket" if self._bracket else "paren")

    def _attribute(self, dataclass, path):
        """Definition of a dotted path, following relations."""
        a = None
        for part in path.split("."):
            a = self.catalog.get(dataclass, {}).get("attributes", {}).get(part)
            if a is None:
                return {}
            dataclass = self._attribute_target(a)
        return a

    # -- decoding

    def _row(self, dataclass, raw, columns=()):
        row = Row()
        row.dataclass, row.key, row.stamp = dataclass, raw.get("__KEY"), raw.get("__STAMP")
        names = [c for c in columns if not c.endswith("*")]
        if len(names) != len(columns) or not columns:
            names += [n for n in raw if not n.startswith("__") and n != "uri" and n not in names]
        for name in names:
            value = raw
            for part in name.split("."):
                value = self._many(value, part)
            row[name] = self._value(self._attribute(dataclass, name), value)
        return row

    @staticmethod
    def _many(value, part):
        """Step into an object, or into every entity of a 1->N relation."""
        if isinstance(value, dict) and "__ENTITIES" in value:
            value = value["__ENTITIES"]
        if isinstance(value, list):
            flat = [e for v in value if isinstance(v, dict) for e in v.get("__ENTITIES", [v])]
            return [e.get(part) for e in flat if isinstance(e, dict)]
        return value.get(part) if isinstance(value, dict) else None

    def _value(self, attribute, value):
        if isinstance(value, dict):
            deferred = value.get("__deferred")
            if deferred:
                if "__KEY" in deferred:
                    return Ref(attribute.get("type"), deferred["__KEY"])
                return Deferred(deferred.get("uri"))
            if "__ENTITIES" in value:
                target = self._attribute_target(attribute)
                return [self._row(target, e) for e in value["__ENTITIES"] if e]
            if attribute.get("kind") == "relatedEntity":
                return self._row(attribute.get("type"), value)
        if attribute.get("type") == "date":
            return [decode_date(v) for v in value] if isinstance(value, list) else decode_date(value)
        return value

    def _attribute_target(self, attribute):
        name = attribute.get("type") or ""
        return name[:-len("Selection")] if name.endswith("Selection") else name

    def _encode(self, dataclass, values):
        out = {}
        for name, value in values.items():
            a = self.catalog.get(dataclass, {}).get("attributes", {}).get(name)
            if a is None:
                raise InterfaceError("%s has no attribute %r" % (dataclass, name))
            if isinstance(value, Ref) or isinstance(value, Row):
                value = {"__KEY": value.key}
            elif isinstance(value, Deferred):
                raise InterfaceError("%s was not fetched; leave it out of the write" % name)
            elif a.get("type") == "date" and isinstance(value, _dt.date):
                value = encode_date(value)
            out[name] = value
        return out

    # -- reading

    def prepare(self, dataclass, where=None, columns=None, order=None, limit=None, page=100, timeout=600):
        return Statement(self, dataclass, where, columns, order, limit, page, timeout)

    def query(self, dataclass, where=None, params=None, **options):
        return self.prepare(dataclass, where, **options).execute(params)

    def select(self, dataclass, where=None, params=None, order=None, timeout=600):
        """Keep a result on the server as a Selection, to use more than once."""
        if params and not where:
            raise InterfaceError("values were bound but there is no filter")
        return Selection(self, dataclass, self._request("GET", _name(dataclass),
                         ([bind(where, params)] if where else []) + ([_order(order)] if order else [])
                         + ["$method=entityset", "$timeout=%d" % timeout, "$skip=0", "$top=1"]), timeout)

    def _release_set(self, path, held):
        try:
            if self._has_release:
                try:
                    self._request("POST", path + "/$entityset/$release", body=[held], retry=False)
                    return
                except ServerError:
                    self._has_release = False       # added in 4D 21 R4
            self._request("GET", "%s/$entityset/%s" % (path, held), ["$method=release"], retry=False)
        except Error:
            pass    # cleanup only: the set expires by itself after its timeout

    def explain(self, dataclass, where, params=None):
        """Run a filter and return {"plan": as given, "path": as executed, with times and counts}."""
        out = self._request("GET", _name(dataclass), [bind(where, params), "$queryplan=true", "$querypath=true", "$top=1"])
        return {"plan": out.get("__queryPlan"), "path": out.get("__queryPath")}

    def get(self, dataclass, key, columns=None):
        columns = _columns(columns)
        raw = self._request("GET", self._entity(dataclass, key),
                            ["$attributes=" + ",".join(map(_pct, columns))] if columns else [])
        return self._row(dataclass, raw, columns)

    def compute(self, dataclass, attribute, function, where=None, params=None):
        """function: sum, average, min, max or count."""
        if function not in ("sum", "average", "min", "max", "count"):
            raise InterfaceError("unknown function %r" % function)
        return self._request("GET", self._attr_path(dataclass, attribute),
                             ["$compute=" + function] + ([bind(where, params)] if where else []))

    def distinct(self, dataclass, attribute, where=None, params=None, limit=None):
        return self._request("GET", self._attr_path(dataclass, attribute), ["$distinct=true"]
                             + ([bind(where, params)] if where else [])
                             + (["$top=%d" % limit] if limit is not None else []))

    @staticmethod
    def _attr_path(dataclass, attribute):
        return _name(dataclass) + "/" + _name(attribute, "attribute", r"[^\W\d]\w*(\.[^\W\d]\w*)*")

    def fetch_deferred(self, deferred, to=None):
        """Bytes of an image or BLOB. With `to`, a binary file, write there piece by piece and return None."""
        uri = urlsplit(deferred.uri)
        if "/rest/" not in uri.path:
            raise InterfaceError("unexpected uri %r" % deferred.uri)
        data = self._request("GET", quote(uri.path.split("/rest/", 1)[1], safe="/()[],$%"),
                             [uri.query] if uri.query else [], raw=True, sink=to)
        return data if to is None else None

    # -- writing

    def insert(self, dataclass, values):
        return self._row(dataclass, self._save(dataclass, self._encode(dataclass, values)))

    def update(self, row, values):
        """Save changes to a row that was read earlier. Raises StaleEntityError if it changed since."""
        if row.key is None or row.stamp is None:
            raise InterfaceError("update needs a row that came from the server")
        body = dict(self._encode(row.dataclass, values), __KEY=row.key, __STAMP=row.stamp)
        return self._row(row.dataclass, self._save(row.dataclass, body))

    def save_many(self, dataclass, changes, atomic=True):
        """changes: dicts to insert, or (row, dict) pairs to update. All or nothing when atomic."""
        body = []
        for c in changes:
            row, values = c if isinstance(c, tuple) else (None, c)
            item = self._encode(dataclass, values)
            if row is not None:
                if row.dataclass != dataclass or row.key is None or row.stamp is None:
                    raise InterfaceError("a row to update must come from %s" % dataclass)
                item.update(__KEY=row.key, __STAMP=row.stamp)
            body.append(item)
        if not body:
            return []
        out = self._save(dataclass, body, ["$atomic=true"] if atomic else [])
        items = out if isinstance(out, list) else out.get("__ENTITIES", [out])
        return [self._row(dataclass, i) for i in items]

    def _save(self, dataclass, body, query=()):
        return self._request("POST", _name(dataclass), ["$method=update", *query], body)

    def delete(self, row):
        self._request("POST", self._entity(row.dataclass, row.key), ["$method=delete"])

    def delete_where(self, dataclass, where, params=None):
        if not where or not where.strip():
            raise InterfaceError("delete_where needs a filter")
        self._request("POST", _name(dataclass), [bind(where, params), "$method=delete"])

    def upload(self, data, image=False):
        """Send bytes, or a seekable binary file piece by piece, from its current position.
        The returned value can be saved into an image or BLOB attribute."""
        headers = {"Content-Type": "application/octet-stream"}
        if hasattr(data, "read"):
            start = data.tell()
            headers["Content-Length"] = str(data.seek(0, os.SEEK_END) - start)
            data.seek(start)
        else:
            data = bytes(data)
        out = self._request("POST", "$upload", ["$rawPict=true" if image else "$binary=true"], data, headers)
        return {"ID": out["ID"]}

    def lock(self, row):
        self._request("GET", self._entity(row.dataclass, row.key), ["$lock=true"])
        self._locks.add((row.dataclass, str(row.key)))

    def unlock(self, row):
        self._request("GET", self._entity(row.dataclass, row.key), ["$lock=false"])
        self._locks.discard((row.dataclass, str(row.key)))

    def begin(self):
        raise NotSupportedError("REST has no transaction that spans requests. Use save_many(atomic=True), "
                                "or put the work in an exposed 4D function and call() it.")

    # -- server functions

    def call(self, function, *args, on=None, singleton=False, _retry=True):
        """call("fn") datastore, call("Class.fn") dataclass or selection,
        call("fn", on=row) entity, call("fn", on=selection), call("Singleton.fn", singleton=True)."""
        owner, _, name = function.rpartition(".")
        name = _name(name)
        if isinstance(on, Selection):
            path = "%s/%s/$entityset/%s" % (_name(on.dataclass), name, on._live() and on.id)
        elif on is not None:
            path = "%s/%s" % (self._entity(on.dataclass, on.key), name)
        elif singleton:
            path = "$singleton/%s/%s" % (_name(owner), name)
        else:
            path = "%s/%s" % (_name(owner) if owner else "$catalog", name)
        args = [{"__DATACLASS": a.dataclass, "__ENTITY": True, "__KEY": a.key} if isinstance(a, Row)
                else {"__DATASET": a._live() and a.id, "__ENTITIES": True} if isinstance(a, Selection)
                else a for a in args]
        out = self._request("POST", path, body=args, retry=_retry)
        if isinstance(out, dict):
            if set(out) == {"result"}:
                return out["result"]
            if "__KEY" in out and ("__DATACLASS" in out or "__entityModel" in out):
                return self._row(out.get("__DATACLASS") or out["__entityModel"], out)
        return out
