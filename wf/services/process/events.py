# wf/services/process/events.py
# 2026-11-28: dziennik zdarzeń instancji (ProcessEvent).
from __future__ import annotations

from typing import Any, Mapping

from sqlalchemy.orm import Session

from wf.models import ProcessEvent, ProcessInstance
from wf.schemas.wf_schemas import CurrentUser, EventType


class EventsMixin:
  """Dziennik zdarzeń instancji."""


  # --- dziennik zdarzeń -------------------------------------------------

  def record_event(self, db: Session, instance: ProcessInstance, event_type: EventType, *,
                   actor: CurrentUser | None = None,
                   payload: Mapping[str, Any] | None = None) -> ProcessEvent:
    """Jak `_add_event`, ale publiczne i z własnym commitem - do użycia przez
    integracje, które dopisują zdarzenie do instancji bez przechodzenia przez
    pełny cykl silnika Spiff (np. wf/routers/signius_api.py: żądanie/odebranie
    podpisu nie jest krokiem BPMN w tym silniku - zob. wf/engine/runtime.py, brak
    obsługi serviceTask/scriptTask)."""
    event = self._add_event(db, instance, event_type, actor=actor, payload=payload)
    db.commit()
    return event

  def _add_event(self, db: Session, instance: ProcessInstance, event_type: EventType, *,
                 actor: CurrentUser | None = None, human_task_id=None,
                 payload: Mapping[str, Any] | None = None) -> ProcessEvent:
    """Dopisuje zdarzenie do dziennika instancji (ProcessEvent)."""
    event = ProcessEvent(
      process_instance_id=instance.id,
      human_task_id=human_task_id,
      event_type=str(event_type),
      actor_id=actor.id if actor else None,
      payload=dict(payload or {}),
    )
    db.add(event)
    return event
