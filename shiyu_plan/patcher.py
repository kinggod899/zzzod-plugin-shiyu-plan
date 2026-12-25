"""接管式舆防卫战第五间（三路防卫战）的配队选择与未达 S 重打。

接管点：

1. get_team_targets_for_multi_room：在它返回的每个 target 上打一个
   plan_room 标记（1..3），用以区分「第五间三间模式」和「前四间两个半场」。

2. ChoosePredefinedTeam._select_shiyu_teams：按「用户该间 → 默认该间 → 原版」
   挑队；接管成功或回落原版智能配队时都会发送通知。

3. ShiyuDefenseApp（多间模式节点）：当插件设置开启「未达 S 自动重打」时，
   每打完一间回到「三间选择」界面立刻识别该间当前评级；若不是 S，
   按「选中该间 → 下一步 → 开始挑战」原地重打，直到达成 S 或该间达到配置上限，
   再继续下一间。

补丁在插件 factory 初始化时安装一次，幂等。
"""
from __future__ import annotations

import functools
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import numpy as np

from one_dragon.base.geometry.point import Point
from one_dragon.base.geometry.rectangle import Rect
from one_dragon.utils import cv2_utils, str_utils
from one_dragon.utils.log_utils import log

from .agent_names import UNKNOWN_AGENT_ID, display_agent_list
from .plan_store import ResolvedPeriod, load_settings, resolve_current
from .team_matcher import agents_of_team, select_team_for_room

if TYPE_CHECKING:
    from cv2.typing import MatLike

    from one_dragon.base.matcher.match_result import MatchResultList

PATCH_MARK_ATTR = "_shiyu_plan_patched"
RETRY_PATCH_MARK_ATTR = "_shiyu_plan_retry_patched"
ROOM_TAG_ATTR = "plan_room"


@dataclass(frozen=True)
class RoomUiSpec:
    """1080p「式舆防卫战-三间选择」各间的识别与点击坐标。"""

    name: str
    title: str
    rank_rect: Rect
    border_rect: Rect
    click_point: Point


# 坐标基于 1080p「三间选择」实拍截图测量；左边框仅取各卡片独立垂直段，避免邻卡底边串扰
ROOM_SPECS: tuple[RoomUiSpec, ...] = (
    RoomUiSpec(
        name="第一间",
        title="房间一",
        rank_rect=Rect(1220, 215, 1300, 285),
        border_rect=Rect(728, 240, 744, 370),
        click_point=Point(1100, 310),
    ),
    RoomUiSpec(
        name="第二间",
        title="房间二",
        rank_rect=Rect(1220, 440, 1300, 505),
        border_rect=Rect(728, 464, 744, 594),
        click_point=Point(1100, 530),
    ),
    RoomUiSpec(
        name="第三间",
        title="房间三",
        rank_rect=Rect(1220, 665, 1300, 730),
        border_rect=Rect(728, 688, 744, 818),
        click_point=Point(1100, 755),
    ),
)

NEXT_OR_START_RECT = Rect(1590, 1000, 1850, 1055)
ROOM_TITLE_RECT = Rect(120, 210, 260, 275)
BACK_BTN_POINT = Point(97, 50)

SOURCE_TEXT = {
    "user": "我的配置",
    "default": "默认配置",
    "none": "未配置",
}


def _is_multi_room_targets(targets: list[Any]) -> bool:
    """所有 target 都带房间标记才认为来自第五间三间模式。"""
    if len(targets) == 0:
        return False
    return all(getattr(t, ROOM_TAG_ATTR, None) is not None for t in targets)


def _agents_of(candidate_list: list[Any], team_idx: int) -> list[str]:
    """取某个编队的代理人 ID（去占位符）。"""
    for team in candidate_list:
        if team.idx == team_idx:
            return agents_of_team(team)
    return []


