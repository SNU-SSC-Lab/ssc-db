-- The four tiers of a member, and where in the club a member belongs (SPEC-0001).
--
-- The type is built again instead of extended: a value added to an enum cannot be used before the transaction ends,
-- and functions/ uses the new ones in the same transaction. Its order is the order of the tiers.

drop function if exists ssc._require_operator(bytea);
drop function if exists ssc.web_session(bytea);
drop function if exists ssc.op_members(bytea);
drop function if exists ssc.op_update_member(bytea, bigint, ssc.member_role, text, boolean);
drop function if exists ssc.ax_members();

alter type ssc.member_role rename to member_role_of_0001;
create type ssc.member_role as enum ('member', 'owner', 'admin', 'superadmin');
alter table ssc.members
  alter column role drop default,
  alter column role type ssc.member_role using replace(role::text, 'operator', 'owner')::ssc.member_role,
  alter column role set default 'member',
  add column division text check (length(division) between 1 and 50),
  add column generation int check (generation between 1 and 99);
drop type ssc.member_role_of_0001;

-- Deferrable, so that one list of changes may swap the emails or the accounts of two members.
drop index ssc.members_email_key;
alter table ssc.members
  drop constraint members_linux_account_key,
  add constraint members_email_key unique (email) deferrable,
  add constraint members_linux_account_key unique (linux_account) deferrable;

alter table ssc.tools rename column operator_only to owner_only;
