"""演练会话状态管理：录入场景、推进时钟、故障注入、重排计划。"""
from __future__ import annotations

from threading import Lock

from .scheduler import (
    EPS,
    PlanEntry,
    Port,
    Scenario,
    build_greedy_plan,
    plan_derate,
    round6,
)


class ServiceError(Exception):
    def __init__(self, status_code: int, message: str, detail: dict | None = None):
        self.status_code = status_code
        self.detail = detail
        super().__init__(message)


class DrillService:
    def __init__(self) -> None:
        self._lock = Lock()
        self.scn: Scenario | None = None
        self.plan_feasible: bool = False
        self.plan_entries: list[PlanEntry] = []
        self.plan_reason: dict | None = None
        self.event_log: list[dict] = []

    # ------------------------------------------------------------------ #
    def reset(self) -> None:
        with self._lock:
            self.scn = None
            self.plan_feasible = False
            self.plan_entries = []
            self.plan_reason = None
            self.event_log = []

    def configure(self, budget: float, ports_in: list[dict]) -> dict:
        with self._lock:
            if budget <= 0:
                raise ServiceError(422, "供电预算必须为正数。")
            if not ports_in:
                raise ServiceError(422, "至少需要录入一个端口。")
            ids = [p["id"] for p in ports_in]
            if len(set(ids)) != len(ids):
                raise ServiceError(422, "端口 id 不允许重复。")

            scn = Scenario(budget=round6(budget))
            online_steady = 0.0
            for item in ports_in:
                pid = str(item["id"])
                role = item["role"]
                steady = round6(float(item["steady_power"]))
                if steady < 0:
                    raise ServiceError(422, f"端口 {pid} 功率不能为负。")
                if role == "ONLINE":
                    scn.ports[pid] = Port(id=pid, role="ONLINE", steady_power=steady,
                                          status="ONLINE")
                    online_steady = round6(online_steady + steady)
                elif role == "RECOVER":
                    peak = round6(float(item["peak_power"]))
                    duration = round6(float(item["startup_duration"]))
                    if peak + EPS < steady:
                        raise ServiceError(
                            422,
                            f"端口 {pid} 的启动峰值 {peak}W 不能小于稳态功率 {steady}W。",
                        )
                    if duration < 0:
                        raise ServiceError(422, f"端口 {pid} 的启动时长不能为负。")
                    scn.ports[pid] = Port(
                        id=pid, role="RECOVER", steady_power=steady,
                        peak_power=peak, startup_duration=duration, status="OFF",
                    )
                else:
                    raise ServiceError(422, f"端口 {pid} 的 role 必须是 ONLINE 或 RECOVER。")

            if online_steady > budget + EPS:
                raise ServiceError(
                    422,
                    f"原有在线端口持续供电合计 {online_steady}W，已超过预算 {budget}W。",
                )
            self.scn = scn
            self.event_log = [{
                "at": scn.now, "event": "CONFIGURED",
                "detail": {"budget": budget, "online_draw": online_steady},
            }]
            self._replan_locked()
            # 立即加开所有 power_on_at=0 的端口
            self._apply_due_power_ons([])
            return self._snapshot_locked()

    # ------------------------------------------------------------------ #
    def advance(self, minutes: float) -> dict:
        with self._lock:
            self._require_scenario()
            if minutes <= 0:
                raise ServiceError(422, "推进时长必须为正数。")
            target = round6(self.scn.now + minutes)
            events = []
            # 先按计划把到点（含当前时刻）的端口上电
            self._apply_due_power_ons(events)
            # 逐事件推进：启动结束 / 计划上电，保证每次重排基于实际占用
            while True:
                finish_events = [
                    p.finish_at for p in self.scn.starting_ports()
                    if p.finish_at is not None and p.finish_at <= target + EPS
                ]
                due_plan = [
                    e.power_on_at for e in self.plan_entries
                    if e.power_on_at > self.scn.now + EPS and e.power_on_at <= target + EPS
                    and self.scn.ports[e.port_id].status == "OFF"
                ]
                milestones = finish_events + due_plan
                if not milestones:
                    break
                nxt = round6(min(milestones))
                self.scn.now = nxt
                self._settle_finishes(events)
                self._apply_due_power_ons(events)
            self.scn.now = target
            self._settle_finishes(events)
            self.event_log.append({"at": target, "event": "CLOCK_ADVANCE",
                                   "detail": {"events": events}})
            # 时钟推进后同样尝试贪心补开（例如故障导致计划失效后的空档）
            self._replan_locked()
            self._apply_due_power_ons(events)
            return self._snapshot_locked()

    def fault(self, port_id: str) -> dict:
        with self._lock:
            self._require_scenario()
            p = self.scn.ports.get(port_id)
            if p is None:
                raise ServiceError(404, f"端口 {port_id} 不存在。")
            if p.status != "STARTING":
                raise ServiceError(
                    400,
                    f"仅正在启动（STARTING）的端口可报故障，当前 {port_id} 状态为 {p.status}。",
                )
            p.status = "FAILED"
            self.event_log.append({
                "at": self.scn.now, "event": "PORT_FAULT",
                "detail": {"port_id": port_id, "powered_on_at": p.powered_on_at},
            })
            p.powered_on_at = None
            p.finish_at = None
            # 后续计划按实际占用重排
            self._replan_locked()
            self._apply_due_power_ons([])
            return self._snapshot_locked()

    def snapshot(self) -> dict:
        with self._lock:
            self._require_scenario()
            return self._snapshot_locked()

    # ------------------------------------------------------------------ #
    def derate(self, new_budget: float, shed_candidates: list[str],
               coverage_groups: list[list[str]]) -> dict:
        """电源降额：在给定可断名单中选最少端口断电，满足新预算与覆盖保障。

        校验或求解失败时抛 ServiceError，场景（预算、端口状态、计划）保持原样。
        成功时预算、断电、后续计划一起生效，并返回断电名单。
        """
        with self._lock:
            self._require_scenario()
            scn = self.scn
            new_budget = round6(float(new_budget))
            if new_budget <= 0:
                raise ServiceError(422, "新供电预算必须为正数。")
            if new_budget >= scn.budget - EPS:
                raise ServiceError(
                    422,
                    f"降额预算 {new_budget}W 必须低于当前预算 {scn.budget}W；"
                    "如需扩容请重新录入场景。",
                )

            if len(shed_candidates) > 16:
                raise ServiceError(
                    422,
                    f"可断端口最多 16 个，当前提交 {len(shed_candidates)} 个。",
                )
            if not shed_candidates:
                raise ServiceError(422, "可断端口名单不能为空。")
            if len(set(shed_candidates)) != len(shed_candidates):
                raise ServiceError(422, "可断端口名单不允许重复。")
            for pid in shed_candidates:
                p = scn.ports.get(pid)
                if p is None:
                    raise ServiceError(404, f"可断端口 {pid} 不存在。")
                if p.role != "RECOVER":
                    raise ServiceError(
                        422, f"可断端口 {pid} 是原有在线端口，不在待恢复名单内。")
                if not self._is_powered(p):
                    raise ServiceError(
                        422,
                        f"可断端口 {pid} 当前状态为 {p.status}，"
                        "仅原先列为待恢复、目前正在供电的端口可被断电。",
                    )
            if not coverage_groups:
                raise ServiceError(422, "至少需要提供一组必须保住的 AP 覆盖组。")
            for gi, group in enumerate(coverage_groups):
                if not group:
                    raise ServiceError(422, f"覆盖组 #{gi + 1} 不能为空。")
                if len(set(group)) != len(group):
                    raise ServiceError(422, f"覆盖组 #{gi + 1} 内端口号不允许重复。")
                for pid in group:
                    if pid not in scn.ports:
                        raise ServiceError(
                            404, f"覆盖组 #{gi + 1} 中的端口 {pid} 不存在。")

            result = plan_derate(scn, new_budget, shed_candidates, coverage_groups)
            pre_draw = scn.current_draw()
            if not result.feasible:
                raise ServiceError(
                    409,
                    result.reason["message"] if result.reason else "无法生成降额方案。",
                    detail={
                        "reason": result.reason,
                        "current_draw": pre_draw,
                        "budget": scn.budget,
                    },
                )

            # ---- 全部校验通过后才落盘：预算、断电、计划一起生效 ----
            old_budget = scn.budget
            shed_at = scn.now
            for pid in result.shed_ports:
                p = scn.ports[pid]
                p.status = "SHED"
                p.powered_on_at = None
                p.finish_at = None
            scn.budget = new_budget
            self.event_log.append({
                "at": shed_at,
                "event": "POWER_DERATE",
                "detail": {
                    "old_budget": old_budget,
                    "new_budget": new_budget,
                    "pre_draw": pre_draw,
                    "shed_ports": list(result.shed_ports),
                    "shed_power": result.shed_power,
                    "required_reduction": result.required_reduction,
                    "coverage": result.coverage,
                },
            })
            # 卸载端口退出本轮，其余待恢复端口按新预算重排
            self._replan_locked()
            self._apply_due_power_ons([])

            snap = self._snapshot_locked()
            snap["derate"] = {
                "old_budget": old_budget,
                "new_budget": new_budget,
                "pre_draw": pre_draw,
                "shed_ports": list(result.shed_ports),
                "shed_power": result.shed_power,
                "required_reduction": result.required_reduction,
                "coverage": result.coverage,
            }
            return snap

    @staticmethod
    def _is_powered(port: Port) -> bool:
        """端口当前是否正在供电：启动中（按峰值）或已稳态（按稳态）。"""
        return port.status in ("STARTING", "STEADY")

    # ------------------------------------------------------------------ #
    def _require_scenario(self) -> None:
        if self.scn is None:
            raise ServiceError(409, "尚未录入演练场景，请先调用 POST /scenario。")

    def _replan_locked(self) -> None:
        result = build_greedy_plan(self.scn)
        self.plan_feasible = result.feasible
        self.plan_entries = result.entries
        self.plan_reason = None if result.feasible else {
            "stalled_at": result.stalled_at,
            **result.reason,
        }
        if not result.feasible:
            self.event_log.append({
                "at": self.scn.now, "event": "NO_FEASIBLE_PLAN",
                "detail": self.plan_reason,
            })

    def _apply_due_power_ons(self, events: list[dict]) -> None:
        """把计划表中 power_on_at <= now 的 OFF 端口实际上电。"""
        for e in self.plan_entries:
            p = self.scn.ports[e.port_id]
            if p.status == "OFF" and e.power_on_at <= self.scn.now + EPS:
                p.status = "STARTING"
                p.powered_on_at = e.power_on_at
                p.finish_at = e.finish_at
                events.append({"at": e.power_on_at, "event": "POWER_ON",
                               "port_id": p.id})
                self.event_log.append({
                    "at": e.power_on_at, "event": "POWER_ON",
                    "detail": {"port_id": p.id, "peak_power": p.peak_power,
                               "startup_duration": p.startup_duration},
                })

    def _settle_finishes(self, events: list[dict]) -> None:
        for p in self.scn.starting_ports():
            if p.finish_at is not None and self.scn.now >= p.finish_at - EPS:
                p.status = "STEADY"
                events.append({"at": self.scn.now, "event": "STEADY",
                               "port_id": p.id})
                self.event_log.append({
                    "at": self.scn.now, "event": "STEADY",
                    "detail": {"port_id": p.id, "steady_power": p.steady_power},
                })

    # ------------------------------------------------------------------ #
    def _snapshot_locked(self) -> dict:
        scn = self.scn
        ports = []
        for p in sorted(scn.ports.values(), key=lambda x: x.id):
            ports.append({
                "id": p.id,
                "role": p.role,
                "status": p.status,
                "steady_power": p.steady_power,
                "peak_power": p.peak_power,
                "startup_duration": p.startup_duration,
                "powered_on_at": p.powered_on_at,
                "finish_at": p.finish_at,
                "current_draw": p.draw_at(scn.now),
            })
        return {
            "clock": round6(scn.now),
            "budget": scn.budget,
            "current_draw": scn.current_draw(),
            "headroom": round6(scn.budget - scn.current_draw()),
            "plan": {
                "feasible": self.plan_feasible,
                "power_on_schedule": [
                    {
                        "port_id": e.port_id,
                        "power_on_at": e.power_on_at,
                        "finish_at": e.finish_at,
                        "peak_power": e.peak_power,
                        "steady_power": e.steady_power,
                    }
                    for e in self.plan_entries
                ],
                "reason": self.plan_reason,
            },
            "ports": ports,
            "events": list(self.event_log),
        }


service = DrillService()
