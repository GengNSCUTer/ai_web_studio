"""转存仍有效的旧工作副本，收口统一协议和二进制版本。"""

from hashlib import sha256

import sqlalchemy as sa
from alembic import op
from sqlalchemy.orm import Session

revision = "20261203_03"
down_revision = "20261203_02"


def upgrade():
    bind = op.get_bind()
    if bind.scalar(sa.text("""SELECT EXISTS (SELECT 1 FROM sandbox_jobs
        WHERE status = 'running' AND (plan_json::jsonb -> 'unified_execution') IS DISTINCT FROM 'true'::jsonb)""")):
        raise RuntimeError("旧沙箱命令仍在运行，请使用旧 Worker 收口后重试迁移。")
    bind.execute(sa.text("""UPDATE sandbox_jobs SET plan_json = (plan_json::jsonb - 'unified_execution')::text
        WHERE plan_json::jsonb ? 'unified_execution'"""))
    bind.execute(sa.text("""DELETE FROM sandbox_workspace_files AS f USING sandbox_sessions AS s
        WHERE f.session_id = s.id AND f.storage_key IS NULL AND (s.revoked_at IS NOT NULL OR s.expires_at <= now())"""))
    pending = bind.execute(sa.text("""SELECT f.session_id, f.path, s.user_id FROM sandbox_workspace_files AS f
        JOIN sandbox_sessions AS s ON s.id = f.session_id WHERE f.storage_key IS NULL""")).all()
    if pending:
        from app.core.config import settings
        from app.services.workspace_artifact_delivery import publish_private_file

        for session_id, path, user_id in pending:
            values = {"session_id": session_id, "path": path}
            data, digest = bind.execute(sa.text("""SELECT data, digest FROM sandbox_workspace_files
                WHERE session_id = :session_id AND path = :path"""), values).one()
            if data is None or sha256(data).hexdigest() != digest:
                raise RuntimeError("旧沙箱工作副本校验失败，数据库未切换。")
            with Session(bind=bind) as db:
                key = publish_private_file(db, settings.upload_dir, ("_sandbox_workspace", user_id, session_id),
                                           "content.bin", bytes(data))
                db.commit()
            bind.execute(sa.text("""UPDATE sandbox_workspace_files SET storage_key = :key, size_bytes = :size
                WHERE session_id = :session_id AND path = :path"""), {**values, "key": key, "size": len(data)})
    op.alter_column("sandbox_workspace_files", "storage_key", nullable=False)
    op.alter_column("sandbox_workspace_files", "size_bytes", nullable=False)
    op.drop_column("sandbox_workspace_files", "data")

    op.add_column("file_revisions", sa.Column("binary_storage_key", sa.Text()))
    op.add_column("file_revisions", sa.Column("binary_size", sa.Integer()))
    op.create_index("ix_file_revisions_binary_storage_key", "file_revisions", ["binary_storage_key"])
    op.add_column("patch_drafts", sa.Column("restore_revision_id", sa.String(36)))
    op.execute("""CREATE FUNCTION aiws_graph.retire_binary_revision() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN
        IF OLD.binary_storage_key IS NOT NULL THEN
            INSERT INTO aiws_graph.export_cleanup(storage_key, available_at)
            VALUES (OLD.binary_storage_key, now()+interval '5 minutes') ON CONFLICT DO NOTHING;
        END IF;
        RETURN NULL;
    END $$""")
    op.execute("""CREATE TRIGGER retire_binary_revision AFTER DELETE ON file_revisions
        FOR EACH ROW EXECUTE FUNCTION aiws_graph.retire_binary_revision()""")


def downgrade():
    raise RuntimeError("沙箱快照正文已转存并移除旧列，请从升级前备份恢复。")
