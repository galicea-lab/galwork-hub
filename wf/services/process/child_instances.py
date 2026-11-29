# wf/services/process/child_instances.py
# 2026-11-28: instancje potomne: `sendTask` ze `startProcess` (automatycznie
# po wykonaniu elementu) i szybkie akcje zadania (`quickAction`), mapowanie
# danych (`startInput`) i tytuł (`startTitle`).
from __future__ import annotations

import logging
from typing import Any, Mapping

from jinja2.exceptions import TemplateError
from sqlalchemy import select
from sqlalchemy.orm import Session

from wf.engine import ProcessSpec
from wf.models import HumanTask, ProcessInstance, ProcessModel, ProcessModelVersion
from wf.schemas.wf_schemas import CurrentUser, EventType, HumanTaskStatus, ProcessInstanceStatus
from wf.services.process.errors import FormRenderError, ProcessServiceError
from wf.services.process.forms import jinja_env

logger = logging.getLogger(__name__)


class ChildInstancesMixin:
  """Instancje uruchamiane przez inne instancje (`sendTask` `startProcess`, `quickAction`)."""

  # BEGIN 2026-11-13: instancje uruchamiane przez inne instancje
  def start_pending_children(self, db: Session, instance: ProcessInstance, workflow,
                             process_spec: ProcessSpec, actor: CurrentUser) -> list[ProcessInstance]:
    """Uruchamia instancje dla wykonanych `sendTask` z `startProcess`
    (jedna na wykonanie elementu - powtórne wywołanie nic nie robi).
    Błąd startu dziecka trafia do dziennika rodzica, nie cofa jego kroku."""
    if not process_spec.start_links:
      return []
    started: list[ProcessInstance] = []
    for task in self.engine.completed_tasks(workflow):
      link = (process_spec.start_links.get(self.engine.task_process_id(task)) or {}).get(
        self.engine.bpmn_task_id(task))
      if link is None or not link.automatic:
        continue
      exists = db.execute(select(ProcessInstance.id).where(
        ProcessInstance.parent_instance_id == instance.id,
        ProcessInstance.parent_task_id == task.id)).first()
      if exists:
        continue
      data = {**dict(getattr(task.workflow, 'data', None) or {}), **dict(task.data or {})}
      for key in link.process_keys:
        child = self._start_child(db, instance, link, key, data, task.id, actor)
        if child is not None:
          started.append(child)
    return started

  def quick_actions(self, db: Session, human_task: HumanTask,
                    process_spec: ProcessSpec) -> list[dict[str, str]]:
    """Szybkie akcje otwartego zadania (`quickAction` w BPMN): [{klucz, etykieta}]."""
    link = self._quick_link(human_task, process_spec)
    if link is None:
      return []
    names = dict(db.execute(select(ProcessModel.key, ProcessModel.name)
                            .where(ProcessModel.key.in_(link.process_keys))).all())
    return [{'process_model_key': key, 'label': names.get(key) or key} for key in link.process_keys]

  def run_quick_action(self, db: Session, human_task: HumanTask, process_model_key: str,
                       actor: CurrentUser) -> ProcessInstance:
    """Uruchamia instancję z szybkiej akcji zadania - z uprawnieniami do zadania."""
    instance = human_task.process_instance
    workflow, process_spec = self.load_workflow(instance)
    self.authorize(human_task, process_spec, actor)
    link = self._quick_link(human_task, process_spec)
    if link is None or process_model_key not in link.process_keys:
      raise ProcessServiceError(
        f"Zadanie '{human_task.name}' nie ma akcji uruchamiającej '{process_model_key}'")
    data = self.task_form_data(workflow, human_task)
    return self._start_child(db, instance, link, process_model_key, data, human_task.id,
                             actor, raise_errors=True)

  @staticmethod
  def _quick_link(human_task: HumanTask, process_spec: ProcessSpec):
    if human_task.status not in (HumanTaskStatus.OPEN, HumanTaskStatus.CLAIMED):
      return None
    process_id = human_task.bpmn_process_id or process_spec.process_id
    link = (process_spec.start_links.get(process_id) or {}).get(human_task.bpmn_task_id)
    return link if link is not None and not link.automatic else None

  def _start_child(self, db: Session, parent: ProcessInstance, link, process_model_key: str,
                   data: Mapping[str, Any], parent_task_id, actor: CurrentUser, *,
                   raise_errors: bool = False) -> ProcessInstance | None:
    existing = self._existing_child(db, parent, process_model_key) if link.once else None
    if existing is not None:
      # 2026-11-17:  `startOnce` - np. powtórny "Zapis do rejestru" nie zakłada
      # drugiej sprawy w repozytorium regulacji.
      if raise_errors:
        raise ProcessServiceError(
          f"Instancja '{process_model_key}' dla tej sprawy już istnieje ({existing})")
      self._add_event(db, parent, EventType.CHILD_INSTANCE_SKIPPED, actor=actor, payload={
        'processModelKey': process_model_key, 'element': link.element_id,
        'existingInstanceId': str(existing)})
      db.commit()
      return None
    try:
      version = self.published_version(db, process_model_key)
      child_data = _map_inputs(link.inputs, data)
      title = _child_title(link, version, parent, child_data)
      child = self.start_instance(db, version, title=title, business_key=parent.business_key,
                                  data=child_data, actor=actor, parent=parent,
                                  parent_task_id=parent_task_id)
    except (ProcessServiceError, FormRenderError) as exc:
      db.rollback()
      if raise_errors:
        raise
      logger.warning('Instancja %s: nie uruchomiono %s (%s): %s', parent.id,
                     process_model_key, link.element_id, exc)
      self._add_event(db, parent, EventType.CHILD_INSTANCE_FAILED, actor=actor, payload={
        'processModelKey': process_model_key, 'element': link.element_id, 'error': str(exc)})
      db.commit()
      return None
    self._add_event(db, parent, EventType.CHILD_INSTANCE_STARTED, actor=actor, payload={
      'childInstanceId': str(child.id), 'processModelKey': process_model_key,
      'element': link.element_id})
    db.commit()
    return child

  @staticmethod
  def _existing_child(db: Session, parent: ProcessInstance, process_model_key: str):
    """2026-11-17:  id nieanulowanej instancji potomnej danego modelu (`startOnce`)."""
    return db.execute(
      select(ProcessInstance.id)
      .join(ProcessModelVersion, ProcessInstance.process_model_version_id == ProcessModelVersion.id)
      .join(ProcessModel, ProcessModelVersion.process_model_id == ProcessModel.id)
      .where(ProcessInstance.parent_instance_id == parent.id,
             ProcessModel.key == process_model_key,
             ProcessInstance.status != ProcessInstanceStatus.CANCELLED)
    ).scalars().first()
  # -END


