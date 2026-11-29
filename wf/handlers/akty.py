# wf/handlers/akty.py
# 2026-11-28: kroki systemowe aktów wewnętrznych (wydzielone
# z wf/services/legal_acts.py - tam zostaje status prawny i repozytorium).
"""
Kroki systemowe (serviceTask) repozytorium aktów:
  * `akty.obowiazuje_od` - data wejścia w życie bieżącej wersji dokumentu
    (z pól wskazanych właściwością `dateField`), powiązanie tej wersji
    z oczekującą zmianą (tekst jednolity),
  * `akty.relacje` - zapis relacji "zmienia"/"uchyla" dla publikowanego aktu
    (pola wskazane właściwościami `amendsField`, `repealsField`).
"""
from __future__ import annotations

import uuid
from datetime import date
from typing import Any, Mapping

from sqlalchemy import select

from wf import handlers
from wf.handlers import ServiceContext, ServiceResult, ServiceTaskError
from wf.handlers._common import add_event, get_path, linked_main_document
from wf.models import Document, DocumentRelation, DocumentRelationType, ProcessInstance
from wf.schemas.wf_schemas import EventType
from wf.services import legal_acts


def _first_date(data: Mapping[str, Any], paths: str | None) -> date | None:
    for path in (p.strip() for p in (paths or '').split(',')):
        if not path:
            continue
        value = get_path(data, path)
        if not value:
            continue
        try:
            return date.fromisoformat(str(value)[:10])
        except ValueError as exc:
            # 2026-11-27: błędne dane formularza - czeka na poprawkę, bez ponawiania
            raise handlers.ServiceTaskInputRequired(
                f"Pole „{path}” nie jest datą ({value!r}) - popraw datę", [path]) from exc
    return None


def _ids(value: Any) -> list[uuid.UUID]:
    items = value if isinstance(value, list) else ([value] if value else [])
    result = []
    for item in items:
        raw = item.get('value') if isinstance(item, Mapping) else item
        if not raw:
            continue
        try:
            result.append(uuid.UUID(str(raw)))
        except ValueError as exc:
            raise ServiceTaskError(f"Nieprawidłowy identyfikator aktu: {raw!r}") from exc
    return result


def act_document(ctx: ServiceContext) -> Document:
    """Dokument aktu: `dokument_id` z danych procesu, a bez niego dokument
    główny sprawy (także dla `obiegi.wdrozenie`)."""
    raw = ctx.data.get('dokument_id')
    document = None
    if raw:
        try:
            document = ctx.db.get(Document, uuid.UUID(str(raw)))
        except ValueError:
            document = None
    else:
        document = linked_main_document(ctx)
    if document is None:
        raise ServiceTaskError("Brak dokumentu aktu (dokument_id) - dodaj dokument do sprawy")
    return document


def _event(ctx: ServiceContext, instance: ProcessInstance, event_type: EventType, payload: dict) -> None:
    add_event(ctx, event_type, payload, instance=instance)


