-- Papers, posters and reports of the members, and the pictures of the site (SPEC-0007): the tables.
-- The functions that read and write them are in functions/paper*.sql. The bytes of the files are on the disk of the DB
-- machine, beside those of the records.

create table ssc.papers (
  id                bigint generated always as identity primary key,
  request_id        uuid not null unique,                -- made by the browser, so a request sent twice is one paper
  member_id         bigint not null references ssc.members (id),        -- who put it up, not who wrote it
  kind              text not null check (kind in ('paper', 'poster', 'report')),
  state             text not null default 'draft' check (state in ('draft', 'members', 'public', 'taken_down')),
  taken_down_reason text check ((taken_down_reason is not null) = (state = 'taken_down')),
  title             text,
  title_en          text,
  authors           text,
  venues            text[] not null default '{}',
  venues_en         text[] not null default '{}',
  happened_on       date,
  background        text,
  facts             jsonb not null default '[]',
  project           text,
  created_at        timestamptz not null default now(),
  updated_at        timestamptz not null default now(),
  check (state not in ('members', 'public') or num_nulls(title, authors, happened_on) = 0)
);
create index papers_member_idx on ssc.papers (member_id);

-- The file of each place. Until deploy/files.py has put a new one on the disk, the one before is shown.
create table ssc.paper_files (
  paper_id      bigint not null references ssc.papers (id) on delete cascade,
  slot          text not null check (slot in ('pdf', 'page', 'thumbnail')),
  name          text not null,
  sha256        ssc.sha256 not null references ssc.files (sha256),
  before_sha256 ssc.sha256 references ssc.files (sha256) on delete set null,
  primary key (paper_id, slot)
);
create index paper_files_sha256_idx on ssc.paper_files (sha256);
create index paper_files_before_idx on ssc.paper_files (before_sha256);

-- What a member is sending. It comes into ssc.files once all of it is there and is what it says.
create table ssc.paper_uploads (
  paper_id   bigint not null references ssc.papers (id) on delete cascade,
  slot       text not null check (slot in ('pdf', 'page', 'thumbnail')),
  name       text not null,
  sha256     ssc.sha256 not null,
  bytes      bigint not null check (bytes > 0),
  started_at timestamptz not null default now(),
  primary key (paper_id, slot)
);

create table ssc.paper_upload_parts (
  paper_id bigint not null,
  slot     text not null,
  part     int not null check (part >= 1),
  content  bytea not null,
  primary key (paper_id, slot, part),
  foreign key (paper_id, slot) references ssc.paper_uploads (paper_id, slot) on delete cascade
);
alter table ssc.paper_upload_parts alter column content set storage external;       -- compressed already

create table ssc.paper_comments (
  id         uuid primary key,                           -- made by the browser
  paper_id   bigint not null references ssc.papers (id) on delete cascade,
  parent_id  uuid references ssc.paper_comments (id) on delete cascade,             -- the comment that this one answers
  member_id  bigint not null references ssc.members (id),
  text       text,
  at         timestamptz not null default now(),
  read_at    timestamptz,                                -- when the member of the paper read it
  deleted_at timestamptz,
  check ((text is null) = (deleted_at is not null))
);
create index paper_comments_paper_idx on ssc.paper_comments (paper_id);
create index paper_comments_parent_idx on ssc.paper_comments (parent_id);
create index paper_comments_member_idx on ssc.paper_comments (member_id, at);

create table ssc.site_pictures (
  name       text primary key check (name ~ '^[a-z0-9][a-z0-9-]{0,63}$'),
  alt_ko     text not null check (btrim(alt_ko) <> ''),
  alt_en     text not null check (btrim(alt_en) <> ''),
  width      int not null check (width > 0),
  height     int not null check (height > 0),
  sha256     ssc.sha256 not null references ssc.files (sha256),
  updated_at timestamptz not null default now(),
  updated_by text not null
);
create index site_pictures_sha256_idx on ssc.site_pictures (sha256);

-- What happened. Rows are only added, and no title and no comment is in them. A paper that was deleted stays named.
create table ssc.paper_events (
  id       bigint generated always as identity primary key,
  at       timestamptz not null default now(),
  actor    text not null,                                -- 'web:<ID of the member>' or 'cli:<user of the DB machine>'
  action   text not null,
  paper_id bigint,
  detail   jsonb not null default '{}'
);

alter table ssc.papers             enable row level security;
alter table ssc.paper_files        enable row level security;
alter table ssc.paper_uploads      enable row level security;
alter table ssc.paper_upload_parts enable row level security;
alter table ssc.paper_comments     enable row level security;
alter table ssc.site_pictures      enable row level security;
alter table ssc.paper_events       enable row level security;

-- functions/members.sql makes it again, with the division and the generation behind the old columns (SPEC-0001).
drop function if exists ssc.web_session(bytea);