# BEGIN 2026-11-13
def _get_path(data: Mapping[str, Any], path: str) -> tuple[bool, Any]:
  """Wartość `a.b.c` z zagnieżdżonych danych formularza (klucz z kropką
  wprost ma pierwszeństwo)."""
  if path in data:
    return True, data[path]
  node: Any = data
  for part in path.split('.'):
    if not isinstance(node, Mapping) or part not in node:
      return False, None
    node = node[part]
  return True, node


def _map_inputs(inputs, data: Mapping[str, Any]) -> dict[str, Any]:
  """Tylko jawnie wskazane dane (`startInput`) - bez deklaracji dziecko
  nie dostaje danych rodzica (RODO)."""
  result: dict[str, Any] = {}
  for source, target in inputs:
    found, value = _get_path(data, source)
    if not found:
      continue
    # cel z kropką = pole w sekcji formularza dziecka ("Kogo dotyczy.Wydział")
    *sections, field = target.split('.')
    node = result
    for section in sections:
      node = node.setdefault(section, {})
      if not isinstance(node, dict):
        break
    else:
      node[field] = value
  return result


def _child_title(link, version: ProcessModelVersion, parent: ProcessInstance,
                 data: Mapping[str, Any]) -> str:
  if link.title:
    try:
      return jinja_env().from_string(link.title).render(
        **data, data=data, parent_title=parent.title).strip() or parent.title
    except TemplateError as exc:
      raise FormRenderError(f"Tytuł instancji (startTitle) nie renderuje się: {exc}") from exc
  return f"{version.process_model.name}: {parent.title}"
# -END
