# wf/engine/__init__.py
# 2026-11-28: silnik BPMN huba (dawne wf/engine.py i wf/decisions.py):
#   runtime.py    WorkflowEngine na SpiffWorkflow - jedyny moduł z importem Spiffa:
#                 specyfikacja (ProcessSpec), start, wykonanie zadań, serviceTask,
#                 serializacja stanu, walidacja pliku (check_bpmn),
#   bpmn.py       odczyt rozszerzeń z XML (przypisania, formularze, `handler`,
#                 `startProcess`/`quickAction`, procesy wywoływane) - bez Spiffa,
#   decisions.py  wybór ścieżki bramki (`chosen_path`) liczony z BPMN.
# Reszta huba importuje z `wf.engine` (nazwy niżej); decyzje z `wf.engine.decisions`.
from wf.engine.bpmn import (
    BPMN_NS,
    ElementFormFiles,
    ServiceCall,
    SpecError,
    StartLink,
    TaskAssignment,
    UNRESOLVED_PRINCIPAL,
    called_elements,
    defined_processes,
    has_io_specification,
    read_form_files,
    read_service_calls,
    read_start_links,
    start_event_name,
)
from wf.engine.runtime import (
    SERIALIZER_VERSION,
    ProcessSpec,
    WorkflowEngine,
    assignment_for,
    check_bpmn,
)

__all__ = [
    'BPMN_NS', 'SERIALIZER_VERSION', 'UNRESOLVED_PRINCIPAL', 'ElementFormFiles', 'ProcessSpec',
    'ServiceCall', 'SpecError', 'StartLink', 'TaskAssignment', 'WorkflowEngine', 'assignment_for',
    'called_elements', 'check_bpmn', 'defined_processes', 'has_io_specification',
    'read_form_files', 'read_service_calls', 'read_start_links', 'start_event_name',
]
