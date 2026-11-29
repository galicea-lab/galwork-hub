# 2026-11-28: wybór osoby lub grupy w formularzu kieruje kolejny krok.
# Pole „Osoba lub grupa” (GET /v1/wf/users) zapisuje `user:<id>` albo
# `group:<uuid jednostki>`; zmienna `${'Sekcja.Pole'}` w assignee /
# candidateGroups następnego userTask przenosi tę wartość do przypisania.
from __future__ import annotations

import unittest

from tests.base import ApiTestCase
from wf.engine import UNRESOLVED_PRINCIPAL, TaskAssignment
from wf.models import HumanTask, OrgMembership, OrgUnit
from wf.schemas.wf_schemas import CurrentUser, PrincipalType

BPMN = '''<?xml version="1.0" encoding="UTF-8"?>
<bpmn:definitions xmlns:bpmn="http://www.omg.org/spec/BPMN/20100524/MODEL"
    xmlns:flowable="http://flowable.org/bpmn" id="d" targetNamespace="x">
  <bpmn:process id="Process_Opinia" isExecutable="true">
    <bpmn:startEvent id="s" />
    <bpmn:sequenceFlow id="Flow_Wybor" sourceRef="s" targetRef="t_wybor" />
    <bpmn:userTask id="t_wybor" name="Wybór opiniującego" flowable:candidateGroups="sekretariat" />
    <bpmn:sequenceFlow id="Flow_Opinia" sourceRef="t_wybor" targetRef="t_opinia" />
    <bpmn:userTask id="t_opinia" name="Opinia" flowable:assignee="${'Dane wniosku.Opiniujący'}" />
    <bpmn:sequenceFlow id="Flow_Akceptacja" sourceRef="t_opinia" targetRef="t_akceptacja" />
    <bpmn:userTask id="t_akceptacja" name="Akceptacja zespołu"
        flowable:candidateGroups="${'Dane wniosku.Zespół'}" />
    <bpmn:sequenceFlow id="Flow_Koniec" sourceRef="t_akceptacja" targetRef="e" />
    <bpmn:endEvent id="e" />
  </bpmn:process>
</bpmn:definitions>'''


