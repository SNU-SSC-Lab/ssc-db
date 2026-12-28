-- The copies of what the club wrote in Notion and Slack (SPEC-0004): the tables and the first rows.
-- The functions that read and write them are in functions/records.sql and functions/record_*.sql. The bytes of the
-- files are on the disk of the DB machine.

create domain ssc.sha256 as text check (value ~ '^[0-9a-f]{64}$');

-- A date belongs to the generation that had begun last. When the first one began is not known.
create table ssc.generations (
  number     int primary key check (number between 1 and 99),
  started_on date not null unique
);

create table ssc.teams (
  name       text primary key check (btrim(name) <> ''),
  generation int references ssc.generations (number),
  ended_on   date                                         -- null while its competition goes on
);

create table ssc.team_members (
  team      text not null references ssc.teams (name),
  member_id bigint not null references ssc.members (id),
  primary key (team, member_id)
);

create table ssc.sources (
  name         text primary key check (btrim(name) <> ''),
  kind         text not null check (kind in ('notion', 'slack', 'import')),
  title        text not null,
  team         text references ssc.teams (name),
  generation   int references ssc.generations (number),
  participants jsonb not null default '{}',               -- the number of each person, by a hash
  read_at      timestamptz,                               -- when all of it was read last
  problem      text,                                      -- why it was not read since
  check (kind <> 'slack' or team is not null)
);
-- The members of a team are those of its channel, so it has one.
create unique index sources_one_channel_idx on ssc.sources (team) where kind = 'slack';

-- words is what a search looks through. It stays in the row and the body goes out of it, because a search that had to
-- fetch or unpack every text would be five times slower.
create table ssc.records (
  id          bigint generated always as identity primary key,
  source      text not null references ssc.sources (name),
  source_id   text not null unique check (btrim(source_id) <> ''),
  kind        text not null check (kind in ('session', 'project', 'progress', 'notice', 'solved', 'photos', 'archive',
                                            'chat', 'document')),
  title       text not null,
  happened_on date not null,
  division    text,
  fields      jsonb not null check (jsonb_typeof(fields) = 'object'),
  related     text[] not null,                            -- the source_id of each
  body        text storage external not null,
  url         text check (url ~ '^https://'),
  edited_at   timestamptz,
  copied_at   timestamptz not null default now(),
  gone_at     timestamptz,                                -- when the source had it no longer
  words       text storage main generated always as (lower(title || E'\n' || body)) stored
) with (toast_tuple_target = 8160);
create index records_source_idx on ssc.records (source);

-- A file is known by its content. An image has a smaller view, which is a file too.
create table ssc.files (
  sha256       ssc.sha256 primary key,
  bytes        bigint not null check (bytes >= 0),
  media_type   text not null check (media_type ~ '^[a-z0-9.+-]+/[a-z0-9.+-]+$'),
  view_sha256  ssc.sha256 references ssc.files (sha256),
  stored_at    timestamptz,                               -- when it came to the disk
  withdrawn_at timestamptz                                -- it never comes back
);
create index files_view_idx on ssc.files (view_sha256);

create table ssc.record_files (
  record_id bigint not null references ssc.records (id) on delete cascade,
  position  int not null,
  key       text not null,                                -- a hash of its address
  name      text not null,
  caption   text,
  sha256    ssc.sha256 references ssc.files (sha256),
  bytes     bigint check (bytes >= 0),                    -- only without a copy, else files has it
  problem   text check (problem in ('too_big', 'link_only', 'unreadable')),
  primary key (record_id, position),
  check ((sha256 is null) = (problem is not null))
);
create index record_files_sha256_idx on ssc.record_files (sha256);

-- Files on their way to the disk.
create table ssc.file_parts (
  sha256  ssc.sha256 not null references ssc.files (sha256) on delete cascade,
  part    int not null check (part >= 1),
  content bytea not null,
  primary key (sha256, part)
);
alter table ssc.file_parts alter column content set storage external;      -- most files are compressed already

-- What an owner took out of the copies and what never comes back: a record, or a line of one. It outlives the record.
create table ssc.withdrawals (
  source_id text not null,
  line      bytea,                                        -- a hash, or null for the whole record
  record_id bigint not null,                              -- the ID it had
  unique nulls not distinct (source_id, line)
);

create table ssc.record_events (
  id        bigint generated always as identity primary key,
  at        timestamptz not null default now(),
  member_id bigint not null references ssc.members (id),
  action    text not null,
  target    text not null,
  detail    jsonb not null default '{}'
);

alter table ssc.generations   enable row level security;
alter table ssc.teams         enable row level security;
alter table ssc.team_members  enable row level security;
alter table ssc.sources       enable row level security;
alter table ssc.records       enable row level security;
alter table ssc.files         enable row level security;
alter table ssc.record_files  enable row level security;
alter table ssc.file_parts    enable row level security;
alter table ssc.withdrawals   enable row level security;
alter table ssc.record_events enable row level security;

insert into ssc.generations (number, started_on) values (1, '-infinity'), (2, '2026-09-01');

insert into ssc.tools (name, request_limit, updated_by) values
  ('records_search', 'mcp', 'migration:0006'),
  ('record_read',    'mcp', 'migration:0006');
