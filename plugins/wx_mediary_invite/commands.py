"""Parse Enterprise WeChat text commands and run them against Mediary invitations."""

import datetime
import json
import logging
import re
import string
import threading
from dataclasses import dataclass, field

from .api.mediary_api import MediaryError, client, invitation_status, parse_time
from .utils import MAX_HOURS, MIN_HOURS, config, data_dir


logger = logging.getLogger(__name__)
CST = datetime.timezone(datetime.timedelta(hours=8))
LIST_LIMIT = 10
BATCH_KEEP = 200
DEFAULT_CARD_TEMPLATE = (
    "🎬 {site} 邀请\n"
    "注册链接：{invite_url}\n"
    "有效期：{hours_text}内注册（{expire_at} 前），链接仅限 1 人使用\n"
    "可看内容：{scope}\n"
    "Emby 服务器：{server_url}\n"
    "打开注册链接，设置用户名和密码即可。"
)
ACTIONS = {
    "邀请": "generate",
    "卡密": "generate",
    "发卡": "generate",
    "生成": "generate",
    "库存": "stock",
    "待用": "stock",
    "记录": "history",
    "兑换记录": "history",
    "作废": "revoke",
    "帮助": "help",
    "help": "help",
    "菜单": "help",
}
COMMAND_PATTERN = re.compile(
    r"^(" + "|".join(sorted(map(re.escape, ACTIONS), key=len, reverse=True)) + r")\s*(.*)$",
    re.IGNORECASE | re.DOTALL,
)
HOURS_PATTERN = re.compile(r"^(\d+)\s*(?:小时|h|hr|hrs)$", re.IGNORECASE)
DAYS_PATTERN = re.compile(r"^(\d+)\s*(?:天|d)$", re.IGNORECASE)
COUNT_PATTERN = re.compile(r"^(\d+)\s*(?:张|个|份)$")
ID_PATTERN = re.compile(r"^#?(\d+)$")
# 旧插件习惯：「卡密1」「库存1」里紧跟的数字表示站点；Mediary 只有一个站点，直接忽略 1。
LEGACY_SITE_PATTERN = re.compile(r"^(卡密|发卡|生成|库存|记录|作废)1(?=\s|$)")
batch_lock = threading.Lock()


@dataclass
class Command:
    action: str
    count: int = 1
    hours: int = 0
    libraries: list[str] = field(default_factory=list)
    target: str = ""
    error: str = ""


def parse_command(text: str) -> Command:
    text = (text or "").strip()
    text = LEGACY_SITE_PATTERN.sub(r"\1", text)
    match = COMMAND_PATTERN.match(text)
    if not match:
        return Command("help")
    action = ACTIONS[match.group(1).lower()]
    tokens = match.group(2).split()
    command = Command(action)
    if action == "help":
        return command
    if action == "revoke":
        if len(tokens) != 1:
            command.error = "用法：作废 批次号，或 作废 #邀请编号"
        else:
            command.target = tokens[0]
        return command
    if action != "generate":
        if tokens:
            command.error = "无法识别：" + " ".join(tokens)
        return command

    count = hours = None
    for token in tokens:
        if m := HOURS_PATTERN.match(token):
            hours = int(m.group(1))
        elif m := DAYS_PATTERN.match(token):
            hours = int(m.group(1)) * 24
        elif m := COUNT_PATTERN.match(token):
            count = int(m.group(1))
        elif token.isdigit():
            command.error = f"无法识别：{token}；张数写成 2张，有效期写成 72小时 或 3天"
            return command
        else:
            command.libraries.append(token)
    command.count = count if count is not None else 1
    command.hours = hours if hours is not None else config.default_hours
    if not 1 <= command.count <= config.max_count:
        command.error = f"张数需要在 1 到 {config.max_count} 之间"
    elif not MIN_HOURS <= command.hours <= MAX_HOURS:
        command.error = "有效期需要在 1 小时到 30 天之间（Mediary 限制）"
    return command


def render_card(template: str, values: dict[str, str]) -> str:
    """Fill a card template, dropping lines whose placeholders are empty."""
    lines = []
    for line in template.splitlines():
        names = [name for _, name, _, _ in string.Formatter().parse(line) if name]
        if any(not str(values.get(name, "")).strip() for name in names if name in values):
            continue
        try:
            lines.append(line.format_map(_KeepUnknown(values)))
        except (ValueError, IndexError):
            lines.append(line)
    return "\n".join(lines).strip()


class _KeepUnknown(dict):
    def __missing__(self, key):
        return "{" + key + "}"