def _format_team_desc(ctx: Any, team_idx: int) -> str:
    """把编队下标格式化成「队名（代理人1 / 代理人2）」供通知展示。"""
    team_config = getattr(ctx, "team_config", None)
    team = team_config.get_team_by_idx(team_idx) if team_config is not None else None
    if team is None:
        return f"编队#{team_idx + 1}" if team_idx >= 0 else "未选出"
    agents = [
        aid for aid in getattr(team, "agent_id_list", [])
        if aid and aid != UNKNOWN_AGENT_ID
    ]
    agent_text = display_agent_list(agents)
    team_name = getattr(team, "name", "") or f"编队#{team_idx + 1}"
    return f"{team_name}（{agent_text}）" if agent_text else team_name


def _send_notify(ctx: Any, content: str) -> None:
    """通过框架推送服务发一条通知；失败或未配置推送服务只记日志，不中断配队。"""
    if ctx is None:
        return
    try:
        notify_config = getattr(ctx, "notify_config", None)
        if notify_config is not None and not getattr(notify_config, "enable_notify", True):
            return
        push_service = getattr(ctx, "push_service", None)
        if push_service is None or not hasattr(push_service, "push_async"):
            return
        title = getattr(notify_config, "title", None) or "一条龙运行通知"
        push_service.push_async(title=title, content=content)
    except Exception:
        log.warning("第五间配队通知发送失败", exc_info=True)


def _notify_takeover_success(
    ctx: Any,
    resolved: ResolvedPeriod,
    picked: list[tuple[Any, int, str]],
) -> None:
    """插件接管配队成功通知。"""
    lines = [
        "【人工智能防卫战配队】第 5 关接管配队成功",
        f"期数：第 {resolved.label} 期（{resolved.range_text()}）",
    ]
    for target, team_idx, source in picked:
        room_no = getattr(target, ROOM_TAG_ATTR, "?")
        src_text = SOURCE_TEXT.get(source, source)
        lines.append(f"第 {room_no} 间（{src_text}）：{_format_team_desc(ctx, team_idx)}")
    _send_notify(ctx, "\n".join(lines))


def _notify_takeover_fallback(
    ctx: Any,
    reason: str,
    resolved: ResolvedPeriod | None,
    targets: list[Any],
    original_ok: bool,
) -> None:
    """插件未配出队伍，回落到原版智能配队通知。"""
    lines = [
        "【人工智能防卫战配队】第 5 关未配出，已回落原版智能配队",
        f"回落原因：{reason}",
    ]
    if resolved is not None:
        lines.append(f"期数：第 {resolved.label} 期（{resolved.range_text()}）")
    if original_ok:
        for target in targets:
            room_no = getattr(target, ROOM_TAG_ATTR, "?")
            team_idx = getattr(target, "team_idx", -1)
            lines.append(f"原版第 {room_no} 间：{_format_team_desc(ctx, team_idx)}")
    else:
        lines.append("原版智能配队也未能配出足够编队")
    _send_notify(ctx, "\n".join(lines))


