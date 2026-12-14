"""Deterministic synthetic source records. Never resets an existing demo seed."""

from datetime import datetime, timedelta

from dockflow.database import connect


def seed_demo(database_url: str, *, anchor: datetime) -> bool:
    if anchor.tzinfo is None or anchor.utcoffset() is None:
        raise ValueError("seed anchor must be timezone-aware")
    with connect(database_url) as conn:
        conn.execute("SELECT pg_advisory_xact_lock(42024002)")
        if conn.execute("SELECT 1 FROM demo_seeds WHERE name = 'initial-demo'").fetchone():
            return False
        for tenant in ("tenant-demo", "tenant-other"):
            conn.execute("INSERT INTO tenants VALUES (%s, %s)", (tenant, f"Synthetic {tenant}"))
            conn.execute("INSERT INTO facilities VALUES (%s, 'denver', 'America/Denver')", (tenant,))
            for case in ("ready", "conflict", "missed", "protected"):
                order_id = f"order-{case}"
                conn.execute("""
                    INSERT INTO orders (tenant_id, id, facility_id, source, status, ship_by, updated_at)
                    VALUES (%s, %s, 'denver', 'oms', 'blocked', %s, %s)
                """, (tenant, order_id, anchor + timedelta(hours=3), anchor))
                conn.execute("INSERT INTO order_items VALUES (%s, %s, 1, 'widget', 4)", (tenant, order_id))
                kind = "quality_control" if case == "protected" else "administrative"
                conn.execute("""
                    INSERT INTO holds (tenant_id, order_id, id, source, kind, active, releasable, updated_at)
                    VALUES (%s, %s, %s, 'wms', %s, true, %s, %s)
                """, (tenant, order_id, f"hold-{case}", kind, case != "protected", anchor))
                for source, amount in (("wms", 4), ("erp", 2 if case == "conflict" else 4)):
                    conn.execute("""
                        INSERT INTO inventory_evidence
                            (tenant_id, order_id, facility_id, id, source, sku, available_to_order, updated_at)
                        VALUES (%s, %s, 'denver', %s, %s, 'widget', %s, %s)
                    """, (tenant, order_id, f"stock-{case}", source, amount, anchor))
                conn.execute("""
                    INSERT INTO warehouse_events
                        (tenant_id, order_id, id, source, event_type, detail, occurred_at, updated_at)
                    VALUES (%s, %s, %s, 'wms', 'hold_applied', %s, %s, %s)
                """, (tenant, order_id, f"event-{case}", f"Synthetic {kind} hold applied", anchor, anchor))
                offset = timedelta(hours=-1 if case == "missed" else 1)
                conn.execute("""
                    INSERT INTO carrier_pickups
                        (tenant_id, order_id, facility_id, id, source, cutoff_at, pickup_at, updated_at)
                    VALUES (%s, %s, 'denver', %s, 'carrier', %s, %s, %s)
                """, (tenant, order_id, f"pickup-{case}", anchor + offset,
                      anchor + offset + timedelta(minutes=30), anchor))
        conn.execute("INSERT INTO demo_seeds VALUES ('initial-demo', %s)", (anchor,))
    return True
