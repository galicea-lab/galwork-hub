# wf/engine/bpmn.py
# 2026-11-28: odczyt rozszerzeń BPMN (wydzielony z wf/engine.py) - samo
# XML (ElementTree), bez SpiffWorkflow: przypisania (assignee/candidate*),
# pliki formularzy, `handler` serviceTask, `startProcess`/`quickAction`,
# procesy zdefiniowane i wywoływane (callActivity).
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping


BPMN_NS = 'http://www.omg.org/spec/BPMN/20100524/MODEL'
FLOWABLE_NS = 'http://flowable.org/bpmn'
CAMUNDA_NS = 'http://camunda.org/schema/1.0/bpmn'
ASSIGNEE_TAGS = (f'{{{FLOWABLE_NS}}}assignee', f'{{{CAMUNDA_NS}}}assignee')
CANDIDATE_USERS_TAGS = (f'{{{FLOWABLE_NS}}}candidateUsers', f'{{{CAMUNDA_NS}}}candidateUsers')
CANDIDATE_GROUPS_TAGS = (f'{{{FLOWABLE_NS}}}candidateGroups', f'{{{CAMUNDA_NS}}}candidateGroups')
FORM_TAGS = (f'{{{FLOWABLE_NS}}}formKey', f'{{{CAMUNDA_NS}}}formKey')

# 2026-11-06: przypisania mogą wskazywać zmienną procesu, np.
# `flowable:assignee="${student_username}"` albo `candidateGroups="${grupy}"`
# (lista). Wartość rozwiązuje ProcessService.sync_tasks z danych instancji i
# zapisuje jako kandydatów zadania (HumanTaskCandidate). Zmienna bez wartości
# NIE oznacza "zadanie dla każdego": dostaje kandydata UNRESOLVED_PRINCIPAL,
# którego nikt nie ma.
# 2026-11-28: albo nazwa pola z formularza w cudzysłowie, z dowolnymi
# znakami: `${'Dane wniosku.Opiniujący'}` (w atrybucie XML wygodniej `'`,
# bo `"` trzeba pisać jako `&quot;`).
_VARIABLE_RE = re.compile(
  r'''^\$\{\s*(?:([A-Za-z_][A-Za-z0-9_.]*)|'([^']+)'|"([^"]+)")\s*\}$''')
UNRESOLVED_PRINCIPAL = '__unresolved__'


def _lookup(data: Mapping[str, Any], path: str) -> Any:
  # 2026-11-28: klucz z kropką wprost ma pierwszeństwo przed ścieżką sekcji
  if path in data:
    return data[path]
  value: Any = data
  for part in path.split('.'):
    if not isinstance(value, Mapping):
      return None
    value = value.get(part)
  return value


def _resolve_values(values: Iterable[str], data: Mapping[str, Any]) -> tuple[str, ...]:
  resolved: list[str] = []
  for raw in values:
    match = _VARIABLE_RE.match(raw)
    if not match:
      resolved.append(raw)
      continue
    value = _lookup(data, next(group for group in match.groups() if group is not None))
    items = value if isinstance(value, (list, tuple, set, frozenset)) else [value]
    resolved.extend(str(item).strip() for item in items
                    if item is not None and str(item).strip())
  return tuple(dict.fromkeys(resolved))


class SpecError(ValueError):
  """Specyfikacja BPMN jest niepoprawna (bledny XML, brak procesu itd.)."""


