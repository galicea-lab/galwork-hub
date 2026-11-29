# wf/handlers/erpnext.py
# 2026-11-28: kroki systemowe zapisujące w ERPNext (wydzielone
# z wf/services/purchase_invoice_flow.py i pm/integrations/taiga/process_tasks.py).
"""
  * `erpnext.faktura_akceptacja` - zapis pól `[erpnext] invoice_write_fields`
    i akcja `[erpnext] invoice_accept` na fakturze zakupu (`faktura_erp`),
  * `erpnext.faktura_odrzucenie` - akcja workflow `invoice_reject_action`,
  * `erpnext.timesheet_submit` - wysyłka Timesheetów projektu za zatwierdzone
    tygodnie (przegląd tygodnia PM, zob. wf/handlers/pm.py).
Błąd techniczny ERPNext -> `ServiceTaskError`, krok jest ponawiany
(`retryMinutes` w BPMN).
"""
from __future__ import annotations

from connector.base import ConnectorError
from wf import handlers
from wf.handlers import pm
from wf.handlers._common import get_path
from wf.services import purchase_invoice_flow as flow


@handlers.handler('erpnext.faktura_akceptacja')
def faktura_akceptacja(ctx: handlers.ServiceContext) -> handlers.ServiceResult:
    name = ctx.data.get('faktura_erp')
    if not name:
        raise handlers.ServiceTaskError('brak faktura_erp w danych sprawy')
    connector = flow._erp()
    cfg = flow.config(connector)
    try:
        doc = connector.get_doc(cfg.doctype, name)
        if int(doc.get('docstatus') or 0) == 0:
            values = {field: get_path(ctx.data, path) for field, path in cfg.write_fields}
            values = {field: value for field, value in values.items() if value not in (None, '')}
            if values:
                connector.update_doc(cfg.doctype, name, values)
            if cfg.accept == 'workflow' and cfg.approve_action:
                connector.apply_workflow_action(cfg.doctype, name, cfg.approve_action)
            elif cfg.accept == 'submit':
                connector.submit_doc(cfg.doctype, name)
    except ConnectorError as exc:
        raise handlers.ServiceTaskError(f'ERPNext ({name}): {exc}') from exc
    return handlers.done({'status_erp': 'zaakceptowana'})


@handlers.handler('erpnext.faktura_odrzucenie')
def faktura_odrzucenie(ctx: handlers.ServiceContext) -> handlers.ServiceResult:
    name = ctx.data.get('faktura_erp')
    connector = flow._erp()
    cfg = flow.config(connector)
    if name and cfg.reject_action:
        try:
            if int(connector.get_doc(cfg.doctype, name).get('docstatus') or 0) == 0:
                connector.apply_workflow_action(cfg.doctype, name, cfg.reject_action)
        except ConnectorError as exc:
            raise handlers.ServiceTaskError(f'ERPNext ({name}): {exc}') from exc
    return handlers.done({'status_erp': 'odrzucona'})


@handlers.handler("erpnext.timesheet_submit")
def timesheet_submit(ctx: handlers.ServiceContext) -> handlers.ServiceResult:
    weeks = list(ctx.data.get("zatwierdzone_tygodnie") or ctx.data.get("tygodnie_do_zatwierdzenia") or [])
    return handlers.done(pm.review.submit_timesheets(ctx.db, pm._erp(), pm._taiga(), pm._pid(ctx), weeks))
