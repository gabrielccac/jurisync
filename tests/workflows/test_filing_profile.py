import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from jurisync.workflows.filing.profile import load_profile, profile_names

BASE = {
    "portal": "trf5-1g",
    "folderPatterns": ["PROTOCOLAR$"],
    "defaults": {
        "representante": {"cpfEnv": ["OFFICE_ATTORNEY_CPF"], "name": "A", "oabNumber": "1", "oabState": "PE"},
        "processo": {},
        "partes": [{"polo": "passivo", "cnpj": "11222333000100", "nome": "ENTE FICTÍCIO"}],
    },
}


class ProfileTests(unittest.TestCase):
    def profiles_dir(self, **overrides):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        folder = Path(tmp.name, "office")
        folder.mkdir()
        folder.joinpath("filing-profile.json").write_text(json.dumps({**BASE, **overrides}), encoding="utf-8")
        patcher = mock.patch.dict(os.environ, {"JURISYNC_PROFILES_DIR": tmp.name})
        patcher.start()
        self.addCleanup(patcher.stop)
        return folder

    def test_victors_profile_loads_and_keeps_the_attorney_cpf_out_of_the_file(self):
        profile = load_profile("victor")
        self.assertIn("victor", profile_names())
        self.assertNotIn("cpf", profile.defaults_template["representante"])
        with mock.patch.dict(os.environ, {"VICTOR_PJE_GRAZIELE_CPF": "11122233344"}):
            self.assertEqual(profile.defaults()["representante"]["cpf"], "11122233344")
        with mock.patch.dict(os.environ, {"VICTOR_PJE_GRAZIELE_CPF": "", "VICTOR_PJE_ATTORNEY_CPF": ""}):
            self.assertEqual(profile.defaults()["representante"]["cpf"], "")

    def test_any_customer_folder_with_a_profile_file_is_available(self):
        self.profiles_dir()
        self.assertEqual(profile_names(), ["office"])
        profile = load_profile("office")
        self.assertEqual((profile.portal, profile.uncertain_type), ("trf5-1g", "Outros Documentos"))

    def test_bad_profiles_are_rejected_with_a_clear_reason(self):
        self.profiles_dir(folderPatterns=["("])
        with self.assertRaises(Exception):
            load_profile("office")
        self.profiles_dir(defaults={"representante": {}})
        with self.assertRaisesRegex(ValueError, "defaults.processo"):
            load_profile("office")
        with self.assertRaisesRegex(ValueError, "lowercase"):
            load_profile("../etc")

    def test_references_cannot_leave_the_profile_folder(self):
        folder = self.profiles_dir(references={"history": "../../secrets.txt", "subjects": "notes/s.md"})
        profile = load_profile("office")
        with self.assertRaisesRegex(ValueError, "outside"):
            profile.reference("history")
        self.assertEqual(profile.reference("subjects"), (folder / "notes/s.md").resolve())
        self.assertIsNone(profile.reference("missing"))


if __name__ == "__main__":
    unittest.main()
