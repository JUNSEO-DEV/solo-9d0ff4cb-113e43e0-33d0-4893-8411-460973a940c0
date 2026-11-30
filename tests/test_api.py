"""HTTP API 层自测：路由、校验、端到端复电/时钟/故障流程。

运行（本机已把 fastapi 等依赖装在 /tmp/pylibs）：
    PYTHONPATH=/tmp/pylibs python3 -m unittest tests.test_api -v
Docker 镜像内可改为：python -m unittest discover -s tests
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from starlette.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402
from app.service import service  # noqa: E402

client = TestClient(app)

DEMO_SCENARIO = {
    "budget": 400,
    "ports": [
        {"id": "O1", "role": "ONLINE", "steady_power": 60},
        {"id": "O2", "role": "ONLINE", "steady_power": 30},
        {"id": "C1", "role": "RECOVER", "peak_power": 90,
         "startup_duration": 4, "steady_power": 60},
        {"id": "C2", "role": "RECOVER", "peak_power": 75,
         "startup_duration": 2, "steady_power": 55},
        {"id": "C3", "role": "RECOVER", "peak_power": 105,
         "startup_duration": 3, "steady_power": 40},
        {"id": "C4", "role": "RECOVER", "peak_power": 95,
         "startup_duration": 5, "steady_power": 30},
    ],
}


class TestApi(unittest.TestCase):
    def setUp(self):
        service.reset()

    def test_health(self):
        r = client.get("/health")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "ok")

    def test_state_before_configure_returns_409(self):
        r = client.get("/state")
        self.assertEqual(r.status_code, 409)

    def test_validation_peak_below_steady(self):
        r = client.post("/scenario", json={
            "budget": 300,
            "ports": [
                {"id": "C1", "role": "RECOVER", "steady_power": 80,
                 "peak_power": 70, "startup_duration": 2},
            ],
        })
        self.assertEqual(r.status_code, 422)
        self.assertIn("峰值", r.json()["error"])

    def test_online_overflow_rejected(self):
        r = client.post("/scenario", json={
            "budget": 100,
            "ports": [{"id": "O1", "role": "ONLINE", "steady_power": 120}],
        })
        self.assertEqual(r.status_code, 422)

    def test_duplicate_port_id_rejected(self):
        r = client.post("/scenario", json={
            "budget": 300,
            "ports": [
                {"id": "X", "role": "ONLINE", "steady_power": 10},
                {"id": "X", "role": "RECOVER", "steady_power": 10,
                 "peak_power": 12, "startup_duration": 1},
            ],
        })
        self.assertEqual(r.status_code, 422)

    def test_end_to_end_power_recovery(self):
        r = client.post("/scenario", json=DEMO_SCENARIO)
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertTrue(body["plan"]["feasible"])
        status = {p["id"]: p["status"] for p in body["ports"]}
        self.assertEqual(status["C1"], "STARTING")
        self.assertEqual(status["C4"], "OFF")
        self.assertLessEqual(body["current_draw"], 400)

        r = client.post("/clock/advance", json={"minutes": 3})
        body = r.json()
        self.assertEqual(body["clock"], 3)
        status = {p["id"]: p["status"] for p in body["ports"]}
        self.assertEqual(status["C3"], "STEADY")
        self.assertEqual(status["C4"], "STARTING")

    def test_fault_then_replan(self):
        client.post("/scenario", json=DEMO_SCENARIO)
        client.post("/clock/advance", json={"minutes": 1})
        r = client.post("/ports/C1/fault")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(next(p for p in body["ports"] if p["id"] == "C1")["status"],
                         "FAILED")
        # 已上电的其他端口照常运行
        self.assertEqual(next(p for p in body["ports"] if p["id"] == "C2")["status"],
                         "STARTING")
        # 重复故障 / 对不存在端口报故障均报错
        self.assertEqual(client.post("/ports/C1/fault").status_code, 400)
        self.assertEqual(client.post("/ports/nope/fault").status_code, 404)

    def test_infeasible_keeps_ports_off(self):
        r = client.post("/scenario", json={
            "budget": 200,
            "ports": [
                {"id": "O1", "role": "ONLINE", "steady_power": 90},
                {"id": "C1", "role": "RECOVER", "peak_power": 80,
                 "startup_duration": 2, "steady_power": 70},
                {"id": "C2", "role": "RECOVER", "peak_power": 80,
                 "startup_duration": 2, "steady_power": 70},
            ],
        })
        body = r.json()
        self.assertFalse(body["plan"]["feasible"])
        self.assertEqual(body["plan"]["reason"]["code"], "STEADY_OVERFLOW")
        self.assertTrue(all(
            p["status"] == "OFF"
            for p in body["ports"] if p["role"] == "RECOVER"
        ))

    def test_advance_validation(self):
        client.post("/scenario", json=DEMO_SCENARIO)
        self.assertEqual(
            client.post("/clock/advance", json={"minutes": 0}).status_code, 422)


class TestDerateApi(unittest.TestCase):
    def setUp(self):
        service.reset()
        client.post("/scenario", json=DEMO_SCENARIO)
        client.post("/clock/advance", json={"minutes": 3})  # 当前占用 370W

    def test_derate_success(self):
        r = client.post("/derate", json={
            "new_budget": 200,
            "shed_candidates": ["C1", "C3", "C4"],
            "coverage_groups": [["O1"], ["C2"]],
        })
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["budget"], 200)
        self.assertEqual(body["derate"]["shed_ports"], ["C1", "C4"])
        status = {p["id"]: p["status"] for p in body["ports"]}
        self.assertEqual(status["C1"], "SHED")
        self.assertEqual(status["C4"], "SHED")
        self.assertLessEqual(body["current_draw"], 200 + 1e-9)
        self.assertIn("POWER_DERATE", [e["event"] for e in body["events"]])

    def test_derate_rejects_non_powered_candidate(self):
        # 4 个待恢复端口都在供电时，用未录入的端口号触发候选校验；
        # 另在服务层测试中覆盖“已转稳态/启动中才可断”的规则。
        r = client.post("/derate", json={
            "new_budget": 200,
            "shed_candidates": ["C1", "NOPE"],
            "coverage_groups": [["O1"]],
        })
        self.assertEqual(r.status_code, 404)
        self.assertIn("NOPE", r.json()["error"])
        # 原有在线端口不能出现在可断名单里
        r = client.post("/derate", json={
            "new_budget": 200,
            "shed_candidates": ["O1"],
            "coverage_groups": [["O2"]],
        })
        self.assertEqual(r.status_code, 422)
        self.assertIn("在线", r.json()["error"])

    def test_derate_rejects_over_16_candidates(self):
        r = client.post("/derate", json={
            "new_budget": 200,
            "shed_candidates": [f"P{i}" for i in range(17)],
            "coverage_groups": [["O1"]],
        })
        self.assertEqual(r.status_code, 422)
        self.assertIn("16", r.json()["error"])

    def test_derate_requires_coverage_group(self):
        r = client.post("/derate", json={
            "new_budget": 200,
            "shed_candidates": ["C1"],
            "coverage_groups": [],
        })
        self.assertEqual(r.status_code, 422)

    def test_derate_unknown_coverage_port_404(self):
        r = client.post("/derate", json={
            "new_budget": 200,
            "shed_candidates": ["C1"],
            "coverage_groups": [["O1", "GHOST"]],
        })
        self.assertEqual(r.status_code, 404)

    def test_derate_unsolvable_keeps_state(self):
        before = client.get("/state").json()
        r = client.post("/derate", json={
            "new_budget": 50,
            "shed_candidates": ["C1", "C4"],
            "coverage_groups": [["O1"]],
        })
        self.assertEqual(r.status_code, 409)
        body = r.json()
        self.assertEqual(body["detail"]["reason"]["code"],
                         "INSUFFICIENT_SHEDDABLE_POWER")
        after = client.get("/state").json()
        self.assertEqual(before["budget"], after["budget"])
        self.assertEqual(before["plan"], after["plan"])
        self.assertEqual(
            {p["id"]: p["status"] for p in before["ports"]},
            {p["id"]: p["status"] for p in after["ports"]},
        )


if __name__ == "__main__":
    unittest.main()
