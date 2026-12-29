"""MCP contracts for structured recognition results, pickups and medicine packages."""
from __future__ import annotations

from .household_intake import MAX_ENTRIES, HouseholdIntake

_NUMBERS = {"type": "array", "maxItems": MAX_ENTRIES, "uniqueItems": True,
            "items": {"type": "integer", "minimum": 1}}
_ENTRY = {
    "type": "object", "additionalProperties": False, "required": ["kind"],
    "properties": {
        "kind": {"type": "string", "enum": ["item", "medicine", "pickup"]},
        "item_name": {"type": "string", "maxLength": 60, "description": "物品或药盒品名，避免把背景物品当成目标。"},
        "aliases": {"type": "array", "items": {"type": "string", "maxLength": 40}, "maxItems": 10},
        "location": {"type": "string", "maxLength": 100, "description": "物品或药盒的位置，覆盖外层统一位置。"},
        "previous_location": {"type": "string", "maxLength": 100, "description": "确认要改位置时原样传回预览中的原位置。"},
        "specification": {"type": "string", "maxLength": 60, "description": "仅药盒，包装规格，不填病情、处方或服用方法。"},
        "expires_on": {"type": "string", "description": "仅药盒，包装有效期 YYYY-MM 或 YYYY-MM-DD，看不清就询问。"},
        "station": {"type": "string", "maxLength": 64, "description": "仅快递，取件点简称，区分不同门店，不填地址或姓名。"},
        "code": {"type": "string", "maxLength": 36, "description": "仅快递，保留前导零、字母和短横线。绝不可传登录、支付等验证码。"},
        "deadline": {"type": "string", "description": "仅快递，明确的取件截止日期 YYYY-MM-DD 或当地时间 YYYY-MM-DDTHH:MM。"},
        "new_delivery": {"type": "boolean", "description": "同站同码近期已取，只有本人确认是另一件新快递才传 true。"},
    },
}

INTAKE_TOOLS = [
    {
        "name": "record_household_batch",
        "description": (
            "将本人允许全家使用的照片、截图或文字整理成按原顺序编号的物品、家庭药盒或快递清单。"
            "preview 仅核对，不保存。按编号订正原 entries、omit 跳过不需要的项，再用 save 和 confirmed=true 一次保存。"
            "明确要求直接记录且各字段清楚时可直接保存。不要传照片、私聊原文、附件路径或用途不明的码。学校通知用 save_family_notes。"
        ),
        "inputSchema": {
            "type": "object", "additionalProperties": False, "required": ["action", "entries"],
            "properties": {
                "action": {"type": "string", "enum": ["preview", "save"]},
                "entries": {"type": "array", "minItems": 1, "maxItems": MAX_ENTRIES, "items": _ENTRY},
                "location": {"type": "string", "maxLength": 100, "description": "同一抽屉等共用位置。"},
                "omit": {**_NUMBERS, "description": "本次原清单不写入的序号，从 1 开始。"},
                "confirmed": {"type": "boolean", "description": "本人已确认或明确授权直接登记，识别结果可靠且适合全家使用时传 true。"},
            },
        },
    },
    {
        "name": "manage_pickups",
        "description": (
            "查询家庭待取包裹、按取件点分组，或核销已取包裹。先 list，再用刚查到的目标 pickup_ids 执行 collect。"
            "某站取完仅勾该站，明确全部取完才勾全部；纠正误录用 delete。新增用 record_household_batch。"
        ),
        "inputSchema": {
            "type": "object", "additionalProperties": False, "required": ["action"],
            "properties": {
                "action": {"type": "string", "enum": ["list", "collect", "delete"]},
                "station": {"type": "string", "maxLength": 64, "description": "仅 list，精确取件点。不确定先查全部。"},
                "scope": {"type": "string", "enum": ["pending", "due_today", "arrived_today"],
                          "description": "默认 pending 包含昨天尚未取的包裹。另可查今天截止、今天登记。"},
                "include_codes": {"type": "boolean", "description": "仅 list，家人明确询问取件码才传 true。默认不返回码。"},
                "pickup_ids": {**_NUMBERS, "minItems": 1, "description": "仅 collect 或 delete，取自上次 list 中的 pickups[].id。"},
            },
        },
    },
    {
        "name": "manage_medicine_batches",
        "description": (
            "查询家庭药盒的包装规格、标注有效期、存放位置，或按 batch_id 删除指定批次。"
            "只读包装信息，不作服药建议。拍照登记用 record_household_batch。"
        ),
        "inputSchema": {
            "type": "object", "additionalProperties": False, "required": ["action"],
            "properties": {
                "action": {"type": "string", "enum": ["list", "delete"]},
                "query": {"type": "string", "maxLength": 60, "description": "按品名、别名、规格或位置检索。"},
                "batch_id": {"type": "integer", "minimum": 1, "description": "删除时指定刚刚查询到的批次。"},
            },
        },
    },
]
INTAKE_NAMES = frozenset(tool["name"] for tool in INTAKE_TOOLS)


def call_intake(intake: HouseholdIntake, name: str, args: dict) -> tuple[str, dict]:
    if name == "record_household_batch":
        data = intake.intake(args)
        labels = {"new": "新增", "updated": "更新", "unchanged": "未变", "collected": "已取，未重复登记",
                  "omitted": "跳过", "review": "待核对"}
        lines = ["已核对并提交，按下列结果说明。" if data["saved"] else "仅预览，尚未保存。请按原编号核对。"]
        for row in data["entries"]:
            if row.get("issue"):
                detail = row["issue"]
            elif row.get("kind") == "pickup":
                detail = row["station"]
                if row.get("code"):
                    detail += " 取件码 " + row["code"]
                if row.get("deadline"):
                    detail += " 截止 " + row["deadline"].replace("T", " ")
            elif row.get("item_name"):
                detail = row["item_name"] + " → " + row["location"]
                if row.get("previous_location"):
                    detail += "，原位置 " + row["previous_location"]
                if row["kind"] == "medicine":
                    detail += "，规格 " + (row["specification"] or "未标明") + "，有效期 " + (row["expires_on"] or "未核实")
            else:
                detail = ""
            lines.append(f"{row['number']}. {detail}（{labels[row['status']]}）")
        return "\n".join(lines), data
    if name == "manage_pickups":
        data = intake.pickups(args)
        if "remaining" in data:
            verb = "已取" if data["action"] == "collect" else "已删除"
            return f"{verb} {data['count']} 件，还有 {data['remaining']} 件待取。", data
        lines = [f"共 {data['count']} 件待取。"]
        for group in data["groups"]:
            items = group["pickups"]
            lines.append(f"{group['station']} {len(items)} 件。")
            for item in items:
                parts = []
                if "code" in item:
                    parts.append("取件码 " + item["code"])
                if item["deadline"]:
                    parts.append(("已过截止时间 " if item["overdue"] else "截止 ") + item["deadline"].replace("T", " "))
                if parts:
                    lines.append("，".join(parts) + "。")
        return "\n".join(lines), data
    if name == "manage_medicine_batches":
        data = intake.medicines(args)
        if data.get("deleted"):
            return "已删除指定药盒批次。", data
        return f"找到 {len(data['batches'])} 批药盒。只按实际标签回答。", data
    raise ValueError("不支持该家庭操作。")
