# 2026-11-28: obieg `projekty/projekt` od startu do zakończenia - akceptacja
# planu działań prowadzona poza systemem (krok `projekty.akceptacja`), decyzje
# bramek i zarządzenie eksploatacyjne jako osobna sprawa w repozytorium aktów.
from __future__ import annotations

import unittest

from tests.base import ApiTestCase
from tests.fixture_paths import fixture_model
from wf.models import HumanTask, ProcessInstance
from wf.schemas.wf_schemas import CurrentUser


class ProjektFlowTest(ApiTestCase):

    def prepare(self) -> None:
        user = self.create_user()
        self.current_user = CurrentUser(
            id=user.id, sub=user.keycloak_sub, username=user.name, email=user.email,
            display_name=user.name, groups=frozenset({'wf-admin'}))
        # osoba z formularza „Osoba lub grupa” zapisuje się jako `user:<id>`
        self.user_ref = f'user:{user.id}'
        self.publish('regulacje', 'dokumenty')
        self.publish('projekty', 'projekt')

    # --- pomocnicze -------------------------------------------------------

    def publish(self, *parts: str) -> None:
        """Publikuje model z katalogu testowego (`tests/fixtures/models`)."""
        from wf.models import ProcessModel, ProcessModelVersion
        from wf.services.filesystem_sync import sync_folder
        result = sync_folder(self.db, fixture_model(*parts))
        self.assertIn(result.status, ('draft-created', 'unchanged'), result.detail)
        model = self.db.query(ProcessModel).filter(ProcessModel.key == result.key).one()
        version = (self.db.query(ProcessModelVersion)
                   .filter(ProcessModelVersion.process_model_id == model.id)
                   .order_by(ProcessModelVersion.version.desc()).first())
        response = self.client.post(
            f'/v1/wf/process-models/{model.id}/versions/{version.id}/publish')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json().get('warnings'), [], result.key)

    def open_tasks(self, instance_id: str) -> list[HumanTask]:
        self.db.expire_all()
        return [t for t in self.db.query(HumanTask).all()
                if str(t.process_instance_id) == instance_id
                and t.status.value in ('open', 'claimed')]

    def single_task(self, instance_id: str, name: str) -> HumanTask:
        tasks = self.open_tasks(instance_id)
        self.assertEqual([t.name for t in tasks], [name])
        return tasks[0]

    def detail(self, instance_id: str) -> dict:
        response = self.client.get(f'/v1/wf/process-instances/{instance_id}')
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def complete(self, instance_id: str, name: str, data: dict) -> dict:
        task = self.single_task(instance_id, name)
        response = self.client.post(f'/v1/wf/tasks/{task.id}/complete', json={
            'data': data, 'expected_lock_version': self.detail(instance_id)['lock_version']})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def supply(self, instance_id: str, data: dict):
        return self.client.post(f'/v1/wf/process-instances/{instance_id}/input', json={
            'data': data, 'expected_lock_version': self.detail(instance_id)['lock_version']})

    def start(self, data: dict | None = None) -> str:
        payload: dict = {'process_model_key': 'projekt', 'title': 'Cyfryzacja obiegu zamówień',
                         'data': {'Nazwa projektu': 'Cyfryzacja obiegu zamówień'} if data is None else data}
        response = self.client.post('/v1/wf/process-instances', json=payload)
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()['id']

    def to_acceptance(self) -> str:
        """Start -> inicjowanie -> planowanie -> krok akceptacji (poza systemem)."""
        project_id = self.start()
        self.single_task(project_id, 'Inicjowanie projektu')
        self.complete(project_id, 'Inicjowanie projektu', {
            'Nazwa projektu': 'Cyfryzacja obiegu zamówień',
            'Definicja': {'Kierownik projektu': self.user_ref, 'Uczestnicy': self.user_ref}})
        self.complete(project_id, 'Planowanie przebiegu działań i zakupów', {
            'Nazwa projektu': 'Cyfryzacja obiegu zamówień',
            'chosen_path': 'Flow_Do_akceptacji'})
        return project_id

    def to_realisation(self) -> str:
        """Akceptacja zatwierdzona -> „W realizacji” z osobą akceptującą wdrożenie.

        Pole „Kto akceptuje ropoczęcie wdrożenia” jest edytowalne właśnie
        w kroku „W realizacji” (macierz `x-permissions` schematu projektu)."""
        project_id = self.to_acceptance()
        self.assertEqual(self.supply(project_id, {'Akceptacja planu działań': 'zatwierdzona'}).status_code,
                         200)
        self.complete(project_id, 'W realizacji', {
            # „Nazwa projektu” jest w kroku tylko do odczytu, ale pozostaje wymagana
            # (korzeń schematu) - klient formularza odsyła całe wypełnione pole.
            'Nazwa projektu': 'Cyfryzacja obiegu zamówień',
            'Kto akceptuje ropoczęcie wdrożenia': self.user_ref})
        return project_id

    # --- testy ------------------------------------------------------------

    def test_start_form_and_card_show_project(self):
        """Formularz startowy („Nowy projekt”) i karta projektu - ta sama
        mechanika co rejestr systemów IT (`galwork.record_step`)."""
        start_form = self.client.get('/v1/wf/process-models/projekt/start-form').json()
        self.assertIn('Nazwa projektu', start_form['json_schema']['properties'])
        self.assertIn('Nazwa projektu', start_form['json_schema']['required'])

        without_name = self.client.post('/v1/wf/process-instances', json={
            'process_model_key': 'projekt', 'title': 'Projekt bez nazwy'})
        self.assertEqual(without_name.status_code, 422, without_name.text)

        project_id = self.start()
        record = self.client.get(f'/v1/wf/process-instances/{project_id}/record')
        self.assertEqual(record.status_code, 200, record.text)
        card = record.json()
        self.assertTrue(card['has_form'], card)
        self.assertEqual(card['record_step'], 'W realizacji')
        self.assertEqual(card['json_schema'].get('readOnly'), True)
        for field in ('Nazwa projektu', 'Definicja', 'Efekty', 'Lista działań'):
            self.assertIn(field, card['json_schema']['properties'], field)
        self.assertEqual(card['form_data'].get('Nazwa projektu'), 'Cyfryzacja obiegu zamówień')

    def test_my_tasks_filtered_by_instance(self):
        """`GET /tasks/my?process_instance_id=` - „Twoje zadanie w tej sprawie”
        na karcie obiektu rejestru (zadanie bieżącego kroku z formularzem
        i wyborem ścieżki, bez wchodzenia do skrzynki `/tasks`)."""
        first = self.start()
        self.start({'Nazwa projektu': 'Drugi projekt'})
        everything = self.client.get('/v1/wf/tasks/my').json()
        self.assertEqual(everything['total'], 2, everything)

        only = self.client.get('/v1/wf/tasks/my', params={'process_instance_id': first}).json()
        self.assertEqual([t['name'] for t in only['items']], ['Inicjowanie projektu'])
        self.assertEqual([t['process_instance_id'] for t in only['items']], [first])
        self.assertEqual(only['total'], 1)

        # zadanie bieżącego kroku ma formularz z polem ścieżki (bramka za krokiem)
        task_id = only['items'][0]['id']
        form = self.client.get(f'/v1/wf/tasks/{task_id}/form').json()
        self.assertIn('Definicja', form['json_schema']['properties'])
        self.assertIn('chosen_path', form['json_schema']['properties'])

    def test_step_names_match_form_permissions(self):
        """Kroki użytkownika noszą nazwy z macierzy `x-permissions` - inaczej
        hub wyciąłby z formularza wszystkie pola."""
        project_id = self.start()
        self.assertEqual([t.name for t in self.open_tasks(project_id)], ['Inicjowanie projektu'])
        form = self.client.get(
            f'/v1/wf/tasks/{self.single_task(project_id, "Inicjowanie projektu").id}/form').json()
        self.assertIn('Nazwa projektu', form['json_schema']['properties'])
        self.assertIn('Definicja', form['json_schema']['properties'])

    def test_acceptance_outside_system_waits_for_user(self):
        project_id = self.to_acceptance()
        detail = self.detail(project_id)
        request = detail['input_request']
        self.assertIsNotNone(request, detail)
        self.assertEqual(request['step'], 'Akceptacja planu działań')
        self.assertEqual([f['key'] for f in request['fields']], ['Akceptacja planu działań'])
        self.assertEqual([f['title'] for f in request['fields']], ['Akceptacja planu działań'])
        self.assertIn('zatwierdzona', detail['error_message'])
        # krok systemowy nie tworzy zadania użytkownika
        self.assertEqual(self.open_tasks(project_id), [])

    def test_approved_plan_goes_to_realisation(self):
        project_id = self.to_acceptance()
        response = self.supply(project_id, {'Akceptacja planu działań': 'zatwierdzona'})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIsNone(self.detail(project_id)['input_request'])
        self.assertEqual([t.name for t in self.open_tasks(project_id)], ['W realizacji'])

    def test_rejected_plan_returns_to_planning(self):
        project_id = self.to_acceptance()
        self.assertEqual(self.supply(project_id, {'Akceptacja planu działań': 'do poprawy'}).status_code,
                         200)
        self.assertEqual([t.name for t in self.open_tasks(project_id)],
                         ['Planowanie przebiegu działań i zakupów'])

    def test_unknown_acceptance_result_asks_again(self):
        project_id = self.to_acceptance()
        response = self.supply(project_id, {'Akceptacja planu działań': 'zobaczymy'})
        self.assertEqual(response.status_code, 200, response.text)
        detail = self.detail(project_id)
        self.assertIn('Nierozpoznany', detail['error_message'])
        self.assertIsNotNone(detail['input_request'])

    def test_exploitation_starts_act_case_and_ends_project(self):
        project_id = self.to_realisation()
        self.complete(project_id, 'Akceptacja wykonania', {'chosen_path': 'Flow_0tc0bhh'})
        self.complete(project_id, 'Wdrożenie', {'chosen_path': 'Flow_Zakonczono_wdrozenie'})

        # „Eksploatacja”: sendTask zakłada sprawę w repozytorium aktów
        children = [i for i in self.db.query(ProcessInstance).all()
                    if str(i.parent_instance_id) == project_id]
        self.assertEqual(len(children), 1, [i.title for i in children])
        act = self.detail(str(children[0].id))
        self.assertEqual(act['process_model_key'], 'dokumenty')
        self.assertEqual(act['title'], 'Zarządzenie - eksploatacja: Cyfryzacja obiegu zamówień')
        self.assertEqual(act['summary'].get('Tytuł dokumentu'), 'Cyfryzacja obiegu zamówień')
        # dowiązanie aktu do projektu: pole „Projekt wdrożenia” = sprawa projektu
        self.assertEqual(act['summary'].get('Projekt wdrożenia'), project_id)
        self.assertEqual(act['metadata'].get('projekt'), project_id)

        # „Zakończony”: decyzja kończy sprawę (wcześniej nie było wyjścia do końca)
        self.complete(project_id, 'Zakończony', {
            'Nazwa projektu': 'Cyfryzacja obiegu zamówień',
            'chosen_path': 'Flow_Zakoncz_projekt'})
        self.assertEqual(self.detail(project_id)['status'], 'completed')

    def test_finished_project_can_return_to_planning(self):
        project_id = self.to_realisation()
        self.complete(project_id, 'Akceptacja wykonania', {'chosen_path': 'Flow_0tc0bhh'})
        self.complete(project_id, 'Wdrożenie', {'chosen_path': 'Flow_Zakonczono_wdrozenie'})
        self.complete(project_id, 'Zakończony', {
            'Nazwa projektu': 'Cyfryzacja obiegu zamówień',
            'chosen_path': 'Flow_Wroc_do_planowania'})
        self.assertEqual([t.name for t in self.open_tasks(project_id)], ['Inicjowanie projektu'])
        self.assertEqual(self.detail(project_id)['status'], 'running')

    def test_second_exploitation_does_not_create_another_act(self):
        """`startOnce` na sendTasku: powrót do planowania i ponowne wdrożenie nie
        zakłada drugiej sprawy w repozytorium aktów."""
        project_id = self.to_realisation()
        self.complete(project_id, 'Akceptacja wykonania', {'chosen_path': 'Flow_0tc0bhh'})
        self.complete(project_id, 'Wdrożenie', {'chosen_path': 'Flow_Zakonczono_wdrozenie'})
        self.complete(project_id, 'Zakończony', {
            'Nazwa projektu': 'Cyfryzacja obiegu zamówień',
            'chosen_path': 'Flow_Wroc_do_planowania'})

        self.complete(project_id, 'Inicjowanie projektu', {
            'Nazwa projektu': 'Cyfryzacja obiegu zamówień'})
        self.complete(project_id, 'Planowanie przebiegu działań i zakupów', {
            'Nazwa projektu': 'Cyfryzacja obiegu zamówień',
            'chosen_path': 'Flow_Do_akceptacji'})
        self.supply(project_id, {'Akceptacja planu działań': 'zatwierdzona'})
        self.complete(project_id, 'W realizacji', {'Nazwa projektu': 'Cyfryzacja obiegu zamówień'})
        self.complete(project_id, 'Akceptacja wykonania', {'chosen_path': 'Flow_0tc0bhh'})
        self.complete(project_id, 'Wdrożenie', {'chosen_path': 'Flow_Zakonczono_wdrozenie'})

        children = [i for i in self.db.query(ProcessInstance).all()
                    if str(i.parent_instance_id) == project_id]
        self.assertEqual(len(children), 1, [i.title for i in children])


if __name__ == '__main__':
    unittest.main()
