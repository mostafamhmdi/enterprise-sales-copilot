from pathlib import Path

import psycopg

from app.config import get_settings

MIGRATIONS_DIR = Path(__file__).resolve().parents[3] / "migrations"


def run_migrations() -> list[str]:
    settings = get_settings()
    applied_now: list[str] = []

    with psycopg.connect(settings.database_admin_url) as conn:
        with conn.transaction():
            conn.execute("CREATE SCHEMA IF NOT EXISTS app;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS app.schema_migrations (
                    filename TEXT PRIMARY KEY,
                    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                """
            )

        rows = conn.execute("SELECT filename FROM app.schema_migrations;").fetchall()
        already_applied = {row[0] for row in rows}

        for sql_file in sorted(MIGRATIONS_DIR.glob("*.sql")):
            if sql_file.name in already_applied:
                print(f"[SKIP] {sql_file.name}")
                continue

            sql_text = sql_file.read_text(encoding="utf-8")
            print(f"[APPLY] {sql_file.name} ...")
            with conn.transaction():
                conn.execute(sql_text)
                conn.execute(
                    "INSERT INTO app.schema_migrations (filename) VALUES (%s);",
                    (sql_file.name,),
                )
            applied_now.append(sql_file.name)
            print(f"[OK] {sql_file.name}")

    return applied_now


if __name__ == "__main__":
    applied = run_migrations()
    print(f"Done. Newly applied: {len(applied)}")