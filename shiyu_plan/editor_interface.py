"""配队计划编辑器：维护三间推荐与优先级，直接存回数据文件。

界面全部使用代理人中文名，不出现 agent_id；队名只是可选备注，不参与必填。
期数以「起止日期」为主体，编号只是 1..4 的循环标签（四期一轮回），
不会越滚越大，过期的期直接删掉即可。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QHBoxLayout,
    QListWidget,
    QListWidgetItem,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    BodyLabel,
    CaptionLabel,
    CardWidget,
    ComboBox,
    FluentIcon,
    InfoBar,
    InfoBarPosition,
    LineEdit,
    PrimaryPushButton,
    PushButton,
    SpinBox,
    StrongBodyLabel,
    SwitchButton,
)

from one_dragon.utils.log_utils import log
from one_dragon_qt.services.app_setting.app_setting_provider import GroupIdMixin
from one_dragon_qt.widgets.vertical_scroll_interface import VerticalScrollInterface
from zzz_od.context.zzz_context import ZContext

from . import const
from .agent_names import display_agent_list, grouped_agent_options
from .agent_picker import AgentPicker
from .plan_store import (
    CYCLE_LENGTH,
    MAX_ROOM_RETRY_COUNT,
    PERIOD_DAYS,
    PeriodPlan,
    PlanBook,
    PluginSettings,
    RoomPlan,
    TeamPlan,
    current_game_day,
    get_default_file,
    get_user_file,
    is_friday,
    load_default_book,
    load_settings,
    load_user_book,
    period_end_for_start,
    save_book,
    save_settings,
)

SOURCE_LABEL = {
    "user": "已修改",
    "default": "默认配置",
    "none": "未配置",
}


@dataclass
class LocalTeam:
    """游戏内一支预备编队（来自 team.yml），供「从我的编队导入」使用。"""

    name: str
    agents: list[str]

class RoomEditor(CardWidget):

    """一间房的推荐列表编辑器：有序，越靠上优先级越高。"""

    def __init__(self, room_idx: int, owner: ShiyuPlanEditorInterface) -> None:
        CardWidget.__init__(self)
        self.room_idx: int = room_idx
        self._owner = owner
        self._room: RoomPlan = RoomPlan(room=room_idx)
        self._default_room: RoomPlan = RoomPlan(room=room_idx)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(8)

        title_row = QHBoxLayout()
        title_row.setSpacing(8)
        title_row.addWidget(StrongBodyLabel(f"第 {room_idx} 间"))
        self.source_label = CaptionLabel("")
        title_row.addWidget(self.source_label)
        title_row.addStretch(1)
        layout.addLayout(title_row)

        self.list_widget = QListWidget()
        # 推荐条数不多，固定高度；剩余空间留给下面的代理人墙
        self.list_widget.setFixedHeight(96)
        self.list_widget.currentRowChanged.connect(self._on_current_row_changed)
        layout.addWidget(self.list_widget)

        add_row = QHBoxLayout()
        add_row.setSpacing(8)
        self.new_team_btn = PushButton("新建一条推荐")
        self.new_team_btn.clicked.connect(self._on_new_team)
        add_row.addWidget(self.new_team_btn)
        add_row.addStretch(1)
        layout.addLayout(add_row)

        # 按职业铺开的代理人选择墙：点一下就加进选中的那条推荐
        self.picker = AgentPicker(self._owner.grouped_agents, self._on_pick_agent)
        layout.addWidget(self.picker, stretch=1)

        # 从游戏内已有预备编队整支导入：一次把人选齐，不用一个个挑
        local_row = QHBoxLayout()
        local_row.setSpacing(8)
        local_row.addWidget(CaptionLabel("从我的编队导入"))
        self.local_team_combo = ComboBox()
        self.local_team_combo.setMinimumWidth(220)
        self.local_team_combo.setToolTip(
            "列出游戏内已有的预备编队（来自 team.yml，上次扫描时写入）"
        )
        local_row.addWidget(self.local_team_combo)
        self.import_team_btn = PushButton("导入为推荐")
        self.import_team_btn.clicked.connect(self._on_import_local_team)
        local_row.addWidget(self.import_team_btn)
        self.refresh_btn = PushButton("刷新编队列表")
        self.refresh_btn.clicked.connect(self.reload_local_teams)
        local_row.addWidget(self.refresh_btn)
        local_row.addStretch(1)
        layout.addLayout(local_row)
        self._local_team_ids: list[str] = []

        order_row = QHBoxLayout()
        order_row.setSpacing(8)
        self.up_btn = PushButton("上移")
        self.up_btn.clicked.connect(lambda: self._move(-1))
        self.down_btn = PushButton("下移")
        self.down_btn.clicked.connect(lambda: self._move(1))
        self.del_btn = PushButton("删除选中推荐")
        self.del_btn.clicked.connect(self._on_delete_team)
        self.clear_btn = PushButton("恢复默认")
        self.clear_btn.clicked.connect(self._on_clear_room)
        order_row.addWidget(self.up_btn)
        order_row.addWidget(self.down_btn)
        order_row.addWidget(self.del_btn)
        order_row.addWidget(self.clear_btn)
        order_row.addStretch(1)
        layout.addLayout(order_row)

    def bind_room(self, room: RoomPlan, default_room: RoomPlan) -> None:
        """绑定用户配置里的这一间，以及对应的默认配置（只用于显示来源）。"""
        self._room = room
        self._default_room = default_room
        self._refresh_list()

    def reload_local_teams(self) -> None:
        """重新读一遍游戏内预备编队，刷新「从我的编队导入」下拉。

        编队数据来自 team.yml，那是上次跑防卫战/副本扫描游戏列表时写入的。
        游戏内刚改过编队而还没跑过自动化时，这里会是旧的，点这个按钮前
        先知道这一点即可（按钮本身不会去游戏里重新扫）。
        """
        self.local_team_combo.clear()
        self._local_team_ids = []
        teams = self._owner.list_local_teams()
        if len(teams) == 0:
            self.local_team_combo.addItem("（还没有本地编队数据）")
            self.local_team_combo.setEnabled(False)
            self.import_team_btn.setEnabled(False)
            return
        self.local_team_combo.setEnabled(True)
        self.import_team_btn.setEnabled(True)
        for team in teams:
            names = display_agent_list(team.agents) or "（空）"
            self.local_team_combo.addItem(f"{team.name}：{names}", userData=team.name)
            self._local_team_ids.append(team.name)

    def _on_import_local_team(self) -> None:
        """把选中的本地编队整支加成一条推荐（代理人取该编队的实际成员）。"""
        team_name = self.local_team_combo.currentData()
        if not team_name:
            return
        team = self._owner.find_local_team(team_name)
        if team is None or len(team.agents) == 0:
            self._owner.toast("这支编队没有识别到代理人，换一支试试")
            return
        self._room.teams.append(
            TeamPlan(agents=list(team.agents), team_name=team.name)
        )
        self._refresh_list()
        self.list_widget.setCurrentRow(len(self._room.teams) - 1)
        self._owner.toast(f"已导入「{team.name}」")

    def _refresh_list(self) -> None:
        self.list_widget.blockSignals(True)
        self.list_widget.clear()
        for rank, team in enumerate(self._room.teams, start=1):
            names = display_agent_list(team.agents) or "（空）"
            note = f"  [{team.team_name}]" if team.team_name else ""
            self.list_widget.addItem(QListWidgetItem(f"{rank}. {names}{note}"))

        editable_count = len(self._room.teams)
        # 用户没改这间时，把默认配置显示成灰色参考项，让人知道实际会用哪套
        if editable_count == 0 and len(self._default_room.teams) > 0:
            for rank, team in enumerate(self._default_room.teams, start=1):
                names = display_agent_list(team.agents) or "（空）"
                item = QListWidgetItem(f"　默认{rank}. {names}")
                item.setForeground(Qt.GlobalColor.gray)
                item.setFlags(Qt.ItemFlag.NoItemFlags)
                self.list_widget.addItem(item)
        self.list_widget.blockSignals(False)
        self._editable_count = editable_count

        if editable_count > 0:
            self.source_label.setText(f"· {SOURCE_LABEL['user']}")
        elif len(self._default_room.teams) > 0:
            self.source_label.setText("· 用默认配置（下面是作者给的，可直接加自己的）")
        else:
            self.source_label.setText("· 未配置，走原版")
        self.clear_btn.setVisible(len(self._default_room.teams) > 0)

        row = self._current_row()
        chosen = self._room.teams[row].agents if row >= 0 else []
        self.picker.set_pick_enabled(editable_count > 0)
        self.picker.set_selected_agents(chosen)

    def _on_current_row_changed(self, _row: int) -> None:
        """切换推荐时让选择墙显示这条推荐已有的人。"""
        row = self._current_row()
        chosen = self._room.teams[row].agents if row >= 0 else []
        self.picker.set_selected_agents(chosen)

    def _current_row(self) -> int:
        """只看用户可编辑的那几条，灰色参考项不参与。"""
        row = self.list_widget.currentRow()
        if row < 0 or row >= getattr(self, "_editable_count", 0):
            return -1
        return row

    def _on_pick_agent(self, agent_id: str) -> None:
        """选择墙点了一下：加进当前选中的推荐；没选中就先建一条。"""
        row = self._current_row()
        if row < 0:
            self._on_new_team()
            row = self._current_row()
            if row < 0:
                return
        team = self._room.teams[row]
        if agent_id in team.agents:
            return
        team.agents.append(agent_id)
        self._refresh_list()
        self.list_widget.setCurrentRow(row)

    def _on_new_team(self) -> None:
        self._room.teams.append(TeamPlan())
        self._refresh_list()
        self.list_widget.setCurrentRow(len(self._room.teams) - 1)

    def _on_add_agent(self) -> None:
        agent_id = self.agent_combo.currentData()
        if not agent_id:
            return
        row = self._current_row()
        if row < 0:
            self._on_new_team()
            row = self._current_row()
        team = self._room.teams[row]
        if agent_id in team.agents:
            self._owner.toast("这条推荐里已经有这个代理人")
            return
        team.agents.append(agent_id)
        self._refresh_list()
        self.list_widget.setCurrentRow(row)

    def _on_delete_team(self) -> None:
        row = self._current_row()
        if row < 0:
            return
        self._room.teams.pop(row)
        self._refresh_list()

    def _on_clear_room(self) -> None:
        """清空本间的用户配置，回到使用默认配置。"""
        self._room.teams = []
        self._refresh_list()
        self._owner.toast(f"第 {self.room_idx} 间已清空，保存后使用默认配置")

    def _move(self, delta: int) -> None:
        row = self._current_row()
        if row < 0:
            return
        new_row = row + delta
        if new_row < 0 or new_row >= len(self._room.teams):
            return
        teams = self._room.teams
        teams[row], teams[new_row] = teams[new_row], teams[row]
        self._refresh_list()
        self.list_widget.setCurrentRow(new_row)

class ShiyuPlanEditorInterface(VerticalScrollInterface, GroupIdMixin):

    """配队计划编辑页（设置齿轮进入）。"""

    def __init__(self, ctx: ZContext, parent=None) -> None:
        VerticalScrollInterface.__init__(
            self,
            content_widget=None,
            object_name="shiyu_plan_editor",
            nav_text_cn=const.APP_NAME,
            nav_icon=FluentIcon.EDIT,
            parent=parent,
        )
        self.ctx: ZContext = ctx
        # 代理人按职业分组的结果，三间的选择墙共用
        self.grouped_agents = grouped_agent_options()
        self.user_book: PlanBook = PlanBook()
        self.default_book: PlanBook = PlanBook()
        self._current_idx: int = -1
        self._room_editors: list[RoomEditor] = []

    # ─── 布局 ────────────────────────────────────

    def get_content_widget(self) -> QWidget:
        root = QWidget()
        layout = QVBoxLayout(root)
        layout.setContentsMargins(0, 0, 0, 12)
        layout.setSpacing(10)

        layout.addWidget(self._build_header_card())
        layout.addWidget(self._build_retry_card())
        layout.addWidget(self._build_period_card())

        for room_idx in (1, 2, 3):
            editor = RoomEditor(room_idx, self)
            self._room_editors.append(editor)
            layout.addWidget(editor)

        action_row = QHBoxLayout()
        action_row.setSpacing(8)
        self.save_btn = PrimaryPushButton("保存到我的配置")
        self.save_btn.clicked.connect(self._on_save)
        self.reload_btn = PushButton("重新载入")
        self.reload_btn.clicked.connect(self._on_reload)
        action_row.addWidget(self.save_btn)
        action_row.addWidget(self.reload_btn)
        action_row.addStretch(1)
        layout.addLayout(action_row)

        self.path_label = CaptionLabel("")
        layout.addWidget(self.path_label)

        self._on_reload()
        return root

    def _build_header_card(self) -> CardWidget:
        card = CardWidget()
        layout = QVBoxLayout(card)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(8)

        title_row = QHBoxLayout()
        title_row.setSpacing(8)
        title_row.addWidget(StrongBodyLabel("今天用哪一期"))
        self.today_label = BodyLabel("")
        title_row.addWidget(self.today_label)
        title_row.addStretch(1)
        layout.addLayout(title_row)

        layout.addWidget(CaptionLabel(
            "期数以日期区间为准：今天落在哪个区间就用哪期。"
            "编号只是 1~4 的循环标签，方便对照游戏界面，不做递增。"
        ))
        return card

    def _build_retry_card(self) -> CardWidget:
        card = CardWidget()
        layout = QVBoxLayout(card)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(8)

        layout.addWidget(StrongBodyLabel("运行与测试选项"))

        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(BodyLabel("未达 S 单间最多重打"))
        self.retry_spin = SpinBox()
        self.retry_spin.setRange(0, MAX_ROOM_RETRY_COUNT)
        self.retry_spin.setSuffix(" 次")
        self.retry_spin.setMinimumWidth(140)
        self.retry_spin.valueChanged.connect(self._on_retry_count_changed)
        row.addWidget(self.retry_spin)
        self.retry_status_label = CaptionLabel("")
        row.addWidget(self.retry_status_label)
        row.addStretch(1)
        layout.addLayout(row)

        layout.addWidget(CaptionLabel(
            "0 表示关闭；大于 0 时，打完三间回到「三间选择」若任意一路评价不是 S，"
            "会自动选中该间 → 下一步 → 开始挑战重打，直到全 S 或该间达到重打上限。"
        ))

        test_row = QHBoxLayout()
        test_row.setSpacing(8)
        test_row.addWidget(BodyLabel("测试模式（已通关仍重置重打第五间）"))
        self.test_mode_switch = SwitchButton()
        self.test_mode_switch.checkedChanged.connect(self._on_test_mode_changed)
        test_row.addWidget(self.test_mode_switch)
        self.test_mode_status_label = CaptionLabel("")
        test_row.addWidget(self.test_mode_status_label)
        test_row.addStretch(1)
        layout.addLayout(test_row)

        layout.addWidget(CaptionLabel(
            "默认关闭（识别到 5/5 已全通关直接领奖）；开启后就算已打过第五间，仍会点进第五间重置队伍并打一轮。"
        ))
        return card

    def _save_current_settings(self) -> None:
        save_settings(PluginSettings(
            room_retry_count=self.retry_spin.value(),
            test_mode_replay_node5=self.test_mode_switch.isChecked(),
        ))

    def _on_retry_count_changed(self, value: int) -> None:
        self._save_current_settings()
        self._update_retry_status_label(value)

    def _on_test_mode_changed(self, checked: bool) -> None:
        self._save_current_settings()
        self._update_test_mode_status_label(checked)

    def _update_retry_status_label(self, value: int) -> None:
        self.retry_status_label.setText(
            "· 已关闭（不重打）" if value <= 0 else f"· 已启用（单间最多重打 {value} 次，已自动保存）"
        )

    def _update_test_mode_status_label(self, checked: bool) -> None:
        self.test_mode_status_label.setText(
            "· 已开启（5/5 仍点进第五间重置重打一次，已自动保存）"
            if checked
            else "· 已关闭（正常按进度领奖）"
        )

    def _build_period_card(self) -> CardWidget:
        card = CardWidget()
        layout = QVBoxLayout(card)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(8)

        layout.addWidget(StrongBodyLabel("已配置的期"))

        row = QHBoxLayout()
        row.setSpacing(8)

        self.period_list = QListWidget()
        self.period_list.setFixedWidth(320)
        self.period_list.setMinimumHeight(110)
        self.period_list.currentRowChanged.connect(self._on_period_changed)
        row.addWidget(self.period_list)

        btn_col = QVBoxLayout()
        btn_col.setSpacing(8)
        self.add_period_btn = PushButton("新增一期")
        self.add_period_btn.clicked.connect(self._on_add_period)
        self.copy_period_btn = PushButton("复制选中")
        self.copy_period_btn.clicked.connect(self._on_copy_period)
        self.del_period_btn = PushButton("删除选中")
        self.del_period_btn.clicked.connect(self._on_delete_period)
        btn_col.addWidget(self.add_period_btn)
        btn_col.addWidget(self.copy_period_btn)
        btn_col.addWidget(self.del_period_btn)
        btn_col.addStretch(1)
        row.addLayout(btn_col)
        row.addStretch(1)
        layout.addLayout(row)

        edit_row = QHBoxLayout()
        edit_row.setSpacing(8)
        edit_row.addWidget(CaptionLabel("起始（周五）"))
        self.start_input = LineEdit()
        self.start_input.setPlaceholderText("yyyy-MM-dd（周五）")
        self.start_input.setFixedWidth(120)
        self.start_input.textChanged.connect(self._on_start_text_changed)
        edit_row.addWidget(self.start_input)
        edit_row.addWidget(CaptionLabel("结束（周四）"))
        self.end_input = LineEdit()
        self.end_input.setPlaceholderText("自动（+13天周四）")
        self.end_input.setFixedWidth(120)
        self.end_input.setReadOnly(True)
        edit_row.addWidget(self.end_input)
        self.apply_range_btn = PushButton("应用区间")
        self.apply_range_btn.clicked.connect(self._on_apply_range)
        edit_row.addWidget(self.apply_range_btn)
        self.range_label = CaptionLabel("")
        edit_row.addWidget(self.range_label)
        edit_row.addStretch(1)
        layout.addLayout(edit_row)

        layout.addWidget(CaptionLabel(
            "每期固定为周五开始至两周后周四（共 14 天）；删掉某一期后，那一天会自动回落到默认配置或原版自动配队。"
        ))
        return card

    # ─── 期数列表 ────────────────────────────────────

    def _refresh_period_list(self) -> None:
        """把用户期和默认期合并成一个列表；同期优先显示用户那条。"""
        merged: dict[str, tuple[PeriodPlan, bool]] = {}
        for period in self.default_book.periods:
            merged[period.start_date] = (period, False)
        for period in self.user_book.periods:
            merged[period.start_date] = (period, True)
        rows = sorted(merged.items(), key=lambda item: item[0])

        today = current_game_day()
        self.period_list.blockSignals(True)
        self.period_list.clear()
        for start, (period, is_user) in rows:
            label = self.user_book.cycle_label(start)
            covers = period.covers(today, self.user_book.period_days)
            mark = "◀ 今天" if covers else ""
            tag = "我的" if is_user else "默认"
            count = sum(len(r.teams) for r in period.room_plans())
            self.period_list.addItem(
                QListWidgetItem(
                    f"[{label}] {period.range_text(self.user_book.period_days)}"
                    f"　{tag} {count} 条　{mark}"
                )
            )
        self.period_list.blockSignals(False)

        self._update_today_label()

        if len(rows) == 0:
            self._current_idx = -1
            self._bind_rooms(None)
            return

        target = min(max(self._current_idx, 0), len(rows) - 1)
        self.period_list.setCurrentRow(target)
        self._on_period_changed(target)

    def _merged_rows(self) -> list[tuple[PeriodPlan, bool]]:
        merged: dict[str, tuple[PeriodPlan, bool]] = {}
        for period in self.default_book.periods:
            merged[period.start_date] = (period, False)
        for period in self.user_book.periods:
            merged[period.start_date] = (period, True)
        return [item for _start, item in sorted(merged.items(), key=lambda x: x[0])]

    def _update_today_label(self) -> None:
        today = current_game_day()
        user_hit = self.user_book.find_period(today)
        default_hit = self.default_book.find_period(today)
        hit = user_hit or default_hit
        if hit is None:
            self.today_label.setText("今天没有配置，走原版自动配队")
            return
        label = self.user_book.cycle_label(hit.start_date)
        src = "我的配置" if user_hit is not None else "默认配置"
        self.today_label.setText(
            f"第 {label} 期　{hit.range_text(self.user_book.period_days)}（{src}）"
        )

    def _on_period_changed(self, row: int) -> None:
        rows = self._merged_rows()
        if row < 0 or row >= len(rows):
            self._current_idx = -1
            self._bind_rooms(None)
            return
        self._current_idx = row
        period, _is_user = rows[row]
        self.start_input.setText(period.start_date)
        end = period.end_dt(self.user_book.period_days)
        self.end_input.setText(end.isoformat() if end is not None else "")
        label = self.user_book.cycle_label(period.start_date)
        self.range_label.setText(f"= 编号 {label}")
        self._bind_rooms(period)

    def _bind_rooms(self, period: PeriodPlan | None) -> None:
        if period is None:
            for editor in self._room_editors:
                editor.bind_room(RoomPlan(room=editor.room_idx), RoomPlan(room=editor.room_idx))
            return

        user_period = self._user_period(period.start_date, create=True)
        if user_period is None:
            return
        # 补齐成三间并把列表挂回对象本身，否则缺房间时编辑器改的是临时对象
        user_period.rooms = user_period.room_plans()
        default_period = self._find_by_start(self.default_book, period.start_date)
        default_rooms = (
            default_period.room_plans() if default_period is not None
            else [RoomPlan(room=i) for i in (1, 2, 3)]
        )
        for editor, user_room, default_room in zip(
            self._room_editors, user_period.room_plans(), default_rooms, strict=True,
        ):
            editor.bind_room(user_room, default_room)

    @staticmethod
    def _find_by_start(book: PlanBook, start: str) -> PeriodPlan | None:
        for period in book.periods:
            if period.start_date == start:
                return period
        return None

    def _user_period(self, start: str, create: bool) -> PeriodPlan | None:
        """取用户配置里以该起始日开头的一期；create=True 时没有就建一个。"""
        existing = self._find_by_start(self.user_book, start)
        if existing is not None:
            return existing
        if not create:
            return None
        default_period = self._find_by_start(self.default_book, start)
        end = ""
        if default_period is not None:
            end = default_period.end_date
        if not end:
            try:
                end = (
                    date.fromisoformat(start)
                    + timedelta(days=self.user_book.period_days - 1)
                ).isoformat()
            except ValueError:
                end = ""
        created = PeriodPlan(
            start_date=start,
            end_date=end,
            rooms=[RoomPlan(room=i) for i in (1, 2, 3)],
        )
        self.user_book.periods.append(created)
        self.user_book.periods.sort(key=lambda item: item.start_date)
        return created

    def _on_add_period(self) -> None:
        start = self.user_book.next_start_date()
        self._user_period(start, create=True)
        self._refresh_period_list()
        rows = self._merged_rows()
        self._current_idx = next(
            (i for i, (p, _u) in enumerate(rows) if p.start_date == start), 0,
        )
        self.period_list.setCurrentRow(self._current_idx)
        self.toast(f"已新增一期（{start} 开始），填完三间后点保存")

    def _on_copy_period(self) -> None:
        rows = self._merged_rows()
        if self._current_idx < 0 or self._current_idx >= len(rows):
            return
        source, _is_user = rows[self._current_idx]
        start = self.user_book.next_start_date()
        target = self._user_period(start, create=True)
        if target is None:
            return
        target.rooms = [
            RoomPlan(
                room=room.room,
                teams=[
                    TeamPlan(agents=list(t.agents), team_name=t.team_name)
                    for t in room.teams
                ],
            )
            for room in source.room_plans()
        ]
        self._refresh_period_list()
        self.toast(f"已复制出一期（{start} 开始）")

    def _on_delete_period(self) -> None:
        rows = self._merged_rows()
        if self._current_idx < 0 or self._current_idx >= len(rows):
            return
        period, is_user = rows[self._current_idx]
        if is_user:
            self.user_book.periods = [
                p for p in self.user_book.periods if p.start_date != period.start_date
            ]
            self.toast(f"已删除我的这一期（{period.start_date}）")
        else:
            self.toast("这条是默认配置，由作者维护，只能在我的配置里覆盖它")
            return
        self._current_idx = min(self._current_idx, len(self._merged_rows()) - 1)
        self._refresh_period_list()

    def _on_start_text_changed(self, text: str) -> None:
        """起始日期为合法周五时，实时同步预览两周后周四结束日。"""
        try:
            start_dt = date.fromisoformat(text.strip())
        except ValueError:
            return
        if is_friday(start_dt):
            self.end_input.setText(period_end_for_start(start_dt).isoformat())

    def _on_apply_range(self) -> None:
        """把界面上的起止日期应用到当前这一期（强制周五开始、14 天）。"""
        rows = self._merged_rows()
        if self._current_idx < 0 or self._current_idx >= len(rows):
            return
        old, is_user = rows[self._current_idx]
        if not is_user:
            # 默认期不能改区间；改成在用户配置里覆盖它
            self._user_period(old.start_date, create=True)
        start_text = self.start_input.text().strip()
        try:
            new_start = date.fromisoformat(start_text)
        except ValueError:
            self.toast("起始日期格式应为 yyyy-MM-dd")
            return
        if not is_friday(new_start):
            self.toast("起始日期必须是周五（每期固定周五至两周后周四，共 14 天）")
            return
        end_text = period_end_for_start(new_start).isoformat()

        period = self._user_period(old.start_date, create=True)
        if period is None:
            return
        period.start_date = start_text
        period.end_date = end_text
        self.end_input.setText(end_text)
        self.user_book.periods.sort(key=lambda item: item.start_date)
        self._refresh_period_list()
        self.toast(f"区间已更新为 {start_text} ~ {end_text}，记得点保存")

    # ─── 保存与载入 ────────────────────────────────────

    def list_local_teams(self) -> list[LocalTeam]:
        """读游戏内已有预备编队（team.yml 里上次扫描写入的内容）。

        只保留有代理人的；未识别占位符 unknown 已剔除。
        读不到时返回空列表，界面会提示「还没有本地编队数据」。
        """
        try:
            team_config = self.ctx.team_config
            raw_list = team_config.team_list
        except Exception:
            log.warning("读取本地预备编队失败", exc_info=True)
            return []

        result: list[LocalTeam] = []
        for team in raw_list:
            agents = [
                agent_id for agent_id in team.agent_id_list
                if agent_id and agent_id != "unknown"
            ]
            if len(agents) == 0:
                continue
            result.append(LocalTeam(name=team.name, agents=agents))
        return result

    def find_local_team(self, name: str) -> LocalTeam | None:
        """按队名找本地编队。"""
        for team in self.list_local_teams():
            if team.name == name:
                return team
        return None

    def _on_reload(self) -> None:
        self.user_book = load_user_book()
        self.default_book = load_default_book()
        settings = load_settings()
        self.retry_spin.blockSignals(True)
        self.retry_spin.setValue(settings.room_retry_count)
        self.retry_spin.blockSignals(False)
        self._update_retry_status_label(settings.room_retry_count)
        self.test_mode_switch.blockSignals(True)
        self.test_mode_switch.setChecked(settings.test_mode_replay_node5)
        self.test_mode_switch.blockSignals(False)
        self._update_test_mode_status_label(settings.test_mode_replay_node5)
        if self.user_book.period_days <= 0:
            self.user_book.period_days = PERIOD_DAYS
        if self.user_book.cycle_length <= 0:
            self.user_book.cycle_length = CYCLE_LENGTH
        self._current_idx = 0 if len(self._merged_rows()) > 0 else -1
        self._refresh_period_list()
        for editor in self._room_editors:
            editor.reload_local_teams()
        self.path_label.setText(
            f"我的配置：{get_user_file()}　｜　默认配置：{get_default_file()}"
        )

    def _on_save(self) -> None:
        # 全空的期不写，避免用户配置里堆空壳
        self.user_book.periods = [
            period for period in self.user_book.periods
            if any(len(room.teams) > 0 for room in period.room_plans())
        ]
        self.user_book.periods.sort(key=lambda item: item.start_date)
        save_book(self.user_book)
        save_settings(PluginSettings(room_retry_count=self.retry_spin.value()))
        self._refresh_period_list()
        self.toast("已保存，下一次进第五间自动生效")

    def toast(self, message: str) -> None:
        InfoBar.success(
            title="配队计划",
            content=message,
            orient=Qt.Orientation.Horizontal,
            isClosable=True,
            position=InfoBarPosition.TOP_RIGHT,
            duration=2500,
            parent=self,
        )
