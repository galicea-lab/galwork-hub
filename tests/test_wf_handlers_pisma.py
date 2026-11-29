# 2026-11-28: krok systemowy `pisma.teczka-numer` obiegu Pisma przychodzące
# (galwork-models/kancelaria/pisma-przychodzace) - numer kolejny w teczce
# i sygnatura wg instrukcji kancelaryjnej. Bez bazy: licznik pism udawany.
from __future__ import annotations

import unittest
from datetime import date
from types import SimpleNamespace
from unittest import mock

from wf import handlers
from wf.handlers import ServiceTaskInputRequired, pisma


def _ctx(data, params=None, letters_in_teczka: int = 0):
  db = mock.Mock()
  db.execute.return_value.scalar_one.return_value = letters_in_teczka
  return handlers.ServiceContext(
    db=db, instance=SimpleNamespace(id='8a1c4f5e-1111-2222-3333-444455556666', version=None),
    actor=SimpleNamespace(username='kancelaria'), element_id='Task_08', name='Numer w teczce',
    data=data, params=params or {})


class TeczkaNumerHandlerTest(unittest.TestCase):

  def test_registered_under_prefix(self):
    fn = handlers.get_handler('pisma.teczka-numer')
    self.assertIsNotNone(fn)
    self.assertEqual(f'{fn.__module__}.{fn.__name__}', 'wf.handlers.pisma.teczka_numer')

  def test_first_letter_in_teczka_gets_number_one(self):
    result = pisma.teczka_numer(_ctx({'Teczka': {'Teczka Sprawy': 'JRWA-123'}}, letters_in_teczka=0))
    self.assertTrue(result.completed)
    section = result.data['Teczka']
    self.assertEqual(section['kolejny nr w teczce'], '1')
    self.assertEqual(section['Sygnatura dokumentu wg instrukcji kancelaryjnej'],
                     f'JRWA-123/1/{date.today().year}')
    self.assertTrue(section['[tech]włożone'])
    self.assertEqual(result.data['teczka_nr'], 1)

  def test_number_follows_letters_already_in_teczka(self):
    result = pisma.teczka_numer(_ctx({'Teczka': {'Teczka Sprawy': 'JRWA-123'}}, letters_in_teczka=4))
    self.assertEqual(result.data['Teczka']['kolejny nr w teczce'], '5')
    self.assertEqual(result.data['sygnatura'], f'JRWA-123/5/{date.today().year}')

  def test_existing_teczka_data_is_preserved(self):
    """Silnik scala dane płytko - krok musi oddać CAŁĄ sekcję `Teczka`."""
    data = {'Teczka': {'Teczka Sprawy': 'JRWA-9', 'link': 'stary link'}}
    result = pisma.teczka_numer(_ctx(data, letters_in_teczka=2))
    section = result.data['Teczka']
    self.assertEqual(section['Teczka Sprawy'], 'JRWA-9')
    self.assertEqual(section['link'], 'stary link')  # bez linkTemplate nie nadpisujemy
    self.assertEqual(section['kolejny nr w teczce'], '3')

  def test_missing_teczka_asks_user(self):
    with self.assertRaises(ServiceTaskInputRequired) as raised:
      pisma.teczka_numer(_ctx({'Teczka': {}}))
    self.assertEqual(raised.exception.fields, ('Teczka.Teczka Sprawy',))
    self.assertIn('teczk', str(raised.exception).lower())

  def test_already_numbered_is_idempotent(self):
    data = {'Teczka': {'Teczka Sprawy': 'JRWA-1', 'kolejny nr w teczce': '7'}}
    result = pisma.teczka_numer(_ctx(data, letters_in_teczka=100))
    self.assertTrue(result.completed)
    self.assertEqual(result.data, {})

  def test_custom_template_and_link(self):
    params = {'template': 'PISMA/{teczka}/{nr}', 'linkTemplate': '/kancelaria/pisma?m.teczka={teczka}'}
    result = pisma.teczka_numer(_ctx({'Teczka': {'Teczka Sprawy': 'T-7'}}, params, letters_in_teczka=0))
    self.assertEqual(result.data['sygnatura'], 'PISMA/T-7/1')
    self.assertEqual(result.data['Teczka']['link'], '/kancelaria/pisma?m.teczka=T-7')

  def test_counts_only_same_model_letters(self):
    ctx = _ctx({'Teczka': {'Teczka Sprawy': 'JRWA-1'}})
    pisma.teczka_numer(ctx)
    # licznik sprawdza metadane spraw (`teczka`), nie ręcznie wpisaną liczbę
    stmt = ctx.db.execute.call_args[0][0]
    sql = str(stmt)
    self.assertIn('extracted_metadata', sql.replace('process_instance.', ''))

  # --- 2026-11-29: teczka jako referencja do rejestru `teczka-sprawy` ---

  def _register_ctx(self, data, params=None, teczka_instance=None, letters_in_teczka=0):
    """Kontekst z „bazą”, w której wyszukanie teczki w rejestrze zwraca
    `teczka_instance` (albo nic - zły wybór)."""
    ctx = _ctx(data, params, letters_in_teczka)
    ctx.db.execute.return_value.scalars.return_value.first.return_value = teczka_instance
    return ctx

  def test_teczka_from_register_uses_its_number(self):
    instance = mock.Mock(id='x', title='Teczka wniosków', extracted_metadata={'nr_teczki': 'TNP-1/2026'})
    params = {'teczkaModel': 'teczka-sprawy', 'teczkaNumberPath': 'nr_teczki',
              'template': '{teczka}/{nr}'}
    result = pisma.teczka_numer(self._register_ctx(
      {'Teczka': {'Teczka Sprawy': '8a1c4f5e-1111-2222-3333-444455556666'}}, params,
      teczka_instance=instance, letters_in_teczka=2))
    section = result.data['Teczka']
    self.assertEqual(section['Sygnatura dokumentu wg instrukcji kancelaryjnej'], 'TNP-1/2026/3')
    self.assertEqual(section['kolejny nr w teczce'], '3')

  def test_teczka_from_register_without_number_falls_back_to_title(self):
    instance = mock.Mock(id='x', title='Teczka bez numeru', extracted_metadata={})
    params = {'teczkaModel': 'teczka-sprawy'}
    result = pisma.teczka_numer(self._register_ctx(
      {'Teczka': {'Teczka Sprawy': '8a1c4f5e-1111-2222-3333-444455556666'}}, params,
      teczka_instance=instance))
    self.assertEqual(result.data['sygnatura'], f'Teczka bez numeru/1/{date.today().year}')

  def test_unknown_teczka_in_register_asks_user(self):
    with self.assertRaises(ServiceTaskInputRequired) as raised:
      pisma.teczka_numer(self._register_ctx(
        {'Teczka': {'Teczka Sprawy': '8a1c4f5e-1111-2222-3333-444455556666'}},
        {'teczkaModel': 'teczka-sprawy'}, teczka_instance=None))
    self.assertEqual(raised.exception.fields, ('Teczka.Teczka Sprawy',))
    self.assertIn('rejestrze', str(raised.exception))

  def test_legacy_text_teczka_is_not_resolved(self):
    params = {'teczkaModel': 'teczka-sprawy'}
    ctx = self._register_ctx({'Teczka': {'Teczka Sprawy': 'JRWA-123'}}, params)
    result = pisma.teczka_numer(ctx)
    self.assertEqual(result.data['sygnatura'], f'JRWA-123/1/{date.today().year}')

  def test_renumber_recalculates_number(self):
    params = {'teczkaModel': 'teczka-sprawy', 'renumber': 'true'}
    instance = mock.Mock(id='x', title='T', extracted_metadata={'nr_teczki': 'T-1'})
    data = {'Teczka': {'Teczka Sprawy': '8a1c4f5e-1111-2222-3333-444455556666',
                       'kolejny nr w teczce': '7'}}
    result = pisma.teczka_numer(self._register_ctx(data, params, teczka_instance=instance,
                                                   letters_in_teczka=2))
    self.assertEqual(result.data['Teczka']['kolejny nr w teczce'], '3')

  def test_renumber_defaults_to_idempotent(self):
    data = {'Teczka': {'Teczka Sprawy': 'T-1', 'kolejny nr w teczce': '7'}}
    result = pisma.teczka_numer(self._register_ctx(data, {}, letters_in_teczka=5))
    self.assertEqual(result.data, {})

  def test_empty_done_field_skips_marker(self):
    result = pisma.teczka_numer(_ctx({'Teczka': {'Teczka Sprawy': 'T-1'}},
                                     {'doneField': ''}, letters_in_teczka=0))
    self.assertNotIn('[tech]włożone', result.data['Teczka'])

  def test_link_template_gets_teczka_id(self):
    params = {'linkTemplate': '/sprawy/teczki/karta?id={teczka_id}'}
    result = pisma.teczka_numer(_ctx(
      {'Teczka': {'Teczka Sprawy': '8a1c4f5e-1111-2222-3333-444455556666'}}, params))
    self.assertEqual(result.data['Teczka']['link'],
                     '/sprawy/teczki/karta?id=8a1c4f5e-1111-2222-3333-444455556666')


if __name__ == '__main__':
  unittest.main()
