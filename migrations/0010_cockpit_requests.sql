-- Cockpit control requests (SPEC-0006, CP-4): superadmin requests -> machine agent takes once and finishes.
-- Functions live in functions/cockpit.sql. No role gets table or sequence privileges.

create table ssc.cockpit_requests (
  id           bigint generated always as identity primary key,
  machine_id   text not null references ssc.cockpit_machines (id),
  program      text not null check (program ~ '^[a-z0-9][a-z0-9._@-]{0,63}$'),
  label        text not null check (length(btrim(label)) between 1 and 80),
  action       text not null check (action in ('restart', 'start', 'stop', 'run')),
  reason       text check (reason is null or length(reason) <= 160),
  requested_by bigint not null references ssc.members (id),
  requested_at timestamptz not null default now(),
  taken_at     timestamptz,
  finished_at  timestamptz,
  state        text not null default 'pending'
                 check (state in ('pending', 'taken', 'done', 'failed', 'expired', 'unanswered')),
  message      text check (message is null or length(message) <= 160),
  check ((state = 'pending') = (taken_at is null and finished_at is null)),
  check ((state = 'taken') = (taken_at is not null and finished_at is null)),
  check ((state in ('done', 'failed', 'expired', 'unanswered')) = (finished_at is not null)),
  check (state <> 'expired' or taken_at is null),
  check (state not in ('done', 'failed', 'unanswered') or taken_at is not null)
);

-- At most one unfinished request per (machine, program), even under concurrent clicks.
create unique index cockpit_requests_open_idx
  on ssc.cockpit_requests (machine_id, program)
  where finished_at is null;

create index cockpit_requests_machine_pending_idx
  on ssc.cockpit_requests (machine_id, requested_at, id)
  where state = 'pending';

create index cockpit_requests_recent_idx
  on ssc.cockpit_requests (requested_at desc, id desc);

create index cockpit_requests_machine_program_idx
  on ssc.cockpit_requests (machine_id, program, requested_at desc, id desc);

alter table ssc.cockpit_requests enable row level security;
