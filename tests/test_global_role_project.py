from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from meeting_room.config import Config
from meeting_room.db import Database
from meeting_room.service import MeetingRoomService, ValidationServiceError
from tests.helpers import invite_and_join


class FakeStartup:
    def __init__(self, argv, env=None):
        self.argv = argv
        self.env = env or {}


class FakeRunner:
    """替代 LocalRoleRunner：每次拉起返回递增 session_id，记录启动请求。"""

    def __init__(self):
        self.launched = []
        self._n = 0

    def run_issued(
        self, launch_config, *, prompt, chat_id, role_dir_text=None, executable_env=None, cwd=None, add_dirs=None
    ):
        self._n += 1
        session_id = f"session-{self._n:04d}"
        self.launched.append(
            {
                "launch_config": launch_config,
                "prompt": prompt,
                "chat_id": chat_id,
                "role_dir_text": role_dir_text,
                "env": dict(executable_env or {}),
                "cwd": cwd,
                "add_dirs": add_dirs,
                "session_id": session_id,
            }
        )
        invocation = FakeStartup(["claude", "-p"], executable_env or {})
        return {"session_id": session_id, "pid": 4242, "invocation": invocation}


class GlobalRoleProjectTest(unittest.TestCase):
    def setUp(self):
        self.runner = FakeRunner()
        self.tmp_root = Path(tempfile.mkdtemp(dir=str(Path(__file__).resolve().parent), prefix="global-role-"))
        self.service = MeetingRoomService(
            Config(
                db_path=":memory:",
                dispatcher_token="dispatch",
                session_dispatch_required=True,
                local_launch_enabled=True,
                role_auth_by_name=True,
            ),
            database=Database(":memory:"),
        )
        self.service.local_dispatcher.runner = self.runner
        launch = self.service.create_launch_config(
            {"name": "claude-main", "launch_method": "claude", "model": "deepseek-v4-flash[1M]"}, "cfg-init"
        ).body["launch_config"]
        self.launch_config_id = launch["launch_config_id"]

    def tearDown(self):
        self.service.close()
        shutil.rmtree(str(self.tmp_root), ignore_errors=True)

    def _global_skill_dir(self, role_id: str) -> Path:
        role_dir = self.tmp_root / ".roles" / role_id
        role_dir.mkdir(parents=True)
        (role_dir / "SKILL.md").write_text(f"# 全局{role_id}角色\n通用契约 {role_id}。", encoding="utf-8")
        return role_dir

    def _register_role(self, role_id: str, capabilities, *, concurrency_limit: int = 2) -> None:
        self.service.register_role(
            role_id,
            None,
            capabilities,
            concurrency_limit,
            role_dir=str(self._global_skill_dir(role_id)),
            launch_config_id=self.launch_config_id,
        )

    def _project(self, name: str, *, overlay: str | None = None) -> Path:
        proj = self.tmp_root / name
        if overlay is not None:
            (proj / ".role").mkdir(parents=True)
            (proj / ".role" / "qa.md").write_text(overlay, encoding="utf-8")
        else:
            proj.mkdir(parents=True)
        return proj

    def _task(self, room_id: str, capabilities, prefix: str, *, payload=None) -> str:
        body = {"payload": payload or {"prompt": f"{prefix} 任务"}, "capabilities": capabilities}
        return self.service.create_task(
            room_id,
            body,
            f"{prefix}-req",
            idempotency_key=f"{prefix}-key",
        ).body["task"]["task_id"]

    # E.1 房间绑定 project：upsert 幂等、project 信息可见、目录不存在 422
    def test_create_room_binds_project_and_upserts_idempotently(self):
        proj = self._project("fqz")
        room = self.service.create_room({"name": "r1", "project_dir": str(proj)}, "req1").body["room"]
        self.assertEqual(room["project_id"], "fqz")
        self.assertEqual(room["project_dir"], str(proj.resolve()))
        self.assertEqual(room["project_name"], "fqz")

        room2 = self.service.create_room({"name": "r2", "project_dir": str(proj)}, "req2").body["room"]
        self.assertEqual(room2["project_id"], "fqz")
        self.assertEqual(len(self.service.repo.list_projects()), 1)

        listed = self.service.list_rooms("req3").body["rooms"]
        self.assertEqual(len(listed), 2)
        self.assertTrue(all(item["project_id"] == "fqz" and item["project_dir"] == str(proj.resolve()) for item in listed))

    def test_create_room_rejects_missing_project_dir(self):
        with self.assertRaises(ValidationServiceError):
            self.service.create_room(
                {"name": "bad", "project_dir": str(self.tmp_root / "nope")}, "req-bad"
            )

    # D.1 无 token：全局角色只按名字鉴权完成 join/accept/heartbeat/result 全链路
    def test_global_role_authenticated_by_name_only_full_cycle(self):
        self._register_role("qa", ["qa"])
        proj = self._project("fqz")
        room_id = self.service.create_room({"name": "room", "project_dir": str(proj)}, "req").body["room"]["room_id"]
        invite_and_join(self.service, room_id, "qa", None, prefix="qa")

        self.service.heartbeat_room_membership(room_id, {}, "hb-room", role_id="qa", role_token=None)
        self.service.heartbeat_role("qa", {}, "hb-role", role_token=None)

        task_id = self._task(room_id, ["qa"], "cycle")
        self.assertEqual(self.service.dispatch_once(), 1)
        accepted = self.service.accept_task(
            task_id, "acc", role_id="qa", role_token=None, idempotency_key="q-cycle-accept"
        )
        self.assertEqual(accepted.body["task"]["state"], "RUNNING")
        self.service.heartbeat_task(task_id, {}, "hb-task", role_id="qa", role_token=None)
        completed = self.service.submit_result(
            task_id,
            {"status": "SUCCEEDED", "result": {"summary": "调研完成"}},
            "res",
            role_id="qa",
            role_token=None,
            idempotency_key="q-cycle-result",
        )
        self.assertEqual(completed.body["task"]["state"], "SUCCEEDED")
        with self.assertRaises(Exception):
            self.service.accept_task(task_id, "bad", role_id="ghost", role_token=None, idempotency_key="q-cycle-bad")

    # C.3 项目契约叠加：存在时入 prompt，缺失时只用全局 SKILL.md
    def test_project_contract_overlay_merged_and_missing_is_tolerated(self):
        self._register_role("qa", ["qa"])
        proj_a = self._project("fqz", overlay="# fqz 项目对 qa 的契约\ndata_dir=data/fqz")
        room_a = self.service.create_room({"name": "a", "project_dir": str(proj_a)}, "req-a").body["room"]["room_id"]
        invite_and_join(self.service, room_a, "qa", None, prefix="a")
        self._task(room_a, ["qa"], "a")
        self.assertEqual(self.service.dispatch_once(), 1)
        record = self.runner.launched[0]
        self.assertIn("# 全局qa角色", record["role_dir_text"])
        self.assertIn("# fqz 项目对 qa 的契约", record["role_dir_text"])
        self.assertIn("data/fqz", record["role_dir_text"])

        proj_b = self._project("gb")
        room_b = self.service.create_room({"name": "b", "project_dir": str(proj_b)}, "req-b").body["room"]["room_id"]
        invite_and_join(self.service, room_b, "qa", None, prefix="b")
        self._task(room_b, ["qa"], "b")
        self.assertEqual(self.service.dispatch_once(), 1)
        record_b = self.runner.launched[1]
        self.assertIn("# 全局qa角色", record_b["role_dir_text"])
        self.assertNotIn("gb 项目对 qa 的契约", record_b["role_dir_text"])

    # C.4 每任务新会话：两次派发产生不同 session_id，cwd/add_dirs 指向房间 project_dir
    def test_each_task_gets_fresh_session_and_project_cwd(self):
        self._register_role("qa", ["qa"], concurrency_limit=2)
        proj = self._project("fqz")
        room_id = self.service.create_room({"name": "room", "project_dir": str(proj)}, "req").body["room"]["room_id"]
        invite_and_join(self.service, room_id, "qa", None, prefix="onetwo")
        task_a = self._task(room_id, ["qa"], "onetwo-a")
        task_b = self._task(room_id, ["qa"], "onetwo-b")
        self.assertEqual(self.service.dispatch_once(), 2)
        records = self.runner.launched[-2:]
        self.assertIsNone(records[0]["chat_id"])
        self.assertIsNone(records[1]["chat_id"])
        self.assertEqual(records[0]["cwd"], str(proj.resolve()))
        self.assertEqual(records[0]["add_dirs"], [str(proj.resolve())])
        self.assertEqual(records[1]["cwd"], str(proj.resolve()))
        self.assertEqual(records[1]["add_dirs"], [str(proj.resolve())])
        session_a = self.service.repo.get_task(task_a).session_id
        session_b = self.service.repo.get_task(task_b).session_id
        self.assertNotEqual(session_a, session_b)
        self.assertEqual(session_a, "session-0001")
        self.assertEqual(session_b, "session-0002")

    # E.5 缺口不阻塞：无覆盖角色任务保持 READY 且不自动开通，同队列可派发任务推进
    def test_gap_task_stays_ready_and_does_not_block_dispatch_queue(self):
        self._register_role("worker", ["work"])
        roles_before = {role.role_id for role in self.service.repo.list_roles()}

        room_gap = self.service.create_room({"name": "gap"}, "req-gap").body["room"]["room_id"]
        gap_task = self._task(room_gap, ["qa"], "gap")

        proj = self._project("w")
        room_work = self.service.create_room({"name": "w", "project_dir": str(proj)}, "req-w").body["room"]["room_id"]
        invite_and_join(self.service, room_work, "worker", None, prefix="w")
        work_task = self._task(room_work, ["work"], "w")

        self.assertEqual(self.service.dispatch_once(), 1)
        self.assertEqual(self.service.repo.get_task(work_task).state, "ASSIGNED")
        self.assertEqual(self.service.repo.get_task(gap_task).state, "READY")
        roles_after = {role.role_id for role in self.service.repo.list_roles()}
        self.assertEqual(roles_before, roles_after)

    # G 并发：同一 (role, project) 内超 limit 不选，跨 project 同角色可并行
    def test_concurrency_counted_per_role_and_project(self):
        self._register_role("qa", ["qa"], concurrency_limit=1)
        proj_a = self._project("fqz")
        proj_b = self._project("gb")
        room_a = self.service.create_room({"name": "a", "project_dir": str(proj_a)}, "req-a").body["room"]["room_id"]
        room_b = self.service.create_room({"name": "b", "project_dir": str(proj_b)}, "req-b").body["room"]["room_id"]
        invite_and_join(self.service, room_a, "qa", None, prefix="pa")
        invite_and_join(self.service, room_b, "qa", None, prefix="pb")

        a1 = self._task(room_a, ["qa"], "pa1")
        a2 = self._task(room_a, ["qa"], "pa2")
        b1 = self._task(room_b, ["qa"], "pb1")

        self.assertEqual(self.service.dispatch_once(), 2)
        self.assertEqual(self.service.repo.get_task(a1).state, "ASSIGNED")
        self.assertEqual(self.service.repo.get_task(b1).state, "ASSIGNED")
        self.assertEqual(self.service.repo.get_task(a2).state, "READY")

    # 角色 JOINED 后任务才被选中派发为 TASK_OFFER
    def test_task_offered_only_after_role_joins(self):
        self._register_role("qa", ["qa"])
        proj = self._project("fqz")
        room_id = self.service.create_room({"name": "room", "project_dir": str(proj)}, "req").body["room"]["room_id"]
        task_id = self._task(room_id, ["qa"], "join-gate")
        invited = self.service.invite_room_members(
            room_id,
            {"role_ids": ["qa"], "context": {"source": "test"}},
            "inv-req",
            idempotency_key="join-gate-invite",
        )
        with self.service.db.read() as conn:
            offers = conn.execute(
                "SELECT count(*) AS c FROM outbox WHERE kind='TASK_OFFER' AND aggregate_id=?", (task_id,)
            ).fetchone()["c"]
        self.assertEqual(offers, 0)
        self.assertEqual(self.service.dispatch_once(), 0)
        self.assertEqual(self.service.repo.get_task(task_id).state, "READY")

        member = invited.body["members"][0]
        self.service.join_room(
            room_id,
            {"invitation_id": member["invitation_id"]},
            "join-req",
            role_id="qa",
            role_token=None,
            idempotency_key="join-gate-join",
        )
        self.assertEqual(self.service.dispatch_once(), 1)
        self.assertEqual(self.service.repo.get_task(task_id).state, "ASSIGNED")
        with self.service.db.read() as conn:
            offer = conn.execute(
                "SELECT status FROM outbox WHERE kind='TASK_OFFER' AND aggregate_id=?", (task_id,)
            ).fetchone()
        self.assertEqual(offer["status"], "DELIVERED")


if __name__ == "__main__":
    unittest.main()