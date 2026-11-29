# 2026-11-29: obiegi `sprawy/teczka-sprawy` (rejestr teczek, numer nadawany
# krokiem systemowym, słownik `teczki-spraw` dla innych obiegów) i
# `sprawy/dokumenty-sprawy` (wybór teczki z rejestru, numer w teczce i wysyłka
# przez wspólny obieg e-Doręczeń - `sendTask` do `kancelaria/edr-wysylka`).
from __future__ import annotations

import unittest
from datetime import date

from tests.base import ApiTestCase
from tests.fixture_paths import fixture_model
from wf.models import ProcessInstance
from wf.schemas.wf_schemas import CurrentUser

TECZKA_DIR = fixture_model('sprawy', 'teczka-sprawy')
DOKUMENT_DIR = fixture_model('sprawy', 'dokumenty-sprawy')
SEND_MODEL_DIR = fixture_model('kancelaria', 'edr-wysylka')
ADE = 'AE:PL-12345-67890-ABCDE-12'


class SprawyBase(ApiTestCase):

    def prepare(self) -> None:
        user = self.create_user()
        self.current_user = CurrentUser(
            id=user.id, sub=user.keycloak_sub, username=user.name, email=user.email,
            display_name=user.name, groups=frozenset({'kancelaria'}))
        self.user_ref = f'user:{user.id}'
        for folder in (TECZKA_DIR, DOKUMENT_DIR, SEND_MODEL_DIR):
            self.publish(folder)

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

    def my_tasks(self, instance_id: str | None = None) -> list[dict]:
        params = {'process_instance_id': instance_id} if instance_id else None
        return self.client.get('/v1/wf/tasks/my', params=params).json()['items']

    def detail(self, instance_id: str) -> dict:
        response = self.client.get(f'/v1/wf/process-instances/{instance_id}')
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def start(self, key: str, title: str, data: dict) -> str:
        response = self.client.post('/v1/wf/process-instances', json={
            'process_model_key': key, 'title': title, 'data': data})
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()['id']

    def complete(self, instance_id: str, name: str, extra: dict | None = None) -> None:
        """Wykonuje zadanie jak klient formularza: odsyła bieżące pola kroku
        (wymagane pola readonly też muszą wrócić) plus własne wartości."""
        task = next(t for t in self.my_tasks(instance_id) if t['name'] == name)
        form = self.client.get(f"/v1/wf/tasks/{task['id']}/form")
        self.assertEqual(form.status_code, 200, form.text)
        payload = dict(form.json().get('form_data') or {})
        payload.update(extra or {})
        response = self.client.post(f"/v1/wf/tasks/{task['id']}/complete", json={
            'data': payload, 'expected_lock_version': form.json()['process_lock_version']})
        self.assertEqual(response.status_code, 200, response.text)

    def start_teczka(self, title: str = 'Teczka wniosków', **data) -> str:
        payload = {
            'Krótki opis  sprawy': 'Wnioski o stypendium',
            # pola listy (`oneOf`) trzymają kod, metadane pokazują etykietę
            'Dział': '1',
            'Kategoria spraw': 'stypendia',
            'Dane teczki': {'JRWA': '001', 'Kategoria archiwizacji': 'A5'},
            'Systemowe': {'Bieżący rok': str(date.today().year)},
        }
        payload.update(data)
        return self.start('teczka-sprawy', title, payload)

    def open_teczka(self, title: str = 'Teczka wniosków') -> str:
        """Teczka po „Założeniu teczki”: numer nadany, zadanie „Teczka Otwarta”."""
        instance_id = self.start_teczka(title)
        self.complete(instance_id, 'Założenie teczki',
                      {'chosen_path': 'Flow_Zaloz_teczke'})
        return instance_id

    def instances(self, key: str) -> list[ProcessInstance]:
        self.db.expire_all()
        return [i for i in self.db.query(ProcessInstance).all()
                if i.version and i.version.process_model.key == key]


