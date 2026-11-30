-- Chat actions awaiting the user's explicit confirmation. Safe to re-run.
CREATE TABLE IF NOT EXISTS pending_actions (
    code        TEXT PRIMARY KEY,
    org_id      BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    user_ref    TEXT NOT NULL,          -- identity that may confirm it
    action_type TEXT NOT NULL,
    params      JSONB NOT NULL,         -- exactly what was shown, and what will run
    target      TEXT NOT NULL,          -- destination system shown to the user
    created_at  TIMESTAMPTZ DEFAULT now(),
    expires_at  TIMESTAMPTZ NOT NULL
);
