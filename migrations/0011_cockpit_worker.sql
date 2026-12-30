-- The worker machine as the fourth one of the cockpit, and what a machine says about its recorded configuration
-- (SPEC-0006, CP-2b and CP-5).

insert into ssc.cockpit_machines (id, name, login, sort_order) values
  ('worker', '워커 가상머신', 'ssc_control_worker', 40);

-- Null until the machine compares itself with the recorded commits.
alter table ssc.cockpit_machines
  add column config jsonb check (config is null or jsonb_typeof(config) = 'object');
