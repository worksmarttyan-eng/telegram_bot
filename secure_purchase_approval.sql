create table if not exists public.purchase_requests (
    id uuid primary key,
    employee_id bigint not null references employees(telegram_id),
    employee_name text not null,
    buyer text not null,
    position jsonb not null,
    quantity integer not null check (quantity > 0),
    format text not null default '',
    status text not null default 'pending' check (status in ('pending', 'approved', 'rejected', 'paid')),
    created_at timestamptz not null default now()
);

alter table public.purchase_requests drop constraint if exists purchase_requests_status_check;
alter table public.purchase_requests add constraint purchase_requests_status_check check (status in ('pending', 'approved', 'rejected', 'paid'));

create table if not exists public.purchase_bot_settings (
    key text primary key,
    owner_telegram_id bigint not null
);

insert into public.purchase_bot_settings(key, owner_telegram_id)
values ('owner', 9009121061)
on conflict (key) do update set owner_telegram_id = excluded.owner_telegram_id;

create or replace function public.create_purchase_request(
    p_request_id uuid, p_employee_id bigint, p_employee_name text, p_buyer text,
    p_position jsonb, p_quantity integer, p_format text
) returns jsonb language plpgsql security definer set search_path = public as $$
begin
    insert into purchase_requests(id, employee_id, employee_name, buyer, position, quantity, format)
    values (p_request_id, p_employee_id, p_employee_name, p_buyer, p_position, p_quantity, coalesce(p_format, ''));
    return jsonb_build_object('success', true, 'request_id', p_request_id);
end;
$$;

create or replace function public.claim_purchase_request(p_request_id uuid, p_owner_id bigint)
returns jsonb language plpgsql security definer set search_path = public as $$
declare r purchase_requests; expected_owner bigint;
begin
    select owner_telegram_id into expected_owner from purchase_bot_settings where key = 'owner';
    if p_owner_id is distinct from expected_owner then return jsonb_build_object('success', false, 'message', 'Недоступно.'); end if;
    update purchase_requests set status = 'approved' where id = p_request_id and status = 'pending' returning * into r;
    if not found then return jsonb_build_object('success', false, 'message', 'Заявка уже обработана.'); end if;
    return jsonb_build_object('success', true, 'request', row_to_json(r));
end;
$$;

create or replace function public.reject_purchase_request(p_request_id uuid, p_owner_id bigint)
returns jsonb language plpgsql security definer set search_path = public as $$
declare r purchase_requests; expected_owner bigint;
begin
    select owner_telegram_id into expected_owner from purchase_bot_settings where key = 'owner';
    if p_owner_id is distinct from expected_owner then return jsonb_build_object('success', false, 'message', 'Недоступно.'); end if;
    update purchase_requests set status = 'rejected' where id = p_request_id and status = 'pending' returning * into r;
    if not found then return jsonb_build_object('success', false, 'message', 'Заявка уже обработана.'); end if;
    return jsonb_build_object('success', true, 'employee_id', r.employee_id);
end;
$$;

grant execute on function public.create_purchase_request(uuid,bigint,text,text,jsonb,integer,text) to anon, authenticated, service_role;
grant execute on function public.claim_purchase_request(uuid,bigint) to anon, authenticated, service_role;
grant execute on function public.reject_purchase_request(uuid,bigint) to anon, authenticated, service_role;

create or replace function public.complete_manual_subscription(p_request_id uuid, p_owner_id bigint)
returns jsonb language plpgsql security definer set search_path = public as $$
declare r purchase_requests; expected_owner bigint;
begin
    select owner_telegram_id into expected_owner from purchase_bot_settings where key = 'owner';
    if p_owner_id is distinct from expected_owner then return jsonb_build_object('success', false, 'message', 'Недоступно.'); end if;
    update purchase_requests set status = 'paid' where id = p_request_id and status = 'approved' returning * into r;
    if not found then return jsonb_build_object('success', false, 'message', 'Заявка уже обработана.'); end if;
    insert into purchases(employee_id, title, amount, quantity, comment, status, created_at)
    values (r.employee_id, 'Подписка на софт', 35, 1, 'manual BSC USDT wallet=' || (r.position->>'wallet'), 'completed', now());
    return jsonb_build_object('success', true, 'employee_id', r.employee_id);
end;
$$;
grant execute on function public.complete_manual_subscription(uuid,bigint) to anon, authenticated, service_role;
