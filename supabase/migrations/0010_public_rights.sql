-- A new table or function in `public` starts closed. Supabase gives its public roles rights on everything that is made there, so one table put
-- there by mistake would be readable with the public key. This config makes nothing in `public`; what a person makes there needs its own grant.
do $$
declare v_role text; v_kind text;
begin
  foreach v_role in array array['anon', 'authenticated', 'service_role'] loop
    if exists (select from pg_catalog.pg_roles r where r.rolname = v_role) then
      foreach v_kind in array array['tables', 'sequences', 'functions'] loop
        execute format('alter default privileges in schema public revoke all on %s from %I', v_kind, v_role);
      end loop;
    end if;
  end loop;
  execute 'alter default privileges in schema public revoke execute on functions from public';
end $$;
