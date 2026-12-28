import datetime as dt
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, "..", "src"), os.path.join(HERE, "spec")]
import orda
import mock4d

with open(os.path.join(HERE, "spec", "vectors.json"), encoding="utf-8") as f:
    V = json.load(f)
LOGIN = {"name": "Henry", "password": "123"}


class Vectors(unittest.TestCase):
    def test_bind(self):
        for v in V["bind"]:
            with self.subTest(v["name"]):
                self.assertEqual(orda.bind(v["filter"], v["params"]), v["query"])
        for v in V["bind_errors"]:
            with self.subTest(v["name"]), self.assertRaises(orda.InterfaceError):
                orda.bind(v["filter"], v["params"])

    def test_paths_and_dates(self):
        for v in V["entity_path"]:
            with self.subTest(v["name"]):
                self.assertEqual(orda.entity_path(v["dataclass"], v["key"], v["style"]), v["path"])
        for v in V["decode_date"]:
            d = orda.decode_date(v["in"])
            self.assertEqual(d and d.isoformat(), v["out"])
        for v in V["encode_date"]:
            self.assertEqual(orda.encode_date(dt.date.fromisoformat(v["in"])), v["out"])

    def test_errors(self):
        for v in V["errors"]:
            with self.subTest(v["name"]):
                try:
                    orda.check_response(v["status"], v["body"])
                    raised = None
                except orda.Error as e:
                    raised = type(e).__name__
                self.assertEqual(raised, v["raises"])


