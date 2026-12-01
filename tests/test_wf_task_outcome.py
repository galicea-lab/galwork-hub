# 2026-11-30: skutek wykonania zadania - GET /v1/wf/tasks/{id}/outcome.
from __future__ import annotations

import unittest

from tests.base import ApiTestCase
from tests.test_wf_instance_metadata import NS
from wf.models import HumanTask
from wf.schemas.wf_schemas import CurrentUser

BPMN = f'''<?xml version="1.0" encoding="UTF-8"?>
<bpmn:definitions {NS} xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
  xmlns:camunda="http://camunda.org/schema/1.0/bpmn" id="d" targetNamespace="x">
  <bpmn:process id="Process_Skutek" isExecutable="true">
    <bpmn:startEvent id="s" name="Start" />
    <bpmn:sequenceFlow id="f1" sourceRef="s" targetRef="t1" />
    <bpmn:userTask id="t1" name="Kwalifikacja" camunda:candidateGroups="it" />
    <bpmn:sequenceFlow id="f2" sourceRef="t1" targetRef="gw" />
    <bpmn:exclusiveGateway id="gw" default="Flow_Dalej" />
    <bpmn:sequenceFlow id="Flow_Dalej" name="Do realizacji" sourceRef="gw" targetRef="t2" />
    <bpmn:sequenceFlow id="Flow_Odrzuc" name="Odrzuć" sourceRef="gw" targetRef="e">
      <bpmn:conditionExpression xsi:type="bpmn:tFormalExpression">chosen_path == 'Flow_Odrzuc'</bpmn:conditionExpression>
    </bpmn:sequenceFlow>
    <bpmn:userTask id="t2" name="Realizacja" camunda:candidateGroups="serwis" />
    <bpmn:sequenceFlow id="f3" sourceRef="t2" targetRef="send" />
    <bpmn:sendTask id="send" name="Wpis do rejestru"><bpmn:extensionElements><spiffworkflow:properties>
      <spiffworkflow:property name="startProcess" value="nieopublikowany" />
    </spiffworkflow:properties></bpmn:extensionElements></bpmn:sendTask>
    <bpmn:sequenceFlow id="f4" sourceRef="send" targetRef="e" />
    <bpmn:endEvent id="e" />
  </bpmn:process>
</bpmn:definitions>'''


class TaskOutcomeTest(ApiTestCase):

    def prepare(self) -> None:
        self.users = {n: self.create_user(email=f'{n}@example.com', name=n, keycloak_sub=f'sub-{n}')
                      for n in ('admin', 'autor', 'it1', 'serwis1', 'obcy')}
        self.act('admin', 'wf-admin')
        files = [{'file_name': 'skutek.bpmn', 'file_type': 'bpmn', 'content': BPMN}]
        model = self.client.post('/v1/wf/process-models', json={'key': 'skutek', 'name': 'skutek'}).json()
        version = self.client.post(f"/v1/wf/process-models/{model['id']}/versions",
                                   json={'bpmn_process_id': 'Process_Skutek', 'files': files})
        self.assertEqual(version.status_code, 201, version.text)
        self.client.post(f"/v1/wf/process-models/{model['id']}/versions/{version.json()['id']}/publish")

    def act(self, name: str, *groups: str) -> None:
        user = self.users[name]
        self.current_user = CurrentUser(id=user.id, sub=user.keycloak_sub, username=name, email=user.email,
                                        display_name=name, groups=frozenset(groups))

    def start(self) -> str:
        self.act('autor')
        response = self.client.post('/v1/wf/process-instances', json={
            'process_model_key': 'skutek', 'title': 'Sprawa', 'data': {}})
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()['id']

    def task(self, instance: str, name: str) -> HumanTask:
        self.db.expire_all()
        return next(t for t in self.db.query(HumanTask).all()
                    if str(t.process_instance_id) == instance and t.name == name)

    def complete(self, task: HumanTask, data: dict) -> None:
        lock = self.client.get(f'/v1/wf/tasks/{task.id}').json()['process_instance_lock_version']
        response = self.client.post(f'/v1/wf/tasks/{task.id}/complete',
                                    json={'data': data, 'expected_lock_version': lock})
        self.assertEqual(response.status_code, 200, response.text)

    def outcome(self, task: HumanTask, status: int = 200) -> dict:
        response = self.client.get(f'/v1/wf/tasks/{task.id}/outcome')
        self.assertEqual(response.status_code, status, response.text)
        return response.json()

    def test_next_step_with_group_and_decision(self):
        instance = self.start()
        self.act('it1', 'it')
        first = self.task(instance, 'Kwalifikacja')
        self.outcome(first, 409)                                  # jeszcze niewykonane
        self.complete(first, {'chosen_path': '__default__'})
        result = self.outcome(first)
        self.assertEqual(result['decision'], 'Do realizacji')
        self.assertFalse(result['finished'])
        self.assertEqual(result['next_steps'], [{'name': 'Realizacja', 'assigned': ['grupa serwis']}])
        self.assertEqual(result['summary'], 'Wybrano: „Do realizacji”. Sprawa przeszła do: „Realizacja” (grupa serwis).')

    def test_rejection_finishes_case(self):
        instance = self.start()
        self.act('it1', 'it')
        first = self.task(instance, 'Kwalifikacja')
        self.complete(first, {'chosen_path': 'Flow_Odrzuc'})
        result = self.outcome(first)
        self.assertTrue(result['finished'])
        self.assertEqual(result['next_steps'], [])
        self.assertEqual(result['summary'], 'Wybrano: „Odrzuć”. Sprawa zakończona.')

    def test_failed_child_start_is_reported_and_access(self):
        instance = self.start()
        self.act('it1', 'it')
        self.complete(self.task(instance, 'Kwalifikacja'), {'chosen_path': '__default__'})
        self.act('serwis1', 'serwis')
        second = self.task(instance, 'Realizacja')
        self.complete(second, {})
        result = self.outcome(second)
        self.assertTrue(result['finished'])
        self.assertEqual([f['process_model_key'] for f in result['failed']], ['nieopublikowany'])
        self.assertIn('Nie udało się uruchomić sprawy „nieopublikowany”', result['summary'])
        self.act('obcy')
        self.outcome(second, 403)


if __name__ == '__main__':
    unittest.main()
