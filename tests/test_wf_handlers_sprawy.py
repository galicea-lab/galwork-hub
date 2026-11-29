# 2026-11-29: krok systemowy `sprawy.teczka-numer` obiegu Teczka sprawy
# (galwork-models/sprawy/teczka-sprawy) - numer teczki w rejestrze, data
# założenia i osoba rejestrująca. Bez bazy: licznik teczek w roku udawany.
from __future__ import annotations

import unittest
from datetime import date
from types import SimpleNamespace
from unittest import mock

from wf import handlers
from wf.handlers import sprawy


def _ctx(data, params=None, teczki_in_year: int = 0):
  db = mock.Mock()
  db.execute.return_value.scalar_one.return_value = teczki_in_year
  return handlers.ServiceContext(
    db=db, instance=SimpleNamespace(id='8a1c4f5e-1111-2222-3333-444455556666', version=None),
    actor=SimpleNamespace(username='kancelaria', display_name='Jan Rejestrujący'),
    element_id='Task_02', name='Numer teczki', data=data, params=params or {})


class TeczkaNumerSprawyTest(unittest.TestCase):

  def test_registered_under_prefix(self):
    fn = handlers.get_handler('sprawy.teczka-numer')
    self.assertIsNotNone(fn)
    self.assertEqual(f'{fn.__module__}.{fn.__name__}', 'wf.handlers.sprawy.teczka_numer')

  def test_first_teczka_in_year_gets_number_one(self):
    result = sprawy.teczka_numer(_ctx({'Systemowe': {'środek numeru teczki': 'TNP'}}))
    self.assertTrue(result.completed)
    self.assertEqual(result.data['Nr teczki'], 'TNP/1')
    self.assertEqual(result.data['Systemowe']['kolejny nr w teczce'], '1')
    self.assertEqual(result.data['Systemowe']['Bieżący rok'], str(date.today().year))

  def test_number_follows_teczki_in_year(self):
    result = sprawy.teczka_numer(_ctx(
      {'Systemowe': {'prefix numeru teczki': 'DZ1-', 'środek numeru teczki': 'K'}},
      teczki_in_year=14))
    self.assertEqual(result.data['Nr teczki'], 'DZ1-K/15')

  def test_without_prefix_number_has_year(self):
    result = sprawy.teczka_numer(_ctx({}))
    self.assertEqual(result.data['Nr teczki'], f'1/{date.today().year}')

  def test_template_with_all_parts(self):
    params = {'template': '{prefix}/{middle}/{nr}/{year}'}
    result = sprawy.teczka_numer(_ctx(
      {'Systemowe': {'prefix numeru teczki': 'P', 'środek numeru teczki': 'M'}}, params,
      teczki_in_year=2))
    self.assertEqual(result.data['Nr teczki'], f'P/M/3/{date.today().year}')

  def test_sections_are_returned_whole(self):
    """Silnik scala dane płytko - krok oddaje całą sekcję `Systemowe`."""
    data = {'Systemowe': {'prefix numeru teczki': 'P', 'Nowy dokument': 'x'},
            'Dane teczki': {'JRWA': '001'}}
    result = sprawy.teczka_numer(_ctx(data))
    section = result.data['Systemowe']
    self.assertEqual(section['prefix numeru teczki'], 'P')
    self.assertEqual(section['Nowy dokument'], 'x')
    self.assertEqual(section['kolejny nr w teczce'], '1')
    self.assertEqual(result.data['Dane teczki']['JRWA'], '001')

  def test_date_and_owner_filled_once(self):
    result = sprawy.teczka_numer(_ctx({'Dane teczki': {}}))
    dane = result.data['Dane teczki']
    self.assertEqual(dane['Data założenia'], date.today().isoformat())
    self.assertEqual(dane['Osoba rejestrująca'], 'Jan Rejestrujący')

  def test_start_data_date_and_owner_are_kept(self):
    """Teczka z `sendTask` innego obiegu ma już osobę i datę z danych
    startowych - krok ich nie nadpisuje (sekcji nie dotyka w ogóle)."""
    data = {'Dane teczki': {'Data założenia': '2026-01-05',
                            'Osoba rejestrująca': 'Dziekanat'}}
    result = sprawy.teczka_numer(_ctx(data))
    self.assertNotIn('Dane teczki', result.data)
    self.assertEqual(result.data['Nr teczki'], f'1/{date.today().year}')

  def test_already_numbered_is_idempotent(self):
    data = {'Nr teczki': 'TNP/7/2026'}
    result = sprawy.teczka_numer(_ctx(data, teczki_in_year=100))
    self.assertTrue(result.completed)
    self.assertEqual(result.data, {})


if __name__ == '__main__':
  unittest.main()
