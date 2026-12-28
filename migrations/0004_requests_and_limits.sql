-- The log of requests and the daily limits of a member (SPEC-0003): the tables and the first rows.
-- The functions that read and write them are in functions/requests.sql. No question is stored.

create table ssc.request_limits (
  name        text primary key check (name ~ '^[a-z][a-z0-9_]{0,63}$'),
  daily_limit int not null check (daily_limit >= 0),
  updated_at  timestamptz not null default now(),
  updated_by  text not null default 'migration:0004'
);

create table ssc.tools (
  name          text primary key check (name ~ '^[a-z][a-z0-9_]{0,63}$'),
  request_limit text not null references ssc.request_limits (name),
  operator_only boolean not null default false,
  updated_at    timestamptz not null default now(),
  updated_by    text not null default 'migration:0004'
);

create table ssc.requests (
  id          uuid primary key,
  member_id   bigint not null references ssc.members (id),
  channel     text not null check (channel in ('slack', 'mcp')),
  tool        text not null references ssc.tools (name),
  started_at  timestamptz not null default now(),
  finished_at timestamptz check (finished_at >= started_at),
  outcome     text not null default 'running' check (outcome in ('running', 'ok', 'error', 'timeout'))
);
create index requests_member_started_idx on ssc.requests (member_id, started_at desc);
create index requests_started_idx on ssc.requests (started_at);

alter table ssc.request_limits enable row level security;
alter table ssc.tools          enable row level security;
alter table ssc.requests       enable row level security;

insert into ssc.request_limits (name, daily_limit) values
  ('mcp', 100),
  ('ask', 10);

insert into ssc.tools (name, request_limit) values
  ('machine_status',     'mcp'),
  ('my_reservations',    'mcp'),
  ('reserve',            'mcp'),
  ('cancel_reservation', 'mcp'),
  ('notion_search',      'mcp'),
  ('github_repo',        'mcp'),
  ('slack_search',       'mcp'),
  ('ask_bot',            'ask');
