# wf/services/process/model_files.py
# 2026-11-28: pliki wersji modelu -> `ProcessModelVersion.spec_json`: indeks
# formularzy (klucze z nazw plików), decyzje bramek, blok `galwork`
# z process_model.json. Bez bazy i bez silnika.
from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any, Iterable, Mapping

from wf.engine.decisions import read_decisions
from wf.engine import read_form_files
from wf.schemas.wf_schemas import ProcessFileType
from wf.services.process.errors import FormRenderError

if TYPE_CHECKING:
  from wf.models import ProcessModelVersion


# Sufiksy nazw plików Spiff-Areny obcinane przy budowie klucza formularza
# ('ocena.uischema.json' i 'ocena.json' -> klucz 'ocena'). Kolejność ważna:
# najpierw dłuższe sufiksy.
# 2026-10-06: formularze Spiff-Arena (JSON Schema + uiSchema dla RJSF).
_FORM_SUFFIXES = ('.uischema.json', '.ui.json', '_ui.json', '.uischema', '.json')


def form_key(file_name: str) -> str:
  """Klucz formularza z nazwy pliku (patrz _FORM_SUFFIXES)."""
  name = (file_name or '').strip()
  for suffix in _FORM_SUFFIXES:
    if name.endswith(suffix) and len(name) > len(suffix):
      return name[: -len(suffix)]
  return name


# 2026-11-22: blok `galwork` w process_model.json (zob. custom_dashboard2.md §3).
#   `visibility`: "participants" (domyślnie) - sprawę widzą uczestnicy;
#                 "all" - każdy pracownik (2026-11-25: `[wf] staff_groups`)
#                 może ją czytać (lista, szczegóły, komentarze); działania
#                 i dokumenty nadal tylko uczestnicy.
#   2026-11-25: `start_groups`: lista grup Keycloak, które mogą uruchomić
#                 obieg (np. ["student"]); bez niej - pracownicy
#                 (wf/services/start_access.py). Administrator zawsze.
MODEL_META_FILE = 'process_model.json'
VISIBILITY_VALUES = ('participants', 'all')


def _model_json(content: str) -> Mapping[str, Any]:
  try:
    meta = json.loads(content or '{}')
  except ValueError as exc:
    raise FormRenderError(f'{MODEL_META_FILE} nie jest poprawnym JSON: {exc}') from exc
  return meta if isinstance(meta, Mapping) else {}


def read_metadata_paths(content: str) -> list[dict[str, str]]:
  """2026-11-22: `metadata_extraction_paths` z process_model.json (kolumny listy)."""
  from wf.services.instance_metadata import MetadataPathsError, parse_paths
  try:
    return parse_paths(_model_json(content).get('metadata_extraction_paths'))
  except MetadataPathsError as exc:
    raise FormRenderError(f'{MODEL_META_FILE}: {exc}') from exc


def read_model_meta(content: str) -> dict[str, Any]:
  """Blok `galwork` z treści process_model.json (pusty, gdy go nie ma)."""
  meta = _model_json(content)
  galwork = meta.get('galwork') if isinstance(meta, Mapping) else None
  if galwork is None:
    return {}
  if not isinstance(galwork, Mapping):
    raise FormRenderError(f'{MODEL_META_FILE}: "galwork" musi być obiektem')
  for name in ('record_step', 'edit_step', 'list_title'):
    if name in galwork and not (isinstance(galwork[name], str) and galwork[name].strip()):
      raise FormRenderError(f'{MODEL_META_FILE}: galwork.{name} musi być niepustym tekstem')
  visibility = galwork.get('visibility', 'participants')
  if visibility not in VISIBILITY_VALUES:
    raise FormRenderError(f'{MODEL_META_FILE}: galwork.visibility = {visibility!r} - '
                          f'dozwolone: {", ".join(VISIBILITY_VALUES)}')
  if 'dictionary' in galwork:
    _check_register_dictionary(galwork['dictionary'])
  # 2026-11-25: grupy uprawnione do startu obiegu
  start_groups = galwork.get('start_groups')
  if start_groups is not None and not (
      isinstance(start_groups, list) and all(isinstance(g, str) and g.strip() for g in start_groups)):
    raise FormRenderError(f'{MODEL_META_FILE}: galwork.start_groups musi być listą nazw grup')
  return dict(galwork)


_DICT_SLUG_RE = re.compile(r'^[a-z0-9][a-z0-9-]{1,62}$')


def _check_register_dictionary(config: Any) -> None:
  """2026-11-22: `galwork.dictionary` - słownik zasilany z rejestru
  (wf/services/dictionary_service.py, `RegisterDictionary`)."""
  prefix = f'{MODEL_META_FILE}: galwork.dictionary'
  if not isinstance(config, Mapping):
    raise FormRenderError(f'{prefix} musi być obiektem')
  slug = config.get('slug')
  if not isinstance(slug, str) or not _DICT_SLUG_RE.match(slug):
    raise FormRenderError(f'{prefix}.slug = {slug!r} - małe litery, cyfry i "-"')
  from wf.services.dictionary_service import static_dictionary_slugs
  if slug in static_dictionary_slugs():
    raise FormRenderError(f'{prefix}.slug = {slug!r} jest już słownikiem zdefiniowanym w hubie')
  for name in ('title', 'label', 'active_step'):
    if name in config and not (isinstance(config[name], str) and config[name].strip()):
      raise FormRenderError(f'{prefix}.{name} musi być niepustym tekstem')
  detail = config.get('detail', [])
  if not isinstance(detail, list) or not all(isinstance(k, str) and k for k in detail):
    raise FormRenderError(f'{prefix}.detail musi być listą kluczy metadanych')


