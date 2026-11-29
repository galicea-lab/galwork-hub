# wf/handlers/projekty.py
# 2026-11-28: krok systemowy obiegu Projekt (galwork-models/projekty/projekt) -
# akceptacja planu działań prowadzona poza obiegami BPMN.
"""`projekty.akceptacja` - ślad decyzji podjętej poza obiegiem.

Akceptacja planu działań (i jego ponowna akceptacja po zmianach) odbywa się
poza systemem: na posiedzeniu, w korespondencji albo w narzędziu do
zarządzania projektami. Krok nie prowadzi tej decyzji - tylko ją zapisuje:

  * czyta wynik z pola danych sprawy (`dataField`, domyślnie
    `Akceptacja planu działań`): `zatwierdzona` albo `do poprawy` (także
    warianty: akceptacja/tak/approved, odrzucona/poprawa/reject),
  * wyniku nie ma i właściwość `waitForExternal=true` - `retry`, czyli
    czekanie na system zewnętrzny, który wynik dopisze do danych sprawy
    (budzi sprawę `scripts/wf_wake.py` albo `POST /process-instances/{id}/wake`),
  * wyniku nie ma bez tej właściwości - `ServiceTaskInputRequired`: osoba
    potwierdza decyzję podjętą poza systemem w panelu sprawy (`input_request`),
  * wynik nierozpoznany - j.w., ale z listą dopuszczalnych wartości.

Krok zapisuje też `projekt_instance_id` i `projekt_nazwa`. Dzięki temu
`sendTask` do repozytorium aktów (krok „Eksploatacja”) wypełnia sprawie aktu
pole `Projekt wdrożenia` - zarządzenie jest dowiązane do projektu, z którego
powstało (zob. galwork-dashboard, karta aktu).
"""
from __future__ import annotations

from typing import Any, Mapping

from wf import handlers
from wf.handlers import ServiceContext, ServiceResult

#: wynik akceptacji, na którym bramka za krokiem wybiera ścieżkę
APPROVED = 'zatwierdzona'
TO_FIX = 'do poprawy'

DEFAULT_FIELD = 'Akceptacja planu działań'
FIELD_PROP = 'dataField'
EXTERNAL_PROP = 'waitForExternal'

#: warianty zapisu wyniku (bez wielkości liter, spacje znormalizowane)
_ALIASES: dict[str, tuple[str, ...]] = {
    APPROVED: ('zatwierdzona', 'zatwierdzony', 'zatwierdzone', 'zatwierdzam',
               'akceptacja', 'akceptuję', 'akceptuje', 'ok', 'tak',
               'approved', 'accept', 'accepted'),
    TO_FIX: ('do poprawy', 'poprawa', 'do uzupełnienia', 'uzupełnienie',
             'odrzucona', 'odrzucony', 'odrzucam', 'nie',
             'rejected', 'reject', 'fix'),
}
#: pola wyniku w wartości obiektowej (np. z integracji)
_STATUS_KEYS = ('wynik', 'status', 'decyzja', 'akceptacja')
#: pola opisu w wartości obiektowej
_NOTE_KEYS = ('uwagi', 'opis', 'komentarz', 'uzasadnienie')


def _text(value: Any) -> str:
    return ' '.join(str(value).split()).strip().lower()


def _normalized(value: Any) -> str | None:
    text = _text(value)
    if not text:
        return None
    for result, aliases in _ALIASES.items():
        if text in aliases:
            return result
    return None


def _blank(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (Mapping, list, tuple, set)):
        return not value
    return False


def _entry(value: Any) -> Any:
    """Pierwsza pozycja, gdy integracja przysłała listę (inaczej sama wartość)."""
    if isinstance(value, (list, tuple)):
        return _entry(value[0]) if value else None
    return value


def _first(value: Any) -> Any:
    """Wynik z wartości pola: obiekt (`wynik`/`status`/...) albo zwykły tekst."""
    entry = _entry(value)
    if isinstance(entry, Mapping):
        for key in _STATUS_KEYS:
            if key in entry:
                return entry[key]
        return None
    return entry


def _note(value: Any) -> str | None:
    entry = _entry(value)
    if not isinstance(entry, Mapping):
        return None
    for key in _NOTE_KEYS:
        text = str(entry.get(key) or '').strip()
        if text:
            return text
    return None


def decision(value: Any) -> tuple[str | None, str | None]:
    """(wynik, uwagi) z wartości pola: `zatwierdzona`/`do poprawy` albo (None, uwagi)."""
    return _normalized(_first(value)), _note(value)


def _waiting_for_external(params: Mapping[str, str]) -> bool:
    return _text(params.get(EXTERNAL_PROP)) in ('1', 'true', 'tak', 'yes', 'on')


def _ask(field: str, value: Any) -> str:
    if _blank(value):
        return (f"Potwierdź akceptację prowadzoną poza obiegiem: „{field}” - "
                f"wpisz „{APPROVED}” albo „{TO_FIX}”")
    return (f"Nierozpoznany wynik w polu „{field}”: {value!r} - "
            f"wpisz „{APPROVED}” albo „{TO_FIX}”")


@handlers.handler('projekty.akceptacja')
def akceptacja(ctx: ServiceContext) -> ServiceResult:
    """Potwierdzenie akceptacji planu działań prowadzonej poza obiegiem.

    Właściwości kroku: `dataField` (pole wyniku, domyślnie
    `Akceptacja planu działań`), `waitForExternal` (`true` - czekaj na wynik
    z systemu zewnętrznego przez `retry`, zamiast pytać użytkownika),
    `retryMinutes` (odstęp ponowienia)."""
    params, data = ctx.params, ctx.data
    field = (params.get(FIELD_PROP) or DEFAULT_FIELD).strip() or DEFAULT_FIELD
    value = data.get(field)
    result, note = decision(value)
    if result is None:
        if _blank(value) and _waiting_for_external(params):
            return handlers.retry(ctx.retry_after())
        raise handlers.ServiceTaskInputRequired(_ask(field, value), [field])
    outcome: dict[str, Any] = {
        'akceptacja_wynik': result,
        'projekt_instance_id': str(ctx.instance.id),
        'projekt_nazwa': str(data.get('Nazwa projektu') or ctx.instance.title or '').strip(),
    }
    if note:
        outcome['akceptacja_uwagi'] = note
    return handlers.done(outcome)
