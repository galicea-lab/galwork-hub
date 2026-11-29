# wf/handlers/__init__.py
# 2026-11-13: kroki systemowe procesu (`serviceTask` z właściwością
# `handler`). Silnik zatrzymuje proces na serviceTask (stan STARTED);
# ProcessService.advance_system wywołuje tu zarejestrowaną obsługę, a ta
# kończy krok od razu (`done`) albo prosi o ponowienie po czasie (`retry`) -
# wtedy instancja dostaje `next_wakeup_at` i budzi ją scripts/wf_wake.py
# (cron) albo POST /process-instances/{id}/wake.
# 2026-11-27: brak danych od użytkownika - `ServiceTaskInputRequired`
# (bez ponawiania; dane uzupełnia POST /process-instances/{id}/input).
#
# 2026-11-28: obsługi kroków leżą w pakiecie wf/handlers - jeden moduł na
# prefiks nazwy z BPMN: `handler="akty.relacje"` -> wf/handlers/akty.py.
# Moduły są wykrywane automatycznie (bez listy do uzupełniania), a dekorator
# pilnuje zgodności prefiksu z nazwą modułu. Logika domenowa, z której
# korzystają też routery i skrypty, zostaje w wf/services - obsługa tylko
# czyta dane kroku, woła usługę i zwraca wynik.
#
# Rejestracja obsługi (plik wf/handlers/modul.py):
#     from wf import handlers
#
#     @handlers.handler('modul.akcja')
#     def akcja(ctx: handlers.ServiceContext) -> handlers.ServiceResult:
#         ...
#         return handlers.done({'wynik': 'ok'})
from __future__ import annotations

import importlib
import pkgutil
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, Callable, Mapping

from sqlalchemy.orm import Session

from wf.models import ProcessInstance
from wf.schemas.wf_schemas import CurrentUser

DEFAULT_RETRY = timedelta(minutes=15)

class ServiceTaskError(RuntimeError):
  """Obsługa nie może wykonać kroku (np. brak danych wejściowych)."""


class ServiceTaskInputRequired(ServiceTaskError):
  """2026-11-27: krok czeka na dane od użytkownika (pola `fields` danych
  procesu) - ponawianie nic nie zmieni. Instancja dostaje `input_request`
  bez `next_wakeup_at`; dane uzupełnia POST /process-instances/{id}/input."""

  def __init__(self, message: str, fields: list[str] | tuple[str, ...] = (), *,
               document: Mapping[str, Any] | None = None):
    super().__init__(message)
    self.fields = tuple(f for f in fields if f)
    # 2026-11-27: krok czeka na plik w sprawie - {role, document_id, title, pdf};
    # wgranie dokumentu do sprawy od razu wykonuje krok (instance_document_router)
    self.document = dict(document) if document is not None else None


def field_paths(paths: str | None) -> list[str]:
  """Ścieżki pól z właściwości BPMN w rodzaju `dateField` ("A, B")."""
  return [p.strip() for p in (paths or '').split(',') if p.strip()]


@dataclass(frozen=True)
class ServiceContext:
  db: Session
  instance: ProcessInstance
  actor: CurrentUser
  element_id: str
  name: str
  # dane kroku (dla podprocesu - tylko jego dane, zob. ioSpecification)
  data: Mapping[str, Any]
  # pozostałe właściwości elementu w BPMN
  params: Mapping[str, str] = field(default_factory=dict)

  def retry_after(self) -> timedelta:
    """Odstęp ponowienia z właściwości `retryMinutes` (domyślnie 15 min)."""
    try:
      return timedelta(minutes=float(self.params.get('retryMinutes') or 0)) or DEFAULT_RETRY
    except ValueError:
      return DEFAULT_RETRY


@dataclass(frozen=True)
class ServiceResult:
  completed: bool
  data: Mapping[str, Any] = field(default_factory=dict)
  retry_after: timedelta | None = None


def done(data: Mapping[str, Any] | None = None) -> ServiceResult:
  """Krok zakończony - `data` trafia do danych procesu."""
  return ServiceResult(completed=True, data=dict(data or {}))


def retry(after: timedelta | None = None) -> ServiceResult:
  """Wynik jeszcze niegotowy - sprawdź ponownie po `after`."""
  return ServiceResult(completed=False, retry_after=after or DEFAULT_RETRY)


ServiceHandler = Callable[[ServiceContext], ServiceResult]
_handlers: dict[str, ServiceHandler] = {}
_builtins_loaded = False


def handler(name: str) -> Callable[[ServiceHandler], ServiceHandler]:
  """Dekorator rejestrujący obsługę `name` (wartość `handler` w BPMN).

  2026-11-28: obsługa z pakietu wf.handlers leży w module nazwanym jak
  prefiks, a funkcja nazywa się jak akcja (`-` -> `_`):
  `akty.relacje` -> wf.handlers.akty.relacje, `edu.studia-studenta` ->
  wf.handlers.edu.studia_studenta. Ta sama nazwa zarejestrowana w dwóch
  miejscach to błąd, a nie ciche nadpisanie."""
  def register(fn: ServiceHandler) -> ServiceHandler:
    prefix, _, action = name.partition('.')
    module = fn.__module__
    if module.startswith(f'{__name__}.'):
      expected = f"{__name__}.{prefix}.{action.replace('-', '_')}"
      if f'{module}.{fn.__name__}' != expected:
        raise ValueError(f"Obsługa '{name}' musi być funkcją {expected}, "
                         f"a nie {module}.{fn.__name__}")
    current = _handlers.get(name)
    if current is not None and current.__module__ != module:
      raise ValueError(f"Obsługa '{name}' jest już zarejestrowana w {current.__module__}")
    _handlers[name] = fn
    return fn
  return register


def _load_modules() -> None:
  """2026-11-28: importuje wszystkie moduły wf/handlers (poza `_*`) -
  leniwie, przy pierwszym użyciu rejestru, bez cyklu importów."""
  global _builtins_loaded
  if _builtins_loaded:
    return
  _builtins_loaded = True
  for info in pkgutil.iter_modules(__path__):
    if not info.name.startswith('_'):
      importlib.import_module(f'{__name__}.{info.name}')


def get_handler(name: str) -> ServiceHandler | None:
  _load_modules()
  return _handlers.get(name)


def registered() -> list[str]:
  _load_modules()
  return sorted(_handlers)
