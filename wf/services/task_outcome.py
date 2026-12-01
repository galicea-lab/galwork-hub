# wf/services/task_outcome.py
# 2026-11-30: „co się stało” po wykonaniu zadania - GET /v1/wf/tasks/{id}/outcome.
"""
Skutek wykonania zadania w jednym miejscu, dla wszystkich klientów (skrzynka,
strona zadania, karta obiektu): wybrana ścieżka, dokąd przeszła sprawa (nowe
zadania i ich wykonawcy), czy sprawa się zakończyła, jakie obiegi uruchomiono
(i których nie udało się uruchomić), czy sprawa czeka na krok systemowy.

Liczone z danych po fakcie (zadanie, zadania utworzone od chwili wykonania,
zdarzenia `child_instance_*`), więc działa niezależnie od tego, który klient
wykonał zadanie. `summary` to gotowe zdanie do komunikatu.
"""
from __future__ import annotations

from datetime import timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from models.user import User
from wf.engine.bpmn import UNRESOLVED_PRINCIPAL
from wf.engine.decisions import DEFAULT_FIELD, DEFAULT_VALUE
from wf.models import HumanTask, OrgUnit, ProcessEvent, ProcessInstance
from wf.schemas.wf_schemas import EventType, HumanTaskStatus, PrincipalType, ProcessInstanceStatus

# zadania i zdarzenia zapisane w tej samej transakcji co wykonanie mają
# znacznik czasu tuż po `completed_at` (albo minimalnie przed - zegar bazy)
_TOLERANCE = timedelta(seconds=2)
_OPEN = (HumanTaskStatus.OPEN, HumanTaskStatus.CLAIMED)


def _user_label(db: Session, value: str) -> str:
    raw = value.removeprefix('user:')
    user = None
    if raw.isdigit():
        user = db.get(User, int(raw))
    if user is None:
        user = db.execute(select(User).where((User.name == raw) | (User.email == raw))).scalars().first()
    return (user.name or user.email) if user is not None else raw


def _group_label(db: Session, value: str) -> str:
    unit = db.execute(select(OrgUnit).where(OrgUnit.keycloak_group == value)).scalars().first()
    return f'grupa {unit.name}' if unit is not None else f'grupa {value}'


def _assigned(db: Session, task: HumanTask) -> list[str]:
    """Kto może wykonać zadanie - etykiety dla człowieka."""
    if task.claimed_by is not None:
        return [task.claimed_by.name or task.claimed_by.email]
    labels: list[str] = []
    for candidate in task.candidates or []:
        value = candidate.principal_value
        if value == UNRESOLVED_PRINCIPAL:
            labels.append('nikt: w formularzu nie wskazano osoby, zadanie widzi tylko administrator')
        elif candidate.principal_type == PrincipalType.USER:
            labels.append(_user_label(db, value))
        elif candidate.principal_type == PrincipalType.GROUP:
            labels.append(_group_label(db, value))
        else:
            labels.append(f'rola {value}')
    if not labels:
        labels.append('inicjator sprawy')
    return list(dict.fromkeys(labels))


def _decision_label(service, task: HumanTask) -> str | None:
    chosen = (task.submitted_data or {}).get(DEFAULT_FIELD)
    if chosen in (None, ''):
        return None
    decision = service.decision_for(service.task_version(task), task.bpmn_task_id) or {}
    for option in decision.get('options') or []:
        value = str(option.get('value'))
        if value == str(chosen) or (chosen == DEFAULT_VALUE and option.get('is_default')):
            return option.get('label') or value
    return None


def outcome(db: Session, service, task: HumanTask) -> dict[str, Any]:
    """Skutek wykonania zadania `task` (musi być wykonane)."""
    instance: ProcessInstance = task.process_instance
    since = (task.completed_at or task.created_at) - _TOLERANCE

    new_tasks = [t for t in (instance.tasks or [])
                 if t.id != task.id and t.status in _OPEN and t.created_at >= since]
    new_tasks.sort(key=lambda t: (t.created_at, t.name))
    next_steps = [{'name': t.name, 'assigned': _assigned(db, t)} for t in new_tasks]

    events = db.execute(
        select(ProcessEvent).where(
            ProcessEvent.process_instance_id == instance.id,
            ProcessEvent.created_at >= since,
            ProcessEvent.event_type.in_((EventType.CHILD_INSTANCE_STARTED.value,
                                         EventType.CHILD_INSTANCE_FAILED.value,
                                         EventType.CHILD_INSTANCE_SKIPPED.value)))
        .order_by(ProcessEvent.created_at, ProcessEvent.id)).scalars().all()
    started, failed = [], []
    for event in events:
        payload = event.payload or {}
        key = payload.get('processModelKey') or '?'
        if event.event_type == EventType.CHILD_INSTANCE_STARTED.value:
            child = db.get(ProcessInstance, payload.get('childInstanceId')) if payload.get('childInstanceId') else None
            started.append({'title': child.title if child is not None else key, 'process_model_key': key,
                            'instance_id': str(child.id) if child is not None else None})
        elif event.event_type == EventType.CHILD_INSTANCE_FAILED.value:
            failed.append({'process_model_key': key, 'error': payload.get('error') or ''})

    finished = instance.status == ProcessInstanceStatus.COMPLETED
    open_any = any(t.status in _OPEN for t in (instance.tasks or []))
    waiting_system = instance.status == ProcessInstanceStatus.RUNNING and not open_any
    decision = _decision_label(service, task)

    parts: list[str] = []
    if decision:
        parts.append(f'Wybrano: „{decision}”.')
    if finished:
        parts.append('Sprawa zakończona.')
    elif instance.status == ProcessInstanceStatus.ERROR:
        parts.append('Sprawa zatrzymała się z błędem - zobacz przebieg sprawy.')
    elif next_steps:
        if len(next_steps) == 1 and next_steps[0]['name'] == task.name:
            parts.append(f'Sprawa wróciła do kroku „{task.name}” ({", ".join(next_steps[0]["assigned"])}).')
        else:
            parts.append('Sprawa przeszła do: ' + '; '.join(
                f'„{step["name"]}” ({", ".join(step["assigned"])})' for step in next_steps) + '.')
    elif waiting_system:
        parts.append('Sprawa czeka na krok systemowy (np. podpis, odpowiedź innego systemu).')
    else:
        parts.append('Sprawa jest w toku - pozostałe zadania prowadzą inne osoby.')
    for child in started:
        parts.append(f'Uruchomiono sprawę: {child["title"]}.')
    for problem in failed:
        parts.append(f'Nie udało się uruchomić sprawy „{problem["process_model_key"]}”: {problem["error"]}')

    return {
        'task_id': task.id,
        'task_name': task.name,
        'process_instance_id': instance.id,
        'instance_title': instance.title,
        'instance_status': instance.status,
        'decision': decision,
        'finished': finished,
        'waiting_system': waiting_system,
        'next_steps': next_steps,
        'started': started,
        'failed': failed,
        'summary': ' '.join(parts),
    }
