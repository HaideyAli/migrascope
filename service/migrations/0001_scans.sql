CREATE TABLE scans (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    repo text NOT NULL,
    base text NOT NULL,
    head text NOT NULL,
    status text NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued', 'running', 'done', 'failed')),
    attempts integer NOT NULL DEFAULT 0,
    created_at timestamptz NOT NULL DEFAULT now(),
    started_at timestamptz,
    finished_at timestamptz,
    -- Files read again and files whose saved results were used.
    files_scanned integer,
    files_reused integer,
    verdict text,
    report jsonb,
    error text,
    -- Asking for the same comparison twice returns the same scan.
    UNIQUE (repo, base, head)
);

CREATE TABLE findings (
    scan_id uuid NOT NULL REFERENCES scans (id) ON DELETE CASCADE,
    status text NOT NULL,
    severity text NOT NULL,
    confidence text NOT NULL,
    file text NOT NULL,
    line integer NOT NULL,
    message text NOT NULL
);

CREATE INDEX findings_scan_id ON findings (scan_id);

-- GitHub repeats a webhook it got no answer to, with the same id.
CREATE TABLE deliveries (
    id text PRIMARY KEY,
    received_at timestamptz NOT NULL DEFAULT now()
);
