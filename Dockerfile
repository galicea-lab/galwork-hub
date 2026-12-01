# syntax=docker/dockerfile:1
# Produkcyjny obraz galwork-hub (FastAPI + SpiffWorkflow).
# Baza danych NIE jest częścią tego obrazu - łączymy się do istniejącego
# PostgreSQL (zob. DATABASE_URL w .env / docker-compose.yml).

FROM python:3.14-slim AS builder

# 2026-11-30: etap builder nie trafia do obrazu - aktualizacja apt jest tu zbędna.
RUN pip install --no-cache-dir --upgrade pip


WORKDIR /app

# Zależności kompilacyjne tylko na czas `pip install` - część pakietów
# (lxml, cryptography) może wymagać ich przy braku gotowego wheela dla
# docelowej architektury. Finalny obraz ich nie zawiera (etap `runtime`).
RUN apt-get update && apt-get install -y --no-install-recommends \
      gcc libpq-dev libxml2-dev libxslt1-dev \
    && rm -rf /var/lib/apt/lists/*

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt


FROM python:3.14-slim AS runtime

# 2026-11-30: minimalny zestaw pakietów systemowych (mniej podatności w trivy):
# - lxml, xmlsec i psycopg[binary] mają własne biblioteki w kołach (wheel),
#   więc libxml2/libxslt1.1/libpq5 z Debiana są zbędne,
# - curl usunięty - HEALTHCHECK używa Pythona,
# - apt-get upgrade zostaje: wciąga poprawki Debiana, gdy się pojawią.
# 2026-11-15: git - commit zmian plików obiegów zapisanych z areny
# (wf/services/process_files.py), gdy katalog obiegów jest repozytorium.
# 2026-11-16: libpango/libharfbuzz - WeasyPrint (wydruki PDF), fonty z polskimi
# znakami dla szablonów druków (Liberation Serif zamiast Times New Roman, DejaVu).
RUN apt-get update && apt-get upgrade -y \
    && apt-get install -y --no-install-recommends \
      git \
      libpango-1.0-0 libpangoft2-1.0-0 libharfbuzz0b libharfbuzz-subset0 \
      fonts-dejavu-core fonts-liberation2 \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 1000 galwork \
    # 2026-11-30: pip nie jest potrzebny w działającym obrazie, a ma w sobie
    # (pip/_vendor) stare urllib3/msgpack zgłaszane przez trivy.
    && python -m pip uninstall -y pip \
    && rm -rf /root/.cache

COPY --from=builder /opt/venv /opt/venv
# 2026-11-30: pip z venv - j.w.
RUN rm -rf /opt/venv/lib/python3.14/site-packages/pip /opt/venv/lib/python3.14/site-packages/pip-*.dist-info /opt/venv/bin/pip*
ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app
COPY --chown=galwork:galwork . .

# config/config.ini jest w .dockerignore (ten na dysku ma sekrety). Obraz
# dostaje bezpieczny szablon - configparser wymaga, żeby plik i klucze
# istniały, żeby `_section_values()` (config/config.py) mogło je nadpisać
# zmiennymi środowiskowymi <SEKCJA>_<KLUCZ> albo DATABASE_URL (patrz .env).
RUN cp config/config.ini.example config/config.ini

COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh
#RUN chmod 777 /app
# 2026-11-26: punkt montowania katalogu obiegów (spiffworkflow jest w .dockerignore -
# lokalnie to dowiązanie do galwork-models, w obrazie dawało ścieżkę dewelopera).
RUN mkdir -p /app/spiffworkflow && chown -R galwork:galwork /app

USER galwork


EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4).status == 200 else 1)"]

ENTRYPOINT ["docker-entrypoint.sh"]

# liczba workerów do doboru wg CPU hosta - nadpisywalne przez
# `command:` w docker-compose.yml (patrz UVICORN_WORKERS w .env).
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "2"]
