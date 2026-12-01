"""The store's read connections and the monitor's counts: lookups never wait for the writer or for a report, and the
numbers SQLite adds up are the ones the rows give."""

import random
import sqlite3
import tempfile
import threading
import time
import unittest
import unittest.mock
from pathlib import Path
from types import SimpleNamespace

from jurisync.hosted.monitor import Monitor, rolled
from jurisync.hosted.store import Store

SYSTEMS = {"pje": ("trf1-1g", "trf5-1g", ""), "eproc": ("trf4-1g", ""), "advbox": ("",)}


def summary(rows):
    """The numbers of some call rows, worked out row by row (what the monitor did before SQLite counted them)."""
    durations = sorted(row["duration_ms"] for row in rows)
    place = lambda share: durations[min(len(durations) - 1, int(len(durations) * share))]  # noqa: E731
    return {
        "chamadas": len(rows),
        "erros": sum(not row["ok"] for row in rows),
        "ocupadas": 0,
        "mediana_ms": place(0.5),
        "p95_ms": place(0.95),
        "ultima": max(row["at"] for row in rows),
    }


def grouped(rows, *columns):
    groups = {}
    for row in rows:
        groups.setdefault(tuple(row[column] for column in columns), []).append(row)
    return {key: summary(members) for key, members in groups.items() if any(key)}


