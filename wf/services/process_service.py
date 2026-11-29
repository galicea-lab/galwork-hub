# wf/services/process_service.py - logika aplikacji, bez szczegółów Spiffa
# Odpowiedzialności:
#   * zbudowanie specyfikacji procesu z plików ProcessModelFile (BPMN),
#   * start instancji: Spiff -> ProcessInstance + ProcessInstanceState + HumanTask,
#   * wykonanie zadania: autoryzacja (przypisanie z BPMN), walidacja danych
#     formularza (JSON Schema z ProcessModelVersion.spec_json), zapis stanu,
#     synchronizacja tabeli human_task i dziennika ProcessEvent,
#   * anulowanie/wstrzymanie/wznowienie instancji (blokada optimistic przez
#     `lock_version`, którą pilnuje ProcessInstance.__mapper_args__).
#
# Silnik jest wstrzykiwany, ale domyślnie tworzony jest leniwie i współdzielony
# (`get_service()`), bo SpiffWorkflow nie jest thread-safe per instancja, a
# serializacja rejestru jest kosztowna.
#
# 2026-11-28: kod podzielony na pakiet wf/services/process/ - jeden moduł
# na pojęcie BPMN; ten plik tylko składa klasę i zachowuje dotychczasowe
# importy (`from wf.services.process_service import ...`):
#   model_files.py      pliki wersji -> spec_json (formularze, decyzje, process_model.json)
#   spec.py             wersje modelu, ProcessSpec, callActivity z innych modeli
#   forms.py            formularze userTask/startEvent, x-permissions, chosen_path
#   instances.py        start, stan silnika, status, anulowanie/wstrzymanie/wznowienie
#   user_tasks.py       userTask: human_task, kandydaci, uprawnienia, claim/complete
#   service_tasks.py    serviceTask (wf/handlers), input_request, budzenie
#   child_instances.py  sendTask `startProcess`, quickAction
#   events.py           dziennik ProcessEvent
#   errors.py           wyjątki mapowane na HTTP
from __future__ import annotations

from wf.engine import WorkflowEngine
from wf.services.process.child_instances import ChildInstancesMixin
from wf.services.process.errors import (
    FormRenderError,
    InvalidTaskDataError,
    NotAuthorizedError,
    ProcessServiceError,
)
from wf.services.process.events import EventsMixin
from wf.services.process.forms import (
    FormsMixin,
    form_entry,
    render_form_json,
    try_parse_json,
)
from wf.services.process.instances import InstancesMixin
from wf.services.process.model_files import (
    MODEL_META_FILE,
    VISIBILITY_VALUES,
    bpmn_files,
    build_spec_json,
    form_key,
    read_metadata_paths,
    read_model_meta,
)
from wf.services.process.service_tasks import ServiceTasksMixin
from wf.services.process.spec import SpecMixin, as_uuid
from wf.services.process.user_tasks import UserTasksMixin

__all__ = [
    'MODEL_META_FILE', 'VISIBILITY_VALUES', 'FormRenderError', 'InvalidTaskDataError',
    'NotAuthorizedError', 'ProcessService', 'ProcessServiceError', 'as_uuid', 'bpmn_files',
    'build_spec_json', 'form_entry', 'form_key', 'get_service', 'read_metadata_paths',
    'read_model_meta', 'render_form_json', 'try_parse_json',
]


class ProcessService(SpecMixin, FormsMixin, InstancesMixin, UserTasksMixin,
                     ServiceTasksMixin, ChildInstancesMixin, EventsMixin):
  """Serwis procesów - jedyne miejsce, które spina silnik Spiff i bazę."""

  def __init__(self, engine: WorkflowEngine | None = None):
    self.engine = engine or WorkflowEngine()


_service: ProcessService | None = None


def get_service() -> ProcessService:
  """Współdzielona instancja serwisu (silnik Spiff tworzymy raz)."""
  global _service
  if _service is None:
    _service = ProcessService()
  return _service
