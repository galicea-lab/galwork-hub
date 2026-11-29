# wf/engine/runtime.py - jedyne miejsce w hubie, ktore importuje SpiffWorkflow
# 2026-11-28: przeniesione z wf/engine.py; odczyt XML BPMN jest w
# wf/engine/bpmn.py, decyzje bramek w wf/engine/decisions.py.
#
#
# Co zmieniono w stosunku do wersji z 2026-10-04 (szkieletu):
#   * `BpmnWorkflowSerializer.configure(SPIFF_CONFIG)` byl bledny - SPIFF_CONFIG
#     jest slownikiem konwerterow dla specyfikacji SPIFF, a nie rejestrem BPMN.
#     Efekt: `serialize_json` rzucalo "Object of type UserTask is not JSON
#     serializable" (potwierdzone testem na SpiffWorkflow 3.2.0). Teraz
#     uzywamy domyslnego rejestru BPMN.
#   * dodany rejestr specyfikacji budowany z plikow ProcessModelFile
#     (`ProcessSpec`) - parser, proces glowny, procesy pomocnicze oraz
#     odczytane z BPMN przypisania (assignee/candidateGroups).
#   * stan instancji zapisywany jest jako JSON (kolumna
#     ProcessInstanceState.state), a `serializer_version` opisuje format.
#
# Skrypty BPMN (scriptTask) nie sa obslugiwane: SpiffWorkflow 3.x z rdzenia nie
# dostarcza silnika skryptow (brak modulu SpiffWorkflow.spiff.script), wiec
# `script_engine` pozostaje wylaczony. Zadania `userTask`/`manualTask` dzialaja.
#
# 2026-11-13: `serviceTask` z wlasciwoscia `handler` to krok systemowy -
# Spiff zatrzymuje na nim proces (stan STARTED), a hub wykonuje obsluge
# z wf/handlers/ (ProcessService.advance_system). `sendTask`
# z `startProcess` uruchamia osobna instancje innego modelu (StartLink),
# a `callActivity` moze wywolac proces z innego modelu (ProcessSpec.called_versions).
from __future__ import annotations

import json
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Any, Mapping

from SpiffWorkflow.bpmn.parser.BpmnParser import BpmnParser
from SpiffWorkflow.bpmn.exceptions import WorkflowDataException
from SpiffWorkflow.bpmn.parser.ValidationException import ValidationException
from SpiffWorkflow.bpmn.serializer import BpmnWorkflowSerializer
from SpiffWorkflow.bpmn.serializer.config import DEFAULT_CONFIG
from SpiffWorkflow.bpmn.serializer.default.task_spec import BpmnTaskSpecConverter
from SpiffWorkflow.bpmn.specs.defaults import ServiceTask
from SpiffWorkflow.bpmn.workflow import BpmnWorkflow
from SpiffWorkflow.util.task import TaskState
from lxml.etree import XMLSyntaxError

from wf.engine.bpmn import (
    ServiceCall,
    SpecError,
    StartLink,
    TaskAssignment,
    defined_processes,
    read_assignments,
    read_assignments_by_process,
    read_service_calls,
    read_start_links,
)
from wf.engine.decisions import normalize_choice

# wersja formatu zapisywanego w ProcessInstanceState
# .serializer_version - przy zmianie rejestru serializera stan zapisany
# poprzednio trzeba przeliczyć (albo wygenerowac od nowa).
SERIALIZER_VERSION = 'spiff-bpmn-3.2-default-registry'


# 2026-11-15: walidacja pliku .bpmn przy zapisie przez API plików obiegów
# (wf/services/process_files.py). Błąd XML lub brak procesu blokuje zapis;
# zastrzeżenia parsera SpiffWorkflow wracają jako ostrzeżenia, bo projektant
# zapisuje też modele w trakcie pracy.
def check_bpmn(content: str) -> list[str]:
  """Zwraca ostrzeżenia parsera; rzuca SpecError, gdy pliku nie da się użyć."""
  process_ids = sorted(defined_processes(content))
  if not process_ids:
    raise SpecError('W pliku nie ma elementu <bpmn:process id="...">')
  parser = BpmnParser()
  try:
    parser.add_bpmn_str(content.encode('utf-8'))
  except (ValueError, ET.ParseError, XMLSyntaxError) as exc:
    raise SpecError(f'Nieprawidłowy XML BPMN: {exc}') from exc
  warnings = []
  for process_id in process_ids:
    try:
      parser.get_spec(process_id)
    except (KeyError, ValueError, ValidationException) as exc:
      warnings.append(f'Proces {process_id}: {exc}')
  return warnings


