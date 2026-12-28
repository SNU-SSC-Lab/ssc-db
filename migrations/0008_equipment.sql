-- Reservations of the FPGA boards (SPEC-0005): the tables and the first rows.
-- The functions that read and write them are in functions/equipment.sql. No role gets table privileges.

-- Where the boards are, and the code that opens it. Both are null until an admin sets them on the site. They have no
-- check, because PostgreSQL writes the whole row that fails a check into its log.
create table ssc.equipment_lockers (
  id         text primary key,
  location   text,
  passcode   text,
  updated_at timestamptz not null default now(),
  updated_by text not null default 'migration:0008'
);

create table ssc.equipment_items (
  id         bigint generated always as identity primary key,
  model      text not null check (btrim(model) <> ''),
  case_label text not null unique check (btrim(case_label) <> ''),
  asset_code text,
  has_cable  boolean not null default true,
  condition  text not null default 'available' check (condition in ('available', 'broken', 'lost', 'retired')),
  note       text,
  locker_id  text not null default 'main' references ssc.equipment_lockers (id),
  sort_order int not null,
  updated_at timestamptz not null default now()
);

-- A member has a board from starts_on to ends_on, both days included. An extension moves ends_on of the same row.
create table ssc.equipment_reservations (
  id                  uuid primary key,                  -- made by the browser, so a request sent twice is one
  item_id             bigint not null references ssc.equipment_items (id),
  member_id           bigint not null references ssc.members (id),
  starts_on           date not null,
  ends_on             date not null check (ends_on >= starts_on),
  status              text not null default 'reserved'
                      check (status in ('reserved', 'picked_up', 'returned', 'cancelled', 'no_show', 'lost')),
  picked_up_at        timestamptz,
  returned_at         timestamptz,
  returned_with_cable boolean,
  return_note         text,
  override_reason     text,                              -- why an owner gave the board to the member
  created_at          timestamptz not null default now(),
  updated_at          timestamptz not null default now(),
  check ((picked_up_at is not null) = (status in ('picked_up', 'returned', 'lost'))),
  check (num_nonnulls(returned_at, returned_with_cable) = case when status = 'returned' then 2 else 0 end)
);
create unique index equipment_reservations_one_holder_idx on ssc.equipment_reservations (item_id)
  where status = 'picked_up';
create index equipment_reservations_item_live_idx on ssc.equipment_reservations (item_id)
  where status in ('reserved', 'picked_up');
create index equipment_reservations_member_live_idx on ssc.equipment_reservations (member_id)
  where status in ('reserved', 'picked_up');
create index equipment_reservations_returned_idx on ssc.equipment_reservations (item_id, returned_at);

-- What happened, for the notices and as the record. Rows are only added. The values of a locker are never in them.
-- member_id is the member it is about, and actor_id the one who did it, or null for the database itself. Neither
-- references ssc.members: that would lock the member after the board, and writers lock them the other way round.
create table ssc.equipment_events (
  id             bigint generated always as identity primary key,
  at             timestamptz not null default now(),
  event          text not null,
  item_id        bigint references ssc.equipment_items (id),
  reservation_id uuid references ssc.equipment_reservations (id),
  member_id      bigint,
  actor_id       bigint,
  on_date        date check ((on_date is not null) = (event in ('due_tomorrow', 'overdue', 'previous_overdue'))),
  detail         jsonb not null default '{}'::jsonb,
  unique (reservation_id, event, on_date)                -- a daily notice once a day, anything else as often as it is
);

alter table ssc.equipment_lockers      enable row level security;
alter table ssc.equipment_items        enable row level security;
alter table ssc.equipment_reservations enable row level security;
alter table ssc.equipment_events       enable row level security;

insert into ssc.equipment_lockers (id) values ('main');

insert into ssc.equipment_items (model, case_label, has_cable, sort_order) values
  ('Arty A7-100T',  '8',   true,  10),
  ('Arty A7-100T',  '9',   true,  20),
  ('Arty A7-100T',  '10',  true,  30),
  ('Arty A7-100T',  '11',  true,  40),
  ('Arty A7-100T',  '14',  true,  50),
  ('Arty A7-100T',  '36',  false, 60),
  ('Nexys A7-100T', 'n3',  true,  70),
  ('Nexys A7-100T', 'n4',  true,  80),
  ('Nexys A7-100T', 'n12', true,  90),
  ('Nexys A7-100T', 'n13', true,  100);
