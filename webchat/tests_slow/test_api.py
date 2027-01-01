"""End-to-end API tests with FastAPI's TestClient (no extra test dependency)."""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from webchat.config import ROOT, Settings
from webchat.main import create_app


def parse_sse(body: str) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    for block in body.split("\n\n"):
        if not block.strip():
            continue
        event = "message"
        data_lines: list[str] = []
        for line in block.splitlines():
            if line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].strip())
        if data_lines:
            events.append((event, json.loads("\n".join(data_lines))))
    return events


class ApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = Path(tempfile.mkdtemp(prefix="webchat-test-"))
        settings = Settings(
            root=ROOT,
            data_dir=cls.tmp,
            db_path=cls.tmp / "webchat.sqlite3",
            kb_path=cls.tmp / "kb.sqlite3",
            kb_config_path=ROOT / "kb.config.json",
            knowledge_dir=ROOT / "knowledge",
            static_dir=ROOT / "static",
            agent_url=None,
            agent_token=None,
            agent_timeout=10,
            session_days=7,
            secure_cookie=False,
            kb_provider="mock",
            seed_demo_users=True,
        )
        cls.app = create_app(settings)

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def login(self, client: TestClient, username: str = "demo", password: str = "demo1234"):
        resp = client.post("/api/auth/login", json={"username": username, "password": password})
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()["user"]

    def test_queue_endpoint_requires_worker_queue(self):
        with TestClient(self.app) as client:
            self.login(client)
            conv = client.post("/api/conversations", json={"mode": "agent"}).json()["conversation"]
            resp = client.post(
                f"/api/jobs/agent/{conv['id']}",
                json={"content": "hi", "mode": "agent"},
            )
            self.assertEqual(resp.status_code, 503)
            client.delete(f"/api/conversations/{conv['id']}")

    def test_tools_endpoint_without_mcp_config(self):
        with TestClient(self.app) as client:
            self.login(client)
            resp = client.get("/api/tools")
            self.assertEqual(resp.status_code, 200)
            self.assertFalse(resp.json()["enabled"])
            names = [item["name"] for item in resp.json()["tools"]]
            self.assertIn("web.search", names)
            self.assertIn("web.fetch", names)
            self.assertIn("web.research", names)
            bad = client.post("/api/tools/not_a_tool/call", json={"arguments": {}})
            self.assertEqual(bad.status_code, 400)

    def test_kb_document_upload_and_delete(self):
        with TestClient(self.app) as client:
            self.login(client, "admin", "admin1234")
            name = "kb-docs-test.md"
            body = "# 文档管理测试\n\n这是通过 API 上传的测试文档。\n"
            uploaded = client.post(
                "/api/kb/documents?kb=common",
                files={"file": (name, body.encode("utf-8"), "text/markdown")},
            )
            self.assertEqual(uploaded.status_code, 200, uploaded.text)
            docs = uploaded.json()["documents"]
            row = next(item for item in docs if item["source_name"] == name)
            deleted = client.delete(f"/api/kb/documents/{row['id']}?kb=common")
            self.assertEqual(deleted.status_code, 200, deleted.text)
            self.assertFalse(any(item["id"] == row["id"] for item in deleted.json()["documents"]))

    def test_department_skill_enabled_toggle(self):
        with TestClient(self.app) as client:
            self.login(client, "admin", "admin1234")
            resp = client.patch(
                "/api/agents/dept_hr",
                json={"enabled": False},
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            agent = resp.json()["agent"]
            self.assertEqual(agent["id"], "dept_hr")
            self.assertFalse(agent["enabled"])
            self.assertEqual(agent["scope"], "department")
            listed = {item["id"] for item in client.get("/api/agents").json()["agents"]}
            self.assertNotIn("dept_hr", listed)
            self.login(client, "bob", "bob1234")
            denied = client.patch("/api/agents/dept_hr", json={"enabled": True})
            self.assertEqual(denied.status_code, 403)
            self.login(client, "admin", "admin1234")
            restored = client.patch("/api/agents/dept_hr", json={"enabled": True})
            self.assertEqual(restored.status_code, 200, restored.text)
            self.assertTrue(restored.json()["agent"]["enabled"])

    def test_admin_users_endpoint_requires_admin(self):
        with TestClient(self.app) as client:
            self.login(client)
            denied = client.get("/api/admin/users")
            self.assertEqual(denied.status_code, 403)
            self.login(client, "admin", "admin1234")
            allowed = client.get("/api/admin/users")
            self.assertEqual(allowed.status_code, 200)
            self.assertTrue(any(u["role"] == "admin" for u in allowed.json()["users"]))

    def test_temporal_graph_and_attachment_api(self):
        with TestClient(self.app) as client:
            self.login(client)
            created = client.post(
                "/api/memories",
                json={
                    "kind": "fact", "content": "项目负责人是张三",
                    "subject": "项目", "predicate": "负责人", "object_text": "张三",
                },
            )
            self.assertEqual(created.status_code, 200, created.text)
            memory = created.json()["memory"]
            graph = client.get("/api/memories/graph")
            self.assertEqual(graph.status_code, 200)
            self.assertTrue(any(edge["subject"] == "项目" for edge in graph.json()["edges"]))
            uploaded = client.post(
                f"/api/memories/{memory['id']}/attachments",
                files={"file": ("demo.png", b"\x89PNG\r\n\x1a\n", "image/png")},
                data={"caption": "架构图"},
            )
            self.assertEqual(uploaded.status_code, 200, uploaded.text)
            attachments = client.get(f"/api/memories/{memory['id']}/attachments")
            self.assertEqual(attachments.status_code, 200)
            self.assertEqual(attachments.json()["attachments"][0]["caption"], "架构图")
            client.delete(f"/api/memories/{memory['id']}")

    def test_team_memory_api_requires_manager_or_admin(self):
        with TestClient(self.app) as client:
            self.login(client)
            self.assertEqual(client.get("/api/team/memories").status_code, 403)
            self.login(client, "admin", "admin1234")
            allowed = client.get("/api/team/memories")
            self.assertEqual(allowed.status_code, 200)
            self.assertIn("memories", allowed.json())

    def test_memory_ui_entry_is_served(self):
        with TestClient(self.app) as client:
            page = client.get("/")
            self.assertEqual(page.status_code, 200)
            self.assertIn('id="memory-btn"', page.text)
            self.assertIn('id="connector-btn"', page.text)
            self.assertIn('id="admin-btn"', page.text)
            self.assertIn('id="kb-docs-btn"', page.text)
            self.assertIn('id="team-memory-btn"', page.text)
            js = client.get("/static/app.js")
            self.assertIn("openAdminUsers", js.text)
            self.assertIn("openKbDocs", js.text)
            self.assertIn("openTeamMemory", js.text)
            self.assertEqual(js.status_code, 200)
            self.assertIn("openMemoryManager", js.text)
            self.assertIn("openConnectorManager", js.text)

            self.login(client)
            catalog = client.get("/api/connectors/catalog")
            self.assertEqual(catalog.status_code, 200)
            self.assertTrue(any(c["name"] == "weather_current" for c in catalog.json()["connectors"]))

    def test_user_memory_crud(self):
        with TestClient(self.app) as client:
            self.login(client)
            created = client.post(
                "/api/memories",
                json={"kind": "preference", "content": "回答尽量简洁", "importance": 0.9},
            )
            self.assertEqual(created.status_code, 200, created.text)
            memory = created.json()["memory"]
            self.assertEqual(memory["status"], "created")
            listed = client.get("/api/memories").json()["memories"]
            self.assertTrue(any(m["content"] == "回答尽量简洁" for m in listed))
            deleted = client.delete(f"/api/memories/{memory['id']}")
            self.assertEqual(deleted.status_code, 200)
            self.assertFalse(
                any(m["id"] == memory["id"] for m in client.get("/api/memories").json()["memories"])
            )
            events = client.get("/api/audit?event_type=memory_delete&limit=1").json()["events"]
            self.assertTrue(events)
            undone = client.post(f"/api/audit/{events[0]['id']}/undo")
            self.assertEqual(undone.status_code, 200, undone.text)
            self.assertTrue(
                any(m["id"] == memory["id"] for m in client.get("/api/memories").json()["memories"])
            )
            client.delete(f"/api/memories/{memory['id']}")
            consolidated = client.post("/api/memories/consolidate")
            self.assertEqual(consolidated.status_code, 200)
            self.assertIn("stats", consolidated.json())

    def test_shared_memory_approval_api(self):
        with TestClient(self.app) as client:
            self.login(client, "admin", "admin1234")
            created = client.post(
                "/api/memories",
                json={"kind": "fact", "content": "API 审批测试", "scope": "org"},
            )
            self.assertEqual(created.status_code, 200, created.text)
            memory = created.json()["memory"]
            self.assertEqual(memory["snapshot"]["status"], "pending")
            approved = client.post(f"/api/memories/{memory['id']}/approve")
            self.assertEqual(approved.status_code, 200, approved.text)
            self.assertEqual(approved.json()["memory"]["status"], "active")
            client.delete(f"/api/memories/{memory['id']}")
            demo = TestClient(self.app)
            with demo:
                self.login(demo)
                denied = demo.post(
                    "/api/memories",
                    json={"kind": "fact", "content": "不能写全公司", "scope": "org"},
                )
                self.assertEqual(denied.status_code, 200, denied.text)
                self.assertEqual(denied.json()["memory"]["snapshot"]["status"], "pending")
                client.delete(f"/api/memories/{denied.json()['memory']['id']}")

    def test_cancel_endpoint_without_active_run(self):
        with TestClient(self.app) as client:
            self.login(client)
            conv = client.post("/api/conversations", json={"mode": "rag"}).json()["conversation"]
            resp = client.post(f"/api/conversations/{conv['id']}/cancel")
            self.assertEqual(resp.status_code, 200)
            self.assertFalse(resp.json()["cancelled"])
            client.delete(f"/api/conversations/{conv['id']}")

    def test_plugins_endpoint_includes_builtin_adapters(self):
        with TestClient(self.app) as client:
            self.login(client)
            resp = client.get("/api/plugins")
            self.assertEqual(resp.status_code, 200)
            self.assertTrue(resp.json()["enabled"])
            names = [item["name"] for item in resp.json()["plugins"]]
            self.assertIn("rag", names)
            self.assertIn("imported_agent", names)
            self.assertIn("mcp", names)
            self.assertTrue(resp.json()["capabilities"])

    def test_runtime_mapping_endpoint_starts_empty(self):
        with TestClient(self.app) as client:
            self.login(client)
            resp = client.get("/api/runtimes/me")
            self.assertEqual(resp.status_code, 200)
            self.assertIsNone(resp.json()["mapping"])

    def test_docs_site_is_served(self):
        with TestClient(self.app) as client:
            page = client.get("/docs/")
            self.assertEqual(page.status_code, 200)
            self.assertIn("星环 Chat", page.text)
            self.assertIn("research-link", page.text)
            self.assertIn("current-arch-link", page.text)
            manifest = client.get("/docs/manifest.json")
            self.assertEqual(manifest.status_code, 200)
            data = manifest.json()
            self.assertTrue(data["iterations"])
            diagram = client.get("/docs/" + data["architecture"][0]["src"])
            self.assertEqual(diagram.status_code, 200)
            self.assertIn("svg", diagram.headers["content-type"])
            research = client.get("/docs/memory-trends.html")
            self.assertEqual(research.status_code, 200)
            self.assertIn("Backlog", research.text)
            docs_js = client.get("/docs/docs.js").text
            self.assertIn("memory-trends", docs_js)
            self.assertIn("current-architecture", docs_js)
            current = client.get("/docs/current-architecture.html")
            self.assertEqual(current.status_code, 200)
            self.assertIn("当前主架构与运行栈", current.text)

    def test_health_and_meta(self):
        with TestClient(self.app) as client:
            health = client.get("/api/health")
            self.assertEqual(health.status_code, 200)
            self.assertGreaterEqual(health.json()["knowledge_bases"]["product"]["documents"], 6)
            self.assertEqual(health.json()["knowledge_bases"]["engineering"]["documents"], 4)
            meta = client.get("/api/meta")
            self.assertEqual(meta.status_code, 200)
            self.assertEqual(meta.json()["agent_engine"], "local")
            self.assertEqual(len(meta.json()["knowledge_bases"]), 5)
            self.assertEqual(meta.json()["departments"], ["产品部", "研发部", "人事部"])

    def test_login_flow_and_bad_password(self):
        with TestClient(self.app) as client:
            bad = client.post("/api/auth/login", json={"username": "demo", "password": "nope"})
            self.assertEqual(bad.status_code, 401)
            user = self.login(client)
            self.assertEqual(user["username"], "demo")
            me = client.get("/api/auth/me")
            self.assertEqual(me.status_code, 200)
            self.assertEqual(me.json()["user"]["id"], user["id"])
            self.assertEqual(client.post("/api/auth/logout").status_code, 200)
            self.assertEqual(client.get("/api/auth/me").status_code, 401)

    def test_chat_persists_and_streams(self):
        with TestClient(self.app) as client:
            self.login(client)
            conv = client.post("/api/conversations", json={"mode": "agent"}).json()["conversation"]
            self.assertEqual(conv["title"], "新的对话")
            self.assertEqual(conv["kb_id"], "product")

            resp = client.post(
                f"/api/conversations/{conv['id']}/messages",
                json={"content": "北极星项目的负责人是谁？", "mode": "agent"},
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            events = parse_sse(resp.text)
            names = [name for name, _ in events]
            self.assertIn("meta", names)
            self.assertIn("status", names)
            self.assertIn("delta", names)
            self.assertIn("done", names)

            done = dict(events)["done"]
            message = done["message"]
            self.assertEqual(message["role"], "assistant")
            self.assertIn("林晓", message["content"])
            self.assertGreater(len(message["citations"]), 0)
            self.assertEqual(message["meta"]["mode"], "agent")
            self.assertGreater(len(message["meta"]["trace"]), 2)
            by_title = {step["title"]: step for step in message["meta"]["trace"]}
            self.assertTrue(by_title["理解问题"]["code"])
            self.assertTrue(by_title["检索知识库"]["logic"])

            history = client.get(f"/api/conversations/{conv['id']}").json()
            self.assertEqual(len(history["messages"]), 2)
            self.assertEqual(history["conversation"]["title"], "北极星项目的负责人是谁？")
            self.assertTrue(history["conversation"]["title"].startswith("北极星"))

    def test_admin_pi_agent_streams_and_persists(self):
        from dataclasses import replace

        from webchat.pi_agent import PiRunResult, PiUsage

        class FakePiManager:
            def run_prompt(self, **kwargs):
                self.kwargs = kwargs
                on_event = kwargs["on_event"]
                on_event({
                    "type": "message_update",
                    "assistantMessageEvent": {"type": "text_delta", "delta": "pi "},
                })
                on_event({
                    "type": "message_update",
                    "assistantMessageEvent": {"type": "text_delta", "delta": "answer"},
                })
                on_event({"type": "agent_settled", "aborted": False})
                return PiRunResult(
                    text="pi answer",
                    usage=PiUsage(input_tokens=10, output_tokens=2, total_tokens=12),
                    session_id="pi-session",
                    session_file="/workspace/pi-sessions/session.jsonl",
                )

        fake = FakePiManager()
        original_settings = self.app.state.runner.settings
        original_manager = self.app.state.runner.pi_agent_manager
        self.app.state.runner.settings = replace(
            original_settings,
            pi_agent_enabled=True,
            pi_agent_admin_only=True,
            pi_agent_route_mode="direct",
        )
        self.app.state.runner.pi_agent_manager = fake
        try:
            with TestClient(self.app) as client:
                admin = self.login(client, "admin", "admin1234")
                conv = client.post(
                    "/api/conversations", json={"mode": "agent"}
                ).json()["conversation"]
                resp = client.post(
                    f"/api/conversations/{conv['id']}/messages",
                    json={"content": "用 pi 回答", "mode": "agent"},
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                events = parse_sse(resp.text)
                deltas = [data["text"] for name, data in events if name == "delta"]
                self.assertIn("pi ", deltas)
                self.assertIn("answer", deltas)
                done = dict(events)["done"]
                message = done["message"]
                self.assertEqual(message["content"], "pi answer")
                self.assertEqual(message["meta"]["answer_mode"], "pi_agent")
                self.assertEqual(message["meta"]["session_id"], "pi-session")
                self.assertEqual(message["meta"]["token_usage"]["total_tokens"], 12)
                self.assertEqual(fake.kwargs["user_id"], admin["id"])
        finally:
            self.app.state.runner.settings = original_settings
            self.app.state.runner.pi_agent_manager = original_manager

    def test_rename_and_delete_conversation(self):
        with TestClient(self.app) as client:
            self.login(client)
            conv = client.post("/api/conversations", json={"mode": "rag"}).json()["conversation"]
            patched = client.patch(
                f"/api/conversations/{conv['id']}", json={"title": "一个更好的标题"}
            )
            self.assertEqual(patched.status_code, 200, patched.text)
            self.assertEqual(patched.json()["conversation"]["title"], "一个更好的标题")
            self.assertEqual(
                client.get(f"/api/conversations/{conv['id']}").json()["conversation"]["title"],
                "一个更好的标题",
            )
            deleted = client.delete(f"/api/conversations/{conv['id']}")
            self.assertEqual(deleted.status_code, 200)
            self.assertEqual(client.get(f"/api/conversations/{conv['id']}").status_code, 404)

    def test_user_isolation(self):
        with TestClient(self.app) as demo:
            self.login(demo)
            conv = demo.post("/api/conversations", json={"mode": "rag"}).json()["conversation"]
            conv_id = conv["id"]
            with TestClient(self.app) as alice:
                self.login(alice, "alice", "alice1234")
                self.assertEqual(alice.get(f"/api/conversations/{conv_id}").status_code, 404)
                self.assertEqual(alice.delete(f"/api/conversations/{conv_id}").status_code, 404)
                self.assertEqual(
                    alice.post(
                        f"/api/conversations/{conv_id}/messages",
                        json={"content": "偷看", "mode": "rag"},
                    ).status_code,
                    404,
                )
                self.assertEqual(alice.get("/api/conversations").json()["conversations"], [])
            self.assertEqual(demo.get(f"/api/conversations/{conv_id}").status_code, 200)

    def test_department_kb_access_and_filtering(self):
        expected = {
            ("demo", "demo1234"): {"product", "common"},
            ("alice", "alice1234"): {"engineering", "common"},
            ("bob", "bob1234"): {"hr", "common"},
        }
        with TestClient(self.app) as client:
            for (username, password), allowed in expected.items():
                client.cookies.clear()
                self.login(client, username, password)
                catalog = client.get("/api/kbs").json()
                ids = {kb["id"] for kb in catalog["knowledge_bases"]}
                self.assertEqual(ids, allowed)
                self.assertIn(catalog["default"], allowed)

            # A user can read the common KB but not another department's KB.
            client.cookies.clear()
            self.login(client, "alice", "alice1234")
            self.assertEqual(client.get("/api/kb/overview?kb=common").status_code, 200)
            self.assertEqual(client.get("/api/kb/overview?kb=hr").status_code, 403)
            self.assertEqual(client.get("/api/kb/overview?kb=product").status_code, 403)

            # Conversations are isolated by both user and KB.
            common_conv = client.post(
                "/api/conversations", json={"mode": "rag", "kb": "common"}
            ).json()["conversation"]
            self.assertEqual(common_conv["kb_id"], "common")
            product_conv = client.post(
                "/api/conversations", json={"mode": "rag", "kb": "product"}
            )
            self.assertEqual(product_conv.status_code, 403)
            engineering = client.get("/api/conversations?kb=engineering").json()
            common = client.get("/api/conversations?kb=common").json()
            self.assertEqual(len(engineering["conversations"]), 0)
            self.assertEqual(len(common["conversations"]), 1)
            self.assertEqual(common["conversations"][0]["id"], common_conv["id"])

    def test_all_kb_mode_respects_department_visibility(self):
        with TestClient(self.app) as client:
            self.login(client)
            catalog = client.get("/api/kbs").json()
            self.assertEqual(
                {kb["id"] for kb in catalog["knowledge_bases"]},
                {"product", "common"},
            )
            conv = client.post(
                "/api/conversations", json={"mode": "rag", "kb": "all"}
            ).json()["conversation"]
            self.assertEqual(conv["kb_id"], "all")
            self.assertEqual(client.get("/api/conversations?kb=all").status_code, 200)
            for question in ("年假有几天？", "试用期多长？", "报销流程是什么？"):
                resp = client.post(
                    f"/api/conversations/{conv['id']}/messages",
                    json={"content": question, "mode": "rag"},
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                message = dict(parse_sse(resp.text))["done"]["message"]
                sources = {
                    citation.get("kb_id")
                    for citation in message.get("citations") or []
                }
                self.assertNotIn("hr", sources)
                self.assertNotIn("personal", sources)

            # Alice's all-mode contains only engineering + common; Bob's only hr + common.
            self.login(client, "alice", "alice1234")
            alice_catalog = client.get("/api/kbs").json()
            self.assertEqual(
                {kb["id"] for kb in alice_catalog["knowledge_bases"]},
                {"engineering", "common"},
            )
            self.login(client, "bob", "bob1234")
            bob_catalog = client.get("/api/kbs").json()
            self.assertEqual(
                {kb["id"] for kb in bob_catalog["knowledge_bases"]},
                {"hr", "common"},
            )

    def test_all_kb_mode_hits_personal_and_labels_cross_library_citations(self):
        with TestClient(self.app) as admin:
            self.login(admin, "admin", "admin1234")
            filename = "独有春秋战国测试.md"
            body = (
                "# 独有春秋变革测试 ZXQA\n\n"
                "独有春秋变革测试 ZXQA？铁器与牛耕推广，井田制瓦解。\n\n"
                "# 独有春秋霸主测试 ZXQB\n\n"
                "独有春秋霸主测试 ZXQB？齐桓公和晋文公是春秋战国霸主。\n"
            )
            uploaded = admin.post(
                "/api/kb/documents?kb=personal",
                files={"file": (filename, body.encode("utf-8"), "text/markdown")},
            )
            self.assertEqual(uploaded.status_code, 200, uploaded.text)
            documents = uploaded.json()["documents"]
            injected = next(
                item for item in documents if item["source_name"] == filename
            )
            conv = admin.post(
                "/api/conversations", json={"mode": "rag", "kb": "all"}
            ).json()["conversation"]
            self.assertEqual(conv["kb_id"], "all")
            try:
                for question, expected in (
                    ("独有春秋变革测试 ZXQA？", "铁器与牛耕推广"),
                    ("独有春秋霸主测试 ZXQB？", "齐桓公和晋文公"),
                ):
                    resp = admin.post(
                        f"/api/conversations/{conv['id']}/messages",
                        json={"content": question, "mode": "rag"},
                    )
                    self.assertEqual(resp.status_code, 200, resp.text)
                    message = dict(parse_sse(resp.text))["done"]["message"]
                    citations = message.get("citations") or []
                    self.assertTrue(citations, json.dumps(message, ensure_ascii=False))
                    personal_citations = [
                        item for item in citations if item.get("kb_id") == "personal"
                    ]
                    self.assertTrue(
                        personal_citations,
                        json.dumps(message, ensure_ascii=False),
                    )
                    personal = personal_citations[0]
                    self.assertEqual(personal.get("kb_name"), "个人知识库")
                    self.assertEqual(
                        personal.get("doc_id"),
                        injected["id"],
                        json.dumps(message, ensure_ascii=False),
                    )
                    self.assertTrue(str(personal.get("label", "")).startswith("个人知识库："))
                    self.assertIn(expected, personal.get("snippet") or "")
            finally:
                removed = admin.delete(
                    f"/api/kb/documents/{injected['id']}?kb=personal"
                )
                self.assertEqual(removed.status_code, 200, removed.text)
                self.assertFalse(
                    any(item["id"] == injected["id"] for item in removed.json()["documents"])
                )

    def test_imported_agent_script_execution(self):
        markdown = """---
name: 测试脚本 Agent
description: 用于端到端测试
entrypoint: run.py
runtime: python
timeout: 8
---
# 测试脚本 Agent

读取问题并返回脚本输出。
"""
        script = """import json, sys
question = sys.argv[1]
payload = json.load(sys.stdin)
hits = payload.get("context", {}).get("hits", [])
print(f"脚本收到：{question}；上下文 {len(hits)} 条 [1]")
"""
        with TestClient(self.app) as client:
            self.login(client)
            created = client.post(
                "/api/agents",
                json={
                    "markdown": markdown,
                    "files": [{"name": "run.py", "content": script}],
                },
            )
            self.assertEqual(created.status_code, 200, created.text)
            agent = created.json()["agent"]
            self.assertEqual(agent["name"], "测试脚本 Agent")
            self.assertEqual(agent["entrypoint"], "run.py")
            self.assertEqual(agent["files"], ["run.py"])
            self.assertEqual(client.get("/api/agents").json()["agents"][0]["id"], agent["id"])

            conv = client.post(
                "/api/conversations", json={"mode": "agent", "kb": "product"}
            ).json()["conversation"]
            resp = client.post(
                f"/api/conversations/{conv['id']}/messages",
                json={
                    "content": "北极星项目的负责人是谁？",
                    "mode": "agent",
                    "agent_id": agent["id"],
                },
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            done = dict(parse_sse(resp.text))["done"]
            message = done["message"]
            self.assertIn("脚本收到", message["content"])
            self.assertEqual(message["meta"]["engine"], "imported")
            self.assertEqual(message["meta"]["answer_mode"], "script")
            self.assertEqual(message["meta"]["execution"]["exit_code"], 0)
            self.assertEqual(message["meta"]["execution"]["command"], "python run.py")
            self.assertGreater(len(message["citations"]), 0)
            self.assertIn("执行脚本", [t["title"] for t in message["meta"]["trace"]])

            # Another user cannot see, run, or delete this Agent.
            with TestClient(self.app) as other:
                self.login(other, "bob", "bob1234")
                self.assertEqual(other.get(f"/api/agents/{agent['id']}").status_code, 404)
                self.assertEqual(
                    other.post(
                        f"/api/conversations/{conv['id']}/messages",
                        json={"content": "x", "mode": "agent", "agent_id": agent["id"]},
                    ).status_code,
                    404,
                )

            self.assertEqual(client.delete(f"/api/agents/{agent['id']}").status_code, 200)
            self.assertEqual(client.get(f"/api/agents/{agent['id']}").status_code, 404)

    def test_skill_import_and_nested_script_paths(self):
        skill_md = """---
name: 文档处理 Skill
description: 只包含指令和参考脚本的 Skill
---
# 文档处理 Skill

按步骤处理文档。
"""
        script = """import sys
print(f"nested script ok: {sys.argv[1]} [1]")
"""
        with TestClient(self.app) as client:
            self.login(client)
            created = client.post(
                "/api/agents",
                json={
                    "kind": "skill",
                    "markdown": skill_md,
                    "files": [{"name": "scripts/helper.py", "content": script}],
                },
            )
            self.assertEqual(created.status_code, 200, created.text)
            skill = created.json()["agent"]
            self.assertEqual(skill["kind"], "skill")
            self.assertEqual(skill["entrypoint"], "")
            self.assertEqual(skill["files"], ["scripts/helper.py"])

            # An Agent (not a Skill) auto-selects the first executable file,
            # including a nested path; the runner must materialize the directory.
            created = client.post(
                "/api/agents",
                json={
                    "kind": "agent",
                    "markdown": "---\nname: 嵌套脚本\n---\n# 嵌套脚本\n",
                    "files": [{"name": "scripts/run.py", "content": script}],
                },
            )
            self.assertEqual(created.status_code, 200, created.text)
            agent = created.json()["agent"]
            self.assertEqual(agent["kind"], "agent")
            self.assertEqual(agent["entrypoint"], "scripts/run.py")

            conv = client.post(
                "/api/conversations", json={"mode": "agent", "kb": "product"}
            ).json()["conversation"]
            resp = client.post(
                f"/api/conversations/{conv['id']}/messages",
                json={"content": "处理文档", "mode": "agent", "agent_id": agent["id"]},
            )
            done = dict(parse_sse(resp.text))["done"]["message"]
            self.assertIn("nested script ok", done["content"])
            self.assertEqual(done["meta"]["execution"]["command"], "python scripts/run.py")
            self.assertEqual(done["meta"]["agent_kind"], "agent")

            client.delete(f"/api/agents/{skill['id']}")
            client.delete(f"/api/agents/{agent['id']}")

    def test_agent_artifacts_and_authenticated_download(self):
        script = """import os
from pathlib import Path
out = Path(os.environ["AGENT_OUTPUT_DIR"])
(out / "result.txt").write_text("artifact-ok", encoding="utf-8")
print("artifact written")
"""
        with TestClient(self.app) as client:
            self.login(client)
            created = client.post(
                "/api/agents",
                json={
                    "kind": "agent",
                    "markdown": "---\nname: 产物 Agent\n---\n# 产物 Agent\n",
                    "files": [{"name": "run.py", "content": script}],
                },
            )
            self.assertEqual(created.status_code, 200, created.text)
            agent = created.json()["agent"]
            conv = client.post(
                "/api/conversations", json={"mode": "agent", "kb": "product"}
            ).json()["conversation"]
            resp = client.post(
                f"/api/conversations/{conv['id']}/messages",
                json={"content": "生成文件", "mode": "agent", "agent_id": agent["id"]},
            )
            done = dict(parse_sse(resp.text))["done"]["message"]
            execution = done["meta"]["execution"]
            self.assertTrue(execution["ran"])
            self.assertEqual([a["name"] for a in execution["artifacts"]], ["result.txt"])
            download = client.get(
                f"/api/agent-runs/{execution['run_id']}/artifacts/result.txt"
            )
            self.assertEqual(download.status_code, 200)
            self.assertEqual(download.text, "artifact-ok")
            client.delete(f"/api/agents/{agent['id']}")
            client.delete(f"/api/conversations/{conv['id']}")

    def test_agent_preflight_checks_and_download(self):
        script = """import os
from pathlib import Path
out = Path(os.environ["AGENT_OUTPUT_DIR"])
(out / "preflight.txt").write_text("ok", encoding="utf-8")
print("preflight-ok")
"""
        with TestClient(self.app) as client:
            self.login(client)
            created = client.post(
                "/api/agents",
                json={
                    "kind": "agent",
                    "markdown": "---\nname: Preflight Agent\n---\n# Preflight Agent\n",
                    "files": [{"name": "run.py", "content": script}],
                },
            ).json()["agent"]
            resp = client.post(
                f"/api/agents/{created['id']}/test",
                json={"question": "preflight"},
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            data = resp.json()
            self.assertEqual(data["status"], "ok")
            self.assertEqual({c["id"] for c in data["checks"]}, {"entrypoint", "runtime", "run", "output", "artifacts"})
            self.assertTrue(all(c["ok"] for c in data["checks"]))
            self.assertEqual(data["artifacts"][0]["name"], "preflight.txt")
            download = client.get(data["artifacts"][0]["url"])
            self.assertEqual(download.status_code, 200)
            self.assertEqual(download.text, "ok")

            prompt = client.post(
                "/api/agents",
                json={
                    "kind": "skill",
                    "markdown": "---\nname: Prompt Only\n---\n# Prompt Only\n",
                    "files": [],
                },
            ).json()["agent"]
            prompt_test = client.post(
                f"/api/agents/{prompt['id']}/test", json={"question": "test"}
            )
            self.assertEqual(prompt_test.status_code, 200)
            self.assertEqual(prompt_test.json()["status"], "prompt")
            self.assertFalse(prompt_test.json()["checks"][0]["ok"])
            client.delete(f"/api/agents/{created['id']}")
            client.delete(f"/api/agents/{prompt['id']}")

    def test_pipeline_flag_and_html_extraction(self):
        from webchat.agent import AgentRunner

        self.assertTrue(
            AgentRunner._html_from_text("```html\n<!DOCTYPE html><html><body>x</body></html>\n```").startswith("<!DOCTYPE html>")
        )
        self.assertIn("<html", AgentRunner._html_from_text("<!DOCTYPE html><html><body>x</body></html>"))
        with TestClient(self.app) as client:
            self.login(client)
            created = client.post(
                "/api/agents",
                json={
                    "kind": "skill",
                    "markdown": "---\nname: Pipeline Demo\npipeline: true\n---\n# Pipeline Demo\n",
                    "files": [{"name": "scripts/run.sh", "content": "echo ok\n"}],
                    "entrypoint": "scripts/run.sh",
                },
            )
            self.assertEqual(created.status_code, 200, created.text)
            self.assertTrue(created.json()["agent"]["pipeline"])
            client.delete(f"/api/agents/{created.json()['agent']['id']}")

    def test_multi_turn_history_is_in_prompt_and_followup_query(self):
        from kb.answer import build_prompt
        from kb.retrieval import ChunkHit, RetrievalResult
        from webchat.agent import AgentRunner

        query = AgentRunner._retrieval_query(
            "那产品负责人呢？",
            [{"role": "user", "content": "北极星项目的负责人是谁？"}],
        )
        self.assertIn("北极星项目", query)
        self.assertIn("产品负责人", query)

        hit = ChunkHit(
            chunk_id="chk_1",
            doc_id="doc_1",
            doc_title="测试文档",
            heading_path="基本信息",
            text="北极星项目的负责人是林晓。",
            score=0.1,
        )
        result = RetrievalResult(query="那产品负责人呢？", hits=[hit])
        prompt, _ = build_prompt(
            "那产品负责人呢？",
            result,
            history=[
                {"role": "user", "content": "北极星项目的负责人是谁？"},
                {"role": "assistant", "content": "负责人是林晓。"},
            ],
        )
        self.assertIn("对话历史", prompt)
        self.assertIn("负责人是林晓", prompt)

    def test_github_url_parser(self):
        from webchat.github_importer import parse_github_url

        repo = parse_github_url("https://github.com/anthropics/skills/tree/main/skills/pdf")
        self.assertEqual((repo.owner, repo.repo, repo.ref, repo.path), ("anthropics", "skills", "main", "skills/pdf"))
        blob = parse_github_url("https://github.com/o/r/blob/dev/a/SKILL.md")
        self.assertEqual((blob.ref, blob.path, blob.manifest), ("dev", "a", "SKILL.md"))
        raw = parse_github_url("https://raw.githubusercontent.com/o/r/main/a/AGENT.md")
        self.assertEqual((raw.repo, raw.ref, raw.manifest), ("r", "main", "AGENT.md"))
        with self.assertRaises(Exception):
            parse_github_url("https://example.com/o/r")

    def test_kb_graph_and_entity(self):
        with TestClient(self.app) as client:
            self.login(client)
            overview = client.get("/api/kb/overview")
            self.assertEqual(overview.status_code, 200)
            self.assertGreaterEqual(overview.json()["stats"]["entities"], 20)
            graph = client.get("/api/kb/graph").json()
            self.assertGreater(len(graph["nodes"]), 4)
            self.assertGreater(len(graph["edges"]), 3)
            node = graph["nodes"][0]
            detail = client.get(f"/api/kb/entities/{node['id']}")
            self.assertEqual(detail.status_code, 200)
            self.assertEqual(detail.json()["name"], node["name"])

    def test_registration_validation(self):
        with TestClient(self.app) as client:
            short = client.post("/api/auth/register", json={"username": "ab", "password": "123456"})
            self.assertEqual(short.status_code, 422)
            bad = client.post("/api/auth/register", json={"username": "a b", "password": "123456"})
            self.assertEqual(bad.status_code, 400)
            ok = client.post(
                "/api/auth/register",
                json={
                    "username": "new_user",
                    "password": "secret12",
                    "display_name": "新用户",
                    "department": "研发部",
                },
            )
            self.assertEqual(ok.status_code, 200, ok.text)
            self.assertEqual(ok.json()["user"]["department"], "研发部")
            self.assertEqual(client.get("/api/auth/me").status_code, 200)
            kbs = client.get("/api/kbs").json()["knowledge_bases"]
            self.assertEqual({kb["id"] for kb in kbs}, {"engineering", "common"})
            bad_department = client.post(
                "/api/auth/register",
                json={"username": "bad_dept", "password": "secret12", "department": "不存在"},
            )
            self.assertEqual(bad_department.status_code, 400)


if __name__ == "__main__":
    unittest.main()


class PiUsageApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="webchat-pi-usage-"))
        settings = Settings(
            root=ROOT,
            data_dir=cls.tmp,
            db_path=cls.tmp / "webchat.sqlite3",
            kb_path=cls.tmp / "kb.sqlite3",
            kb_config_path=ROOT / "kb.config.json",
            knowledge_dir=ROOT / "knowledge",
            static_dir=ROOT / "static",
            agent_url=None,
            agent_token=None,
            agent_timeout=10,
            session_days=7,
            secure_cookie=False,
            kb_provider="mock",
            seed_demo_users=True,
            pi_agent_enabled=True,
        )
        cls.app = create_app(settings)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_admin_sees_per_user_pi_usage(self):
        from webchat.pi_usage import PiUsageStore

        store = PiUsageStore(self.app.state.settings.db_path)
        with TestClient(self.app) as client:
            resp = client.post("/api/auth/login", json={"username": "admin", "password": "admin1234"})
            self.assertEqual(resp.status_code, 200)
            admin = resp.json()["user"]
            store.record(
                user_id=admin["id"], conversation_id="c1", total_tokens=123,
                input_tokens=100, output_tokens=23, cost_total=0.012,
            )
            data = client.get("/api/admin/pi/usage").json()
            row = next(row for row in data["users"] if row["user_id"] == admin["id"])
            self.assertEqual(row["runs"], 1)
            self.assertEqual(row["total_tokens"], 123)
            self.assertEqual(data["settings"]["max_total_tokens_per_window"], 500000)

    def test_member_cannot_read_other_pi_usage_and_sees_own(self):
        from webchat.pi_usage import PiUsageStore

        store = PiUsageStore(self.app.state.settings.db_path)
        with TestClient(self.app) as client:
            resp = client.post("/api/auth/login", json={"username": "demo", "password": "demo1234"})
            user = resp.json()["user"]
            store.record(user_id=user["id"], conversation_id="c1", total_tokens=7)
            self.assertEqual(client.get("/api/admin/pi/usage").status_code, 403)
            data = client.get("/api/pi/usage").json()
            self.assertEqual(data["summary"]["total_tokens"], 7)
            self.assertEqual(data["recent"][0]["user_id"], user["id"])
