"""应用配置。

配队数据不放这里：它在 plugin_data/shiyu_plan/plans.yml，由编辑器维护。
配置只承担「这个应用存在、可被运行列表找到」的职责。
"""
from __future__ import annotations

from one_dragon.base.operation.application.application_config import ApplicationConfig

from . import const


class ShiyuPlanConfig(ApplicationConfig):

    def __init__(self, instance_idx: int, group_id: str) -> None:
        ApplicationConfig.__init__(
            self,
            app_id=const.APP_ID,
            instance_idx=instance_idx,
            group_id=group_id,
        )
