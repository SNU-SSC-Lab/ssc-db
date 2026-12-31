-- What an earlier commit wrote and no file here writes any more. The runner refuses a database that still has such a
-- function. These lines run every time and do nothing where it is gone. Once a new migration drops the same, they go.

-- The bot never called these six, and they let its login reserve and cancel in the name of any member.
drop function if exists ssc.ax_machines(text, timestamptz, timestamptz),
                        ssc.ax_reserve(text, uuid, text, timestamptz, timestamptz, jsonb),
                        ssc.ax_change_end(text, uuid, timestamptz),
                        ssc.ax_cancel(text, uuid),
                        ssc.ax_take_over(text, uuid, uuid, timestamptz, jsonb),
                        ssc.ax_my_reservations(text);

-- These two have one more argument now. Beside the old one, a call without it would fit both.
drop function if exists ssc._change_members(bigint, text, jsonb),
                        ssc.op_update_member(bytea, bigint, ssc.member_role, text, boolean, text, int);
