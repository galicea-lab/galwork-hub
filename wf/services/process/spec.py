# wf/services/process/spec.py
# 2026-11-28: wersje modelu i specyfikacja silnika: opublikowana wersja,
# pliki BPMN -> ProcessSpec, procesy wywoływane przez `callActivity`
# z innych modeli (przypinanie wersji przy publikacji).
from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session, object_session

from wf.engine import ProcessSpec, SpecError, called_elements, defined_processes, has_io_specification
from wf.models import HumanTask, ProcessModel, ProcessModelFile, ProcessModelVersion
from wf.schemas.wf_schemas import ProcessFileType, ProcessModelVersionStatus
from wf.services.process.errors import ProcessServiceError
from wf.services.process.model_files import bpmn_files


def as_uuid(value):
  return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))


class SpecMixin:
  """Wersje modelu procesu i specyfikacja Spiffa."""


  # --- specyfikacja -----------------------------------------------------

  def published_version(self, db: Session, process_model_key: str) -> ProcessModelVersion:
    """Najnowsza opublikowana wersja modelu procesu o podanym kluczu."""
    version = db.execute(
      select(ProcessModelVersion)
      .join(ProcessModel)
      .where(ProcessModel.key == process_model_key,
             ProcessModelVersion.status == ProcessModelVersionStatus.PUBLISHED)
      .order_by(ProcessModelVersion.version.desc())
    ).scalars().first()
    if version is None:
      raise ProcessServiceError(f"Brak opublikowanej wersji procesu '{process_model_key}'")
    return version

  def load_spec(self, version: ProcessModelVersion) -> ProcessSpec:
    """Buduje specyfikację Spiffa z plików BPMN wersji modelu.

    2026-11-13: procesy wywoływane przez `callActivity`, których nie ma
    w plikach tej wersji, pochodzą z wersji innych modeli (przypiętych przy
    publikacji - zob. `pin_called_versions`)."""
    files = bpmn_files(version)
    if not files:
      raise SpecError(f"Wersja procesu {version.version} nie zawiera plików BPMN")
    db = object_session(version)
    called = self.called_versions(db, version) if db is not None else {}
    called_files = {str(v.id): bpmn_files(v) for v in called.values()}
    try:
      return self.engine.build_spec(
        files, version.bpmn_process_id, called_files=called_files,
        called_versions={pid: str(v.id) for pid, v in called.items()})
    except SpecError as exc:
      raise ProcessServiceError(str(exc)) from exc

  # BEGIN 2026-11-13: callActivity między modelami
  def called_versions(self, db: Session, version: ProcessModelVersion, *,
                      pinned: bool = True,
                      _visited: frozenset | None = None) -> dict[str, ProcessModelVersion]:
    """{id procesu wywoływanego: wersja modelu} dla `callActivity` wskazujących
    procesy spoza plików `version` - także pośrednio (podproces podprocesu).

    Najpierw wersja przypięta w `spec_json['called_versions']` (`pinned`),
    potem opublikowana wersja modelu, który ten proces definiuje."""
    visited = (_visited or frozenset()) | {version.id}
    files = bpmn_files(version)
    own = set().union(*(defined_processes(c) for c in files.values())) if files else set()
    wanted = set().union(*(called_elements(c) for c in files.values())) - own if files else set()
    pins = ((version.spec_json or {}).get('called_versions') or {}) if pinned else {}
    result: dict[str, ProcessModelVersion] = {}
    for process_id in sorted(wanted):
      target = db.get(ProcessModelVersion, as_uuid(pins[process_id])) if process_id in pins else None
      if target is None:
        target = self._published_defining(db, process_id, exclude_model_id=version.process_model_id)
      result[process_id] = target
      if target.id not in visited:
        result.update({pid: v for pid, v in self.called_versions(
          db, target, pinned=pinned, _visited=visited).items() if pid not in result})
    return result

  def _published_defining(self, db: Session, process_id: str, *,
                          exclude_model_id) -> ProcessModelVersion:
    """Opublikowana wersja innego modelu definiująca proces `process_id`."""
    published = (select(ProcessModelVersion)
                 .where(ProcessModelVersion.status == ProcessModelVersionStatus.PUBLISHED,
                        ProcessModelVersion.process_model_id != exclude_model_id))
    found = db.execute(published.where(ProcessModelVersion.bpmn_process_id == process_id)
                       ).scalars().all()
    if not found:
      candidates = db.execute(
        published.join(ProcessModelFile, ProcessModelFile.version_id == ProcessModelVersion.id)
        .where(ProcessModelFile.file_type == ProcessFileType.BPMN,
               ProcessModelFile.content.contains(f'id="{process_id}"'))
      ).scalars().unique().all()
      found = [v for v in candidates
               if any(process_id in defined_processes(c) for c in bpmn_files(v).values())]
    if not found:
      raise ProcessServiceError(
        f"Proces wywoływany '{process_id}' (callActivity) nie ma opublikowanej wersji "
        f"w żadnym modelu - opublikuj najpierw model, który go definiuje")
    if len(found) > 1:
      keys = ', '.join(sorted(v.process_model.key for v in found))
      raise ProcessServiceError(
        f"Proces wywoływany '{process_id}' jest zdefiniowany w kilku opublikowanych "
        f"modelach ({keys}) - nazwy procesów BPMN muszą być unikalne")
    return found[0]

  def pin_called_versions(self, db: Session, version: ProcessModelVersion) -> list[str]:
    """Przy publikacji: przypina bieżące opublikowane wersje procesów
    wywoływanych (`spec_json['called_versions']`), żeby późniejsza publikacja
    modelu wywoływanego nie zmieniała procesu wywołującego. Zwraca
    ostrzeżenia (proces wywoływany bez `ioSpecification` dostaje WSZYSTKIE
    dane rodzica - istotne dla RODO)."""
    called = self.called_versions(db, version, pinned=False)
    direct = set().union(*(called_elements(c) for c in bpmn_files(version).values()))
    spec_json = {key: value for key, value in (version.spec_json or {}).items()
                 if key != 'called_versions'}
    if called:
      spec_json['called_versions'] = {pid: str(v.id) for pid, v in called.items() if pid in direct}
    version.spec_json = spec_json
    warnings = []
    for pid, target in sorted(called.items()):
      if not any(has_io_specification(c, pid) for c in bpmn_files(target).values()):
        warnings.append(
          f"Proces wywoływany '{pid}' (model {target.process_model.key}) nie deklaruje "
          f"danych wejścia/wyjścia (ioSpecification) - dostanie wszystkie dane procesu wywołującego")
    return warnings

  @staticmethod
  def task_version(human_task: HumanTask) -> ProcessModelVersion:
    """Wersja modelu, z której pochodzi formularz zadania: dla zadania
    podprocesu z innego modelu - jego wersja, inaczej wersja instancji."""
    return human_task.form_version or human_task.process_instance.version
  # -END