@dataclass(frozen=True)
class TaskAssignment:
  """Przypisanie zadania odczytane z BPMN (atrybuty rozszerzen)."""
  assignee: str | None = None
  candidate_users: tuple[str, ...] = ()
  candidate_groups: tuple[str, ...] = ()
  form_key: str | None = None

  def allows(self, username: str, groups: Iterable[str], aliases: Iterable[str] = ()) -> bool:
    """Czy uzytkownik moze wykonac zadanie na podstawie przypisania z BPMN.

    2026-11-25: brak przypisania nie oznacza już "dla każdego" - zwraca
    False. O zadaniach bez przypisania decyduje
    wf/services/task_access.py::may_act_on_unassigned (administrator,
    inicjator sprawy, redaktor aktów w repozytorium `dokumenty`).
    """
    # 2026-11-28: `aliases` - inne identyfikatory tej osoby (`user:<id>`
    # z wyboru osoby w formularzu)
    users = {username, *aliases}
    if self.assignee:
      return self.assignee in users
    if self.is_unassigned:
      return False
    return bool(users & set(self.candidate_users)) or bool(set(groups) & set(self.candidate_groups))

  # 2026-11-25: zadanie bez assignee, candidateUsers i candidateGroups
  @property
  def is_unassigned(self) -> bool:
    return not self.assignee and not self.candidate_users and not self.candidate_groups

  @property
  def is_dynamic(self) -> bool:
    """Czy któreś przypisanie wskazuje zmienną procesu (`${...}`)."""
    values = [self.assignee or '', *self.candidate_users, *self.candidate_groups]
    return any(_VARIABLE_RE.match(value) for value in values)

  def resolve(self, data: Mapping[str, Any] | None) -> 'TaskAssignment':
    """Przypisanie z wartościami zmiennych `${...}` wziętymi z `data`."""
    if not self.is_dynamic:
      return self
    data = data or {}
    assignee = _resolve_values([self.assignee], data) if self.assignee else ()
    users = _resolve_values(self.candidate_users, data)
    groups = _resolve_values(self.candidate_groups, data)
    if not (assignee or users or groups):
      groups = (UNRESOLVED_PRINCIPAL,)
    if len(assignee) > 1:
      # kilka wartości w `assignee` (lista) traktujemy jak kandydatów
      users, assignee = tuple(dict.fromkeys((*assignee, *users))), ()
    return TaskAssignment(
      assignee=assignee[0] if assignee else None,
      candidate_users=users,
      candidate_groups=groups,
      form_key=self.form_key,
    )


# BEGIN 2026-11-13: uruchamianie osobnej instancji z procesu
@dataclass(frozen=True)
class StartLink:
  """Deklaracja w BPMN: element uruchamia osobną instancję innego modelu.

  - `sendTask`/`intermediateThrowEvent` z właściwością `startProcess`
    (`automatic=True`) - hub uruchamia instancję, gdy proces przejdzie
    przez element, i nie czeka na nią,
  - `userTask`/`manualTask` z właściwością `quickAction` (`automatic=False`)
    - przycisk w formularzu otwartego zadania.
  `inputs` - jawne mapowanie danych (`startInput`: "a, b->c, Sekcja.pole->d"),
  `title` - szablon Jinja tytułu (`startTitle`)."""
  element_id: str
  name: str
  process_keys: tuple[str, ...]
  automatic: bool
  inputs: tuple[tuple[str, str], ...] = ()
  title: str | None = None
  # 2026-11-17:  `startOnce` - najwyżej jedna (nieanulowana) instancja danego
  # modelu na instancję nadrzędną, np. jedna rejestracja aktu w repozytorium.
  once: bool = False


HANDLER_PROP = 'handler'
START_PROCESS_PROP = 'startProcess'
QUICK_ACTION_PROP = 'quickAction'
START_INPUT_PROP = 'startInput'
START_TITLE_PROP = 'startTitle'
START_ONCE_PROP = 'startOnce'
_AUTO_START_TAGS = (f'{{{BPMN_NS}}}sendTask', f'{{{BPMN_NS}}}intermediateThrowEvent')
_ACTION_TAGS = (f'{{{BPMN_NS}}}userTask', f'{{{BPMN_NS}}}manualTask')


def _parse_inputs(value: str | None) -> tuple[tuple[str, str], ...]:
  pairs = []
  for item in _split_list(value):
    source, _, target = item.partition('->')
    source, target = source.strip(), (target.strip() or source.strip())
    if source:
      pairs.append((source, target))
  return tuple(pairs)


@dataclass(frozen=True)
class ServiceCall:
  """2026-11-13: `serviceTask` wykonywany przez hub - `handler` wskazuje
  obsługę z wf/handlers/; `params` - pozostałe właściwości
  elementu (np. `retryMinutes`)."""
  element_id: str
  name: str
  handler: str
  params: Mapping[str, str] = field(default_factory=dict)


def read_service_calls(xml_text: str) -> dict[str, dict[str, ServiceCall]]:
  """{id procesu: {id elementu: ServiceCall}} dla `serviceTask` w pliku BPMN
  (także bez `handler` - pusty napis, hub zgłosi brak obsługi)."""
  try:
    root = ET.fromstring(xml_text)
  except ET.ParseError as exc:
    raise SpecError(f'Nieprawidlowy XML BPMN: {exc}') from exc
  result: dict[str, dict[str, ServiceCall]] = {}
  for process in root.iter(f'{{{BPMN_NS}}}process'):
    calls = {}
    for element in process.iter(f'{{{BPMN_NS}}}serviceTask'):
      if not element.get('id'):
        continue
      props = _extension_properties(element)
      calls[element.get('id')] = ServiceCall(
        element_id=element.get('id'), name=element.get('name') or element.get('id'),
        handler=props.pop(HANDLER_PROP, ''), params=props)
    if process.get('id') and calls:
      result[process.get('id')] = calls
  return result


