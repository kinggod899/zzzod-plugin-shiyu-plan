"""设置提供者：把配队计划编辑器挂到本应用的齿轮上。"""
from __future__ import annotations

from one_dragon_qt.services.app_setting.app_setting_provider import (
    AppSettingProvider,
    SettingType,
)

from .const import APP_ID


class ShiyuPlanAppSetting(AppSettingProvider):

    app_id = APP_ID
    setting_type = SettingType.INTERFACE

    @staticmethod
    def get_setting_cls() -> type:
        from .editor_interface import ShiyuPlanEditorInterface

        return ShiyuPlanEditorInterface
