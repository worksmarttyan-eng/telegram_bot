-- Automation foundation for the Windows VKAccountsManager worker.
-- Apply only after review; this file intentionally does not change existing purchases.

create table if not exists public.automation_settings (
    id boolean primary key default true check (id),
    timezone text not null default 'Europe/Kyiv',
    processing_start time not null default '15:00',
    processing_end time not null default '23:59:59',
    enabled boolean not null default true,
    red_item_deletion_mode text not null default 'confirm' check (red_item_deletion_mode in ('confirm', 'automatic')),
    updated_at timestamptz not null default now()
);

insert into public.automation_settings (id)
values (true)
on conflict (id) do nothing;

create table if not exists public.automation_task_bindings (
    id uuid primary key default gen_random_uuid(),
    employee_id bigint not null references public.employees(telegram_id) on delete cascade,
    ad_method text not null check (ad_method in ('1.0', '2.0')),
    task_name text,
    task_key text,
    active boolean not null default true,
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now(),
    unique (employee_id, ad_method)
);

create table if not exists public.automation_orders (
    id uuid primary key default gen_random_uuid(),
    purchase_request_id uuid references public.purchase_requests(id) on delete set null,
    employee_id bigint not null references public.employees(telegram_id),
    ad_method text not null check (ad_method in ('1.0', '2.0')),
    quantity integer not null check (quantity > 0),
    source_files jsonb not null default '[]'::jsonb,
    task_binding_id uuid references public.automation_task_bindings(id) on delete set null,
    processing_status text not null default 'waiting_schedule' check (processing_status in (
        'waiting_schedule', 'waiting_program', 'waiting_binding', 'processing', 'completed', 'error', 'needs_review'
    )),
    delivery_status text not null default 'not_sent' check (delivery_status in (
        'not_sent', 'sending', 'sent', 'error'
    )),
    external_order_id text,
    result_files jsonb not null default '[]'::jsonb,
    error_message text,
    created_at timestamptz not null default now(),
    started_at timestamptz,
    completed_at timestamptz,
    delivered_at timestamptz
);

alter table public.automation_orders
    add column if not exists source_files jsonb not null default '[]'::jsonb;

create index if not exists automation_orders_status_idx
    on public.automation_orders (processing_status, created_at);
create index if not exists automation_orders_employee_idx
    on public.automation_orders (employee_id, created_at desc);

-- The bot uses this security-definer function instead of inserting directly
-- with an anon/authenticated table key. It validates the approved purchase
-- without exposing purchase_requests to the bot client.
create or replace function public.enqueue_automation_order(
    p_purchase_request_id uuid,
    p_employee_id bigint,
    p_ad_method text,
    p_quantity integer,
    p_source_files jsonb
) returns jsonb
language plpgsql
security definer
set search_path = public
as $$
declare
    request_row purchase_requests;
    order_row automation_orders;
begin
    select * into request_row
    from purchase_requests
    where id = p_purchase_request_id;

    if not found then
        return jsonb_build_object('success', false, 'message', 'Purchase request was not found');
    end if;
    if request_row.status not in ('approved', 'paid') then
        return jsonb_build_object('success', false, 'message', 'Purchase request is not approved');
    end if;
    if request_row.employee_id <> p_employee_id
       or request_row.quantity <> p_quantity
       or request_row.position->>'ad_method' <> p_ad_method then
        return jsonb_build_object('success', false, 'message', 'Purchase request does not match the automation order');
    end if;
    if jsonb_typeof(coalesce(p_source_files, '[]'::jsonb)) <> 'array'
       or jsonb_array_length(coalesce(p_source_files, '[]'::jsonb)) = 0 then
        return jsonb_build_object('success', false, 'message', 'Для автоматизации не получены исходные файлы заказа');
    end if;

    select * into order_row
    from automation_orders
    where purchase_request_id = p_purchase_request_id;
    if found then
        return jsonb_build_object('success', true, 'order', row_to_json(order_row));
    end if;

    insert into automation_orders (
        purchase_request_id, employee_id, buyer_name, ad_method, quantity, source_files,
        processing_status, delivery_status
    ) values (
        p_purchase_request_id, p_employee_id, request_row.employee_name, p_ad_method, p_quantity,
        coalesce(p_source_files, '[]'::jsonb), 'paid', 'not_sent'
    ) returning * into order_row;

    return jsonb_build_object('success', true, 'order', row_to_json(order_row));
