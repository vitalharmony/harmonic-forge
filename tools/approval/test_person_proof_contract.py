"""harmonic-forge#2132: the mod and the Python reader agree on where a proof is.

The mod's tests (`mod/hooks/register.test.ts`) pin the folder the running mod writes to,
and their harness cannot start Python. So this compares that folder, and the mod's own
template, with the reader. It needs no `claude` CLI, so CI holds the agreement too."""
import re
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "hooks"))
import batch_provenance  # noqa: E402

MOD = HERE / "mod" / "hooks" / "register.ts"


class Contract(unittest.TestCase):
    def test_the_mod_writes_one_file_per_prompt_in_the_readers_folder(self):
        template = re.search(r"const path = `([^`]+)`", MOD.read_text()).group(1)
        folder, name = template.rsplit("/", 1)
        self.assertEqual(folder.replace("${home}", "/h").replace("${id}", "abc"),
                         str(batch_provenance.proof_folder("abc", home="/h")))
        self.assertEqual(name, "${crypto.randomUUID()}")

    def test_the_folder_the_mod_test_pins_is_the_readers(self):
        source = MOD.with_name("register.test.ts").read_text()
        home = re.search(r"const HOME = '([^']+)'", source).group(1)
        session = re.search(r"const ID = '([^']+)'", source).group(1)
        pinned = re.search(r"const FOLDER = '([^']+)/'", source).group(1)
        self.assertEqual(pinned, str(batch_provenance.proof_folder(session, home=home)))

    def test_an_id_that_cannot_name_a_folder_has_none(self):
        for bad in ("../../etc/x", "", None, 7, "a/b"):
            with self.subTest(bad=bad):
                self.assertIsNone(batch_provenance.proof_folder(bad, home="/h"))


if __name__ == "__main__":
    unittest.main()