@handlers.handler('akty.obowiazuje_od')
def obowiazuje_od(ctx: ServiceContext) -> ServiceResult:
    """Data wejścia w życie bieżącej wersji aktu. Wersja, która ma już datę,
    nie jest zmieniana. Gdy akt ma oczekującą zmianę (relacja "zmienia" bez
    tekstu jednolitego), wersja staje się jej tekstem jednolitym i dostaje
    datę zmiany; inaczej datę z pól `dateField`."""
    document = act_document(ctx)
    version = document.current_version or (document.versions[-1] if document.versions else None)
    if version is None:
        raise ServiceTaskError(f"Dokument '{document.title}' nie ma żadnej wersji pliku")
    if version.effective_from is not None:
        return handlers.done({'dokument_id': str(document.id),
                                   'obowiazuje_od': version.effective_from.isoformat()})

    pending = ctx.db.execute(
        select(DocumentRelation).where(DocumentRelation.target_document_id == document.id,
                                       DocumentRelation.relation_type == DocumentRelationType.AMENDS,
                                       DocumentRelation.target_version_no.is_(None))
        .order_by(DocumentRelation.effective_from)).scalars().all()
    # oczekująca zmiana ma pierwszeństwo - pole formularza może jeszcze
    # zawierać datę pierwotnej redakcji
    effective = (pending[-1].effective_from if pending
                 else _first_date(ctx.data, ctx.params.get('dateField')))
    # 2026-11-27: brak/zła data to dane od użytkownika - krok czeka na nie
    # (input_request), zamiast ponawiać się co `retryMinutes`
    date_fields = handlers.field_paths(ctx.params.get('dateField'))[:1] or ['Obowiązuje od']
    if effective is None:
        raise handlers.ServiceTaskInputRequired(
            f"Podaj datę wejścia w życie aktu (pole „{date_fields[0]}”)", date_fields)
    previous = [v.effective_from for v in document.versions
                if v.effective_from is not None and v.version_no != version.version_no]
    if previous and effective <= max(previous):
        raise handlers.ServiceTaskInputRequired(
            f"Nowa redakcja musi wchodzić w życie później niż poprzednia ({max(previous)}), "
            f"a podano {effective} - popraw datę", date_fields)
    version.effective_from = effective
    linked = [r for r in pending if r.effective_from <= effective]
    for relation in linked:
        relation.target_version_no = version.version_no
    ctx.db.flush()
    _event(ctx, ctx.instance, EventType.DOCUMENT_VERSION_ADDED, {
        'document_id': str(document.id), 'version_no': version.version_no,
        'effective_from': effective.isoformat(),
        'consolidates': [str(r.source_document_id) for r in linked]})
    return handlers.done({'dokument_id': str(document.id), 'obowiazuje_od': effective.isoformat()})


@handlers.handler('akty.relacje')
def relacje(ctx: ServiceContext) -> ServiceResult:
    """Relacje publikowanego aktu: "zmienia" (`amendsField`) i "uchyla"
    (`repealsField`) od daty jego wejścia w życie (`dateField`). Ponowne
    wykonanie nie dubluje relacji. Instancje repozytorium aktów docelowych
    dostają zdarzenie w dzienniku."""
    document = act_document(ctx)
    effective = _first_date(ctx.data, ctx.params.get('dateField'))
    if effective is None and document.current_version is not None:
        effective = document.current_version.effective_from
    wanted = [(DocumentRelationType.AMENDS, target)
              for target in _ids(get_path(ctx.data, ctx.params.get('amendsField') or ''))]
    wanted += [(DocumentRelationType.REPEALS, target)
               for target in _ids(get_path(ctx.data, ctx.params.get('repealsField') or ''))]
    if not wanted:
        return handlers.done({'relacje': []})
    if effective is None:
        raise handlers.ServiceTaskInputRequired(
            "Akt zmieniający/uchylający wymaga daty wejścia w życie",
            handlers.field_paths(ctx.params.get('dateField'))[:1] or ['Obowiązuje od'])

    targets = legal_acts.repository_links(ctx.db, [t for _k, t in wanted])
    created = []
    for kind, target_id in wanted:
        if target_id == document.id:
            raise ServiceTaskError("Akt nie może zmieniać ani uchylać samego siebie")
        if target_id not in targets:
            raise ServiceTaskError(f"Akt {target_id} nie jest zarejestrowany w repozytorium")
        exists = ctx.db.execute(select(DocumentRelation.id).where(
            DocumentRelation.source_document_id == document.id,
            DocumentRelation.target_document_id == target_id,
            DocumentRelation.relation_type == kind)).first()
        if exists:
            continue
        ctx.db.add(DocumentRelation(
            source_document_id=document.id, target_document_id=target_id, relation_type=kind,
            effective_from=effective, process_instance_id=ctx.instance.id,
            created_by_id=ctx.actor.id))
        created.append({'typ': kind.value, 'akt': str(target_id)})
        _event(ctx, targets[target_id], EventType.DOCUMENT_RELATION_ADDED, {
            'relation_type': kind.value, 'source_document_id': str(document.id),
            'source_title': document.title, 'effective_from': effective.isoformat(),
            'source_instance_id': str(ctx.instance.id)})
    ctx.db.flush()
    if created:
        _event(ctx, ctx.instance, EventType.DOCUMENT_RELATION_ADDED, {
            'document_id': str(document.id), 'relations': created,
            'effective_from': effective.isoformat()})
    return handlers.done({'relacje': created})
