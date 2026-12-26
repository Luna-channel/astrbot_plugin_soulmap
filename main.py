import json
import re
from pathlib import Path
from typing import Dict, Any, List, Optional
from datetime import datetime

from astrbot.api.event import filter, AstrMessageEvent
from astrbot.api.star import Context, Star, register, StarTools
from astrbot.api.provider import LLMResponse, ProviderRequest
from astrbot.api import AstrBotConfig, logger
from astrbot.core.message.components import Plain


class SoulMapManager:
    """
    用户画像管理系统 (SoulMap)
    - 普通字段：字符串整段覆写模式，由用户自由增删字段
    - 备注字段：内置独立字段（不可删除，可开关），时间线追加模式，自动打时间戳并保留最近 N 条
    """

    NOTES_FIELD = "备注"
    MAX_NOTE_LENGTH = 100

    def __init__(
        self,
        data_path: Path,
        allowed_fields: list,
        enable_notes: bool = True,
        max_notes_count: int = 5,
    ):
        self.data_path = data_path
        # 兼容旧配置：将「备注」从普通字段列表中剔除，由内置开关独立管理
        self.allowed_fields = [f for f in allowed_fields if f != self.NOTES_FIELD]
        self.enable_notes = enable_notes
        self.max_notes_count = max_notes_count
        self._init_path()
        self.user_data = self._load_data("user_profiles.json")

    def _init_path(self):
        self.data_path.mkdir(parents=True, exist_ok=True)

    def _load_data(self, filename: str) -> Dict[str, Any]:
        path = self.data_path / filename
        if not path.exists():
            return {}
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, TypeError) as e:
            logger.error(f"[SoulMap] 加载数据失败: {e}")
            return {}
        except (IOError, OSError) as e:
            logger.error(f"[SoulMap] 读取文件失败: {e}")
            return {}

    def _save_data(self):
        path = self.data_path / "user_profiles.json"
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(self.user_data, f, ensure_ascii=False, indent=2)
        except (IOError, OSError) as e:
            logger.error(f"[SoulMap] 写入文件失败: {e}")
        except (TypeError, ValueError) as e:
            logger.error(f"[SoulMap] 序列化数据失败: {e}")

    def _get_user_key(self, user_id: str, session_id: Optional[str] = None) -> str:
        return f"{session_id}_{user_id}" if session_id else user_id

    @classmethod
    def _normalize_notes(cls, raw_notes: Any) -> List[Dict[str, str]]:
        """将旧版分号字符串或新版对象列表统一归一化为 [{"time": ..., "content": ...}]"""
        if not raw_notes:
            return []

        result: List[Dict[str, str]] = []
        if isinstance(raw_notes, str):
            for item in re.split(r"[；;]", raw_notes):
                content = item.strip()
                if content:
                    result.append({"time": "", "content": content})
        elif isinstance(raw_notes, list):
            for item in raw_notes:
                if isinstance(item, dict):
                    content = str(item.get("content", "")).strip()
                    time_str = str(item.get("time", "")).strip()
                    if content:
                        result.append({"time": time_str, "content": content})
                elif isinstance(item, str):
                    content = item.strip()
                    if content:
                        result.append({"time": "", "content": content})
        return result

    @staticmethod
    def _format_note_time(time_str: str) -> str:
        """格式化备注时间显示：无时间显示「早期记录」，有时间显示 MM-DD HH:MM（不带年、不带秒）"""
        if not time_str:
            return "早期记录"
        # 标准存储格式 "YYYY-MM-DD HH:MM" 或 "YYYY-MM-DD HH:MM:SS" -> "MM-DD HH:MM"
        if re.match(r"^\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}", time_str):
            return time_str[5:16]
        return time_str

    def get_user_profile(self, user_id: str, session_id: Optional[str] = None) -> Dict[str, Any]:
        key = self._get_user_key(user_id, session_id)
        return self.user_data.get(key, {}).copy()

    def update_field(
        self,
        user_id: str,
        field: str,
        value: str,
        session_id: Optional[str] = None,
        save: bool = True,
    ) -> tuple:
        """更新字段值：普通字段整段覆写，备注字段自动打时间戳追加。save=False 时跳过写盘"""
        value = value.strip()
        if not value:
            return False, f"字段 '{field}' 的内容为空"

        key = self._get_user_key(user_id, session_id)
        if key not in self.user_data:
            self.user_data[key] = {}

        # 内置备注字段：时间线追加模式
        if field == self.NOTES_FIELD:
            if not self.enable_notes:
                return False, "备注功能已关闭"

            notes = self._normalize_notes(self.user_data[key].get(self.NOTES_FIELD))
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M")

            # 支持 AI 单次用分号传入多条，每条内部限长 100 字防失控
            new_contents = [
                n.strip()[: self.MAX_NOTE_LENGTH]
                for n in re.split(r"[；;]", value)
                if n.strip()
            ]
            if not new_contents:
                return False, "备注内容为空"

            for content in new_contents:
                # 若存在完全相同内容，移除旧记录并刷新时间置为最新
                notes = [item for item in notes if item["content"] != content]
                notes.append({"time": now_str, "content": content})

            # max_notes_count > 0 时保留最近 N 条；<= 0 表示不限制
            if self.max_notes_count > 0:
                notes = notes[-self.max_notes_count :]

            self.user_data[key][self.NOTES_FIELD] = notes
            self.user_data[key]["_last_updated"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            if save:
                self._save_data()
            return True, f"已更新 {self.NOTES_FIELD}"

        # 普通字段：整段覆写模式
        if field not in self.allowed_fields:
            return False, f"字段 '{field}' 不在允许列表中"

        self.user_data[key][field] = value
        self.user_data[key]["_last_updated"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        if save:
            self._save_data()
        return True, f"已更新 {field}"

    def delete_field(
        self,
        user_id: str,
        field: str,
        session_id: Optional[str] = None,
        save: bool = True,
    ) -> tuple:
        """删除普通字段或备注条目（支持数字索引与关键词匹配）。save=False 时跳过写盘"""
        key = self._get_user_key(user_id, session_id)
        if key not in self.user_data:
            return False, "没有找到你的画像数据"

        # 1. 精确匹配普通字段名
        if field != self.NOTES_FIELD and field in self.user_data[key]:
            del self.user_data[key][field]
            self.user_data[key]["_last_updated"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            if save:
                self._save_data()
            return True, f"已删除字段 {field}"

        # 2. 清空全部备注内容（备注本身为内置字段，此处仅清空该用户的备注记录）
        if field == self.NOTES_FIELD:
            if not self.enable_notes:
                return False, "备注功能已关闭"
            if self.NOTES_FIELD in self.user_data[key]:
                del self.user_data[key][self.NOTES_FIELD]
                self.user_data[key]["_last_updated"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                if save:
                    self._save_data()
                return True, f"已清空 {self.NOTES_FIELD}"
            return False, "当前没有可清空的备注"

        # 以下仅在备注功能开启且存在备注记录时生效
        if self.enable_notes and self.NOTES_FIELD in self.user_data[key]:
            notes = self._normalize_notes(self.user_data[key].get(self.NOTES_FIELD))

            # 3. 数字索引：删除备注中的第 N 条
            if field.isdigit():
                idx = int(field) - 1  # 转为 0 索引
                if 0 <= idx < len(notes):
                    deleted_note = notes.pop(idx)
                    if notes:
                        self.user_data[key][self.NOTES_FIELD] = notes
                    else:
                        del self.user_data[key][self.NOTES_FIELD]
                    self.user_data[key]["_last_updated"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    if save:
                        self._save_data()
                    return True, f"已删除备注第{field}条：{deleted_note['content']}"
                return False, f"备注第{field}条不存在"

            # 4. 模糊匹配：仅在备注正文 content 中搜索，避免误伤时间戳
            new_notes = [item for item in notes if field not in item["content"]]
            if len(new_notes) < len(notes):
                if new_notes:
                    self.user_data[key][self.NOTES_FIELD] = new_notes
                else:
                    del self.user_data[key][self.NOTES_FIELD]
                self.user_data[key]["_last_updated"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                if save:
                    self._save_data()
                return True, f"已从备注中删除包含 '{field}' 的条目"

        return False, f"未找到字段或备注条目 '{field}'"

    def clear_profile(self, user_id: str, session_id: Optional[str] = None) -> bool:
        key = self._get_user_key(user_id, session_id)
        if key in self.user_data:
            del self.user_data[key]
            self._save_data()
            return True
        return False

    def format_profile_summary(self, user_id: str, session_id: Optional[str] = None) -> str:
        """格式化用户画像摘要"""
        profile = self.get_user_profile(user_id, session_id)
        if not profile:
            return "暂无记录"

        lines = []
        # 普通字段
        for field in self.allowed_fields:
            if field in profile and profile[field]:
                lines.append(f"- {field}：{profile[field]}")

        # 内置备注字段（开启时才展示）
        if self.enable_notes and self.NOTES_FIELD in profile:
            notes = self._normalize_notes(profile.get(self.NOTES_FIELD))
            if notes:
                lines.append(f"- {self.NOTES_FIELD}：")
                for i, note in enumerate(notes, 1):
                    time_label = self._format_note_time(note.get("time", ""))
                    lines.append(f"  {i}. [{time_label}] {note['content']}")

        return "\n".join(lines) if lines else "暂无记录"

    def export_all_profiles(self) -> Dict[str, Any]:
        return self.user_data.copy()


@register("SoulMap", "柯尔", "AI驱动的用户画像收集系统，简洁设计，AI负责数据管理", "1.2.0")
class SoulMapPlugin(Star):
    DEFAULT_ALLOWED_FIELDS = [
        "对用户的称呼", "性别", "年龄", "所在地", "生日", "爱吃", "忌口",
        "爱好", "职业", "重要节日", "恐惧/弱点", "作息规律", "技能水平",
        "健康状况", "宠物",
    ]

    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config

        data_dir = StarTools.get_data_dir()

        allowed_fields = self._get_cfg(
            "profile_fields_settings", "allowed_fields", self.DEFAULT_ALLOWED_FIELDS
        )
        enable_notes = bool(self._get_cfg("notes_settings", "enable_notes", True))
        max_notes_count = int(self._get_cfg("notes_settings", "max_notes_count", 5))

        self.manager = SoulMapManager(
            data_dir,
            allowed_fields,
            enable_notes=enable_notes,
            max_notes_count=max_notes_count,
        )

        # 正则模式（支持中文字段名）
        self.profile_pattern = re.compile(r"\[Profile:\s*([^\]]+)\]", re.IGNORECASE)
        # 支持多字段删除: [ProfileDelete: 字段1, 字段2] 或 [ProfileDelete: 字段]
        self.delete_pattern = re.compile(r"\[ProfileDelete:\s*([^\]]+)\]", re.IGNORECASE)
        self.block_pattern = re.compile(r"\s*\[(?:Profile|ProfileDelete):[^\]]*\]\s*", re.IGNORECASE)

    def _get_cfg(self, group: str, key: str, default: Any) -> Any:
        """优先读取分组配置，兼容旧版扁平配置结构"""
        group_cfg = self.config.get(group)
        if isinstance(group_cfg, dict) and key in group_cfg:
            return group_cfg[key]
        if key in self.config:
            return self.config[key]
        return default

    @property
    def session_based(self) -> bool:
        return bool(self._get_cfg("general_settings", "session_based", False))

    def _get_session_id(self, event: AstrMessageEvent) -> Optional[str]:
        return event.unified_msg_origin if self.session_based else None

    def _get_allowed_fields_display(self) -> str:
        """生成可用普通字段的显示字符串"""
        return "/".join(self.manager.allowed_fields)

    @filter.on_llm_request()
    async def add_profile_context(self, event: AstrMessageEvent, req: ProviderRequest):
        """注入画像信息（普通字段提示词与备注字段提示词分离）"""
        user_id = event.get_sender_id()
        session_id = self._get_session_id(event)

        profile_summary = self.manager.format_profile_summary(user_id, session_id)
        allowed_fields_display = self._get_allowed_fields_display()
        max_notes_display = (
            "不限" if self.manager.max_notes_count <= 0 else str(self.manager.max_notes_count)
        )

        prompt_parts = []

        # 1. 普通字段提示词
        profile_prompt = self._get_cfg("profile_fields_settings", "profile_prompt", "")
        if profile_prompt:
            try:
                formatted_profile = profile_prompt.format(
                    profile_summary=profile_summary,
                    allowed_fields_display=allowed_fields_display,
                    max_notes_count=max_notes_display,
                )
            except KeyError:
                formatted_profile = profile_prompt.replace("{profile_summary}", profile_summary)
                formatted_profile = formatted_profile.replace("{allowed_fields_display}", allowed_fields_display)
                formatted_profile = formatted_profile.replace("{max_notes_count}", max_notes_display)
            prompt_parts.append(formatted_profile)

        # 2. 备注字段提示词（仅开启备注功能时拼接）
        if self.manager.enable_notes:
            notes_prompt = self._get_cfg("notes_settings", "notes_prompt", "")
            if notes_prompt:
                try:
                    formatted_notes = notes_prompt.format(max_notes_count=max_notes_display)
                except KeyError:
                    formatted_notes = notes_prompt.replace("{max_notes_count}", max_notes_display)
                prompt_parts.append(formatted_notes)

        if prompt_parts:
            req.system_prompt += "\n" + "\n".join(prompt_parts)

    @filter.on_llm_response()
    async def on_llm_resp(self, event: AstrMessageEvent, resp: LLMResponse):
        """解析并更新画像（合并同一回复中的重复操作，统一写盘一次）"""
        user_id = event.get_sender_id()
        session_id = self._get_session_id(event)
        original_text = resp.completion_text or ""

        logger.debug(
            f"[SoulMap] on_llm_resp 被调用 - 用户: {user_id}, session_id: {session_id}, session_based: {self.session_based}"
        )
        logger.debug(f"[SoulMap] 原始文本长度: {len(original_text)}")

        if not original_text:
            logger.debug("[SoulMap] 原始文本为空，直接返回")
            return

        # ---- 第一步：收集所有操作，按出现顺序记录 ----
        ops = []  # [(pos, 'update'|'delete', field, value|None), ...]

        for m in self.profile_pattern.finditer(original_text):
            match_text = m.group(1)
            pos = m.start()
            pairs = re.findall(
                r'([\w\u4e00-\u9fff/]+)\s*=\s*([^,，]*(?:[,，](?!\s*[\w\u4e00-\u9fff/]+=)[^,，]*)*)',
                match_text,
            )
            for field, value in pairs:
                ops.append((pos, "update", field.strip(), value.strip()))

        for m in self.delete_pattern.finditer(original_text):
            match_text = m.group(1)
            pos = m.start()
            fields = [f.strip() for f in re.split(r"[,，;；、]", match_text) if f.strip()]
            for field in fields:
                ops.append((pos, "delete", field, None))

        # 按出现位置排序
        ops.sort(key=lambda x: x[0])

        # ---- 第二步：去重整理 ----
        # 普通字段同一回复只保留最后一次操作；备注字段的多次追加全部保留，不互相覆盖
        final_ops: Dict[str, tuple] = {}
        note_updates: List[str] = []
        delete_notes_all = False

        for _, op_type, field, value in ops:
            if field == SoulMapManager.NOTES_FIELD:
                if op_type == "delete":
                    delete_notes_all = True
                    note_updates.clear()
                elif op_type == "update" and value:
                    note_updates.append(value)
            else:
                final_ops[field] = (op_type, value)

        if not final_ops and not note_updates and not delete_notes_all:
            # 没有任何画像操作，只清理标签就返回
            resp.completion_text = self.block_pattern.sub("", original_text).strip()
            if resp.result_chain and resp.result_chain.chain:
                for comp in resp.result_chain.chain:
                    if isinstance(comp, Plain) and comp.text:
                        comp.text = self.block_pattern.sub("", comp.text).strip()
            return

        logger.debug(
            f"[SoulMap] 原始操作数: {len(ops)}, 普通去重后: {len(final_ops)}, 备注追加: {len(note_updates)}"
        )

        # ---- 第三步：按正确顺序执行（先删后写），不逐次写盘 ----
        has_changes = False

        # 先执行所有删除
        delete_fields = [(f, v) for f, (op, v) in final_ops.items() if op == "delete"]
        # 数字索引从大到小，避免删除后索引错位
        digit_deletes = sorted([f for f, _ in delete_fields if f.isdigit()], key=int, reverse=True)
        other_deletes = [f for f, _ in delete_fields if not f.isdigit()]
        if delete_notes_all:
            other_deletes.append(SoulMapManager.NOTES_FIELD)

        for field in other_deletes + digit_deletes:
            success, msg = self.manager.delete_field(user_id, field, session_id, save=False)
            if success:
                has_changes = True
                logger.info(f"[SoulMap] {user_id} 删除成功: {field}")
            else:
                logger.warning(f"[SoulMap] {user_id} 删除失败: {field}, 原因: {msg}")

        # 再执行所有普通字段更新
        for field, (op_type, value) in final_ops.items():
            if op_type != "update":
                continue
            success, msg = self.manager.update_field(user_id, field, value, session_id, save=False)
            if success:
                has_changes = True
                logger.info(f"[SoulMap] {user_id} 更新成功: {field}={value}")
            else:
                logger.warning(f"[SoulMap] {user_id} 更新失败: {field}={value}, 原因: {msg}")

        # 执行所有备注追加
        for note_value in note_updates:
            success, msg = self.manager.update_field(
                user_id, SoulMapManager.NOTES_FIELD, note_value, session_id, save=False
            )
            if success:
                has_changes = True
                logger.info(f"[SoulMap] {user_id} 追加备注成功: {note_value}")
            else:
                logger.warning(f"[SoulMap] {user_id} 追加备注失败: {note_value}, 原因: {msg}")

        # ---- 第四步：统一写盘一次 ----
        if has_changes:
            self.manager._save_data()
            logger.debug(f"[SoulMap] {user_id} 批量操作完成，统一写盘")

        # 清理标签
        resp.completion_text = self.block_pattern.sub("", original_text).strip()
        if resp.result_chain and resp.result_chain.chain:
            for comp in resp.result_chain.chain:
                if isinstance(comp, Plain) and comp.text:
                    comp.text = self.block_pattern.sub("", comp.text).strip()

    @filter.on_decorating_result()
    async def on_decorating_result(self, event: AstrMessageEvent):
        """最后清理"""
        result = event.get_result()
        if result is None or not result.chain:
            return

        for comp in result.chain:
            if isinstance(comp, Plain) and comp.text:
                cleaned = self.block_pattern.sub("", comp.text).strip()
                if cleaned != comp.text:
                    comp.text = cleaned

    # ------------------- 用户命令 -------------------

    def _is_group_chat(self, event: AstrMessageEvent) -> bool:
        """判断是否为群聊消息"""
        origin = event.unified_msg_origin or ""
        return "group" in origin.lower()

    @filter.command("我的画像")
    async def show_my_profile(self, event: AstrMessageEvent):
        if self._is_group_chat(event):
            allow_in_group = self._get_cfg("general_settings", "allow_profile_in_group", False)
            if not allow_in_group:
                denied_msg = self._get_cfg(
                    "general_settings",
                    "group_profile_denied_msg",
                    "为保护隐私，请私聊我查看你的画像哦~",
                )
                yield event.plain_result(denied_msg)
                return

        user_id = event.get_sender_id()
        session_id = self._get_session_id(event)

        profile = self.manager.get_user_profile(user_id, session_id)
        if not profile:
            yield event.plain_result("暂时还没有记录内容，多和我聊聊吧")
            return

        summary = self.manager.format_profile_summary(user_id, session_id)
        if summary == "暂无记录":
            yield event.plain_result("暂时还没有记录内容，多和我聊聊吧")
            return

        last_updated = profile.get("_last_updated", "未知")
        yield event.plain_result(f"📋 你的画像：\n{summary}\n\n最后更新：{last_updated}")

    @filter.command("删除画像")
    async def delete_my_field(self, event: AstrMessageEvent, field: str):
        user_id = event.get_sender_id()
        session_id = self._get_session_id(event)

        field = field.strip()

        success, msg = self.manager.delete_field(user_id, field, session_id)
        if success:
            yield event.plain_result(f"✅ {msg}")
        else:
            yield event.plain_result(f"❌ {msg}")

    @filter.command("清空画像")
    async def clear_my_profile(self, event: AstrMessageEvent):
        user_id = event.get_sender_id()
        session_id = self._get_session_id(event)

        success = self.manager.clear_profile(user_id, session_id)
        if success:
            yield event.plain_result("✅ 已清空你的所有画像数据")
        else:
            yield event.plain_result("你还没有任何画像数据")

    # ------------------- 管理员命令 -------------------

    def _is_admin(self, event: AstrMessageEvent) -> bool:
        return event.role == "admin"

    @filter.command("查询画像")
    async def admin_query_profile(self, event: AstrMessageEvent, user_id: str):
        if not self._is_admin(event):
            yield event.plain_result(
                self._get_cfg(
                    "general_settings",
                    "admin_permission_denied_msg",
                    "错误：此命令仅限管理员使用。",
                )
            )
            return

        session_id = self._get_session_id(event)
        profile = self.manager.get_user_profile(user_id.strip(), session_id)

        if not profile:
            yield event.plain_result(f"用户 {user_id} 没有画像数据")
            return

        summary = self.manager.format_profile_summary(user_id.strip(), session_id)
        last_updated = profile.get("_last_updated", "未知")
        yield event.plain_result(f"📋 用户 {user_id} 的画像：\n{summary}\n\n最后更新：{last_updated}")

    @filter.command("画像统计")
    async def admin_profile_stats(self, event: AstrMessageEvent):
        if not self._is_admin(event):
            yield event.plain_result(
                self._get_cfg(
                    "general_settings",
                    "admin_permission_denied_msg",
                    "错误：此命令仅限管理员使用。",
                )
            )
            return

        all_profiles = self.manager.export_all_profiles()
        user_count = len(all_profiles)

        field_counts = {}
        for profile in all_profiles.values():
            for field, val in profile.items():
                if not field.startswith("_") and val:
                    field_counts[field] = field_counts.get(field, 0) + 1

        response = f"📊 画像系统统计\n\n总用户数：{user_count}\n\n普通字段填充情况：\n"

        for field in self.manager.allowed_fields:
            count = field_counts.get(field, 0)
            rate = (count / user_count * 100) if user_count > 0 else 0
            response += f"• {field}: {count} ({rate:.1f}%)\n"

        notes_field = SoulMapManager.NOTES_FIELD
        notes_count = field_counts.get(notes_field, 0)
        notes_rate = (notes_count / user_count * 100) if user_count > 0 else 0
        notes_status = "开启" if self.manager.enable_notes else "已关闭"
        response += f"\n内置备注功能（{notes_status}）：\n"
        response += f"• {notes_field}: {notes_count} ({notes_rate:.1f}%)\n"

        yield event.plain_result(response)

    async def terminate(self):
        self.manager._save_data()
