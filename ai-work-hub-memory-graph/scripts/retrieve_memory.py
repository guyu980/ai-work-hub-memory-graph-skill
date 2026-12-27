#!/usr/bin/env python3
"""Retrieve bounded source-backed matches without adding a second knowledge store."""

from __future__ import annotations

import argparse
from datetime import date
from difflib import SequenceMatcher
import json
import math
import re
from pathlib import Path
from typing import Any

from memory_graph_lib import content_date, graph_lock, load_config, parse_markdown, read_jsonl, write_json_atomic
from rebuild_indexes import stable_id
from output_catalog import search_outputs


GROUPS = {
    "projects": ("项目索引.jsonl", "01_项目卡片", "project"),
    "sectors": ("赛道索引.jsonl", "02_赛道地图", "sector"),
    "technical_themes": ("技术主题索引.jsonl", "03_技术主题", "technical_theme"),
    "valuation_anchors": ("估值索引.jsonl", "04_估值锚点", "valuation_anchor"),
    "events": ("事件索引.jsonl", "05_事件卡片", "event"),
    "people": ("人物索引.jsonl", "06_人物卡片", "person"),
}
SKIP_DIRS = {"工作区", "原始资料", "解析文本", "node_modules", "templates"}
STOP_WORDS = {"ai", "labs", "inc", "ltd", "corp", "company", "公司", "项目", "技术", "产品", "模型", "行业", "相关", "分析", "研究", "判断", "我们", "这个", "如何", "什么", "创始人", "创始", "始人", "团队", "估值"}
ENTITY_STOP_WORDS = STOP_WORDS | {"数据", "客户", "权利", "收入", "融资", "机器人", "芯片", "平台", "应用", "agent", "labs"}


def mentions(text: str, name: str) -> bool:
    name = name.strip().lower()
    if not name or name in ENTITY_STOP_WORDS:
        return False
    if re.search(r"[\u3400-\u9fff]", name):
        return name in text.lower()
    return bool(re.search(r"(?<![a-z0-9_])" + re.escape(name) + r"(?![a-z0-9_])", text.lower()))


def identity_names(record: dict[str, Any]) -> list[str]:
    names = [record.get("name", ""), record.get("title", ""), *record.get("aliases", [])]
    if record.get("type") == "radar_candidate":
        repo = str(record.get("title", ""))
        names.extend(repo.split("/"))
    return [str(name).strip() for name in names if str(name).strip()]


