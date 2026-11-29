# wf/handlers/pisma.py
# 2026-11-28: krok systemowy obiegu Pisma przychodzące
# (galwork-models/kancelaria/pisma-przychodzace) - numer w teczce i sygnatura.
# 2026-11-29: teczka jako referencja do rejestru `sprawy/teczka-sprawy`
# (`teczkaModel`) - pole wybiera wpis rejestru, a sygnatura bierze jego numer.
"""`pisma.teczka-numer` - numer kolejny pisma w teczce i sygnatura kancelaryjna.

Włożenie pisma do teczki jest czynnością kancelarii (krok użytkownika), ale
numeracja jest wyliczeniem, nie decyzją: kolejny numer w teczce to liczba
pism już w niej zarejestrowanych + 1. Hub liczy to z metadanych spraw
(`metadata_extraction_paths`: `teczka`), a nie z ręcznie wpisywanej liczby.

Właściwości kroku (BPMN):

  * `teczkaField` - pole z symbolem teczki (domyślnie `Teczka.Teczka Sprawy`),
  * `numberField` - pole numeru (domyślnie `Teczka.kolejny nr w teczce`),
  * `signatureField` - pole sygnatury (domyślnie
    `Teczka.Sygnatura dokumentu wg instrukcji kancelaryjnej`),
  * `doneField` - znacznik włożenia (domyślnie `Teczka.[tech]włożone`);
    pusty tekst = nie zapisujemy znacznika,
  * `linkField` - opcjonalny link do teczki (ustawiany tylko z `linkTemplate`),
  * `template` - wzór sygnatury z `{teczka}`, `{nr}`, `{rok}`, `{teczka_id}`
    (domyślnie `{teczka}/{nr}/{rok}`),
  * `linkTemplate` - wzór linku z tymi samymi podstawieniami (opcjonalny),
  * `teczkaModel` - (2026-11-29) klucz modelu rejestru teczek, np.
    `teczka-sprawy`: pole trzyma wtedy **identyfikator sprawy teczki**
    (wybór z rejestru `teczki-spraw`), a nie tekstowy symbol. Sygnatura
    dostaje numer teczki z jej metadanych (`teczkaNumberPath`),
  * `teczkaNumberPath` - klucz metadanych teczki z numerem (domyślnie
    `nr_teczki`); gdy teczka nie ma numeru, używany jest jej tytuł,
  * `renumber` - `true` = przelicz numer także wtedy, gdy pole numeru już
    jest wypełnione (ścieżka „zmiana teczki”); domyślnie krok jest
    idempotentny.

Krok jest idempotentny: pismo, które ma już numer, zachowuje go (ponowne
wykonanie po „Sprawdź teraz” nie przesuwa numeracji).
"""
from __future__ import annotations

import uuid
from datetime import date
from typing import Any, Mapping

from sqlalchemy import func, select

from wf import handlers
from wf.handlers import ServiceContext, ServiceResult
from wf.handlers._common import get_path, section_copy
from wf.models import ProcessInstance, ProcessModel, ProcessModelVersion
from wf.schemas.wf_schemas import ProcessInstanceStatus

DEFAULT_TECZKA_FIELD = 'Teczka.Teczka Sprawy'
DEFAULT_NUMBER_FIELD = 'Teczka.kolejny nr w teczce'
DEFAULT_SIGNATURE_FIELD = 'Teczka.Sygnatura dokumentu wg instrukcji kancelaryjnej'
DEFAULT_DONE_FIELD = 'Teczka.[tech]włożone'
DEFAULT_LINK_FIELD = 'Teczka.link'
DEFAULT_TEMPLATE = '{teczka}/{nr}/{rok}'
#: klucz metadanych z symbolem teczki (`metadata_extraction_paths`)
TECZKA_METADATA_KEY = 'teczka'
#: klucz metadanych rejestru teczek z numerem teczki (domyślnie z `teczkaModel`)
DEFAULT_TECZKA_NUMBER_PATH = 'nr_teczki'
TRUTHY = ('true', '1', 'tak', 'yes', 'on')


def _text(data: Mapping[str, Any], path: str) -> str:
    value = get_path(data, path)
    return '' if value is None else str(value).strip()


