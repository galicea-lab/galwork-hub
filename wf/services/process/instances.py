# wf/services/process/instances.py
# 2026-11-28: cykl życia instancji: start, stan silnika (ProcessInstanceState),
# status, anulowanie / wstrzymanie / wznowienie.
from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Mapping

from sqlalchemy.orm import Session
from SpiffWorkflow.bpmn.exceptions import WorkflowTaskException

from wf.engine import SERIALIZER_VERSION, ProcessSpec
from wf.models import ProcessInstance, ProcessInstanceState, ProcessModelVersion
from wf.schemas.wf_schemas import CurrentUser, EventType, HumanTaskStatus, ProcessInstanceStatus
from wf.services import process_hooks
from wf.services.process.errors import ProcessServiceError


class InstancesMixin:
  """Start i stan instancji procesu."""


  # --- instancje --------------------------------------------------------

  def start_instance(self, db: Session, version: ProcessModelVersion, *,
                     title: str, business_key: str | None,
                     data: Mapping[str, Any] | None,
                     actor: CurrentUser,
                     parent: ProcessInstance | None = None,
                     parent_task_id=None, rollout_decision=None) -> ProcessInstance:
    """Startuje instancję procesu i zapisuje jej stan w bazie.

    2026-11-13: `parent`/`parent_task_id` - instancja uruchomiona przez
    inną (sendTask `startProcess` albo szybka akcja zadania)."""
    process_spec = self.load_spec(version)
    try:
      workflow = self.engine.start(process_spec, dict(data or {}))
    except WorkflowTaskException as exc:
      # 2026-11-13: np. brak danych wejścia podprocesu (ioSpecification)
      raise ProcessServiceError(f"Nie udało się uruchomić procesu: {exc}") from exc

    # 2026-11-17:  tryb użycia obiegu (wdrożenie) ustalany przy starcie
    from wf.services import rollouts
    decision = rollout_decision or rollouts.decide_start(db, version, actor, parent=parent,
                                                         check=False)
    instance = ProcessInstance(
      rollout_id=decision.rollout.id if decision.rollout is not None else None,
      usage_mode=decision.usage_mode,
      process_model_version_id=version.id,
      business_key=business_key,
      title=title,
      status=(ProcessInstanceStatus.RUNNING
              if self.engine.ready_user_tasks(workflow)
              else (ProcessInstanceStatus.COMPLETED
                    if self.engine.is_completed(workflow)
                    else ProcessInstanceStatus.WAITING)),
      summary=dict(data or {}),
      started_by_id=actor.id,
      parent_instance_id=parent.id if parent is not None else None,
      parent_task_id=parent_task_id,
    )
    db.add(instance)
    db.flush()  # potrzebne instance.id dla stanu, zadań i zdarzeń

    completed = self.engine.is_completed(workflow)
    if completed:
      instance.completed_at = datetime.now(UTC)

    self._save_state(db, instance, workflow)
    self._add_event(db, instance, EventType.INSTANCE_STARTED, actor=actor,
                    payload={'parentInstanceId': str(parent.id)} if parent is not None else None)
    if decision.warning:
      self._add_event(db, instance, EventType.ROLLOUT_MISSING, actor=actor,
                      payload={'message': decision.warning})
    self.sync_tasks(db, instance, workflow, process_spec, actor=actor)
    if completed:
      self._add_event(db, instance, EventType.INSTANCE_COMPLETED, actor=actor)
    db.commit()
    process_hooks.emit(db, process_hooks.ProcessHookEvent(
      process_hooks.INSTANCE_STARTED, instance, actor=actor, form_data=dict(data or {})))
    self.advance_system(db, instance, workflow, process_spec, actor)  # 2026-11-13
    return instance

  def load_workflow(self, instance: ProcessInstance) -> tuple[Any, ProcessSpec]:
    """Odtwarza instancję Spiffa zapisaną w ProcessInstanceState."""
    state = instance.state
    if state is None:
      raise ProcessServiceError(
        f"Instancja {instance.id} nie ma zapisanego stanu silnika - "
        f"proces nie został uruchomiony lub stan został usunięty")
    if state.serializer_version != SERIALIZER_VERSION:
      raise ProcessServiceError(
        f"Stan instancji {instance.id} zapisano w formacie "
        f"'{state.serializer_version}', a serwis używa '{SERIALIZER_VERSION}' - "
        f"instancję trzeba uruchomić ponownie")
    version = instance.version
    workflow = self.engine.load_state(state.state)
    return workflow, self.load_spec(version)

  def _save_state(self, db: Session, instance: ProcessInstance, workflow) -> None:
    """Zapisuje stan silnika (ProcessInstanceState)."""
    state = instance.state
    if state is None:
      state = ProcessInstanceState(process_instance_id=instance.id,
                                   serializer_version=SERIALIZER_VERSION,
                                   state={})
      db.add(state)
      instance.state = state
    state.serializer_version = SERIALIZER_VERSION
    state.state = self.engine.dump_state(workflow)
    state.updated_at = datetime.now(UTC)
    self._refresh_metadata(instance, workflow)

  def _refresh_metadata(self, instance: ProcessInstance, workflow) -> None:
    """2026-11-22: kolumny listy z bieżących danych (wf/services/instance_metadata.py)."""
    from wf.services import instance_metadata
    version = instance.version
    paths = instance_metadata.paths_of(version.spec_json if version is not None else None)
    if not paths:
      return
    metadata = instance_metadata.extract(paths, instance_metadata.current_data(self.engine, workflow))
    if metadata != (instance.extracted_metadata or {}):
      instance.extracted_metadata = metadata

  def refresh_status(self, db: Session, instance: ProcessInstance, workflow) -> None:
    """Ustawia status instancji zgodnie ze stanem silnika."""
    if instance.status in (ProcessInstanceStatus.CANCELLED, ProcessInstanceStatus.SUSPENDED):
      return  # decyzja użytkownika - silnik jej nie nadpisuje
    if self.engine.is_completed(workflow):
      instance.status = ProcessInstanceStatus.COMPLETED
      instance.completed_at = instance.completed_at or datetime.now(UTC)
    elif self.engine.ready_user_tasks(workflow):
      instance.status = ProcessInstanceStatus.RUNNING
    else:
      instance.status = ProcessInstanceStatus.WAITING

  # --- operacje na instancji -------------------------------------------

  def cancel(self, db: Session, instance: ProcessInstance, actor: CurrentUser,
             reason: str | None = None) -> ProcessInstance:
    """Anuluje instancję i jej aktywne zadania."""
    instance.status = ProcessInstanceStatus.CANCELLED
    instance.error_message = reason
    for human_task in instance.tasks:
      if human_task.status in (HumanTaskStatus.OPEN, HumanTaskStatus.CLAIMED):
        human_task.status = HumanTaskStatus.CANCELLED
        self._add_event(db, instance, EventType.TASK_CANCELLED, actor=actor,
                        human_task_id=human_task.id)
    self._add_event(db, instance, EventType.INSTANCE_CANCELLED, actor=actor,
                    payload={'reason': reason} if reason else {})
    db.commit()
    return instance

  def set_suspended(self, db: Session, instance: ProcessInstance, actor: CurrentUser,
                    reason: str | None = None) -> ProcessInstance:
    """Wstrzymuje instancję; stan silnika zostaje bez zmian (wznowienie wraca
    do stanu sprzed wstrzymania)."""
    instance.status = ProcessInstanceStatus.SUSPENDED
    if reason:
      instance.error_message = reason
    self._add_event(db, instance, EventType.INSTANCE_SUSPENDED, actor=actor,
                    payload={'reason': reason} if reason else {})
    db.commit()
    return instance

  def resume(self, db: Session, instance: ProcessInstance, actor: CurrentUser) -> ProcessInstance:
    """Wznawia wstrzymaną instancję i synchronizuje zadania."""
    workflow, process_spec = self.load_workflow(instance)
    instance.status = ProcessInstanceStatus.RUNNING
    self._add_event(db, instance, EventType.INSTANCE_RESUMED, actor=actor)
    self.sync_tasks(db, instance, workflow, process_spec, actor=actor)
    self.refresh_status(db, instance, workflow)
    db.commit()
    return instance
