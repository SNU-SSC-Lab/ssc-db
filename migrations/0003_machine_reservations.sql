-- Machine reservations (SPEC-0002): the role of the TCAD PC, the tables and the first rows.
-- The functions that read and write them are in functions/. No role gets table privileges.

-- Roles belong to the whole server, so another database may have made this one already.
do $$ begin
  create role ssc_tcad nologin;
exception when duplicate_object then null; end $$;
grant usage on schema ssc to ssc_tcad;

create table ssc.machines (
  id            text primary key check (id ~ '^[a-z][a-z0-9_-]{0,63}$'),
  name          text not null check (length(btrim(name)) between 1 and 200),
  open          boolean not null default true,
  closed_reason text check (open = (closed_reason is null))
);

create table ssc.resources (
  machine_id      text not null references ssc.machines (id),
  name            text not null check (name ~ '^[a-z][a-z0-9_]{0,63}$'),
  capacity        int not null,
  per_reservation int not null check (per_reservation between 0 and capacity),
  sort_order      int not null,
  primary key (machine_id, name)
);

-- What one reservation may hold. The amount of ram_gib is only the default: a member may choose another.
create table ssc.bundles (
  machine_id text not null references ssc.machines (id),
  name       text not null check (name ~ '^[a-z][a-z0-9_]{0,63}$'),
  amounts    jsonb not null check (jsonb_typeof(amounts) = 'object'),
  sort_order int not null,
  primary key (machine_id, name)
);

create table ssc.reservations (
  id           uuid primary key,
  machine_id   text not null,
  member_id    bigint not null references ssc.members (id),
  starts_at    timestamptz not null,
  ends_at      timestamptz not null check (ends_at > starts_at),
  bundle       text not null,
  amounts      jsonb not null check (jsonb_typeof(amounts) = 'object'),
  state        text not null default 'booked' check (state in ('booked', 'cancelled')),
  last_used_at timestamptz,  -- null until its member uses TCAD
  created_at   timestamptz not null default now(),
  foreign key (machine_id, bundle) references ssc.bundles (machine_id, name)
);
create index reservations_machine_live_idx on ssc.reservations (machine_id, ends_at) where state = 'booked';
create index reservations_member_live_idx on ssc.reservations (member_id, ends_at) where state = 'booked';

-- A member asked for a reservation that nobody uses. When it is done, the reservation new_id replaces it.
create table ssc.takeovers (
  id             bigint generated always as identity primary key,
  reservation_id uuid not null references ssc.reservations (id),
  member_id      bigint not null references ssc.members (id),
  new_id         uuid not null,
  ends_at        timestamptz not null,
  amounts        jsonb not null check (jsonb_typeof(amounts) = 'object'),
  requested_at   timestamptz not null default now(),
  closes_at      timestamptz not null,
  state          text not null default 'open' check (state in ('open', 'done', 'withdrawn'))
);
create unique index takeovers_open_idx on ssc.takeovers (reservation_id) where state = 'open';
create unique index takeovers_open_new_id_idx on ssc.takeovers (new_id) where state = 'open';

-- An operator asked the PC to stop a calculation that outlived its reservation.
-- The account need not belong to a member: the administrator's can hold a seat too.
create table ssc.stop_requests (
  id            bigint generated always as identity primary key,
  machine_id    text not null references ssc.machines (id),
  linux_account text not null,
  requested_by  bigint not null references ssc.members (id),
  reason        text not null,
  requested_at  timestamptz not null default now(),
  finished_at   timestamptz
);
create unique index stop_requests_open_idx on ssc.stop_requests (machine_id, linux_account) where finished_at is null;

-- Who changed what, for notifications and as the record. Rows are only added.
create table ssc.reservation_events (
  id             bigint generated always as identity primary key,
  at             timestamptz not null default now(),
  machine_id     text not null references ssc.machines (id),
  reservation_id uuid references ssc.reservations (id),
  member_id      bigint references ssc.members (id),
  actor          text not null,
  action         text not null,
  detail         jsonb not null default '{}'::jsonb
);
create unique index reservation_events_waiting_once_idx on ssc.reservation_events (reservation_id)
  where action = 'waiting_for_calculation';

-- What the PC measured. One row a minute: a later sample replaces the one of its minute, so the newest row
-- is the present state.
create table ssc.machine_samples (
  machine_id    text not null references ssc.machines (id),
  sampled_at    timestamptz not null,
  cpu_percent   numeric not null,
  ram_used_gib  numeric not null,
  ram_total_gib numeric not null,
  disk_free_gib numeric not null,
  accounts      jsonb not null,
  seats         jsonb not null,
  primary key (machine_id, sampled_at)
);
create unique index machine_samples_minute_idx on ssc.machine_samples
  (machine_id, date_trunc('minute', sampled_at at time zone 'UTC'));

alter table ssc.machines           enable row level security;
alter table ssc.resources          enable row level security;
alter table ssc.bundles            enable row level security;
alter table ssc.reservations       enable row level security;
alter table ssc.takeovers          enable row level security;
alter table ssc.stop_requests      enable row level security;
alter table ssc.reservation_events enable row level security;
alter table ssc.machine_samples    enable row level security;

-- Operators change the capacities later through op_set_resource.
insert into ssc.machines (id, name) values ('pc', 'TCAD PC');

insert into ssc.resources (machine_id, name, capacity, per_reservation, sort_order) values
  ('pc', 'swb',        1,  1, 10),
  ('pc', 'sdevice',    1,  1, 20),
  ('pc', 'sprocess',   1,  1, 30),
  ('pc', 'svisual',    1,  1, 40),
  ('pc', 'sparallel',  1,  1, 50),
  ('pc', 'sde',        3,  1, 60),
  ('pc', 'ram_gib',   36, 36, 70);

insert into ssc.bundles (machine_id, name, amounts, sort_order) values
  ('pc', 'all',  '{"swb": 1, "sdevice": 1, "sprocess": 1, "svisual": 1, "sparallel": 1, "sde": 1, "ram_gib": 16}', 10),
  ('pc', 'edit', '{"sde": 1, "ram_gib": 8}', 20);
