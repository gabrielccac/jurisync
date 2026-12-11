"""An office opts in to the server signing its Certisign cloud A3 (settings.toml ``[hosted] a3 = "remoteid"``): its
Eproc and PJe A3 portals become hosted, its PIN and certificate reach its vault, and the authorize tool is offered to it
alone. Without the opt-in every A3 portal stays local, as before. Fictitious profiles and values."""

import pytest

from jurisync import customers
from jurisync.connectors.eproc import server as eproc_server
from jurisync.connectors.pje import server as pje_server
from jurisync.core import credentials, remoteid
from jurisync.hosted import access, app, cli, provision
from jurisync.hosted.vault import generate_key
from tests.core.test_remoteid import CODE, FakeRemoteID, _cert, serial

PROFILE = """
[tjsc-1g]
method = "a3_totp"
secrets = ["TJSC_1G_2FA_DATA"]

[trf1-1g]
method = "a3_totp"
secrets = ["PJE_1G_2FA_DATA"]

[env]
set = { PJE_A3_MODULE = "certisign" }
"""
OPT_IN = '[hosted]\na3 = "remoteid"\n'
SECRET = "JBSWY3DPEHPK3PXP"
VALUES = {
    "TJSC_1G_2FA_DATA": SECRET,
    "PJE_1G_2FA_DATA": SECRET,
    "PJE_A3_PIN": "246810",
    "PJE_A3_CERT": "0123456789abcdef",
    "PJE_AUTH": "a3",
}


@pytest.fixture
def office(tmp_path, monkeypatch):
    monkeypatch.setenv("JURISYNC_CUSTOMERS_DIR", str(tmp_path / "customers"))

    def make(settings=OPT_IN, profile=PROFILE, name="nuvem"):
        folder = customers.customer_dir(name)
        folder.mkdir(parents=True)
        (folder / "portals.toml").write_text(profile, encoding="utf-8")
        (folder / "settings.toml").write_text(settings, encoding="utf-8")
        return name

    return make


def test_the_opt_in_is_one_value_of_the_profile(office):
    assert customers.hosted_cloud_a3(office())
    assert not customers.hosted_cloud_a3(office("", name="sem-opcao"))
    with pytest.raises(ValueError, match="remoteid"):
        customers.hosted_cloud_a3(office('[hosted]\na3 = "token"\n', name="errado"))
    assert any("remoteid" in problem for problem in customers.validate("errado"))
    mismatch = office(OPT_IN, PROFILE.replace("certisign", "/usr/lib/libaetpkss.so"), name="fisico")
    assert any('needs [env].set PJE_A3_MODULE = "certisign"' in problem for problem in customers.validate(mismatch))


def test_with_the_opt_in_the_eproc_and_pje_a3_portals_are_planned(office):
    plan = provision.plan_office(office(), VALUES)
    assert plan.portals == ["tjsc-1g", "trf1-1g"]  # the PJe SSO's MD5 challenge goes as a DigestInfo too
    assert plan.skipped == {}
    assert plan.checks == []  # each login needs the app's code: not an unattended check
    assert any("eproc_verify_a3_code" in note and "trf1-1g" in note for note in plan.notes)
    values, _ = provision.vault_content(plan, VALUES)
    assert values["PJE_A3_PIN"] == "246810" and values["PJE_A3_CERT"] == "0123456789abcdef"
    assert "PJE_AUTH" not in values

    # Without the certificate choice the portals stay on the office, with no check: a call answers what is missing.
    missing = provision.plan_office("nuvem", {"TJSC_1G_2FA_DATA": SECRET, "PJE_A3_PIN": "246810"})
    assert (missing.portals, missing.skipped, missing.checks) == (["tjsc-1g", "trf1-1g"], {}, [])
    assert any(note.startswith("tjsc-1g: faltam") and "PJE_A3_CERT" in note for note in missing.notes)
    assert any(note.startswith("trf1-1g: faltam") and "PJE_1G_2FA_DATA" in note for note in missing.notes)
    assert missing.connectors == ["pje", "eproc", "djen"]