def hours_text(hours: int) -> str:
    if hours % 24 == 0:
        return f"{hours // 24} 天"
    return f"{hours} 小时"


def format_time(value) -> str:
    parsed = parse_time(value)
    return parsed.astimezone(CST).strftime("%m-%d %H:%M") if parsed else "-"


def help_text() -> str:
    return (
        f"🎫 {config.site_name} 邀请助手（Mediary）\n\n"
        "邀请 → 生成 1 个注册链接\n"
        "邀请 3张 72小时 → 指定个数、有效期（也可写 3天）\n"
        "邀请 国产剧集 欧美剧集 → 只开放这几个媒体库\n"
        "库存 → 还没被使用的邀请\n"
        "记录 → 最近被使用的邀请和注册的用户\n"
        "作废 批次号 / 作废 #编号 → 让未使用的链接立即失效\n\n"
        f"默认 {hours_text(config.default_hours)}、全部媒体库，单次最多 {config.max_count} 张；"
        "链接只在生成时显示一次，丢了就作废重发"
    )


# ---------------------------------------------------------------------------
# 批次：Mediary 没有批次概念，由插件把一次生成的邀请编号记在本地
# ---------------------------------------------------------------------------


def _batch_file():
    return data_dir() / "batches.json"


def load_batches() -> dict[str, list[int]]:
    try:
        data = json.loads(_batch_file().read_text(encoding="utf-8"))
        return {str(k): [int(i) for i in v] for k, v in data.items()} if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def save_batch(batch_id: str, ids: list[int]) -> None:
    with batch_lock:
        batches = load_batches()
        batches[batch_id] = ids
        if len(batches) > BATCH_KEEP:
            batches = dict(list(batches.items())[-BATCH_KEEP:])
        path = _batch_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(batches, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(path)


def _batch_of(invitation_id: int, batches: dict[str, list[int]]) -> str:
    for batch_id, ids in batches.items():
        if invitation_id in ids:
            return batch_id
    return ""


def _new_batch_id(existing: dict[str, list[int]]) -> str:
    base = datetime.datetime.now(CST).strftime("%Y%m%d-%H%M%S")
    batch_id, n = base, 2
    while batch_id in existing:
        batch_id, n = f"{base}-{n}", n + 1
    return batch_id


# ---------------------------------------------------------------------------
# 命令处理
# ---------------------------------------------------------------------------


def _resolve_libraries(names: list[str], api) -> tuple[list[str], list[str], str]:
    """Return (library_ids, display_names, error)."""
    if not names:
        return [], [], ""
    libraries = api.libraries()
    by_name = {str(item.get("name") or "").lower(): item for item in libraries}
    ids, display, unknown = [], [], []
    for name in names:
        item = by_name.get(name.lower())
        if item is None:
            unknown.append(name)
        elif str(item.get("id")) not in ids:
            ids.append(str(item.get("id")))
            display.append(str(item.get("name")))
    if unknown:
        available = "、".join(str(item.get("name")) for item in libraries)
        return [], [], f"没有媒体库：{' '.join(unknown)}；可用：{available}"
    return ids, display, ""


def _generate(command: Command) -> list[str]:
    api = client()
    library_ids, library_names, error = _resolve_libraries(command.libraries, api)
    if error:
        return ["❌ " + error]
    created = []
    failure = ""
    for _ in range(command.count):
        try:
            created.append(api.create(command.hours, library_ids))
        except MediaryError as exc:
            failure = str(exc)
            break
    if not created:
        return [f"❌ {failure or '创建邀请失败'}"]
    with batch_lock:
        batch_id = _new_batch_id(load_batches())
    save_batch(batch_id, [item.id for item in created])
    scope = "、".join(library_names) if library_names else "全部媒体库"
    template = config.card_template or DEFAULT_CARD_TEMPLATE
    messages = [
        render_card(
            template,
            {
                "site": config.site_name,
                "invite_url": item.url,
                "hours": str(command.hours),
                "hours_text": hours_text(command.hours),
                "expire_at": format_time(item.expires_at),
                "scope": scope,
                "server_url": config.server_url or item.public_base_url.rstrip("/"),
                "batch_id": batch_id,
                "id": str(item.id),
            },
        )
        for item in created
    ]
    summary = (
        f"✅ {config.site_name} 已生成 {len(created)} 个邀请（{hours_text(command.hours)} · {scope}）\n"
        f"批次：{batch_id}\n作废请发：作废 {batch_id}"
    )
    if len(created) != command.count:
        summary += f"\n⚠️ 请求 {command.count} 个，只成功 {len(created)} 个：{failure}"
    _record("invites.generated", batch_id, f"生成 {len(created)} 个邀请（{hours_text(command.hours)} · {scope}）")
    logger.info("Mediary 邀请已生成: batch=%s count=%s hours=%s", batch_id, len(created), command.hours)
    return messages + [summary]


def _stock(command: Command) -> list[str]:
    items = [item for item in client().invitations() if invitation_status(item) == "active"]
    if not items:
        return [f"📦 {config.site_name} 没有待使用的邀请"]
    batches = load_batches()
    items.sort(key=lambda item: int(item.get("id") or 0), reverse=True)
    lines = [f"📦 {config.site_name} 待使用邀请（共 {len(items)} 个）"]
    for item in items[:LIST_LIMIT]:
        batch = _batch_of(int(item.get("id") or 0), batches)
        scope = "全部库" if item.get("access_mode") == "all" else f"{len(item.get('library_ids') or [])} 个库"
        lines.append(f"#{item.get('id')}  {format_time(item.get('expires_at'))} 过期  {scope}" + (f"  批次 {batch}" if batch else ""))
    if len(items) > LIST_LIMIT:
        lines.append(f"…另有 {len(items) - LIST_LIMIT} 个")
    lines.append("链接只在生成时显示，丢失请作废后重发")
    return ["\n".join(lines)]


def _match_user(used_at, users: list[dict]) -> str:
    used = parse_time(used_at)
    if not used:
        return ""
    best, best_gap = "", 120.0
    for user in users:
        created = parse_time(user.get("created_at"))
        if created is None:
            continue
        gap = abs((created - used).total_seconds())
        if gap <= best_gap:
            best, best_gap = str(user.get("username") or ""), gap
    return best


def _history(command: Command) -> list[str]:
    api = client()
    used = [item for item in api.invitations() if item.get("used_at")]
    if not used:
        return [f"🧾 {config.site_name} 暂无被使用的邀请"]
    used.sort(key=lambda item: str(item.get("used_at")), reverse=True)
    try:
        users = api.users()
    except MediaryError:
        users = []
    lines = [f"🧾 {config.site_name} 最近使用的邀请"]
    for item in used[:LIST_LIMIT]:
        lines.append(f"{format_time(item.get('used_at'))}  #{item.get('id')}  {_match_user(item.get('used_at'), users) or '-'}")
    return ["\n".join(lines)]


def _revoke(command: Command) -> list[str]:
    target = command.target
    api = client()
    batches = load_batches()
    if target in batches:
        ids, label = batches[target], f"批次 {target}"
    elif m := ID_PATTERN.match(target):
        ids, label = [int(m.group(1))], f"邀请 #{m.group(1)}"
    else:
        if target not in batches:
            return [f"❌ 没有找到批次 {target}（只认本插件生成的批次；单个邀请可发 作废 #编号）"]
        ids, label = batches[target], f"批次 {target}"
    current = {int(item.get("id") or 0): item for item in api.invitations()}
    revoked, skipped = [], []
    for invitation_id in ids:
        item = current.get(invitation_id)
        if item is None:
            skipped.append(f"#{invitation_id} 已不存在")
        elif invitation_status(item) == "used":
            skipped.append(f"#{invitation_id} 已被使用，保留")
        else:
            api.delete(invitation_id)
            revoked.append(f"#{invitation_id}")
    _record("invites.revoked", target, f"作废 {len(revoked)} 个邀请")
    logger.info("Mediary 邀请已作废: target=%s revoked=%s", target, len(revoked))
    lines = [f"🗑️ {config.site_name} {label}：作废 {len(revoked)} 个" + (f"（{'、'.join(revoked)}）" if revoked else "")]
    lines.extend(skipped)
    return ["\n".join(lines)]


def _record(event_type: str, key: str, summary: str) -> None:
    try:
        from notifyhub.plugins.sdk import record_event

        record_event(event_type, key, f"Mediary {config.site_name} 邀请", summary)
    except Exception as exc:
        logger.debug("记录邀请事件失败: %s", type(exc).__name__)


HANDLERS = {"generate": _generate, "stock": _stock, "history": _history, "revoke": _revoke}


def handle_command(text: str) -> list[str]:
    command = parse_command(text)
    if command.action == "help":
        return [help_text()]
    if command.error:
        return ["❌ " + command.error]
    try:
        return HANDLERS[command.action](command)
    except MediaryError as exc:
        return [f"❌ {exc}"]
