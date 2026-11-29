# wf/services/process/forms.py
# 2026-11-28: formularze zadań i startu (userTask / startEvent): JSON Schema
# + uiSchema z plików wersji, szablony Jinja, filtr `x-permissions` dla kroku
# (z buforem w Redis), wstrzykiwany wybór ścieżki bramki (`chosen_path`),
# dane wstępne i walidacja wysłanych danych.
from __future__ import annotations

import json
import logging
from typing import Any, Mapping

from jinja2.exceptions import TemplateError
from jinja2.sandbox import SandboxedEnvironment

from core.redis_cache import cache_get_json, cache_set_json
from wf.engine.decisions import DEFAULT_FIELD, decisions_enabled, default_value, inject_decision
from wf.engine import start_event_name
from wf.models import HumanTask, ProcessModelVersion
from wf.services.form_permissions import (filter_form_for_step, has_x_permissions,
                                         protect_submitted_data, prune_data_for_step)
from wf.services.process.errors import FormRenderError, InvalidTaskDataError
from wf.services.process.model_files import bpmn_files, build_spec_json, form_key

logger = logging.getLogger(__name__)


_jinja: SandboxedEnvironment | None = None


def jinja_env() -> SandboxedEnvironment:
  """Współdzielone środowisko Jinja (jak w Spiff-Arenej) - bezpieczny sandbox."""
  global _jinja
  if _jinja is None:
    _jinja = SandboxedEnvironment(autoescape=False)
  return _jinja


def render_form_json(template: Any, data: Mapping[str, Any] | None = None) -> dict[str, Any]:
  """Renderuje szablon Jinja w formularzu i parsuje wynik do słownika.

  Spiff-Arena renderuje schematy po stronie serwera danymi zadania, zanim
  trafią do react-jsonschema-form. Kontekst to klucze danych zadania oraz
  `data` (pełny słownik) - bez markerów Jinja to zwykły JSON.
  """
  if isinstance(template, Mapping):
    text = json.dumps(template, ensure_ascii=False)
  elif isinstance(template, str):
    text = template
  else:
    raise FormRenderError(f'Formularz musi być obiektem JSON (jest: {type(template).__name__})')

  if '{%' in text or '{{' in text:
    context = {key: value for key, value in dict(data or {}).items() if isinstance(key, str)}
    context['data'] = dict(data or {})
    try:
      text = jinja_env().from_string(text).render(**context)
    except TemplateError as exc:
      raise FormRenderError(f'Szablon formularza nie renderuje się: {exc}') from exc

  try:
    parsed = json.loads(text)
  except ValueError as exc:
    raise FormRenderError(f'Formularz nie jest poprawnym JSON: {exc}') from exc
  if not isinstance(parsed, dict):
    raise FormRenderError('Formularz musi być obiektem JSON')
  return parsed


def form_entry(forms: Mapping[str, Any], form_files: Mapping[str, Any],
                bpmn_task_id: str | None, kind: str) -> Any:
  """Treść formularza: plik wskazany w rozszerzeniu BPMN, potem klucz = id."""
  if bpmn_task_id:
    mapping = form_files.get(bpmn_task_id) or {}
    file_name = mapping.get(kind)
    if file_name:
      entry = forms.get(form_key(str(file_name)))
      if entry is not None:
        return entry
    return forms.get(bpmn_task_id)
  return None


def try_parse_json(value: Any) -> dict[str, Any] | None:
  """Jak wnętrze `render_form_json`, ale bez renderowania Jinja i bez
  podnoszenia wyjątku - używane tylko do sprawdzenia/zastosowania filtra
  `x-permissions` (wf/services/form_permissions.py) na treści formularza
  zanim dojdzie do niej Jinja (zob. task_form)."""
  if isinstance(value, Mapping):
    return dict(value)
  if not isinstance(value, str):
    return None
  try:
    parsed = json.loads(value)
  except ValueError:
    return None
  return parsed if isinstance(parsed, dict) else None


