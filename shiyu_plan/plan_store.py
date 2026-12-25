"""配队计划的数据模型与读写。

两层数据：

1. **默认配置**（随插件走，作者维护）：`default_plans.yml`，在插件目录里。
   只写代理人优先级，不写任何队名——队名是每个用户自己的，写进来就不普适了。
2. **用户配置**（用户自己改）：`plugin_data/shiyu_plan/plans.yml`。
   只存用户实际改过的期；某期没改、或某间留空，都回落到默认配置。

解析顺序（每间独立判断）：用户该间 → 默认该间 → 原版自动配队。

**期数用日期区间标识，不用递增编号。**

每期写 `start` 和 `end`（都包含），匹配就是「今天落在哪个区间里」。
编号只是给人看的循环标签：以 base_date 为锚，每 period_days 天进一格，
到 cycle_length 就回到 1（默认四期一轮回）。所以编号永远是 1..4，
不会越滚越大；过期的期直接删掉即可，不影响任何计算。

字段语义只看这一处，编辑器、补丁、作者工具都走本模块。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

import yaml

from one_dragon.utils.log_utils import log

from . import const
from .agent_names import normalize_agent_list

DATA_FILE_NAME = "plans.yml"
DEFAULT_FILE_NAME = "default_plans.yml"
SETTINGS_FILE_NAME = "settings.yml"
CURRENT_VERSION = 3
ROOM_COUNT = 3
MAX_ROOM_RETRY_COUNT = 10

# 循环编号的锚点：这一天是编号 1 的起点（固定周五）
BASE_DATE = "2026-12-25"
# 一期固定天数：周五开始到两周后的周四，共 14 天
PERIOD_DAYS = 14
# 固定起始星期：Python date.weekday() 中 4 表示周五
FRIDAY_WEEKDAY = 4
# 游戏每日刷新小时（防卫战轮换于周五 04:00 生效，00:00~03:59 仍算前一天即上一期）
REFRESH_HOUR = 4
# 几期一轮回
CYCLE_LENGTH = 4


def current_game_day(now: datetime | None = None, refresh_hour: int = REFRESH_HOUR) -> date:
    """按游戏每日凌晨 4 点换日口径返回当前所属日期。

    例：2026-12-25 03:30 → 2026-12-24（仍用上一期）；04:00 起 → 2026-12-25（切新期）。
    """
    dt = now or datetime.now()
    return (dt - timedelta(hours=refresh_hour)).date()


def is_friday(day: date) -> bool:
    """判断日期是否为周五。"""
    return day.weekday() == FRIDAY_WEEKDAY


def period_end_for_start(start: date) -> date:
    """根据周五起始日推算两周后的周四结束日（共 14 天，两端均包含）。"""
    return start + timedelta(days=PERIOD_DAYS - 1)


def align_to_friday(day: date) -> date:
    """把任意日期对齐到其所在周（周五起算）的周五。"""
    return day - timedelta(days=(day.weekday() - FRIDAY_WEEKDAY) % 7)


@dataclass
class TeamPlan:
    """一条推荐配队。

    agents 是核心：匹配时以它为准。team_name 只在用户配置里有意义，
    用来在编辑器里显示和给人看，默认配置里一律为空。
    """

    agents: list[str] = field(default_factory=list)
    team_name: str = ""

    def is_empty(self) -> bool:
        return len(self.agents) == 0


@dataclass
class RoomPlan:
    """一间房的推荐列表，按优先级从高到低。"""

    room: int = 1
    teams: list[TeamPlan] = field(default_factory=list)

    def is_empty(self) -> bool:
        return all(team.is_empty() for team in self.teams)


@dataclass
class PeriodPlan:
    """某一期的三间推荐。用日期区间标识，不用递增编号。"""

    start_date: str = ""  # yyyy-MM-dd，含当天
    end_date: str = ""    # yyyy-MM-dd，含当天；留空时按 period_days 推
    note: str = ""
    rooms: list[RoomPlan] = field(default_factory=list)

    def start_dt(self) -> date | None:
        try:
            return date.fromisoformat(self.start_date)
        except (ValueError, TypeError):
            return None

    def end_dt(self, period_days: int = PERIOD_DAYS) -> date | None:
        """结束日固定为起始日后第 13 天（周五到两周后周四，共 14 天）。"""
        start = self.start_dt()
        if start is None:
            return None
        days = period_days if period_days > 0 else PERIOD_DAYS
        return start + timedelta(days=days - 1)

    def covers(self, day: date, period_days: int = PERIOD_DAYS) -> bool:
        """今天是否落在这一期里（两端都包含）。"""
        start = self.start_dt()
        end = self.end_dt(period_days)
        if start is None or end is None:
            return False
        return start <= day <= end

    def range_text(self, period_days: int = PERIOD_DAYS) -> str:
        """「12-27 ~ 01-09」这样的可读区间。"""
        start = self.start_dt()
        end = self.end_dt(period_days)
        if start is None or end is None:
            return "日期无效"
        return f"{start:%m-%d} ~ {end:%m-%d}"

    def room_plans(self) -> list[RoomPlan]:
        """按房间号 1..3 补齐后的列表，缺的补成空推荐。"""
        by_room = {room.room: room for room in self.rooms}
        return [
            by_room.get(room_idx, RoomPlan(room=room_idx))
            for room_idx in range(1, ROOM_COUNT + 1)
        ]


@dataclass
class PlanBook:
    """一份计划文件（默认配置或用户配置都用这个结构）。"""

    base_date: str = BASE_DATE
    period_days: int = PERIOD_DAYS
    cycle_length: int = CYCLE_LENGTH
    periods: list[PeriodPlan] = field(default_factory=list)

    def find_period(self, today: date | None = None) -> PeriodPlan | None:
        """找覆盖今天的那一期；没有则返回 None。

        区间有重叠时取起始日最晚的那条（更具体的一条优先），
        避免作者补录时新旧区间交叉导致选错。
        """
        day = today or current_game_day()
        hits = [p for p in self.periods if p.covers(day, self.period_days)]
        if len(hits) == 0:
            return None
        return max(hits, key=lambda p: p.start_date)

    def cycle_label(self, start_date: str) -> int:
        """循环编号 1..cycle_length，只用于显示，不参与查找。

        以 base_date 为锚，每 period_days 天进一格。日期无效返回 0。
        """
        try:
            anchor = date.fromisoformat(self.base_date)
            start = date.fromisoformat(start_date)
        except (ValueError, TypeError):
            return 0
        days = self.period_days if self.period_days > 0 else PERIOD_DAYS
        cycle = self.cycle_length if self.cycle_length > 0 else CYCLE_LENGTH
        offset = (start - anchor).days
        return (offset // days) % cycle + 1

    def next_start_date(self, ref: PeriodPlan | None = None) -> str:
        """新增一期的默认起始日：固定在最后一期起始日顺延 14 天（周五）。"""
        anchor = _safe_date(self.base_date) or date.fromisoformat(BASE_DATE)
        if not is_friday(anchor):
            anchor = align_to_friday(anchor)
        last = ref
        if last is None and len(self.periods) > 0:
            last = max(
                self.periods,
                key=lambda p: (p.start_dt() or date.min),
            )
        if last is None:
            return anchor.isoformat()
        start = last.start_dt()
        if start is None:
            return anchor.isoformat()
        return (start + timedelta(days=PERIOD_DAYS)).isoformat()

    def realign_periods(self, anchor_text: str | None = None) -> None:
        """按当前基准日期顺延重排所有期（每期周五起至两周后周四，共 14 天）。"""
        anchor = _safe_date(anchor_text or self.base_date) or date.fromisoformat(BASE_DATE)
        if not is_friday(anchor):
            anchor = align_to_friday(anchor)
        self.base_date = anchor.isoformat()
        self.period_days = PERIOD_DAYS
        self.periods.sort(key=lambda item: item.start_date)
        for idx, period in enumerate(self.periods):
            cur_start = anchor + timedelta(days=idx * PERIOD_DAYS)
            period.start_date = cur_start.isoformat()
            period.end_date = period_end_for_start(cur_start).isoformat()


def get_data_dir() -> Path:
    """用户数据目录；按工作目录拼，不依赖 ctx 就能被纯脚本复用。"""
    from one_dragon.utils import os_utils

    return Path(os_utils.get_path_under_work_dir("plugin_data", const.APP_ID))


def get_user_file() -> Path:
    return get_data_dir() / DATA_FILE_NAME


def get_default_file() -> Path:
    """默认配置随插件代码发布，和本模块同目录。"""
    return Path(__file__).resolve().parent / DEFAULT_FILE_NAME


def get_settings_file() -> Path:
    """插件运行选项文件（与期数配队分离，避免清期时丢失）。"""
    return get_data_dir() / SETTINGS_FILE_NAME


@dataclass
class PluginSettings:
    """插件运行选项（存 plugin_data/shiyu_plan/settings.yml）。"""

    room_retry_count: int = 0
    test_mode_replay_node5: bool = False


def _clamp_retry_count(value: object) -> int:
    return max(0, min(_to_int(value, 0), MAX_ROOM_RETRY_COUNT))


def load_settings(path: Path | None = None) -> PluginSettings:
    """读取插件运行选项；文件缺失或损坏时返回默认值。"""
    file_path = path or get_settings_file()
    if not file_path.exists():
        return PluginSettings()
    try:
        raw = yaml.safe_load(file_path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return PluginSettings()
    if not isinstance(raw, dict):
        return PluginSettings()
    raw_count = raw.get("room_retry_count", raw.get("room3_retry_count", 0))
    return PluginSettings(
        room_retry_count=_clamp_retry_count(raw_count),
        test_mode_replay_node5=bool(raw.get("test_mode_replay_node5", False)),
    )


def save_settings(settings: PluginSettings, path: Path | None = None) -> Path:
    """保存插件运行选项到 settings.yml。"""
    file_path = path or get_settings_file()
    file_path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "room_retry_count": _clamp_retry_count(settings.room_retry_count),
        "test_mode_replay_node5": bool(settings.test_mode_replay_node5),
    }
    file_path.write_text(
        yaml.safe_dump(data, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return file_path


def _to_int(value: object, default: int) -> int:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _parse_agents(raw: object) -> list[str]:
    """代理人列表：中文名或 agent_id 都收，统一归一化成 agent_id。"""
    if raw is None:
        return []
    if isinstance(raw, str):
        parts = list(raw.replace("，", ",").split(","))
    elif isinstance(raw, list):
        parts = [str(item) for item in raw]
    else:
        return []
    return normalize_agent_list(parts)


def load_book(path: Path | None = None) -> PlanBook:
    """读一份计划文件；文件缺失或损坏时返回空计划，不抛异常。"""
    file_path = path or get_user_file()
    if not file_path.exists():
        return PlanBook()

    try:
        raw = yaml.safe_load(file_path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return PlanBook()
    if not isinstance(raw, dict):
        return PlanBook()

    periods: list[PeriodPlan] = []
    for period_raw in raw.get("periods") or []:
        if not isinstance(period_raw, dict):
            continue
        rooms: list[RoomPlan] = []
        for room_raw in period_raw.get("rooms") or []:
            if not isinstance(room_raw, dict):
                continue
            teams: list[TeamPlan] = []
            for team_raw in room_raw.get("teams") or []:
                if not isinstance(team_raw, dict):
                    continue
                teams.append(TeamPlan(
                    agents=_parse_agents(team_raw.get("agents")),
                    team_name=str(team_raw.get("team_name", "") or ""),
                ))
            rooms.append(RoomPlan(room=_to_int(room_raw.get("room"), 1), teams=teams))
        periods.append(PeriodPlan(
            start_date=str(period_raw.get("start", "") or ""),
            end_date=str(period_raw.get("end", "") or ""),
            note=str(period_raw.get("note", "") or ""),
            rooms=rooms,
        ))

    periods.sort(key=lambda item: item.start_date)
    usable = [p for p in periods if p.start_dt() is not None]
    if len(usable) != len(periods):
        # 旧格式（用递增编号而不是日期区间）读进来没有 start，不能静默失效
        log.warning(
            "配队计划里有 %d 期缺少有效起始日期，已忽略：%s",
            len(periods) - len(usable), file_path,
        )
    raw_base = str(raw.get("base_date", BASE_DATE) or BASE_DATE)
    base_dt = _safe_date(raw_base)
    if base_dt is None or not is_friday(base_dt):
        raw_base = BASE_DATE

    for period in usable:
        end_dt = period.end_dt(PERIOD_DAYS)
        if end_dt is not None:
            period.end_date = end_dt.isoformat()

    return PlanBook(
        base_date=raw_base,
        period_days=PERIOD_DAYS,
        cycle_length=_to_int(raw.get("cycle_length"), CYCLE_LENGTH),
        periods=usable,
    )


def load_default_book() -> PlanBook:
    """读作者维护的默认配置；没有这个文件时返回空计划。"""
    return load_book(get_default_file())


def load_user_book() -> PlanBook:
    """读用户配置。"""
    return load_book(get_user_file())


def save_book(book: PlanBook, path: Path | None = None) -> Path:
    """写回计划文件；目录不存在时自动创建。空的房间不写，方便人读。"""
    file_path = path or get_user_file()
    file_path.parent.mkdir(parents=True, exist_ok=True)

    base_dt = _safe_date(book.base_date) or date.fromisoformat(BASE_DATE)
    if not is_friday(base_dt):
        base_dt = align_to_friday(base_dt)

    data = {
        "version": CURRENT_VERSION,
        "base_date": base_dt.isoformat(),
        "period_days": PERIOD_DAYS,
        "cycle_length": book.cycle_length,
        "periods": [
            {
                "start": period.start_date,
                "end": (
                    period.end_dt(PERIOD_DAYS).isoformat()
                    if period.end_dt(PERIOD_DAYS) is not None
                    else period.end_date
                ),
                "note": period.note,
                "rooms": [
                    {
                        "room": room.room,
                        "teams": [
                            _dump_team(team) for team in room.teams if not team.is_empty()
                        ],
                    }
                    for room in sorted(period.rooms, key=lambda item: item.room)
                ],
            }
            for period in sorted(book.periods, key=lambda item: item.start_date)
        ],
    }
    file_path.write_text(
        yaml.safe_dump(data, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return file_path


def _dump_team(team: TeamPlan) -> dict:
    """写文件时只写代理人；队名是本地信息，只在用户配置里保留。"""
    item: dict = {"agents": list(team.agents)}
    if team.team_name:
        item["team_name"] = team.team_name
    return item


@dataclass
class ResolvedRoom:
    """一间房最终要用的推荐，以及它是从哪层来的。"""

    room: int = 1
    teams: list[TeamPlan] = field(default_factory=list)
    source: str = "none"  # user / default / none


@dataclass
class ResolvedPeriod:
    """某个日期解析后的三间配置。"""

    start_date: str = ""
    end_date: str = ""
    label: int = 0
    rooms: list[ResolvedRoom] = field(default_factory=list)

    def has_any_plan(self) -> bool:
        return any(room.source != "none" for room in self.rooms)

    def range_text(self) -> str:
        start = _safe_date(self.start_date)
        end = _safe_date(self.end_date)
        if start is None or end is None:
            return ""
        return f"{start:%m-%d} ~ {end:%m-%d}"


def _safe_date(text: str) -> date | None:
    try:
        return date.fromisoformat(text)
    except (ValueError, TypeError):
        return None


def resolve_current(
    user_book: PlanBook | None = None,
    default_book: PlanBook | None = None,
    today: date | None = None,
) -> ResolvedPeriod | None:
    """解析今天该用哪套推荐：用户该间 → 默认该间 → 无。

    逐间判断，用户只改了某一间时，其它间仍然用默认配置，
    不会因为「这期用户动过」就整期丢掉默认值。

    两层都没有覆盖今天的期时返回 None，调用方走原版自动配队。
    """
    user_book = user_book if user_book is not None else load_user_book()
    default_book = default_book if default_book is not None else load_default_book()
    day = today or current_game_day()

    user_period = user_book.find_period(day)
    default_period = default_book.find_period(day)
    if user_period is None and default_period is None:
        return None

    user_rooms = user_period.room_plans() if user_period is not None else None
    default_rooms = default_period.room_plans() if default_period is not None else None

    resolved_rooms: list[ResolvedRoom] = []
    for idx in range(ROOM_COUNT):
        if user_rooms is not None and not user_rooms[idx].is_empty():
            resolved_rooms.append(ResolvedRoom(
                room=idx + 1, teams=list(user_rooms[idx].teams), source="user",
            ))
        elif default_rooms is not None and not default_rooms[idx].is_empty():
            resolved_rooms.append(ResolvedRoom(
                room=idx + 1, teams=list(default_rooms[idx].teams), source="default",
            ))
        else:
            resolved_rooms.append(ResolvedRoom(room=idx + 1))

    anchor = user_period if user_period is not None else default_period
    source_book = user_book if user_period is not None else default_book
    assert anchor is not None and source_book is not None
    end = anchor.end_dt(source_book.period_days)
    return ResolvedPeriod(
        start_date=anchor.start_date,
        end_date=end.isoformat() if end is not None else anchor.end_date,
        label=source_book.cycle_label(anchor.start_date),
        rooms=resolved_rooms,
    )
