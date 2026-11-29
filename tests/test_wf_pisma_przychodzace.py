# 2026-11-28: obieg `kancelaria/pisma-przychodzace` - rejestracja wpływu,
# przypisania z formularza, krok systemowy numerujący pismo w teczce oraz
# powiązanie z e-Doręczeniami (odbiór wiadomości i odpowiedź na pismo).
from __future__ import annotations

import json
import unittest
from datetime import date
from unittest import mock

from tests.base import ApiTestCase
from tests.fixture_paths import fixture_model
from wf.models import HumanTask, ProcessInstance

MODEL_DIR = fixture_model('kancelaria', 'pisma-przychodzace')
SEND_MODEL_DIR = fixture_model('kancelaria', 'edr-wysylka')
ADE = 'AE:PL-12345-67890-ABCDE-12'


class PismaBase(ApiTestCase):
    """Publikacja modelu, użytkownik z grupy kancelaria i przejście krokami."""


    def prepare(self) -> None:
        user = self.create_user()
        self.current_user = CurrentUserFixture.build(user)
        self.publish(MODEL_DIR)

    # --- pomocnicze -------------------------------------------------------

    def publish(self, folder: str) -> None:
        from wf.models import ProcessModelVersion
        from wf.schemas.wf_schemas import ProcessModelVersionStatus
        from wf.services.filesystem_sync import sync_folder
        result = sync_folder(self.db, folder)
        self.assertIn(result.status, ('draft-created', 'unchanged'), result.detail)
        for version in self.db.query(ProcessModelVersion).all():
            version.status = ProcessModelVersionStatus.PUBLISHED
        self.db.commit()

    def my_tasks(self) -> list[dict]:
        return self.client.get('/v1/wf/tasks/my').json()['items']

    def detail(self, instance_id: str) -> dict:
        response = self.client.get(f'/v1/wf/process-instances/{instance_id}')
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def complete(self, instance_id: str, name: str, data: dict) -> None:
        task = next(t for t in self.my_tasks() if t['name'] == name)
        response = self.client.post(f"/v1/wf/tasks/{task['id']}/complete", json={
            'data': data, 'expected_lock_version': task['process_instance_lock_version']})
        self.assertEqual(response.status_code, 200, response.text)

    def start(self, data: dict | None = None) -> str:
        response = self.client.post('/v1/wf/process-instances', json={
            'process_model_key': 'pisma-przychodzace', 'title': 'Wezwanie do uzupełnienia',
            'data': data or {'Źródło': 'papier', 'Data wpływu': '2026-11-20',
                             'Temat': 'Wezwanie do uzupełnienia',
                             'Nadawca': {'Nazwa nadawcy': 'Urząd Miasta'}}})
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()['id']

    def register_letter(self, instance_id: str, teczka: str, *, reply: bool = False) -> None:
        """Nowe pismo -> obsługa kancelaryjna -> adresaci -> włożenie do teczki."""
        user_ref = f'user:{self.current_user.id}'
        self.complete(instance_id, 'Nowe pismo', {
            'Temat': 'Wezwanie do uzupełnienia', 'Źródło': 'papier',
            'Data wpływu': '2026-11-20'})
        self.complete(instance_id, 'Obsługa kancelaryjna pisma', {
            'chosen_path': '__default__',
            'Czy wymaga odpowiedzi?': reply,
            'Dystrybucja': {'Decydent': user_ref, 'Komu przekazać': user_ref}})
        self.complete(instance_id, 'Pismo u adresatów', {'chosen_path': '__default__'})
        self.complete(instance_id, 'Włożenie do teczki', {
            'Teczka': {'Teczka Sprawy': teczka}})

class PismaPrzychodzaceTest(PismaBase):
    """Obieg pisma: numeracja w teczce, karta i odpowiedź e-Doręczeniami."""

    def test_letter_gets_next_number_in_teczka(self):
        instance_id = self.start()
        self.assertEqual([t['name'] for t in self.my_tasks()], ['Nowe pismo'])
        self.register_letter(instance_id, 'JRWA-123')

        # krok systemowy `pisma.teczka-numer` nadał numer i sygnaturę
        detail = self.detail(instance_id)
        metadata = detail['metadata']
        self.assertEqual(metadata['teczka'], 'JRWA-123')
        self.assertEqual(metadata['sygnatura'], f'JRWA-123/1/{date.today().year}')
        self.assertEqual(metadata['temat'], 'Wezwanie do uzupełnienia')
        self.assertEqual(metadata['nadawca'], 'Urząd Miasta')
        self.assertEqual(metadata['zrodlo'], 'papier')
        self.assertEqual(metadata['data_wplywu'], '2026-11-20')

        self.assertEqual([t['name'] for t in self.my_tasks()], ['Archiwum pism przychodzących'])
        self.complete(instance_id, 'Archiwum pism przychodzących', {})
        self.assertEqual(self.detail(instance_id)['status'], 'completed')

    def test_second_letter_in_same_teczka_gets_next_number(self):
        first = self.start()
        self.register_letter(first, 'JRWA-7')
        self.assertEqual(self.detail(first)['metadata']['sygnatura'], f'JRWA-7/1/{date.today().year}')

        second = self.start()
        self.register_letter(second, 'JRWA-7')
        self.assertEqual(self.detail(second)['metadata']['sygnatura'],
                         f'JRWA-7/2/{date.today().year}')

        # inna teczka liczy się od nowa
        third = self.start()
        self.register_letter(third, 'JRWA-9')
        self.assertEqual(self.detail(third)['metadata']['sygnatura'], f'JRWA-9/1/{date.today().year}')

    def test_card_shows_letter_with_number_and_teczka(self):
        instance_id = self.start()
        self.register_letter(instance_id, 'JRWA-5')
        record = self.client.get(f'/v1/wf/process-instances/{instance_id}/record').json()
        self.assertTrue(record['has_form'], record)
        self.assertEqual(record['record_step'], 'Archiwum pism przychodzących')
        self.assertEqual(record['json_schema'].get('readOnly'), True)
        self.assertEqual(record['form_data']['Teczka']['kolejny nr w teczce'], '1')
        self.assertEqual(record['form_data']['Teczka']['[tech]włożone'], True)

    def test_reply_creates_edr_shipment(self):
        """„Czy wymaga odpowiedzi?” zakłada sprawę wysyłki e-Doręczeń."""
        self.publish(SEND_MODEL_DIR)
        instance_id = self.start({'Źródło': 'e-Doręczenia', 'Temat': 'Wezwanie',
                                  'Nadawca': {'Nazwa nadawcy': 'Urząd Miasta',
                                              'Adres e-doręczeń': ADE}})
        self.register_letter(instance_id, 'JRWA-1', reply=True)

        shipments = [i for i in self.db.query(ProcessInstance).all()
                     if i.version.process_model.key == 'edr-wysylka']
        self.assertEqual(len(shipments), 1)
        summary = shipments[0].summary or {}
        self.assertEqual(summary['ade_to'], ADE)
        # temat bierze się z bieżących danych pisma (krok „Nowe pismo” go uściślił)
        self.assertEqual(summary['subject'], 'Odp: Wezwanie do uzupełnienia')
        self.assertEqual(summary['reply_to_instance_id'], instance_id)


