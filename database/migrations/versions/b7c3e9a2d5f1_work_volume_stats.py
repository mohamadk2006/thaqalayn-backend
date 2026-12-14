"""works.volume_count and works.total_content_bytes kept up to date by a trigger

The columns existed but nothing maintained them (on 2026-12-14, 2,320 of 9,118 works had a
wrong count and none had the right size), so the catalogue list summed every published book
on every request instead. A trigger on books now recomputes the affected works' published
volume count and total size; the catalogue reads the columns.

Revision ID: b7c3e9a2d5f1
Revises: f4b8d2e61a93
Create Date: 2026-12-14

"""

from collections.abc import Sequence

from alembic import op

revision: str = "b7c3e9a2d5f1"
down_revision: str | Sequence[str] | None = "f4b8d2e61a93"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("""
        CREATE FUNCTION work_volume_stats_refresh(wid integer) RETURNS void LANGUAGE sql AS $$
            UPDATE works w SET
                volume_count = s.c,
                total_content_bytes = s.b
            FROM (
                SELECT count(*)::integer AS c, coalesce(sum(content_bytes), 0)::bigint AS b
                FROM books WHERE work_id = wid AND is_published
            ) s
            WHERE w.id = wid
              AND (w.volume_count IS DISTINCT FROM s.c OR w.total_content_bytes IS DISTINCT FROM s.b);
        $$;
    """)
    op.execute("""
        CREATE FUNCTION trg_work_volume_stats() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP IN ('UPDATE', 'DELETE') AND OLD.work_id IS NOT NULL THEN
                PERFORM work_volume_stats_refresh(OLD.work_id);
            END IF;
            IF TG_OP IN ('INSERT', 'UPDATE') AND NEW.work_id IS NOT NULL
               AND (TG_OP = 'INSERT' OR NEW.work_id IS DISTINCT FROM OLD.work_id) THEN
                PERFORM work_volume_stats_refresh(NEW.work_id);
            END IF;
            RETURN NULL;
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER work_volume_stats_insdel AFTER INSERT OR DELETE ON books
        FOR EACH ROW EXECUTE FUNCTION trg_work_volume_stats();
    """)
    op.execute("""
        CREATE TRIGGER work_volume_stats_upd AFTER UPDATE ON books
        FOR EACH ROW WHEN (
            OLD.work_id IS DISTINCT FROM NEW.work_id
            OR OLD.is_published IS DISTINCT FROM NEW.is_published
            OR OLD.content_bytes IS DISTINCT FROM NEW.content_bytes
        ) EXECUTE FUNCTION trg_work_volume_stats();
    """)
    # A new work has no volumes until its first book is inserted (the trigger then counts it).
    op.execute("ALTER TABLE works ALTER COLUMN volume_count SET DEFAULT 0")
    # Backfill. A work with no published volume gets 0 (the catalogue hides it).
    op.execute("""
        UPDATE works w SET
            volume_count = coalesce(s.c, 0),
            total_content_bytes = coalesce(s.b, 0)
        FROM works w2
        LEFT JOIN (
            SELECT work_id, count(*)::integer AS c, coalesce(sum(content_bytes), 0)::bigint AS b
            FROM books WHERE is_published GROUP BY work_id
        ) s ON s.work_id = w2.id
        WHERE w.id = w2.id
          AND (w.volume_count IS DISTINCT FROM coalesce(s.c, 0)
               OR w.total_content_bytes IS DISTINCT FROM coalesce(s.b, 0));
    """)


def downgrade() -> None:
    op.execute("ALTER TABLE works ALTER COLUMN volume_count SET DEFAULT 1")
    op.execute("DROP TRIGGER work_volume_stats_upd ON books")
    op.execute("DROP TRIGGER work_volume_stats_insdel ON books")
    op.execute("DROP FUNCTION trg_work_volume_stats()")
    op.execute("DROP FUNCTION work_volume_stats_refresh(integer)")
