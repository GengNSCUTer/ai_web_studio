"""盘点升级前遗留的私有聊天文件。--apply 只登记待回收路径。"""

import argparse
from itertools import chain
import json
from pathlib import Path
import time

from sqlalchemy import text

from app.core.config import settings
from app.core.database import SessionLocal
from app.services.workspace_artifact_delivery import private_export_path


def scan(db, root, *, cutoff, apply=False):
    matched = queued = 0
    for directory in root.glob("*/chat_exports/*"):
        try:
            if directory.resolve() != directory or not directory.is_dir():
                continue
        except (OSError, RuntimeError):
            continue
        for path in chain(directory.glob("artifact-*"), directory.glob(".artifact.*")):
            key = path.relative_to(root).as_posix()
            try:
                if (private_export_path(root, key, legacy_temp=path.name.startswith(".artifact.")).stat().st_mtime >= cutoff
                        or not path.is_file()):
                    continue
            except (OSError, RuntimeError, ValueError):
                continue
            user_id, _, chat_id, _ = path.relative_to(root).parts
            params = {"owner": chat_id, "key": key, "lower": f"agent-results.{user_id}.",
                      "upper": f"agent-results.{user_id}/"}
            already_tracked = db.scalar(text("""SELECT EXISTS (
                SELECT 1 FROM aiws_graph.store WHERE prefix COLLATE "C">=:lower AND prefix COLLATE "C"<:upper
                AND value->>'kind'='rendered_file' AND value->>'owner'=:owner
                AND (value->>'payload')::jsonb->>'storage_key'=:key
                UNION ALL SELECT 1 FROM aiws_graph.export_cleanup WHERE storage_key=:key)"""), params)
            if not already_tracked:
                matched += 1
                if apply:
                    queued += db.execute(text("""INSERT INTO aiws_graph.export_cleanup(storage_key) VALUES (:key)
                        ON CONFLICT(storage_key) DO NOTHING"""), params).rowcount
    return {"orphan_candidates": matched, "queued": queued}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="登记已确认无引用的文件，交给 Agent Worker 回收")
    args = parser.parse_args()
    with SessionLocal.begin() as db:
        result = scan(db, Path(settings.upload_dir).resolve(), cutoff=time.time() - 86400, apply=args.apply)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
