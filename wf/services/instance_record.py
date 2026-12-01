# wf/services/instance_record.py
# coding: utf-8
"""
2026-11-22 (H4, custom_dashboard2.md §3.2, §4.1): karta obiektu - dane sprawy
w formularzu tylko do odczytu, bez kodu domenowego.

`GET /process-instances/{id}/record` składa:

  * krok karty - `galwork.record_step` z process_model.json (nazwa zadania albo
    zdarzenia startowego); domyślnie zdarzenie startowe,
  * formularz tego kroku przefiltrowany przez `x-permissions` dla tej nazwy
    (pole `none` nie trafia na kartę) i wymuszony jako tylko do odczytu
    (`readOnly` w korzeniu schematu, `ui:readonly`, bez przycisku),
  * dane BIEŻĄCE (`instance_metadata.current_data`), PRZYCIĘTE do pól, które
    zostały w schemacie - pola ukryte w kroku nie wychodzą do przeglądarki,
  * `edit_task_id` - otwarte zadanie `galwork.edit_step`, które użytkownik może
    wykonać (podjęte przez niego albo nie podjęte, a on jest kandydatem lub
    kandydatów brak - jak `GET /tasks/my`),
  * wydruki (`x-print`) - tylko dla uczestników, jak `GET .../prints`.

Formularz z szablonem Jinja jest renderowany bieżącymi danymi przed filtrem.
Model bez formularza w kroku karty: `has_form = false` (klient pokazuje przebieg).
"""
from __future__ import annotations

import copy
import xml.etree.ElementTree as ET
from typing import Any, Iterable, Mapping

from wf.engine import BPMN_NS
from wf.models import HumanTask, ProcessInstance
from wf.schemas.wf_schemas import CurrentUser, HumanTaskStatus
# 2026-11-30: stan wpisu, historia zmian i zapis karty kartoteki.
from wf.engine.decisions import DEFAULT_FIELD, DEFAULT_VALUE
from wf.schemas.wf_schemas import EventType, ProcessInstanceStatus
from wf.services import instance_access, instance_metadata
from wf.services.form_permissions import filter_form_for_step, has_x_permissions
from wf.services.process_service import (
    ProcessService,
    bpmn_files,
    form_entry,
    render_form_json,
    try_parse_json,
)

_ELEMENTS = ('startEvent', 'userTask', 'manualTask', 'task')


def element_ids_by_name(xml_texts: Iterable[str], name: str) -> list[str]:
    """Id elementów (startEvent / zadania) o podanej nazwie."""
    found = []
    for xml_text in xml_texts:
        try:
            root = ET.fromstring(xml_text)
        except ET.ParseError:
            continue
        for tag in _ELEMENTS:
            for element in root.iter(f'{{{BPMN_NS}}}{tag}'):
                if (element.get('name') or '').strip() == name and element.get('id'):
                    found.append(element.get('id'))
    return found


def _start_step(service: ProcessService, version) -> tuple[str | None, str | None]:
    """(nazwa kroku, id elementu) zdarzenia startowego z formularzem."""
    from wf.engine import start_event_name
    start = (service.form_spec(version).get('start_form') or {})
    task_id = start.get('task_id') or start.get('bpmn_task_id')
    if not task_id:
        return None, None
    return start_event_name(bpmn_files(version).values(), task_id) or task_id, task_id


def _resolve(schema: Mapping[str, Any], node: Any) -> Any:
    if isinstance(node, Mapping) and isinstance(node.get('$ref'), str):
        defs = schema.get('$defs') or schema.get('definitions') or {}
        return defs.get(node['$ref'].rsplit('/', 1)[-1], {})
    return node