@dataclass(frozen=True)
class ProcessSpec:
  """Specyfikacja procesu gotowa do uruchomienia."""
  process_id: str
  spec: Any
  subprocess_specs: dict[str, Any]
  assignments: Mapping[str, TaskAssignment] = field(default_factory=dict)
  # BEGIN 2026-11-13: callActivity między modelami
  # {id procesu: {id zadania: przypisanie}} - id zadań powtarzają się między
  # procesami (np. Task_01 w rodzicu i w podprocesie).
  process_assignments: Mapping[str, Mapping[str, TaskAssignment]] = field(default_factory=dict)
  # {id procesu wywoływanego: id wersji modelu, z której pochodzi}
  called_versions: Mapping[str, str] = field(default_factory=dict)
  # {id procesu: {id elementu: StartLink}} - zob. read_start_links
  start_links: Mapping[str, Mapping[str, StartLink]] = field(default_factory=dict)
  # {id procesu: {id elementu: ServiceCall}} - zob. read_service_calls
  service_calls: Mapping[str, Mapping[str, ServiceCall]] = field(default_factory=dict)
  # -END


class WorkflowEngine:
  """Uruchamia i wznawia instancje procesow na SpiffWorkflow.

  Stan silnika jest zapisywany w ProcessInstanceState.state (JSON) - ten
  modul go serializuje/deserializuje; reszta logiki (uprawnienia, walidacja
  formularza, spójność z tabelami human_task) jest w
  wf/services/process_service.py.
  """

  def __init__(self, script_engine: Any | None = None, serializer_version: str = SERIALIZER_VERSION):
    self.script_engine = script_engine
    self.serializer_version = serializer_version
    # domyslny rejestr BPMN (nie SPIFF_CONFIG).
    # 2026-11-13: + ServiceTask (kroki systemowe wykonywane przez hub) -
    # domyślna konfiguracja nie umie go zserializować.
    config = dict(DEFAULT_CONFIG)
    config[ServiceTask] = BpmnTaskSpecConverter
    self.serializer = BpmnWorkflowSerializer(BpmnWorkflowSerializer.configure(config))

  # --- rejestr specyfikacji -------------------------------------------

  def build_spec(self, bpmn_files: Mapping[str, str], process_id: str,
                 called_files: Mapping[str, Mapping[str, str]] | None = None,
                 called_versions: Mapping[str, str] | None = None) -> ProcessSpec:
    """Buduje specyfikacje procesu z plikow BPMN wersji modelu.

    `bpmn_files` - mapa {nazwa_pliku: tresc}. Plik glowny musi zawierac proces
    o id `process_id` (ProcessModelVersion.bpmn_process_id); pozostale pliki
    moga zawierac procesy pomocnicze (call activity).

    2026-11-13: `called_files` - pliki BPMN wersji innych modeli
    {id wersji: {nazwa: treść}} dla `callActivity` wskazujących procesy
    spoza tej wersji; `called_versions` - {id procesu: id wersji}.
    """
    parser = BpmnParser()
    assignments: dict[str, TaskAssignment] = {}
    process_assignments: dict[str, dict[str, TaskAssignment]] = {}
    start_links: dict[str, dict[str, StartLink]] = {}
    service_calls: dict[str, dict[str, ServiceCall]] = {}
    all_files = [(name, bpmn_files[name], True) for name in sorted(bpmn_files)]
    for version_id in sorted(called_files or {}):
      files = called_files[version_id]
      all_files += [(f'{version_id}/{name}', files[name], False) for name in sorted(files)]
    for name, content, own in all_files:
      # `add_bpmn_str` przyjmuje `str` tylko bez deklaracji
      # XML - z deklaracja `encoding=...` lxml rzuca ValueError. Dlatego
      # wysyłamy bajty UTF-8 (test: SpiffWorkflow 3.2.0).
      try:
        parser.add_bpmn_str(content.encode('utf-8'))
      except (ValueError, ET.ParseError, XMLSyntaxError) as exc:
        # SpiffWorkflow parsuje lxml, a nie ElementTree,
        # więc błędny XML przychodzi jako lxml.etree.XMLSyntaxError.
        raise SpecError(f'Nie udalo sie sparsowac pliku {name}: {exc}') from exc
      if own:
        assignments.update(read_assignments(content))
      process_assignments.update(read_assignments_by_process(content))
      start_links.update(read_start_links(content))
      service_calls.update(read_service_calls(content))

    try:
      spec = parser.get_spec(process_id)
    except (KeyError, ValueError, ValidationException) as exc:
      # SpiffWorkflow rzuca własne ValidationException
      # ("The process 'x' was not found..."), a nie KeyError - bez tego
      # wyjątek uciekłby do klienta jako 500 zamiast 409 przy starcie procesu.
      raise SpecError(
        f'Proces {process_id} nie znaleziono w plikach BPMN wersji modelu') from exc
    try:
      subprocess_specs = parser.get_subprocess_specs(process_id)
    except (KeyError, ValueError, ValidationException) as exc:
      # 2026-11-13: brak procesu wywoływanego przez callActivity - był
      # poza `try`, więc kończył się błędem 500 przy każdej operacji.
      raise SpecError(f'Proces {process_id}: nie znaleziono procesu wywoływanego '
                      f'(callActivity): {exc}') from exc
    return ProcessSpec(process_id=process_id, spec=spec,
                       subprocess_specs=subprocess_specs, assignments=assignments,
                       process_assignments=process_assignments,
                       called_versions=dict(called_versions or {}),
                       start_links=start_links, service_calls=service_calls)

  # --- cykl zycia instancji -------------------------------------------

  def start(self, process_spec: ProcessSpec, data: Mapping[str, Any] | None = None) -> BpmnWorkflow:
    """Tworzy instancje i wykonuje kroki bez zadan uzytkownika."""
    workflow = BpmnWorkflow(process_spec.spec, process_spec.subprocess_specs,
                            script_engine=self.script_engine)
    if data:
      workflow.data.update(data)
      # 2026-11-13: dane startowe (formularz na startEvent) także w danych
      # zadań - jak dane dawnego kroku "Start"; warunki bramek czytają
      # dane zadania, nie `workflow.data`.
      for task in workflow.get_tasks(state=TaskState.READY):
        task.data.update(data)
    self._engine_steps(workflow)
    return workflow

  # BEGIN 2026-11-13
  def _engine_steps(self, workflow: BpmnWorkflow, first=None) -> None:
    """`do_engine_steps` z uzupełnianiem brakujących wejść podprocesu.

    Proces wywoływany deklaruje wejścia w `ioSpecification`; gdy proces
    wywołujący ich nie ma, Spiff rzuca WorkflowDataException. Zamiast
    wymagać ich w każdym modelu wywołującym, brakujące wejście dostaje
    `None` - podproces nadal nie widzi pozostałych danych rodzica i sam
    uzupełnia brak (np. podpis bierze główny dokument instancji)."""
    for _attempt in range(20):
      try:
        if first is not None:
          step, first = first, None
          step()
        workflow.do_engine_steps()
        return
      except WorkflowDataException as exc:
        if not self._fill_missing_inputs(workflow, exc):
          raise
    raise SpecError('Nie udało się uzupełnić danych wejścia podprocesu')

  @staticmethod
  def _fill_missing_inputs(workflow: BpmnWorkflow, exc: WorkflowDataException) -> bool:
    task = getattr(exc, 'task', None)
    called = getattr(getattr(task, 'task_spec', None), 'spec', None)
    sub_spec = (workflow.subprocess_specs or {}).get(called) if called else None
    io_spec = getattr(sub_spec, 'io_specification', None)
    if task is None or io_spec is None:
      return False
    missing = [item.bpmn_id for item in io_spec.data_inputs if item.bpmn_id not in task.data]
    for name in missing:
      task.data[name] = None
    return bool(missing)
  # -END

  def ready_user_tasks(self, workflow: BpmnWorkflow) -> list[Any]:
    """Zadania gotowe do wykonania przez czlowieka (Spiff: manual=True)."""
    return workflow.get_tasks(state=TaskState.READY, manual=True)

  def get_task(self, workflow: BpmnWorkflow, task: uuid.UUID | str):
    """Zadanie po jego UUID (HumanTask.id = TaskInstance.id w Spiffie).

    2026-10-05: SpiffWorkflow.get_task_from_id() przyjmuje UUID zadania,
    a nie id definicji BPMN - stąd jawne rzutowanie na UUID i obsługa
    braku zadania (TaskNotFoundException -> KeyError dla warstwy HTTP).
    """
    try:
      task_id = task if isinstance(task, uuid.UUID) else uuid.UUID(str(task))
    except ValueError as exc:
      raise KeyError(f'Nieprawidlowy identyfikator zadania: {task}') from exc
    # 2026-11-13: zadania podprocesów (callActivity) są w osobnych
    # pod-workflow, nie w `workflow.tasks`.
    for scope in (workflow, *workflow.subprocesses.values()):
      if task_id in scope.tasks:
        return scope.get_task_from_id(task_id)
    raise KeyError(f'Zadanie {task_id} nie nalezy do tej instancji procesu')

  def find_ready_task_by_spec_id(self, workflow: BpmnWorkflow, bpmn_task_id: str):
    """Znajduje gotowe zadanie po `task_spec.bpmn_id` (HumanTask.bpmn_task_id).

    2026-10-05: w SpiffWorkflow 3.x identyfikator definicji zadania to
    `task_spec.bpmn_id` (nie `id`) - nazwa zadania to `task_spec.bpmn_name`.
    """
    for task in self.ready_user_tasks(workflow):
      if task.task_spec.bpmn_id == bpmn_task_id:
        return task
    raise KeyError(f'Zadanie {bpmn_task_id} nie jest gotowe do wykonania')

  def complete(self, workflow: BpmnWorkflow, task: uuid.UUID | str,
               form_data: Mapping[str, Any] | None = None):
    """Wykonuje zadanie i przechodzi do kolejnych automatycznych krokow."""
    spiff_task = self.get_task(workflow, task)
    if form_data:
      spiff_task.data.update(form_data)
    # warunki gatewayów używają `chosen_path == 'Flow_*'`
    # (po normalizacji definicji), ale utrzymujemy zgodność ze starymi
    # wartościami liczbowymi i sentinelem `__default__` z formularza.
    # `normalize_choice` zamienia wartość na typ oczekiwany przez warunek
    # (int albo str), a `__default__` na None - wtedy gateway wybiera gałąź
    # `default=`. Gdy formularz nie niesie wyboru (np. zadanie bez decyzji),
    # zostaje dotychczasowe `None`, więc warunki `chosen_path == ...` nie
    # pasują i gateway bezpiecznie spada na `default=`.
    if form_data and 'chosen_path' in form_data:
      spiff_task.data['chosen_path'] = normalize_choice(spiff_task.data.get('chosen_path'))
    else:
      spiff_task.data.setdefault('chosen_path', None)
    self._engine_steps(workflow, first=spiff_task.run)
    return workflow

  def waiting_service_tasks(self, workflow: BpmnWorkflow) -> list[Any]:
    """2026-11-13: `serviceTask` czekające na wynik (stan STARTED) -
    proces stoi, dopóki hub ich nie zakończy (`complete_service_task`)."""
    tasks = {task.id: task for scope in (workflow, *workflow.subprocesses.values())
             for task in scope.get_tasks(state=TaskState.STARTED)
             if isinstance(task.task_spec, ServiceTask)}
    return list(tasks.values())

  def complete_service_task(self, workflow: BpmnWorkflow, task, data: Mapping[str, Any]) -> None:
    """2026-11-13: kończy krok systemowy z danymi wynikowymi."""
    task.data.update(dict(data or {}))
    self._engine_steps(workflow, first=task.complete)

  def completed_tasks(self, workflow: BpmnWorkflow) -> list[Any]:
    """2026-11-13: wykonane zadania procesu i jego podprocesów."""
    tasks = {task.id: task for scope in (workflow, *workflow.subprocesses.values())
             for task in scope.get_tasks(state=TaskState.COMPLETED)}
    return list(tasks.values())

  def is_completed(self, workflow: BpmnWorkflow) -> bool:
    return workflow.is_completed()

  @staticmethod
  def bpmn_task_id(task) -> str:
    """`HumanTask.bpmn_task_id` dla zadania Spiffa."""
    return str(task.task_spec.bpmn_id)

  @staticmethod
  def task_name(task) -> str:
    """Nazwa zadania z BPMN; gdy brak `name`, używamy id definicji."""
    return str(task.task_spec.bpmn_name or task.task_spec.bpmn_id)

  @staticmethod
  def task_process_id(task) -> str:
    """2026-11-13: id procesu BPMN, w którym leży zadanie (rodzic albo
    proces wywołany przez callActivity)."""
    return str(task.workflow.spec.name)

  @staticmethod
  def task_lane(task) -> str | None:
    """`bpmn:lane` zadania (kolumna HumanTask.lane) albo None."""
    lane = getattr(task.task_spec, 'lane', None)
    # 2026-11-12: SpiffWorkflow 3.x podaje nazwę toru jako str (bez `.name`) -
    # dawny `lane.name` kończył się AttributeError na każdym zadaniu z toru.
    return str(getattr(lane, 'name', lane)) if lane is not None else None

  # --- serializacja stanu ----------------------------------------------

  def dump(self, workflow: BpmnWorkflow) -> str:
    return self.serializer.serialize_json(workflow)

  def load(self, raw: str | Mapping[str, Any]) -> BpmnWorkflow:
    if isinstance(raw, Mapping):
      raw = json.dumps(raw)
    return self.serializer.deserialize_json(raw)

  def dump_state(self, workflow: BpmnWorkflow) -> dict[str, Any]:
    """Stan gotowy do kolumny JSON ProcessInstanceState.state."""
    return json.loads(self.dump(workflow))

  def load_state(self, state: Mapping[str, Any]) -> BpmnWorkflow:
    # 2026-11-28: PostgreSQL JSONB nie zachowuje kolejności kluczy, a Spiff 3.2
    # odtwarza dane zadania z `delta` względem rodzica, więc rodzic musi być
    # w `tasks` przed dzieckiem - inaczej dane zadań (np. dane startu) znikają.
    return self.load(_tasks_parent_first(state))


