# coding: utf-8
# Odpowiedź na korespondencję przychodzącą.
"""Słuchacz procesu `edr-korespondencja` (wf/services/process_hooks.py).

Gdy w zadaniu "Przegląd korespondencji" (`task_przeglad`) zapada decyzja
`wymaga_odpowiedzi`, startuje proces wysyłki `edr-wysylka` z adresem nadawcy
jako adresatem i tematem "Odp: ...". Kancelaria dostaje od razu zadanie
"Przygotowanie przesyłki" z wypełnionymi polami.

Powiązanie spraw: `summary.reply_instance_id` w sprawie przychodzącej,
`summary.reply_to_instance_id` i `summary.reply_to_message_id` w wysyłce.
Błąd (np. brak opublikowanego `edr-wysylka`) nie cofa przeglądu - trafia do
dziennika sprawy przychodzącej (`instance_error`).
"""
from __future__ import annotations

import logging

from sqlalchemy.orm import Session

from connector.edoreczenia.edr_paperless import (
  PAPER_MODEL_KEY,
  PROCESS_MODEL_KEY,
  SEND_PROCESS_MODEL_KEY,
)
from wf.models import ProcessInstance
from wf.schemas.wf_schemas import EventType
from wf.services import process_hooks
from wf.services.process_service import get_service

log = logging.getLogger(__name__)

REVIEW_TASK = 'task_przeglad'
NEEDS_REPLY = 'wymaga_odpowiedzi'
_REPLY_PREFIX = 'Odp: '
#: techniczny obieg korespondencji (legacy) - nazwa stała, niezależna od
#: `[edr] process_model_key`, którym operator przełącza odbiór na pisma
LEGACY_MODEL_KEY = 'edr-korespondencja'

# 2026-11-28: decyzja „wymaga odpowiedzi” w obiegu rejestracji pism
# (`pisma-przychodzace`): zadanie „Obsługa kancelaryjna pisma”, pole
# „Czy wymaga odpowiedzi?” (checkbox formularza pism).
PAPER_REVIEW_STEP = 'Obsługa kancelaryjna pisma'
PAPER_REPLY_FIELD = 'Czy wymaga odpowiedzi?'
PAPER_SENDER_ADE = 'Nadawca.Adres e-doręczeń'
PAPER_SUBJECT = 'Temat'


def _wants_reply(instance: ProcessInstance, event: process_hooks.ProcessHookEvent) -> bool:
  """Czy zdarzenie zakończenia zadania oznacza odpowiedź na pismo."""
  model_key = _model_key(instance)
  task = event.human_task
  if model_key == PAPER_MODEL_KEY:
    if task is None or task.name != PAPER_REVIEW_STEP:
      return False
    return bool(event.form_data.get(PAPER_REPLY_FIELD))
  if task is None or task.bpmn_task_id != REVIEW_TASK:
    return False
  return event.form_data.get('decyzja') == NEEDS_REPLY


def _model_key(instance: ProcessInstance) -> str | None:
  version = instance.version
  return version.process_model.key if version is not None and version.process_model else None


def _latest_data(instance: ProcessInstance) -> dict:
  """Bieżące dane sprawy (jak formularz zadania): ostatnie wykonane zadanie."""
  from wf.services import instance_metadata
  workflow = None
  try:
    workflow, _spec = get_service().load_workflow(instance)
  except Exception:  # sprawa bez stanu silnika - zostają dane startowe
    workflow = None
  if workflow is None:
    return dict(instance.summary or {})
  return instance_metadata.current_data(get_service().engine, workflow)


def reply_data(instance: ProcessInstance) -> dict:
  """Dane startowe wysyłki z danych sprawy przychodzącej."""
  summary = instance.summary or {}
  subject = (summary.get('subject') or instance.title or '').strip()
  ade_to = summary.get('ade_from') or ''
  if _model_key(instance) == PAPER_MODEL_KEY:
    # pismo przychodzące: adresat odpowiedzi to nadawca pisma, temat z formularza
    data = _latest_data(instance)
    sender = data.get('Nadawca')
    if isinstance(sender, dict):
      ade_to = str(sender.get('Adres e-doręczeń') or ade_to).strip()
    subject = str(data.get(PAPER_SUBJECT) or subject).strip()
  if subject and not subject.lower().startswith(_REPLY_PREFIX.lower()):
    subject = _REPLY_PREFIX + subject
  return {
    'ade_to': ade_to,
    'subject': subject[:255],
    'reply_to_instance_id': str(instance.id),
    'reply_to_message_id': instance.business_key or '',
  }


def start_reply(db: Session, instance: ProcessInstance, actor) -> ProcessInstance:
  service = get_service()
  version = service.published_version(db, SEND_PROCESS_MODEL_KEY)
  data = reply_data(instance)
  reply = service.start_instance(
    db, version, title=data['subject'] or f'Odpowiedź: {instance.title}', business_key=None,
    data=data, actor=actor)
  instance.summary = {**(instance.summary or {}), 'reply_instance_id': str(reply.id)}
  db.add(instance)
  db.commit()
  return reply


def on_process_event(db: Session, event: process_hooks.ProcessHookEvent) -> None:
  if event.kind != process_hooks.TASK_COMPLETED or event.human_task is None:
    return
  instance = event.instance
  if _model_key(instance) not in (LEGACY_MODEL_KEY, PAPER_MODEL_KEY):
    return
  if not _wants_reply(instance, event):
    return
  if (instance.summary or {}).get('reply_instance_id'):
    return  # odpowiedź już założona
  try:
    start_reply(db, instance, event.actor)
  except Exception as exc:
    db.rollback()
    log.warning('edr_reply: %s -> %s', instance.id, exc)
    try:
      get_service().record_event(db, instance, EventType.INSTANCE_ERROR, payload={
        'source': 'edr_reply', 'error': f'Nie założono wysyłki odpowiedzi: {exc}'})
    except Exception:
      db.rollback()


def register() -> None:
  process_hooks.register(on_process_event)
