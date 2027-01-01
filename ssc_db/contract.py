"""Who may call which function of schema ssc. The tests and deploy/ read it here."""
import psycopg

# Status values in control_sync and op_cockpit. Unknown preserves any open incident.
PROGRAM_STATUSES = ("ok", "stopped", "failed", "unknown")
CONTROL_ACTIONS = ("restart", "start", "stop", "run")
CONTROL_REQUEST_STATES = ("pending", "taken", "done", "failed", "expired", "unanswered")
CONTROL_APPLY_STATES = ("pending", "taken", "done", "failed", "refused", "expired", "unanswered")

# Who may execute a function of schema ssc, by the prefix of its name.
CALLERS = {"web_": {"ssc_web"}, "op_": {"ssc_web"}, "ax_": {"ssc_ax"}, "tcad_": {"ssc_tcad"}, "control_": {"ssc_control"}, "_": set()}
# What each role may call. A caller finds nothing else.
CONTRACT = {
    "ssc_web": {
        "web_login", "web_session", "web_logout",
        "web_machines", "web_reserve", "web_change_end", "web_cancel", "web_take_over",
        "web_records", "web_record",
        "web_equipment", "web_equipment_reserve", "web_equipment_cancel", "web_equipment_pickup",
        "web_equipment_return", "web_equipment_extend",
        "web_papers", "web_paper", "web_my_papers", "web_paper_create", "web_paper_update", "web_paper_set_state",
        "web_paper_delete", "web_paper_upload", "web_paper_upload_part", "web_paper_comment",
        "web_paper_comment_delete", "web_paper_comments_read", "web_file", "web_site_pictures",
        "op_members", "op_update_member", "op_cancel", "op_set_open", "op_set_resource", "op_stop_calculation",
        "op_withdraw", "op_end_team", "op_days_after", "op_history",
        "op_equipment_update_item", "op_equipment_reserve", "op_equipment_resolve", "op_equipment_set_locker",
        "op_paper_take_down",
        "op_cockpit", "op_control_request", "op_apply_request"},
    "ssc_ax": {
        "ax_register_member", "ax_set_active", "ax_members", "ax_member_events",
        "ax_reservation_events", "ax_upcoming_reservations", "ax_begin_request", "ax_finish_request",
        "ax_open_source", "ax_save_record", "ax_save_file_part", "ax_close_source", "ax_drop_source",
        "ax_find_records", "ax_read_record", "ax_equipment_events",
        "ax_incidents", "ax_report_incident", "ax_resolve_incident"},
    "ssc_tcad": {
        "tcad_machines", "tcad_reserve", "tcad_change_end", "tcad_cancel", "tcad_take_over",
        "tcad_stop_calculation", "tcad_sync"},
    "ssc_control": {
        "control_sync", "control_take", "control_finish", "control_apply_take"},
}
# Functions of the site that deploy/nginx-ssc-db.conf does not let through yet, so the site cannot reach them. A change
# of deploy/ is installed by a command: it adds the name there and moves it from here to CONTRACT.
CLOSED_TO_THE_SITE: set[str] = set()
# Each function of schema ssc, its prefix, and every way a role other than a superuser holds it.
# A role that can log in counts only for a direct grant: ax-server's login is a member of ssc_ax, and that is no fault.
# Any other role counts as soon as it is a member of a grantee, because SET ROLE needs no inheritance.
EXECUTORS = """
    select f.oid::regprocedure::text, substring(f.proname from '^[^_]*_'), array(
             select 'public' where has_function_privilege('public', f.oid, 'execute')
             union all
             select r.rolname::text from pg_roles r
              where not r.rolsuper and exists (
                      select from aclexplode(f.proacl) a
                       where a.grantee <> 0 and (a.grantee = r.oid or not r.rolcanlogin
                                                 and pg_has_role(r.oid, a.grantee, 'member')))
             union all
             select a.grantee::regrole::text || ' with grant option' from aclexplode(f.proacl) a where a.is_grantable
             union all
             select 'owner ' || f.proowner::regrole::text
              where f.proowner <> (select nspowner from pg_namespace where oid = f.pronamespace))
      from pg_proc f where f.pronamespace = 'ssc'::regnamespace
"""
# Functions made after the database was created (OID 16384 and up), outside schema ssc, that no extension owns.
OUTSIDE = """
    select f.oid::regprocedure::text from pg_proc f
     where f.pronamespace <> 'ssc'::regnamespace and f.oid >= 16384
       and not exists (select from pg_depend
                        where classid = 'pg_proc'::regclass and objid = f.oid and deptype = 'e')
"""


def wrong_executors(conn: psycopg.Connection) -> dict[str, list[str]]:
    return {function: roles for function, prefix, roles in conn.execute(EXECUTORS)
            if set(roles) != CALLERS.get(prefix)}
