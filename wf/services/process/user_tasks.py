# wf/services/process/user_tasks.py
# 2026-11-28: zadania użytkownika (userTask / manualTask): synchronizacja tabeli
# human_task z silnikiem, kandydaci z BPMN, uprawnienia, podjęcie i wykonanie.
from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Mapping

from sqlalchemy.orm import Session
from SpiffWorkflow.bpmn.exceptions import WorkflowTaskException

from wf.engine.decisions import DEFAULT_FIELD, decisions_enabled
from wf.engine import UNRESOLVED_PRINCIPAL, ProcessSpec, TaskAssignment, assignment_for
from wf.models import HumanTask, HumanTaskCandidate, OrgMembership, OrgUnit, ProcessInstance
from wf.schemas.wf_schemas import (CurrentUser, EventType, HumanTaskStatus, PrincipalType,
                                   ProcessInstanceStatus)
from wf.services import process_hooks
from wf.services.process.errors import InvalidTaskDataError, NotAuthorizedError, ProcessServiceError
from wf.services.process.spec import as_uuid


class UserTasksMixin:
  """Zadania użytkownika."""


  # --- zadania ----------------------------------------------------------

  def sync_tasks(self, db: Session, instance: ProcessInstance, workflow, process_spec: ProcessSpec,
                 *, actor: CurrentUser | None = None) -> list[HumanTask]:
    """Synchronizuje tabelę `human_task` z zadaniami gotowymi w Spiffie.

    - nowe zadanie -> wpis z OPEN i kandydatami z BPMN,
    - zadanie, które przestało być gotowe (a nie zostało wykonane) -> CANCELLED,
    - wpisy już wykonane pozostają bez zmian.
    """
    engine = self.engine
    ready = engine.ready_user_tasks(workflow)
    ready_by_id = {str(task.id): task for task in ready}

    for task_id, spiff_task in ready_by_id.items():
      human_task = db.get(HumanTask, as_uuid(task_id))
      if human_task is None:
        # 2026-11-13: zadanie podprocesu z innego modelu pamięta swój
        # proces i wersję modelu (formularz, x-permissions, decyzje).
        process_id = engine.task_process_id(spiff_task)
        sub_version = process_spec.called_versions.get(process_id)
        human_task = HumanTask(
          id=as_uuid(task_id),
          process_instance_id=instance.id,
          bpmn_task_id=engine.bpmn_task_id(spiff_task),
          name=engine.task_name(spiff_task),
          lane=engine.task_lane(spiff_task),
          status=HumanTaskStatus.OPEN,
          bpmn_process_id=process_id if process_id != process_spec.process_id else None,
          form_version_id=as_uuid(sub_version) if sub_version else None,
        )
        db.add(human_task)
        self._add_event(db, instance, EventType.TASK_CREATED, actor=actor,
                        human_task_id=human_task.id,
                        payload={'bpmnTaskId': engine.bpmn_task_id(spiff_task)})
      # 2026-11-06: przypisania `${zmienna}` rozwiązywane danymi
      # instancji (workflow.data + dane zadania, jak w task_form_data).
      # 2026-11-13: dane podprocesu, nie całej instancji (ioSpecification).
      task_data = {**dict(getattr(spiff_task.workflow, 'data', None) or {}),
                   **dict(spiff_task.data or {})}
      assignment = assignment_for(process_spec, human_task.bpmn_task_id,
                                  human_task.bpmn_process_id).resolve(task_data)
      assignment = directory_assignment(db, assignment)  # 2026-11-28
      self._sync_candidates(db, human_task, assignment)

    # zadania, ktore wylaczono ze Spiffa (np. gałąź skasowana)
    for human_task in instance.tasks:
      if human_task.status in (HumanTaskStatus.OPEN, HumanTaskStatus.CLAIMED) \
              and str(human_task.id) not in ready_by_id:
        human_task.status = HumanTaskStatus.CANCELLED
        self._add_event(db, instance, EventType.TASK_CANCELLED, actor=actor,
                        human_task_id=human_task.id)
    db.flush()
    return [db.get(HumanTask, as_uuid(task_id)) for task_id in ready_by_id]

  def _sync_candidates(self, db: Session, human_task: HumanTask, assignment) -> None:
    """Kandydaci zadania: `assignee`/`candidateUsers`/`candidateGroups` z BPMN."""
    wanted: set[tuple[PrincipalType, str]] = set()
    if assignment.assignee:
      wanted.add((PrincipalType.USER, assignment.assignee))
    for username in assignment.candidate_users:
      wanted.add((PrincipalType.USER, username))
    for group in assignment.candidate_groups:
      wanted.add((PrincipalType.GROUP, group))

    existing = {(c.principal_type, c.principal_value) for c in human_task.candidates}
    for missing in wanted - existing:
      human_task.candidates.append(HumanTaskCandidate(
        principal_type=missing[0], principal_value=missing[1]))
    for stale in existing - wanted:
      db.query(HumanTaskCandidate).filter(
        HumanTaskCandidate.human_task_id == human_task.id,
        HumanTaskCandidate.principal_type == stale[0],
        HumanTaskCandidate.principal_value == stale[1],
      ).delete()

  def authorize(self, human_task: HumanTask, process_spec: ProcessSpec, actor: CurrentUser) -> None:
    """Sprawdza uprawnienia do zadania (przypisanie z BPMN + role Keycloak)."""
    assignment = assignment_for(process_spec, human_task.bpmn_task_id, human_task.bpmn_process_id)
    if assignment.is_dynamic:
      # 2026-11-06: wartości zmiennych zna tylko instancja - używamy
      # kandydatów zapisanych przy sync_tasks.
      assignment = self._stored_assignment(human_task)
    groups = frozenset(actor.groups) | frozenset(actor.roles)
    # 2026-11-25: zadanie bez przypisania - tylko administrator, inicjator
    # sprawy albo redaktor aktów (wf/services/task_access.py)
    if assignment.is_unassigned:
      from wf.services.task_access import may_act_on_unassigned
      if not may_act_on_unassigned(human_task, actor):
        raise NotAuthorizedError(
          f"Zadanie '{human_task.name}' nie ma przypisania w modelu procesu - może je "
          "wykonać inicjator sprawy albo administrator procesów")
    # 2026-11-28: `user:<id>` - osoba wybrana w formularzu (GET /v1/wf/users)
    elif not assignment.allows(actor.username, groups, aliases=(f'user:{actor.id}',)):
      raise NotAuthorizedError(
        f"Zadanie '{human_task.name}' nie jest przypisane do użytkownika "
        f"'{actor.username}' ani do jego grup")
    if assignment.assignee and human_task.claimed_by_id not in (None, actor.id) \
            and assignment.assignee in (actor.username, f'user:{actor.id}'):
      raise NotAuthorizedError(
        f"Zadanie '{human_task.name}' jest już podjęte przez innego użytkownika")

  @staticmethod
  def _stored_assignment(human_task: HumanTask) -> TaskAssignment:
    """Przypisanie z kandydatów zadania (HumanTaskCandidate)."""
    users = tuple(c.principal_value for c in human_task.candidates
                  if c.principal_type == PrincipalType.USER)
    groups = tuple(c.principal_value for c in human_task.candidates
                   if c.principal_type == PrincipalType.GROUP)
    return TaskAssignment(candidate_users=users,
                          candidate_groups=groups or (() if users else (UNRESOLVED_PRINCIPAL,)))

  def claim_task(self, db: Session, human_task: HumanTask, actor: CurrentUser,
                 process_spec: ProcessSpec) -> HumanTask:
    """Podjęcie zadania (claim) przez zalogowanego użytkownika."""
    self.authorize(human_task, process_spec, actor)
    if human_task.status != HumanTaskStatus.OPEN:
      raise ProcessServiceError(f"Zadanie nie jest otwarte (status={human_task.status})")
    human_task.status = HumanTaskStatus.CLAIMED
    human_task.claimed_by_id = actor.id
    human_task.claimed_at = datetime.now(UTC)
    self._add_event(db, human_task.process_instance, EventType.TASK_CLAIMED,
                    actor=actor, human_task_id=human_task.id)
    db.commit()
    return human_task

  def complete_task(self, db: Session, human_task: HumanTask, actor: CurrentUser,
                    form_data: Mapping[str, Any]) -> ProcessInstance:
    """Wykonuje zadanie: autoryzacja -> walidacja -> Spiff -> zapis stanu."""
    instance = human_task.process_instance
    workflow, process_spec = self.load_workflow(instance)
    self.authorize(human_task, process_spec, actor)

    if human_task.status == HumanTaskStatus.CLAIMED and human_task.claimed_by_id not in (None, actor.id):
      raise ProcessServiceError("Zadanie jest podjęte przez innego użytkownika")
    if human_task.status == HumanTaskStatus.COMPLETED:
      raise ProcessServiceError("Zadanie zostało już wykonane")

    current_data = self.task_form_data(workflow, human_task)
    render_data = {**current_data, **dict(form_data or {})}
    self._validate_form_data(human_task, self.task_version(human_task), form_data, render_data)
    # 2026-11-19: pola ukryte i tylko do odczytu w kroku nie zmieniają danych.
    form_data = self.protected_form_data(self.task_version(human_task), human_task,
                                         form_data or {}, current_data)

    # 2026-11-06: zadanie bez własnej decyzji czyści `chosen_path`.
    # Inaczej wybór z poprzedniego okrążenia pętli (np. edu-pismo:
    # "Do uzupełnienia" -> uzupełnienie -> ponowne "Rozpatrzenie") zostaje w
    # danych i _prefill_decision zaznacza go z góry przy następnej decyzji.
    # Decyzja jest zawsze wstrzykiwana do zadania tuż przed gatewayem
    # (wf/engine/decisions.py), więc zadanie bez decyzji nie przekazuje wyboru dalej.
    if (decisions_enabled() and DEFAULT_FIELD not in (form_data or {})
            and self.decision_for(self.task_version(human_task), human_task.bpmn_task_id) is None):
      form_data = {**dict(form_data or {}), DEFAULT_FIELD: None}

    human_task.status = HumanTaskStatus.COMPLETED
    human_task.completed_by_id = actor.id
    human_task.completed_at = datetime.now(UTC)
    human_task.submitted_data = dict(form_data or {})

    try:
      self.engine.complete(workflow, human_task.id, form_data)
    except WorkflowTaskException as exc:
      # 2026-10-17: błąd ewaluacji warunku (np. brak zmiennej guardu) ma
      # być 422 z komunikatem, a nie 500. Guardy w definicjach są usunięte,
      # ale zostawiamy to jako bezpiecznik dla przyszłych modeli.
      raise InvalidTaskDataError(
        f"Nie udało się wykonać zadania '{human_task.name}': {exc}") from exc
    self._save_state(db, instance, workflow)
    self.refresh_status(db, instance, workflow)
    self._add_event(db, instance, EventType.TASK_COMPLETED, actor=actor,
                    human_task_id=human_task.id, payload=dict(form_data or {}))
    self.sync_tasks(db, instance, workflow, process_spec, actor=actor)
    if instance.status == ProcessInstanceStatus.COMPLETED:
      self._add_event(db, instance, EventType.INSTANCE_COMPLETED, actor=actor)
    db.commit()
    process_hooks.emit(db, process_hooks.ProcessHookEvent(
      process_hooks.TASK_COMPLETED, instance, actor=actor, human_task=human_task,
      form_data=dict(form_data or {})))
    self.advance_system(db, instance, workflow, process_spec, actor)  # 2026-11-13
    return instance