class TaskAssignmentChoiceTest(ApiTestCase):

  def prepare(self) -> None:
    self.secretary = self.create_user(email='s@example.com', name='sekretarz', keycloak_sub='sub-s')
    self.anna = self.create_user(email='anna@example.com', name='anna', keycloak_sub='sub-a')
    self.bob = self.create_user(email='bob@example.com', name='bob', keycloak_sub='sub-b')
    self.other = self.create_user(email='o@example.com', name='obcy', keycloak_sub='sub-o')
    self.team = OrgUnit(code='ZO', name='Zespół opiniujący', keycloak_group='/zespoly/opinie')
    self.section = OrgUnit(code='SK', name='Sekcja kadr')          # bez grupy Keycloak
    self.db.add_all([self.team, self.section])
    self.db.flush()
    self.db.add(OrgMembership(user_id=self.bob.id, org_unit_id=self.section.id))
    self.db.commit()
    self.create_process_model(key='opinia', bpmn=BPMN, bpmn_process_id='Process_Opinia')

  def act(self, user, *groups) -> None:
    self.current_user = CurrentUser(id=user.id, sub=user.keycloak_sub, username=user.name,
                                    email=user.email, display_name=user.name, groups=frozenset(groups))

  def start(self) -> str:
    self.act(self.secretary, 'sekretariat')
    response = self.client.post('/v1/wf/process-instances',
                                json={'process_model_key': 'opinia', 'title': 'Wniosek'})
    self.assertEqual(response.status_code, 201, response.text)
    return response.json()['id']

  def open_task(self, instance_id: str) -> HumanTask:
    self.db.expire_all()
    return next(t for t in self.db.query(HumanTask).all()
                if str(t.process_instance_id) == instance_id and t.status.value == 'open')

  def complete(self, instance_id: str, data: dict | None = None):
    task = self.open_task(instance_id)
    # z bazy - osoba spoza sprawy nie może jej odczytać przez API
    lock = task.process_instance.lock_version
    return self.client.post(f'/v1/wf/tasks/{task.id}/complete',
                            json={'data': data or {}, 'expected_lock_version': lock})

  def candidates(self, instance_id: str) -> set[tuple[str, str]]:
    task = self.open_task(instance_id)
    return {(c.principal_type.value, c.principal_value) for c in task.candidates}

  def my_task_names(self) -> list[str]:
    response = self.client.get('/v1/wf/tasks/my')
    self.assertEqual(response.status_code, 200, response.text)
    return [item['name'] for item in response.json()['items']]

  def choose(self, instance_id: str, person: str, team: str) -> None:
    response = self.complete(instance_id, {'Dane wniosku': {'Opiniujący': person, 'Zespół': team}})
    self.assertEqual(response.status_code, 200, response.text)

  def test_chosen_person_then_chosen_group_get_the_steps(self):
    instance_id = self.start()
    self.choose(instance_id, f'user:{self.anna.id}', f'group:{self.team.id}')

    self.assertEqual(self.candidates(instance_id), {(PrincipalType.USER.value, f'user:{self.anna.id}')})
    self.act(self.other)
    self.assertNotIn('Opinia', self.my_task_names())
    self.assertEqual(self.complete(instance_id).status_code, 403)
    self.act(self.anna)
    self.assertIn('Opinia', self.my_task_names())
    self.assertEqual(self.complete(instance_id).status_code, 200)

    # jednostka z grupą Keycloak -> grupa (ostatni człon ścieżki, jak w tokenie)
    self.assertEqual(self.candidates(instance_id), {(PrincipalType.GROUP.value, 'opinie')})
    self.act(self.anna)
    self.assertEqual(self.complete(instance_id).status_code, 403)
    self.act(self.other, 'opinie')
    self.assertIn('Akceptacja zespołu', self.my_task_names())
    self.assertEqual(self.complete(instance_id).status_code, 200)

  def test_unit_without_keycloak_group_goes_to_its_members(self):
    instance_id = self.start()
    self.choose(instance_id, f'user:{self.anna.id}', f'group:{self.section.id}')
    self.act(self.anna)
    self.assertEqual(self.complete(instance_id).status_code, 200)
    self.assertEqual(self.candidates(instance_id), {(PrincipalType.USER.value, f'user:{self.bob.id}')})
    self.act(self.bob)
    self.assertEqual(self.complete(instance_id).status_code, 200)

  def test_group_chosen_for_person_field_and_unknown_unit(self):
    instance_id = self.start()
    # w polu osoby wybrano jednostkę - zadanie dostają jej członkowie, nie „nikt”
    self.choose(instance_id, f'group:{self.section.id}', 'group:00000000-0000-0000-0000-000000000000')
    self.assertEqual(self.candidates(instance_id), {(PrincipalType.USER.value, f'user:{self.bob.id}')})
    self.act(self.bob)
    self.assertEqual(self.complete(instance_id).status_code, 200)
    # nieznana jednostka - nikt (jak zmienna bez wartości)
    self.assertEqual(self.candidates(instance_id), {(PrincipalType.GROUP.value, UNRESOLVED_PRINCIPAL)})


class QuotedVariableTest(unittest.TestCase):

  def test_quoted_field_names(self):
    data = {'Dane wniosku': {'Opiniujący': 'anna'}, 'Pole.z kropką': ['g1', 'g2']}
    self.assertEqual(TaskAssignment(assignee="${'Dane wniosku.Opiniujący'}").resolve(data).assignee, 'anna')
    self.assertEqual(TaskAssignment(assignee='${"Dane wniosku.Opiniujący"}').resolve(data).assignee, 'anna')
    # klucz z kropką wprost ma pierwszeństwo przed ścieżką sekcji
    self.assertEqual(TaskAssignment(candidate_groups=("${'Pole.z kropką'}",)).resolve(data).candidate_groups,
                     ('g1', 'g2'))
    self.assertTrue(TaskAssignment(assignee="${'Dane wniosku.Opiniujący'}").is_dynamic)
    # bez cudzysłowu nazwa z polskim znakiem nie jest zmienną - zostaje dosłownie
    self.assertEqual(TaskAssignment(assignee='${Opiniujący}').resolve(data).assignee, '${Opiniujący}')

  def test_allows_user_id_alias(self):
    assignment = TaskAssignment(candidate_users=('user:7',))
    self.assertTrue(assignment.allows('anna', (), aliases=('user:7',)))
    self.assertFalse(assignment.allows('anna', (), aliases=('user:8',)))


if __name__ == '__main__':
  unittest.main()
