ALTER TABLE cases ALTER COLUMN snapshot DROP NOT NULL;
ALTER TABLE cases DROP CONSTRAINT cases_status_check;
ALTER TABLE cases ADD CONSTRAINT cases_status_check CHECK (
    status IN ('investigating', 'awaiting_approval', 'executing', 'verifying', 'resolved', 'escalated', 'rejected')
);
ALTER TABLE cases ADD COLUMN request_id text;
UPDATE cases SET request_id = id;
ALTER TABLE cases ALTER COLUMN request_id SET NOT NULL;
ALTER TABLE cases ADD CONSTRAINT cases_request_unique UNIQUE (tenant_id, request_id);

CREATE TABLE workflow_checkpoints (
    tenant_id text NOT NULL,
    case_id text NOT NULL,
    stage text NOT NULL CHECK (stage IN ('investigate', 'approval', 'execute', 'verify', 'done')),
    status text NOT NULL CHECK (status IN ('ready', 'running', 'retry_wait', 'blocked', 'complete', 'failed')),
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    max_attempts integer NOT NULL DEFAULT 3 CHECK (max_attempts BETWEEN 1 AND 10),
    next_attempt_at timestamptz,
    lease_token text,
    lease_expires_at timestamptz,
    last_error text,
    updated_at timestamptz NOT NULL,
    PRIMARY KEY (tenant_id, case_id),
    FOREIGN KEY (tenant_id, case_id) REFERENCES cases(tenant_id, id),
    CHECK ((status = 'running') = (lease_token IS NOT NULL AND lease_expires_at IS NOT NULL)),
    CHECK ((lease_token IS NULL) = (lease_expires_at IS NULL)),
    CHECK ((status = 'retry_wait') = (next_attempt_at IS NOT NULL))
);
INSERT INTO workflow_checkpoints (tenant_id, case_id, stage, status, updated_at)
SELECT c.tenant_id, c.id,
    CASE WHEN c.status = 'verifying' THEN 'verify'
         WHEN c.status = 'awaiting_approval' AND a.status = 'approved' THEN 'execute'
         WHEN c.status = 'awaiting_approval' THEN 'approval' ELSE 'done' END,
    CASE WHEN c.status = 'verifying' OR (c.status = 'awaiting_approval' AND a.status = 'approved') THEN 'ready'
         WHEN c.status = 'awaiting_approval' THEN 'blocked' ELSE 'complete' END,
    c.updated_at
FROM cases c LEFT JOIN approvals a ON a.tenant_id = c.tenant_id AND a.case_id = c.id;
CREATE INDEX checkpoints_due ON workflow_checkpoints(tenant_id, status, next_attempt_at);

CREATE TABLE simulator_faults (
    tenant_id text NOT NULL,
    id text NOT NULL,
    order_id text NOT NULL,
    operation text NOT NULL CHECK (operation IN ('order', 'inventory', 'warehouse', 'pickup', 'release', 'receipt')),
    mode text NOT NULL CHECK (mode IN ('unavailable', 'timeout_before', 'timeout_after_commit')),
    remaining integer NOT NULL CHECK (remaining BETWEEN 0 AND 3),
    created_at timestamptz NOT NULL,
    PRIMARY KEY (tenant_id, id),
    FOREIGN KEY (tenant_id, order_id) REFERENCES orders(tenant_id, id),
    CHECK (mode <> 'timeout_after_commit' OR operation = 'release')
);
