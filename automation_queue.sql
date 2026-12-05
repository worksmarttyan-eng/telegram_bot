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

    select * into order_row
    from automation_orders
    where purchase_request_id = p_purchase_request_id;
    if found then
        return jsonb_build_object('success', true, 'order', row_to_json(order_row));
    end if;

    insert into automation_orders (
        purchase_request_id, employee_id, ad_method, quantity, source_files,
        processing_status, delivery_status
    ) values (
        p_purchase_request_id, p_employee_id, p_ad_method, p_quantity,
        coalesce(p_source_files, '[]'::jsonb), 'waiting_schedule', 'not_sent'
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
