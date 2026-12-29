-- Cockpit machine status and fault aggregation (SPEC-0006): the control role, two tables, and initial machines.
-- The functions that read and write them are in functions/cockpit.sql. No role gets table privileges.

-- Roles belong to the whole server, so another database may have made this one already.
do $$ begin
  create role ssc_control nologin;
exception when duplicate_object then null; end $$;
grant usage on schema ssc to ssc_control;

-- Latest reported state of each cockpit-managed machine. Separate from ssc.machines (TCAD reservations).
create table ssc.cockpit_machines (
  id         text primary key check (id ~ '^[a-z][a-z0-9_-]{0,63}$'),
  name       text not null check (length(btrim(name)) between 1 and 200),
  login      text not null unique check (login ~ '^[a-z][a-z0-9_]{0,62}$'),
  seen_at    timestamptz,
  commits    jsonb not null default '{}'::jsonb check (jsonb_typeof(commits) = 'object'),
  programs   jsonb not null default '[]'::jsonb check (jsonb_typeof(programs) = 'array'),
  sort_order int not null default 100
);

-- Monotonic cursor for bot notifications; writers and ax_incidents serialize on a transaction advisory lock.
create sequence ssc.incident_revision_seq;

-- One row per fault. Repeated failures while open increment occurrences and advance revision.
create table ssc.incidents (
  id            bigint generated always as identity primary key,
  revision      bigint not null default nextval('ssc.incident_revision_seq'),
  source        text not null check (source in ('machine', 'bot')),
  machine_id    text references ssc.cockpit_machines (id),
  kind          text not null check (kind in ('program', 'machine_silent', 'module_error')),
  subject       text not null check (subject ~ '^[a-z0-9][a-z0-9._@:/-]{0,63}$'),
  label         text not null check (length(btrim(label)) between 1 and 80),
  reason        text check (reason is null or length(reason) <= 160),
  opened_at     timestamptz not null default now(),
  last_seen_at  timestamptz not null default now(),
  last_event_at timestamptz,
  occurrences   int not null default 1 check (occurrences >= 1),
  resolved_at   timestamptz,
  check ((source = 'machine') = (machine_id is not null)),
  check ((source = 'machine') = (kind in ('program', 'machine_silent')))
);
create unique index incidents_open_key_idx
  on ssc.incidents (source, coalesce(machine_id, ''), kind, subject)
  where resolved_at is null;
create unique index incidents_revision_idx on ssc.incidents (revision);
create index incidents_resolved_at_idx on ssc.incidents (resolved_at) where resolved_at is not null;

alter table ssc.cockpit_machines enable row level security;
alter table ssc.incidents        enable row level security;

insert into ssc.cockpit_machines (id, name, login, sort_order) values
  ('db',     'DB 가상머신', 'ssc_control_db',     10),
  ('pc',     'PC',          'ssc_control_pc',     20),
  ('laptop', '노트북',      'ssc_control_laptop', 30);
