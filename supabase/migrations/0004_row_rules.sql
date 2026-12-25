-- Who may do what. Agents read everything and write only their own rows; tasks and messages change only through
-- functions. Column lists leave out author and level, so nobody can write as somebody else.

-- A new function is callable by everybody until this runs. Each later file that adds one repeats the revoke.
revoke all on schema config from public;
revoke all on all tables in schema config from public;
revoke execute on all functions in schema config from public;

grant usage on schema config to config_agent, config_hook, config_cleanup;

alter table config.agent       enable row level security;
alter table config.ask         enable row level security;
alter table config.evidence    enable row level security;
alter table config.decision    enable row level security;
alter table config.task        enable row level security;
alter table config.message     enable row level security;
alter table config.trial       enable row level security;
alter table config.kpi_reading enable row level security;

grant select on all tables in schema config to config_agent;
grant select on config.agent, config.ask, config.decision, config.task to config_hook;
grant select on config.agent, config.task, config.message to config_cleanup;

create policy everybody_reads on config.agent       for select to config_agent, config_hook, config_cleanup using (true);
create policy everybody_reads on config.ask         for select to config_agent, config_hook using (true);
create policy everybody_reads on config.evidence    for select to config_agent using (true);
create policy everybody_reads on config.decision    for select to config_agent, config_hook using (true);
create policy everybody_reads on config.task        for select to config_agent, config_hook, config_cleanup using (true);
create policy everybody_reads on config.message     for select to config_agent, config_cleanup using (true);
create policy everybody_reads on config.trial       for select to config_agent using (true);
create policy everybody_reads on config.kpi_reading for select to config_agent using (true);

grant insert (id, said_at, words, session, signature) on config.ask to config_hook;
create policy hook_adds on config.ask for insert to config_hook with check (author = session_user);

grant insert (id, task_id, commit_sha, check_name, result, url) on config.evidence to config_agent;
create policy adds_own on config.evidence for insert to config_agent with check (author = session_user);

grant insert (id, kind, context, options, choice, why, can_undo, certainty, ask_id, task_id, replaces, evidence_id, commit_sha)
  on config.decision to config_agent, config_hook;
create policy adds_own on config.decision for insert to config_agent, config_hook with check (author = session_user);

grant insert (slug, commit_sha, ends_at) on config.trial to config_agent;
create policy adds_own on config.trial for insert to config_agent with check (author = session_user);

grant insert (id, kpi, value, cases, trial, variant, measured_at) on config.kpi_reading to config_agent;
create policy adds_own on config.kpi_reading for insert to config_agent with check (author = session_user);

-- A finished task that answers an ask stays: without it the ask would look open again.
grant delete on config.task, config.message to config_cleanup;
create policy old_finished_goes on config.task for delete to config_cleanup
  using (finished_at < now() - interval '90 days' and ask_id is null);
create policy old_read_goes on config.message for delete to config_cleanup
  using (read_at < now() - interval '30 days');

grant execute on function config.my_level() to config_agent, config_hook, config_cleanup;
grant execute on function
  config.task_add(uuid, text, text, text, integer, uuid, timestamptz),
  config.task_answer(uuid, uuid)
  to config_agent, config_hook;
grant execute on function
  config.task_claim(interval, text, uuid),
  config.task_renew(uuid, integer, interval),
  config.task_release(uuid, integer, timestamptz),
  config.task_finish(uuid, integer, text, text),
  config.task_ask(uuid, integer, config.level, text),
  config.message_send(uuid, text, text, uuid, uuid),
  config.message_take(integer, interval),
  config.message_read(uuid, integer),
  config.trial_end(text, text)
  to config_agent;