def _apply_resolved(
    self: Any,
    resolved: ResolvedPeriod,
    candidate_list: list[Any],
) -> tuple[bool, list[tuple[Any, int, str]], str]:
    """按解析后的三间推荐挑队；返回 (是否成功, 命中列表, 失败原因)。"""
    all_targets = list(self.shiyu_target_list or [])
    if len(all_targets) == 0:
        return False, [], "目标房间列表为空"

    room_map = {room.room: room for room in resolved.rooms}
    used_team_idx: set[int] = set()
    used_agent_id: set[str] = set()
    picked: list[tuple[Any, int, str]] = []

    for target in all_targets:
        room_no = getattr(target, ROOM_TAG_ATTR, None)
        room_plan = room_map.get(room_no)
        if room_plan is None or room_plan.source == "none":
            reason = f"第 {room_no} 间没有可用的配队推荐"
            log.info("%s，使用原版自动配队", reason)
            return False, [], reason

        team_idx = select_team_for_room(
            room_plan, candidate_list, used_team_idx, used_agent_id,
        )
        if team_idx is None:
            src_text = SOURCE_TEXT.get(room_plan.source, room_plan.source)
            reason = f"第 {room_no} 间（{src_text}）没有匹配到可用编队"
            log.info("%s，使用原版自动配队", reason)
            return False, [], reason

        picked.append((target, team_idx, room_plan.source))
        used_team_idx.add(team_idx)
        used_agent_id.update(_agents_of(candidate_list, team_idx))

    for target, team_idx, _source in picked:
        target.team_idx = team_idx
        target.score = 0  # 计划选队不参与原版打分，置 0 以免误导日志

    click_targets = self.shiyu_click_target_list
    if click_targets is None:
        click_targets = all_targets
    self.target_team_idx_list = [t.team_idx for t in click_targets]
    if not all(team_idx >= 0 for team_idx in self.target_team_idx_list):
        return False, [], "目标编队下标无效"

    log.info(
        "第五间按第 %s 期（编号 %s）选队完成：%s",
        resolved.range_text(),
        resolved.label,
        [(getattr(t, ROOM_TAG_ATTR, "?"), idx, src) for t, idx, src in picked],
    )
    return True, picked, ""


def _tag_multi_room_targets() -> bool:
    """给三间模式返回的 target 打房间标记；重复调用不会重复包装。"""
    from zzz_od.application.shiyu_defense import shiyu_defense_team_utils as module

    original = getattr(module, "get_team_targets_for_multi_room", None)
    if original is None:
        log.warning("未找到 get_team_targets_for_multi_room，第五间配队计划不生效")
        return False
    if getattr(original, PATCH_MARK_ATTR, False):
        return False

    def patched(*args: Any, **kwargs: Any) -> Any:
        target_list = original(*args, **kwargs)
        room_count = kwargs.get("room_count")
        if room_count is None and len(args) >= 4:
            room_count = args[3]
        limit = int(room_count) if room_count is not None else len(target_list)
        for idx, target in enumerate(target_list):
            if idx >= limit:
                break
            setattr(target, ROOM_TAG_ATTR, idx + 1)
        return target_list

    setattr(patched, PATCH_MARK_ATTR, True)
    module.get_team_targets_for_multi_room = patched
    log.info("三间模式房间标记已安装")
    return True


def _is_room_selected(screen: MatLike, room_idx: int) -> bool:
    """通过卡片左侧独立竖边黄绿色高亮判断该间是否已被选中（RGB 口径）。"""
    spec = ROOM_SPECS[room_idx]
    patch = cv2_utils.crop_image_only(screen, spec.border_rect)
    if patch.size == 0:
        return False
    arr = patch.astype(np.int16)
    highlight = (arr[:, :, 1] - arr[:, :, 2] > 25) & (arr[:, :, 0] - arr[:, :, 2] > 20)
    return float(np.mean(highlight)) >= 0.1


def _read_room_rank(ctx: Any, screen: MatLike, room_idx: int) -> str:
    """识别「三间选择」界面指定房间的评级文字（如 S / S+ / A / B）。"""
    spec = ROOM_SPECS[room_idx]
    ocr_map = ctx.ocr.crop_and_run_ocr(screen, spec.rank_rect)
    tokens = [
        str_utils.remove_whitespace(text).upper()
        for text in ocr_map
        if str_utils.remove_whitespace(text)
    ]
    return tokens[0] if tokens else ""


