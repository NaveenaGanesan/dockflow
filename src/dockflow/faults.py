"""Opt-in, tenant-scoped simulator fault plans with transactional consumption."""

from time import sleep
from uuid import uuid4

from fastapi.responses import JSONResponse

from dockflow.cases import WorkflowError
from dockflow.database import connect


class Faults:
    def __init__(self, database_url, clock, enabled=False, delay=3.0):
        if not 0 <= delay <= 10:
            raise ValueError("Fault delay must be between zero and ten seconds")
        self.url, self.clock, self.enabled, self.delay = database_url, clock, enabled, delay

    def configure(self, principal, request):
        if not self.enabled:
            raise WorkflowError("not_found", 404)
        if principal.role != "operator":
            raise WorkflowError("operator_permission_required", 403)
        fault_id = str(uuid4())
        with connect(self.url) as conn:
            if conn.execute("SELECT 1 FROM orders WHERE tenant_id = %s AND id = %s",
                            (principal.tenant_id, request.order_id)).fetchone() is None:
                raise WorkflowError("source_record_not_found", 404)
            conn.execute("""
                INSERT INTO simulator_faults (tenant_id, id, order_id, operation, mode, remaining, created_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
            """, (principal.tenant_id, fault_id, request.order_id, request.operation, request.mode, request.count, self.clock()))
        return {"id": fault_id, **request.model_dump()}

    def consume(self, tenant, order_id, operation):
        if not self.enabled:
            return None
        with connect(self.url) as conn:
            row = conn.execute("""
                SELECT id, mode FROM simulator_faults WHERE tenant_id = %s AND order_id = %s
                    AND operation = %s AND remaining > 0 ORDER BY created_at, id LIMIT 1 FOR UPDATE
            """, (tenant, order_id, operation)).fetchone()
            if row:
                conn.execute("UPDATE simulator_faults SET remaining = remaining - 1 WHERE tenant_id = %s AND id = %s",
                             (tenant, row["id"]))
        return row["mode"] if row else None

    def response(self, mode):
        if mode == "unavailable":
            return JSONResponse(status_code=503, content={"detail": "simulated_source_unavailable"})
        sleep(self.delay)
        return JSONResponse(status_code=504, content={"detail": "simulated_source_timeout"})
