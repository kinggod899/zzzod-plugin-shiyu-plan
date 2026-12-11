"""代理人 ID 与中文名的互转。

数据文件里允许写中文名（人可读、作者维护方便），也允许写 agent_id
（程序友好）；本模块统一归一化成 agent_id，显示时再转回中文名。

名字来源是主程序的 AgentEnum，**不另外维护一份名单** —— 游戏出新角色时
只要主程序补了 AgentEnum，这里自动跟上，不需要改任何插件代码。

缓存说明：映射结果带缓存，但缓存按「当前 AgentEnum 的角色 ID 元组」校验。
主程序角色表变了（升级 / 热更新）缓存自动失效，不会一直用旧名单。
"""
from __future__ import annotations

from enum import Enum

UNKNOWN_AGENT_ID = "unknown"

_id_to_name_cache: dict[str, str] | None = None
_name_to_id_cache: dict[str, str] | None = None
_cache_key: tuple[str, ...] | None = None


def _iter_agents() -> list:
    """当前主程序登记的全部代理人。取不到时返回空列表。"""
    try:
        from zzz_od.game_data.agent import AgentEnum
    except ImportError:
        return []

    # 兼容真实 Enum 与测试里替换成的普通可迭代对象
    if isinstance(AgentEnum, type) and issubclass(AgentEnum, Enum):
        return [member.value for member in AgentEnum]
    try:
        return [member.value for member in AgentEnum]
    except TypeError:
        return []


def _current_key() -> tuple[str, ...]:
    """缓存键：当前角色表里所有 agent_id 的有序元组。"""
    return tuple(agent.agent_id for agent in _iter_agents())


def _ensure_cache() -> None:
    """缓存失效时重建 id<->name 双向映射。

    主程序角色表一变（升级、热更新、测试替换），键就不同，自动重建。
    """
    global _id_to_name_cache, _name_to_id_cache, _cache_key
    key = _current_key()
    if _cache_key == key and _id_to_name_cache is not None and _name_to_id_cache is not None:
        return
    _id_to_name_cache = {agent.agent_id: agent.agent_name for agent in _iter_agents()}
    _name_to_id_cache = {name: agent_id for agent_id, name in _id_to_name_cache.items()}
    _cache_key = key


def invalidate_cache() -> None:
    """强制丢弃缓存，下次访问重建。热重载角色表后可主动调一次。"""
    global _id_to_name_cache, _name_to_id_cache, _cache_key
    _id_to_name_cache = None
    _name_to_id_cache = None
    _cache_key = None


def normalize_agent(value: str) -> str:
    """把中文名或 agent_id 统一成 agent_id；都不认识时原样返回（去空白）。"""
    text = (value or "").strip()
    if not text:
        return ""
    _ensure_cache()
    assert _id_to_name_cache is not None and _name_to_id_cache is not None
    if text in _id_to_name_cache:
        return text
    return _name_to_id_cache.get(text, text)


def normalize_agent_list(values: list[str]) -> list[str]:
    """批量归一化，去空、去重、保持顺序。"""
    result: list[str] = []
    for value in values:
        agent_id = normalize_agent(str(value))
        if not agent_id or agent_id == UNKNOWN_AGENT_ID:
            continue
        if agent_id in result:
            continue
        result.append(agent_id)
    return result


def display_agent(agent_id: str) -> str:
    """agent_id -> 中文名；不认识时原样返回。"""
    _ensure_cache()
    assert _id_to_name_cache is not None
    return _id_to_name_cache.get(agent_id, agent_id)


def display_agent_list(agent_ids: list[str]) -> str:
    """把代理人列表拼成「雅 / 柳 / 苍角」这样的可读文本。"""
    names = [display_agent(agent_id) for agent_id in agent_ids if agent_id]
    return " / ".join(names)


def all_agent_options() -> list[tuple[str, str]]:
    """全部代理人选项，按中文名排序，供编辑器下拉使用。"""
    _ensure_cache()
    assert _id_to_name_cache is not None
    return sorted(_id_to_name_cache.items(), key=lambda item: item[1])


def all_agent_types() -> list[str]:
    """职业的显示顺序：强攻、击破、支援、防护、异常、命破、锋御。

    顺序取自 AgentTypeEnum 的声明顺序，末尾的「未知」不返回。
    取不到时按空处理，调用方会退化成不分组的平铺列表。
    """
    try:
        from zzz_od.game_data.agent import AgentTypeEnum
    except ImportError:
        return []
    return [
        member.value for member in AgentTypeEnum
        if member.value and member.value != "未知"
    ]


def grouped_agent_options() -> list[tuple[str, list[tuple[str, str]]]]:
    """全部代理人按职业分组，返回 [(职业名, [(agent_id, 中文名), ...]), ...]。

    职业内部按中文名排序；职业顺序同 all_agent_types()。
    没有职业信息的角色归到「其他」，保证一个都不丢。
    """
    _ensure_cache()
    assert _id_to_name_cache is not None

    try:
        from zzz_od.game_data.agent import AgentEnum
    except ImportError:
        return [("全部", all_agent_options())]

    agents = list(AgentEnum)
    type_order = all_agent_types()
    buckets: dict[str, list[tuple[str, str]]] = {name: [] for name in type_order}
    for member in agents:
        agent = member.value
        type_name = getattr(getattr(agent, "agent_type", None), "value", "") or "其他"
        if type_name not in buckets:
            buckets.setdefault("其他", [])
            buckets[type_name] = []
        buckets[type_name].append((agent.agent_id, agent.agent_name))

    result: list[tuple[str, list[tuple[str, str]]]] = []
    for type_name, items in buckets.items():
        if len(items) == 0:
            continue
        result.append((type_name, sorted(items, key=lambda item: item[1])))
    return result
