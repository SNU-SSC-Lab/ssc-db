"""After a restoration the bot hears of everything that happens from then on, and nothing false. deploy/test.sh runs it as
root in its container, where deploy/test-files.py has set up a backup. It replaces the database, so it refuses a machine
that is no container.

    /opt/ssc-db/.venv/bin/python /opt/ssc-db/deploy/test-restoration.py
"""
import importlib
import re
import subprocess
import sys
import time
from pathlib import Path

from psycopg.types.json import Jsonb

DEPLOY = Path(__file__).resolve().parent
sys.path.insert(0, str(DEPLOY))
machine = importlib.import_module("test-files")
call, check, shell, step = machine.call, machine.check, machine.shell, machine.step

# Each feed of the bot: the function, the name of its list, and the number that the bot goes on from.
FEEDS = {
    "reservations": ("ax_reservation_events", "events", "id"),
    "boards": ("ax_equipment_events", "events", "id"),
    "members": ("ax_member_events", "events", "id"),
    "faults": ("ax_incidents", "incidents", "revision"),
}


class Bot:
    """Reads as ssc-worker does: what is above the highest number, and nothing twice that has the ID of what it told."""

    def __init__(self):
        self.seen, self.told = dict.fromkeys(FEEDS, 0), {feed: set() for feed in FEEDS}

    def read(self) -> dict[str, list[dict]]:
        news = {feed: [] for feed in FEEDS}
        for feed, (function, name, number) in FEEDS.items():
            while page := call(f"select ssc.{function}(%s, 50)", self.seen[feed])[name]:
                self.seen[feed] = page[-1][number]
                news[feed] += [event for event in page if event["id"] not in self.told[feed]]
                self.told[feed] |= {event["id"] for event in page}
        return news


def happen(times: int = 1) -> None:
    """One thing of each kind, which the bot tells at once."""
    for _ in range(times):
        call("insert into ssc.reservation_events (machine_id, actor, action) values ('pc', 'test', 'test') returning id")
        call("insert into ssc.equipment_events (event) values ('test') returning id")
        role = call("select role::text from ssc.members where slack_user_id = 'U0FILES01'")
        call("select ssc._change_members(null, 'test', %s)::text",
             Jsonb([{"slack_user_id": "U0FILES01", "role": "admin" if role == "owner" else "owner"}]))
        call("select ssc.ax_report_incident('fault-' || gen_random_uuid(), 'a fault', 'a reason')")


def the_bot_hears(bot: Bot, when: str) -> None:
    for what, wanted in (("without any news", 0), ("of one thing of each kind", 1)):
        if wanted:
            happen()
        news = {feed: len(events) for feed, events in bot.read().items()}
        check(f"what the bot tells {when}, {what}", news, dict.fromkeys(FEEDS, wanted))


def back_by_hand() -> None:
    """The commands of deploy/README.md for the way back to the database that restore.sh has kept."""
    kept = call("select datname from pg_database where datname like 'ssc_old_%%' order by datname desc limit 1")
    guide = (DEPLOY / "README.md").read_text(encoding="utf-8")
    (commands,) = re.findall(r"\n(sudo systemctl stop ssc-postgrest\n.+?systemctl start ssc-postgrest)\n", guide, re.S)
    failed = kept.replace("old", "failed")
    commands = re.sub(r"ssc_failed_\d+t\d+z", failed, re.sub(r"ssc_old_\d+t\d+z", kept, commands))
    shell("bash", "-e", "-c", commands.replace("sudo -u postgres", "runuser -u postgres --").replace("sudo ", ""), cwd="/")
    shell("runuser", "-u", "postgres", "--", "dropdb", failed, cwd="/")


def main() -> None:
    if subprocess.run(["systemd-detect-virt", "--container", "--quiet"]).returncode:
        raise SystemExit("this is no container")
    reported = "update ssc.cockpit_machines set seen_at = now() - %s::interval returning id"
    call(reported, "0 s")
    bot = Bot()
    bot.read()
    the_bot_hears(bot, "on a normal day")
    before = machine.dumps()
    call(reported, "10 hours")                                    # a dump is hours old when somebody needs it
    machine.run_service("ssc-db-backup.service")
    dump, = machine.dumps() - before
    restore = ("bash", str(DEPLOY / "restore.sh"), str(dump), "--replace")
    call(reported, "0 s")
    happen(5)
    bot.read()

    step("after a restoration the bot tells what happens, and does not call the machines silent")
    shell(*restore)
    the_bot_hears(bot, "after a restoration")

    step("and after a second one, because the first dump was the wrong one")
    time.sleep(1)
    shell(*restore)
    the_bot_hears(bot, "after the second restoration")

    step("and after the way back by hand to the database that was there before")
    back_by_hand()
    the_bot_hears(bot, "after the way back")
    shell(sys.executable, str(DEPLOY / "verify.py"))


if __name__ == "__main__":
    main()
