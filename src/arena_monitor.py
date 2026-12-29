#!/usr/bin/env python3
"""Arena five-leaderboard monitor.

The monitor reads Arena's official historical leaderboard dataset on Hugging
Face, stores immutable snapshots, compares the current data with the last
snapshot, and reports only the four event types selected for V1.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import io
import json
import math
import os
import smtplib
import ssl
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Callable, Iterable


DATASET = "lmarena-ai/leaderboard-dataset"
DATASET_API = "https://datasets-server.huggingface.co/filter"
DATASET_PARQUET_BASE = f"https://huggingface.co/datasets/{DATASET}/resolve/main"
DATASET_TREE_API = f"https://huggingface.co/api/datasets/{DATASET}/tree/main"
DATASET_PAGE = "https://huggingface.co/datasets/lmarena-ai/leaderboard-dataset"

# 保守控制在 24 KB（按 ASCII 转义后的 JSON 字节数），同时兼容飞书自定义机器人 20-30 KB 与 100 KB 卡片限制。
FEISHU_MAX_CARD_BYTES = 24_000

BOARDS: dict[str, dict[str, str]] = {
    "text": {
        "label": "Text",
        "subset": "text_style_control",
        "url": "https://arena.ai/leaderboard/text",
    },
    "agent": {
        "label": "Agent",
        "subset": "agent",
        "url": "https://arena.ai/leaderboard/agent",
    },
    "webdev": {
        "label": "WebDev",
        "subset": "webdev",
        "url": "https://arena.ai/leaderboard/code/webdev",
    },
    "text-to-image": {
        "label": "Text-to-Image",
        "subset": "text_to_image",
        "url": "https://arena.ai/leaderboard/text-to-image",
    },
    "image-edit": {
        "label": "Image Edit",
        "subset": "image_edit",
        "url": "https://arena.ai/leaderboard/image-edit",
    },
}

EVENT_LABELS = {
    "added": "新模型进入榜单",
    "removed": "模型从榜单消失",
    "leader_changed": "榜首变化",
    "entered_top": "进入 Top 区间",
    "left_top": "跌出 Top 区间",
}


@dataclass(frozen=True)
class ChangeEvent:
    board: str
    kind: str
    model: str | None = None
    old_rank: int | None = None
    new_rank: int | None = None
    boundary: int | None = None
    old_leaders: tuple[str, ...] = ()
    new_leaders: tuple[str, ...] = ()


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_utc(value: datetime) -> str:
    return value.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def normalize_name(name: str) -> str:
    return " ".join(name.casefold().strip().split())


def load_aliases(path: Path | None) -> dict[str, str]:
    if path is None or not path.exists():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("别名文件必须是 JSON 对象")
    aliases: dict[str, str] = {}
    for alias, canonical in raw.items():
        aliases[normalize_name(str(alias))] = normalize_name(str(canonical))
    return aliases


def model_key(name: str, aliases: dict[str, str]) -> str:
    normalized = normalize_name(name)
    return aliases.get(normalized, normalized)


def request_bytes(
    url: str,
    *,
    accept: str = "*/*",
    retries: int = 4,
    timeout: int = 60,
) -> bytes:
    request = urllib.request.Request(
        url,
        headers={
            "Accept": accept,
            "User-Agent": "arena-monitor-v1/1.0",
        },
    )
    last_error: Exception | None = None
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            last_error = exc
            if exc.code != 429 and exc.code < 500:
                raise
            if attempt + 1 < retries:
                time.sleep(2**attempt)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = exc
            if attempt + 1 < retries:
                time.sleep(2**attempt)
    raise RuntimeError(f"请求 Arena 官方数据失败：{last_error}") from last_error


def request_json(url: str, retries: int = 4) -> dict[str, Any]:
    try:
        raw = request_bytes(url, accept="application/json", retries=retries)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"请求 Arena 官方数据失败：{exc}") from exc
    return json.loads(raw.decode("utf-8"))


def post_json(url: str, payload: dict[str, Any], retries: int = 3) -> dict[str, Any]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    last_error: Exception | None = None
    for attempt in range(retries):
        request = urllib.request.Request(
            url,
            data=body,
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json; charset=utf-8",
                "User-Agent": "arena-monitor-v1/1.0",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            last_error = exc
            if exc.code != 429 and exc.code < 500:
                raise RuntimeError(f"飞书推送请求失败：HTTP {exc.code}") from exc
            if attempt + 1 < retries:
                time.sleep(2**attempt)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = exc
            if attempt + 1 < retries:
                time.sleep(2**attempt)
    if isinstance(last_error, urllib.error.HTTPError):
        raise RuntimeError(f"飞书推送请求失败：HTTP {last_error.code}") from last_error
    raise RuntimeError(f"飞书推送请求失败：{type(last_error).__name__}") from last_error


def _clean_parquet_value(value: Any) -> Any:
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return None
    return value


def _build_board_payload(
    definition: dict[str, str],
    entries: list[dict[str, Any]],
) -> dict[str, Any]:
    if not entries:
        raise RuntimeError(f"{definition['label']} 没有返回 overall 数据")

    entries.sort(key=lambda item: (int(item["rank"]), str(item["model_name"]).casefold()))
    publish_dates = sorted(
        {str(item["leaderboard_publish_date"]) for item in entries if item.get("leaderboard_publish_date")}
    )
    return {
        "label": definition["label"],
        "subset": definition["subset"],
        "url": definition["url"],
        "category": "overall",
        "publish_date": publish_dates[-1] if publish_dates else None,
        "entries": entries,
    }


def _parquet_shard_urls(subset: str) -> list[str]:
    tree = request_json(f"{DATASET_TREE_API}/{urllib.parse.quote(subset, safe='')}")
    paths = sorted(
        str(item["path"])
        for item in tree
        if isinstance(item, dict)
        and str(item.get("path", "")).startswith(f"{subset}/latest-")
        and str(item.get("path", "")).endswith(".parquet")
    )
    return [f"{DATASET_PARQUET_BASE}/{urllib.parse.quote(path, safe='/')}" for path in paths]


def fetch_board_parquet(
    board_slug: str,
    fetch_bytes: Callable[[str], bytes] = request_bytes,
) -> dict[str, Any]:
    import pyarrow.parquet as pq

    definition = BOARDS[board_slug]
    subset = definition["subset"]
    default_url = f"{DATASET_PARQUET_BASE}/{subset}/latest-00000-of-00001.parquet"
    try:
        blobs = [fetch_bytes(default_url)]
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise RuntimeError(f"拉取 {definition['label']} Parquet 失败：HTTP {exc.code}") from exc
        urls = _parquet_shard_urls(subset)
        if not urls:
            raise RuntimeError(f"未找到 {definition['label']} 的 latest Parquet 文件") from exc
        blobs = [fetch_bytes(url) for url in urls]

    entries: list[dict[str, Any]] = []
    for raw in blobs:
        table = pq.read_table(io.BytesIO(raw), filters=[("category", "=", "overall")])
        for row in table.to_pylist():
            entries.append({key: _clean_parquet_value(val) for key, val in row.items()})
    return _build_board_payload(definition, entries)


def _fetch_board_filter(
    board_slug: str,
    request: Callable[[str], dict[str, Any]],
) -> dict[str, Any]:
    definition = BOARDS[board_slug]
    offset = 0
    page_size = 100
    entries: list[dict[str, Any]] = []

    while True:
        query = urllib.parse.urlencode(
            {
                "dataset": DATASET,
                "config": definition["subset"],
                "split": "latest",
                "where": '"category"=\'overall\'',
                "orderby": '"rank"',
                "offset": offset,
                "length": page_size,
            }
        )
        try:
            payload = request(f"{DATASET_API}?{query}")
        except RuntimeError as exc:
            raise RuntimeError(f"拉取 {definition['label']} 榜单失败：{exc}") from exc
        page = [item["row"] for item in payload.get("rows", [])]
        entries.extend(page)
        total = int(payload.get("num_rows_total", len(entries)))
        offset += len(page)
        if not page or offset >= total:
            break

    return _build_board_payload(definition, entries)


def _has_pyarrow() -> bool:
    try:
        import pyarrow.parquet  # noqa: F401
    except ImportError:
        return False
    return True


def fetch_board(
    board_slug: str,
    request: Callable[[str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if request is not None:
        return _fetch_board_filter(board_slug, request)

    if _has_pyarrow():
        try:
            return fetch_board_parquet(board_slug)
        except Exception as exc:
            print(
                f"警告：{BOARDS[board_slug]['label']} Parquet 读取失败（{exc}），回退到 filter API。",
                file=sys.stderr,
            )

    return _fetch_board_filter(board_slug, request_json)


def fetch_all_boards() -> dict[str, dict[str, Any]]:
    return {slug: fetch_board(slug) for slug in BOARDS}


def content_hash(boards: dict[str, dict[str, Any]]) -> str:
    canonical = json.dumps(boards, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def make_snapshot(boards: dict[str, dict[str, Any]], fetched_at: datetime) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "fetched_at": iso_utc(fetched_at),
        "source": DATASET_PAGE,
        "content_hash": content_hash(boards),
        "boards": boards,
    }


def atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=path.parent,
        delete=False,
    ) as handle:
        handle.write(content)
        temporary = Path(handle.name)
    os.replace(temporary, path)


def write_json(path: Path, payload: dict[str, Any]) -> None:
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def load_json(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def save_snapshot(snapshot: dict[str, Any], data_dir: Path) -> Path:
    timestamp = snapshot["fetched_at"].replace(":", "").replace("-", "")
    short_hash = snapshot["content_hash"][:10]
    snapshot_path = data_dir / "snapshots" / f"{timestamp}-{short_hash}.json"
    write_json(snapshot_path, snapshot)
    write_json(data_dir / "latest.json", snapshot)
    return snapshot_path


def indexed_entries(
    board: dict[str, Any],
    aliases: dict[str, str],
) -> dict[str, dict[str, Any]]:
    indexed: dict[str, dict[str, Any]] = {}
    for entry in board["entries"]:
        key = model_key(str(entry["model_name"]), aliases)
        existing = indexed.get(key)
        if existing is None or int(entry["rank"]) < int(existing["rank"]):
            indexed[key] = entry
    return indexed


def names_at_rank(entries: Iterable[dict[str, Any]], rank: int) -> tuple[str, ...]:
    return tuple(sorted(str(entry["model_name"]) for entry in entries if int(entry["rank"]) == rank))


def detect_board_changes(
    board_slug: str,
    previous: dict[str, Any],
    current: dict[str, Any],
    aliases: dict[str, str] | None = None,
) -> list[ChangeEvent]:
    aliases = aliases or {}
    old_by_key = indexed_entries(previous, aliases)
    new_by_key = indexed_entries(current, aliases)
    old_keys = set(old_by_key)
    new_keys = set(new_by_key)
    events: list[ChangeEvent] = []

    added_entries = sorted(
        (new_by_key[key] for key in new_keys - old_keys),
        key=lambda item: (int(item["rank"]), str(item["model_name"]).casefold()),
    )
    for entry in added_entries:
        events.append(
            ChangeEvent(
                board=board_slug,
                kind="added",
                model=str(entry["model_name"]),
                new_rank=int(entry["rank"]),
            )
        )

    removed_entries = sorted(
        (old_by_key[key] for key in old_keys - new_keys),
        key=lambda item: (int(item["rank"]), str(item["model_name"]).casefold()),
    )
    for entry in removed_entries:
        events.append(
            ChangeEvent(
                board=board_slug,
                kind="removed",
                model=str(entry["model_name"]),
                old_rank=int(entry["rank"]),
            )
        )

    old_leader_keys = tuple(sorted(key for key, entry in old_by_key.items() if int(entry["rank"]) == 1))
    new_leader_keys = tuple(sorted(key for key, entry in new_by_key.items() if int(entry["rank"]) == 1))
    if old_leader_keys != new_leader_keys:
        events.append(
            ChangeEvent(
                board=board_slug,
                kind="leader_changed",
                old_leaders=names_at_rank(old_by_key.values(), 1),
                new_leaders=names_at_rank(new_by_key.values(), 1),
            )
        )

    for boundary in (3, 10):
        for key in sorted(old_keys & new_keys):
            old_entry = old_by_key[key]
            new_entry = new_by_key[key]
            old_rank = int(old_entry["rank"])
            new_rank = int(new_entry["rank"])
            if old_rank > boundary >= new_rank:
                events.append(
                    ChangeEvent(
                        board=board_slug,
                        kind="entered_top",
                        model=str(new_entry["model_name"]),
                        old_rank=old_rank,
                        new_rank=new_rank,
                        boundary=boundary,
                    )
                )
            elif old_rank <= boundary < new_rank:
                events.append(
                    ChangeEvent(
                        board=board_slug,
                        kind="left_top",
                        model=str(new_entry["model_name"]),
                        old_rank=old_rank,
                        new_rank=new_rank,
                        boundary=boundary,
                    )
                )

    return events


def detect_changes(
    previous_snapshot: dict[str, Any],
    current_snapshot: dict[str, Any],
    aliases: dict[str, str] | None = None,
) -> list[ChangeEvent]:
    aliases = aliases or {}
    events: list[ChangeEvent] = []
    for slug in BOARDS:
        old_board = previous_snapshot["boards"].get(slug)
        new_board = current_snapshot["boards"].get(slug)
        if old_board is None or new_board is None:
            continue
        events.extend(detect_board_changes(slug, old_board, new_board, aliases))
    return events


def event_text(event: ChangeEvent) -> str:
    if event.kind == "added":
        return f"新增 **{event.model}**，当前第 {event.new_rank} 名"
    if event.kind == "removed":
        return f"**{event.model}** 从榜单消失，上期第 {event.old_rank} 名"
    if event.kind == "leader_changed":
        old = "、".join(event.old_leaders) or "无"
        new = "、".join(event.new_leaders) or "无"
        return f"榜首由 **{old}** 变为 **{new}**"
    direction = "进入" if event.kind == "entered_top" else "跌出"
    return (
        f"**{event.model}** {direction} Top {event.boundary}"
        f"（{event.old_rank} → {event.new_rank}）"
    )


def report_markdown(
    events: list[ChangeEvent],
    current_snapshot: dict[str, Any],
    previous_snapshot: dict[str, Any],
) -> str:
    changed_boards = {event.board for event in events}
    lines = [
        "# Arena 榜单变动简报",
        "",
        f"- 检查时间：{current_snapshot['fetched_at']}",
        f"- 对比基线：{previous_snapshot['fetched_at']}",
        f"- 监控范围：{len(BOARDS)} 个一级榜单的 Overall",
        f"- 结果：{len(changed_boards)} 个榜单，共 {len(events)} 项重要变化",
        "",
        "只包含：新模型、模型消失、榜首变化、进入/跌出 Top 3 或 Top 10。",
        "",
    ]

    for slug, definition in BOARDS.items():
        board_events = [event for event in events if event.board == slug]
        if not board_events:
            continue
        publish_date = current_snapshot["boards"][slug].get("publish_date") or "未知"
        lines.extend(
            [
                f"## {definition['label']}",
                "",
                f"数据发布日期：{publish_date} · [查看 Arena 原榜单]({definition['url']})",
                "",
            ]
        )
        for event in board_events:
            lines.append(f"- {event_text(event)}")
        lines.append("")

    lines.extend(
        [
            "## 说明",
            "",
            "- “消失”不等同于“弃用”；只有 Arena 官方变更日志明确说明时，才应标记为弃用。",
            f"- 数据源：[Arena 官方 Hugging Face 榜单数据集]({DATASET_PAGE})。",
            "- 普通名次波动、分数变化和票数增长不在 V1 通知范围内。",
            "",
        ]
    )
    return "\n".join(lines)


def baseline_markdown(snapshot: dict[str, Any]) -> str:
    lines = [
        "# Arena 榜单监控 V1：初始基线",
        "",
        f"- 建立时间：{snapshot['fetched_at']}",
        "- 范围：Text、Agent、WebDev、Text-to-Image、Image Edit",
        "- 分类：仅 Overall",
        "- 说明：这是首次快照，不代表发生了榜单变化；下一次运行才开始生成差异简报。",
        "",
    ]
    for slug, definition in BOARDS.items():
        board = snapshot["boards"][slug]
        lines.extend(
            [
                f"## {definition['label']}",
                "",
                f"数据发布日期：{board.get('publish_date') or '未知'} · [查看榜单]({definition['url']})",
                "",
                "| 排名 | 模型 | 机构 |",
                "|---:|---|---|",
            ]
        )
        for entry in board["entries"]:
            if int(entry["rank"]) > 10:
                continue
            model = str(entry["model_name"]).replace("|", "\\|")
            organization = str(entry.get("organization") or "—").replace("|", "\\|")
            lines.append(f"| {entry['rank']} | {model} | {organization} |")
        lines.append("")
    return "\n".join(lines)


def markdown_to_email_html(
    events: list[ChangeEvent],
    current_snapshot: dict[str, Any],
    previous_snapshot: dict[str, Any],
) -> str:
    sections: list[str] = []
    for slug, definition in BOARDS.items():
        board_events = [event for event in events if event.board == slug]
        if not board_events:
            continue
        items = "".join(
            f"<li style='margin:8px 0'>{html.escape(event_text(event)).replace('**', '')}</li>"
            for event in board_events
        )
        publish_date = html.escape(str(current_snapshot["boards"][slug].get("publish_date") or "未知"))
        sections.append(
            "<section style='margin:24px 0'>"
            f"<h2 style='font-size:20px;margin:0 0 8px'>{html.escape(definition['label'])}</h2>"
            f"<p style='color:#667085;margin:0 0 8px'>数据发布日期：{publish_date} · "
            f"<a href='{html.escape(definition['url'])}'>查看原榜单</a></p>"
            f"<ul style='padding-left:22px;margin:0'>{items}</ul>"
            "</section>"
        )
    return (
        "<!doctype html><html><body style='margin:0;background:#f6f7f9'>"
        "<div style='max-width:680px;margin:0 auto;padding:32px 20px;font-family:"
        "-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif;color:#101828'>"
        "<div style='background:white;border:1px solid #eaecf0;border-radius:16px;padding:28px'>"
        "<h1 style='font-size:26px;margin:0 0 10px'>Arena 榜单变动简报</h1>"
        f"<p style='color:#475467;margin:0'>{len(events)} 项重要变化 · "
        f"{html.escape(current_snapshot['fetched_at'])}</p>"
        f"{''.join(sections)}"
        "<hr style='border:0;border-top:1px solid #eaecf0;margin:24px 0'>"
        "<p style='font-size:13px;color:#667085;line-height:1.6;margin:0'>"
        "V1 只通知新模型、模型消失、榜首变化、进入/跌出 Top 3 或 Top 10。"
        "“消失”只有在官方明确说明后才会被认定为“弃用”。</p>"
        "</div></div></body></html>"
    )


def event_priority(event: ChangeEvent) -> tuple[int, int, str]:
    name = (event.model or "").casefold()
    if event.kind == "leader_changed":
        return (0, 0, name)
    if event.kind in ("entered_top", "left_top"):
        tier = 1 if event.boundary == 3 else 2
        rank = event.new_rank if event.kind == "entered_top" else event.old_rank
        return (tier, rank or 0, name)
    if event.kind == "added":
        return (3, event.new_rank or 0, name)
    return (4, event.old_rank or 0, name)


def _feishu_card_bytes(card: dict[str, Any]) -> int:
    # 飞书服务端会对非 ASCII 字符进行转义统计，按 ensure_ascii=True 估算最稳妥。
    return len(json.dumps(card, ensure_ascii=True).encode("utf-8"))


def _render_feishu_card(
    events_by_board: dict[str, list[ChangeEvent]],
    omitted_by_board: dict[str, int],
    total_events: int,
    current_snapshot: dict[str, Any],
) -> dict[str, Any]:
    active_boards = [slug for slug in BOARDS if events_by_board.get(slug) or omitted_by_board.get(slug)]
    elements: list[dict[str, Any]] = [
        {
            "tag": "div",
            "text": {
                "tag": "lark_md",
                "content": (
                    f"**{len(active_boards)} 类榜单 · {total_events} 项重要变化**\n"
                    f"检查时间：{current_snapshot['fetched_at']}"
                ),
            },
        }
    ]

    for slug in active_boards:
        definition = BOARDS[slug]
        board_events = events_by_board.get(slug, [])
        omitted = omitted_by_board.get(slug, 0)
        publish_date = current_snapshot["boards"][slug].get("publish_date") or "未知"
        lines = [f"- {event_text(event)}" for event in board_events]
        if omitted:
            lines.append(f"- ……其余 {omitted} 项变化请查看仓库 reports/ 完整简报")
        details = "\n".join(lines)
        elements.extend(
            [
                {"tag": "hr"},
                {
                    "tag": "div",
                    "text": {
                        "tag": "lark_md",
                        "content": (
                            f"**{definition['label']}** · 数据发布日期 {publish_date}\n"
                            f"{details}\n"
                            f"[查看 Arena 原榜单]({definition['url']})"
                        ),
                    },
                },
            ]
        )

    elements.extend(
        [
            {"tag": "hr"},
            {
                "tag": "note",
                "elements": [
                    {
                        "tag": "plain_text",
                        "content": (
                            "V1 只通知新模型、模型消失、榜首变化、"
                            "进入/跌出 Top 3 或 Top 10。"
                        ),
                    }
                ],
            },
        ]
    )
    report_date = str(current_snapshot["fetched_at"])[:10]
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": "blue",
            "title": {
                "tag": "plain_text",
                "content": f"Arena 榜单变动简报 · {report_date}",
            },
        },
        "elements": elements,
    }


def build_feishu_card(
    events: list[ChangeEvent],
    current_snapshot: dict[str, Any],
    max_card_bytes: int = FEISHU_MAX_CARD_BYTES,
) -> dict[str, Any]:
    sorted_by_board: dict[str, list[ChangeEvent]] = {}
    for slug in BOARDS:
        board_events = [event for event in events if event.board == slug]
        if board_events:
            sorted_by_board[slug] = sorted(board_events, key=event_priority)

    full_card = _render_feishu_card(sorted_by_board, {}, len(events), current_snapshot)
    if _feishu_card_bytes(full_card) <= max_card_bytes:
        return full_card

    # 体积超限时按榜单轮询装入最高优先级事件，确保每个变动榜单都能展示核心变化且不超限。
    selected: dict[str, list[ChangeEvent]] = {slug: [] for slug in sorted_by_board}
    omitted: dict[str, int] = {slug: len(board_events) for slug, board_events in sorted_by_board.items()}
    best_card = _render_feishu_card(selected, omitted, len(events), current_snapshot)
    exhausted: set[str] = set()

    index = 0
    while len(exhausted) < len(sorted_by_board):
        added_any = False
        for slug, board_events in sorted_by_board.items():
            if slug in exhausted:
                continue
            if index >= len(board_events):
                exhausted.add(slug)
                continue
            selected[slug].append(board_events[index])
            omitted[slug] -= 1
            candidate = _render_feishu_card(selected, omitted, len(events), current_snapshot)
            if _feishu_card_bytes(candidate) <= max_card_bytes:
                best_card = candidate
                added_any = True
            else:
                selected[slug].pop()
                omitted[slug] += 1
                exhausted.add(slug)
        if not added_any:
            break
        index += 1

    return best_card


def build_feishu_test_card(now: datetime) -> dict[str, Any]:
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": "green",
            "title": {
                "tag": "plain_text",
                "content": "Arena 榜单监控已接入",
            },
        },
        "elements": [
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": (
                        "**飞书通知测试成功。**\n"
                        "以后只有新模型、模型消失、榜首变化、"
                        "进入/跌出 Top 3 或 Top 10 时才会推送。"
                    ),
                },
            },
            {
                "tag": "note",
                "elements": [
                    {
                        "tag": "plain_text",
                        "content": f"测试时间：{iso_utc(now)}",
                    }
                ],
            },
        ],
    }


def require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"缺少环境变量：{name}")
    return value


def send_feishu_card(
    webhook_url: str,
    card: dict[str, Any],
    post: Callable[[str, dict[str, Any]], dict[str, Any]] = post_json,
) -> None:
    response = post(webhook_url, {"msg_type": "interactive", "card": card})
    code = response.get("code", response.get("StatusCode"))
    if code != 0:
        message = response.get("msg", response.get("StatusMessage", "未知错误"))
        raise RuntimeError(f"飞书机器人返回错误 {code}：{message}")


def send_feishu(
    events: list[ChangeEvent],
    current_snapshot: dict[str, Any],
) -> None:
    webhook_url = require_env("ARENA_FEISHU_WEBHOOK_URL")
    send_feishu_card(webhook_url, build_feishu_card(events, current_snapshot))


def send_email(subject: str, markdown_body: str, html_body: str) -> None:
    host = require_env("ARENA_SMTP_HOST")
    port = int(os.environ.get("ARENA_SMTP_PORT", "587"))
    username = require_env("ARENA_SMTP_USERNAME")
    password = require_env("ARENA_SMTP_PASSWORD")
    sender = require_env("ARENA_MAIL_FROM")
    recipient = require_env("ARENA_MAIL_TO")
    security = os.environ.get("ARENA_SMTP_SECURITY", "starttls").strip().casefold()

    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = sender
    message["To"] = recipient
    message.set_content(markdown_body)
    message.add_alternative(html_body, subtype="html")

    context = ssl.create_default_context()
    if security == "ssl":
        with smtplib.SMTP_SSL(host, port, context=context, timeout=60) as server:
            server.login(username, password)
            server.send_message(message)
    else:
        with smtplib.SMTP(host, port, timeout=60) as server:
            server.ehlo()
            if security == "starttls":
                server.starttls(context=context)
                server.ehlo()
            server.login(username, password)
            server.send_message(message)


def run_check(args: argparse.Namespace) -> int:
    now = utc_now()
    data_dir = Path(args.data_dir)
    report_dir = Path(args.report_dir)
    aliases = load_aliases(Path(args.aliases) if args.aliases else None)
    previous = None if args.reset_baseline else load_json(data_dir / "latest.json")
    current = make_snapshot(fetch_all_boards(), now)

    if previous and previous.get("content_hash") == current["content_hash"]:
        print("Arena 5 类榜单没有发布新数据；未生成简报。")
        return 0

    if previous is None:
        snapshot_path = save_snapshot(current, data_dir)
        baseline = baseline_markdown(current)
        report_path = report_dir / f"baseline-{now.date().isoformat()}.md"
        atomic_write_text(report_path, baseline)
        print(f"已建立首次基线：{snapshot_path}")
        print(f"已生成基线概览：{report_path}")
        return 0

    events = detect_changes(previous, current, aliases)
    if not events:
        snapshot_path = save_snapshot(current, data_dir)
        print(f"榜单数据已更新并保存：{snapshot_path}")
        print("没有命中 V1 的 4 类重要变化；未生成简报。")
        return 0

    markdown = report_markdown(events, current, previous)
    html_body = markdown_to_email_html(events, current, previous)
    report_stem = f"arena-digest-{now.date().isoformat()}-{current['content_hash'][:8]}"
    markdown_path = report_dir / f"{report_stem}.md"
    html_path = report_dir / f"{report_stem}.html"
    atomic_write_text(markdown_path, markdown)
    atomic_write_text(html_path, html_body)

    sent_channels: list[str] = []
    if args.send_email:
        changed_board_count = len({event.board for event in events})
        subject = f"[Arena 榜单] {now.date().isoformat()}：{changed_board_count} 类榜单有重要变化"
        send_email(subject, markdown, html_body)
        sent_channels.append("邮件")
    if args.send_feishu:
        send_feishu(events, current)
        sent_channels.append("飞书")

    snapshot_path = save_snapshot(current, data_dir)
    if sent_channels:
        print(f"{'、'.join(sent_channels)}已发送，共 {len(events)} 项重要变化。")
    else:
        print("检测到重要变化；已生成简报，但未启用外部通知。")
    print(f"榜单快照：{snapshot_path}")
    print(f"Markdown 简报：{markdown_path}")
    print(f"HTML 简报：{html_path}")
    return 0


def run_feishu_test() -> int:
    webhook_url = require_env("ARENA_FEISHU_WEBHOOK_URL")
    send_feishu_card(webhook_url, build_feishu_test_card(utc_now()))
    print("飞书测试消息已发送。")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Arena 五类榜单监控 V1")
    parser.add_argument(
        "command",
        nargs="?",
        choices=("check", "test-feishu"),
        default="check",
        help="检查榜单，或发送飞书测试消息",
    )
    parser.add_argument("--data-dir", default="data", help="快照目录")
    parser.add_argument("--report-dir", default="reports", help="简报目录")
    parser.add_argument("--aliases", default="config/model_aliases.json", help="模型别名 JSON")
    parser.add_argument("--send-email", action="store_true", help="检测到变化时通过 SMTP 发信")
    parser.add_argument("--send-feishu", action="store_true", help="检测到变化时推送飞书卡片")
    parser.add_argument("--reset-baseline", action="store_true", help="以当前官方数据重建基线，不触发差异通知")
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        if args.command == "test-feishu":
            return run_feishu_test()
        return run_check(args)
    except (RuntimeError, ValueError, json.JSONDecodeError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
