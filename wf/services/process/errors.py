# wf/services/process/errors.py

# wyjątki serwisu procesów (wydzielone z wf/services/process_service.py);
# routery mapują je na kody HTTP.

from __future__ import annotations


class ProcessServiceError(RuntimeError):
  """Błąd logiki procesu mapowany przez routery na HTTP 409."""


class NotAuthorizedError(PermissionError):
  """Użytkownik nie może wykonać zadania - router mapuje na HTTP 403."""


class InvalidTaskDataError(ValueError):
  """Dane formularza nie przechodzą walidacji JSON Schema - HTTP 422."""


class FormRenderError(ValueError):
  """Szablon Jinja w formularzu nie daje się wyrenderować - HTTP 422."""
