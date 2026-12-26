-- A message that nobody marked as read would stay for good, and most are read in the terminal they were sent to. After 30 days each may go.
create policy old_goes on config.message for delete to config_cleanup using (created_at < now() - interval '30 days');
