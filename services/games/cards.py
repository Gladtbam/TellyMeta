"""小游戏群内卡片的内容与发送。"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Sequence
from typing import Any

from loguru import logger
from telethon import Button, errors

from core.telegram_message import TelegramMessage
from core.time_utils import format_local
from models.orm import (
    GameAwardClaimStatus,
    GameAwardRecord,
    GameRound,
    GameType,
)
from repositories.config_repo import ConfigRepository
from services.games.common import (
    build_sudoku_deep_link,
)
from services.games.quiz_media import (
    render_quiz_image,
)
from services.games.rewards import GameRewards
from services.games.sudoku_puzzle import (
    SUDOKU_DIFFICULTY_LABELS,
    render_sudoku_preview_image,
)

# 卡片原地编辑最小节流间隔（秒），防止高频抢夺或报数触发 Telegram FloodWaitError
CARD_EDIT_THROTTLE_SECONDS = 1.5


class GameCards(GameRewards):
    """渲染各玩法的卡片，并限制编辑频率。"""

    async def _send_card(
        self,
        round_obj: GameRound,
        text: str,
        *,
        buttons: Any = None,
        file: Any = None,
        silent: bool = False,
    ) -> bool:
        """在群聊底部发送卡片并记下其消息 ID；发送失败时返回 ``False``。"""
        client = self.app.state.telethon_client
        kwargs: dict[str, Any] = {"buttons": buttons, "parse_mode": "markdown"}
        if file is not None:
            kwargs["file"] = file
        if round_obj.topic_id is not None:
            kwargs["reply_to"] = round_obj.topic_id
        if silent:
            kwargs["silent"] = True
        try:
            sent = await client.send_message(round_obj.chat_id, text, **kwargs)
        except errors.RPCError as exc:
            logger.warning("发送游戏局 {} 主群卡片失败: {}", round_obj.id, exc)
            return False
        round_obj.message_id = sent.id
        state = self.drop_state
        state.last_card_edit_at[round_obj.id] = state.card_sent_at = time.monotonic()
        state.card_topic_id = round_obj.topic_id
        state.messages_below_card = 0
        return True

    async def _send_or_edit_card(
        self,
        round_obj: GameRound,
        text: str,
        *,
        buttons: Any = None,
        clear_buttons: bool = False,
        file: Any = None,
        force: bool = False,
    ) -> None:
        """发送或节流原地编辑主群游戏卡片，防高频更新触发 Telegram 限流。

        Args:
            round_obj: 当前游戏局 ORM 对象（首次发送后会回写 ``message_id``）。
            text: Markdown 格式卡片正文。
            buttons: 可选内联按钮布局；``clear_buttons=True`` 时忽略。
            clear_buttons: 为 ``True`` 时显式清除原消息按钮（结榜/取消时使用）。
            file: 可选附带图片或媒体文件（如猜片剧照、数独盘面预览）。
            force: 为 ``True`` 时跳过 1.5s 节流间隔立即编辑（阶段推进/结榜必传）。

        副作用：调用 Telethon 群发或编辑消息，更新 ``round_obj.message_id`` 与内存节流时间戳。
        """
        client = getattr(getattr(self.app, "state", None), "telethon_client", None)
        if client is None:
            return
        if round_obj.message_id is None:
            await self._send_card(round_obj, text, buttons=buttons, file=file)
            return

        now_mono = time.monotonic()
        last_edit = self.drop_state.last_card_edit_at.get(round_obj.id, 0.0)
        if not force and (now_mono - last_edit) < CARD_EDIT_THROTTLE_SECONDS:
            return

        edit_kwargs: dict[str, Any] = {
            "clear_buttons": clear_buttons,
            "parse_mode": "markdown",
        }
        if not clear_buttons and buttons is not None:
            edit_kwargs["buttons"] = buttons
        if file is not None:
            edit_kwargs["file"] = file
        try:
            await client.edit_message(
                round_obj.chat_id,
                round_obj.message_id,
                text,
                **edit_kwargs,
            )
            self.drop_state.last_card_edit_at[round_obj.id] = now_mono
        except errors.MessageNotModifiedError:
            pass
        except (
            errors.FloodWaitError,
            errors.MessageIdInvalidError,
            errors.MessageEditTimeExpiredError,
            errors.RPCError,
        ) as exc:
            logger.warning("原地编辑游戏局 {} 卡片失败: {}", round_obj.id, exc)

    async def _resend_card(
        self, round_obj: GameRound, text: str, *, buttons: Any = None, file: Any = None
    ) -> bool:
        """把卡片移到群聊底部：静默重新发送，再删除旧的；没能发送时保留旧的。"""
        old_message_id = round_obj.message_id
        try:
            is_sent = await self._send_card(
                round_obj, text, buttons=buttons, file=file, silent=True
            )
        except (ConnectionError, ValueError) as exc:
            logger.warning("重新发送游戏局 {} 的卡片失败: {}", round_obj.id, exc)
            is_sent = False
        if not is_sent:
            # 隔一段时间再试，而不是每条新消息都试；图片可能已读到末尾，之后还要用
            self.drop_state.card_sent_at = time.monotonic()
            if file is not None:
                file.seek(0)
            return False
        await self.game_repo.save_round(round_obj)
        if old_message_id is not None:
            try:
                await self.app.state.telethon_client.delete_messages(
                    round_obj.chat_id, [old_message_id]
                )
            except (errors.RPCError, ConnectionError, ValueError) as exc:
                logger.warning("删除游戏局 {} 的旧卡片失败: {}", round_obj.id, exc)
        return True

    def _is_card_buried(self, distance: int) -> bool:
        """卡片下面的新消息是否超过 ``distance`` 条；设置为不移动时始终为否。"""
        return (
            self.config_repo.get_chat_drop_games_config()["card_follow_messages"] > 0
            and self.drop_state.messages_below_card > distance
        )

    def _render_card(
        self,
        round_obj: GameRound,
        state: dict[str, Any],
        awards: Sequence[GameAwardRecord],
        *,
        ended_reason: str | None = None,
    ) -> tuple[str, list[list[Any]] | None]:
        """生成某一局卡片的文字与按钮；已结束时传入 ``ended_reason``。"""
        render = {
            GameType.CHEST: self._render_chest_card,
            GameType.QUIZ: self._render_quiz_card,
            GameType.BOMB: self._render_bomb_card,
            GameType.SUDOKU: self._render_sudoku_card,
        }[GameType(round_obj.game_type)]
        return render(round_obj, state, awards, ended_reason=ended_reason)

    async def _render_card_image(
        self, round_obj: GameRound, state: dict[str, Any]
    ) -> Any:
        """生成进行中的卡片附带的图片：竞猜为当前阶段的模糊剧照，数独为题面。"""
        if round_obj.game_type == GameType.SUDOKU:
            return await asyncio.to_thread(render_sudoku_preview_image, state["puzzle"])
        raw_image = self.drop_state.quiz_images.get(round_obj.id)
        if not raw_image:
            return None
        stage = int(state.get("stage", 1))
        return await asyncio.to_thread(
            render_quiz_image,
            raw_image,
            blur_radius=18.0 if stage == 1 else 7.0,
            filename=f"quiz_stage{stage}.jpg",
        )

    def _build_pending_claim_buttons(
        self, awards: Sequence[GameAwardRecord]
    ) -> list[list[Any]]:
        """为本局中私聊失败的激活码获奖记录构造「补领激活码」内联按钮行。"""
        rows: list[list[Any]] = []
        for award in awards:
            if (
                award.claim_status == GameAwardClaimStatus.PENDING_CLAIM
                and award.active_code_id is not None
            ):
                rows.append(
                    [
                        Button.inline(
                            f"📩 补领激活码 (#{award.id})",
                            data=f"game:claim:{award.id}".encode(),
                        )
                    ]
                )
        return rows

    @staticmethod
    def _format_pending_claim_note(award: GameAwardRecord) -> str:
        """统一格式化私聊未送达激活码的补领提示尾巴。"""
        if award.claim_status == GameAwardClaimStatus.PENDING_CLAIM:
            return "（私聊未送达，请先私聊 Bot 发送 /start 后点下方按钮补领）"
        return ""

    @staticmethod
    def _format_user_mentions(user_ids: Sequence[int], names: dict[str, str]) -> str:
        """将用户 ID 列表格式化为经过 Markdown 安全转义的 Telegram 提及串。"""
        return "、".join(
            TelegramMessage.render_markdown(
                t"[{names.get(str(uid)) or str(uid)}](tg://user?id={uid})"
            )
            for uid in user_ids
        )

    def _render_chest_card(
        self,
        round_obj: GameRound,
        state: dict[str, Any],
        awards: Sequence[GameAwardRecord],
        *,
        ended_reason: str | None = None,
    ) -> tuple[str, list[list[Any]] | None]:
        """渲染「拼手气开宝箱」进行中或结榜后的主群 Markdown 卡片与按钮布局。"""
        total_slots = int(state.get("total_slots", 5))
        claimed_names: dict[str, str] = state.get("winner_names", {})
        claimed_count = len(awards)
        remaining = max(0, total_slots - claimed_count)

        best_award_id: int | None = None
        if ended_reason is not None:
            points_awards = [a for a in awards if a.points_delta > 0]
            if points_awards:
                best_award_id = max(
                    points_awards, key=lambda a: (a.points_delta, -a.id)
                ).id

        lines: list[str] = []
        if ended_reason is None:
            exp_str = format_local(round_obj.expires_at, "%H:%M:%S")
            lines.append("🎁 **【限时小游戏 · 拼手气开宝箱】**")
            lines.append(
                f"宝箱已空投！限量 **{total_slots}** 份，剩余 **{remaining}** 份（截止 `{exp_str}`）。"
            )
            lines.append("点击下方按钮拼手气领取，每人限领 1 份！")
        else:
            lines.append(
                TelegramMessage.render_markdown(
                    t"🎁 **【拼手气开宝箱 · {ended_reason}】**"
                )
            )
            lines.append(f"共被领取 **{claimed_count}/{total_slots}** 份奖励：")

        if awards:
            lines.append("")
            for idx, award in enumerate(awards, start=1):
                uname = claimed_names.get(str(award.user_id)) or str(award.user_id)
                crown = " 👑手气最佳" if award.id == best_award_id else ""
                pending_note = self._format_pending_claim_note(award)
                lines.append(
                    TelegramMessage.render_markdown(
                        t"{idx}. [{uname}](tg://user?id={award.user_id}) — **{award.reward_summary}**{crown}{pending_note}"
                    )
                )
        elif ended_reason is not None:
            lines.append("本局无人领取，宝箱已自动消散。")

        buttons: list[list[Any]] = []
        if ended_reason is None and remaining > 0:
            buttons.append(
                [
                    Button.inline(
                        f"🎁 抢宝箱 ({remaining}/{total_slots})",
                        data=f"game:chest:{round_obj.id}".encode(),
                    )
                ]
            )
        buttons.extend(self._build_pending_claim_buttons(awards))
        return "\n".join(lines), (buttons or None)

    def _render_quiz_card(
        self,
        round_obj: GameRound,
        state: dict[str, Any],
        awards: Sequence[GameAwardRecord],
        *,
        ended_reason: str | None = None,
    ) -> tuple[str, list[list[Any]] | None]:
        """渲染「影视片库竞猜」各阶段进行中或结榜揭晓卡片（全部动态字段经 t-string 转义）。"""
        stage = int(state.get("stage", 1))
        media_type = str(state.get("media_type_label") or "影视")
        year = state.get("year")
        genres = [str(g) for g in (state.get("genres") or [])]
        overview = str(state.get("masked_overview") or "")
        people = [str(p) for p in (state.get("people") or [])]
        title_hint = str(state.get("title_hint") or "")
        title = str(state.get("title") or "")
        original_title = str(state.get("original_title") or "")
        max_attempts = int(state.get("max_attempts", 5))

        meta_parts = [f"类型：{media_type}"]
        if year:
            meta_parts.append(f"年份：{year}")
        if genres:
            meta_parts.append(f"题材：{' / '.join(genres)}")
        meta_line = " · ".join(meta_parts)

        lines: list[str] = []
        if ended_reason is None:
            exp_str = format_local(round_obj.expires_at, "%H:%M:%S")
            lines.append(f"🎬 **【限时小游戏 · 影视片库竞猜（线索 {stage}/3）】**")
            lines.append(TelegramMessage.render_markdown(t"{meta_line}"))
            if stage >= 2:
                if overview:
                    lines.append(
                        TelegramMessage.render_markdown(t"📝 简介：{overview}")
                    )
                if people:
                    people_text = " / ".join(people)
                    lines.append(
                        TelegramMessage.render_markdown(t"🎭 演职员：{people_text}")
                    )
            if stage >= 3 and title_hint:
                lines.append(
                    TelegramMessage.render_markdown(t"🔎 片名提示：**{title_hint}**")
                )
            lines.append("")
            lines.append(
                f"直接在群内发送片名抢答（支持中/英文原名，每人限猜 {max_attempts} 次，截止 `{exp_str}`）！"
            )
        else:
            lines.append(
                TelegramMessage.render_markdown(
                    t"🎬 **【影视片库竞猜 · {ended_reason}】**"
                )
            )
            if original_title and original_title != title:
                lines.append(
                    TelegramMessage.render_markdown(
                        t"正确答案：《**{title}**》 ({original_title})"
                    )
                )
            else:
                lines.append(
                    TelegramMessage.render_markdown(t"正确答案：《**{title}**》")
                )
            lines.append(TelegramMessage.render_markdown(t"{meta_line}"))
            winner_uid = state.get("winner_user_id")
            winner_name = state.get("winner_name") or (
                str(winner_uid) if winner_uid else ""
            )
            if winner_uid:
                if awards:
                    award = awards[0]
                    pending_note = self._format_pending_claim_note(award)
                    lines.append(
                        TelegramMessage.render_markdown(
                            t"🏆 恭喜 [{winner_name}](tg://user?id={winner_uid}) 率先猜中，获得 **{award.reward_summary}**！{pending_note}"
                        )
                    )
                else:
                    no_reward_note = str(state.get("winner_no_reward_note") or "")
                    lines.append(
                        TelegramMessage.render_markdown(
                            t"🏆 恭喜 [{winner_name}](tg://user?id={winner_uid}) 率先猜中！{no_reward_note}"
                        )
                    )
            else:
                lines.append("本局无人猜中，下次加油！")

        buttons = self._build_pending_claim_buttons(awards) if ended_reason else []
        return "\n".join(lines), (buttons or None)

    def _render_bomb_card(
        self,
        round_obj: GameRound,
        state: dict[str, Any],
        awards: Sequence[GameAwardRecord],
        *,
        ended_reason: str | None = None,
    ) -> tuple[str, list[list[Any]] | None]:
        """渲染「数字炸弹」进行中或结榜后的主群 Markdown 卡片（遵循 ADR-0004 积分文案裁剪）。"""
        low = int(state.get("low", 1))
        high = int(state.get("high", 100))
        bomb = int(state.get("bomb", 1))
        safe_count = int(state.get("safe_count", 0))
        recent_logs: list[str] = state.get("recent_logs") or []
        names: dict[str, str] = state.get("participant_names") or {}
        # 遵循 ADR-0004：关闭全局积分开关时，严禁在群文案中暴露「不扣分 / 不扣积分」等积分话术
        points_on = ConfigRepository.is_points_enabled()
        no_penalty_rule = "踩雷不扣分" if points_on else "踩雷仅趣味出局"
        exploded_suffix = "（趣味出局，不扣积分）" if points_on else "（趣味出局）"

        lines: list[str] = []
        if ended_reason is None:
            exp_str = format_local(round_obj.expires_at, "%H:%M:%S")
            lines.append("💣 **【限时小游戏 · 数字炸弹】**")
            lines.append(
                f"当前安全区间：**`{low} ~ {high}`**（已安全报数 {safe_count} 次，截止 `{exp_str}`）"
            )
            lines.append(
                f"直接在群内发送纯数字缩窄区间！禁止同一人连报，{no_penalty_rule}；逼至仅剩炸弹直接「排雷绝杀」！"
            )
            if recent_logs:
                lines.append("")
                lines.append("最近动态：")
                lines.extend(recent_logs[-3:])
        else:
            lines.append(
                TelegramMessage.render_markdown(t"💣 **【数字炸弹 · {ended_reason}】**")
            )
            lines.append(f"本局炸弹数字：**`{bomb}`**（共安全报数 {safe_count} 次）")
            exploded_uid = state.get("exploded_user_id")
            if exploded_uid:
                exp_name = names.get(str(exploded_uid)) or str(exploded_uid)
                lines.append(
                    TelegramMessage.render_markdown(
                        t"💥 [{exp_name}](tg://user?id={exploded_uid}) 不幸踩中炸弹{exploded_suffix}！"
                    )
                )
            defuser_uid = state.get("defuser_user_id")
            if defuser_uid:
                def_name = names.get(str(defuser_uid)) or str(defuser_uid)
                lines.append(
                    TelegramMessage.render_markdown(
                        t"🎯 [{def_name}](tg://user?id={defuser_uid}) 精准将区间逼至唯一炸弹，达成 **排雷绝杀**！"
                    )
                )

            empty_pool_ids: list[int] = state.get("empty_pool_user_ids") or []
            upstream_error_ids: list[int] = state.get("upstream_error_user_ids") or []
            if awards:
                lines.append("")
                lines.append("🏆 获奖名单：")
                for award in awards:
                    uname = names.get(str(award.user_id)) or str(award.user_id)
                    role = "主奖" if award.rank == 1 else "参与奖"
                    pending_note = self._format_pending_claim_note(award)
                    lines.append(
                        TelegramMessage.render_markdown(
                            t"- [{role}] [{uname}](tg://user?id={award.user_id}) — **{award.reward_summary}**{pending_note}"
                        )
                    )
            elif not empty_pool_ids and not upstream_error_ids:
                lines.append("本局无获奖记录。")

            # 若有胜者或参与者因个体奖池为空未获发奖，按 US #26 明确友好提示且不扣今日次数
            if empty_pool_ids:
                mentions = self._format_user_mentions(empty_pool_ids, names)
                lines.append(
                    f"ℹ️ {mentions} 当前暂无符合账号资格的可用奖励，本次不消耗今日获奖次数。"
                )
            # 若因上游媒体服务器异常导致发奖失败，按 US #31 明确区分故障提示而非误报无资格
            if upstream_error_ids:
                err_mentions = self._format_user_mentions(upstream_error_ids, names)
                lines.append(
                    f"⚠️ {err_mentions} 因媒体服务器暂时异常未能发奖，本次不消耗今日获奖次数。"
                )

        buttons = self._build_pending_claim_buttons(awards) if ended_reason else []
        return "\n".join(lines), (buttons or None)

    def _render_sudoku_card(
        self,
        round_obj: GameRound,
        state: dict[str, Any],
        awards: Sequence[GameAwardRecord],
        *,
        ended_reason: str | None = None,
    ) -> tuple[str, list[list[Any]] | None]:
        """渲染「数独挑战」主群卡片（含 Mini App 跳转深链按钮与实时完赛榜单）。"""
        diff = str(state.get("difficulty") or "easy")
        diff_label = SUDOKU_DIFFICULTY_LABELS.get(diff, diff)
        max_winners = max(1, int(state.get("max_winners", 3)))
        names: dict[str, str] = state.get("winner_names") or {}

        lines: list[str] = []
        if ended_reason is None:
            exp_str = format_local(round_obj.expires_at, "%H:%M:%S")
            lines.append(f"🧩 **【限时小游戏 · 数独挑战（{diff_label}）】**")
            lines.append(
                f"前 **{max_winners}** 名在小程序内完成 9×9 数独并提交的成员按名次梯度获奖（截止 `{exp_str}`）！"
            )
            lines.append(f"当前已完赛：**{len(awards)}/{max_winners}**")
        else:
            lines.append(
                TelegramMessage.render_markdown(
                    t"🧩 **【数独挑战（{diff_label}）· {ended_reason}】**"
                )
            )
            lines.append(f"本局共 **{len(awards)}/{max_winners}** 人完赛获奖：")

        if awards:
            lines.append("")
            for award in awards:
                uname = names.get(str(award.user_id)) or str(award.user_id)
                sec_str = (
                    f"（用时 {award.elapsed_seconds:.1f}s）"
                    if award.elapsed_seconds is not None
                    else ""
                )
                pending_note = self._format_pending_claim_note(award)
                lines.append(
                    TelegramMessage.render_markdown(
                        t"第 {award.rank} 名：[{uname}](tg://user?id={award.user_id}){sec_str} — **{award.reward_summary}**{pending_note}"
                    )
                )
        elif ended_reason is not None:
            lines.append("本局限时内无人解出，下次继续挑战！")

        buttons: list[list[Any]] = []
        if ended_reason is None:
            deep_link = build_sudoku_deep_link(round_obj.id)
            if deep_link:
                buttons.append([Button.url("🧩 打开小程序解题", deep_link)])
        buttons.extend(self._build_pending_claim_buttons(awards))
        return "\n".join(lines), (buttons or None)
