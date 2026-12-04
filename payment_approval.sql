create table if not exists purchase_requests (
    id uuid primary key,
    employee_id bigint not null references employees(telegram_id),
    employee_name text not null,
    buyer text not null,
    position jsonb not null,
    quantity integer not null check (quantity > 0),
    format text not null default '',
    status text not null default 'pending' check (status in ('pending', 'approved', 'rejected')),
    created_at timestamptz not null default now()
);

create or replace function claim_purchase_request(p_request_id uuid)
returns jsonb language plpgsql security definer set search_path = public as $$
declare r purchase_requests;
begin
    update purchase_requests set status = 'approved' where id = p_request_id and status = 'pending' returning * into r;
    if not found then return jsonb_build_object('success', false, 'message', 'Заявка уже обработана.'); end if;
    return jsonb_build_object('success', true, 'request', row_to_json(r));
end;
$$;

create or replace function reject_purchase_request(p_request_id uuid)
returns jsonb language plpgsql security definer set search_path = public as $$
declare r purchase_requests;
begin
    update purchase_requests set status = 'rejected' where id = p_request_id and status = 'pending' returning * into r;
    if not found then return jsonb_build_object('success', false, 'message', 'Заявка уже обработана.'); end if;
    return jsonb_build_object('success', true, 'employee_id', r.employee_id);
end;
$$;