class TeczkaSprawyTest(SprawyBase):
    """Rejestr teczek: numer z kroku systemowego, otwarte teczki w słowniku."""

    def test_new_teczka_gets_number_date_and_owner(self):
        instance_id = self.open_teczka()

        metadata = self.detail(instance_id)['metadata']
        self.assertEqual(metadata['nr_teczki'], '1/' + str(date.today().year))
        self.assertEqual(metadata['rok'], str(date.today().year))
        self.assertEqual(metadata['data_zalozenia'], date.today().isoformat())
        self.assertEqual(metadata['osoba'], self.current_user.display_name)
        self.assertEqual(metadata['dzial'], '1')  # kod z oneOf; etykiety w kolumnach
        self.assertEqual([t['name'] for t in self.my_tasks(instance_id)],
                         ['Teczka Otwarta'])

    def test_second_teczka_gets_next_number(self):
        first = self.open_teczka('Pierwsza')
        second = self.open_teczka('Druga')
        self.assertEqual(self.detail(first)['metadata']['nr_teczki'], '1/' + str(date.today().year))
        self.assertEqual(self.detail(second)['metadata']['nr_teczki'], '2/' + str(date.today().year))

    def test_cancel_path_records_annulled_teczka(self):
        instance_id = self.start_teczka()
        self.complete(instance_id, 'Założenie teczki', {'chosen_path': '__default__'})
        self.assertEqual([t['name'] for t in self.my_tasks(instance_id)], ['Anulowane'])
        self.assertNotIn('nr_teczki', self.detail(instance_id)['metadata'])

    def test_archive_and_restore(self):
        instance_id = self.open_teczka()
        self.complete(instance_id, 'Teczka Otwarta', {'chosen_path': 'Flow_Do_archiwum'})
        self.assertEqual([t['name'] for t in self.my_tasks(instance_id)], ['Archiwum'])
        self.complete(instance_id, 'Archiwum', {'chosen_path': 'Flow_Przywroc'})
        self.assertEqual([t['name'] for t in self.my_tasks(instance_id)],
                         ['Teczka Otwarta'])

    def test_edit_parameters_returns_to_open_teczka(self):
        instance_id = self.open_teczka()
        self.complete(instance_id, 'Teczka Otwarta', {'chosen_path': '__default__'})
        self.assertEqual([t['name'] for t in self.my_tasks(instance_id)],
                         ['Redagowanie Parametrów Teczki'])
        self.complete(instance_id, 'Redagowanie Parametrów Teczki', {'Dział': '2'})
        self.assertEqual([t['name'] for t in self.my_tasks(instance_id)],
                         ['Teczka Otwarta'])
        self.assertEqual(self.detail(instance_id)['metadata']['dzial'], '2')

    def test_card_shows_teczka(self):
        instance_id = self.open_teczka()
        record = self.client.get(f'/v1/wf/process-instances/{instance_id}/record').json()
        self.assertTrue(record['has_form'], record)
        self.assertEqual(record['record_step'], 'Teczka Otwarta')

    def test_dictionary_lists_only_open_teczki(self):
        open_id = self.open_teczka('Otwarta')
        archived = self.open_teczka('Zarchiwizowana')
        self.complete(archived, 'Teczka Otwarta', {'chosen_path': 'Flow_Do_archiwum'})
        self.complete(archived, 'Archiwum', {'chosen_path': '__default__'})

        options = self.client.get('/v1/wf/dictionaries/teczki-spraw').json()
        values = {option['value']: option['label'] for option in options}
        self.assertEqual(list(values), [open_id])
        label = values[open_id]
        self.assertIn(self.detail(open_id)['metadata']['nr_teczki'], label)
        self.assertIn('DZ1', label)