def prune(root: Mapping[str, Any], node: Any, data: Any) -> Any:
    """Dane ograniczone do pól schematu (obiekty z `properties`, tablice obiektów)."""
    node = _resolve(root, node)
    if not isinstance(node, Mapping):
        return data
    props = node.get('properties')
    if isinstance(props, Mapping) and isinstance(data, Mapping):
        return {key: prune(root, props[key], value) for key, value in data.items() if key in props}
    items = node.get('items')
    if isinstance(items, Mapping) and isinstance(data, list):
        return [prune(root, items, item) for item in data]
    return data


def _readonly(schema: dict[str, Any], ui_schema: dict[str, Any]) -> tuple[dict, dict]:
    schema = copy.deepcopy(schema)
    schema['readOnly'] = True
    schema.pop('required', None)
    ui = copy.deepcopy(ui_schema or {})
    ui['ui:readonly'] = True
    ui['ui:submitButtonOptions'] = {'norender': True}
    return schema, ui


def record_form(service: ProcessService, instance: ProcessInstance, data: Mapping[str, Any]
                ) -> tuple[str | None, dict[str, Any], dict[str, Any]]:
    """(krok karty, schemat tylko do odczytu, UI schema) - puste, gdy brak formularza."""
    version = instance.version
    spec = service.form_spec(version)
    galwork = (version.spec_json or {}).get('galwork') or {}
    start_name, start_id = _start_step(service, version)
    step = galwork.get('record_step') or start_name
    if not step:
        return None, {}, {}
    element_ids = [start_id] if step == start_name and start_id else []
    element_ids += [e for e in element_ids_by_name(bpmn_files(version).values(), step) if e not in element_ids]
    for element_id in element_ids:
        schema_entry = form_entry(spec['forms'], spec['form_files'], element_id, 'schema')
        if schema_entry is None:
            continue
        ui_entry = form_entry(spec['uischemas'], spec['form_files'], element_id, 'ui')
        schema_obj = try_parse_json(schema_entry)
        ui_obj = try_parse_json(ui_entry) if ui_entry is not None else {}
        if schema_obj is None:  # szablon Jinja - najpierw renderowanie danymi
            schema_obj = render_form_json(schema_entry, data)
            ui_obj = render_form_json(ui_entry, data) if ui_entry is not None else {}
        if has_x_permissions(schema_obj):
            schema_obj, ui_obj = filter_form_for_step(schema_obj, ui_obj or {}, step)
        schema = render_form_json(schema_obj, data)
        ui_schema = render_form_json(ui_obj or {}, data)
        return (step, *_readonly(schema, ui_schema))
    return step, {}, {}


def edit_task(instance: ProcessInstance, user: CurrentUser) -> HumanTask | None:
    """Otwarte zadanie `galwork.edit_step`, które użytkownik może wykonać."""
    galwork = ((instance.version.spec_json if instance.version else None) or {}).get('galwork') or {}
    step = galwork.get('edit_step')
    if not step:
        return None
    acting = user.acting_user_ids
    names = set(instance_access.principals(user))
    for task in sorted(instance.tasks or [], key=lambda t: t.created_at, reverse=True):
        if task.status != HumanTaskStatus.OPEN or task.name != step:
            continue
        if task.claimed_by_id is not None:
            if task.claimed_by_id in acting:
                return task
            continue
        candidates = task.candidates or []
        if not candidates or any(c.principal_value in names for c in candidates):
            return task
    return None


