"""PoE 交换机复电演练 API。"""
from __future__ import annotations

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator

from .service import ServiceError, service

app = FastAPI(
    title="PoE 复电演练 API",
    version="1.1.0",
    description=(
        "录入供电预算、在线端口功率与待恢复端口的启动峰值/启动时长/稳态功率，"
        "在任一时刻总功率不超预算的前提下，贪心生成各端口上电时间；"
        "支持推进模拟时钟、启动故障注入，以及 PoE 交换机电源降额演练"
        "（在新预算下断电最少端口并保住 AP 覆盖组），故障/降额后按实际占用重排。"
    ),
)


@app.exception_handler(ServiceError)
async def service_error_handler(_request, exc: ServiceError):
    content = {"error": str(exc)}
    if exc.detail is not None:
        content["detail"] = exc.detail
    return JSONResponse(status_code=exc.status_code, content=content)


# ---------------------------------------------------------------------------
class PortIn(BaseModel):
    id: str = Field(..., min_length=1, description="端口标识")
    role: str = Field(..., description="ONLINE=原有在线端口；RECOVER=待恢复端口")
    steady_power: float = Field(..., ge=0, description="稳态功率 W")
    peak_power: float = Field(0.0, ge=0, description="启动峰值 W（待恢复端口）")
    startup_duration: float = Field(0.0, ge=0, description="启动时长，模拟分钟")

    @field_validator("role")
    @classmethod
    def _role_ok(cls, v: str) -> str:
        if v not in ("ONLINE", "RECOVER"):
            raise ValueError("role 必须是 ONLINE 或 RECOVER")
        return v


class ScenarioIn(BaseModel):
    budget: float = Field(..., gt=0, description="供电预算 W")
    ports: list[PortIn] = Field(..., min_length=1)


class AdvanceIn(BaseModel):
    minutes: float = Field(..., gt=0, description="推进的模拟分钟数")


class DerateIn(BaseModel):
    new_budget: float = Field(..., gt=0, description="降额后的新供电预算 W（须低于当前预算）")
    shed_candidates: list[str] = Field(
        ...,
        description="可断端口名单（最多 16 个），仅接受原先列为待恢复且当前正在供电的端口",
    )
    coverage_groups: list[list[str]] = Field(
        ..., min_length=1,
        description="必须保住的 AP 覆盖组，每组用端口号列表表示；各组可重叠",
    )


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/scenario")
def configure(body: ScenarioIn):
    """录入演练场景并立即生成首轮贪心计划。"""
    return service.configure(
        budget=body.budget,
        ports_in=[m.model_dump() for m in body.ports],
    )


@app.post("/clock/advance")
def advance(body: AdvanceIn):
    """推进模拟时钟；到点自动上电、启动结束转稳态，并重排后续计划。"""
    return service.advance(body.minutes)


@app.post("/ports/{port_id}/fault")
def fault(port_id: str):
    """让正在启动的端口报故障：断电退出本轮，其余端口照常运行并重排。"""
    return service.fault(port_id)


@app.post("/derate")
def derate(body: DerateIn):
    """电源降额：在新预算下断电最少端口，保住每个 AP 覆盖组，并重排后续计划。

    成功时预算、断电与后续计划一起生效，返回断电名单；输入有误或无解时
    返回 4xx 与原因，预算、端口状态和计划保持原样。
    """
    return service.derate(
        new_budget=body.new_budget,
        shed_candidates=body.shed_candidates,
        coverage_groups=body.coverage_groups,
    )



@app.get("/state")
def get_state():
    """查看当前时钟、功率占用、计划与全部端口状态。"""
    return service.snapshot()


@app.post("/reset")
def reset():
    """清空演练会话。"""
    service.reset()
    return {"status": "reset"}
