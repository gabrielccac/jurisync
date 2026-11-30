"""Size guard of what a client loads at connect: tools/list per connector and /tribunais (tools + instructions) for
three fictional offices. The ceilings are the sizes measured when each was last lowered (JURI-37, section 5, step 0).

A test that fails here means the surface grew: shorten the description or schema you added. Raise a ceiling only for
a new tool or parameter an office needs, and say so in the PR; lower it when your change shrinks the surface.
"""

import unittest

from jurisync import registry

from . import surface

# Characters of compact JSON (about four per token).
CONNECTOR_CEILINGS = {
    "pje": 20662,
    "eproc": 23729,
    "esaj": 16885,
    "projudi": 19097,
    "stj": 9140,
    "tucujuris": 8361,
    "jpe": 5884,
    "tjnet": 2830,
    "djen": 7670,
    "advbox": 28050,
    "juridiq": 52449,
}
# /tribunais/mcp: (tools, characters of tools/list plus the initialize instructions).
TRIBUNAIS_CEILINGS = {"pequeno": (13, 28567), "medio": (23, 53392), "grande": (41, 92647)}


class ToolSurfaceTest(unittest.TestCase):
    def test_every_connector_has_a_ceiling(self):
        self.assertEqual(set(CONNECTOR_CEILINGS), set(registry.CONNECTORS))

    def test_tools_list_of_each_connector_stays_under_its_ceiling(self):
        for name, ceiling in CONNECTOR_CEILINGS.items():
            with self.subTest(connector=name):
                self.assertLessEqual(surface.size(surface.connector(name)), ceiling)

    def test_tribunais_stays_under_its_ceiling_for_three_office_sizes(self):
        for profile, (count, ceiling) in TRIBUNAIS_CEILINGS.items():
            with self.subTest(profile=profile):
                tools, instructions = surface.tribunais(profile)
                self.assertLessEqual(len(tools), count)
                self.assertLessEqual(surface.size(tools, instructions), ceiling)
