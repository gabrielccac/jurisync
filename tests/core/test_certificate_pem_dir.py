"""Where the temporary PEM pair of a mutual-TLS handshake is written, and that it does not outlive the block."""

import os
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from jurisync.core import certificate

PAIR = ("cert.pem", "key.pem")


def write_pair(directory, *_):
    for name in PAIR:
        (Path(directory) / name).write_bytes(b"conteudo-ficticio")
    return tuple(str(Path(directory) / name) for name in PAIR)


class PemDirectoryTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(directory.cleanup)
        self.memory = Path(directory.name) / "run"
        self.memory.mkdir()
        patcher = mock.patch.object(certificate, "write_pem", write_pair)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_pair_goes_to_the_services_runtime_directory_and_is_removed(self):
        with mock.patch.dict(os.environ, {"RUNTIME_DIRECTORY": f"{self.memory}{os.pathsep}/run/outro"}):
            with certificate.client_certificate(None, None, []) as (cert, key):
                folder = Path(key).parent
                self.assertEqual(folder.parent, self.memory)
                self.assertEqual(Path(cert).parent, folder)
                self.assertTrue(Path(key).is_file())
                if sys.platform != "win32":
                    self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
            self.assertFalse(folder.exists())
            self.assertEqual(list(self.memory.iterdir()), [])

    def test_the_pair_is_removed_when_the_handshake_fails(self):
        with mock.patch.dict(os.environ, {"RUNTIME_DIRECTORY": str(self.memory)}):
            with self.assertRaises(ConnectionError), certificate.client_certificate(None, None, []):
                raise ConnectionError("handshake recusado")
        self.assertEqual(list(self.memory.iterdir()), [])

    def test_a_runtime_directory_that_is_not_there_is_skipped(self):
        with mock.patch.dict(os.environ, {"RUNTIME_DIRECTORY": str(self.memory / "ausente")}):
            self.assertNotEqual(certificate.pem_root(), str(self.memory / "ausente"))

    @unittest.skipUnless(os.path.isdir("/dev/shm") and os.access("/dev/shm", os.W_OK), "needs /dev/shm (Linux)")
    def test_without_a_runtime_directory_linux_uses_dev_shm(self):
        with mock.patch.dict(os.environ, {"RUNTIME_DIRECTORY": ""}):
            self.assertEqual(certificate.pem_root(), "/dev/shm")
            with certificate.client_certificate(None, None, []) as (_, key):
                self.assertEqual(Path(key).parent.parent, Path("/dev/shm"))
                folder = Path(key).parent
            self.assertFalse(folder.exists())

    @unittest.skipIf(os.path.isdir("/dev/shm"), "a machine without tmpfs (Windows, macOS)")
    def test_without_tmpfs_the_pair_goes_to_the_temporary_directory(self):
        with mock.patch.dict(os.environ, {"RUNTIME_DIRECTORY": ""}):
            self.assertIsNone(certificate.pem_root())
            with certificate.client_certificate(None, None, []) as (_, key):
                self.assertEqual(Path(key).parent.parent.resolve(), Path(tempfile.gettempdir()).resolve())


class StalePemTest(unittest.TestCase):
    """Without tmpfs (Windows), a PEM folder a killed process left in the temporary directory goes at the next A1 load."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        for patcher in (
            mock.patch.object(certificate, "pem_root", lambda: None),
            mock.patch.object(tempfile, "gettempdir", lambda: str(self.root)),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def folder(self, name, age):
        folder = self.root / name
        folder.mkdir()
        (folder / "key.pem").write_bytes(b"conteudo-ficticio")
        moment = time.time() - age
        os.utime(folder, (moment, moment))
        return folder

    def test_only_old_pem_folders_go(self):
        old = self.folder("jurisync-mtls-antiga", certificate.STALE_PEM_SECONDS + 60)
        recent = self.folder("jurisync-mtls-em-uso", 30)
        other = self.folder("outra-coisa", certificate.STALE_PEM_SECONDS + 60)
        certificate.remove_stale_pems()
        self.assertFalse(old.exists())
        self.assertTrue(recent.exists())
        self.assertTrue(other.exists())

    def test_loading_an_a1_cleans_up_first(self):
        old = self.folder("jurisync-mtls-antiga", certificate.STALE_PEM_SECONDS + 60)
        with self.assertRaises(ValueError):  # not a .p12: the clean-up ran before the file was read
            certificate.load_a1(str(self.folder("nao-e-um-p12", 0) / "key.pem"), "pin-ficticio")
        self.assertFalse(old.exists())

    def test_nothing_is_touched_under_tmpfs(self):
        old = self.folder("jurisync-mtls-antiga", certificate.STALE_PEM_SECONDS + 60)
        with mock.patch.object(certificate, "pem_root", lambda: str(self.root)):
            certificate.remove_stale_pems()
        self.assertTrue(old.exists())


class ServiceUnitTest(unittest.TestCase):
    def test_the_unit_gives_the_service_a_private_runtime_directory(self):
        unit = (Path(__file__).parents[2] / "deploy" / "systemd" / "jurisync-hosted.service").read_text("utf-8")
        lines = [line.strip() for line in unit.splitlines()]
        self.assertIn("RuntimeDirectory=jurisync", lines)
        self.assertIn("RuntimeDirectoryMode=0700", lines)
