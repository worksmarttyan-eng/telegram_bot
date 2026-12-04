-- Run once in the Supabase SQL editor.
-- The row lock on purchase_weekly_usage makes reservations atomic across bot instances.
alter table purchases add column if not exists quantity integer not null default 1;

create table if not exists purchase_weekly_usage (
    employee_id bigint not null references employees(telegram_id),
    week_start date not null,
    used_quantity integer not null default 0 check (used_quantity >= 0),
    reserved_quantity integer not null default 0 check (reserved_quantity >= 0),
    primary key (employee_id, week_start)
);

create table if not exists purchase_limit_reservations (
    id uuid primary key,
    employee_id bigint not null references employees(telegram_id),
    week_start date not null,
    quantity integer not null check (quantity > 0),
    status text not null default 'reserved' check (status in ('reserved', 'completed', 'released')),
    created_at timestamptz not null default now()
);

create or replace function reserve_purchase_limit(p_employee_id bigint, p_quantity integer, p_week_start date, p_limit integer default 20)
returns jsonb language plpgsql security definer set search_path = public as $$
declare
    usage_row purchase_weekly_usage;
    reservation_id uuid := gen_random_uuid();
    remaining integer;
begin
    if p_quantity < 1 or p_quantity > p_limit then
        return jsonb_build_object('success', false, 'message', format('За одну покупку можно заказать от 1 до %s шт.', p_limit));
    end if;
    insert into purchase_weekly_usage(employee_id, week_start) values (p_employee_id, p_week_start)
        on conflict (employee_id, week_start) do nothing;
    select * into usage_row from purchase_weekly_usage where employee_id = p_employee_id and week_start = p_week_start for update;
    if usage_row.used_quantity + usage_row.reserved_quantity + p_quantity > p_limit then
        return jsonb_build_object('success', false, 'message', format('Недельный лимит — %s шт. Уже использовано или зарезервировано: %s шт.', p_limit, usage_row.used_quantity + usage_row.reserved_quantity));
    end if;
    update purchase_weekly_usage set reserved_quantity = reserved_quantity + p_quantity
        where employee_id = p_employee_id and week_start = p_week_start;
    insert into purchase_limit_reservations(id, employee_id, week_start, quantity) values (reservation_id, p_employee_id, p_week_start, p_quantity);
    remaining := p_limit - usage_row.used_quantity - usage_row.reserved_quantity - p_quantity;
    return jsonb_build_object('success', true, 'reservation_id', reservation_id, 'remaining', remaining);
end;
$$;

create or replace function release_purchase_limit(p_reservation_id uuid)
returns void language plpgsql security definer set search_path = public as $$
declare r purchase_limit_reservations;
begin
    select * into r from purchase_limit_reservations where id = p_reservation_id for update;
    if not found or r.status <> 'reserved' then return; end if;
    update purchase_weekly_usage set reserved_quantity = reserved_quantity - r.quantity
        where employee_id = r.employee_id and week_start = r.week_start;
    update purchase_limit_reservations set status = 'released' where id = r.id;
end;
$$;

create or replace function complete_purchase(p_reservation_id uuid, p_employee_id bigint, p_title text, p_amount numeric, p_comment text, p_status text, p_created_at timestamptz)
returns jsonb language plpgsql security definer set search_path = public as $$
declare r purchase_limit_reservations; purchase_id bigint;
begin
    select * into r from purchase_limit_reservations where id = p_reservation_id for update;
    if not found or r.status <> 'reserved' or r.employee_id <> p_employee_id then raise exception 'Invalid purchase reservation'; end if;
    insert into purchases(employee_id, title, amount, quantity, comment, status, created_at)
        values (p_employee_id, p_title, p_amount, r.quantity, p_comment, p_status, p_created_at) returning id into purchase_id;
    update purchase_weekly_usage set reserved_quantity = reserved_quantity - r.quantity, used_quantity = used_quantity + r.quantity
        where employee_id = r.employee_id and week_start = r.week_start;
    update purchase_limit_reservations set status = 'completed' where id = r.id;
    return jsonb_build_object('success', true, 'purchase_id', purchase_id);
end;
$$;
