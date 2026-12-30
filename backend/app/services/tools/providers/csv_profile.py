"""有界扫描单份已授权 CSV，返回可核对的行计数、分组和日期范围。"""

from collections import Counter
import csv

from datetime import date
from io import StringIO

from app.models.project_file import ProjectFile

from app.services.tools.action_guard import contains_personal, contains_secret
from app.services.tools.schemas import ExternalSource, ToolExecutionFeedbackError
from app.services.workspace_file_provenance import current_file_provenance

MAX_ROWS = 25_000
MAX_BYTES = 1024 * 1024


def inspect_csv(provider, call):
    args = call.arguments
    item = provider.db.scalar(provider._base_statement().where(ProjectFile.id == args["file_id"]).with_for_update())
    if not item or provider.is_sensitive_file_name(item.file_name) or not item.file_name.lower().endswith(".csv"):
        raise ToolExecutionFeedbackError("只允许读取当前工作区中已授权的 CSV 文件。")
    file_id, file_name = item.id, item.file_name
    text = item.parsed_text or ""
    if not text.strip() or len(text.encode("utf-8")) > MAX_BYTES:
        raise ToolExecutionFeedbackError("文件正文为空或超过 1 MiB；请先分段处理。")
    provenance = current_file_provenance(db=provider.db, project_file=item)
    provider.db.commit()
    reader = csv.DictReader(StringIO(text.lstrip("\ufeff")), strict=True)
    group_column, date_column = args.get("group_column"), args.get("date_column")
    try:
        headers = reader.fieldnames or []
        if not headers or len(headers) != len(set(headers)) or len(headers) > 128:
            raise ToolExecutionFeedbackError("CSV 需要有效且唯一的列名，最多支持 128 列。")
        if any(column and column not in headers for column in (group_column, date_column)):
            available = [name[:60] for name in headers[:20] if not (contains_secret(name) or contains_personal(name))]
            raise ToolExecutionFeedbackError("请求的列不存在。可用列包括：" + "、".join(available))
        groups, first_records = Counter(), {}
        start_date = end_date = None
        records = valid_dates = 0
        complete = True
        for row in reader:
            provider._check_cancelled()
            if records >= MAX_ROWS:
                complete = False
                break
            if None in row or None in row.values():
                raise ToolExecutionFeedbackError(f"CSV 第 {reader.line_num} 行列数不一致。")
            records += 1
            if group_column:
                label = row[group_column].strip()
                if label and len(label) <= 80 and not (contains_secret(label) or contains_personal(label)):
                    groups[label] += 1
                    first_records.setdefault(label, reader.line_num)
            if date_column:
                try:
                    parsed = date.fromisoformat(row[date_column].strip())
                except ValueError:
                    continue
                valid_dates += 1
                start_date = parsed if start_date is None else min(start_date, parsed)
                end_date = parsed if end_date is None else max(end_date, parsed)
    except csv.Error as exc:
        raise ToolExecutionFeedbackError("CSV 格式不完整或字段超过处理上限。") from exc
    counted = [{"name": name, "count": count, "evidence": f"首个记录所在文件行 {first_records[name]}"}
               for name, count in groups.most_common(20)]
    verified = {"resource": file_id, "resource_name": file_name, "coverage_complete": complete, "rows": records, "groups": counted}
    if start_date and valid_dates == records:
        verified.update(coverage_start=start_date.isoformat(), coverage_end=end_date.isoformat())
    lines = [f"{'已扫描完整文件' if complete else '达到扫描上限，仅使用前段'}，共 {records} 条记录。"]
    if "coverage_start" in verified:
        lines.append(f"数据中日期范围 {verified['coverage_start']} 至 {verified['coverage_end']}。")
    if counted:
        lines.append("分组计数（最多 20 组）：")
        lines.extend(f"- {group['name']}：{group['count']} 条，{group['evidence']}" for group in counted)
    summary = "\n".join(lines)
    metadata = {**provenance, "file_name": file_name, "verified_result": verified, "raw": {"content": summary}}
    return [ExternalSource("workspace_csv_profile", "workspace", file_name, summary,
                           metadata=metadata)], {"rows": records, "coverage_complete": complete}
