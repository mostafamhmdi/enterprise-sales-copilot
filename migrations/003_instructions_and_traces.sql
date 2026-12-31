-- دستورالعمل‌های رفتاری قابل مدیریت توسط مدیر
CREATE TABLE IF NOT EXISTS app.behavioral_instructions (
    id SERIAL PRIMARY KEY,
    code TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    instruction_text TEXT NOT NULL,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);


INSERT INTO app.behavioral_instructions (code, title, instruction_text, is_active)
VALUES (
    'display_toman',
    'نمایش مبالغ به تومان',
    'مبالغ پولی را با تقسیم بر ۱۰ به صورت تومان نمایش بده و واحد تومان را ذکر کن.',
    FALSE
)
ON CONFLICT (code) DO NOTHING;

-- تاریخچه چت چندنوبتی و لاگ مسیر رسیدن به پاسخ
CREATE TABLE IF NOT EXISTS app.chat_turns (
    id SERIAL PRIMARY KEY,
    session_id UUID NOT NULL,
    user_id INT NOT NULL REFERENCES app.users(id),
    user_message TEXT NOT NULL,
    assistant_message TEXT NOT NULL,
    trace JSONB NOT NULL DEFAULT '{}'::jsonb,
    latency_ms INT,
    token_usage JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);