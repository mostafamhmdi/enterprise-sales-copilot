-- ساخت کاربر محدود برای اجرای برنامه
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_user') THEN
        CREATE ROLE app_user LOGIN PASSWORD 'app_user_local_pass';
    END IF;
END
$$;

GRANT CONNECT ON DATABASE erp TO app_user;

-- دسترسی به شِمای source: فقط خواندن (هیچ تغییری ممکن نیست)
GRANT USAGE ON SCHEMA source TO app_user;
GRANT SELECT ON ALL TABLES IN SCHEMA source TO app_user;

-- دسترسی به شِمای app: خواندن، درج و ویرایش (بدون حق DELETE)
GRANT USAGE ON SCHEMA app TO app_user;
GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA app TO app_user;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA app TO app_user;