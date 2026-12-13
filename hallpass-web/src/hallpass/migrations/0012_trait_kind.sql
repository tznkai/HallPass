-- SPDX-FileCopyrightText: 2026 K. Chen
-- SPDX-License-Identifier: AGPL-3.0-or-later
-- Adds the `trait` kind: a Fluxer user trait or flag that HallMonitor's fluxer_trait adapter manages. SQLite cannot
-- change a CHECK in place, so the table is rebuilt with its ids kept. The runner runs this with foreign keys off, so
-- the rows that reference service(id) (entitlements, tokens, holds, manual suspensions, desired state and reports)
-- are kept, and it checks every key before the migration is kept.
CREATE TABLE service_new (
    id INTEGER PRIMARY KEY,
    slug TEXT NOT NULL UNIQUE CHECK (slug GLOB '[a-z0-9]*' AND slug NOT GLOB '*[^a-z0-9_-]*'),
    name TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('oidc', 'forward_auth', 'game', 'feed', 'trait')),
    adapter TEXT NOT NULL DEFAULT 'manual',
    auto_suspendable INTEGER NOT NULL DEFAULT 0,
    url TEXT,
    retired INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
INSERT INTO service_new (id, slug, name, kind, adapter, auto_suspendable, url, retired, created_at)
    SELECT id, slug, name, kind, adapter, auto_suspendable, url, retired, created_at FROM service;
DROP TABLE service;
ALTER TABLE service_new RENAME TO service;
