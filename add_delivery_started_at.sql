-- Safe migration for automation result delivery tracking.
-- Rerunnable and does not modify existing orders.

alter table public.automation_orders
    add column if not exists delivery_started_at timestamptz;

comment on column public.automation_orders.delivery_started_at is
    'Time of the temporary delivery claim before sending the result to Telegram';
