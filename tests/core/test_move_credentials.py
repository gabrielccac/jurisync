"""Migration of a checkout whose office logins were in the root .env (JURI-42): warnings, check-customer and
``jurisync-setup mover-credenciais``. Fictitious values only."""

import logging
import os
from unittest import mock

import pytest

from jurisync import customers
from jurisync.core import credentials, errors
from jurisync.core.session_pool import MissingLogin
from jurisync.install import setup

PORTALS = (
    '[trf1-1g]\nmethod = "password_totp"\n'
    'secrets = ["PJE_1G_USERNAME", "PJE_1G_PASSWORD", "PJE_1G_2FA_DATA|PJE_1G_2FA_QR"]\n'
    '[env]\nsecrets = ["ADVBOX_EMAIL"]\n'
)
ROOT_ENV = (
    "JURISYNC_CUSTOMER=acme\n"
    "# comentário\n"
    "PJE_1G_USERNAME=000.000.001-91\n"
    'PJE_1G_PASSWORD="Fict1cia 123"\n'
    "export ADVBOX_EMAIL=ficticia@example.test\n"
    "OUTRO_PORTAL_PASSWORD=Outra-Fict1cia\n"
    "JURISYNC_CHROME_PATH=/maquina/chrome\n"
)
VALUES = ("000.000.001-91", "Fict1cia 123", "ficticia@example.test", "Outra-Fict1cia")


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    """A checkout (pyproject.toml) with customers/acme and a root .env that still holds acme's logins."""
    keep = {name: os.environ[name] for name in ("PATH", "HOME", "USERPROFILE", "SYSTEMROOT") if name in os.environ}
    (tmp_path / "pyproject.toml").write_text("", encoding="utf-8")
    (tmp_path / "customers" / "acme").mkdir(parents=True)
    (tmp_path / "customers" / "acme" / "portals.toml").write_text(PORTALS, encoding="utf-8")
    (tmp_path / ".env").write_text(ROOT_ENV, encoding="utf-8")
    monkeypatch.setattr("jurisync.paths.REPO_ROOT", tmp_path)
    monkeypatch.setattr(customers, "REPO_ROOT", tmp_path)
    monkeypatch.setattr("jurisync.paths.USER_ENV_FILE", tmp_path / "no-user.env")
    monkeypatch.setattr(credentials, "ignored_shared", ("", ()))
    env = {**keep, "JURISYNC_CUSTOMERS_DIR": str(tmp_path / "customers"), "JURISYNC_ENV_FILE": str(tmp_path / ".env")}
    with mock.patch.dict(os.environ, env, clear=True):
        yield tmp_path


def test_the_loader_names_the_ignored_credentials_and_the_command(checkout, caplog):
    with caplog.at_level(logging.WARNING, logger="jurisync.customers"):
        customers.load_env_file()
    assert "PJE_1G_PASSWORD" not in os.environ
    assert credentials.ignored_shared == ("acme", ("ADVBOX_EMAIL", "PJE_1G_PASSWORD", "PJE_1G_USERNAME"))
    assert "jurisync-setup mover-credenciais acme" in caplog.text
    assert "OUTRO_PORTAL_PASSWORD" not in caplog.text  # not acme's: not offered
    for value in VALUES:
        assert value not in caplog.text


def test_a_missing_login_says_where_its_values_are(checkout):
    customers.load_env_file()
    problem = errors.describe(MissingLogin("Set PJE_1G_USERNAME"))
    assert problem.code == "login_missing"
    assert "PJE_1G_PASSWORD, PJE_1G_USERNAME" in problem.next_step
    assert "jurisync-setup mover-credenciais acme" in problem.next_step
    for value in VALUES:
        assert value not in problem.next_step
    with credentials.scope("t1", {}):  # hosted: never about a local file
        assert "mover-credenciais" not in errors.describe(MissingLogin("x")).next_step


def test_check_customer_reports_it_with_names_only(checkout):
    lines = []
    assert setup.main(["check-customer", "acme"], say=lines.append) == 1
    text = "\n".join(lines)
    assert "ADVBOX_EMAIL, PJE_1G_PASSWORD, PJE_1G_USERNAME" in text
    assert "jurisync-setup mover-credenciais acme --arquivo" in text
    for value in VALUES:
        assert value not in text


