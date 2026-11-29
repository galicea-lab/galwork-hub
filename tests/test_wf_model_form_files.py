# 2026-11-28: strażnik referencji formularzy w modelach obiegów. BPMN
# wskazuje pliki `formJsonSchemaFilename`/`formUiSchemaFilename` po nazwie;
# po zmianie nazwy modelu referencje zostawały stare i model publikował się
# z pustym formularzem (karta: „Model … nie ma opublikowanego formularza
# startowego”). Test przechodzi całe drzewo modeli - fixtures i galwork-models.
from __future__ import annotations

import pathlib
import unittest

from wf.engine import read_form_files

TESTS_DIR = pathlib.Path(__file__).resolve().parent
ROOTS = [TESTS_DIR / 'fixtures' / 'models']
LIVE_MODELS = TESTS_DIR.parents[1] / 'galwork-models'
if LIVE_MODELS.is_dir():  # galwork-hub i galwork-models leżą w jednym repo
    ROOTS.append(LIVE_MODELS)


class FormReferenceTest(unittest.TestCase):
    """Każda referencja do pliku formularza musi wskazywać istniejący plik."""

    def test_bpmn_form_references_have_files(self):
        missing = []
        for root in ROOTS:
            for bpmn in sorted(root.rglob('*.bpmn')):
                elements, _ids = read_form_files(bpmn.read_text(encoding='utf-8'))
                for element_id, ref in elements.items():
                    for file_name in (ref.schema_file, ref.ui_schema_file):
                        if file_name and not (bpmn.parent / file_name).exists():
                            missing.append(f'{bpmn.relative_to(root)}: '
                                           f'{element_id} -> {file_name}')
        self.assertEqual(missing, [],
                         'BPMN wskazuje pliki, których nie ma w modelu:\n  '
                         + '\n  '.join(missing))


if __name__ == '__main__':
    unittest.main()
