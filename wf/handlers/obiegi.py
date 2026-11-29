# wf/handlers/obiegi.py
# 2026-11-28: krok systemowy `obiegi.wdrozenie` (wydzielony
# z wf/services/rollouts.py - tam zostaje logika wdrożeń).
from __future__ import annotations

from datetime import date
from typing import Any, Mapping

from sqlalchemy import select

from wf import handlers
from wf.handlers import ServiceContext, ServiceResult, ServiceTaskError
from wf.handlers._common import add_event, get_path
from wf.handlers.akty import act_document
from wf.models import ProcessModel, ProcessRollout
from wf.schemas.wf_schemas import EventType
from wf.services import rollouts


def _date(value: Any, label: str) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError as exc:
        raise ServiceTaskError(f"Pole '{label}' nie jest datą: {value!r}") from exc


def _list(value: Any) -> list:
    return value if isinstance(value, list) else ([value] if value else [])


@handlers.handler('obiegi.wdrozenie')
def wdrozenie(ctx: ServiceContext) -> ServiceResult:
    """Wdrożenia (albo zakończenia wdrożeń) obiegów z aktu sprawy.

    Właściwości: `modelsField` (lista kluczy modeli), `modeField`
    (testowy/pomocniczy/produkcyjny), `unitsField` (jednostki), `fromField`,
    `toField`, `procedureField`, `actionField` (wdrożenie / zakończenie).
    Akt: `dokument_id` (bieżąca wersja - zwykle opieczętowana).
    Ponowne wykonanie w tej samej sprawie nie dubluje wdrożeń."""
    params, data = ctx.params, ctx.data
    document = act_document(ctx)
    if not document.current_version_no:
        raise ServiceTaskError(f"Akt '{document.title}' nie ma wersji pliku")
    keys = [str(k.get('value') if isinstance(k, Mapping) else k)
            for k in _list(get_path(data, params.get('modelsField')))]
    if not keys:
        raise ServiceTaskError("Akt nie wskazuje żadnego obiegu")
    models = {m.key: m for m in ctx.db.execute(
        select(ProcessModel).where(ProcessModel.key.in_(keys))).scalars()}
    unknown = [k for k in keys if k not in models]
    if unknown:
        raise ServiceTaskError(f"Nieznane obiegi: {', '.join(unknown)}")
    try:
        units = [rollouts.unit_id(u) for u in _list(get_path(data, params.get('unitsField')))]
    except rollouts.RolloutError as exc:
        raise ServiceTaskError(str(exc)) from exc
    valid_from = _date(get_path(data, params.get('fromField')), params.get('fromField') or 'od')
    if valid_from is None:
        raise ServiceTaskError("Podaj datę rozpoczęcia wdrożenia")
    action = str(get_path(data, params.get('actionField')) or 'wdrożenie').strip().lower()

    done_here = {r.process_model_id for r in ctx.db.execute(select(ProcessRollout).where(
        ProcessRollout.process_instance_id == ctx.instance.id)).scalars()}
    created, closed = [], []
    try:
        if action.startswith('zako'):
            for key in keys:
                for rollout in rollouts.close_rollouts(ctx.db, process_model=models[key], org_unit_ids=units,
                                              on=valid_from, actor=ctx.actor,
                                              reason=f"zakończone aktem {document.title}"):
                    closed.append({'obieg': key, 'wdrozenie': str(rollout.id)})
        else:
            mode = rollouts.MODE_ALIASES.get(str(get_path(data, params.get('modeField')) or '').strip().lower())
            if mode is None:
                raise ServiceTaskError("Wybierz tryb: testowy, pomocniczy albo produkcyjny")
            valid_to = _date(get_path(data, params.get('toField')), params.get('toField') or 'do')
            procedure = get_path(data, params.get('procedureField'))
            for key in keys:
                if models[key].id in done_here:
                    continue
                rollout = rollouts.create_rollout(
                    ctx.db, process_model=models[key], mode=mode, org_unit_ids=units,
                    valid_from=valid_from, valid_to=valid_to, act_document=document,
                    act_version_no=document.current_version_no, previous_procedure=procedure,
                    actor=ctx.actor, process_instance=ctx.instance)
                created.append({'obieg': key, 'wdrozenie': str(rollout.id), 'tryb': mode.value})
    except rollouts.RolloutError as exc:
        raise ServiceTaskError(str(exc)) from exc

    if created or closed:
        add_event(ctx, EventType.ROLLOUT_CHANGED, {'document_id': str(document.id),
                                                   'act_version_no': document.current_version_no,
                                                   'created': created, 'closed': closed})
    return handlers.done({'wdrozenia': created, 'zakonczenia': closed})