end;
$$;

grant execute on function public.enqueue_automation_order(uuid, bigint, text, integer, jsonb)
    to anon, authenticated, service_role;

create unique index if not exists automation_orders_request_uidx
    on public.automation_orders (purchase_request_id)
    where purchase_request_id is not null;

drop policy if exists automation_orders_insert_approved_request on public.automation_orders;
create policy automation_orders_insert_approved_request
on public.automation_orders
for insert
to anon, authenticated
with check (
    exists (
        select 1
        from public.purchase_requests pr
        where pr.id = purchase_request_id
          and pr.status = 'approved'
          and pr.employee_id = automation_orders.employee_id
          and pr.quantity = automation_orders.quantity
          and pr.position->>'ad_method' = automation_orders.ad_method
    )
);

grant select on public.automation_settings to service_role;
grant select on public.automation_task_bindings to service_role;
grant select on public.automation_orders to service_role;
grant update on public.automation_orders to service_role;

create table if not exists public.automation_events (
    id bigserial primary key,
    order_id uuid references public.automation_orders(id) on delete cascade,
    event_type text not null,
    message text,
    metadata jsonb not null default '{}'::jsonb,
    created_at timestamptz not null default now()
);

-- Extended lifecycle fields. The ALTER statements keep this migration safe to
-- rerun against the database that already contains the first queue version.
alter table public.automation_orders
    add column if not exists buyer_name text,
    add column if not exists attempts integer not null default 0,
    add column if not exists max_attempts integer not null default 3,
    add column if not exists agent_id text,
    add column if not exists last_heartbeat_at timestamptz,
    add column if not exists result_filename text,
    add column if not exists result_content_base64 text,
    add column if not exists delivery_error text,
    add column if not exists delivery_started_at timestamptz,
    add column if not exists admin_notified_at timestamptz;

-- A previous worker version could leave a delivery claim behind after a
-- restart.  Repair only impossible/old claims; never mark a result as sent.
update public.automation_orders
set delivery_status = 'not_sent',
    delivery_started_at = null,
    delivery_error = coalesce(delivery_error, 'Состояние доставки восстановлено после перезапуска бота'),
    admin_notified_at = null
where delivery_status = 'sending'
  and processing_status <> 'waiting_delivery';

update public.automation_orders
set delivery_started_at = coalesce(delivery_started_at, started_at, created_at)
where delivery_status = 'sending'
  and delivery_started_at is null;

alter table public.automation_orders
    drop constraint if exists automation_orders_processing_status_check;
alter table public.automation_orders
    add constraint automation_orders_processing_status_check check (processing_status in (
        'paid', 'waiting_schedule', 'waiting_time', 'waiting_mapping',
        'waiting_program', 'waiting_app', 'waiting_binding', 'processing', 'processed',
        'waiting_delivery', 'completed', 'error', 'needs_review'
    ));

create index if not exists automation_orders_ready_idx
    on public.automation_orders (processing_status, created_at)
    where processing_status in ('paid', 'waiting_schedule', 'waiting_time', 'waiting_mapping', 'waiting_program', 'waiting_app', 'waiting_binding');

create table if not exists public.automation_agents (
    agent_id text primary key,
    hostname text,
    status text not null default 'offline' check (status in ('online', 'busy', 'offline', 'error')),
    app_status text not null default 'unknown' check (app_status in ('available', 'unavailable', 'unknown')),
    schedule_allowed boolean not null default false,
    current_order_id uuid references public.automation_orders(id) on delete set null,
    last_error text,
    last_seen_at timestamptz not null default now(),
    updated_at timestamptz not null default now()
);

create index if not exists automation_agents_seen_idx
    on public.automation_agents (last_seen_at desc);

grant select on public.automation_agents to service_role;
grant insert, update on public.automation_agents to service_role;

