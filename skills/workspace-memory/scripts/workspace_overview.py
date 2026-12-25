"""Render a sourced orientation without modifying the active task ledger."""

import hashlib
import re
from dataclasses import dataclass

import install_workspace as installer
from workspace_inspect import scrub


OVERVIEW = "OVERVIEW.md"
MARKER = re.compile(r"<!-- workspace-agent-overview ([a-f0-9-]+) ([0-9a-f]{64}) -->\n")
KINDS = {"verified": "现场已核对", "historical": "历史线索", "to_verify": "待核实"}
T3_LINK = re.compile(r"\[[^\r\n]+\]\(t3-thread://v2/[^)\s]+\)")


@dataclass(frozen=True)
class Report:
    summary: str
    findings: list
    sources: dict
    history_note: str
    tasks: list


def clean(value, name, limit, optional=False):
    if not isinstance(value, str):
        raise installer.InstallError(f"{name} must be text")
    value = " ".join(scrub(value).split())
    if (not value and not optional) or len(value.encode("utf-8")) > limit:
        raise installer.InstallError(f"{name} must fit within {limit} UTF-8 bytes")
    return value


def as_list(value, name, limit):
    if not isinstance(value, list) or len(value) > limit:
        raise installer.InstallError(f"{name} must be a list of up to {limit} entries")
    return value


def fields(value, allowed, name):
    if not isinstance(value, dict) or value.keys() - set(allowed):
        raise installer.InstallError(f"Unknown fields in {name}")
    return value


def source_ids(value, available, name):
    references = as_list(value, "sources", 5)
    if any(not isinstance(reference, str) or reference not in available for reference in references):
        raise installer.InstallError(f"{name} cites a missing source ID")
    return list(dict.fromkeys(references))


def owned(path, workspace_id):
    record = installer.read_file(path)
    if record is None:
        return False
    text = record.data.decode("utf-8")
    match = MARKER.match(text)
    return bool(
        match and match[1] == workspace_id
        and hashlib.sha256(text[match.end():].encode("utf-8")).hexdigest() == match[2]
    )


def parse_report(path, inspection):
    available = {source["id"]: source for source in inspection["sources"]}
    if path is None:
        return Report("", [], available, "T3 历史未采样。", [])
    raw = installer.read_file(path)
    if raw is None or len(raw.data) > 48000:
        raise installer.InstallError("The bootstrap report must be an existing JSON file under 48 KB")
    report = installer.read_json(path, raw, dict)
    fields(report, ("workspace", "summary", "findings", "t3_sources", "history_note", "tasks"), "bootstrap report")
    if report.get("workspace") != inspection["workspace"]:
        raise installer.InstallError("Bootstrap report workspace does not match the selected root")
    summary = clean(report.get("summary", ""), "summary", 1400, optional=True)
    note = clean(report.get("history_note", ""), "history_note", 450, optional=True)
    recent = as_list(report.get("t3_sources", []), "t3_sources", 6)
    for row in recent:
        fields(row, ("id", "workspace", "label", "locator"), "T3 source")
        identifier = row.get("id")
        if not isinstance(identifier, str) or not re.fullmatch(r"T3-[0-9]{2}", identifier):
            raise installer.InstallError("Use a unique T3-NN source ID")
        if row.get("workspace") != inspection["workspace"] or identifier in available:
            raise installer.InstallError("T3 source workspace or ID does not match the report")
        label = clean(row.get("label"), "T3 label", 240)
        link = row.get("locator")
        if not isinstance(link, str) or len(link.encode("utf-8")) > 800 or not T3_LINK.fullmatch(link):
            raise installer.InstallError("Use the T3 thread link returned by the project tool")
        available[identifier] = {"id": identifier, "kind": "t3", "label": label, "locator": link}

    findings = []
    for row in as_list(report.get("findings", []), "findings", 18):
        fields(row, ("kind", "text", "sources"), "finding")
        kind = row.get("kind")
        if not isinstance(kind, str) or kind not in KINDS:
            raise installer.InstallError("A finding needs kind verified, historical or to_verify")
        body = clean(row.get("text"), "finding", 660)
        references = source_ids(row.get("sources", []), available, "A finding")
        kinds = {available[reference]["kind"] for reference in references}
        if kind == "verified" and "file" not in kinds:
            raise installer.InstallError("A verified finding needs a current workspace file source")
        if kind == "historical" and not kinds.intersection({"codex", "t3"}):
            raise installer.InstallError("A historical finding needs a matched conversation source")
        findings.append((kind, body, references))
    history_note = note or (f"T3 项目已采样 {len(recent)} 条会话。" if recent else "T3 历史未采样。")
    return Report(summary, findings, available, history_note, as_list(report.get("tasks", []), "tasks", 12))


def safe_code(text):
    return text.replace("`", "ʼ").replace("\r", " ").replace("\n", " ")


def render(inspection, report):
    project = inspection["project"]
    lines = [
        "# 工作区概览", "", f"盘点时间 {inspection['observed_at']}", "",
        "这份概览记录盘点时能核对的内容。历次对话只作为线索，当前任务状态以现场证据和后续更新为准。",
        "", "## 项目概况", "",
        report.summary or "已建立工作区的目录与来源索引，可据此补充项目目的和近期进展。",
    ]
    if project.get("kind") == "git":
        lines.append(f"\nGit 分支 `{safe_code(project.get('branch') or '未知')}`。")
    entries = [row["name"] for row in project.get("entries", [])[:15]]
    if entries:
        lines.append("\n入口与文件 " + ", ".join(f"`{safe_code(name)}`" for name in entries) + "。")

    for category, heading in KINDS.items():
        subset = [(body, ids) for kind, body, ids in report.findings if kind == category]
        if subset:
            lines.extend(("", "## " + heading, ""))
            for body, ids in subset:
                suffix = ("（" + "、".join(f"[{item}]" for item in ids) + "）") if ids else ""
                lines.append(f"- {body}{suffix}")

    lines.extend(("", "## 历史覆盖", ""))
    codex = inspection["history"]
    matched = sum(item["kind"] == "codex" for item in report.sources.values())
    lines.append(f"- 本地 Codex 找到 {matched} 条可用会话来源，扫描状态 `{safe_code(str(codex.get('status', 'unknown')))}`。")
    if codex.get("truncated"):
        lines.append("- 扫描按设定的范围截取，概览仅覆盖返回的会话。")
    if codex.get("unreadable_files") or codex.get("malformed_files"):
        lines.append(f"- 历史文件中有 {codex['unreadable_files']} 个无法读取，{codex['malformed_files']} 个格式异常。")
    lines.append("- " + report.history_note)
    for note in inspection.get("notes", []):
        lines.append("- " + safe_code(note))
    lines.extend(("", "## 来源", ""))
    if not report.sources:
        lines.append("本次只核对到目录结构。")
    for source_id, source in report.sources.items():
        label = safe_code(source["label"])
        target = source["locator"] if source["kind"] == "t3" else f"`{safe_code(source['locator'])}`"
        lines.append(f"- [{source_id}] {label} · {target}")
    return "\n".join(lines).rstrip() + "\n"


def save(root, path, workspace_id, body):
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    plan = installer.Plan(root)
    prior = plan.read(path)
    data = f"<!-- workspace-agent-overview {workspace_id} {digest} -->\n{body}".encode("utf-8")
    plan.set(path, prior, data)
    plan.apply()
