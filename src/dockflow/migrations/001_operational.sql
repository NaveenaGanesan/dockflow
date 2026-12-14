CREATE TABLE tenants (
    id text PRIMARY KEY,
    name text NOT NULL
);

CREATE TABLE facilities (
    tenant_id text NOT NULL REFERENCES tenants(id),
    id text NOT NULL,
    warehouse_timezone text NOT NULL,
    PRIMARY KEY (tenant_id, id)
);

CREATE TABLE orders (
    tenant_id text NOT NULL,
    id text NOT NULL,
    facility_id text NOT NULL,
    source text NOT NULL,
    version integer NOT NULL DEFAULT 1 CHECK (version > 0),
    status text NOT NULL CHECK (status IN ('blocked', 'released', 'shipped', 'cancelled')),
    ship_by timestamptz NOT NULL,
    updated_at timestamptz NOT NULL,
    PRIMARY KEY (tenant_id, id),
    UNIQUE (tenant_id, id, facility_id),
    FOREIGN KEY (tenant_id, facility_id) REFERENCES facilities(tenant_id, id)
);

CREATE TABLE order_items (
    tenant_id text NOT NULL,
    order_id text NOT NULL,
    line_number integer NOT NULL CHECK (line_number > 0),
    sku text NOT NULL,
    quantity integer NOT NULL CHECK (quantity > 0),
    PRIMARY KEY (tenant_id, order_id, line_number),
    FOREIGN KEY (tenant_id, order_id) REFERENCES orders(tenant_id, id)
);

CREATE TABLE holds (
    tenant_id text NOT NULL,
    order_id text NOT NULL,
    id text NOT NULL,
    source text NOT NULL,
    version integer NOT NULL DEFAULT 1 CHECK (version > 0),
    kind text NOT NULL CHECK (kind IN ('administrative', 'quality_control', 'other')),
    active boolean NOT NULL,
    releasable boolean NOT NULL,
    updated_at timestamptz NOT NULL,
    PRIMARY KEY (tenant_id, order_id, source, id),
    FOREIGN KEY (tenant_id, order_id) REFERENCES orders(tenant_id, id)
);

-- Already normalized by the simulated WMS/ERP: unreserved stock plus this
-- order's reservations. These are corroborating source observations, not bins.
CREATE TABLE inventory_evidence (
    tenant_id text NOT NULL,
    order_id text NOT NULL,
    facility_id text NOT NULL,
    id text NOT NULL,
    source text NOT NULL,
    version integer NOT NULL DEFAULT 1 CHECK (version > 0),
    sku text NOT NULL,
    available_to_order integer NOT NULL CHECK (available_to_order >= 0),
    updated_at timestamptz NOT NULL,
    PRIMARY KEY (tenant_id, order_id, source, id),
    UNIQUE (tenant_id, order_id, source, sku),
    FOREIGN KEY (tenant_id, order_id, facility_id) REFERENCES orders(tenant_id, id, facility_id)
);

CREATE TABLE warehouse_events (
    tenant_id text NOT NULL,
    order_id text NOT NULL,
    id text NOT NULL,
    source text NOT NULL,
    version integer NOT NULL DEFAULT 1 CHECK (version > 0),
    event_type text NOT NULL CHECK (event_type IN ('hold_applied', 'hold_released', 'note')),
    detail text NOT NULL,
    occurred_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL,
    PRIMARY KEY (tenant_id, order_id, source, id),
    FOREIGN KEY (tenant_id, order_id) REFERENCES orders(tenant_id, id)
);

CREATE TABLE carrier_pickups (
    tenant_id text NOT NULL,
    order_id text NOT NULL,
    facility_id text NOT NULL,
    id text NOT NULL,
    source text NOT NULL,
    version integer NOT NULL DEFAULT 1 CHECK (version > 0),
    cutoff_at timestamptz NOT NULL,
    pickup_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL,
    PRIMARY KEY (tenant_id, order_id),
    FOREIGN KEY (tenant_id, order_id, facility_id) REFERENCES orders(tenant_id, id, facility_id),
    CHECK (cutoff_at <= pickup_at)
);

CREATE TABLE demo_seeds (
    name text PRIMARY KEY,
    anchor_at timestamptz NOT NULL
);