class InboxToPismaTest(PismaBase):
    """Odbiór e-Doręczeń zakłada sprawę w rejestrze pism (jedno wejście wpływu)."""

    def test_inbox_message_registers_letter(self):
        from connector.edoreczenia import edr_paperless
        from connector.paperless.connector import PaperlessConnector
        from tests.test_edr_paperless_api import _message

        paperless = mock.MagicMock()
        paperless.stage_bytes.return_value = '/tmp/staged'
        paperless.sha256_of = PaperlessConnector.sha256_of
        with mock.patch.object(edr_paperless, 'PROCESS_MODEL_KEY', 'pisma-przychodzace'), \
                mock.patch.object(edr_paperless, 'EdrConnector') as edr_cls:
            edr_cls.return_value.inbox.return_value = ['msg-1']
            edr_cls.return_value.message.return_value = _message()
            created = edr_paperless.sync_inbox(self.db, paperless, actor=self.current_user)

        self.assertEqual(len(created), 1, created)
        instance = created[0]
        self.assertEqual(instance.business_key, 'msg-1')
        summary = instance.summary or {}
        self.assertEqual(summary['Źródło'], 'e-Doręczenia')
        self.assertEqual(summary['Temat'], 'Wezwanie')
        self.assertEqual(summary['Treść'], 'Tresc wiadomosci')
        self.assertEqual(summary['Nadawca']['Adres e-doręczeń'], 'AE:PL-FROM')

        detail = self.detail(str(instance.id))
        self.assertEqual(detail['process_model_key'], 'pisma-przychodzace')
        self.assertEqual(detail['metadata']['temat'], 'Wezwanie')
        self.assertEqual(detail['metadata']['zrodlo'], 'e-Doręczenia')
        # pismo czeka na rejestrację w kancelarii
        self.assertIn('Nowe pismo', [t['name'] for t in self.my_tasks()])


class InboxStartDataTest(unittest.TestCase):
    """Odbiór e-Doręczeń zakłada sprawę z polami modelu odbioru."""

    def _version(self, key: str):
        return mock.Mock(process_model=mock.Mock(key=key))

    def _meta(self):
        contributor = mock.Mock(firstName='Anna', lastName='Nowak', companyName=None)
        sender = mock.Mock(eDeliveryAddress=ADE, contributor=contributor)
        return mock.Mock(**{'from_': sender, 'to': [mock.Mock(eDeliveryAddress='AE:PL-TO')],
                            'subject': 'Wezwanie', 'threadId': 'th-1', 'timestamp': '2026-11-20T10:00:00Z'})

    def test_paper_model_gets_letter_fields(self):
        from connector.edoreczenia import edr_paperless
        data = edr_paperless.inbox_start_data(self._version('pisma-przychodzace'),
                                              self._meta(), 'msg-1', text_body='Treść pisma')
        self.assertEqual(data['Źródło'], 'e-Doręczenia')
        self.assertEqual(data['Data wpływu'], '2026-11-20')
        self.assertEqual(data['Temat'], 'Wezwanie')
        self.assertEqual(data['Treść'], 'Treść pisma')
        self.assertEqual(data['Nadawca']['Nazwa nadawcy'], 'Anna Nowak')
        self.assertEqual(data['Nadawca']['Adres e-doręczeń'], ADE)

    def test_waski_model_keeps_neutral_keys(self):
        from connector.edoreczenia import edr_paperless
        data = edr_paperless.inbox_start_data(self._version('edr-korespondencja'),
                                              self._meta(), 'msg-1')
        self.assertEqual(data['direction'], 'in')
        self.assertEqual(data['ade_from'], ADE)
        self.assertEqual(data['subject'], 'Wezwanie')
        self.assertEqual(data['thread_id'], 'th-1')
        self.assertNotIn('Nadawca', data)


class CurrentUserFixture:
    """CurrentUser z grupą kancelaria (bez powtarzania konstruktora w testach)."""

    @staticmethod
    def build(user):
        from wf.schemas.wf_schemas import CurrentUser
        return CurrentUser(id=user.id, sub=user.keycloak_sub, username=user.name,
                           email=user.email, display_name=user.name,
                           groups=frozenset({'kancelaria'}))


if __name__ == '__main__':
    unittest.main()
