# 2026-11-28: stan silnika po zapisie w PostgreSQL JSONB (klucze posortowane,
# nie w kolejności zapisu) - dane zadań muszą przetrwać odczyt. Wcześniej
# krok `akty.obowiazuje_od` nie widział daty z formularza startowego.
from __future__ import annotations

import unittest

from wf.engine import WorkflowEngine

BPMN = '''<?xml version="1.0" encoding="UTF-8"?>
<bpmn:definitions xmlns:bpmn="http://www.omg.org/spec/BPMN/20100524/MODEL" id="d" targetNamespace="x">
  <bpmn:process id="Process_Stan" isExecutable="true">
    <bpmn:startEvent id="s" />
    <bpmn:sequenceFlow id="Flow_Krok" sourceRef="s" targetRef="krok" />
    <bpmn:serviceTask id="krok" name="Krok systemowy" />
    <bpmn:sequenceFlow id="Flow_Drugi" sourceRef="krok" targetRef="drugi" />
    <bpmn:serviceTask id="drugi" name="Drugi krok" />
    <bpmn:sequenceFlow id="Flow_Koniec" sourceRef="drugi" targetRef="e" />
    <bpmn:endEvent id="e" />
  </bpmn:process>
</bpmn:definitions>'''


def as_jsonb(value):
  """Kolejność kluczy jak w JSONB: najpierw krótsze, potem bajtowo."""
  if isinstance(value, dict):
    return {k: as_jsonb(value[k]) for k in sorted(value, key=lambda k: (len(k.encode()), k.encode()))}
  if isinstance(value, list):
    return [as_jsonb(v) for v in value]
  return value


class EngineStateOrderTest(unittest.TestCase):

  def test_task_data_survives_jsonb_key_order(self):
    engine = WorkflowEngine()
    spec = engine.build_spec({'stan.bpmn': BPMN}, 'Process_Stan')
    workflow = engine.start(spec, {'Obowiązuje od': '2026-11-28'})
    workflow = engine.load_state(as_jsonb(engine.dump_state(workflow)))
    (task,) = engine.waiting_service_tasks(workflow)
    self.assertEqual(task.data.get('Obowiązuje od'), '2026-11-28')

    engine.complete_service_task(workflow, task, {'dokument_id': 'X'})
    workflow = engine.load_state(as_jsonb(engine.dump_state(workflow)))
    (task,) = engine.waiting_service_tasks(workflow)
    self.assertEqual(task.task_spec.bpmn_id, 'drugi')
    self.assertEqual(task.data.get('Obowiązuje od'), '2026-11-28')
    self.assertEqual(task.data.get('dokument_id'), 'X')


if __name__ == '__main__':
  unittest.main()
