-- What an older copy of the database needs before the machines and the bot come back to it. restore.sh runs it.
--   sudo -u postgres psql -X -v ON_ERROR_STOP=1 -d ssc -f /opt/ssc-db/deploy/after-restoration.sql

-- The bot asks each feed only for what is above the highest number it has read, and remembers by its number what it has
-- told. An older copy would give those numbers a second time, and the bot would stay silent. So every number goes on from
-- the seconds since 1970. Events come slower than one a second, so the next restoration is ahead of this one again.
select setval(numbers, greatest(nextval(numbers), extract(epoch from now())::bigint))
  from unnest(array[
    'ssc.incident_revision_seq',
    pg_get_serial_sequence('ssc.incidents', 'id'),
    pg_get_serial_sequence('ssc.reservation_events', 'id'),
    pg_get_serial_sequence('ssc.equipment_events', 'id'),
    pg_get_serial_sequence('ssc.member_events', 'id')
  ]::regclass[]) numbers;

-- The last reports of the machines are as old as the copy. That is no silence of theirs: it counts from now on.
update ssc.cockpit_machines set seen_at = now() where seen_at is not null;
