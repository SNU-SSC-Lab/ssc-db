-- Approvals to bring a machine to its recorded commits (SPEC-0006, CP-6): a superadmin signs the plan that the machine
-- shows, the machine takes the approval once and says how it went. Functions live in functions/cockpit.sql.
-- No role gets table or sequence privileges.

create table ssc.cockpit_applies (
  id           bigint generated always as identity primary key,
  machine_id   text not null references ssc.cockpit_machines (id),
  plan_id      text not null unique check (plan_id ~ '^[0-9a-f]{32}$'),
  plan         text not null check (length(plan) between 1 and 2048),
  assertion    jsonb not null check (jsonb_typeof(assertion) = 'object'),
  requested_by bigint not null references ssc.members (id),
  requested_at timestamptz not null default now(),
  taken_at     timestamptz,
  finished_at  timestamptz,
  state        text not null default 'pending'
                 check (state in ('pending', 'taken', 'done', 'failed', 'refused', 'expired', 'unanswered')),
  step         text check (step ~ '^[a-z][a-z0-9-]{0,31}$'),
  message      text check (message ~ '^[a-z][a-z0-9-]{0,31}$'),
  check ((state in ('pending', 'expired')) = (taken_at is null)),
  check ((state in ('pending', 'taken')) = (finished_at is null))
);

-- At most one open apply per machine, even under concurrent clicks.
create unique index cockpit_applies_open_idx
  on ssc.cockpit_applies (machine_id)
  where finished_at is null;

create index cockpit_applies_machine_idx
  on ssc.cockpit_applies (machine_id, id desc);

alter table ssc.cockpit_applies enable row level security;

-- A failed apply is a fault of its machine.
alter table ssc.incidents
  drop constraint incidents_kind_check,
  drop constraint incidents_check1,
  add constraint incidents_kind_check check (kind in ('program', 'machine_silent', 'apply', 'module_error')),
  add constraint incidents_source_kind_check
    check ((source = 'machine') = (kind in ('program', 'machine_silent', 'apply')));
