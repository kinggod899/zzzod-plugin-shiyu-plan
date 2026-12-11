"""把「推荐配队」匹配到游戏内的预备编队下标。

默认配置里只写了代理人，没有队名（队名是每个用户自己的）。所以匹配规则必须以
代理人为主：**推荐里的代理人全部出现在某支编队里**，这支编队就算命中。
这样作者写的「雅 / 柳 / 苍角」既能命中用户的「冰队」，也能命中「完全之雅」。

命中多支时的取舍：优先代理人数最少的那支（最贴近逐字一致），再按编队下标。

约束：同一支编队不能同时出现在两间房（游戏规则）。代理人重复是软约束——
严格轮先要求代理人也不重复，挑不到再放宽，避免两个编队共用一个角色就整期失效。
"""
from __future__ import annotations

from dataclasses import dataclass

from zzz_od.config.team_config import PredefinedTeamInfo

from .agent_names import UNKNOWN_AGENT_ID
from .plan_store import RoomPlan, TeamPlan


def agents_of_team(team: PredefinedTeamInfo) -> list[str]:
    """编队的代理人 ID，去掉未识别占位符。"""
    return [
        agent_id for agent_id in team.agent_id_list
        if agent_id and agent_id != UNKNOWN_AGENT_ID
    ]


@dataclass
class MatchResult:
    """一支候选编队对一条推荐的命中结果。"""

    team_idx: int
    agent_count: int
    by_name: bool = False


def match_one_plan_team(
    plan_team: TeamPlan,
    candidate_list: list[PredefinedTeamInfo],
    used_team_idx: set[int],
    used_agent_id: set[str],
    allow_agent_overlap: bool,
) -> MatchResult | None:
    """在候选里找这条推荐对应的编队；找不到返回 None。

    命中条件（任一）：

    1. 队名完全相同（只对用户配置有效，默认配置没有队名）；
    2. 推荐里的代理人全部出现在该编队里（包含关系）。

    命中多支时优先代理人数最少的，再按下标，结果可复现。
    """
    plan_agents = plan_team.agents
    plan_set = set(plan_agents)

    best: MatchResult | None = None
    for team in candidate_list:
        if team.idx in used_team_idx:
            continue

        team_agents = agents_of_team(team)
        team_set = set(team_agents)

        by_name = bool(plan_team.team_name) and (team.name or "") == plan_team.team_name
        by_agents = bool(plan_set) and plan_set.issubset(team_set)
        if not by_name and not by_agents:
            continue

        if not allow_agent_overlap and team_set & used_agent_id:
            continue

        current = MatchResult(
            team_idx=team.idx,
            agent_count=len(team_agents),
            by_name=by_name and not by_agents,
        )
        if best is None or _is_better(current, best):
            best = current

    return best


def _is_better(current: MatchResult, best: MatchResult) -> bool:
    """代理人数更少的优先（更贴近逐字一致），同数量时按下标。"""
    if current.agent_count != best.agent_count:
        return current.agent_count < best.agent_count
    return current.team_idx < best.team_idx


def select_team_for_room(
    room_plan: RoomPlan,
    candidate_list: list[PredefinedTeamInfo],
    used_team_idx: set[int],
    used_agent_id: set[str],
) -> int | None:
    """按优先级给一间房挑编队，返回编队下标；挑不到返回 None。

    两轮：严格轮要求代理人也不与其它房间重复，放宽轮只看编队不重复。
    每轮内部都按推荐顺序从上往下试，命中的第一条推荐决定结果。
    """
    for allow_agent_overlap in (False, True):
        for plan_team in room_plan.teams:
            if plan_team.is_empty():
                continue
            hit = match_one_plan_team(
                plan_team, candidate_list, used_team_idx, used_agent_id,
                allow_agent_overlap,
            )
            if hit is not None:
                return hit.team_idx
    return None
