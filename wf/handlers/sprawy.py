# wf/handlers/sprawy.py
# 2026-11-29: krok systemowy obiegu Teczka sprawy (galwork-models/sprawy/
# teczka-sprawy) - numer teczki w rejestrze, data założenia, rejestrujący.
"""`sprawy.teczka-numer` - numer teczki sprawy w rejestrze.

Zakładanie teczki jest decyzją kancelarii (krok „Założenie teczki”), ale numer
w rejestrze jest wyliczeniem: kolejny numer w roku + 1. Numer teczki jest
identyfikatorem używanym przez inne obiegi (pisma, dokumenty sprawy) w
sygnaturze i w słowniku `teczki-spraw`, dlatego liczy go hub, a nie człowiek.

Właściwości kroku (BPMN):

  * `numberField` - pole numeru teczki (domyślnie `Nr teczki`),
  * `middleField` - część numeru po prefiksie (domyślnie
    `Systemowe.środek numeru teczki`),
  * `prefixField` - prefiks numeru (domyślnie `Systemowe.prefix numeru teczki`),
  * `sequenceField` - licznik w numerze (domyślnie
    `Systemowe.kolejny nr w teczce`),
  * `yearField` - rok (domyślnie `Systemowe.Bieżący rok`),
  * `dateField` - data założenia (domyślnie `Dane teczki.Data założenia`),
  * `ownerField` - osoba rejestrująca (domyślnie
    `Dane teczki.Osoba rejestrująca`),
  * `template` - wzór numeru z `{prefix}`, `{middle}`, `{nr}`, `{year}`
    (domyślnie `{prefix}{middle}/{nr}`; bez prefiksu i środka `{nr}/{year}`).

Numer liczy się z liczby teczek **założonych w danym roku** (bez anulowanych
i bieżącej). Krok jest idempotentny: teczka z numerem zachowuje go. Daty
i osoby nie nadpisujemy, jeśli przyszły w danych startowych (np. `sendTask`
z innego obiegu) - rejestrację potwierdza kancelaria, ale dane pochodzą
z obiegu, który sprawę wszczął.
"""
from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any, Mapping

from sqlalchemy import func, select

from wf import handlers
from wf.handlers import ServiceContext, ServiceResult
from wf.handlers._common import get_path, section_copy
from wf.models import ProcessInstance, ProcessModelVersion
from wf.schemas.wf_schemas import ProcessInstanceStatus

DEFAULT_NUMBER_FIELD = 'Nr teczki'
DEFAULT_PREFIX_FIELD = 'Systemowe.prefix numeru teczki'
DEFAULT_MIDDLE_FIELD = 'Systemowe.środek numeru teczki'
DEFAULT_SEQUENCE_FIELD = 'Systemowe.kolejny nr w teczce'
DEFAULT_YEAR_FIELD = 'Systemowe.Bieżący rok'
DEFAULT_DATE_FIELD = 'Dane teczki.Data założenia'
DEFAULT_OWNER_FIELD = 'Dane teczki.Osoba rejestrująca'
DEFAULT_TEMPLATE = '{prefix}{middle}/{nr}'


def _text(data: Mapping[str, Any], path: str) -> str:
    value = get_path(data, path)
    return '' if value is None else str(value).strip()


def _year(data: Mapping[str, Any], field: str) -> int:
    raw = _text(data, field)
    try:
        return int(raw)
    except ValueError:
        return date.today().year


def _teczki_in_year(ctx: ServiceContext, year: int) -> int:
    """Ile teczek tego modelu założono w `year` (bez bieżącej i anulowanych)."""
    model_id = ctx.instance.version.process_model_id if ctx.instance.version else None
    count = ctx.db.execute(
        select(func.count())
        .select_from(ProcessInstance)
        .where(
            ProcessInstance.id != ctx.instance.id,
            ProcessInstance.status != ProcessInstanceStatus.CANCELLED,
            ProcessInstance.started_at >= datetime(year, 1, 1, tzinfo=UTC),
            ProcessInstance.started_at < datetime(year + 1, 1, 1, tzinfo=UTC),
            ProcessInstance.version.has(ProcessModelVersion.process_model_id == model_id),
        )
    ).scalar_one()
    return int(count or 0)


def _actor_name(ctx: ServiceContext) -> str:
    actor = ctx.actor
    return str(getattr(actor, 'display_name', '') or getattr(actor, 'username', '') or '')


@handlers.handler('sprawy.teczka-numer')
def teczka_numer(ctx: ServiceContext) -> ServiceResult:
    """Nadaje numer teczki, datę założenia i osobę rejestrującą."""
    params, data = ctx.params, ctx.data
    number_field = params.get('numberField') or DEFAULT_NUMBER_FIELD
    prefix_field = params.get('prefixField') or DEFAULT_PREFIX_FIELD
    middle_field = params.get('middleField') or DEFAULT_MIDDLE_FIELD
    sequence_field = params.get('sequenceField') or DEFAULT_SEQUENCE_FIELD
    year_field = params.get('yearField') or DEFAULT_YEAR_FIELD
    date_field = params.get('dateField') or DEFAULT_DATE_FIELD
    owner_field = params.get('ownerField') or DEFAULT_OWNER_FIELD

    if _text(data, number_field):
        # już ponumerowana - ponowne wykonanie kroku nie przesuwa rejestru
        return handlers.done({})

    year = _year(data, year_field)
    number = _teczki_in_year(ctx, year) + 1
    prefix = _text(data, prefix_field)
    middle = _text(data, middle_field)
    if prefix or middle:
        symbol = (params.get('template') or DEFAULT_TEMPLATE).format(
            prefix=prefix, middle=middle, nr=number, year=year)
    else:
        symbol = f'{number}/{year}'

    outcome: dict[str, Any] = {}
    writes: dict[str, dict[str, Any]] = {}

    def put(path: str, value: Any) -> None:
        section, values = section_copy(data, path)
        key = path.rsplit('.', 1)[-1]
        if section:
            writes.setdefault(section, values)[key] = value
        else:
            outcome[key] = value

    put(number_field, symbol)
    put(sequence_field, str(number))
    put(year_field, str(year))
    if not _text(data, date_field):
        put(date_field, date.today().isoformat())
    if not _text(data, owner_field):
        put(owner_field, _actor_name(ctx))

    outcome.update({section: values for section, values in writes.items()})
    return handlers.done(outcome)
