CREATE TABLE cases (
    tenant_id text NOT NULL,
    id text NOT NULL,
    order_id text NOT NULL,
    status text NOT NULL CHECK (status IN ('awaiting_approval', 'verifying', 'resolved', 'escalated', 'rejected')),
    snapshot jsonb NOT NULL,
    proposal jsonb,
    reasons jsonb NOT NULL DEFAULT '[]',
    failure text,
    verification jsonb,
    verified_by text,
    verified_at timestamptz,
    created_by text NOT NULL,
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL,
    PRIMARY KEY (tenant_id, id),
    UNIQUE (tenant_id, id, order_id),
    FOREIGN KEY (tenant_id, order_id) REFERENCES orders(tenant_id, id),
    CHECK ((status = 'resolved') = (verified_at IS NOT NULL))
);

CREATE TABLE approvals (
    tenant_id text NOT NULL,
    id text NOT NULL,
    case_id text NOT NULL,
    proposal_hash text NOT NULL,
    status text NOT NULL CHECK (status IN ('pending', 'approved', 'rejected', 'expired', 'invalidated', 'consumed')),
    expires_at timestamptz NOT NULL,
    decided_by text,
    decided_at timestamptz,
    PRIMARY KEY (tenant_id, id),
    UNIQUE (tenant_id, case_id),
    UNIQUE (tenant_id, id, case_id),
    FOREIGN KEY (tenant_id, case_id) REFERENCES cases(tenant_id, id)
);

CREATE TABLE action_logs (
    tenant_id text NOT NULL,
    id text NOT NULL,
    case_id text NOT NULL,
    order_id text NOT NULL,
    approval_id text NOT NULL,
    idempotency_key text NOT NULL,
    receipt jsonb NOT NULL,
    PRIMARY KEY (tenant_id, id),
    UNIQUE (tenant_id, idempotency_key),
    UNIQUE (tenant_id, approval_id),
    UNIQUE (tenant_id, case_id),
    FOREIGN KEY (tenant_id, case_id, order_id) REFERENCES cases(tenant_id, id, order_id),
    FOREIGN KEY (tenant_id, approval_id, case_id) REFERENCES approvals(tenant_id, id, case_id)
);

CREATE TABLE case_events (
    sequence bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id text NOT NULL,
    case_id text NOT NULL,
    actor_id text NOT NULL,
    kind text NOT NULL,
    occurred_at timestamptz NOT NULL,
    detail jsonb NOT NULL DEFAULT '{}',
    FOREIGN KEY (tenant_id, case_id) REFERENCES cases(tenant_id, id)
);
CREATE INDEX case_events_by_case ON case_events(tenant_id, case_id, sequence);

-- Source versions cannot depend on callers remembering to increment them.
CREATE FUNCTION increment_record_version() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    NEW.version := OLD.version + 1;
    NEW.updated_at := statement_timestamp();
    RETURN NEW;
END;
$$;

CREATE TRIGGER a_version BEFORE UPDATE ON orders
    FOR EACH ROW EXECUTE FUNCTION increment_record_version();
CREATE TRIGGER a_version BEFORE UPDATE ON holds
    FOR EACH ROW EXECUTE FUNCTION increment_record_version();
CREATE TRIGGER a_version BEFORE UPDATE ON inventory_evidence
    FOR EACH ROW EXECUTE FUNCTION increment_record_version();
CREATE TRIGGER a_version BEFORE UPDATE ON carrier_pickups
    FOR EACH ROW EXECUTE FUNCTION increment_record_version();
CREATE TRIGGER a_version BEFORE UPDATE ON warehouse_events
    FOR EACH ROW EXECUTE FUNCTION increment_record_version();

-- Lock/bump the parent before child state changes, including inserts/deletes.
-- This protects whole collections, including newly added holds (phantoms).
CREATE FUNCTION touch_parent_order() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP <> 'INSERT' THEN
        UPDATE orders SET version = version + 1
        WHERE tenant_id = OLD.tenant_id AND id = OLD.order_id;
    END IF;
    IF TG_OP = 'INSERT' THEN
        UPDATE orders SET version = version + 1
        WHERE tenant_id = NEW.tenant_id AND id = NEW.order_id;
    ELSIF TG_OP = 'UPDATE' THEN
        IF (NEW.tenant_id, NEW.order_id) IS DISTINCT FROM (OLD.tenant_id, OLD.order_id) THEN
            UPDATE orders SET version = version + 1
            WHERE tenant_id = NEW.tenant_id AND id = NEW.order_id;
        END IF;
    END IF;
    IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER b_parent BEFORE INSERT OR UPDATE OR DELETE ON order_items
    FOR EACH ROW EXECUTE FUNCTION touch_parent_order();
CREATE TRIGGER b_parent BEFORE INSERT OR UPDATE OR DELETE ON holds
    FOR EACH ROW EXECUTE FUNCTION touch_parent_order();
CREATE TRIGGER b_parent BEFORE INSERT OR UPDATE OR DELETE ON inventory_evidence
    FOR EACH ROW EXECUTE FUNCTION touch_parent_order();
CREATE TRIGGER b_parent BEFORE INSERT OR UPDATE OR DELETE ON carrier_pickups
    FOR EACH ROW EXECUTE FUNCTION touch_parent_order();
CREATE TRIGGER b_parent BEFORE INSERT OR UPDATE OR DELETE ON warehouse_events
    FOR EACH ROW EXECUTE FUNCTION touch_parent_order();

CREATE FUNCTION touch_facility_orders() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    UPDATE orders SET version = version + 1
    WHERE tenant_id = OLD.tenant_id AND facility_id = OLD.id;
    RETURN NEW;
END;
$$;
CREATE TRIGGER b_orders AFTER UPDATE ON facilities
    FOR EACH ROW EXECUTE FUNCTION touch_facility_orders();