def read_start_links(xml_text: str) -> dict[str, dict[str, StartLink]]:
  """{id procesu: {id elementu: StartLink}} z jednego pliku BPMN."""
  try:
    root = ET.fromstring(xml_text)
  except ET.ParseError as exc:
    raise SpecError(f'Nieprawidlowy XML BPMN: {exc}') from exc
  result: dict[str, dict[str, StartLink]] = {}
  for process in root.iter(f'{{{BPMN_NS}}}process'):
    links: dict[str, StartLink] = {}
    for element in process.iter():
      automatic = element.tag in _AUTO_START_TAGS
      if not (automatic or element.tag in _ACTION_TAGS) or not element.get('id'):
        continue
      props = _extension_properties(element)
      keys = _split_list(props.get(START_PROCESS_PROP if automatic else QUICK_ACTION_PROP))
      if keys:
        links[element.get('id')] = StartLink(
          element_id=element.get('id'), name=element.get('name') or element.get('id'),
          process_keys=keys, automatic=automatic,
          inputs=_parse_inputs(props.get(START_INPUT_PROP)),
          title=props.get(START_TITLE_PROP),
          once=(props.get(START_ONCE_PROP) or '').strip().lower() in ('true', '1', 'tak', 'yes'))
    if process.get('id') and links:
      result[process.get('id')] = links
  return result
# -END


def _split_list(value: str | None) -> tuple[str, ...]:
  if not value:
    return ()
  return tuple(item.strip() for item in value.split(',') if item.strip())


# BEGIN 2026-11-13
def read_assignments_by_process(xml_text: str) -> dict[str, dict[str, TaskAssignment]]:
  """Przypisania zadań osobno dla każdego `bpmn:process` w pliku."""
  try:
    root = ET.fromstring(xml_text)
  except ET.ParseError as exc:
    raise SpecError(f'Nieprawidlowy XML BPMN: {exc}') from exc
  result: dict[str, dict[str, TaskAssignment]] = {}
  for process in root.iter(f'{{{BPMN_NS}}}process'):
    pid = process.get('id')
    if pid:
      result[pid] = _assignments_in(process)
  return result


def called_elements(xml_text: str) -> set[str]:
  """`calledElement` wszystkich `callActivity` w pliku BPMN."""
  try:
    root = ET.fromstring(xml_text)
  except ET.ParseError:
    return set()
  return {el.get('calledElement') for el in root.iter(f'{{{BPMN_NS}}}callActivity')
          if el.get('calledElement')}


def defined_processes(xml_text: str) -> set[str]:
  """Id procesów (`bpmn:process`) zdefiniowanych w pliku BPMN."""
  try:
    root = ET.fromstring(xml_text)
  except ET.ParseError:
    return set()
  return {el.get('id') for el in root.iter(f'{{{BPMN_NS}}}process') if el.get('id')}


def start_event_name(xml_texts: Iterable[str], event_id: str | None) -> str | None:
  """2026-11-13: nazwa `startEvent` o danym id (krok formularza startowego)."""
  for xml_text in xml_texts:
    try:
      root = ET.fromstring(xml_text)
    except ET.ParseError:
      continue
    for element in root.iter(f'{{{BPMN_NS}}}startEvent'):
      if element.get('id') == event_id:
        return (element.get('name') or '').strip() or None
  return None


def has_io_specification(xml_text: str, process_id: str) -> bool:
  """Czy proces deklaruje dane wejścia/wyjścia (`ioSpecification`) -
  bez niej SpiffWorkflow kopiuje do podprocesu WSZYSTKIE dane rodzica."""
  try:
    root = ET.fromstring(xml_text)
  except ET.ParseError:
    return False
  for process in root.iter(f'{{{BPMN_NS}}}process'):
    if process.get('id') == process_id:
      return process.find(f'{{{BPMN_NS}}}ioSpecification') is not None
  return False


def _assignments_in(scope: ET.Element) -> dict[str, TaskAssignment]:
  assignments: dict[str, TaskAssignment] = {}
  for element in scope.iter():
    if element.tag not in (f'{{{BPMN_NS}}}userTask', f'{{{BPMN_NS}}}manualTask'):
      continue
    task_id = element.get('id')
    if not task_id:
      continue
    assignments[task_id] = TaskAssignment(
      assignee=_first_attr(element, ASSIGNEE_TAGS),
      candidate_users=_split_list(_first_attr(element, CANDIDATE_USERS_TAGS)),
      candidate_groups=_split_list(_first_attr(element, CANDIDATE_GROUPS_TAGS)),
      form_key=_first_attr(element, FORM_TAGS),
    )
  return assignments
