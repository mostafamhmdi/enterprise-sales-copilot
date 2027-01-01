from app.db.session import get_conn


def get_active_instructions() -> list[dict]:
    """خواندن دستورالعمل‌های رفتاری فعال برای تزریق به System Prompt."""
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT id, code, title, instruction_text
            FROM app.behavioral_instructions
            WHERE is_active = TRUE
            ORDER BY id ASC;
            """
        ).fetchall()
    return [dict(r) for r in rows]


def list_instructions() -> list[dict]:
    """لیست همه دستورالعمل‌ها (فعال و غیرفعال) برای پنل مدیریت."""
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT id, code, title, instruction_text, is_active, updated_at
            FROM app.behavioral_instructions
            ORDER BY id ASC;
            """
        ).fetchall()
    return [
        {
            **r,
            "updated_at": r["updated_at"].isoformat(),
        }
        for r in rows
    ]


def upsert_instruction(
    code: str,
    title: str,
    instruction_text: str,
    is_active: bool = True,
) -> dict:
    """ایجاد یا ویرایش یک دستورالعمل رفتاری توسط مدیر."""
    with get_conn() as conn:
        with conn.transaction():
            row = conn.execute(
                """
                INSERT INTO app.behavioral_instructions (code, title, instruction_text, is_active)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (code) DO UPDATE
                SET title = EXCLUDED.title,
                    instruction_text = EXCLUDED.instruction_text,
                    is_active = EXCLUDED.is_active,
                    updated_at = NOW()
                RETURNING id, code, title, instruction_text, is_active, updated_at;
                """,
                (code.strip(), title.strip(), instruction_text.strip(), is_active),
            ).fetchone()
    return {**row, "updated_at": row["updated_at"].isoformat()}


def set_instruction_active(code: str, is_active: bool) -> dict | None:
    """فعال یا غیرفعال کردن سریع یک دستورالعمل (مثلاً display_toman)."""
    with get_conn() as conn:
        with conn.transaction():
            row = conn.execute(
                """
                UPDATE app.behavioral_instructions
                SET is_active = %s, updated_at = NOW()
                WHERE code = %s
                RETURNING id, code, title, instruction_text, is_active, updated_at;
                """,
                (is_active, code.strip()),
            ).fetchone()
    if row is None:
        return None
    return {**row, "updated_at": row["updated_at"].isoformat()}