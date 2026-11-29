# 2026-11-28: krok systemowy `projekty.akceptacja` obiegu Projekt
# (galwork-models/projekty/projekt) - akceptacja planu działań prowadzona
# poza obiegami BPMN: wynik z danych, prośba o dane albo czekanie na integrację.
from __future__ import annotations

import unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

from wf import handlers
from wf.handlers import ServiceTaskInputRequired, projekty


def _ctx(data=None, params=None, title='Projekt cyfryzacji'):
  return handlers.ServiceContext(
    db=mock.Mock(), instance=SimpleNamespace(id='8a1c4f5e-1111-2222-3333-444455556666', title=title),
    actor=SimpleNamespace(username='jurek'), element_id='Task_07',
    name='Akceptacja planu działań', data=data or {}, params=params or {})


class AkceptacjaHandlerTest(unittest.TestCase):

  def test_registered_under_prefix(self):
    fn = handlers.get_handler('projekty.akceptacja')
    self.assertIsNotNone(fn)
    self.assertEqual(f'{fn.__module__}.{fn.__name__}', 'wf.handlers.projekty.akceptacja')

  def test_approved_result_completes_step(self):
    result = projekty.akceptacja(_ctx({'Akceptacja planu działań': 'zatwierdzona',
                                       'Nazwa projektu': 'Cyfryzacja obiegu X'}))
    self.assertTrue(result.completed)
    self.assertEqual(result.data['akceptacja_wynik'], 'zatwierdzona')
    self.assertEqual(result.data['projekt_nazwa'], 'Cyfryzacja obiegu X')
    self.assertEqual(result.data['projekt_instance_id'], '8a1c4f5e-1111-2222-3333-444455556666')

  def test_rejection_variants_route_to_fix(self):
    for value in ('odrzucona', 'Do poprawy', 'REJECTED', 'poprawa'):
      result = projekty.akceptacja(_ctx({'Akceptacja planu działań': value}))
      self.assertTrue(result.completed, value)
      self.assertEqual(result.data['akceptacja_wynik'], 'do poprawy', value)

  def test_approval_variants(self):
    for value in ('AKCEPTUJĘ', 'tak', 'Approved', ' zatwierdzony '):
      result = projekty.akceptacja(_ctx({'Akceptacja planu działań': value}))
      self.assertEqual(result.data['akceptacja_wynik'], 'zatwierdzona', value)

  def test_object_result_keeps_note(self):
    result = projekty.akceptacja(_ctx({'Akceptacja planu działań': {
      'wynik': 'do poprawy', 'uwagi': 'Brakuje wskaźników w planie działań'}}))
    self.assertEqual(result.data['akceptacja_wynik'], 'do poprawy')
    self.assertEqual(result.data['akceptacja_uwagi'], 'Brakuje wskaźników w planie działań')

  def test_list_result_uses_first_position(self):
    result = projekty.akceptacja(_ctx({'Akceptacja planu działań': [
      {'status': 'zatwierdzona', 'opis': 'po posiedzeniu'}]}))
    self.assertEqual(result.data['akceptacja_wynik'], 'zatwierdzona')
    self.assertEqual(result.data['akceptacja_uwagi'], 'po posiedzeniu')

  def test_missing_result_asks_user(self):
    with self.assertRaises(ServiceTaskInputRequired) as raised:
      projekty.akceptacja(_ctx({}))
    self.assertEqual(raised.exception.fields, ('Akceptacja planu działań',))
    self.assertIn('zatwierdzona', str(raised.exception))

  def test_unknown_result_asks_again_with_allowed_values(self):
    with self.assertRaises(ServiceTaskInputRequired) as raised:
      projekty.akceptacja(_ctx({'Akceptacja planu działań': 'no nie wiem'}))
    self.assertIn('Nierozpoznany', str(raised.exception))

  def test_wait_for_external_retries_instead_of_asking(self):
    result = projekty.akceptacja(_ctx({}, {'waitForExternal': 'true'}))
    self.assertFalse(result.completed)
    self.assertEqual(result.retry_after, timedelta(minutes=15))
    result = projekty.akceptacja(_ctx({}, {'waitForExternal': 'true', 'retryMinutes': '60'}))
    self.assertEqual(result.retry_after, timedelta(minutes=60))

  def test_custom_result_field(self):
    params = {'dataField': 'Decyzja pełnomocnika'}
    result = projekty.akceptacja(_ctx({'Decyzja pełnomocnika': 'zatwierdzona'}, params))
    self.assertEqual(result.data['akceptacja_wynik'], 'zatwierdzona')
    with self.assertRaises(ServiceTaskInputRequired) as raised:
      projekty.akceptacja(_ctx({'Akceptacja planu działań': 'zatwierdzona'}, params))
    self.assertEqual(raised.exception.fields, ('Decyzja pełnomocnika',))

  def test_title_used_when_project_name_missing(self):
    result = projekty.akceptacja(_ctx({'Akceptacja planu działań': 'zatwierdzona'}))
    self.assertEqual(result.data['projekt_nazwa'], 'Projekt cyfryzacji')


if __name__ == '__main__':
  unittest.main()
