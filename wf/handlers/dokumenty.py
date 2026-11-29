# wf/handlers/dokumenty.py
# 2026-11-28: kroki systemowe na dokumentach sprawy (wydzielone
# z wf/services/signing_service.py).
"""`dokumenty.glowny` - dokument, na którym działają kolejne kroki
(podpis, pieczęć, rejestracja aktu): `dokument_id` z procesu wywołującego,
a bez niego dokument główny sprawy."""
from __future__ import annotations

from wf import handlers
from wf.handlers import ServiceContext, ServiceResult
from wf.handlers._common import add_event, document_by_id, linked_main_document
from wf.models import ProcessInstanceDocument
from wf.schemas.wf_schemas import DocumentLinkRole, EventType


@handlers.handler('dokumenty.glowny')
def glowny(ctx: ServiceContext) -> ServiceResult:
  """Dokument do dalszych kroków: `dokument_id` z procesu wywołującego, a bez
  niego główny dokument instancji (rola `main`, inaczej ostatnio dodany).
  Brak dokumentu - krok czeka na jego wgranie (input_request)."""
  if ctx.data.get('dokument_id'):
    document = document_by_id(ctx, ctx.data.get('dokument_id'), "Brak dokumentu do podpisu")
    # dokument przekazany z innej sprawy (np. zarządzenie
    # z `przygotuj-zarzadzenie` do repozytorium `regulacje/dokumenty`)
    # zostaje dołączony do tej sprawy jako główny - ta sama treść i wersje,
    # bez kopiowania pliku.
    if ctx.db.get(ProcessInstanceDocument, (ctx.instance.id, document.id)) is None:
      ctx.db.add(ProcessInstanceDocument(process_instance_id=ctx.instance.id,
                                         document_id=document.id, role=DocumentLinkRole.MAIN))
      ctx.db.flush()
      add_event(ctx, EventType.DOCUMENT_ADDED, {'document_id': str(document.id), 'role': 'main',
                                                'linked': True})
  else:
    document = linked_main_document(ctx)
    if document is None:
      # 2026-11-27: czeka na wgranie dokumentu głównego (bez ponawiania)
      raise handlers.ServiceTaskInputRequired(
        "Sprawa nie ma dołączonego dokumentu - dodaj dokument główny", document={'role': 'main'})
  return handlers.done({'dokument_id': str(document.id), 'dokument_tytul': document.title})