def _tasks_parent_first(state: Mapping[str, Any]) -> dict[str, Any]:
  """2026-11-28: kopia stanu z `tasks` (także podprocesów) od korzenia w głąb."""
  def ordered(scope: Mapping[str, Any]) -> dict[str, Any]:
    scope = dict(scope)
    tasks = scope.get('tasks')
    if isinstance(tasks, Mapping) and scope.get('root') in tasks:
      result: dict[str, Any] = {}
      stack = [scope['root']]
      while stack:
        task_id = stack.pop()
        if task_id in result or task_id not in tasks:
          continue
        result[task_id] = tasks[task_id]
        stack.extend(reversed(tasks[task_id].get('children') or []))
      # zadania spoza drzewa (nie powinno ich być) - na końcu, bez utraty
      result.update({k: v for k, v in tasks.items() if k not in result})
      scope['tasks'] = result
    return scope

  result = ordered(state)
  subprocesses = result.get('subprocesses')
  if isinstance(subprocesses, Mapping):
    result['subprocesses'] = {k: ordered(v) for k, v in subprocesses.items()}
  return result


def assignment_for(process_spec: ProcessSpec, bpmn_task_id: str,
                   bpmn_process_id: str | None = None) -> TaskAssignment:
  """Przypisanie zadania (brak -> TaskAssignment(), czyli brak ograniczen).

  2026-11-13: `bpmn_process_id` - zadanie podprocesu (callActivity)
  bierze przypisanie ze swojego procesu, nie z rodzica o tym samym id zadania."""
  if bpmn_process_id and bpmn_process_id in process_spec.process_assignments:
    return process_spec.process_assignments[bpmn_process_id].get(bpmn_task_id, TaskAssignment())
  return process_spec.assignments.get(bpmn_task_id, TaskAssignment())
