-- جدول پیش‌فاکتورهای ثبت‌شده
CREATE TABLE IF NOT EXISTS app.proformas (
    id SERIAL PRIMARY KEY,
    customer_id INT NOT NULL REFERENCES source.customers(id),
    service_id INT NOT NULL REFERENCES source.services(id),
    qty INT NOT NULL CHECK (qty > 0),
    unit_rial BIGINT NOT NULL CHECK (unit_rial > 0),
    discount_pct INT NOT NULL DEFAULT 0 CHECK (discount_pct BETWEEN 0 AND 100),
    gross_rial BIGINT NOT NULL,
    net_rial BIGINT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'cancelled')),
    idempotency_key UUID NOT NULL UNIQUE,
    created_by INT NOT NULL REFERENCES app.users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    cancelled_by INT REFERENCES app.users(id),
    cancelled_at TIMESTAMPTZ,
    cancel_reason TEXT
);

-- جدول درخواست‌های منتظر تأیید صریح کاربر
CREATE TABLE IF NOT EXISTS app.pending_actions (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    session_id UUID NOT NULL,
    user_id INT NOT NULL REFERENCES app.users(id),
    action_type TEXT NOT NULL CHECK (action_type IN ('create_proforma', 'cancel_proforma')),
    payload JSONB NOT NULL,
    snapshot_unit_rial BIGINT,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (
        status IN ('pending', 'executed', 'superseded', 'expired', 'failed')
    ),
    result_proforma_id INT REFERENCES app.proformas(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);