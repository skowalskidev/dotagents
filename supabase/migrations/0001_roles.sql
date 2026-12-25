-- Schema, the three groups and the list of logins. One database per profile; nothing in here names a real one.
-- Every later file is new: a file that has landed is never edited (bin/config_schema.py check).
create schema config;
comment on schema config is 'The agent config''s shared records. Not exposed through a public API.';

-- Groups are cluster-wide, so a rebuild of a second database on the same server finds them there already.
do $$
declare g text;
begin
  foreach g in array array['config_agent', 'config_hook', 'config_cleanup'] loop
    if not exists (select from pg_catalog.pg_roles where rolname = g) then
      execute format('create role %I nologin', g);
    end if;
  end loop;
end $$;

create type config.level as enum ('worker', 'lead', 'orchestrator', 'human');
comment on type config.level is 'Who may decide, lowest first. A higher level can overturn a lower one.';

create table config.agent (
  login      text primary key check (login ~ '^[a-z][a-z0-9_]{2,40}$'),
  member_of  text not null check (member_of in ('config_agent', 'config_hook', 'config_cleanup')),
  level      config.level not null,
  created_at timestamptz not null default now(),
  retired_at timestamptz,
  constraint only_the_hook_speaks_for_the_human check ((level = 'human') = (member_of = 'config_hook'))
);
comment on table config.agent is 'One row per database login. Each agent has its own, so the database knows who writes.';

-- session_user is the login itself: it stays the same inside a security definer function and after set role.
create function config.my_level() returns config.level
language sql stable security definer set search_path = '' as $$
  select level from config.agent where login = session_user and retired_at is null
$$;
comment on function config.my_level() is 'The caller''s level; null for a login that is not listed or is retired.';

create function config.agent_logins() returns setof text
language plpgsql set search_path = '' as $$
declare a config.agent;
begin
  for a in select * from config.agent g where g.retired_at is null
           and not exists (select from pg_catalog.pg_roles r where r.rolname = g.login) order by g.login loop
    execute format('create role %I login', a.login);
    execute format('grant %I to %I', a.member_of, a.login);
    execute format('alter role %I set statement_timeout = %L', a.login, '10s');
    execute format('alter role %I set idle_in_transaction_session_timeout = %L', a.login, '10s');
    return next a.login;
  end loop;
end $$;
comment on function config.agent_logins() is
  'Owner only. Makes each listed login this server lacks, as after a restore, and names it. No password: the human sets it at a hidden prompt (psql \password).';

create function config.agent_add(p_login text, p_member_of text, p_level config.level) returns void
language plpgsql set search_path = '' as $$
begin
  if exists (select from pg_catalog.pg_roles where rolname = p_login) then
    raise exception 'login % is already on this server', p_login using errcode = 'CF004';
  end if;
  insert into config.agent (login, member_of, level) values (p_login, p_member_of, p_level);
  perform config.agent_logins();
end $$;
comment on function config.agent_add(text, text, config.level) is 'Owner only. Lists a new login and makes it, without a password.';

create function config.agent_retire(p_login text) returns void
language plpgsql set search_path = '' as $$
begin
  update config.agent set retired_at = clock_timestamp() where login = p_login and retired_at is null;
  if not found then
    raise exception 'no active login %', p_login using errcode = 'CF002';
  end if;
  execute format('alter role %I nologin', p_login);
end $$;
comment on function config.agent_retire(text) is
  'Owner only. Stops a login; its rows stay, and its claimed tasks come free when their lease runs out.';