def record(service: ProcessService, instance: ProcessInstance, user: CurrentUser) -> dict[str, Any]:
    """Treść odpowiedzi `GET /process-instances/{id}/record`."""
    from wf.services import instance_print
    workflow, _spec = service.load_workflow(instance)
    data = instance_metadata.current_data(service.engine, workflow)
    step, schema, ui_schema = record_form(service, instance, data)
    task = edit_task(instance, user)
    prints = []
    if instance_access.is_participant(instance, user):
        prints = [vars(option) for option in instance_print.available_prints(instance, None)]
    galwork = _galwork(instance)
    register = is_register(galwork)
    changes = history(instance)
    result = {
        'instance_id': instance.id,
        'process_model_key': instance.version.process_model.key if instance.version else None,
        'title': instance.title,
        'status': instance.status,
        'record_step': step,
        'has_form': bool(schema.get('properties')),
        'json_schema': schema,
        'ui_schema': ui_schema,
        'form_data': prune(schema, schema, data) if schema else {},
        'metadata': dict(instance.extracted_metadata or {}),
        'edit_task_id': task.id if task is not None else None,
        'edit_task_name': task.name if task is not None else None,
        'prints': prints,
        # 2026-11-30: stan, ostatnia zmiana i historia (kartoteka i pozostałe karty)
        'state': record_state(instance, galwork),
        'lock_version': instance.lock_version,
        'is_register': register,
        'last_change': changes[0] if changes else _first_entry(instance),
        'history': changes,
    }
    if register and task is not None:
        edit_schema, edit_ui, edit_data = edit_form(service, instance, task, workflow)
        result.update(edit_actions=edit_actions(service, instance, task),
                      edit_schema=edit_schema, edit_ui_schema=edit_ui, edit_data=edit_data)
    return result


# -BEGIN 2026-11-30
# Kartoteka (rejestr, słownik): wpis trwa w zadaniu `galwork.edit_step`, które
# jest też krokiem karty (`record_step`), a bramka po nim ma ścieżkę domyślną
# „Zapisz zmiany” (powrót do tego zadania) i ścieżki kończące (np. „Wycofaj
# z rejestru”). To uprawnienie do edycji, nie praca do wykonania: karta ma
# tryb edycji (podgląd -> edycja -> zapis/anuluj), zapis bez zmian niczego nie
# wykonuje, a zapis ze zmianami dopisuje do dziennika listę zmienionych pól.
# Modele, w których `edit_step` jest zwykłym krokiem pracy (CRM, kancelaria,
# faktura), zostają przy zadaniu wykonywanym z karty.

HISTORY_LIMIT = 20


def _galwork(instance: ProcessInstance) -> dict[str, Any]:
    return dict(((instance.version.spec_json if instance.version else None) or {}).get('galwork') or {})


def is_register(galwork: Mapping[str, Any]) -> bool:
    """Kartoteka: krok edycji jest krokiem karty (pętla „Zapisz zmiany”)."""
    step = galwork.get('edit_step')
    return bool(step) and step == galwork.get('record_step')


def record_state(instance: ProcessInstance, galwork: Mapping[str, Any]) -> str:
    """Stan wpisu dla człowieka: `galwork.states` (krok -> nazwa) albo domyślne nazwy."""
    states = galwork.get('states') if isinstance(galwork.get('states'), Mapping) else {}
    register = is_register(galwork)
    if instance.status == ProcessInstanceStatus.COMPLETED:
        return states.get('__completed__') or ('Wycofany z rejestru' if register else 'Zakończona')
    if instance.status == ProcessInstanceStatus.CANCELLED:
        return states.get('__cancelled__') or 'Anulowana'
    if instance.status == ProcessInstanceStatus.SUSPENDED:
        return 'Wstrzymana'
    if instance.status == ProcessInstanceStatus.ERROR:
        return 'Błąd w obiegu'
    open_steps = list(dict.fromkeys(
        t.name for t in (instance.tasks or [])
        if t.status in (HumanTaskStatus.OPEN, HumanTaskStatus.CLAIMED)))
    edit_step = galwork.get('edit_step')
    work = [name for name in open_steps if not (register and name == edit_step)]
    if work:
        return ', '.join(states.get(name, name) for name in work)
    if register and edit_step in open_steps:
        return states.get(edit_step, 'Aktywny wpis')
    return states.get('__running__', 'W toku')


def _actor_name(event) -> str | None:
    actor = getattr(event, 'actor', None)
    if actor is None:
        return None
    return actor.name or actor.email


