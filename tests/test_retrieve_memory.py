import json
from pathlib import Path
import sys
import subprocess
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai-work-hub-memory-graph" / "scripts"))
from retrieve_memory import retrieve


class RetrievalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.graph = self.root / "Memory Graph"

    def write(self, path, content):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    def query(self, query, limit=3):
        return retrieve(self.root, self.graph, query, limit)

    def test_decision_stage_and_report_outrank_support_and_screening(self):
        base = "项目/虚构科技/输出文档/04_正式交付/"
        correct = base + "2026-01-02_投资决策报告/虚构科技_投資決策報告.pptx"
        self.write(correct, "fixture")
        self.write(base + "2026-02-03_投决会/虚构科技_投决会备答.pptx", "support")
        self.write(base + "2026-02-05_立项报告/虚构科技_立项报告.pptx", "screening")
        self.write(base + "2026-02-05_立项报告/虚构科技_立项报告.md", "以后继续准备投决报告。")
        for query in ("虚构科技投决ppt", "虚构科技 投決 PPT", "虚构科技 投资决策报告 ppt"):
            with self.subTest(query=query):
                outputs = self.query(query)["deliverables"]
                self.assertEqual(outputs[0]["source_path"], correct)
                self.assertFalse(any("立项" in o["source_path"] for o in outputs))
        self.assertIn("备答", self.query("虚构科技 投决会 备答 ppt")["deliverables"][0]["source_path"])

    def test_radar_platforms_and_malformed_snapshots(self):
        base = "自动化归档/Radar/"
        self.write(base + "bad_projects.json", "{")
        self.write(base + "empty_projects.json", '{"projects":null}')
        self.write(base + "run_projects.json", json.dumps({"projects": [
            {"repo": "Mock/Topaz", "primary_platform": "github"},
            {"repo": "Mock/Topaz", "primary_platform": "huggingface", "display_name": "薄荷示例"}
        ]}))
        records = self.query("Topaz")["radar_candidates"]
        self.assertEqual({r["primary_platform"] for r in records}, {"github", "huggingface"})
        self.assertEqual(self.query("薄荷示例")["radar_candidates"][0]["primary_platform"], "huggingface")

    def test_product_radar_retains_date_heading_and_exact_line(self):
        folder = "自动化归档/全球新品雷达/"
        path = folder + "2026-01-06_全球新品雷达.md"
        self.write(path, "# 日报\n\n## 首轮\n\n产品 SampleQuartz 启动\n### 另一款\n其他团队\n## 覆盖与去重\nSampleQuartz")
        self.write(folder + "2026-01-13_全球新品雷达.md", "# 周报\n## 回看\n上周 SampleQuartz 的新价格")
        self.write(folder + "运行记录/2026-01-20_全球新品雷达.md", "## 测试\nSampleQuartz")
        rows = self.query("SampleQuartz")["radar_candidates"]
        self.assertEqual(len(rows), 2)
        self.assertEqual({r["updated_at"] for r in rows}, {"2026-01-06", "2026-01-13"})
        first = next(r for r in rows if r["source_path"] == path)
        self.assertEqual(first["match_line"], 5)
        self.assertIn("SampleQuartz", first["match_excerpt"])
        self.assertNotIn("_body", first)

    def test_body_only_valuation_and_unindexed_card(self):
        self.write("Memory Graph/04_估值锚点/Software.md", "# Software\n\nQuartzSample financing announced.")
        result = self.query("QuartzSample")["valuation_anchors"]
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["match_line"], 3)
        self.assertIn("QuartzSample", result[0]["match_excerpt"])
        self.assertNotIn("_body", result[0])

    def test_source_and_report_but_not_raw_or_working_files(self):
        self.write("知识来源/专家访谈/2026/example/2026-01-01_核心整理.md", "# Sample interview\n缓存 economics")
        self.write("知识来源/专家访谈/2026/example/解析文本/raw.md", "缓存 raw-only")
        self.write("行业研究/Sample/输出文档/report.md", "# Study\n缓存 economics")
        self.write("行业研究/Sample/输出文档/工作区/temporary.md", "缓存 work-only")
        self.write("项目/Sample/输出文档/03_研究与分析/report.md", "# Linked study\n缓存 economics")
        result = self.query("缓存")
        self.assertEqual(len(result["knowledge_sources"]), 1)
        self.assertEqual(len(result["research_reports"]), 2)
        self.assertEqual(result["knowledge_sources"][0]["source_scope"], "workspace_root")

    def test_current_edition_audience_and_requested_format(self):
        base = "基金/示例基金/输出文档/04_正式交付/"
        current = base + "2026-01-04_策略/示例基金投资策略"
        old = base + "2026-01-02_Taylor讨论稿/示例基金投资策略"
        later = base + "2026-01-06_内部试排/示例基金投资策略"
        for path in (current, old, later):
            self.write(path + ".md", "# 示例基金投资策略\n业务假设")
            self.write(path + ".pptx", "fixture")
        self.write("基金/资料索引.md", "## 当前文件\n[现行策略正文](" + current[3:] + ".md)\n")
        result = self.query("示例基金投资策略", 5)["deliverables"]
        self.assertEqual(result[0]["source_path"], current + ".md")
        self.assertEqual(result[0]["updated_at"], "2026-01-04")
        self.assertEqual(result[0]["date_basis"], "package")
        self.assertIn(current + ".pptx", result[0]["other_formats"])
        historical = self.query("示例基金策略 Taylor PPT")["deliverables"]
        self.assertEqual(historical[0]["source_path"], old + ".pptx")

    def test_current_label_matches_mixed_scripts_and_abbreviated_owner(self):
        base = "基金/示例基金/输出文档/04_正式交付/"
        preferred = base + "2026-01-05_审阅/示例創業投資_營運預算.docx"
        earlier = base + "2026-01-02_草案/示例基金_运营预算_草案.docx"
        deck = base + "2026-01-05_简报/示例創業投資_募資簡報.pptx"
        for path in (preferred, earlier, deck):
            self.write(path, "fixture")
        self.write("基金/资料索引.md", "## 现行文件\n[报审](" + preferred[3:] + ")\n[投资策略](" + deck[3:] + ")")
        for query in ("示例基金 运营预算 Word", "示例基金營運預算"):
            self.assertEqual(self.query(query)["deliverables"][0]["source_path"], preferred)
        self.assertEqual(self.query("示例基金 预算 草案 Word")["deliverables"][0]["source_path"], earlier)
        dated = self.query("示例基金 1月2日 预算 Word")["deliverables"][0]
        self.assertEqual((dated["source_path"], dated["unmatched_terms"]), (earlier, []))
        for query in ("示例基金 募资 PPT", "示例基金 策略 PPT"):
            self.assertEqual(self.query(query)["deliverables"][0]["source_path"], deck)

    def test_unfinished_study_does_not_hide_completed_edition_or_leak_via_outputs(self):
        base = "项目/Example/输出文档/03_研究与分析/"
        old = base + "early.md"
        self.write(old, "# Quartz research\nQuartz contracts")
        self.write(base + "new.md", "# Quartz research\nQuartz contracts")
        self.write(base + "new.html", "Quartz")
        self.write(base + "new_reader.html", "Quartz")
        self.write(base + "broken_研究状态.json", "{")
        self.write(base + "invalid_研究状态.json", "[]")
        self.write(base + "new_研究状态.json", json.dumps({
            "report": "输出文档/03_研究与分析/new.md", "status": "initialized",
            "html": "输出文档/03_研究与分析/new_reader.html"}))
        self.write("行业研究/Quartz/输出文档/framework.md",
                   "# Quartz research\n> 状态：研究框架，尚未形成结论。")
        results = self.query("Quartz", 8)
        self.assertEqual([r["source_path"] for r in results["research_reports"]], [old])
        self.assertNotIn("other_versions", results["research_reports"][0])
        self.assertEqual(self.query("Example new HTML")["project_outputs"], [])

    def test_quarterly_word_and_alternate_project_format(self):
        self.write("基金/示例基金/输出文档/04_正式交付/示例二零二六年第三季度管理报告.DOCX", "fixture")
        result = self.query("示例基金 q3 季报 Word")["deliverables"][0]
        self.assertEqual(result["reporting_period"], "2026-Q3")
        self.assertEqual(result["date_basis"], "unknown")
        for compact in ("示例基金第三季度管理报告", "示例三季报", "示例三季报Word",
                        "示例基金 2026Q3 word", "示例基金 三季度报告 word"):
            first = self.query(compact)["deliverables"][0]
            self.assertEqual(first["source_path"], result["source_path"])
            self.assertEqual(first["unmatched_terms"], [])
        base = "项目/归档/Orchid/输出文档/04_正式交付/2026-02-04_review/Investment report"
        self.write(base + ".md", "# Investment report\nSpecific advisor on software.")
        self.write(base + ".pptx", "fixture")
        result = self.query("Orchid report advisor ppt")["deliverables"]
        self.assertEqual(result[0]["source_path"], base + ".pptx")
        self.assertEqual(result[0]["other_formats"], [base + ".md"])

    def test_project_meeting_questions_by_owner_and_filename(self):
        path = "项目/虚构科技/输出文档/01_问题清单/2026-02-17_会前Demo重点问题.md"
        self.write(path, "# 虚构科技｜会前 Demo 重点问题")
        output = self.query("虚构科技 会前Demo重点问题")["project_outputs"][0]
        self.assertEqual(output["source_path"], path)
        self.assertEqual(output["updated_at"], "2026-02-17")

    def test_partial_output_requires_named_owner_and_signals_missing_terms(self):
        base = "基金/示例基金/输出文档/04_正式交付/2026-02-04_协议材料/方案.txt"
        self.write(base, "拟议方案")
        result = self.query("示例基金 协议材料 Atlas")["deliverables"]
        self.assertEqual(result[0]["unmatched_terms"], ["atlas"])
        self.assertEqual(self.query("协议材料 Atlas")["deliverables"], [])
        self.write("基金/示例基金/输出文档/04_正式交付/工作区/Atlas协议.md", "# Wrong")
        self.assertEqual(self.query("Atlas")["deliverables"], [])

    def test_one_hop_does_not_recursively_expand(self):
        records = [{"name": name, "project_id": "project:" + name,
                    "source_path": "01_项目卡片/" + name + ".md"} for name in ("Quartz", "Cedar", "Birch")]
        relations = [{"from_id": "project:" + a, "to_id": "project:" + b,
                      "relation_type": "comparable_to"} for a, b in (("Quartz", "Cedar"), ("Cedar", "Birch"))]
        self.write("Memory Graph/00_索引/项目索引.jsonl", "\n".join(json.dumps(r) for r in records))
        self.write("Memory Graph/00_索引/关系索引.jsonl", "\n".join(json.dumps(r) for r in relations))
        result = self.query("Quartz")
        self.assertEqual([r["record"]["name"] for r in result["related"]], ["Cedar"])
        reverse = self.query("Birch")
        self.assertEqual([r["record"]["name"] for r in reverse["related"]], ["Cedar"])

    def test_source_path_cannot_escape_root(self):
        self.write("outside.md", "ConfidentialTerm")
        self.write("Memory Graph/00_索引/估值索引.jsonl", json.dumps({"sector": "Example", "source_path": "../outside.md"}))
        self.assertEqual(self.query("ConfidentialTerm")["valuation_anchors"], [])

    def test_empty_unknown_and_limit(self):
        self.assertEqual(self.query("unknown")["projects"], [])
        self.assertEqual(self.query("")["related"], [])
        with self.assertRaises(ValueError):
            self.query("query", 0)
        for i in range(4):
            self.write(f"Memory Graph/03_技术主题/{i}.md", "# SearchTerm")
        self.assertEqual(len(self.query("SearchTerm", 2)["technical_themes"]), 2)

    def test_source_initializer_preserves_user_note_on_repeat(self):
        script = Path(__file__).resolve().parents[1] / "ai-work-hub-memory-graph/scripts/init_knowledge_source.py"
        args = [sys.executable, str(script), "--workspace-root", str(self.root),
                "--kind", "expert-interview", "--date", "2026-01-01",
                "--name", "Example", "--topic", "Cache economics"]
        self.assertEqual(subprocess.run(args, capture_output=True).returncode, 0)
        note = next(self.root.glob("知识来源/**/*核心整理.md"))
        note.write_text("User-maintained analysis", encoding="utf-8")
        self.assertEqual(subprocess.run(args, capture_output=True).returncode, 0)
        self.assertEqual(note.read_text(), "User-maintained analysis")

    def test_generic_prefix_is_not_a_company_alias(self):
        self.write("Memory Graph/01_项目卡片/Storage.md", '# 项目卡片｜Storage\n- 别名: ["数据基座"]\n\n数据客户复用权利。')
        self.write("Memory Graph/00_索引/项目索引.jsonl", json.dumps({"name": "Storage", "aliases": ["数据基座"], "source_path": "01_项目卡片/Storage.md"}))
        self.write("Memory Graph/03_技术主题/Touch.md", "# 触觉数据\n\n## 当前理解\n触觉数据权利决定跨客户复用。")
        result = self.query("触觉 数据 权利 跨客户复用", 1)
        self.assertEqual(len(result["technical_themes"]), 1)
        self.assertEqual(result["projects"], [])

    def test_company_name_does_not_match_substring_of_another_name(self):
        self.write("Memory Graph/01_项目卡片/Acorn.md", "# Acorn\nAcorn customer")
        self.write("Memory Graph/01_项目卡片/Acornish.md", "# Acornish\nAcornish customer")
        self.assertEqual([p["title"] for p in self.query("Acorn", 8)["projects"]], ["Acorn"])

    def test_running_state_date_and_dated_source_fallback(self):
        self.write("项目/Acorn/输出文档/Acorn_项目判断与todo.md", "# Acorn\n\n## History\n截至2025-01-01，历史收入。")
        self.write("项目/Acorn/输出文档/Acorn_项目状态.json", json.dumps({"name": "Acorn", "updated_at": "2026-01-03"}))
        self.write("知识来源/2026-01-02_核心整理.md", "# Acorn interview\nAn Acorn mechanism")
        result = self.query("Acorn", 8)
        self.assertEqual(result["project_judgments"][0]["updated_at"], "2026-01-03")
        self.assertEqual(result["project_judgments"][0]["date_basis"], "project_state")
        self.assertEqual(result["knowledge_sources"][0]["updated_at"], "2026-01-02")
        self.assertEqual(result["knowledge_sources"][0]["date_basis"], "filename")

    def test_later_sourcing_review_is_retrievable_without_new_cards(self):
        self.write("自动化归档/Radar/2026_projects.json", json.dumps({"generated_at": "2026-01-01", "projects": [{"repo": "acorn/search", "startup_entities": [{"name": "Acorn"}]}]}))
        self.write("自动化归档/跨任务复盘/2026-01-03_review_数据.json", json.dumps({"as_of": "2026-01-03", "candidates": [{"id": "A01", "name": "Acorn", "aliases": ["Acorn Search"], "repos": ["acorn/search"], "people": "Ada", "action": "Meet Ada about repeat purchases"}]}))
        result = self.query("Acorn", 8)
        self.assertEqual(result["sourcing_reviews"][0]["updated_at"], "2026-01-03")
        self.assertEqual(result["sourcing_reviews"][0]["entry_key"], "A01")
        self.assertEqual(result["sourcing_reviews"][0]["type"], "sourcing_review")
        self.assertEqual(result["related"], [])

    def test_similar_report_versions_do_not_use_two_result_slots(self):
        text = "# Cache industry\n\n## Main view\nCache pricing depends on repeated purchases.\n"
        self.write("行业研究/Cache/输出文档/2026-01-03_report.md", text)
        self.write("项目/Cache/输出文档/03_研究与分析/2026-01-01_report.md", text)
        result = self.query("Cache", 8)["research_reports"]
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["updated_at"], "2026-01-03")
        self.assertEqual(len(result[0]["other_versions"]), 1)

    def test_generic_company_suffix_does_not_pull_unrelated_leads(self):
        self.write("Memory Graph/01_项目卡片/Acorn Labs.md", "# Acorn Labs\nAcorn Labs company")
        self.write("自动化归档/跨任务复盘/2026-01-03_review_数据.json", json.dumps({
            "as_of": "2026-01-03", "candidates": [{"name": "Beacon Labs", "action": "Meet the team"}]}))
        result = self.query("Acorn Labs 团队", 8)
        self.assertEqual(result["sourcing_reviews"], [])

    def test_same_intro_does_not_merge_distinct_report_questions(self):
        intro = "# Cache industry\n\n" + "Common background.\n" * 150
        self.write("行业研究/Cache/输出文档/2026-01-03_report.md", intro + "Buyer economics.\n" * 150)
        self.write("项目/Cache/输出文档/03_研究与分析/2026-01-01_report.md", intro + "Technology tradeoffs.\n" * 150)
        self.assertEqual(len(self.query("Cache", 8)["research_reports"]), 2)

    def test_information_unique_to_an_older_version_stays_searchable(self):
        text = "# Cache industry\n\n" + "Cache pricing and customer economics.\n" * 40
        self.write("行业研究/Cache/输出文档/2026-01-03_report.md", text)
        self.write("行业研究/Cache/输出文档/2026-01-01_report.md", text + "LegacySensor mechanism.\n")
        result = self.query("LegacySensor", 8)["research_reports"]
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["updated_at"], "2026-01-01")
        self.assertEqual(result[0]["other_versions"][0]["updated_at"], "2026-01-03")


if __name__ == "__main__":
    unittest.main()