class DokumentySprawyTest(SprawyBase):
    """Dokument: teczka z rejestru, numer w teczce, wysyłka w edr-wysylka."""

    def start_dokument(self, **data) -> str:
        payload = {'Temat': 'Odpowiedź na wniosek', 'Dział': '1',
                   'Krótki opis / treść': 'Treść pisma'}
        payload.update(data)
        return self.start('dokumenty-sprawy', 'Odpowiedź na wniosek', payload)

    def test_document_gets_number_in_teczka_from_register(self):
        teczka_id = self.open_teczka()
        teczka_number = self.detail(teczka_id)['metadata']['nr_teczki']
        instance_id = self.start_dokument()

        self.complete(instance_id, 'Nowy Dokument', {'chosen_path': '__default__'})
        self.assertEqual([t['name'] for t in self.my_tasks(instance_id)],
                         ['Przypisanie teczki'])
        self.complete(instance_id, 'Przypisanie teczki', {
            'Teczka': {'Teczka Sprawy': teczka_id}})

        metadata = self.detail(instance_id)['metadata']
        self.assertEqual(metadata['teczka'], teczka_id)
        self.assertEqual(metadata['sygnatura'], f'{teczka_number}/1')
        self.assertEqual(metadata['temat'], 'Odpowiedź na wniosek')
        self.assertEqual([t['name'] for t in self.my_tasks(instance_id)], ['Redagowanie'])

        # dowiązanie do karty teczki w rejestrze
        record = self.client.get(f'/v1/wf/process-instances/{instance_id}/record').json()
        self.assertEqual(record['form_data']['Teczka']['link'],
                         f'/sprawy/teczki/karta?id={teczka_id}')

    def test_second_document_in_same_teczka_gets_next_number(self):
        teczka_id = self.open_teczka()
        number = self.detail(teczka_id)['metadata']['nr_teczki']

        first = self.start_dokument()
        self.complete(first, 'Nowy Dokument', {'chosen_path': '__default__'})
        self.complete(first, 'Przypisanie teczki', {'Teczka': {'Teczka Sprawy': teczka_id}})

        second = self.start_dokument()
        self.complete(second, 'Nowy Dokument', {'chosen_path': '__default__'})
        self.complete(second, 'Przypisanie teczki', {'Teczka': {'Teczka Sprawy': teczka_id}})

        self.assertEqual(self.detail(first)['metadata']['sygnatura'], f'{number}/1')
        self.assertEqual(self.detail(second)['metadata']['sygnatura'], f'{number}/2')

    def test_document_without_teczka_skips_numbering(self):
        instance_id = self.start_dokument()
        self.complete(instance_id, 'Nowy Dokument',
                      {'chosen_path': 'Flow_Dokument_bez_teczki_sprawy'})
        self.assertEqual([t['name'] for t in self.my_tasks(instance_id)], ['Redagowanie'])
        self.assertNotIn('sygnatura', self.detail(instance_id)['metadata'])

    def test_change_teczka_renumbers_document(self):
        first_teczka = self.open_teczka('Teczka A')
        second_teczka = self.open_teczka('Teczka B')
        instance_id = self.start_dokument()
        self.complete(instance_id, 'Nowy Dokument', {'chosen_path': '__default__'})
        self.complete(instance_id, 'Przypisanie teczki',
                      {'Teczka': {'Teczka Sprawy': first_teczka}})
        self.complete(instance_id, 'Redagowanie', {'chosen_path': 'Flow_Zmiana_teczki'})
        self.assertEqual([t['name'] for t in self.my_tasks(instance_id)], ['Zmiana teczki'])
        self.complete(instance_id, 'Zmiana teczki',
                      {'Teczka': {'Teczka Sprawy': second_teczka}})
        self.assertEqual([t['name'] for t in self.my_tasks(instance_id)], ['Redagowanie'])

        number = self.detail(second_teczka)['metadata']['nr_teczki']
        metadata = self.detail(instance_id)['metadata']
        self.assertEqual(metadata['teczka'], second_teczka)
        self.assertEqual(metadata['sygnatura'], f'{number}/1')

    def test_send_goes_through_shared_edr_obieg(self):
        instance_id = self.start_dokument()
        self.complete(instance_id, 'Nowy Dokument', {'chosen_path': '__default__'})
        teczka_id = self.open_teczka()
        self.complete(instance_id, 'Przypisanie teczki',
                      {'Teczka': {'Teczka Sprawy': teczka_id}})
        self.complete(instance_id, 'Redagowanie', {
            'chosen_path': 'Flow_Wyslij_przez_e_Doreczenia',
            'Doręczenie': {'ade Odbiorcy': ADE}})

        shipments = self.instances('edr-wysylka')
        self.assertEqual(len(shipments), 1)
        summary = shipments[0].summary or {}
        self.assertEqual(summary['subject'], 'Odpowiedź na wniosek')
        self.assertEqual(summary['ade_to'], ADE)
        self.assertEqual(shipments[0].title, 'Dokument: Odpowiedź na wniosek')
        # dokument idzie dalej do archiwum; status doręczenia jest w sprawie wysyłki
        self.assertEqual([t['name'] for t in self.my_tasks(instance_id)], ['Archiwum'])
        self.complete(instance_id, 'Archiwum', {})
        self.assertEqual(self.detail(instance_id)['status'], 'completed')

    def test_send_once_does_not_duplicate_shipment(self):
        instance_id = self.start_dokument()
        self.complete(instance_id, 'Nowy Dokument',
                      {'chosen_path': 'Flow_Dokument_bez_teczki_sprawy'})
        self.complete(instance_id, 'Redagowanie', {'chosen_path': 'Flow_Wyslij_przez_e_Doreczenia'})
        self.complete(instance_id, 'Archiwum', {})
        self.assertEqual(len(self.instances('edr-wysylka')), 1)


if __name__ == '__main__':
    unittest.main()