def _events(instance: ProcessInstance, event_type: EventType, *, newest_first: bool, limit: int):
    from sqlalchemy import select
    from sqlalchemy.orm import object_session, selectinload
    from wf.models import ProcessEvent
    db = object_session(instance)
    if db is None:
        return []
    order = (ProcessEvent.created_at.desc(), ProcessEvent.id.desc()) if newest_first else \
        (ProcessEvent.created_at, ProcessEvent.id)
    stmt = (select(ProcessEvent).options(selectinload(ProcessEvent.actor))
            .where(ProcessEvent.process_instance_id == instance.id,
                   ProcessEvent.event_type == event_type.value)
            .order_by(*order).limit(limit))
    return db.execute(stmt).scalars().all()


def history(instance: ProcessInstance, limit: int = HISTORY_LIMIT) -> list[dict[str, Any]]:
    """Zmiany wpisu (zdarzenia `record_updated`), najnowsze pierwsze."""
    return [{'at': e.created_at, 'by': _actor_name(e), 'action': (e.payload or {}).get('action'),
             'fields': list((e.payload or {}).get('fields') or [])}
            for e in _events(instance, EventType.RECORD_UPDATED, newest_first=True, limit=limit)]


def _first_entry(instance: ProcessInstance) -> dict[str, Any] | None:
    """Brak zmian zapisanych kartą - utworzenie wpisu jako „ostatnia zmiana”."""
    events = _events(instance, EventType.INSTANCE_STARTED, newest_first=False, limit=1)
    if not events:
        return None
    return {'at': events[0].created_at, 'by': _actor_name(events[0]), 'action': 'Utworzenie wpisu',
            'fields': []}


def _strip_decision(schema: dict[str, Any], ui_schema: dict[str, Any]) -> tuple[dict, dict]:
    """Bez pola wyboru ścieżki - w karcie decyzję zastępują przyciski akcji."""
    schema = copy.deepcopy(schema or {})
    ui = copy.deepcopy(ui_schema or {})
    (schema.get('properties') or {}).pop(DEFAULT_FIELD, None)
    if isinstance(schema.get('required'), list):
        schema['required'] = [r for r in schema['required'] if r != DEFAULT_FIELD]
    ui.pop(DEFAULT_FIELD, None)
    if isinstance(ui.get('ui:order'), list):
        ui['ui:order'] = [k for k in ui['ui:order'] if k != DEFAULT_FIELD]
    ui['ui:submitButtonOptions'] = {'norender': True}
    return schema, ui