class LostWrites(unittest.TestCase):
    def test_a_lost_write_is_reported_and_sent_once(self):
        with subprocess.Popen([sys.executable, os.path.join(HERE, "spec", "drop.py")], text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as server:
            try:
                url = "http://127.0.0.1:" + server.stdout.readline().strip()
                for write in (lambda db: db.call("write", 1), lambda db: db.logout(),
                              lambda db: db.upload(io.BytesIO(b"data"))):
                    with orda.connect(url) as db:
                        db.catalog                  # leaves a connection open, which the server then drops
                        with self.assertRaises(orda.NetworkError):
                            write(db)
            finally:
                server.kill()
            self.assertEqual(server.stderr.read().count("POST "), 3)


class Live(unittest.TestCase):
    legacy = False

    def setUp(self):
        self.server, self.store = mock4d.serve(legacy=self.legacy)
        self.url = "http://127.0.0.1:%d" % self.server.server_port
        self.db = orda.connect(self.url, credentials=LOGIN)

    def tearDown(self):
        self.db.close()
        self.server.shutdown()
        self.server.server_close()

    def test_paging_uses_and_releases_one_entity_set(self):
        st = self.db.prepare("Employee", "salary > :min", columns="ID, lastName, employer.name, hired",
                             order="salary desc", page=10)
        rows = st.execute({"min": 2000}).fetchall()
        self.assertEqual((st.rowcount, len(rows)), (23, 23))
        self.assertEqual(rows[0], {"ID": 25, "lastName": "Smith", "employer.name": "Globex", "hired": dt.date(2020, 2, 25)})
        self.assertEqual([r["ID"] for r in rows], list(range(25, 2, -1)))
        self.assertEqual(self.store.sets, {})

    def test_limit_early_close_and_reexecute(self):
        st = self.db.prepare("Employee", "salary >= :1", order="ID", page=4, limit=10)
        self.assertEqual([r["ID"] for r in st.execute([1000])], list(range(1, 11)))
        with st.execute([20000]) as cur:
            self.assertEqual(cur.fetchone()["ID"], 20)
        self.assertEqual(self.store.sets, {})

    def test_deleted_entities_are_skipped(self):
        st = self.db.query("Employee", order="ID", page=5)
        self.assertEqual(st.fetchone()["ID"], 1)
        del self.store.data["Employee"]["8"]
        self.assertEqual(len(st.fetchall()), 23)

    def test_awkward_values_round_trip(self):
        for name in ("O'Reilly", 'Quote"d', "Élan", "Back\\"):
            self.assertEqual(self.db.query("Employee", "lastName = :1", [name]).fetchone()["lastName"], name)

    def test_at_sign_is_a_wildcard_unless_triple_equals(self):
        self.assertEqual(self.db.query("Employee", "email = :1", ["@"]).rowcount, 25)
        self.assertEqual(self.db.query("Employee", "email === :1", ["@"]).rowcount, 0)
        self.assertEqual(self.db.query("Employee", "email === :1", ["u3@x.org"]).rowcount, 1)

    def test_dates_and_null_in_filters(self):
        self.assertEqual(self.db.query("Employee", "hired = :d", {"d": dt.date(2020, 2, 7)}).fetchone()["ID"], 7)
        self.assertEqual(self.db.query("Employee", "salary = null").rowcount, 0)
        self.assertEqual(self.db.query("Employee", "salary != null").rowcount, 25)

    def test_relations(self):
        row = self.db.get("Employee", 1)
        self.assertEqual((row["employer"].dataclass, row["employer"].key), ("Company", "2"))
        self.assertEqual(self.db.get("Employee", 1, "employer.*")["employer"]["name"], "Globex")
        self.assertEqual(len(self.db.get("Company", 1, "staff.lastName")["staff.lastName"]), 12)
        self.assertEqual(self.db.get("Company", 1, "staff.hired")["staff.hired"][0], dt.date(2020, 2, 2))
        self.assertIsInstance(self.db.get("Company", 1)["staff"], orda.Deferred)

    def test_write_cycle(self):
        row = self.db.insert("Employee", {"lastName": "New", "hired": dt.date(2026, 12, 26),
                                          "employer": orda.Ref("Company", "1")})
        self.assertEqual(row["hired"], dt.date(2026, 12, 26))
        self.assertEqual(self.store.data["Employee"][row.key]["employer"], "1")
        newer = self.db.update(row, {"lastName": "Newer"})
        with self.assertRaises(orda.StaleEntityError):
            self.db.update(row, {"lastName": "Lost"})
        self.db.delete(newer)
        self.assertNotIn(row.key, self.store.data["Employee"])
        with self.assertRaises(orda.InterfaceError):
            self.db.insert("Employee", {"nope": 1})

    def test_atomic_batch_rolls_back(self):
        a, b = self.db.get("Employee", 1), self.db.get("Employee", 2)
        self.db.save_many("Employee", [(a, {"salary": 1}), {"lastName": "Extra"}])
        a = self.db.get("Employee", 1)
        self.db.delete(b)
        with self.assertRaises(orda.ServerError):
            self.db.save_many("Employee", [(a, {"salary": 99}), (b, {"salary": 99})])
        self.assertEqual(self.store.data["Employee"]["1"]["salary"], 1)
        with self.assertRaises(orda.NotSupportedError):
            self.db.begin()

    def test_delete_where(self):
        self.db.delete_where("Employee", "salary > :1", [20000])
        self.assertEqual(len(self.store.data["Employee"]), 20)
        with self.assertRaises(orda.InterfaceError):
            self.db.delete_where("Employee", " ")

    def test_aggregates_and_functions(self):
        self.assertEqual(self.db.compute("Employee", "salary", "sum", "salary <= :1", [3000]), 6000)
        self.assertEqual(self.db.distinct("Company", "name"), ["Acme", "Globex"])
        self.assertEqual(self.db.call("Employee.headcount"), 25)
        row = self.db.get("Employee", 3)
        self.assertEqual(self.db.call("describe", on=row), "Employee 3")
        self.assertEqual(self.db.call("echo", 1, row), [1, {"__DATACLASS": "Employee", "__ENTITY": True, "__KEY": "3"}])

    def test_upload_and_fetch(self):
        row = self.db.update(self.db.get("Employee", 1), {"photo": self.db.upload(b"\x89PNG\x00\xff", image=True)})
        self.assertEqual(self.db.fetch_deferred(row["photo"]), b"\x89PNG\x00\xff")

    def test_locks_between_sessions(self):
        with orda.connect(self.url, credentials=LOGIN) as other:
            row = self.db.get("Employee", 1)
            self.db.lock(row)
            with self.assertRaises(orda.LockedError):
                other.update(other.get("Employee", 1), {"salary": 5})
            self.store.sessions.clear()              # the server drops the session and so the lock
            with self.assertRaises(orda.AuthError):
                self.db.get("Employee", 1)

    def seats(self):
        return sum(self.store.sessions.values())

    def test_sessions(self):
        with tempfile.TemporaryDirectory() as d:
            keep = orda.FileSession(os.path.join(d, "s"))
            for _ in range(5):                       # five "requests", one seat besides self.db
                with orda.connect(self.url, credentials=LOGIN, session=keep) as db:
                    db.get("Employee", 1)
            self.assertEqual(self.seats(), 2)
            with self.assertRaises(orda.NoLicenseError):
                orda.connect(self.url, credentials=LOGIN)
            self.store.sessions.clear()              # expiry: logs in again by itself
            with orda.connect(self.url, credentials=LOGIN, session=keep) as db:
                self.assertEqual(db.get("Employee", 1)["ID"], 1)
                db.logout()
            self.assertEqual(self.session_files(d), [])

    @staticmethod
    def session_files(d):
        return [f for f in os.listdir(d) if len(f) == 34]       # "s." + 32 hex digits

    def test_saved_session_belongs_to_one_login(self):
        with tempfile.TemporaryDirectory() as d:
            keep = orda.FileSession(os.path.join(d, "s"))
            def read(url=self.url, **credentials):
                with orda.connect(url, credentials=credentials, session=keep) as db:
                    return db.get("Employee", 1)["ID"]
            self.assertEqual(read(**LOGIN), 1)
            with self.assertRaises(orda.AuthError):
                read(name="Henry", password="wrong")
            self.assertEqual(len(self.session_files(d)), 1)     # the failed login left nothing behind
            self.store.seats = 3
            self.assertEqual(read(name="Alice", password="123"), 1)
            self.assertEqual((len(self.session_files(d)), self.seats()), (2, 3))
            self.assertEqual(read(**LOGIN), 1)                  # Henry's session was not disturbed
            self.assertEqual(self.seats(), 3)
            self.assertEqual(os.stat(os.path.join(d, self.session_files(d)[0])).st_mode & 0o077, 0)

    def test_guest_catalog_read_is_not_mistaken_for_a_login(self):
        with tempfile.TemporaryDirectory() as d:
            db = orda.connect(self.url, credentials=LOGIN, session=orda.FileSession(os.path.join(d, "s")))
            db.catalog
            self.assertEqual(self.session_files(d), [])
            db.get("Employee", 1)
            self.assertEqual(len(self.session_files(d)), 1)
            db.close()

    def test_expired_session_is_replaced_once_for_all_workers(self):
        with tempfile.TemporaryDirectory() as d:
            keep = orda.FileSession(os.path.join(d, "s"))
            workers = [orda.connect(self.url, credentials=LOGIN, session=keep) for _ in range(4)]
            for _ in ("first use", "after expiry"):
                self.store.sessions.clear()
                with ThreadPoolExecutor(4) as pool:
                    self.assertEqual([r["ID"] for r in pool.map(lambda w: w.get("Employee", 1), workers)], [1] * 4)
                self.assertEqual(self.seats(), 1)
            for w in workers:
                w.close()

    def test_selections(self):
        ids = lambda s: [r["ID"] for r in s.rows("ID", page=4)]
        rich = self.db.select("Employee", "salary > :1", [15000], order="ID")
        self.assertEqual((len(rich), ids(rich), ids(rich)), (10, list(range(16, 26)), list(range(16, 26))))
        acme = self.db.select("Employee", "employer.name === :1", ["Acme"])
        self.assertEqual(ids(rich & acme), [16, 18, 20, 22, 24])
        self.assertEqual(ids(rich - acme), [17, 19, 21, 23, 25])
        self.assertEqual(len(rich | acme), 17)
        self.assertTrue(rich.intersects(acme))
        self.assertFalse(rich.intersects(self.db.select("Employee", "salary < 3000")))
        self.assertEqual([r["ID"] for r in rich.order_by("ID desc").rows("ID", limit=3, offset=2, page=2)], [23, 22, 21])
        self.assertEqual(ids(rich.filter("ID <= :max", {"max": 17})), [16, 17])
        self.assertEqual(self.db.call("headcount", on=rich), 10)
        self.assertEqual(self.db.call("echo", rich), [{"__DATASET": rich.id, "__ENTITIES": True}])
        self.db.delete(self.db.get("Employee", 20))
        self.assertEqual((len(rich), len(ids(rich)), len(rich.clean())), (10, 9, 9))
        held = rich.id
        rich.release()
        self.assertNotIn(held, self.store.sets)
        with self.assertRaises(orda.InterfaceError):
            rich.rows()
        with self.assertRaises(orda.InterfaceError):
            acme & self.db.select("Company")

    def test_explain_and_exact_integers(self):
        out = self.db.explain("Employee", "salary > :1", [1000])
        self.assertEqual(out["path"]["steps"][0]["recordsfounds"], 24)
        self.assertIsNotNone(out["plan"])
        row = self.db.update(self.db.get("Employee", 1), {"badge": 9223372036854775807})
        self.assertEqual(row["badge"], 9223372036854775807)
        self.assertEqual(self.db.query("Employee", "badge = :1", [9007199254740995]).rowcount, 1)

    def test_streaming(self):
        data = os.urandom(300000)
        source, target = io.BytesIO(b"skip" + data), io.BytesIO()
        source.seek(4)
        self.store.sessions.clear()                  # so the upload is refused once, then sent again whole
        row = self.db.get("Employee", 1)
        self.store.sessions.clear()
        ref = self.db.upload(source, image=True)
        self.assertIsNone(self.db.fetch_deferred(self.db.update(row, {"photo": ref})["photo"], to=target))
        self.assertEqual(target.getvalue(), data)
        with self.assertRaises(orda.ServerError):
            self.db.fetch_deferred(orda.Deferred("/rest/Employee(999)/photo"), to=target)
        self.assertEqual(len(target.getvalue()), len(data))     # an error page is never written to the file

    def test_bad_password_surfaces_on_first_read(self):
        db = orda.connect(self.url, credentials={"name": "x", "password": "no"})
        self.assertEqual(db.login_result, "Wrong password")
        with self.assertRaises(orda.AuthError):
            db.get("Employee", 1)
        db.close()


class LiveLegacy(Live):
    legacy = True

if __name__ == "__main__":
    unittest.main()
