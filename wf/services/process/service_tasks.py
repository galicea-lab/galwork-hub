# wf/services/process/service_tasks.py
# 2026-11-28: wykonywanie `serviceTask` przez obsługi z wf/handlers, prośby
# o dane (`input_request`), budzenie instancji (`next_wakeup_at`).
from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any, Iterable, Mapping

from sqlalchemy import select
from sqlalchemy.orm import Session

from wf import handlers
from wf.engine import ProcessSpec
from wf.models import ProcessInstance, ProcessModelVersion
from wf.schemas.wf_schemas import CurrentUser, EventType, ProcessInstanceStatus
from wf.services.process.errors import FormRenderError, InvalidTaskDataError, ProcessServiceError

logger = logging.getLogger(__name__)


def _set_path(data: dict[str, Any], path: str, value: Any) -> None:
  """2026-11-27: `a.b` -> data['a']['b'] (ścieżki pól jak w `dateField`)."""
  parts = path.split('.')
  node = data
  for part in parts[:-1]:
    child = node.get(part)
    if not isinstance(child, dict):
      child = node[part] = {}
    node = child
  node[parts[-1]] = value


class ServiceTasksMixin:
  """Kroki systemowe (`serviceTask` z `handler`, wf/handlers) i budzenie instancji."""

  # BEGIN 2026-11-13: kroki systemowe (serviceTask) i budzenie instancji
  def advance_system(self, db: Session, instance: ProcessInstance, workflow,
                     process_spec: ProcessSpec, actor: CurrentUser, *,
                     now: datetime | None = None) -> None:
    """Wykonuje czekające `serviceTask` przez obsługę z wf/handlers, dopóki
    proces posuwa się naprzód; potem uruchamia instancje potomne (sendTask).
    Krok, którego wynik nie jest gotowy, ustawia `next_wakeup_at`."""
    now = now or datetime.now(UTC)
    for _round in range(50):
      next_wakeup: datetime | None = None
      errors: list[str] = []
      inputs: list[dict[str, Any]] = []  # 2026-11-27: kroki czekające na dane
      progressed = False
      for task in self.engine.waiting_service_tasks(workflow):
        call = (process_spec.service_calls.get(self.engine.task_process_id(task)) or {}).get(
          self.engine.bpmn_task_id(task))
        if call is None:
          continue
        fn = handlers.get_handler(call.handler)
        if fn is None:
          errors.append(f"Krok '{call.name}': brak obsługi '{call.handler}' w hubie")
          continue
        ctx = handlers.ServiceContext(
          db=db, instance=instance, actor=actor, element_id=call.element_id, name=call.name,
          data=dict(task.data or {}), params=dict(call.params))
        try:
          result = fn(ctx)
        except handlers.ServiceTaskInputRequired as exc:
          # 2026-11-27: brak danych od użytkownika - bez ponawiania (nic się
          # samo nie zmieni); `input_request` mówi, czego brakuje
          errors.append(f"Krok '{call.name}': {exc}")
          request = self._input_request(instance, call, exc)
          inputs.append(request)
          if instance.input_request != request:  # bez wpisu przy każdym "Sprawdź teraz"
            self._add_event(db, instance, EventType.SERVICE_TASK_INPUT_REQUIRED, actor=actor,
                            payload={'element': call.element_id, 'handler': call.handler,
                                     'error': str(exc), 'fields': list(exc.fields)})
          continue
        except Exception as exc:  # obsługa woła systemy zewnętrzne - każdy błąd do dziennika
          logger.exception('Instancja %s: krok %s (%s)', instance.id, call.element_id, call.handler)
          errors.append(f"Krok '{call.name}': {exc}")
          retry_at = now + ctx.retry_after()
          next_wakeup = min(next_wakeup or retry_at, retry_at)
          self._add_event(db, instance, EventType.SERVICE_TASK_FAILED, actor=actor, payload={
            'element': call.element_id, 'handler': call.handler, 'error': str(exc)})
          continue
        if result.completed:
          self.engine.complete_service_task(workflow, task, result.data)
          self._add_event(db, instance, EventType.SERVICE_TASK_COMPLETED, actor=actor, payload={
            'element': call.element_id, 'handler': call.handler})
          progressed = True
          break  # proces się zmienił - lista czekających kroków od nowa
        retry_at = now + (result.retry_after or handlers.DEFAULT_RETRY)
        next_wakeup = min(next_wakeup or retry_at, retry_at)
      if progressed:
        was_completed = instance.status == ProcessInstanceStatus.COMPLETED
        self._save_state(db, instance, workflow)
        self.refresh_status(db, instance, workflow)
        self.sync_tasks(db, instance, workflow, process_spec, actor=actor)
        if instance.status == ProcessInstanceStatus.COMPLETED and not was_completed:
          self._add_event(db, instance, EventType.INSTANCE_COMPLETED, actor=actor)
        db.commit()
        continue
      instance.next_wakeup_at = next_wakeup
      instance.input_request = inputs[0] if inputs else None
      if errors:
        instance.error_message = '; '.join(errors)
      elif (instance.error_message or '').startswith("Krok '"):
        instance.error_message = None  # tylko komunikaty kroków systemowych
      db.commit()
      break
    self.start_pending_children(db, instance, workflow, process_spec, actor)

  def _input_request(self, instance: ProcessInstance, call, exc) -> dict[str, Any]:
    """2026-11-27: `input_request` instancji - pola z formularza startowego
    modelu (schemat i uiSchema), żeby UI mógł je wyrenderować."""
    request = {'element': call.element_id, 'step': call.name, 'message': str(exc),
               'fields': self.input_fields(instance.version, exc.fields)}
    if exc.document is not None:  # 2026-11-27: krok czeka na plik w sprawie
      request['document'] = exc.document
    return request

  def input_fields(self, version: ProcessModelVersion, keys: Iterable[str]) -> list[dict[str, Any]]:
    """Schemat pól `keys` z formularza startowego; pole spoza formularza -
    zwykły tekst."""
    try:
      _task_id, schema, ui_schema = self.start_form(version, data={})
    except (ProcessServiceError, FormRenderError):
      schema, ui_schema = None, None
    properties = (schema or {}).get('properties') or {}
    fields = []
    for key in keys:
      prop = {k: v for k, v in dict(properties.get(key) or {'type': 'string'}).items()
              if k != 'readOnly' and not k.startswith('x-')}
      prop.setdefault('title', key)
      ui = {k: v for k, v in dict((ui_schema or {}).get(key) or {}).items()
            if k not in ('ui:readonly', 'ui:disabled')}
      fields.append({'key': key, 'title': str(prop['title']), 'json_schema': prop, 'ui_schema': ui})
    return fields

  def supply_input(self, db: Session, instance: ProcessInstance, data: Mapping[str, Any],
                   actor: CurrentUser) -> ProcessInstance:
    """2026-11-27: dane dla kroku systemowego czekającego na użytkownika
    (`input_request`) - tylko pola, o które krok prosi. Dane trafiają do
    kroku, a krok wykonuje się od razu."""
    request = instance.input_request
    if not request:
      raise ProcessServiceError('Sprawa nie czeka na dane od użytkownika')
    if instance.status in (ProcessInstanceStatus.COMPLETED, ProcessInstanceStatus.CANCELLED,
                           ProcessInstanceStatus.SUSPENDED):
      raise ProcessServiceError(f'Sprawa ma status {instance.status.value} - nie przyjmuje danych')
    fields = {f['key']: f for f in request.get('fields') or []}
    if not fields:  # 2026-11-27: krok czeka tylko na plik - wgranie go wykonuje krok
      raise ProcessServiceError(f"Krok '{request.get('step')}' czeka na dokument - dodaj plik do sprawy")
    extra = sorted(set(data) - set(fields))
    if extra:
      raise InvalidTaskDataError(f"Krok '{request.get('step')}' nie prosi o pola: {', '.join(extra)}")
    missing = [f['title'] for key, f in fields.items()
               if data.get(key) is None or (isinstance(data.get(key), str) and not data[key].strip())]
    if missing:
      raise InvalidTaskDataError(f"Uzupełnij: {', '.join(missing)}")
    import jsonschema
    schema = {'type': 'object', 'properties': {k: f.get('json_schema') or {} for k, f in fields.items()}}
    try:
      jsonschema.validate(instance=dict(data), schema=schema,
                          format_checker=jsonschema.FormatChecker())
    except jsonschema.ValidationError as exc:
      raise InvalidTaskDataError(f"Dane są nieprawidłowe: {exc.message}") from exc

    workflow, process_spec = self.load_workflow(instance)
    waiting = [task for task in self.engine.waiting_service_tasks(workflow)
               if self.engine.bpmn_task_id(task) == request.get('element')]
    for task in waiting:
      for key, value in data.items():
        _set_path(task.data, key, value)
    if waiting:
      self._save_state(db, instance, workflow)
    self._add_event(db, instance, EventType.SERVICE_TASK_INPUT_SUPPLIED, actor=actor, payload={
      'element': request.get('element'), 'step': request.get('step'), 'data': dict(data)})
    self.advance_system(db, instance, workflow, process_spec, actor)
    return instance

  def document_added(self, db: Session, instance: ProcessInstance, actor: CurrentUser) -> None:
    """2026-11-27: plik dodany do sprawy - krok czekający na dokument
    (`input_request.document`) wykonuje się od razu, bez "Sprawdź teraz"."""
    if not (instance.input_request or {}).get('document'):
      return
    try:
      self.wake(db, instance, actor)
    except ProcessServiceError:
      logger.exception('Instancja %s: krok po dodaniu dokumentu', instance.id)
      db.rollback()

  def wake(self, db: Session, instance: ProcessInstance, actor: CurrentUser) -> ProcessInstance:
    """Ponownie wykonuje czekające kroki systemowe instancji (np. sprawdza
    status podpisu w Signius)."""
    if instance.status in (ProcessInstanceStatus.COMPLETED, ProcessInstanceStatus.CANCELLED,
                           ProcessInstanceStatus.SUSPENDED):
      return instance
    workflow, process_spec = self.load_workflow(instance)
    self.advance_system(db, instance, workflow, process_spec, actor)
    return instance

  def wake_due(self, db: Session, actor: CurrentUser,
               now: datetime | None = None) -> list[ProcessInstance]:
    """Budzi instancje z minionym `next_wakeup_at` (scripts/wf_wake.py)."""
    now = now or datetime.now(UTC)
    due = db.execute(select(ProcessInstance).where(
      ProcessInstance.next_wakeup_at.is_not(None), ProcessInstance.next_wakeup_at <= now,
      ProcessInstance.status.not_in((ProcessInstanceStatus.COMPLETED,
                                     ProcessInstanceStatus.CANCELLED,
                                     ProcessInstanceStatus.SUSPENDED)))).scalars().all()
    woken = []
    for instance in due:
      try:
        woken.append(self.wake(db, instance, actor))
      except ProcessServiceError as exc:
        db.rollback()
        logger.warning('Budzenie instancji %s: %s', instance.id, exc)
    return woken
  # -END
