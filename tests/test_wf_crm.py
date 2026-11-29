# 2026-11-28: obszar CRM (galwork-models/crm) - kontakt, szansa, oferta,
# aktywność. Test sprawdza publikację modeli, przypisania z formularza
# (`${'…'}`), decyzje bramek, przekazanie kontaktu do szansy (sendTask)
# i wysyłkę oferty przez e-Doręczenia (sendTask do `edr-wysylka`).
from __future__ import annotations

import unittest

from tests.base import ApiTestCase
from tests.fixture_paths import fixture_model
from wf.models import ProcessInstance
from wf.schemas.wf_schemas import CurrentUser

CRM_DIRS = [fixture_model('crm', name) for name in
            ('kontakt', 'szansa-sprzedazowa', 'oferta', 'aktywnosc')]
ADE = 'AE:PL-12345-67890-ABCDE-12'


class CrmTest(ApiTestCase):

    def prepare(self) -> None:
        user = self.create_user()
        self.current_user = CurrentUser(
            id=user.id, sub=user.keycloak_sub, username=user.name, email=user.email,
            display_name=user.name, groups=frozenset({'crm'}))
        self.user_ref = f'user:{user.id}'
        for folder in CRM_DIRS + [fixture_model('kancelaria', 'edr-wysylka')]:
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

    def my_tasks(self) -> list[dict]:
        return self.client.get('/v1/wf/tasks/my').json()['items']

    def detail(self, instance_id: str) -> dict:
        response = self.client.get(f'/v1/wf/process-instances/{instance_id}')
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def start(self, key: str, title: str, data: dict) -> str:
        response = self.client.post('/v1/wf/process-instances', json={
            'process_model_key': key, 'title': title, 'data': data})
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()['id']

    def complete(self, instance_id: str, name: str, data: dict) -> None:
        task = next(t for t in self.my_tasks() if t['name'] == name)
        response = self.client.post(f"/v1/wf/tasks/{task['id']}/complete", json={
            'data': data, 'expected_lock_version': task['process_instance_lock_version']})
        self.assertEqual(response.status_code, 200, response.text)

    def instances(self, key: str) -> list[ProcessInstance]:
        self.db.expire_all()
        return [i for i in self.db.query(ProcessInstance).all()
                if i.version and i.version.process_model.key == key]

    def registry(self) -> dict:
        return {f['key']: f for f in self.client.get(
            '/v1/wf/process-models/crm-kontakt/metadata-fields').json()}

    # --- kontakt -> szansa ------------------------------------------------

    def test_kontakt_qualification_moves_to_szansa(self):
        instance_id = self.start('crm-kontakt', 'Anna Nowak - Urząd Miasta', {
            'Kontakt': {'Osoba': 'Anna Nowak', 'Firma': 'Urząd Miasta',
                        'Email': 'a.nowak@um.gov.pl'},
            'Źródło i potrzeba': {'Źródło': 'polecenie',
                                  'Opis potrzeby': 'Wdrożenie obiegu wniosków'},
            'Opieka': {'Opiekun': self.user_ref}})
        self.complete(instance_id, 'Nowy kontakt', {
            'Kontakt': {'Osoba': 'Anna Nowak', 'Firma': 'Urząd Miasta',
                        'Email': 'a.nowak@um.gov.pl'},
            'Opieka': {'Opiekun': self.user_ref}})
        # kwalifikacja: przypisanie do opiekuna z formularza, domyślna ścieżka „Do szansy”
        self.complete(instance_id, 'Kwalifikacja kontaktu', {
            'Kwalifikacja': {'Ocena potencjału': 'wysoki', 'Budżet': 250000,
                             'Notatka z rozmowy': 'Chcą pilotażu w tym kwartale'}})

        shipments = self.instances('crm-szansa-sprzedazowa')
        self.assertEqual(len(shipments), 1)
        summary = shipments[0].summary or {}
        self.assertEqual(summary['Szansa']['Kontrahent'], 'Urząd Miasta')
        self.assertEqual(summary['Szansa']['Osoba kontaktowa'], 'Anna Nowak')
        self.assertEqual(summary['Szansa']['Opis'], 'Wdrożenie obiegu wniosków')
        self.assertEqual(summary['Wartość i etap']['Wartość szacunkowa'], 250000)
        self.assertEqual(summary['Opieka']['Opiekun'], self.user_ref)
        self.assertEqual(str(shipments[0].parent_instance_id), instance_id)

        metadata = self.detail(instance_id)['metadata']
        self.assertEqual(metadata['firma'], 'Urząd Miasta')
        self.assertEqual(metadata['ocena'], 'wysoki')
        self.assertIn('opiekun', metadata)

        self.complete(instance_id, 'Archiwum kontaktów', {})
        self.assertEqual(self.detail(instance_id)['status'], 'completed')

    def test_rejected_contact_goes_to_archive(self):
        instance_id = self.start('crm-kontakt', 'Kontakt niekwalifikowany', {
            'Kontakt': {'Osoba': 'Jan Kowalski'}, 'Opieka': {'Opiekun': self.user_ref}})
        self.complete(instance_id, 'Nowy kontakt', {
            'Kontakt': {'Osoba': 'Jan Kowalski'}, 'Opieka': {'Opiekun': self.user_ref}})
        self.complete(instance_id, 'Kwalifikacja kontaktu', {
            'chosen_path': 'Flow_Odrzuc',
            'Kwalifikacja': {'Ocena potencjału': 'niski'}})
        self.assertEqual([t['name'] for t in self.my_tasks()], ['Odrzucony kontakt'])
        self.complete(instance_id, 'Odrzucony kontakt', {
            'Odrzucenie': {'Przyczyna odrzucenia': 'Brak budżetu w tym roku'}})
        self.complete(instance_id, 'Archiwum kontaktów', {})
        self.assertEqual(self.instances('crm-szansa-sprzedazowa'), [])

    # --- szansa: wygrana i przegrana -------------------------------------

    def test_szansa_negotiation_and_win(self):
        instance_id = self.start('crm-szansa-sprzedazowa', 'Cyfryzacja wniosków - Urząd Miasta', {
            'Szansa': {'Kontrahent': 'Urząd Miasta', 'Opis': 'Wdrożenie obiegu'},
            'Wartość i etap': {'Wartość szacunkowa': 250000,
                               'Planowana data zamknięcia': '2026-12-15'},
            'Opieka': {'Opiekun': self.user_ref}})
        self.complete(instance_id, 'Nowa szansa', {
            'Szansa': {'Kontrahent': 'Urząd Miasta', 'Opis': 'Wdrożenie obiegu'},
            'Wartość i etap': {'Wartość szacunkowa': 250000, 'Etap': 'oferta',
                               'Prawdopodobieństwo': '50'},
            'Opieka': {'Opiekun': self.user_ref}})
        self.complete(instance_id, 'Praca z szansą', {
            'Praca': {'Notatka': 'Oferta wysłana, czekamy na decyzję'}})
        self.complete(instance_id, 'Negocjacje', {
            'Praca': {'Notatka': 'Uzgodniono warunki'}})
        self.complete(instance_id, 'Szansa wygrana', {
            'Wynik': {'Wartość rzeczywista': 240000, 'Data zamknięcia': '2026-12-10',
                      'Umowa': 'link do umowy'}})

        metadata = self.detail(instance_id)['metadata']
        self.assertEqual(metadata['kontrahent'], 'Urząd Miasta')
        self.assertEqual(metadata['etap'], 'oferta')
        self.assertEqual(metadata['prawdopodobienstwo'], '50')

        self.complete(instance_id, 'Archiwum szans', {})
        self.assertEqual(self.detail(instance_id)['status'], 'completed')

    def test_szansa_lost_keeps_reason(self):
        instance_id = self.start('crm-szansa-sprzedazowa', 'Przegrana', {
            'Szansa': {'Kontrahent': 'Firma X'},
            'Wartość i etap': {'Wartość szacunkowa': 50000},
            'Opieka': {'Opiekun': self.user_ref}})
        self.complete(instance_id, 'Nowa szansa', {
            'Szansa': {'Kontrahent': 'Firma X'},
            'Wartość i etap': {'Wartość szacunkowa': 50000},
            'Opieka': {'Opiekun': self.user_ref}})
        self.complete(instance_id, 'Praca z szansą', {'chosen_path': 'Flow_Zamknij_przegrana'})
        self.complete(instance_id, 'Szansa przegrana', {
            'Wynik': {'Przyczyna przegranej': 'cena', 'Data zamknięcia': '2026-11-30'}})
        self.assertEqual(self.detail(instance_id)['metadata']['wynik'], 'cena')

    # --- oferta -> wysyłka e-Doręczeniami ---------------------------------

    def test_offer_acceptance_starts_edr_shipment(self):
        instance_id = self.start('crm-oferta', 'Oferta na obieg wniosków', {
            'Oferta': {'Kontrahent': 'Urząd Miasta', 'Osoba kontaktowa': 'Anna Nowak',
                       'Przedmiot oferty': 'Wdrożenie obiegu wniosków',
                       'Wartość netto': 120000, 'Termin ważności': '2026-12-31'},
            'Wysyłka': {'Adres e-Doręczeń': ADE, 'Opiekun': self.user_ref},
            'Akceptacja': {'Kierownik CRM': self.user_ref}})
        self.complete(instance_id, 'Nowa oferta', {
            'Oferta': {'Kontrahent': 'Urząd Miasta', 'Przedmiot oferty': 'Wdrożenie obiegu',
                       'Wartość netto': 120000, 'Wartość brutto': 147600,
                       'Termin ważności': '2026-12-31'},
            'Wysyłka': {'Adres e-Doręczeń': ADE, 'Opiekun': self.user_ref,
                        'Dokumenty oferty (Paperless ID)': [1042]},
            'Akceptacja': {'Kierownik CRM': self.user_ref}})
        # akceptacja kierownika (przypisanie z formularza) -> sendTask do edr-wysylka
        self.complete(instance_id, 'Akceptacja oferty', {
            'Akceptacja': {'Uwagi akceptacji': 'Warunki zaakceptowane'},
        })

        shipments = self.instances('edr-wysylka')
        self.assertEqual(len(shipments), 1)
        summary = shipments[0].summary or {}
        self.assertEqual(summary['ade_to'], ADE)
        self.assertEqual(summary['odbiorca'], 'Urząd Miasta')
        self.assertEqual(summary['subject'], 'Wdrożenie obiegu')
        self.assertEqual(summary['paperless_document_ids'], [1042])
        self.assertEqual(str(shipments[0].parent_instance_id), instance_id)

        self.complete(instance_id, 'Oferta wysłana', {
            'Wynik': {'Data przyjęcia': '2026-12-05', 'Uwagi końcowe': 'Przyjęta'}})
        self.complete(instance_id, 'Oferta przyjęta', {
            'Wynik': {'Data przyjęcia': '2026-12-05'}})
        self.complete(instance_id, 'Archiwum ofert', {})
        self.assertEqual(self.detail(instance_id)['status'], 'completed')

    def test_offer_rejection_needs_no_shipment(self):
        instance_id = self.start('crm-oferta', 'Oferta odrzucona', {
            'Oferta': {'Kontrahent': 'Firma Y', 'Przedmiot oferty': 'Audyt'},
            'Wysyłka': {'Adres e-Doręczeń': ADE, 'Opiekun': self.user_ref},
            'Akceptacja': {'Kierownik CRM': self.user_ref}})
        self.complete(instance_id, 'Nowa oferta', {})
        self.complete(instance_id, 'Akceptacja oferty', {'chosen_path': 'Flow_Anuluj'})
        self.complete(instance_id, 'Archiwum ofert', {})
        self.assertEqual(self.instances('edr-wysylka'), [])
        self.assertEqual(self.detail(instance_id)['status'], 'completed')

    # --- aktywność (dziennik kontaktów) -----------------------------------

    def test_activity_log_and_card(self):
        instance_id = self.start('crm-aktywnosc', 'Telefon do Anny Nowak', {
            'Aktywność': {'Data': '2026-11-27', 'Typ': 'telefon',
                          'Kontrahent': 'Urząd Miasta', 'Opis': 'Ustalenia po spotkaniu'},
            'Opieka': {'Opiekun': self.user_ref}})
        self.complete(instance_id, 'Rejestracja aktywności', {
            'Aktywność': {'Data': '2026-11-27', 'Typ': 'telefon',
                          'Kontrahent': 'Urząd Miasta', 'Opis': 'Ustalenia po spotkaniu',
                          'Następny krok': 'Przesłać ofertę'},
            'Opieka': {'Opiekun': self.user_ref}})
        record = self.client.get(f'/v1/wf/process-instances/{instance_id}/record').json()
        self.assertTrue(record['has_form'], record)
        self.assertEqual(record['record_step'], 'Rejestr aktywności')
        self.assertEqual(record['form_data']['Aktywność']['Typ'], 'telefon')
        self.complete(instance_id, 'Rejestr aktywności', {})
        metadata = self.detail(instance_id)['metadata']
        self.assertEqual(metadata['typ'], 'telefon')
        self.assertEqual(metadata['kontrahent'], 'Urząd Miasta')

    # --- rejestr/karta modeli ---------------------------------------------

    def test_registers_describe_crm(self):
        self.assertEqual(sorted(self.registry()), ['email', 'firma', 'ocena', 'opiekun',
                                                    'osoba', 'zrodlo'])
        fields = {f['key']: f for f in self.client.get(
            '/v1/wf/process-models/crm-szansa-sprzedazowa/metadata-fields').json()}
        self.assertIn('kontrahent', fields)
        self.assertIn('etap', fields)
        self.assertIn('wynik', fields)

    def test_every_crm_model_has_start_form(self):
        # 2026-11-28: karta rejestru otwiera `/crm/szanse/nowy` przez
        # formularz startowy; pusty schemat (np. po zmianie nazwy modelu, gdy
        # BPMN nadal wskazywał stary plik) dawał komunikat „Model … nie ma
        # opublikowanego formularza startowego”.
        for key in ('crm-kontakt', 'crm-szansa-sprzedazowa', 'crm-oferta', 'crm-aktywnosc'):
            response = self.client.get(f'/v1/wf/process-models/{key}/start-form')
            self.assertEqual(response.status_code, 200, response.text)
            properties = response.json().get('json_schema', {}).get('properties')
            self.assertTrue(properties, f'{key}: brak formularza startowego')


if __name__ == '__main__':
    unittest.main()