def research_state(path: Path) -> dict[str, Any]:
    for state in sorted(path.parent.glob("*研究状态.json")):
        if state.is_symlink():
            continue
        try:
            payload = json.loads(state.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        report = payload.get("report")
        if not isinstance(report, str) or not report:
            continue
        for folder in list(state.parents)[:3]:
            if (folder / report).resolve() == path.resolve():
                return {**payload, "_base": folder}
    return {}


def document_date(path: Path, parsed: dict[str, Any], kind: str, study=None) -> tuple[str, str]:
    if kind == "project_judgment" and "项目判断与todo" in path.name:
        name = path.name.split("_项目判断与todo", 1)[0]
        state = path.parent / f"{name}_项目状态.json"
        if state.is_file():
            payload = json.loads(state.read_text(encoding="utf-8"))
            value = str(payload.get("updated_at") or payload.get("review_as_of") or "")[:10]
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                date.fromisoformat(value)
                return value, "project_state"
    explicit = content_date(parsed)
    if explicit:
        return explicit, "document"
    if kind == "research_report":
        payload = research_state(path) if study is None else study
        value = str(payload.get("research_as_of") or payload.get("research_date") or "")[:10]
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            date.fromisoformat(value)
            return value, "research_state"
    match = re.match(r"\d{4}-\d{2}-\d{2}", path.name)
    if match:
        date.fromisoformat(match.group())
        return match.group(), "filename"
    return "", "unknown"


def tokens(value: str) -> set[str]:
    latin = re.findall(r"[a-z0-9_.+-]{2,}", value.lower())
    chinese = [p for p in re.findall(r"[\u3400-\u9fff]{2,}", value) if p not in STOP_WORDS]
    grams = [part for phrase in chinese for part in (
        [phrase] + [phrase[i:i + 2] for i in range(len(phrase) - 1)]
    )]
    return set(latin + grams) - STOP_WORDS


def score(record: dict[str, Any], query_tokens: set[str]) -> int:
    weights = {
        "name": 10, "title": 10, "aliases": 8, "tags": 5,
        "primary_sector": 5, "sector": 5, "summary": 3,
        "key_variables": 3, "validation_signals": 3, "strong_signals": 3,
        "related_projects": 4, "counterexamples": 4,
    }
    return sum(
        len(query_tokens & tokens(json.dumps(record.get(field, ""), ensure_ascii=False))) * weight
        for field, weight in weights.items()
    )


def source_text(root: Path, relative: str) -> str:
    path = (root / relative).resolve()
    if not path.is_relative_to(root.resolve()) or not path.is_file():
        return ""
    return path.read_text(encoding="utf-8")


def excerpt(body: str, query_tokens: set[str]) -> tuple[int, str]:
    lines = body.splitlines()
    if not lines:
        return 0, ""
    index = max(range(len(lines)), key=lambda i: len(tokens(lines[i]) & query_tokens))
    line = lines[index]
    # Center long source lines on a matching term rather than losing a late match.
    matches = [m.start() for term in query_tokens
               for m in re.finditer(re.escape(term), line, re.IGNORECASE)]
    start = max(0, min(matches, default=0) - 100)
    return index + 1, line[start:start + 480]


def select(records: list[dict[str, Any]], query_tokens: set[str], limit: int,
           weights: dict[str, float] | None = None) -> list[dict[str, Any]]:
    ranked = []
    for record in records:
        body = record.get("_body", "")
        overlap = query_tokens & tokens(body)
        identity = tokens(" ".join(str(record.get(k, "")) for k in ("name", "title", "aliases")))
        matched = overlap | (query_tokens & identity)
        if not matched or (len(query_tokens) > 3 and len(matched) < 2 and not (query_tokens & identity)):
            continue
        value = score(record, query_tokens) + sum((weights or {}).get(t, 1) * 2 for t in matched)
        value *= 0.5 + len(matched) / max(len(query_tokens), 1)
        phrases = record.get("_query_phrases", [])
        phrase_matches = [phrase for phrase in phrases if phrase in body.lower()]
        if phrases:
            value *= 0.4 + 0.6 * len(phrase_matches) / len(phrases)
        entity_terms = set(record.get("_entity_terms", []))
        if entity_terms:
            if any(mentions(name, term) for name in identity_names(record) for term in entity_terms):
                value += 80 if record.get("type") in {"project", "project_judgment"} else 20
            elif not any(mentions(body, term) for term in entity_terms):
                topics = [p for p in phrases if not any(mentions(p, term) for term in entity_terms)]
                explicit_topics = [p for p in topics if p in body.lower()]
                if len(explicit_topics) < 2 and not any(re.fullmatch(r"[a-z0-9_.+-]{4,}", p) for p in explicit_topics):
                    continue
        result = {key: item for key, item in record.items() if not key.startswith("_")}
        if overlap:
            result["match_line"], result["match_excerpt"] = excerpt(body, query_tokens)
            if record.get("type") == "radar_candidate":
                if "section_line" in record:
                    result["match_line"] += record["section_line"] - 1
                else:
                    result.pop("match_line", None)
        ranked.append({"retrieval_score": value, "_version_group": record.get("_version_group"), **result})
    ranked.sort(key=lambda item: str(item.get("source_path", "")))
    ranked.sort(key=lambda item: str(item.get("updated_at", "")), reverse=True)
    ranked.sort(key=lambda item: item["retrieval_score"], reverse=True)
    selected, seen_versions = [], set()
    for item in ranked:
        version_group = item.pop("_version_group")
        if version_group and version_group in seen_versions:
            continue
        if version_group:
            seen_versions.add(version_group)
        selected.append(item)
        if len(selected) == limit:
            break
    return selected


def graph_records(memory_root: Path) -> dict[str, list[dict[str, Any]]]:
    groups = {}
    people = load_config(memory_root)["person_cards_enabled"]
    for group, (index_name, folder, kind) in GROUPS.items():
        if group == "people" and not people:
            groups[group] = []
            continue
        records = read_jsonl(memory_root / "00_索引" / index_name)
        by_path = {record.get("source_path", ""): dict(record) for record in records}
        for path in sorted((memory_root / folder).glob("*.md")):
            relative = path.relative_to(memory_root).as_posix()
            by_path.setdefault(relative, {"type": kind, "title": path.stem, "source_path": relative})
        for relative, record in by_path.items():
            record["source_scope"] = "memory_root"
            record["_body"] = source_text(memory_root, relative)
            path = (memory_root / relative).resolve()
            if path.is_relative_to(memory_root.resolve()) and path.is_file():
                parsed = parse_markdown(path)
                record.setdefault("title", parsed["title"].split("｜", 1)[-1])
                record["updated_at"] = content_date(parsed)
                current = next((parsed["sections"][s] for s in ("一句话", "当前判断", "当前理解", "适用边界", "当前影响")
                                if parsed["sections"].get(s)), "")
                if current:
                    record["summary"] = current[:700]
        groups[group] = list(by_path.values())
    return groups


def workspace_notes(workspace: Path, patterns: list[str], kind: str) -> list[dict[str, Any]]:
    records = []
    seen: set[Path] = set()
    for pattern in patterns:
        for path in sorted(workspace.glob(pattern)):
            relative = path.relative_to(workspace)
            if path in seen or SKIP_DIRS.intersection(relative.parts):
                continue
            seen.add(path)
            body = source_text(workspace, relative.as_posix())
            if not body:
                continue
            title = next((line.lstrip("# ").strip() for line in body.splitlines()
                          if line.startswith("# ")), path.stem)
            records.append({
                "type": kind, "title": title, "source_path": relative.as_posix(),
                "source_scope": "workspace_root", "_body": body,
                "updated_at": "",
            })
            study = research_state(path) if kind == "research_report" else {}
            records[-1]["updated_at"], records[-1]["date_basis"] = document_date(path, parse_markdown(path), kind, study)
            if kind == "knowledge_source":
                records[-1]["source_id"] = stable_id("source", relative.as_posix())
            elif kind == "research_report" and (
                study.get("status") in ("initialized", "draft", "in_progress") or
                re.search(r"(?m)^> 状态[：:]\s*研究框架，尚未形成结论", body[:1500])
            ):
                records[-1]["_draft"] = True
                reader = study.get("html")
                if isinstance(reader, str) and reader:
                    records[-1]["_reader"] = (study["_base"] / reader).resolve()
    return records


def one_hop(groups: dict[str, list[dict[str, Any]]], selected: dict[str, Any],
            relations: list[dict[str, Any]], limit: int, query_tokens: set[str] | None = None) -> list[dict[str, Any]]:
    lookup = {}
    selected_ids = set()
    direct_ids = set()
    seed_scores = {}
    cutoff = max((item.get("retrieval_score", 0) for rows in selected.values() for item in rows), default=0) * 0.6
    for group, records in groups.items():
        all_chosen_paths = {item["source_path"] for item in selected[group]}
        chosen_paths = {item["source_path"]: item.get("retrieval_score", 0) for item in selected[group]
                        if item.get("retrieval_score", 0) >= cutoff}
        for record in records:
            for key, value in record.items():
                if key.endswith("_id") and isinstance(value, str):
                    lookup[value] = record
                    if record.get("source_path") in all_chosen_paths:
                        direct_ids.add(value)
                    if record.get("source_path") in chosen_paths:
                        selected_ids.add(value)
                        seed_scores[value] = chosen_paths[record["source_path"]]
    neighbors = []
    # Exactly one hop from direct matches; neighbor discoveries never expand the seeds.
    for relation in relations:
        left, right = relation.get("from_id"), relation.get("to_id")
        if left in selected_ids:
            seed, target = left, right
        elif right in selected_ids:
            seed, target = right, left
        else:
            continue
        if target in direct_ids or target not in lookup:
            continue
        record = {key: value for key, value in lookup[target].items() if not key.startswith("_")}
        relevance = score(record, query_tokens or set())
        if lookup[seed].get("type") in {"sector", "valuation_anchor"} and relevance < 15:
            continue
        neighbors.append({
            "via_id": seed, "relation_type": relation.get("relation_type"),
            "relation_source_path": relation.get("source_path"), "record": record,
            "context": relation.get("context", ""),
            "relevance": relevance + seed_scores.get(seed, 0) * 0.1,
        })
    neighbors.sort(key=lambda item: (-item["relevance"], item["record"].get("source_path", "")))
    unique = {}
    for item in neighbors:
        unique.setdefault(item["record"].get("source_path"), item)
    return list(unique.values())[:limit]


def published_path(workspace: Path, path: Path) -> bool:
    try:
        scoped = path.relative_to(workspace)
        return (path.is_file() and path.resolve() == path
                and not (SKIP_DIRS | {"运行记录", "备份"}).intersection(scoped.parts)
                and not any(p.startswith((".", "~")) for p in scoped.parts))
    except (OSError, ValueError, RuntimeError):
        return False


def product_sections(workspace: Path) -> list[dict[str, Any]]:
    """Retrieve each dated product discussion where it appeared, including later follow-ups."""
    records = []
    for path in sorted(workspace.glob("自动化归档/全球新品雷达/????-??-??_全球新品雷达.md")):
        if not published_path(workspace, path):
            continue
        try:
            day = date.fromisoformat(path.name[:10]).isoformat()
            lines = path.read_text(encoding="utf-8-sig").splitlines()
        except (OSError, ValueError):
            continue
        headings = []
        fenced = ""
        for n, line in enumerate(lines):
            marker = re.match(r"^\s*(\x60{3,}|~{3,})", line)
            if marker:
                if not fenced:
                    fenced = marker[1]
                elif marker[1].startswith(fenced):
                    fenced = ""
            if not fenced and re.match(r"^#{2,3}\s+\S", line):
                headings.append(n)
        for start, end in zip(headings, headings[1:] + [len(lines)]):
            title = lines[start].lstrip("# ").strip()
            content = "\n".join(lines[start:end]).strip()
            if len(content.splitlines()) < 2 or re.match(r"^(覆盖与去重|运行记录|交付校验|平台覆盖与去重)", title):
                continue
            records.append({
                "type": "radar_candidate", "title": title, "section_line": start + 1,
                "entry_key": f"{day}#{start + 1}", "updated_at": day,
                "source_path": path.relative_to(workspace).as_posix(), "source_scope": "workspace_root",
                "_body": content,
            })
    return records


def radar_candidates(workspace: Path) -> list[dict[str, Any]]:
    records = {}
    for path in sorted(workspace.glob("自动化归档/**/*projects.json"), reverse=True):
        if not published_path(workspace, path):
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        projects = payload.get("projects", []) if isinstance(payload, dict) else payload
        if not isinstance(projects, list):
            continue
        for item in projects:
            if not isinstance(item, dict):
                continue
            name = str(item.get("repo") or item.get("repository") or item.get("name") or item.get("display_name") or "")
            url = str(item.get("url", "")).lower()
            if "huggingface.co/" in url:
                fallback = "huggingface"
            else:
                fallback = "github" if "github" in path.name.lower() or "github.com/" in url else ""
            platform = str(item.get("primary_platform") or fallback).casefold()
            key = (platform, name)
            if not name or key in records:
                continue
            raw_entities = item.get("startup_entities")
            aliases = [str(entity["name"]) for entity in (raw_entities if isinstance(raw_entities, list) else [])
                       if isinstance(entity, dict) and entity.get("name")]
            display = item.get("display_name")
            if display and display != name:
                aliases.append(str(display))
            records[key] = {
                "type": "radar_candidate", "title": name, "entry_key": name, "aliases": aliases,
                "primary_platform": platform,
                "source_path": path.relative_to(workspace).as_posix(), "source_scope": "workspace_root",
                "_body": json.dumps(item, ensure_ascii=False, indent=2),
                "updated_at": str(payload.get("generated_at", ""))[:10] if isinstance(payload, dict) else "",
            }
    return list(records.values()) + product_sections(workspace)


def sourcing_reviews(workspace: Path) -> list[dict[str, Any]]:
    records = {}
    for path in sorted(workspace.glob("自动化归档/跨任务复盘/*_数据.json"), reverse=True):
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            continue
        for item in payload.get("candidates", []):
            if not isinstance(item, dict) or not item.get("name"):
                continue
            name = str(item["name"])
            if name in records:
                continue
            records[name] = {
                "type": "sourcing_review", "title": name, "entry_key": str(item.get("id", name)),
                "aliases": [*item.get("aliases", []), *item.get("repos", [])],
                "source_path": path.relative_to(workspace).as_posix(), "source_scope": "workspace_root",
                "updated_at": str(payload.get("as_of", ""))[:10], "date_basis": "review_as_of",
                "_body": json.dumps(item, ensure_ascii=False, indent=2),
            }
    return list(records.values())


def group_report_versions(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Tag similar versions, but search each body before choosing a result slot."""
    def sample(body: str) -> str:
        if len(body) <= 6000:
            return body
        middle = len(body) // 2
        return body[:2000] + body[middle - 1000:middle + 1000] + body[-2000:]

    grouped: list[list[dict[str, Any]]] = []
    for record in sorted(records, key=lambda item: item.get("updated_at", ""), reverse=True):
        title = re.sub(r"\s+", "", record.get("title", ""))
        peer = next((items for items in grouped if re.sub(r"\s+", "", items[0].get("title", "")) == title
                     and SequenceMatcher(None, sample(record["_body"]), sample(items[0]["_body"]), autojunk=False).ratio() > 0.8), None)
        if peer is None:
            grouped.append([record])
        else:
            peer.append(record)
    for items in grouped:
        if len(items) < 2:
            continue
        for item in items:
            item["_version_group"] = items[0]["source_path"]
            item["other_versions"] = [
                {"source_path": other["source_path"], "updated_at": other["updated_at"]}
                for other in items if other is not item]
    return [item for items in grouped for item in items]


def retrieve(workspace: Path, memory_root: Path, query: str, limit: int) -> dict[str, Any]:
    workspace, memory_root = workspace.resolve(), memory_root.resolve()
    if limit < 1:
        raise ValueError("limit must be positive")
    query_tokens = tokens(query)
    if not query_tokens:
        return {"schema_version": 2, "query": query, **{g: [] for g in GROUPS},
                "knowledge_sources": [], "research_reports": [], "project_judgments": [], "radar_candidates": [], "sourcing_reviews": [], "deliverables": [], "fund_workpapers": [], "project_outputs": [], "related": []}
    groups = graph_records(memory_root)
    groups["knowledge_sources"] = workspace_notes(
        workspace, ["知识来源/**/*核心整理.md"], "knowledge_source")
    research = workspace_notes(
        workspace, [
            "行业研究/*/输出文档/**/*.md",
            "项目/*/输出文档/03_研究与分析/**/*.md",
            "项目/归档/*/输出文档/03_研究与分析/**/*.md",
        ], "research_report")
    groups["research_reports"] = group_report_versions([r for r in research if not r.get("_draft")])
    groups["project_judgments"] = workspace_notes(workspace, [
        "项目/*/输出文档/*项目判断与todo.md", "项目/归档/*/输出文档/*项目判断与todo.md"], "project_judgment")
    groups["radar_candidates"] = radar_candidates(workspace)
    groups["sourcing_reviews"] = sourcing_reviews(workspace)
    phrases = [p.lower() for p in re.findall(r"[a-zA-Z0-9_.+-]{2,}|[\u3400-\u9fff]{2,}", query) if p.lower() not in STOP_WORDS]
    entity_terms = {name.lower() for group in ("projects", "project_judgments", "radar_candidates", "sourcing_reviews")
                    for record in groups[group] for name in identity_names(record)
                    if mentions(query, name)}
    for records in groups.values():
        for record in records:
            record["_entity_terms"] = list(entity_terms)
            record["_query_phrases"] = phrases
    corpus = [tokens(r.get("_body", "")) for records in groups.values() for r in records]
    weights = {t: math.log(1 + len(corpus) / (1 + sum(t in d for d in corpus))) for t in query_tokens}
    selected = {group: select(records, query_tokens, limit, weights) for group, records in groups.items()}
    aliases = {r["name"]: r.get("aliases", []) for r in groups["projects"] if r.get("name")}
    readers = {r["_reader"] for r in research if r.get("_reader") and r.get("_draft")}
    outputs = search_outputs(workspace, query, aliases=aliases,
                             allowed=(lambda path: path not in readers) if readers else None)
    # Research Markdown already participates in editorial version grouping. Keep
    # its established result category and retain separate Office/other formats.
    research_paths = {record["source_path"] for record in research}
    draft_stems = {Path(r["source_path"]).with_suffix("") for r in research if r.get("_draft")}
    outputs = [r for r in outputs if r["source_path"] not in research_paths
               and Path(r["source_path"]).with_suffix("") not in draft_stems]
    for group, kind in (("deliverables", "deliverable"), ("fund_workpapers", "fund_workpaper"),
                        ("project_outputs", "project_output")):
        groups[group] = []
        selected[group] = [r for r in outputs if r["type"] == kind][:limit]
    ranked = sorted(((item["retrieval_score"], item.get("updated_at", ""), group, -i)
                     for group, records in selected.items() for i, item in enumerate(records)), reverse=True)
    keep = set()
    seen = set()
    for _, _, group, neg_i in ranked:
        item = selected[group][-neg_i]
        identity = (item.get("source_scope"), item["source_path"], item.get("entry_key"),
                    item.get("primary_platform"))
        if identity in seen:
            continue
        seen.add(identity)
        keep.add((group, -neg_i))
        if len(keep) == limit:
            break
    selected = {group: [r for i, r in enumerate(records) if (group, i) in keep] for group, records in selected.items()}
    selected["related"] = one_hop(groups, selected, read_jsonl(
        memory_root / "00_索引" / "关系索引.jsonl"), min(limit, 5), query_tokens)
    return {"schema_version": 2, "query": query, "limit_scope": "total_direct_matches", **selected}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--workspace-root", required=True)
    parser.add_argument("--memory-root")
    parser.add_argument("--query", required=True)
    parser.add_argument("--limit", type=int, default=8, help="Total direct matches across all kinds")
    parser.add_argument("--output")
    args = parser.parse_args()
    if args.limit < 1:
        parser.error("--limit must be positive")
    workspace = Path(args.workspace_root).expanduser().resolve()
    memory_root = Path(args.memory_root).expanduser().resolve() if args.memory_root else workspace / "Memory Graph"
    with graph_lock(memory_root):
        result = retrieve(workspace, memory_root, args.query, args.limit)
    if args.output:
        output = Path(args.output).expanduser()
        write_json_atomic(output, result)
        print(f"Wrote retrieval result: {output}")
    else:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
