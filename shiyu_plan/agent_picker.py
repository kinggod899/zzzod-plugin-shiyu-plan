"""按职业分组铺开的代理人选择墙。

为什么不用下拉：代理人六十多个，下拉里逐个翻太慢。这里按职业分组铺开，
一眼扫到目标，点一下直接加入当前推荐；已在推荐里的人会置灰，避免重复点。

用 PushButton 而不是自绘 QFrame+QLabel：自绘在真实环境里文字不渲染
（框在、字没了），标准按钮的文字绘制走框架，稳定。
"""
from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QGridLayout,
    QHBoxLayout,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import CaptionLabel, CardWidget, PushButton, StrongBodyLabel

# 每行摆几个代理人；再多会超出窗口宽度
COLUMNS = 10
# 按钮固定尺寸：中文名 2~4 字都放得下，排布也整齐
CHIP_WIDTH = 76
CHIP_HEIGHT = 30


class AgentPicker(CardWidget):

    """按职业分组铺开的代理人选择墙。"""

    def __init__(self, grouped: list[tuple[str, list[tuple[str, str]]]],
                 on_pick: Callable[[str], None]) -> None:
        CardWidget.__init__(self)
        # 允许纵向伸展：所在分页有富余空间时把高度吃满，而不是被压成一条
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Expanding)

        self._on_pick = on_pick
        self._buttons: dict[str, PushButton] = {}
        self._chosen: set[str] = set()

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 12, 16, 12)
        root.setSpacing(8)
        root.addWidget(StrongBodyLabel("选代理人"))
        root.addWidget(CaptionLabel(
            "点一下加进上面选中的那条推荐；已经在里面的会置灰。"
        ))

        # 内容放进滚动区：职业多、角色多时不能让下面的按钮被挤掉
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        scroll.setStyleSheet("QScrollArea { background: transparent; }")
        # 七组职业最多「强攻」19 人（10 列 → 2 行），叠起来约 231px。
        # 这里只给「墙自身」设一个不压缩的下限，页面对不齐时整页滚动，
        # 不在这里硬塞高度（硬塞会把同页其它控件挤到重叠）。
        scroll.setMinimumHeight(240)

        content = QWidget()
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(6)

        for type_name, items in grouped:
            group_row = QHBoxLayout()
            group_row.setSpacing(8)
            label = StrongBodyLabel(type_name)
            label.setFixedWidth(48)
            label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignTop)
            group_row.addWidget(label)

            grid_host = QWidget()
            grid = QGridLayout(grid_host)
            grid.setContentsMargins(0, 0, 0, 0)
            grid.setSpacing(6)
            for idx, (agent_id, name) in enumerate(items):
                button = PushButton(name)
                button.setFixedSize(CHIP_WIDTH, CHIP_HEIGHT)
                button.clicked.connect(
                    lambda _checked=False, aid=agent_id: self._pick(aid)
                )
                grid.addWidget(button, idx // COLUMNS, idx % COLUMNS)
                self._buttons[agent_id] = button
            group_row.addWidget(grid_host, stretch=1)
            content_layout.addLayout(group_row)

        content_layout.addStretch(1)
        scroll.setWidget(content)
        root.addWidget(scroll, stretch=1)

    def _pick(self, agent_id: str) -> None:
        if agent_id in self._chosen:
            return
        self._on_pick(agent_id)

    def set_selected_agents(self, agent_ids: list[str]) -> None:
        """把当前推荐里已有的代理人标成选中态（置灰不可点）。"""
        chosen = {aid for aid in agent_ids if aid in self._buttons}
        if chosen == self._chosen:
            return
        self._chosen = chosen
        for agent_id, button in self._buttons.items():
            button.setEnabled(agent_id not in chosen)

    def set_pick_enabled(self, enabled: bool) -> None:
        """没有可编辑的推荐时整体禁用，避免加到不知道哪一条上。"""
        if not enabled:
            for button in self._buttons.values():
                button.setEnabled(False)
            return
        for agent_id, button in self._buttons.items():
            button.setEnabled(agent_id not in self._chosen)