class StoreCase(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.store = Store(Path(self.directory.name) / "store.sqlite")
        self.addCleanup(self.store.close)


class ConnectionTest(StoreCase):
    def test_commits_wait_for_the_wal_checkpoint_not_for_the_disk(self):
        self.assertEqual(self.store._run("pragma journal_mode")[0][0], "wal")
        self.assertEqual(self.store._run("pragma synchronous")[0][0], 1)  # normal

    def test_a_read_sees_what_was_just_written_and_cannot_write(self):
        self.store.add_tenant("office-a", "A", connectors=["pje", "eproc"])
        self.assertEqual(self.store.tenant("office-a")["connectors"], ["pje", "eproc"])
        self.assertEqual([office["id"] for office in self.store.tenants()], ["office-a"])
        for read in (self.store._read, self.store._report):
            with self.assertRaises(sqlite3.OperationalError):
                read("delete from tenants")
        self.assertIsNotNone(self.store.tenant("office-a"))

    def test_a_lookup_waits_neither_for_the_writer_nor_for_a_report(self):
        self.store.add_tenant("office-a", "A")
        self.store.add_user("u@a.test", "office-a", "senha-bem-longa")
        self.store.save_token(
            "token-ficticio",
            kind="access",
            client_id="c",
            tenant="office-a",
            subject="u@a.test",
            scopes=["jurisync"],
            resource=None,
            expires=int(time.time()) + 60,
            pair="p",
        )
        found = []

        def lookups():
            found.append(self.store.tenant("office-a")["id"])
            found.append(self.store.token("token-ficticio", "access")["tenant"])

        with self.store._lock, self.store._report_lock:  # a call being logged and a 90-day report under way
            thread = threading.Thread(target=lookups)
            thread.start()
            thread.join(5)
            self.assertEqual(found, ["office-a", "office-a"])


class CountsTest(StoreCase):
    def setUp(self):
        super().setUp()
        chance = random.Random(40)
        self.now = int(time.time())
        self.rows = []
        for _ in range(600):
            connector = chance.choice(list(SYSTEMS))
            failed = chance.random() < 0.2
            self.rows.append(
                {
                    "at": self.now - chance.randrange(3 * 24 * 3600),
                    "tenant": chance.choice(["office-a", "office-b", "office-c"]),
                    "user": chance.choice(["ana@x.test", "rui@x.test"]),
                    "connector": connector,
                    "tool": f"{connector}_{chance.choice(['get_process', 'list_intimacoes'])}",
                    "ok": int(not failed),
                    "error": chance.choice(["ToolResult", "LoginRejected"]) if failed else "",
                    "duration_ms": chance.choice([chance.randrange(40, 900), 5000, 120]),
                    "portal": chance.choice(SYSTEMS[connector]),
                    "reason": chance.choice(["otp_refused", ""]) if failed else "",
                }
            )
        with self.store._lock:
            self.store._db.executemany(
                "insert into calls (at, tenant, user, connector, tool, ok, error, duration_ms, portal, reason) "
                "values (:at, :tenant, :user, :connector, :tool, :ok, :error, :duration_ms, :portal, :reason)",
                self.rows,
            )
        self.monitor = Monitor(self.store, None, tuple(SYSTEMS), "https://mcp.test", lambda name: ())

    def since(self, hours):
        return [row for row in self.rows if row["at"] >= self.now - hours * 3600]

    def usage(self, **query):
        with unittest.mock.patch.object(self.monitor, "_clock", return_value=self.now):
            return self.monitor.usage(SimpleNamespace(query_params={key: str(value) for key, value in query.items()}))

    def test_every_grouping_gives_the_numbers_of_its_rows(self):
        rows = self.since(48)
        usage = self.usage(hours=48)
        self.assertEqual(usage["total"], summary(rows))
        for name, columns, picked in (
            ("por_escritorio", ("tenant",), rows),
            ("por_sistema", ("tenant", "connector"), rows),
            ("por_portal", ("tenant", "portal"), [row for row in rows if row["portal"]]),
            ("por_ferramenta", ("tool",), rows),
            ("por_usuario", ("tenant", "user"), rows),
        ):
            listed = {tuple(item[column] for column in columns): item for item in usage[name]}
            expected = grouped(picked, *columns)
            self.assertEqual(set(listed), set(expected), name)
            for key, numbers in expected.items():
                self.assertEqual(listed[key], {**dict(zip(columns, key, strict=True)), **numbers}, (name, key))
            counts = [item["chamadas"] for item in usage[name]]
            self.assertEqual(counts, sorted(counts, reverse=True), name)

    def test_one_office_and_the_causes_of_its_errors(self):
        rows = [row for row in self.since(72) if row["tenant"] == "office-b"]
        usage = self.usage(hours=72, office="office-b")
        self.assertEqual(usage["total"], summary(rows))
        self.assertEqual({item["tenant"] for item in usage["por_escritorio"]}, {"office-b"})
        causes = {}
        for row in rows:
            if not row["ok"]:
                causes[row["reason"] or row["error"]] = causes.get(row["reason"] or row["error"], 0) + 1
        self.assertEqual(usage["erros"], causes)
        self.assertEqual(list(usage["erros"].values()), sorted(causes.values(), reverse=True))
        self.assertIsNone(self.usage(office="office-z")["total"])
        self.assertEqual(self.usage(office="office-z")["por_ferramenta"], [])

    def test_logins_are_counted_by_result(self):
        for reason in ("", "", "captcha", "otp_refused", "captcha", ""):
            self.store.log_login("office-a", "trf1-1g", reason, 800)
        self.store.log_login("office-b", "trf1-1g", "blocked", 800)
        self.assertEqual(self.usage()["logins"], {"ok": 3, "captcha": 2, "blocked": 1, "otp_refused": 1})
        self.assertEqual(self.usage(office="office-b")["logins"], {"blocked": 1})

    def test_the_status_counts_the_last_day_per_system(self):
        rows = self.since(24)
        with unittest.mock.patch.object(self.monitor, "_clock", return_value=self.now):
            status = self.monitor.status()
        self.assertEqual(status["chamadas_24h"], summary(rows))
        for system in status["sistemas"]:
            own = [row for row in rows if row["connector"] == system["sistema"]]
            self.assertEqual(system["ultimas_24h"], summary(own) if own else None)

    def test_a_busy_call_is_counted_apart_and_never_as_the_portals(self):
        rows = self.since(48)
        last = {(row["tenant"], row["portal"]): row for row in self.store.last_portal_calls()}
        for _ in range(2):
            self.store.log_call(
                "office-a", "ana@x.test", "pje", "pje_get_process", "Busy", 20000, "trf1-1g", "", "busy"
            )
        usage = self.usage(hours=48)
        self.assertEqual(usage["total"], {**summary(rows), "ocupadas": 2, "ultima": usage["total"]["ultima"]})
        self.assertGreaterEqual(usage["total"]["ultima"], summary(rows)["ultima"])
        portal = next(
            item for item in usage["por_portal"] if (item["tenant"], item["portal"]) == ("office-a", "trf1-1g")
        )
        expected = summary([row for row in rows if (row["tenant"], row["portal"]) == ("office-a", "trf1-1g")])
        self.assertEqual(
            {**portal, "ultima": expected["ultima"]},
            {"tenant": "office-a", "portal": "trf1-1g", **expected, "ocupadas": 2},
        )
        self.assertNotIn("Busy", self.usage(hours=48)["erros"])
        self.assertEqual({(row["tenant"], row["portal"]): row for row in self.store.last_portal_calls()}, last)
        self.store.log_call("office-z", "u@x.test", "pje", "pje_get_process", "Busy", 20000, "trf1-1g", "", "busy")
        (only,) = self.usage(office="office-z")["por_escritorio"]
        self.assertEqual((only["chamadas"], only["erros"], only["ocupadas"], only["mediana_ms"]), (0, 0, 1, None))

    def test_groups_without_a_name_are_left_out(self):
        groups = self.store.call_groups(0)
        self.assertEqual(sum(group["chamadas"] for group in groups), len(self.rows))
        self.assertNotIn("", [item["portal"] for item in rolled(groups, "portal")])
        self.assertEqual(rolled([], "tenant"), [])
        self.assertEqual(rolled([]), [])