def edit_form(service: ProcessService, instance: ProcessInstance, task: HumanTask, workflow
              ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """(schemat, UI, dane) formularza kroku edycji - edytowalny, bez wyboru ścieżki."""
    version = service.task_version(task)
    current = service.task_form_data(workflow, task)
    schema, ui_schema = service.task_form(version, task, current)
    schema, ui_schema = _strip_decision(schema, ui_schema)
    data = service.visible_form_data(version, task, current)
    data = prune(schema, schema, data) if schema.get('properties') else {}
    return schema, ui_schema, data


def edit_actions(service: ProcessService, instance: ProcessInstance, task: HumanTask
                 ) -> list[dict[str, Any]]:
    """Akcje trybu edycji: ścieżki bramki po kroku edycji (domyślna = zapis)."""
    decision = service.decision_for(service.task_version(task), task.bpmn_task_id)
    if not decision or decision.get('blocked'):
        return [{'value': DEFAULT_VALUE, 'label': 'Zapisz zmiany', 'is_default': True}]
    actions = [{'value': str(o.get('value')), 'label': o.get('label') or 'Zapisz zmiany',
                'is_default': bool(o.get('is_default'))} for o in decision.get('options') or []]
    actions.sort(key=lambda a: not a['is_default'])
    return actions


def _labels(schema: Mapping[str, Any], prefix: str = '') -> dict[str, str]:
    labels: dict[str, str] = {}
    for key, node in ((schema or {}).get('properties') or {}).items():
        node = _resolve(schema, node)
        if not isinstance(node, Mapping):
            continue
        labels[prefix + key] = node.get('title') or key
        if isinstance(node.get('properties'), Mapping):
            labels.update(_labels(node, f'{prefix}{key}.'))
    return labels


def changed_paths(before: Any, after: Any, prefix: str = '') -> list[str]:
    """Ścieżki pól, których wartość się zmieniła (obiekty rekurencyjnie;
    puste wartości `None`/''/[]/{} traktowane jak brak)."""
    def empty(value):
        return value in (None, '', [], {})
    if isinstance(before, Mapping) or isinstance(after, Mapping):
        before = before if isinstance(before, Mapping) else {}
        after = after if isinstance(after, Mapping) else {}
        paths: list[str] = []
        for key in dict.fromkeys([*before, *after]):
            paths += changed_paths(before.get(key), after.get(key), f'{prefix}{key}.')
        return paths
    if empty(before) and empty(after):
        return []
    return [] if before == after else [prefix.rstrip('.')]


class RecordError(Exception):
    """Zapis karty niemożliwy (brak uprawnienia do edycji, konflikt wersji)."""

    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


def save_record(service: ProcessService, db, instance: ProcessInstance, user: CurrentUser,
                data: Mapping[str, Any], action: str | None,
                expected_lock_version: int | None = None,
                expected_task_id=None) -> dict[str, Any]:
    """Zapis karty kartoteki: wykonuje zadanie `edit_step` wybraną ścieżką.

    Ścieżka domyślna („Zapisz zmiany”) bez zmienionych pól nie wykonuje
    zadania i niczego nie zapisuje. Każde wykonanie dopisuje zdarzenie
    `record_updated` z etykietami zmienionych pól (bez wartości)."""
    if not is_register(_galwork(instance)):
        raise RecordError('Ten obieg nie ma edycji w karcie - wykonaj zadanie sprawy', 409)
    task = edit_task(instance, user)
    if task is None:
        raise RecordError('Nie możesz edytować tego wpisu', 403)
    if ((expected_lock_version is not None and instance.lock_version != expected_lock_version)
            or (expected_task_id is not None and str(task.id) != str(expected_task_id))):
        raise RecordError('Wpis zmienił się w międzyczasie - odśwież kartę', 409)
    actions = edit_actions(service, instance, task)
    default = next((a for a in actions if a['is_default']), actions[0])
    chosen = default if action in (None, '', DEFAULT_VALUE) else next(
        (a for a in actions if a['value'] == action), None)
    if chosen is None:
        raise RecordError(f'Nieznana akcja: {action}', 422)

    workflow, _spec = service.load_workflow(instance)
    version = service.task_version(task)
    current = service.task_form_data(workflow, task)
    submitted = {k: v for k, v in dict(data or {}).items() if k != DEFAULT_FIELD}
    effective = service.protected_form_data(version, task, submitted, current)
    paths = changed_paths({k: current.get(k) for k in effective}, effective)
    schema, _ui, _data = edit_form(service, instance, task, workflow)
    labels = _labels(schema)
    fields = [labels.get(path, path) for path in paths]

    if chosen['is_default'] and not paths:
        return {'result': 'unchanged', 'action': chosen['label'], 'fields': []}

    form_data = {**effective}
    if service.decision_for(version, task.bpmn_task_id):
        form_data[DEFAULT_FIELD] = chosen['value']
    service.complete_task(db, task, user, form_data)
    service._add_event(db, instance, EventType.RECORD_UPDATED, actor=user, human_task_id=task.id,
                       payload={'action': chosen['label'], 'fields': fields})
    db.commit()
    return {'result': 'saved' if chosen['is_default'] else 'action', 'action': chosen['label'],
            'fields': fields}
# -END
