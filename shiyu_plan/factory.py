"""插件工厂：应用发现入口，同时在这里安装配队补丁。

补丁必须在扫描完游戏内预备编队、真正调用 _select_shiyu_teams 之前装好。
工厂在上下文初始化阶段被加载，早于任何应用运行，是最稳的安装时机。
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from one_dragon.base.operation.application.application_config import ApplicationConfig
from one_dragon.base.operation.application.application_factory import ApplicationFactory
from one_dragon.utils.log_utils import log

from . import const, patcher
from .app import ShiyuPlanApp
from .config import ShiyuPlanConfig

if TYPE_CHECKING:
    from zzz_od.context.zzz_context import ZContext


def _try_install() -> None:
    """装补丁；失败只记日志，不影响插件本身可用。"""
    try:
        patcher.install()
    except Exception:
        log.warning("人工|智能防卫战配队 补丁安装失败，本次运行走原版配队", exc_info=True)


class ShiyuPlanFactory(ApplicationFactory):

    def __init__(self, ctx: ZContext) -> None:
        ApplicationFactory.__init__(self, const)
        self.ctx: ZContext = ctx
        # 早装一次：即使维护者从不点开这个应用，一键运行也能接管第五间。
        # 装不上（原版改了函数名等）只降级成「不接管」，不该拖垮插件加载。
        _try_install()

    def create_application(self, instance_idx: int, group_id: str) -> ShiyuPlanApp:
        _try_install()
        return ShiyuPlanApp(self.ctx, instance_idx=instance_idx, group_id=group_id)

    def create_config(self, instance_idx: int, group_id: str) -> ApplicationConfig:
        return ShiyuPlanConfig(instance_idx=instance_idx, group_id=group_id)