def test_moving_is_backed_up_quiet_and_idempotent(checkout):
    root, own = checkout / ".env", checkout / "customers" / "acme" / ".env"
    lines, stamps = [], iter(["20261130-180000", "20261130-180100"])
    assert setup.move_credentials_main(["acme"], say=lines.append, clock=lambda _format: next(stamps)) == 0
    assert own.read_text(encoding="utf-8").splitlines() == [
        "PJE_1G_USERNAME=000.000.001-91",
        'PJE_1G_PASSWORD="Fict1cia 123"',
        "export ADVBOX_EMAIL=ficticia@example.test",
    ]
    assert root.read_text(encoding="utf-8").splitlines() == [
        "JURISYNC_CUSTOMER=acme",
        "# comentário",
        "OUTRO_PORTAL_PASSWORD=Outra-Fict1cia",
        "JURISYNC_CHROME_PATH=/maquina/chrome",
    ]
    assert (checkout / ".env.bak-20261130-180000").read_text(encoding="utf-8") == ROOT_ENV
    assert not (checkout / "customers" / "acme" / ".env.bak-20261130-180000").exists()  # there was no own file
    for value in VALUES:
        assert value not in "\n".join(lines)
    # Now the office reads them, and nothing is left to report or move.
    customers.load_env_file()
    assert os.environ["PJE_1G_PASSWORD"] == "Fict1cia 123"
    assert customers.migration_notes("acme") == []
    lines.clear()
    assert setup.move_credentials_main(["acme"], say=lines.append, clock=lambda _format: next(stamps)) == 0
    assert lines == ["Nada a mover."]
    assert not (checkout / ".env.bak-20261130-180100").exists()


def test_backups_are_byte_for_byte_and_rewrites_keep_the_line_endings(checkout):
    # On Windows a text-mode write turned LF into CRLF: the backup was not the file it saved.
    root, own = checkout / ".env", checkout / "customers" / "acme" / ".env"
    original = ROOT_ENV.replace("\n", "\r\n").encode("utf-8")
    root.write_bytes(original)
    own.write_bytes(b"ADVBOX_DEVICE_ID=ficticio\n")
    assert setup.move_credentials_main(["acme"], say=lambda _line: None, clock=lambda _format: "s") == 0
    assert (checkout / ".env.bak-s").read_bytes() == original
    assert (checkout / "customers" / "acme" / ".env.bak-s").read_bytes() == b"ADVBOX_DEVICE_ID=ficticio\n"
    assert root.read_bytes() == (
        b"JURISYNC_CUSTOMER=acme\r\n# coment\xc3\xa1rio\r\nOUTRO_PORTAL_PASSWORD=Outra-Fict1cia\r\n"
        b"JURISYNC_CHROME_PATH=/maquina/chrome\r\n"
    )
    assert own.read_bytes() == (
        b"ADVBOX_DEVICE_ID=ficticio\nPJE_1G_USERNAME=000.000.001-91\n"
        b'PJE_1G_PASSWORD="Fict1cia 123"\nexport ADVBOX_EMAIL=ficticia@example.test\n'
    )


def test_an_empty_variable_in_the_shared_file_is_not_reported(checkout, caplog):
    (checkout / ".env").write_text(
        "JURISYNC_CUSTOMER=acme\nPJE_1G_USERNAME=000.000.001-91\nPJE_1G_PASSWORD=\nPJE_1G_2FA_DATA=\n", encoding="utf-8"
    )
    with caplog.at_level(logging.WARNING, logger="jurisync.customers"):
        customers.load_env_file()
    assert credentials.ignored_shared == ("acme", ("PJE_1G_USERNAME",))
    assert "PJE_1G_PASSWORD" not in caplog.text and "PJE_1G_2FA_DATA" not in caplog.text
    (note,) = customers.migration_notes("acme")
    assert "define PJE_1G_USERNAME," in note and "PJE_1G_PASSWORD" not in note
    (checkout / ".env").write_text("JURISYNC_CUSTOMER=acme\nPJE_1G_PASSWORD=\n", encoding="utf-8")
    customers.load_env_file()
    assert credentials.ignored_shared == ("acme", ())
    assert customers.migration_notes("acme") == []


