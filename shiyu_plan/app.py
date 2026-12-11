"""插件应用：安装配队接管补丁，并作为配队编辑器的入口。

作为「应用运行」里的一个独立应用出现。运行它等于一次自检：告诉用户今天
用哪一期、三间分别会用作者的默认配置还是他自己的，不碰游戏窗口。
真正的编辑入口是设置齿轮（见 app_setting.py）。
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from one_dragon.base.operation.application.application_const import DEFAULT_GROUP_ID
from one_dragon.base.operation.operation_node import operation_node
from one_dragon.base.operation.operation_round_result import OperationRoundResult
from zzz_od.application.zzz_application import ZApplication

from . import const, patcher
from .agent_names import display_agent_list
from .plan_store import get_default_file, resolve_current

if TYPE_CHECKING:
    from zzz_od.context.zzz_context import ZContext


class ShiyuPlanApp(ZApplication):

    """装补丁 + 自检今天的配队计划，不需要游戏窗口。"""

    def __init__(self, ctx: ZContext, instance_idx: int | None = None,
                 group_id: str = DEFAULT_GROUP_ID) -> None:
        ZApplication.__init__(
            self,
            ctx=ctx,
            app_id=const.APP_ID,
            op_name=const.APP_NAME,
            need_check_game_win=False,
        )
        self._instance_idx: int = (
            instance_idx if instance_idx is not None else ctx.current_instance_idx
        )
        self._group_id: str = group_id

    @operation_node(name="安装配队补丁并自检今天的计划", is_start_node=True)
    def install_and_check(self) -> OperationRoundResult:
        try:
            patcher.install()
        except Exception:
            return self.round_fail("配队补丁安装失败，本次走原版配队，详见日志")

        resolved = resolve_current()
        if resolved is None:
            return self.round_success(
                status=(
                    "今天没有可用的配队推荐，第五间走原版自动配队。"
                    f"默认配置：{get_default_file()}"
                )
            )

        parts: list[str] = []
        for room in resolved.rooms:
            if room.source == "none":
                parts.append(f"第{room.room}间: 原版自动配队")
                continue
            source = "我的" if room.source == "user" else "默认"
            labels: list[str] = []
            for team in room.teams:
                text = display_agent_list(team.agents)
                if text:
                    labels.append(text)
            joined = " > ".join(labels) if labels else "空"
            parts.append(f"第{room.room}间({source}): {joined}")

        return self.round_success(
            status=(
                f"第 {resolved.label} 期 {resolved.range_text()}；" + "；".join(parts)
            )
        )