-- Every state transition becomes an auditable event. Payloads deliberately do
-- not include account data, passwords, cookies, tokens, or source file text.
create or replace function public.log_automation_order_event()
returns trigger
language plpgsql
security definer
set search_path = public
as $$
begin
    if tg_op = 'INSERT' then
        insert into automation_events(order_id, event_type, message, metadata)
        values (
            NEW.id,
            'created',
            NEW.processing_status,
            jsonb_build_object(
                'processing_status', NEW.processing_status,
                'delivery_status', NEW.delivery_status,
                'attempts', NEW.attempts
            )
        );
    elsif NEW.processing_status is distinct from OLD.processing_status
       or NEW.delivery_status is distinct from OLD.delivery_status then
        insert into automation_events(order_id, event_type, message, metadata)
        values (
            NEW.id,
            'status_changed',
            concat_ws(' -> ', OLD.processing_status, NEW.processing_status),
            jsonb_build_object(
                'processing_status', NEW.processing_status,
                'delivery_status', NEW.delivery_status,
                'attempts', NEW.attempts
            )
        );
    end if;
    return NEW;
end;
$$;

drop trigger if exists automation_order_event_trigger on public.automation_orders;
create trigger automation_order_event_trigger
after insert or update of processing_status, delivery_status, attempts on public.automation_orders
for each row execute function public.log_automation_order_event();

-- Management RPCs validate the owner inside the database instead of exposing
-- direct table writes to Telegram users.
create or replace function public.automation_admin_snapshot(p_owner_id bigint)
returns jsonb
language plpgsql
security definer
set search_path = public
as $$
declare expected_owner bigint; result jsonb;
begin
    select owner_telegram_id into expected_owner from purchase_bot_settings where key = 'owner';
    if p_owner_id is distinct from expected_owner then
        return jsonb_build_object('success', false, 'message', 'Недоступно.');
    end if;
    select jsonb_build_object(
        'success', true,
        'settings', (select to_jsonb(s) from automation_settings s where id = true),
        'queue', coalesce((select jsonb_agg(to_jsonb(q) order by q.created_at)
                           from (select id, employee_id, ad_method, quantity, processing_status,
                                        delivery_status, attempts, error_message, created_at
                                 from automation_orders
                                 where processing_status in (
                                           'paid', 'waiting_schedule', 'waiting_time',
                                           'waiting_mapping', 'waiting_program', 'waiting_app',
                                           'waiting_binding', 'processing', 'waiting_delivery', 'error'
                                       )
                                    or delivery_status in ('not_sent', 'sending', 'error')
                                 order by created_at asc limit 100) q), '[]'::jsonb),
        'bindings', coalesce((select jsonb_agg(to_jsonb(b) order by b.employee_id, b.ad_method)
                              from (select employee_id, ad_method, task_name, task_key, active, updated_at
                                    from automation_task_bindings order by employee_id, ad_method) b), '[]'::jsonb),
        'agents', coalesce((select jsonb_agg(to_jsonb(a) order by a.last_seen_at desc)
                            from (select agent_id, hostname, status, app_status, schedule_allowed,
                                         current_order_id, last_error, last_seen_at
                                  from automation_agents order by last_seen_at desc) a), '[]'::jsonb),
        'statistics', (select jsonb_build_object(
            'total', count(*),
            'completed', count(*) filter (where processing_status = 'completed' and delivery_status = 'sent'),
            'waiting', count(*) filter (where processing_status in ('paid', 'waiting_schedule', 'waiting_time', 'waiting_mapping', 'waiting_program', 'waiting_app', 'waiting_binding')),
            'processing', count(*) filter (where processing_status = 'processing'),
            'errors', count(*) filter (where processing_status in ('error', 'needs_review')),
            'sent', count(*) filter (where delivery_status = 'sent')
        ) from automation_orders)
    ) into result;
    return result;
end;
$$;

