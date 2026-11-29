# wf/handlers/_common.py
# 2026-11-28: pomocniki wspólne dla obsług kroków systemowych - dziennik
# zdarzeń, odczyt pól danych procesu i dokument sprawy. Moduł zaczyna się od
# `_`, więc rejestr (wf/handlers/__init__.py) go nie przegląda.
from __future__ import annotations

import uuid
from typing import Any, Mapping

from wf.handlers import ServiceContext, ServiceTaskError
from wf.models import Document, ProcessInstance
from wf.schemas.wf_schemas import DocumentLinkRole, EventType


def add_event(ctx: ServiceContext, event_type: EventType, payload: dict,
              instance: ProcessInstance | None = None) -> None:
  """Zdarzenie w dzienniku sprawy (domyślnie bieżącej). Bez commita - zapis
  razem z postępem procesu (ProcessService.advance_system), żeby ponowienie
  po awarii nie zdublowało skutków kroku."""
  from wf.services.process_service import get_service  # bez cyklu importów
  get_service()._add_event(ctx.db, instance or ctx.instance, event_type, actor=ctx.actor,
                           payload=payload)


def get_path(data: Mapping[str, Any], path: str | None) -> Any:
  """Wartość pola `a.b.c` z danych procesu (brak -> None)."""
  node: Any = data
  for part in (path or '').split('.'):
    if not part:
      return None
    if not isinstance(node, Mapping) or part not in node:
      return None
    node = node[part]
  return node


def section_copy(data: Mapping[str, Any], path: str) -> tuple[str, dict[str, Any]]:
  """(nazwa sekcji, jej kopiowalna zawartość) dla ścieżki `Sekcja.Pole`.

  Silnik scala dane kroku płytko, więc częściowa aktualizacja sekcji
  skasowałaby jej pozostałe pola - dlatego obsługa kroku oddaje całą sekcję.
  """
  parts = [part for part in path.split('.') if part]
  if len(parts) < 2:
    return '', {}
  node: Any = data
  for part in parts[:-1]:
    node = node.get(part) if isinstance(node, Mapping) else None
    if not isinstance(node, Mapping):
      return parts[0], {}
  return parts[0], dict(node or {})


def linked_main_document(ctx: ServiceContext) -> Document | None:
  """Dokument główny sprawy (rola `main`, inaczej ostatnio dodany)."""
  links = sorted(ctx.instance.document_links,
                 key=lambda link: (link.role != DocumentLinkRole.MAIN, -link.added_at.timestamp()))
  return links[0].document if links else None


def document_by_id(ctx: ServiceContext, raw: Any, missing: str) -> Document:
  """Dokument huba o id `raw` (np. `dokument_id`); brak -> ServiceTaskError
  z komunikatem `missing` uzupełnionym o podaną wartość."""
  try:
    document = ctx.db.get(Document, uuid.UUID(str(raw)))
  except (TypeError, ValueError):
    document = None
  if document is None:
    raise ServiceTaskError(f"{missing} (dokument_id={raw!r})")
  return document