def _letters_in_teczka(ctx: ServiceContext, teczka: str) -> int:
    """Ile spraw tego modelu jest już w tej teczce (bez bieżącej i anulowanych)."""
    model_id = ctx.instance.version.process_model_id if ctx.instance.version else None
    count = ctx.db.execute(
        select(func.count())
        .select_from(ProcessInstance)
        .where(
            ProcessInstance.id != ctx.instance.id,
            ProcessInstance.status != ProcessInstanceStatus.CANCELLED,
            ProcessInstance.extracted_metadata[TECZKA_METADATA_KEY].as_string() == teczka,
            ProcessInstance.version.has(ProcessModelVersion.process_model_id == model_id),
        )
    ).scalar_one()
    return int(count or 0)


def _teczka_symbol(ctx: ServiceContext, value: str, model_key: str, number_path: str) -> str | None:
    """Symbol teczki dla wartości pola: tekst albo wybór z rejestru teczek.

    Pole z formularza po podłączeniu słownika `teczki-spraw` trzyma
    identyfikator sprawy teczki (słowniki huba zwracają `ProcessInstance.id`),
    a sygnatura potrzebuje jej numeru (`metadata_extraction_paths`). Wartość
    niebędąca identyfikatorem to dawny, tekstowy symbol - zostaje bez zmian;
    identyfikator, którego nie ma w rejestrze, to błąd wyboru (`None`).
    """
    try:
        instance_id = uuid.UUID(value)
    except ValueError:
        return value
    instance = ctx.db.execute(
        select(ProcessInstance)
        .join(ProcessModelVersion,
              ProcessInstance.process_model_version_id == ProcessModelVersion.id)
        .join(ProcessModel, ProcessModelVersion.process_model_id == ProcessModel.id)
        .where(ProcessInstance.id == instance_id, ProcessModel.key == model_key)
    ).scalars().first()
    if instance is None:
        return None
    metadata = instance.extracted_metadata or {}
    return str(metadata.get(number_path) or instance.title or value)


@handlers.handler('pisma.teczka-numer')
def teczka_numer(ctx: ServiceContext) -> ServiceResult:
    """Nadaje numer w teczce i sygnaturę wg instrukcji kancelaryjnej."""
    params, data = ctx.params, ctx.data
    teczka_field = params.get('teczkaField') or DEFAULT_TECZKA_FIELD
    number_field = params.get('numberField') or DEFAULT_NUMBER_FIELD
    signature_field = params.get('signatureField') or DEFAULT_SIGNATURE_FIELD
    done_field = params.get('doneField', DEFAULT_DONE_FIELD)
    link_field = params.get('linkField') or DEFAULT_LINK_FIELD
    renumber = str(params.get('renumber') or '').strip().lower() in TRUTHY

    teczka = _text(data, teczka_field)
    if not teczka:
        raise handlers.ServiceTaskInputRequired(
            "Pismo nie ma teczki - wybierz teczkę sprawy", [teczka_field])

    teczka_model = (params.get('teczkaModel') or '').strip()
    symbol = teczka
    if teczka_model:
        resolved = _teczka_symbol(ctx, teczka, teczka_model,
                                  params.get('teczkaNumberPath') or DEFAULT_TECZKA_NUMBER_PATH)
        if resolved is None:
            raise handlers.ServiceTaskInputRequired(
                f"Wybrana teczka nie jest w rejestrze '{teczka_model}' - wybierz teczkę z listy",
                [teczka_field])
        symbol = resolved

    if _text(data, number_field) and not renumber:
        # już ponumerowane - drugie okrążenie pętli albo „Sprawdź teraz”
        return handlers.done({})

    number = _letters_in_teczka(ctx, teczka) + 1
    values = {'teczka': symbol, 'nr': number, 'rok': date.today().year, 'teczka_id': teczka}
    signature = (params.get('template') or DEFAULT_TEMPLATE).format(**values)
    link_template = params.get('linkTemplate')

    section_name, section = section_copy(data, number_field)
    section[number_field.rsplit('.', 1)[-1]] = str(number)
    section[signature_field.rsplit('.', 1)[-1]] = signature
    if link_template:
        section[link_field.rsplit('.', 1)[-1]] = link_template.format(**values)
    if done_field:
        section[done_field.rsplit('.', 1)[-1]] = True

    outcome: dict[str, Any] = {'teczka_nr': number, 'sygnatura': signature}
    if section_name:
        outcome[section_name] = section
    else:
        outcome.update(section)
    return handlers.done(outcome)