# -BEGIN 2026-11-28
USER_PREFIX = 'user:'
GROUP_PREFIX = 'group:'


def directory_assignment(db: Session, assignment: TaskAssignment) -> TaskAssignment:
  """Przypisanie z wartościami pola „Osoba lub grupa” (GET /v1/wf/users).

  Pole zapisuje `user:<id>` albo `group:<uuid jednostki>`; zmienna `${...}`
  w BPMN przenosi tę wartość do przypisania. Osoba zostaje jako `user:<id>`
  (CurrentUser.principals ma tę wartość), a jednostka zamienia się na swoją
  grupę Keycloak (`OrgUnit.keycloak_group`, ostatni człon ścieżki - jak grupy
  z tokenu), a bez niej na członków jednostki. Rodzaj wpisu decyduje, czy to
  osoba, czy grupa - niezależnie od atrybutu BPMN, do którego trafił.
  Nieznana jednostka nie daje nikogo; gdy nikogo nie zostanie, zadanie
  dostaje UNRESOLVED_PRINCIPAL (jak zmienna bez wartości)."""
  values = [assignment.assignee or '', *assignment.candidate_users, *assignment.candidate_groups]
  if not any(v.startswith((USER_PREFIX, GROUP_PREFIX)) for v in values):
    return assignment
  assignee = assignment.assignee
  users: list[str] = []
  groups: list[str] = []
  for value, is_group_attr in ([(v, False) for v in ([assignee] if assignee else [])]
                               + [(v, False) for v in assignment.candidate_users]
                               + [(v, True) for v in assignment.candidate_groups]):
    if value.startswith(GROUP_PREFIX):
      if value == assignee:
        assignee = None
      unit_users, unit_groups = _org_unit_principals(db, value[len(GROUP_PREFIX):])
      users += unit_users
      groups += unit_groups
    elif value.startswith(USER_PREFIX) and is_group_attr:
      users.append(value)
    elif value != assignee and value != UNRESOLVED_PRINCIPAL:
      (groups if is_group_attr else users).append(value)
  users = list(dict.fromkeys(u for u in users if u != assignee))
  groups = list(dict.fromkeys(groups))
  if not (assignee or users or groups):
    groups = [UNRESOLVED_PRINCIPAL]
  return TaskAssignment(assignee=assignee, candidate_users=tuple(users),
                        candidate_groups=tuple(groups), form_key=assignment.form_key)


def _org_unit_principals(db: Session, raw_id: str) -> tuple[list[str], list[str]]:
  """(osoby, grupy) dla jednostki: grupa Keycloak albo członkowie."""
  try:
    unit = db.get(OrgUnit, as_uuid(raw_id))
  except ValueError:
    return [], []
  if unit is None:
    return [], []
  if unit.keycloak_group:
    return [], [unit.keycloak_group.lstrip('/').split('/')[-1]]
  member_ids = db.query(OrgMembership.user_id).filter(OrgMembership.org_unit_id == unit.id).all()
  return [f'{USER_PREFIX}{user_id}' for (user_id,) in member_ids], []
# -END
