-- A message to a role, not to a terminal: any machine writes it here, and it waits until whoever holds the role has it. The other rows are
-- copies of messages that went straight to a terminal.

set local lock_timeout = '5s';
alter table config.message alter column to_agent drop not null, add column role text check (role <> ''), add column sender text,
  add constraint message_for_somebody check (to_agent is not null or (role is not null and sender is not null));
comment on column config.message.role is 'Who it is for: an area, `config`, `orchestrator` or `reviewer`. read_at says when its holder got it; until then it waits.';
comment on column config.message.sender is 'The terminal and the machine that wrote a message to a role.';
create index message_for_role on config.message (created_at) where role is not null and read_at is null;

create function config.role_message(p_id uuid, p_role text, p_sender text, p_body text, p_at timestamptz, p_read_at timestamptz default null) returns void
language plpgsql security definer set search_path = '' as $$
begin
  perform config.caller_level();
  insert into config.message as m (id, role, sender, body, created_at, read_at) values (p_id, p_role, p_sender, p_body, p_at, p_read_at)
    on conflict (id) do update set read_at = coalesce(m.read_at, excluded.read_at) where m.role is not null;
end $$;
comment on function config.role_message(uuid, text, text, text, timestamptz, timestamptz) is
  'Stores a message to a role once; with p_read_at its holder has it. The same call again changes nothing.';
revoke execute on function config.role_message(uuid, text, text, text, timestamptz, timestamptz) from public;
grant execute on function config.role_message(uuid, text, text, text, timestamptz, timestamptz) to config_agent;