def _find_ocr_text_center(
    ocr_map: dict[str, MatchResultList],
    target_text: str,
    crop_rect: Rect | None = None,
    lcs_percent: float = 0.7,
) -> Point | None:
    """在局部 OCR 结果里查找目标文本并返回 1080p 屏幕坐标中心点。

    crop_and_run_ocr 返回的是裁剪子图内的局部坐标，必须加回 crop_rect.left_top
    才能用于 1080p 点击；同时兼容按钮文本被 OCR 拆词（如 ['下一', '步']）。
    """
    offset_x = crop_rect.x1 if crop_rect is not None else 0
    offset_y = crop_rect.y1 if crop_rect is not None else 0

    for word, mr_list in ocr_map.items():
        if str_utils.find_by_lcs(target_text, word, percent=lcs_percent):
            if mr_list is not None and mr_list.max is not None:
                c = mr_list.max.center
                return Point(c.x + offset_x, c.y + offset_y)

    tokens: list[tuple[str, Any]] = []
    for word, mr_list in ocr_map.items():
        clean = str_utils.remove_whitespace(word)
        if clean and mr_list is not None and mr_list.max is not None:
            tokens.append((clean, mr_list.max))
    combined = "".join(text for text, _ in tokens)
    if combined and str_utils.find_by_lcs(target_text, combined, percent=lcs_percent):
        x1 = min(mr.rect.x1 for _, mr in tokens)
        y1 = min(mr.rect.y1 for _, mr in tokens)
        x2 = max(mr.rect.x2 for _, mr in tokens)
        y2 = max(mr.rect.y2 for _, mr in tokens)
        return Point((x1 + x2) // 2 + offset_x, (y1 + y2) // 2 + offset_y)

    return None


def _wrap_operation_node(
    cls: type[Any],
    attr_name: str,
    make_wrapper: Callable[[Callable[..., Any]], Callable[..., Any]],
    min_retry_times: int | None = None,
) -> None:
    """包装 @operation_node 节点方法并同步更新 OperationNode.op_method。

    Operation 在运行时通过 node.op_method(self) 调度，仅替换类属性无法生效。
    """
    orig_func = getattr(cls, attr_name)
    node = getattr(orig_func, "operation_node_annotation", None)
    base_method = (
        node.op_method
        if node is not None and getattr(node, "op_method", None) is not None
        else orig_func
    )
    wrapper = functools.wraps(orig_func)(make_wrapper(base_method))
    if node is not None:
        node.op_method = wrapper
        if min_retry_times is not None and node.node_max_retry_times < min_retry_times:
            node.node_max_retry_times = min_retry_times
        wrapper.operation_node_annotation = node
    setattr(cls, attr_name, wrapper)


def _reset_room_retry_state(app: Any) -> None:
    """重置第五间未达 S 重打的运行时状态。"""
    app._shiyu_plan_retry_used = {}
    app._shiyu_plan_done_rooms = set()
    app._shiyu_plan_retrying_room_idx = None
    app._shiyu_plan_start_clicked = False
    app._shiyu_plan_start_click_count = 0
    app._shiyu_plan_room_team_map = {}
    app._shiyu_plan_rank_empty_retries = 0
    app._shiyu_plan_select_clicks = 0


def _ensure_retry_state(app: Any) -> None:
    if not hasattr(app, "_shiyu_plan_retry_used"):
        _reset_room_retry_state(app)


def _record_room_teams(app: Any) -> None:
    """在 multi_room_deploy 清空 team.team_idx 之前，缓存各间的实际编队下标。"""
    _ensure_retry_state(app)
    room_teams = list(getattr(app, "room_teams", []) or [])
    for idx, team in enumerate(room_teams):
        if getattr(team, "team_idx", -1) >= 0:
            app._shiyu_plan_room_team_map[idx] = team.team_idx
    cur_idx = getattr(app, "current_room_idx", -1)
    cur_team_idx = getattr(app, "current_room_team_idx", -1)
    if 0 <= cur_idx < len(ROOM_SPECS) and cur_team_idx >= 0:
        app._shiyu_plan_room_team_map[cur_idx] = cur_team_idx


def _find_pending_retry_room(app: Any) -> int | None:
    """找一个在本轮已打完、尚未确认结案、且本轮记住过配队的房间下标。"""
    room_teams = list(getattr(app, "room_teams", []) or [])
    done_rooms: set[int] = getattr(app, "_shiyu_plan_done_rooms", set())
    team_map: dict[int, int] = getattr(app, "_shiyu_plan_room_team_map", {})
    for idx in range(min(len(room_teams), len(ROOM_SPECS))):
        if idx in done_rooms:
            continue
        if not getattr(room_teams[idx], "is_completed", False):
            continue
        if idx not in team_map:
            done_rooms.add(idx)
            continue
        return idx
    return None


def _find_node5_point(ctx: Any, screen: MatLike) -> Point | None:
    """在「式舆防卫战」选关主界面定位第五间按钮中心（兼容已通关后的蓝/黄徽章态）。"""
    area = ctx.screen_loader.get_area("式舆防卫战", "节点-05")
    sub = cv2_utils.crop_image_only(screen, area.rect)
    if sub.size == 0:
        return None

    exact = ctx.tm.match_template(
        sub,
        area.template_sub_dir,
        area.template_id,
        threshold=area.template_match_threshold,
    )
    if exact.max is not None:
        c = exact.max.center
        return Point(c.x + area.rect.x1, c.y + area.rect.y1)

    relaxed = ctx.tm.match_template(
        sub,
        area.template_sub_dir,
        area.template_id,
        threshold=0.52,
        only_best=False,
    )
    tm_hits = sorted(relaxed, key=lambda m: m.confidence, reverse=True)

    ocr_map = ctx.ocr.crop_and_run_ocr(screen, area.rect)
    expulsion_mr = None
    num05_mr = None
    for word, mr_list in ocr_map.items():
        if mr_list is None or mr_list.max is None:
            continue
        clean = str_utils.remove_whitespace(word).upper()
        if str_utils.find_by_lcs("EXPULSION", clean, percent=0.7):
            expulsion_mr = mr_list.max
            break
        if clean == "05" and num05_mr is None:
            num05_mr = mr_list.max

    if expulsion_mr is not None:
        exp_x = expulsion_mr.center.x + area.rect.x1
        for hit in tm_hits:
            hit_x = hit.center.x + area.rect.x1
            if abs(hit_x - exp_x) <= 80:
                return Point(hit_x, hit.center.y + area.rect.y1)
        return Point(exp_x, expulsion_mr.center.y + area.rect.y1 + 70)

    if num05_mr is not None:
        return Point(num05_mr.center.x + area.rect.x1, num05_mr.center.y + area.rect.y1)

    if tm_hits:
        best = tm_hits[0]
        second_conf = tm_hits[1].confidence if len(tm_hits) > 1 else 0.0
        if best.confidence >= 0.55 and (best.confidence - second_conf >= 0.08 or len(tm_hits) == 1):
            return Point(best.center.x + area.rect.x1, best.center.y + area.rect.y1)

    return None


def _seek_and_enter_node5(app: Any) -> Any:
    """测试模式下强制点击「节点-05」进入第五间。"""
    app.current_node_idx = 5
    app.current_room_idx = 0
    app.room_teams = []
    pt = _find_node5_point(app.ctx, app.last_screenshot)
    if pt is not None:
        app.ctx.controller.click(pt)
        app._shiyu_plan_test_seeking_node5 = False
        app._shiyu_plan_test_replayed_node5 = True
        log.info("测试模式：点击节点-05 (%d, %d) 进入第五间重置重打", pt.x, pt.y)
        return app.round_success("节点-05", wait=1)

    region = app.ctx.screen_loader.get_area("式舆防卫战", "节点区域")
    start_point = region.rect.center
    end_point = start_point + Point(-300, 0)
    app.ctx.controller.drag_to(start=start_point, end=end_point)
    return app.round_retry("未找到 节点-05", wait=1)


def _patch_room_retry() -> bool:
    """安装第五间任意一路未达 S 自动重打与测试模式重进补丁；重复调用不会重复包装。"""
    from zzz_od.application.shiyu_defense.shiyu_defense_app import (
        MULTI_ROOM_NODES,
        ShiyuDefenseApp,
    )

    if getattr(ShiyuDefenseApp, RETRY_PATCH_MARK_ATTR, False):
        return False

    def make_choose_node_idx(orig: Callable[..., Any]) -> Callable[..., Any]:
        def wrapped(self: Any) -> Any:
            settings = load_settings()
            if settings.test_mode_replay_node5 and not getattr(
                self, "_shiyu_plan_test_replayed_node5", False
            ):
                if getattr(self, "_shiyu_plan_test_seeking_node5", False):
                    return _seek_and_enter_node5(self)
                result = orig(self)
                if getattr(result, "status", None) == self.STATUS_ALL_FINISHED:
                    on_main = self.round_by_find_area(
                        self.last_screenshot, "式舆防卫战", "战报",
                    )
                    if on_main.is_success:
                        self._shiyu_plan_test_seeking_node5 = True
                        log.info(
                            "测试模式已开启：识别到已全部通关，接管流程改由第五间重置重打一轮",
                        )
                        return _seek_and_enter_node5(self)
                return result
            return orig(self)

        return wrapped

    def make_check_weakness(orig: Callable[..., Any]) -> Callable[..., Any]:
        def wrapped(self: Any) -> Any:
            result = orig(self)
            if (
                getattr(self, "current_node_idx", 0) in MULTI_ROOM_NODES
                and getattr(result, "status", None) == "多间模式"
            ):
                _reset_room_retry_state(self)
            return result

        return wrapped

    def make_multi_room_select(orig: Callable[..., Any]) -> Callable[..., Any]:
        def wrapped(self: Any) -> Any:
            if getattr(self, "current_node_idx", 0) not in MULTI_ROOM_NODES:
                return orig(self)
            _ensure_retry_state(self)
            _record_room_teams(self)
            self._shiyu_plan_retrying_room_idx = None

            max_retry = load_settings().room_retry_count
            if max_retry <= 0:
                return orig(self)

            while (check_idx := _find_pending_retry_room(self)) is not None:
                spec = ROOM_SPECS[check_idx]
                ready = self.round_by_find_area(
                    self.last_screenshot, "式舆防卫战-三间选择", "本期最佳总分",
                )
                if not ready.is_success:
                    return self.round_retry("等待三间选择界面", wait=1)

                rank = _read_room_rank(self.ctx, self.last_screenshot, check_idx)
                if not rank:
                    empty_retries = getattr(self, "_shiyu_plan_rank_empty_retries", 0)
                    if empty_retries < 2:
                        self._shiyu_plan_rank_empty_retries = empty_retries + 1
                        return self.round_retry(f"等待识别{spec.name}评价", wait=1)
                self._shiyu_plan_rank_empty_retries = 0

                used = self._shiyu_plan_retry_used.get(check_idx, 0)
                if rank.startswith("S"):
                    log.info("第五间%s已达成 %s 评价（重打 %d 次）", spec.name, rank, used)
                    self._shiyu_plan_done_rooms.add(check_idx)
                    self._shiyu_plan_select_clicks = 0
                    continue

                if used >= max_retry:
                    log.info(
                        "第五间%s当前评价 %s，重打已达配置上限（%d/%d），继续后续流程",
                        spec.name, rank or "未识别", used, max_retry,
                    )
                    self._shiyu_plan_done_rooms.add(check_idx)
                    self._shiyu_plan_select_clicks = 0
                    continue

                select_clicks = getattr(self, "_shiyu_plan_select_clicks", 0)
                if not _is_room_selected(self.last_screenshot, check_idx) and select_clicks < 3:
                    self._shiyu_plan_select_clicks = select_clicks + 1
                    log.info(
                        "第五间%s当前评价 %s（未达 S），点击选中%s",
                        spec.name, rank or "未识别", spec.name,
                    )
                    self.ctx.controller.click(spec.click_point)
                    return self.round_wait(f"选中{spec.name}", wait=0.8)

                self._shiyu_plan_select_clicks = 0
                self._shiyu_plan_retry_used[check_idx] = used + 1
                self._shiyu_plan_retrying_room_idx = check_idx
                self._shiyu_plan_start_clicked = False
                self._shiyu_plan_start_click_count = 0
                self.current_room_idx = check_idx
                saved_team_idx = self._shiyu_plan_room_team_map.get(check_idx, -1)
                if saved_team_idx >= 0:
                    self.current_room_team_idx = saved_team_idx
                log.info(
                    "第五间%s当前评价 %s（未达 S），开始第 %d/%d 次重打",
                    spec.name,
                    rank or "未识别",
                    used + 1,
                    max_retry,
                )
                return self.round_success(f"重打{spec.name}", wait=0.5)

            return orig(self)

        return wrapped

    def make_multi_room_wait_prepare(orig: Callable[..., Any]) -> Callable[..., Any]:
        def wrapped(self: Any) -> Any:
            if getattr(self, "current_node_idx", 0) not in MULTI_ROOM_NODES:
                return orig(self)
            target_idx = getattr(self, "_shiyu_plan_retrying_room_idx", None)
            if target_idx is None:
                res = orig(self)
                _record_room_teams(self)
                return res

            spec = ROOM_SPECS[target_idx]
            btn_ocr = self.ctx.ocr.crop_and_run_ocr(self.last_screenshot, NEXT_OR_START_RECT)
            start_center = _find_ocr_text_center(
                btn_ocr, "开始挑战", crop_rect=NEXT_OR_START_RECT,
            )
            if start_center is not None:
                title_ocr = self.ctx.ocr.crop_and_run_ocr(self.last_screenshot, ROOM_TITLE_RECT)
                title_text = "".join(title_ocr.keys())
                wrong_titles = [
                    other.title for idx, other in enumerate(ROOM_SPECS) if idx != target_idx
                ]
                if any(wrong in title_text for wrong in wrong_titles):
                    log.warning(
                        "重打%s时误入「%s」，返回重选", spec.name, title_text,
                    )
                    self.ctx.controller.click(BACK_BTN_POINT)
                    return self.round_wait("返回三间选择", wait=1)
                return self.round_success("预备编队完成", wait=0.2)

            # 若该间尚未形成锁定记录（极少数场景直接进了编队页），交回原版预备编队流程
            prepare_area = self.round_by_find_area(self.last_screenshot, "实战模拟室", "预备编队")
            if prepare_area.is_success:
                self._shiyu_plan_retrying_room_idx = None
                return orig(self)

            next_center = _find_ocr_text_center(
                btn_ocr, "下一步", crop_rect=NEXT_OR_START_RECT,
            )
            if next_center is not None:
                on_select = self.round_by_find_area(
                    self.last_screenshot, "式舆防卫战-三间选择", "本期最佳总分",
                )
                if on_select.is_success and not _is_room_selected(self.last_screenshot, target_idx):
                    self.ctx.controller.click(spec.click_point)
                    return self.round_wait(f"重新选中{spec.name}", wait=0.8)
                self.ctx.controller.click(next_center)
                return self.round_wait("点击下一步", wait=1)

            return self.round_retry("等待开始挑战", wait=1)

        return wrapped

    def make_multi_room_deploy(orig: Callable[..., Any]) -> Callable[..., Any]:
        def wrapped(self: Any) -> Any:
            if getattr(self, "current_node_idx", 0) not in MULTI_ROOM_NODES:
                return orig(self)
            target_idx = getattr(self, "_shiyu_plan_retrying_room_idx", None)
            if target_idx is None:
                _record_room_teams(self)
                return orig(self)

            self.current_room_idx = target_idx
            saved_team_idx = self._shiyu_plan_room_team_map.get(target_idx, -1)
            if saved_team_idx >= 0:
                self.current_room_team_idx = saved_team_idx

            btn_ocr = self.ctx.ocr.crop_and_run_ocr(self.last_screenshot, NEXT_OR_START_RECT)
            start_center = _find_ocr_text_center(
                btn_ocr, "开始挑战", crop_rect=NEXT_OR_START_RECT,
            )
            if start_center is not None:
                clicks = getattr(self, "_shiyu_plan_start_click_count", 0)
                if clicks >= 5:
                    self._shiyu_plan_retrying_room_idx = None
                    return self.round_fail("多次点击开始挑战无响应")
                self._shiyu_plan_start_click_count = clicks + 1
                self._shiyu_plan_start_clicked = True
                self.ctx.controller.click(start_center)
                return self.round_wait("点击开始挑战", wait=1)

            if getattr(self, "_shiyu_plan_start_clicked", False):
                self._shiyu_plan_retrying_room_idx = None
                self._shiyu_plan_start_clicked = False
                self._shiyu_plan_start_click_count = 0
                return self.round_success("开始挑战", wait=0.5)

            return self.round_retry("未找到开始挑战", wait=1)

        return wrapped

    _wrap_operation_node(
        ShiyuDefenseApp, "choose_node_idx", make_choose_node_idx,
        min_retry_times=8,
    )
    _wrap_operation_node(ShiyuDefenseApp, "check_weakness", make_check_weakness)
    _wrap_operation_node(ShiyuDefenseApp, "multi_room_select", make_multi_room_select)
    _wrap_operation_node(
        ShiyuDefenseApp, "multi_room_wait_prepare", make_multi_room_wait_prepare,
        min_retry_times=15,
    )
    _wrap_operation_node(
        ShiyuDefenseApp, "multi_room_deploy", make_multi_room_deploy,
        min_retry_times=15,
    )
    setattr(ShiyuDefenseApp, RETRY_PATCH_MARK_ATTR, True)
    log.info("式舆防卫战第五间未达 S 自动重打补丁已安装")
    return True


def install() -> bool:
    """安装配队接管与未达 S 自动重打补丁；重复调用不会重复包装。"""
    from zzz_od.operation.choose_predefined_team import ChoosePredefinedTeam

    _tag_multi_room_targets()
    _patch_room_retry()

    if getattr(ChoosePredefinedTeam, PATCH_MARK_ATTR, False):
        return False

    original = ChoosePredefinedTeam._select_shiyu_teams

    def patched_select_shiyu_teams(self: ChoosePredefinedTeam) -> bool:
        targets = list(self.shiyu_target_list or [])
        # 只接管第五间三间模式；前四间的两个半场没有房间标记，直接原版
        if not _is_multi_room_targets(targets):
            return original(self)

        resolved: ResolvedPeriod | None = None
        fallback_reason = "未知原因"
        try:
            resolved = resolve_current()
            if resolved is None:
                fallback_reason = "今天没有可用的配队推荐（用户与默认配置都没覆盖）"
                log.info("%s，使用原版自动配队", fallback_reason)
            else:
                candidate_list = [
                    team
                    for team_idx in self.scanned_team_idx_list
                    if (team := self.ctx.team_config.get_team_by_idx(team_idx)) is not None
                ]
                applied, picked, reason = _apply_resolved(self, resolved, candidate_list)
                if applied:
                    _notify_takeover_success(self.ctx, resolved, picked)
                    return True
                fallback_reason = reason
        except Exception as exc:
            fallback_reason = f"配队计划执行异常（{type(exc).__name__}）"
            log.warning("第五间配队计划执行失败，回落原版配队", exc_info=True)

        original_ok = original(self)
        _notify_takeover_fallback(self.ctx, fallback_reason, resolved, targets, original_ok)
        return original_ok

    ChoosePredefinedTeam._select_shiyu_teams = patched_select_shiyu_teams  # type: ignore[method-assign]
    setattr(ChoosePredefinedTeam, PATCH_MARK_ATTR, True)
    log.info("式舆防卫战第五间配队计划补丁已安装")
    return True


def is_installed() -> bool:
    """配队接管是否已经安装。"""
    from zzz_od.operation.choose_predefined_team import ChoosePredefinedTeam

    return bool(getattr(ChoosePredefinedTeam, PATCH_MARK_ATTR, False))
