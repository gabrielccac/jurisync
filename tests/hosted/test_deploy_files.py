"""What the deployment files promise about secrets in logs, checked as text (no proxy runs in the tests)."""

import re
import unittest
from pathlib import Path

DEPLOY = Path(__file__).parents[2] / "deploy"


def test_installer_stops_existing_service_before_replacing_code_and_migrating():
    script = (DEPLOY / "install.sh").read_text(encoding="utf-8")
    lines = [line.partition("#")[0].rstrip() for line in script.splitlines()]
    stop = lines.index("  systemctl stop jurisync-hosted.service")
    copy = next(i for i, line in enumerate(lines) if line.startswith("rsync "))
    stop_before_migration = lines.index("systemctl stop jurisync-hosted.service")
    migrate = lines.index("jurisync-admin init >/dev/null")
    start = lines.index("systemctl start jurisync-hosted.service")
    assert stop < copy < stop_before_migration < migrate < start


def test_quick_tunnel_leaves_a_stopped_hosted_service_down():
    script = (DEPLOY / "quick-tunnel.sh").read_text(encoding="utf-8")
    assert "systemctl try-restart jurisync-hosted.service" in script.splitlines()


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
        caddyfile = (DEPLOY / "caddy" / "Caddyfile").read_text(encoding="utf-8")
        self.fields = block(block(block(caddyfile, "log"), "format filter"), "fields")
        self.rules = [line.strip() for line in self.fields.splitlines() if line.strip()]

    def test_the_redirect_that_carries_the_authorization_code_is_not_logged(self):
        self.assertIn("resp_headers>Location delete", self.rules)

    def test_the_query_parameters_of_the_sign_in_stay_out_too(self):
        query = [line.strip() for line in block(self.fields, "request>uri query").splitlines() if line.strip()]
        self.assertEqual(query, ["delete code", "delete state", "delete code_challenge"])

    def test_every_rule_is_a_field_and_a_filter_caddy_knows(self):
        outside = re.sub(r"\{[^{}]*\}", "{}", self.fields)
        for line in (line.strip() for line in outside.splitlines() if line.strip()):
            self.assertRegex(line, r"^[\w>-]+ (delete|query \{\})$")