def test_without_the_opt_in_nothing_changes(office):
    name = office("")
    plan = provision.plan_office(name, VALUES)
    assert plan.portals == []
    assert set(plan.skipped) == {"tjsc-1g", "trf1-1g"}
    assert all("token físico" in reason for reason in plan.skipped.values())
    assert cli.normalize({"PJE_A3_PIN": "1", "PJE_A3_CERT": "ab"}, {})[0] == {"PJE_A3_CERT": "ab"}
    assert cli.normalize({"PJE_A3_PIN": "1", "TJ_A3_PIN": "2"}, {}, cloud_a3=True)[0] == {"PJE_A3_PIN": "1"}


def test_only_the_profile_turns_it_on_never_the_vault(office):
    opted, plain = {"id": "a", "customer": office()}, {"id": "b", "customer": office("", name="outro")}
    assert access.tenant_values(opted, {})[remoteid.HOSTED_SWITCH] == "remoteid"
    forged = {remoteid.HOSTED_SWITCH: "remoteid"}
    assert remoteid.HOSTED_SWITCH not in access.tenant_values(plain, forged)
    assert remoteid.HOSTED_SWITCH not in access.tenant_values({"id": "c", "customer": ""}, forged)


def test_the_authorize_tool_and_the_a3_portals_are_offered_to_the_opted_in_office_only(office, monkeypatch):
    monkeypatch.setattr(remoteid.sys, "platform", "linux")
    opted, plain = {"id": "a", "customer": office()}, {"id": "b", "customer": office("", name="outro")}
    for tenant, served in ((opted, True), (plain, False)):
        with access.tenant_scope(tenant, VALUES, {}):
            assert app.granted("eproc", "eproc_verify_a3_code") is served
            assert app.granted("pje", "pje_verify_a3_code") is served
            assert ("tjsc-1g" in eproc_server.configured_portals()) is served
            assert ("trf1-1g" in pje_server.configured_portals()) is served
            assert app.granted("eproc", "eproc_list_processes")
    with credentials.scope("c", VALUES):
        assert not app.granted("eproc", "eproc_verify_a3_code")


def test_the_operator_authorizes_with_a_code_typed_on_the_server_and_releases_a_refusal(office, tmp_path, monkeypatch):
    authority = _cert("AC Ficticia", ca=True)
    certificates = {"authority": authority, "holder": _cert("FULANA FICTICIA", issuer=authority), "other": authority}
    monkeypatch.setenv("JURISYNC_HOSTED_DIR", str(tmp_path / "hosted"))
    monkeypatch.setenv("JURISYNC_VAULT_KEY", generate_key())
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(remoteid.sys, "platform", "linux")
    said = []
    cli.main(["tenant", "add", "nuvem", "--name", "Nuvem", "--customer", office(), "--connectors", "eproc"])
    vault = cli.open_vault()
    vault.put("nuvem", {**VALUES, "PJE_A3_CERT": serial(certificates["holder"][0])}, {})
    fake = FakeRemoteID(certificates, outcome="refused")
    monkeypatch.setattr(remoteid, "open_channel", lambda: fake)

    def authorize(code):
        cli.main(["a3", "autorizar", "nuvem"], say=said.append, ask_secret=lambda prompt: code)

    with pytest.raises(SystemExit, match=r"\[a3_refused\]"):
        authorize(CODE)
    with pytest.raises(SystemExit, match=r"\[a3_refused\]"):
        authorize("975310")
    assert fake.factors() == [{"senha": "246810", "otp": CODE}]  # blocked: nothing sent the second time
    cli.main(["a3", "liberar", "nuvem"], say=said.append)
    assert said[-1].startswith("Liberado")
    fake.outcome = "ok"
    authorize("975310")
    assert '"codeUsed": true' in said[-1]
    cli.main(["a3", "estado", "nuvem"], say=said.append)
    assert '"session": "open"' in said[-1]
    assert "975310" not in "".join(said) and "246810" not in "".join(said)