class FormsMixin:
  """Formularze zadań i startu procesu."""

  def form_spec(self, version: ProcessModelVersion) -> dict[str, Any]:
    """Schematy formularzy wersji: pliki wersji + `spec_json` (nakładka).

    Pliki JSON_SCHEMA/UI_SCHEMA i rozszerzenia BPMN (`formJsonSchemaFilename`)
    liczone są zawsze, a `ProcessModelVersion.spec_json` nakłada się na wierzch -
    dzięki temu wersje tworzone bez plików (np. w testach) działają po staremu.
    """
    derived = build_spec_json(
      (file.file_name, file.file_type, file.content) for file in version.files)
    stored = version.spec_json if isinstance(version.spec_json, Mapping) else {}

    def merged(section: str) -> dict[str, Any]:
      result = dict(derived.get(section) or {})
      result.update(stored.get(section) or {})
      return result

    return {
      'forms': merged('forms'),
      'uischemas': merged('uischemas'),
      'form_files': merged('form_files'),
      'decisions': merged('decisions'),
      'start_form': stored.get('start_form') or derived.get('start_form'),
    }

  def form_schema(self, version: ProcessModelVersion, bpmn_task_id: str | None,
                  data: Mapping[str, Any] | None = None) -> dict[str, Any] | None:
    """JSON Schema formularza zadania, wyrenderowany danymi (Jinja).

    `None` = zadanie nie ma formularza (klient pokazuje zapasowy edytor JSON).
    """
    spec = self.form_spec(version)
    entry = form_entry(spec['forms'], spec['form_files'], bpmn_task_id, 'schema')
    return render_form_json(entry, data) if entry is not None else None

  def form_ui_schema(self, version: ProcessModelVersion, bpmn_task_id: str | None,
                     data: Mapping[str, Any] | None = None) -> dict[str, Any] | None:
    """UI Schema (react-jsonschema-form) formularza zadania."""
    spec = self.form_spec(version)
    entry = form_entry(spec['uischemas'], spec['form_files'], bpmn_task_id, 'ui')
    return render_form_json(entry, data) if entry is not None else None

  def task_form(self, version: ProcessModelVersion, human_task: HumanTask,
               data: Mapping[str, Any] | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """JSON Schema + UI Schema formularza zadania (`GET /tasks/{id}/form`),
    przefiltrowane wg macierzy `x-permissions` dla kroku `human_task.name` -
    zob. wf/services/form_permissions.py - i wynik
    tego filtrowania zbuforowany w Redis (core/redis_cache.py), żeby nie
    przeliczać go przy każdym wejściu w zadanie (ten sam wynik dla
    wszystkich instancji tego procesu w tym kroku).

    Formularze bez `x-permissions` (Spiff-Arena/Jinja) nie są filtrowane ani buforowane 
    - zachowanie identyczne jak dawne `form_schema()`/`form_ui_schema()` wywołane osobno.
    """
    spec = self.form_spec(version)
    schema_entry = form_entry(spec['forms'], spec['form_files'], human_task.bpmn_task_id, 'schema')
    if schema_entry is None:
      # Zadanie bez formularza: nadal może mieć decyzję gatewaya, więc nie
      # wychodzimy wcześnie - niżej wstrzykniemy schemat z samym wyborem.
      schema, ui_schema = {}, {}
    else:
      ui_entry = form_entry(spec['uischemas'], spec['form_files'], human_task.bpmn_task_id, 'ui')
      schema_obj = try_parse_json(schema_entry)
      if schema_obj is None or not has_x_permissions(schema_obj):
        # Nie da się sparsować bez renderowania Jinja (szablon Spiff-Arena),
        # albo formularz w ogóle nie niesie macierzy `x-permissions` - to samo
        # zachowanie jak dawne form_schema()/form_ui_schema() wywołane osobno.
        schema = render_form_json(schema_entry, data)
        ui_schema = render_form_json(ui_entry, data) if ui_entry is not None else {}
      else:
        ui_obj = try_parse_json(ui_entry) or {}
        filtered_schema, filtered_ui = self._filtered_step_form(
          version, human_task, schema_obj, ui_obj)
        schema = render_form_json(filtered_schema, data)
        ui_schema = render_form_json(filtered_ui, data)

    # 2026-10-17: wybór ścieżki generowany z BPMN (wf/engine/decisions.py).
    # Wstrzykujemy po filtrze `x-permissions` i po renderowaniu Jinja, żeby
    # pole nie zniknęło i żeby nie nadpisywać formularza biznesowego, który
    # ma już własne `chosen_path`. Działa też dla zadań bez formularza.
    decision = (spec.get('decisions') or {}).get(human_task.bpmn_task_id or '')
    if decision and decisions_enabled():
      if decision.get('blocked'):
        logger.warning('Decyzja %s pominięta: %s', human_task.bpmn_task_id,
                       decision.get('block_reason'))
      else:
        schema, ui_schema = inject_decision(schema, ui_schema, decision)
    return schema, ui_schema

  def _filtered_step_form(self, version: ProcessModelVersion, human_task: HumanTask,
                          schema_obj: Mapping[str, Any], ui_obj: Mapping[str, Any]
                          ) -> tuple[dict[str, Any], dict[str, Any]]:
    """Schemat i UI Schema przefiltrowane dla kroku, z buforem w Redis."""
    spec = self.form_spec(version)
    mapping = (spec['form_files'].get(human_task.bpmn_task_id) or {})
    schema_file_key = form_key(str(mapping.get('schema') or human_task.bpmn_task_id or ''))
    # `version.content_hash` w kluczu: nowa (re)publikacja procesu dostaje
    # inny hash, więc stary wpis w Redis po prostu nigdy nie trafia (nie
    # trzeba go jawnie unieważniać).
    cache_key = (f"wf:task-form:{version.content_hash}:{schema_file_key}:"
                f"{human_task.bpmn_task_id}")

    cached = cache_get_json(cache_key)
    if isinstance(cached, Mapping) and 'schema' in cached:
      return cached['schema'], cached.get('ui_schema') or {}
    filtered_schema, filtered_ui = filter_form_for_step(schema_obj, ui_obj, human_task.name)
    cache_set_json(cache_key, {'schema': filtered_schema, 'ui_schema': filtered_ui})
    return filtered_schema, filtered_ui

  # -BEGIN 2026-11-19
  def _step_schemas(self, version: ProcessModelVersion, human_task: HumanTask
                    ) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """(pełny schemat, schemat kroku) formularza z `x-permissions`, inaczej
    None. Szablonów Jinja nie da się sparsować bez renderowania, więc te
    formularze - jak w `task_form` - nie są filtrowane."""
    spec = self.form_spec(version)
    schema_entry = form_entry(spec['forms'], spec['form_files'], human_task.bpmn_task_id, 'schema')
    schema_obj = try_parse_json(schema_entry) if schema_entry is not None else None
    if schema_obj is None or not has_x_permissions(schema_obj):
      return None
    ui_entry = form_entry(spec['uischemas'], spec['form_files'], human_task.bpmn_task_id, 'ui')
    filtered_schema, _ui = self._filtered_step_form(
      version, human_task, schema_obj, try_parse_json(ui_entry) or {})
    return schema_obj, filtered_schema

  def visible_form_data(self, version: ProcessModelVersion, human_task: HumanTask,
                        data: Mapping[str, Any]) -> dict[str, Any]:
    """Dane formularza do wysłania przeglądarce: bez wartości pól, które
    `x-permissions` ukrywa w tym kroku. Pozostałe dane procesu (spoza
    schematu) przechodzą bez zmian."""
    schemas = self._step_schemas(version, human_task)
    if schemas is None:
      return dict(data or {})
    return prune_data_for_step(schemas[0], schemas[1], data)

  def protected_form_data(self, version: ProcessModelVersion, human_task: HumanTask,
                          form_data: Mapping[str, Any],
                          current: Mapping[str, Any]) -> dict[str, Any]:
    """Wysłane dane bez zmian w polach ukrytych i tylko do odczytu w kroku."""
    schemas = self._step_schemas(version, human_task)
    if schemas is None:
      return dict(form_data or {})
    return protect_submitted_data(schemas[0], schemas[1], form_data, current)
  # -END

  def start_form(self, version: ProcessModelVersion,
                 data: Mapping[str, Any] | None = None
                 ) -> tuple[str | None, dict[str, Any] | None, dict[str, Any] | None]:
    """Formularz startowy procesu (startEvent): (id elementu, JSON Schema, ui)."""
    spec = self.form_spec(version)
    start = spec.get('start_form')
    if not isinstance(start, Mapping):
      return None, None, None
    task_id = start.get('task_id') or start.get('bpmn_task_id')
    schema = form_entry(spec['forms'], spec['form_files'], task_id, 'schema')
    if start.get('schema'):
      schema = spec['forms'].get(form_key(str(start['schema'])), schema)
    ui_schema = form_entry(spec['uischemas'], spec['form_files'], task_id, 'ui')
    if start.get('ui'):
      ui_schema = spec['uischemas'].get(form_key(str(start['ui'])), ui_schema)
    # 2026-11-13: x-permissions jak w formularzu zadania - krok = nazwa
    # zdarzenia startowego (dawne zadanie "Start" przeniesione na startEvent).
    schema_obj = try_parse_json(schema) if schema is not None else None
    if schema_obj is not None and has_x_permissions(schema_obj):
      step = start_event_name(bpmn_files(version).values(), task_id) or task_id
      schema, ui_schema = filter_form_for_step(schema_obj, try_parse_json(ui_schema) or {}, step)
    return (task_id,
            render_form_json(schema, data) if schema is not None else None,
            render_form_json(ui_schema, data) if ui_schema is not None else None)

  def validate_start_data(self, version: ProcessModelVersion,
                          data: Mapping[str, Any] | None) -> None:
    """2026-11-13: dane startu z formularza (POST /process-instances)
    względem formularza startowego - jak `_validate_form_data` zadania."""
    try:
      _task_id, schema, _ui = self.start_form(version, data=dict(data or {}))
    except FormRenderError as exc:
      raise InvalidTaskDataError(f"Formularz startowy nie renderuje się: {exc}") from exc
    if not schema:
      return
    import jsonschema
    try:
      jsonschema.validate(instance=dict(data or {}), schema=schema)
    except jsonschema.ValidationError as exc:
      raise InvalidTaskDataError(f"Dane startowe są nieprawidłowe: {exc.message}") from exc

  def decision_for(self, version: ProcessModelVersion,
                   bpmn_task_id: str | None) -> Mapping[str, Any] | None:
    """Decyzja gatewaya przypisana do zadania (dict z `spec_json['decisions']`)."""
    if not bpmn_task_id:
      return None
    return (self.form_spec(version).get('decisions') or {}).get(bpmn_task_id)

  def _prefill_decision(self, data: dict[str, Any],
                        human_task: HumanTask) -> dict[str, Any]:
    """Zaznacza domyślną opcję od razu w formularzu (bez klikania)."""
    if not decisions_enabled():
      return data
    decision = self.decision_for(self.task_version(human_task), human_task.bpmn_task_id)
    if not decision or decision.get('blocked'):
      return data
    field = str(decision.get('field') or DEFAULT_FIELD)
    value = default_value(decision)
    # 2026-10-20 (odtworzone testem na żywym silniku: wniosek-zakupowy.bpmn,
    # 4 kolejne po sobie decyzje Zatwierdź/Odrzuć): `data[field]` może już
    # istnieć z wartością `None` - nie dlatego, że formularz biznesowy
    # świadomie coś wybrał, ale bo `engine.complete()` zostawia
    # `chosen_path=None` na zadaniu BEZ wyboru (komentarz w wf/engine/runtime.py:
    # "zostaje dotychczasowe None"), a ta wartość propaguje się do
    # kolejnego zadania w tej samej gałęzi (ten sam field name dla
    # WSZYSTKICH decyzji procesu). `setdefault` by to potraktował jako
    # "formularz biznesowy już coś wybrał" i nie podstawił domyślnej opcji
    # TEGO gatewaya - stąd `None` liczy się tu jak "brak", nie jak "wybrano
    # None". Realny, NIE-None wybór formularza biznesowego wciąż wygrywa.
    if value is not None and data.get(field) is None:
      data[field] = value
    return data

  def task_form_data(self, workflow, human_task: HumanTask) -> dict[str, Any]:
    """Dane wstępne formularza.

    SpiffWorkflow trzyma dane w trzech miejscach: `workflow.data` (dane startowe
    i podsumowanie instancji), `task.data` ukończonego zadania (wynik jego
    formularza) oraz `task.data` bieżącego zadania. Ścieżka przodków bieżącego
    zadania to gałąź procesu, więc dane z niej (od korzenia do zadania)
    nakładamy na dane instancji. Gdy instancji nie da się odtworzyć, zostaje
    `submitted_data` albo podsumowanie instancji.

    2026-10-17: dokładamy domyślną opcję decyzji gatewaya, żeby w formularzu
    była zaznaczona od razu (`chosen_path = "__default__"`).
    """
    data: dict[str, Any] = dict(getattr(workflow, 'data', None) or {})
    try:
      spiff_task = self.engine.get_task(workflow, human_task.id)
    except KeyError:
      data = {**data, **dict(human_task.submitted_data
                             or human_task.process_instance.summary or {})}
      return self._prefill_decision(data, human_task)
    # 2026-11-13: zadanie podprocesu widzi tylko dane podprocesu - bez
    # danych rodzica, których podproces nie dostał (ioSpecification).
    data = dict(getattr(spiff_task.workflow, 'data', None) or {})
    chain: list[Any] = []
    node = spiff_task
    while node is not None:
      chain.append(node)
      node = node.parent
    for node in reversed(chain):
      data.update(node.data or {})
    return self._prefill_decision(data, human_task)

  def _validate_form_data(self, human_task: HumanTask, version: ProcessModelVersion,
                          form_data: Mapping[str, Any],
                          render_data: Mapping[str, Any] | None = None) -> None:
    """Waliduje dane formularza względem JSON Schema (po renderowaniu Jinja).

    2026-10-15: `task_form()` (ten sam, który serwuje `GET
    /tasks/{id}/form`) - nie `form_schema()` wprost - żeby walidacja
    zawsze odpowiadała temu, co użytkownik faktycznie widział (schemat
    przefiltrowany wg `x-permissions` dla tego kroku: pola "none" nie są
    wymagane, bo ich w ogóle nie było na formularzu). Zob. docstring
    wf/routers/human_task_router.py::get_task_form - "ten sam schemat,
    który później waliduje complete".
    """
    try:
      schema, _ui_schema = self.task_form(
        version, human_task, render_data if render_data is not None else form_data)
    except FormRenderError as exc:
      # Błędny szablon/schemat to problem danych zadania, nie błąd serwera.
      raise InvalidTaskDataError(
        f"Formularz zadania '{human_task.name}' nie renderuje się: {exc}") from exc
    if not schema:
      return
    try:
      import jsonschema
    except ImportError:  # pragma: no cover - jsonschema jest zależnością
      logger.warning('jsonschema nie jest zainstalowane - pomijam walidację formularza')
      return
    try:
      jsonschema.validate(instance=dict(form_data or {}), schema=schema)
    except jsonschema.ValidationError as exc:
      raise InvalidTaskDataError(f"Dane zadania '{human_task.name}' są nieprawidłowe: {exc.message}") from exc
