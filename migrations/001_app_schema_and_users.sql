CREATE SCHEMA IF NOT EXISTS app;

CREATE TABLE IF NOT EXISTS app.schema_migrations (
    filename TEXT PRIMARY KEY,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS app.users (
    id INT PRIMARY KEY,
    username TEXT NOT NULL UNIQUE,
    password TEXT NOT NULL,
    full_name TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('admin', 'sales_rep', 'analyst')),
    branch TEXT
);

INSERT INTO app.users (id, username, password, full_name, role, branch)
VALUES
    (1, 'sales_tehran',   'sales123',   'کارشناس فروش تهران',  'sales_rep', 'تهران'),
    (2, 'analyst_tehran', 'analyst123', 'تحلیلگر تهران',       'analyst',   'تهران'),
    (3, 'sales_isfahan',  'isfahan123', 'کارشناس فروش اصفهان', 'sales_rep', 'اصفهان'),
    (4, 'admin',          'admin123',   'مدیر سیستم',           'admin',     NULL)
ON CONFLICT (id) DO NOTHING;