# -END


def read_assignments(xml_text: str) -> dict[str, TaskAssignment]:
  """Odczytuje `assignee`/`candidateUsers`/`candidateGroups` z BPMN.

  Rdzen SpiffWorkflow nie umie przypisan (to rozszerzenie Spiff-Areny), wiec
  autoryzacje robimy sami na podstawie atrybutow rozszerzen flowable/camunda.
  """
  try:
    root = ET.fromstring(xml_text)
  except ET.ParseError as exc:
    raise SpecError(f'Nieprawidlowy XML BPMN: {exc}') from exc

  assignments: dict[str, TaskAssignment] = {}
  for element in root.iter():
    if element.tag not in (f'{{{BPMN_NS}}}userTask', f'{{{BPMN_NS}}}manualTask'):
      continue
    task_id = element.get('id')
    if not task_id:
      continue
    assignments[task_id] = TaskAssignment(
      assignee=_first_attr(element, ASSIGNEE_TAGS),
      candidate_users=_split_list(_first_attr(element, CANDIDATE_USERS_TAGS)),
      candidate_groups=_split_list(_first_attr(element, CANDIDATE_GROUPS_TAGS)),
      form_key=_first_attr(element, FORM_TAGS),
    )
  return assignments


def _first_attr(element: ET.Element, tags: Iterable[str]) -> str | None:
  for tag in tags:
    value = element.get(tag)
    if value:
      return value
  return None


# Spiff-Arena trzyma nazwy plikow formularza w rozszerzeniach
# elementow BPMN (przestrzen nazw spiffworkflow moze sie zmieniac, wiec
# dopasowujemy po localname - tak jak przy czytaniu assignee/candidateGroups).
FORM_SCHEMA_PROP = 'formJsonSchemaFilename'
FORM_UI_SCHEMA_PROP = 'formUiSchemaFilename'
FORM_ELEMENTS = (f'{{{BPMN_NS}}}userTask', f'{{{BPMN_NS}}}manualTask',
                 f'{{{BPMN_NS}}}startEvent')


@dataclass(frozen=True)
class ElementFormFiles:
  """Nazwy plikow formularza wskazane w rozszerzeniu elementu BPMN."""
  schema_file: str | None = None
  ui_schema_file: str | None = None

  @property
  def present(self) -> bool:
    return bool(self.schema_file or self.ui_schema_file)


def read_form_files(xml_text: str) -> tuple[dict[str, ElementFormFiles], tuple[str, ...]]:
  """Odczytuje przypisanie plikow formularzy do elementow BPMN.

  Zapis w pliku BPMN (Spiff-Arena):
      <bpmn:userTask id="task_x">
        <bpmn:extensionElements>
          <spiffworkflow:properties>
            <spiffworkflow:property name="formJsonSchemaFilename" value="x.json"/>
            <spiffworkflow:property name="formUiSchemaFilename" value="x.uischema.json"/>

  Zwraca ({id_elementu: ElementFormFiles}, (id startEventow, ...)) - te same
  pliki moga byc wskazane dla startEvent (formularz startowy procesu).
  """
  try:
    root = ET.fromstring(xml_text)
  except ET.ParseError as exc:
    raise SpecError(f'Nieprawidlowy XML BPMN: {exc}') from exc

  files: dict[str, ElementFormFiles] = {}
  start_ids: list[str] = []
  for element in root.iter():
    element_id = element.get('id')
    if not element_id:
      continue
    if element.tag == f'{{{BPMN_NS}}}startEvent':
      start_ids.append(element_id)
    if element.tag not in FORM_ELEMENTS:
      continue
    properties = _extension_properties(element)
    form = ElementFormFiles(schema_file=properties.get(FORM_SCHEMA_PROP),
                            ui_schema_file=properties.get(FORM_UI_SCHEMA_PROP))
    if form.present:
      files[element_id] = form
  return files, tuple(start_ids)


def _extension_properties(element: ET.Element) -> dict[str, str]:
  """{nazwa: wartosc} z <...:properties><...:property name="..." value="..."/>."""
  found: dict[str, str] = {}
  for child in element.iter():
    if child.tag.rsplit('}', 1)[-1] != 'property':
      continue
    name, value = child.get('name'), child.get('value')
    if name and value:
      found[name] = value
  return found
