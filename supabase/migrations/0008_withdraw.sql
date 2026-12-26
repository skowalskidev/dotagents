-- A question that was settled elsewhere is taken back by the login that put the task in. Nothing is written in the human's name:
-- an answer needs a decision, and a decision needs the human's own words on that very question.

create function config.task_withdraw(p_id uuid, p_outcome text) returns boolean
language plpgsql security definer set search_path = '' as $$
begin
  perform config.caller_level();
  if exists (select from config.task t where t.id = p_id and t.created_by = session_user and t.status = 'dropped' and t.outcome = p_outcome) then
    return false;
  end if;
  update config.task t set status = 'dropped', outcome = p_outcome, needs_level = null, question = null,
    finished_at = clock_timestamp(), updated_at = clock_timestamp()
    where t.id = p_id and t.created_by = session_user and t.status = 'waiting' and p_outcome <> '';
  if not found then
    raise exception 'task % is no waiting question of yours', p_id using errcode = 'CF002';
  end if;
  return true;
end $$;
comment on function config.task_withdraw(uuid, text) is
  'Takes back a question you put in, because it was settled elsewhere; the outcome says where. It records no answer. False when it was taken back already.';

revoke execute on function config.task_withdraw(uuid, text) from public;
grant execute on function config.task_withdraw(uuid, text) to config_agent, config_hook;
