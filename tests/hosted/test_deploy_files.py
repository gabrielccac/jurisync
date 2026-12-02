"""What the deployment files promise about secrets in logs, checked as text (no proxy runs in the tests)."""

import os
import re
import shlex
import shutil
import subprocess
import unittest
from pathlib import Path

import pytest

DEPLOY = Path(__file__).parents[2] / "deploy"


def bash_path():
    bash = shutil.which("bash")
    if os.name == "nt":
        git = shutil.which("git")
        bash = str(Path(git).resolve().parents[1] / "bin" / "bash.exe") if git else None
    if not bash or not Path(bash).is_file():
        pytest.skip("Bash is required to run the deployment commands")
    return bash


@pytest.mark.parametrize(("proxy", "migration_ok"), [("quick", True), ("none", True), ("quick", False)])
def test_installer_quiesces_quick_tunnel_before_replacing_code_and_migrating(proxy, migration_ok):
    bash = bash_path()

    script = (DEPLOY / "install.sh").read_text(encoding="utf-8")
    # Run the installer phases with a tunnel that may restart the app during migration if left running.
    code = script.split('tar -C "$WORK" -xzf "$ARCHIVE"\n', 1)[1].split("# Runtime state", 1)[0]
    copy = next(line for line in script.splitlines() if line.startswith("rsync "))
    migrate = script.split('echo "== store"\n', 1)[1].split('echo "== reverse proxy:', 1)[0]
    start = script.split('echo "== services"\n', 1)[1].split("sleep 3", 1)[0]
    stubs = r"""
set -eu
WORK=/mock/work APP=/mock/app STATE=/mock/state
tunnel=active
systemctl() {
    case "$1" in
        list-units) echo "${@: -1}" ;;
        show) echo "$tunnel" ;;
        stop|start|restart)
            echo "$1 $2"
            if [[ "$2" == jurisync-quicktunnel.service ]]; then
                tunnel=inactive
            fi ;;
    esac
}
rsync() { echo "copy"; }
install() { :; }
sed() { echo 8080; }
curl() { echo "health check" >&2; }
jurisync-admin() {
    echo "migrate" >&2
    if [[ "$tunnel" == active ]]; then
        systemctl restart jurisync-hosted.service >&2
    fi
    "$MIGRATION_OK"
}
"""
    setup = f"PROXY={proxy} MIGRATION_OK={str(migration_ok).lower()}"
    result = subprocess.run(
        [bash, "-s"],
        input="\n".join((setup, stubs, code, copy, migrate, start)).encode(),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=15,
        check=False,
    )
    expected = ["stop jurisync-quicktunnel.service", "stop jurisync-hosted.service", "copy", "migrate"]
    if migration_ok:
        expected += [
            "start jurisync-hosted.service",
            "start jurisync-backup.timer",
            "health check",
            "start jurisync-quicktunnel.service",
        ]
    assert result.stdout.decode().splitlines() == expected
    assert result.returncode == (0 if migration_ok else 1)


def test_quick_tunnel_leaves_a_stopped_hosted_service_down():
    script = (DEPLOY / "quick-tunnel.sh").read_text(encoding="utf-8")
    assert "systemctl try-restart jurisync-hosted.service" in script.splitlines()