def test_a_value_the_office_already_has_wins_and_the_other_stays(checkout):
    own = checkout / "customers" / "acme" / ".env"
    own.write_text("PJE_1G_USERNAME=000.000.001-91\nPJE_1G_PASSWORD=Propria-Fict1cia\n", encoding="utf-8")
    lines = []
    assert setup.move_credentials_main(["acme"], say=lines.append, clock=lambda _format: "s") == 0
    assert own.read_text(encoding="utf-8").splitlines() == [
        "PJE_1G_USERNAME=000.000.001-91",
        "PJE_1G_PASSWORD=Propria-Fict1cia",
        "export ADVBOX_EMAIL=ficticia@example.test",
    ]
    root = (checkout / ".env").read_text(encoding="utf-8")
    assert 'PJE_1G_PASSWORD="Fict1cia 123"' in root and "PJE_1G_USERNAME" not in root
    assert (checkout / "customers" / "acme" / ".env.bak-s").is_file()
    assert any("Ficam em" in line and "PJE_1G_PASSWORD" in line for line in lines)


def test_an_alternative_name_the_office_already_sets_is_a_conflict(checkout):
    # Review of the delta: TRF1_1G_PASSWORD is the current name of PJE_1G_PASSWORD; moving it in would replace the
    # office's value, since the portal reads the current name first.
    from jurisync import portals

    own = checkout / "customers" / "acme" / ".env"
    own.write_text("PJE_1G_PASSWORD=do-escritorio\nPJE_1G_2FA_QR=/ficticio/qr.png\n", encoding="utf-8")
    (checkout / ".env").write_text(
        "JURISYNC_CUSTOMER=acme\nTRF1_1G_PASSWORD=do-shared\nTRF1_1G_2FA_DATA=otpauth://ficticio\n"
        "TRF1_1G_USERNAME=000.000.001-91\nPJE_1G_USERNAME=000.000.001-91\n",
        encoding="utf-8",
    )
    lines = []
    assert setup.move_credentials_main(["acme"], say=lines.append, clock=lambda _format: "s") == 0
    assert any("Ficam em" in line and "TRF1_1G_PASSWORD, TRF1_1G_2FA_DATA" in line for line in lines)
    assert own.read_text(encoding="utf-8").splitlines() == [
        "PJE_1G_PASSWORD=do-escritorio",
        "PJE_1G_2FA_QR=/ficticio/qr.png",
        "TRF1_1G_USERNAME=000.000.001-91",
        "PJE_1G_USERNAME=000.000.001-91",
    ]
    customers.load_env_file()
    assert portals.get("trf1-1g").env("PASSWORD") == "do-escritorio"


@pytest.mark.parametrize("owner", ["", "JURISYNC_CUSTOMER=outro\n"])
def test_a_file_not_marked_as_the_offices_is_moved_only_when_confirmed(checkout, owner):
    root = checkout / ".env"
    root.write_text(owner + ROOT_ENV.split("\n", 1)[1], encoding="utf-8")
    with pytest.raises(ValueError, match="--sao-deste-escritorio"):
        setup.move_credentials_main(["acme"], say=lambda _line: None)
    assert setup.main(["mover-credenciais", "acme"], say=lambda _line: None) == 2
    assert not (checkout / "customers" / "acme" / ".env").exists()
    assert setup.move_credentials_main(["acme", "--sao-deste-escritorio"], say=lambda _line: None) == 0
    assert "PJE_1G_PASSWORD" in (checkout / "customers" / "acme" / ".env").read_text(encoding="utf-8")


def test_an_installed_offices_user_file_is_unchanged(checkout, tmp_path_factory):
    # The bundle's ~/.config/jurisync/.env, outside any checkout, names the office: it stays the office's whole file.
    user = tmp_path_factory.mktemp("home") / ".env"
    user.write_text(ROOT_ENV, encoding="utf-8")
    os.environ["JURISYNC_ENV_FILE"] = str(user)
    (checkout / ".env").unlink()
    customers.load_env_file()
    assert os.environ["PJE_1G_PASSWORD"] == "Fict1cia 123"
    assert os.environ["OUTRO_PORTAL_PASSWORD"] == "Outra-Fict1cia"
    assert credentials.ignored_shared == ("acme", ())
    assert customers.migration_notes("acme") == []
    lines = []
    assert setup.move_credentials_main(["acme"], say=lines.append) == 0
    assert "Nada a mover" in lines[-1]
    assert user.read_text(encoding="utf-8") == ROOT_ENV
