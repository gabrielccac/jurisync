"""The vault's read-modify-write is exclusive across processes: the server and ``jurisync-admin`` share the files."""

import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from jurisync.core.file_lock import LockBusy
from jurisync.hosted import cli
from jurisync.hosted.vault import Vault, generate_key, load_key

TENANT = "office-a"
# Another process: takes the entry's lock, says so, and on a line from the parent adds its own value and lets go.
OTHER_PROCESS = """
import sys
from jurisync.hosted.vault import Vault, load_key

vault = Vault(sys.argv[1], load_key(sys.argv[2]))
with vault.locked("office-a"):
    print("held", flush=True)
    sys.stdin.readline()
    values, files = vault.get("office-a")
    values["FROM_OTHER_PROCESS"] = "valor-ficticio-b"
    vault.put("office-a", values, files)
"""


class VaultLockTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(directory.cleanup)
        self.root, self.key = Path(directory.name) / "vault", generate_key()
        self.vault = Vault(self.root, load_key(self.key))
        self.vault.put(TENANT, {"KEPT": "valor-ficticio-a"}, {"PJE_A1_P12": b"arquivo-ficticio"})

    def other_process(self):
        process = subprocess.Popen(
            [sys.executable, "-c", OTHER_PROCESS, str(self.root), self.key],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(process.wait, 10)
        self.addCleanup(process.stdout.close)
        self.addCleanup(lambda: process.stdin.closed or process.stdin.close())
        self.assertEqual(process.stdout.readline().strip(), "held")
        return process

    def release(self, process):
        process.stdin.write("\n")
        process.stdin.close()
        self.assertEqual(process.wait(10), 0)

    def test_an_update_waits_for_another_process_and_neither_write_is_lost(self):
        process = self.other_process()
        done = threading.Event()

        def update():
            self.vault.update(TENANT, "ADVBOX_DEVICE_ID", "aparelho-ficticio")
            done.set()

        thread = threading.Thread(target=update)
        thread.start()
        self.assertFalse(done.wait(0.6), "the update did not wait for the other process's lock")
        self.release(process)
        thread.join(10)
        self.assertTrue(done.is_set())
        values, files = self.vault.get(TENANT)
        self.assertEqual(
            values,
            {
                "KEPT": "valor-ficticio-a",
                "FROM_OTHER_PROCESS": "valor-ficticio-b",
                "ADVBOX_DEVICE_ID": "aparelho-ficticio",
            },
        )
        self.assertEqual(files, {"PJE_A1_P12": b"arquivo-ficticio"})

    def test_an_update_gives_up_with_a_clear_error_when_the_lock_never_frees(self):
        process = self.other_process()
        with mock.patch("jurisync.hosted.vault.LOCK_WAIT", 0.3), self.assertRaises(LockBusy) as busy:
            self.vault.update(TENANT, "ADVBOX_DEVICE_ID", "aparelho-ficticio")
        self.assertNotIn("ficticio", str(busy.exception))
        self.release(process)
        self.assertNotIn("ADVBOX_DEVICE_ID", self.vault.get(TENANT)[0])

    def test_reads_and_other_offices_do_not_wait(self):
        process = self.other_process()
        self.assertEqual(self.vault.get(TENANT)[0], {"KEPT": "valor-ficticio-a"})
        self.vault.update("office-b", "NAME", "valor-ficticio-c")
        self.assertEqual(self.vault.get("office-b")[0], {"NAME": "valor-ficticio-c"})
        self.release(process)

    def test_an_import_keeps_what_the_server_renewed_while_its_login_check_ran(self):
        """``import-bundle --check`` reads the vault, logs in for minutes, then writes: the device id the server renewed
        in between must survive, and the bundle's other values must land."""
        self.vault.put(TENANT, {"ADVBOX_DEVICE_ID": "aparelho-antigo", "KEPT": "valor-ficticio-a"})

        def check(_store, _office, _key, _values, _files, _say):
            self.vault.update(TENANT, "ADVBOX_DEVICE_ID", "aparelho-renovado")
            return True

        office = {"id": TENANT, "customer": ""}
        bundle = {"ADVBOX_DEVICE_ID": "aparelho-do-pacote", "ADVBOX_PASSWORD": "senha-ficticia"}
        with (
            mock.patch.object(cli, "run_check", check),
            mock.patch("jurisync.hosted.access.check_targets", return_value=("advbox",)),
            mock.patch.object(cli, "missing_groups", return_value={}),
        ):
            cli.merge(self.vault, office, bundle, {}, lambda _line: None, portal_keys=["advbox"], check=True)
        self.assertEqual(
            self.vault.get(TENANT)[0],
            {"ADVBOX_DEVICE_ID": "aparelho-renovado", "KEPT": "valor-ficticio-a", "ADVBOX_PASSWORD": "senha-ficticia"},
        )