create or replace function public.set_automation_settings(
    p_owner_id bigint, p_enabled boolean default null, p_processing_start time default null,
    p_processing_end time default null, p_red_item_deletion_mode text default null
) returns jsonb
language plpgsql security definer set search_path = public as $$
declare expected_owner bigint; settings_row automation_settings;
begin
    select owner_telegram_id into expected_owner from purchase_bot_settings where key = 'owner';
    if p_owner_id is distinct from expected_owner then
        return jsonb_build_object('success', false, 'message', 'Недоступно.');
    end if;
    if p_red_item_deletion_mode is not null and p_red_item_deletion_mode not in ('confirm', 'automatic') then
        return jsonb_build_object('success', false, 'message', 'Некорректный режим удаления красных строк.');
    end if;
    update automation_settings set
        enabled = coalesce(p_enabled, enabled),
        processing_start = coalesce(p_processing_start, processing_start),
        processing_end = coalesce(p_processing_end, processing_end),
        red_item_deletion_mode = coalesce(p_red_item_deletion_mode, red_item_deletion_mode),
        updated_at = now()
    where id = true
    returning * into settings_row;
    return jsonb_build_object('success', true, 'settings', row_to_json(settings_row));
end;
$$;

create or replace function public.upsert_automation_binding(
    p_owner_id bigint, p_employee_id bigint, p_ad_method text,
    p_task_name text, p_task_key text default null, p_active boolean default true
) returns jsonb
language plpgsql security definer set search_path = public as $$
declare expected_owner bigint; binding_row automation_task_bindings;
begin
    select owner_telegram_id into expected_owner from purchase_bot_settings where key = 'owner';
    if p_owner_id is distinct from expected_owner then
        return jsonb_build_object('success', false, 'message', 'Недоступно.');
    end if;
    if p_ad_method not in ('1.0', '2.0') or nullif(trim(p_task_name), '') is null then
        return jsonb_build_object('success', false, 'message', 'Укажите метод 1.0/2.0 и название задания.');
    end if;
    insert into automation_task_bindings(employee_id, ad_method, task_name, task_key, active)
    values (p_employee_id, p_ad_method, trim(p_task_name), nullif(trim(p_task_key), ''), coalesce(p_active, true))
    on conflict (employee_id, ad_method) do update set
        task_name = excluded.task_name, task_key = excluded.task_key,
        active = excluded.active, updated_at = now()
    returning * into binding_row;
    return jsonb_build_object('success', true, 'binding', row_to_json(binding_row));
end;
$$;

create or replace function public.delete_automation_binding(
    p_owner_id bigint, p_employee_id bigint, p_ad_method text
) returns jsonb
language plpgsql security definer set search_path = public as $$
declare expected_owner bigint;
begin
    select owner_telegram_id into expected_owner from purchase_bot_settings where key = 'owner';
    if p_owner_id is distinct from expected_owner then
        return jsonb_build_object('success', false, 'message', 'Недоступно.');
    end if;
    update automation_task_bindings set active = false, updated_at = now()
    where employee_id = p_employee_id and ad_method = p_ad_method;
    return jsonb_build_object('success', true);
end;
$$;

grant execute on function public.automation_admin_snapshot(bigint) to anon, authenticated, service_role;
grant execute on function public.set_automation_settings(bigint, boolean, time, time, text) to anon, authenticated, service_role;
grant execute on function public.upsert_automation_binding(bigint, bigint, text, text, text, boolean) to anon, authenticated, service_role;
grant execute on function public.delete_automation_binding(bigint, bigint, text) to anon, authenticated, service_role;

create or replace function public.mark_purchase_request_paid(p_request_id uuid)
returns jsonb
language plpgsql security definer set search_path = public as $$
declare updated_id uuid;
begin
    update purchase_requests
    set status = 'paid'
    where id = p_request_id and status in ('approved', 'paid')
    returning id into updated_id;
    if updated_id is null then
        return jsonb_build_object('success', false, 'message', 'Заявка не найдена или уже имеет другой статус.');
    end if;
    return jsonb_build_object('success', true, 'request_id', updated_id);
end;
$$;

grant execute on function public.mark_purchase_request_paid(uuid) to anon, authenticated, service_role;

