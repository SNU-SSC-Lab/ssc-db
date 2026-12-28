-- Only the tools that ax-server has (SPEC-0003). The others went another way: members reserve and see their machine
-- with a command on the PC, read GitHub with their own login, and the bot in Slack counts its questions itself.
-- Their lines in the log go with them.
delete from ssc.requests where tool not in ('notion_search', 'slack_search', 'records_search', 'record_read');
delete from ssc.tools where name not in ('notion_search', 'slack_search', 'records_search', 'record_read');
delete from ssc.request_limits where name = 'ask';