@pytest.mark.parametrize(
    "failure", ["tunnel", "stop", "active", "status", "integrity", "credential", "none", "no-tunnel"]
)
def test_rollback_restores_matching_snapshot_after_quiescing_the_service(failure, tmp_path):
    bash = bash_path()
    readme = (DEPLOY / "README.md").read_text(encoding="utf-8")
    rollback = readme.split("### Roll back an application version", 1)[1]
    commands = re.findall(r"```bash\n(.*?)```", rollback, re.S)[1]
    stubs = r"""
systemctl() {
    case "$1:$2" in
        list-units:*) if [[ "$FAILURE" != no-tunnel ]]; then echo jurisync-quicktunnel.service; fi ;;
        stop:jurisync-quicktunnel.service) echo tunnel >&2; [[ "$FAILURE" != tunnel ]] ;;
        stop:jurisync-hosted.service) echo stop >&2; [[ "$FAILURE" != stop ]] ;;
        is-active:jurisync-hosted.service)
            echo status >&2
            if [[ "$FAILURE" == active ]]; then echo active; return 0; fi
            if [[ "$FAILURE" == status ]]; then return 1; fi
            echo inactive
            return 3 ;;
    esac
}
sudo() {
    if [[ "$1" == /opt/jurisync/app/deploy/set-secret.sh ]]; then
        [[ "$2" == JURISYNC_VAULT_KEY ]] || return 1
        echo credential >&2
        [[ "$FAILURE" != credential ]]
    else
        "$@"
    fi
}
mktemp() { echo .; }
tar() { [[ "$2" == /var/backups/jurisync/jurisync-mock.tar.gz && "$4" == . ]]; }
sqlite3() { echo ok; [[ "$1" == ./jurisync-mock/store.sqlite && "$FAILURE" != integrity ]]; }
mkdir() { [[ "$2" == ./jurisync-mock/vault ]]; }
rsync() {
    [[ "$2" == --delete && "$4" == ./jurisync-mock/vault/ && "$5" == /var/lib/jurisync/hosted/vault/ ]] || return 1
    echo replace-vault >&2
}
rm() { if [[ "$1" == -f ]]; then echo remove-wal >&2; fi; }
install() {
    if [[ "$1" != -d ]]; then
        [[ "${@: -2:1}" == ./jurisync-mock/store.sqlite ]] || return 1
        echo replace-store >&2
    fi
}
"""
    result = subprocess.run(
        [bash, "-s"],
        input=f"FAILURE={failure} STAMP=mock\n{stubs}\n{commands}".encode(),
        cwd=tmp_path,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=15,
        check=False,
    )
    events = result.stdout.decode().splitlines()
    if failure in {"none", "no-tunnel"}:
        assert result.returncode == 0, events
        expected = ["stop", "status", "credential", "replace-vault", "remove-wal", "replace-store"]
        assert events == (["tunnel", *expected] if failure == "none" else expected)
    else:
        assert result.returncode != 0, events
        assert "replace-vault" not in events
        assert "remove-wal" not in events
        assert "replace-store" not in events


def block(text, opening):
    """The body of the first ``<opening> {`` block, braces balanced."""
    start = text.index(opening + " {") + len(opening) + 2
    depth, position = 1, start
    while depth:
        depth += {"{": 1, "}": -1}.get(text[position], 0)
        position += 1
    return text[start : position - 1]


class CaddyLogTest(unittest.TestCase):
    def setUp(self):
        self.caddyfile = (DEPLOY / "caddy" / "Caddyfile").read_text(encoding="utf-8")

    def rules(self):
        fields = block(block(self.caddyfile, "(redact_request_fields)"), "fields")
        return [line.strip() for line in fields.splitlines() if line.strip()]

    def test_access_and_runtime_logs_both_use_the_filters(self):
        runtime, site = self.caddyfile.split("mcp.example.com.br {", 1)
        for config in (runtime, site):
            self.assertIn("import redact_request_fields", block(block(config, "log"), "format filter"))

    def test_headers_that_can_carry_filenames_or_oauth_data_are_not_logged(self):
        self.assertIn("request>headers delete", self.rules())
        self.assertIn("resp_headers delete", self.rules())

    def test_entire_query_stays_out(self):
        rule = next(line for line in self.rules() if line.startswith("request>uri "))
        _, filter_name, pattern, replacement = shlex.split(rule)
        self.assertEqual(filter_name, "regexp")
        self.assertEqual(replacement, "${1}")
        for uri in ("/authorize?request=P1&state=P2", "/artifacts?filename=P1.pdf", "/artifacts"):
            self.assertEqual(re.sub(pattern, r"\1", uri), uri.split("?")[0])

    def test_every_rule_is_a_field_and_a_filter_caddy_knows(self):
        for line in self.rules():
            self.assertRegex(line, r'^[-\w>]+ (delete|regexp "[^"]+" "[^"]+")$')