create or replace function public.attach_automation_external_order(
    p_purchase_request_id uuid, p_external_order_id text
) returns jsonb
language plpgsql security definer set search_path = public as $$
declare updated_id uuid;
begin
    update automation_orders
    set external_order_id = nullif(trim(p_external_order_id), '')
    where purchase_request_id = p_purchase_request_id
    returning id into updated_id;
    if updated_id is null then
        return jsonb_build_object('success', false, 'message', 'Заказ автоматизации не найден.');
    end if;
    return jsonb_build_object('success', true, 'automation_order_id', updated_id);
end;
$$;

grant execute on function public.attach_automation_external_order(uuid, text) to anon, authenticated, service_role;

-- Owner-only test order for checking the complete MQ19 worker path without a
-- purchase, balance charge, or direct INSERT permission on automation_orders.
create or replace function public.create_automation_test_order(
    p_owner_id bigint,
    p_employee_id bigint,
    p_ad_method text,
    p_external_order_id text,
    p_source_files jsonb
) returns jsonb
language plpgsql
security definer
set search_path = public
as $$
declare
    expected_owner bigint;
    order_row automation_orders;
begin
    select owner_telegram_id into expected_owner
    from purchase_bot_settings
    where key = 'owner';

    if p_owner_id is distinct from expected_owner then
        return jsonb_build_object('success', false, 'message', 'Недоступно.');
    end if;
    if p_ad_method not in ('1.0', '2.0') then
        return jsonb_build_object('success', false, 'message', 'Некорректный метод теста.');
    end if;
    if not exists (
        select 1
        from automation_task_bindings
        where employee_id = p_employee_id
          and ad_method = p_ad_method
          and active
    ) then
        return jsonb_build_object('success', false, 'message', 'Для MQ19 не найдена активная привязка задания.');
    end if;
    if nullif(trim(p_external_order_id), '') is null then
        return jsonb_build_object('success', false, 'message', 'Не указан идентификатор тестового заказа.');
    end if;
    if jsonb_typeof(coalesce(p_source_files, '[]'::jsonb)) <> 'array'
       or jsonb_array_length(coalesce(p_source_files, '[]'::jsonb)) <> 1 then
        return jsonb_build_object('success', false, 'message', 'Для теста нужен ровно один исходный файл.');
    end if;

    insert into automation_orders (
        employee_id, buyer_name, ad_method, quantity, source_files,
        processing_status, delivery_status, external_order_id
    ) values (
        p_employee_id, 'Тест воркера MQ19', p_ad_method, 1, p_source_files,
        'paid', 'not_sent', trim(p_external_order_id)
    ) returning * into order_row;

    return jsonb_build_object('success', true, 'order', row_to_json(order_row));
end;
$$;

grant execute on function public.create_automation_test_order(bigint, bigint, text, text, jsonb)
    to anon, authenticated, service_role;

-- Existing employees from the bot, matched to the confirmed task names.
insert into public.automation_task_bindings (employee_id, ad_method, task_name, task_key)
values
    (7894084834, '1.0', 'Марина M3 1', 'marina_m3_1'),
    (7894084834, '2.0', 'M3 Марина', 'm3_marina'),
    (8689272146, '1.0', 'MQ19 Макс 1', 'mq19_max_1'),
    (8689272146, '2.0', 'MQ19 Макс', 'mq19_max'),
    (8688694543, '2.0', 'MQ49 Софія', 'mq49_sofia'),
    (8615620663, '1.0', 'MQ26 Аня 1', 'mq26_anya_1'),
    (8615620663, '2.0', 'MQ26 Аня 2', 'mq26_anya_2'),
    (7630033051, '1.0', 'MQ29 Катя 1', 'mq29_katya_1'),
    (7630033051, '2.0', 'MQ29 Катя', 'mq29_katya'),
    (5274895143, '1.0', 'Сергій MQ31 1', 'serhii_mq31_1'),
    (5274895143, '2.0', 'MQ31 Сергій', 'mq31_serhii')
on conflict (employee_id, ad_method) do update set
    task_name = excluded.task_name,
    task_key = excluded.task_key,
    updated_at = now();