def build_spec_json(files: Iterable[tuple[str, Any, str]]) -> dict[str, Any]:
  """Indeks formularzy dla `ProcessModelVersion.spec_json`.

  `files` - krotki (file_name, file_type, content). Zwraca:
    * `forms`      {klucz: treść JSON Schema},
    * `uischemas`  {klucz: treść UI Schema},
    * `form_files` {id elementu BPMN: {'schema': nazwa, 'ui': nazwa}},
    * `start_form` {task_id: id pierwszego startEvent},
    * `decisions`  {id zadania: wybór ścieżki gatewaya},
    * `galwork`    blok z process_model.json (np. `visibility`), gdy jest,
    * `metadata_paths` kolumny listy (`metadata_extraction_paths`), gdy są.

  Treść plików zostaje jako surowy tekst, bo schemat może zawierać szablony
  Jinja i nie być poprawnym JSON przed renderowaniem (`render_form_json`).
  """
  forms: dict[str, str] = {}
  uischemas: dict[str, str] = {}
  form_files: dict[str, dict[str, str]] = {}
  decisions: dict[str, dict[str, Any]] = {}
  start_ids: tuple[str, ...] = ()
  galwork: dict[str, Any] = {}
  metadata_paths: list[dict[str, str]] = []

  for file_name, file_type, content in files:
    if file_name == MODEL_META_FILE:
      galwork = read_model_meta(content)
      metadata_paths = read_metadata_paths(content)
    elif file_type == ProcessFileType.JSON_SCHEMA:
      forms[form_key(file_name)] = content
    elif file_type == ProcessFileType.UI_SCHEMA:
      uischemas[form_key(file_name)] = content
    elif file_type == ProcessFileType.BPMN:
      elements, ids = read_form_files(content)
      start_ids = start_ids or ids
      for element_id, ref in elements.items():
        mapping = {kind: value for kind, value in (('schema', ref.schema_file),
                                                   ('ui', ref.ui_schema_file))
                   if value}
        if mapping:
          form_files.setdefault(element_id, {}).update(mapping)
      # 2026-10-17: decyzje gatewayów liczone z BPMN (wf/engine/decisions.py) -
      # jedno miejsce dla wszystkich definicji, także przyszłych.
      for task_id, decision in read_decisions(content).items():
        decisions[task_id] = decision.as_dict()

  spec: dict[str, Any] = {'forms': forms, 'uischemas': uischemas}
  if form_files:
    spec['form_files'] = form_files
  if decisions:
    spec['decisions'] = decisions
  if galwork:
    spec['galwork'] = galwork
  if metadata_paths:
    spec['metadata_paths'] = metadata_paths
  dictionary = galwork.get('dictionary')
  if dictionary:
    # etykieta i szczegóły opcji to kolumny listy - muszą istnieć
    keys = {item['key'] for item in metadata_paths}
    missing = [k for k in [dictionary.get('label'), *dictionary.get('detail', [])] if k and k not in keys]
    if missing:
      raise FormRenderError(f'{MODEL_META_FILE}: galwork.dictionary odwołuje się do kluczy '
                            f'{", ".join(missing)}, których nie ma w metadata_extraction_paths')
  # 2026-11-28: BPMN może wskazać plik formularza, którego nie ma w wersji
  # modelu (np. po zmianie nazwy modelu). Dotąd było to ciche: karta i
  # formularz startowy dostawały pusty schemat („Model … nie ma opublikowanego
  # formularza startowego”). Teraz błąd przy synchronizacji/publikacji pokazuje
  # element i brakujący plik.
  missing = [f'{element_id}: {ref[kind]}'
             for element_id, ref in form_files.items()
             for kind, index in (('schema', forms), ('ui', uischemas))
             if ref.get(kind) and form_key(ref[kind]) not in index]
  if missing:
    raise FormRenderError('BPMN odwołuje się do brakujących plików formularzy: '
                          + ', '.join(missing))
  if start_ids and (form_files or forms or uischemas):
    # Bez plików startowego formularza start_form nie ma sensu - klient i tak
    # dostanie pusty schemat.
    task_id = next((sid for sid in start_ids if sid in form_files), start_ids[0])
    spec['start_form'] = {'task_id': task_id}
  return spec


def bpmn_files(version: ProcessModelVersion) -> dict[str, str]:
  """2026-11-13: {nazwa: treść} plików BPMN wersji modelu."""
  return {file.file_name: file.content for file in version.files
          if file.file_type == ProcessFileType.BPMN}
