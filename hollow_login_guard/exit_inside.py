"""从空洞类玩法局内及结算/仓库流程退出来，回到大世界。

链路：打开暂停菜单 -> 点退出战斗 -> 确认玩法专用提示 -> 结算点继续 ->
处理结算提示（拟态单质失活、竞拍卡转化）-> 结算仓库点返回研究站 ->
处理撤离奖励提示确认 -> 确认离开仓库后返回大世界。

为什么不用 Operation.execute()：
本操作由登录节点同步调用，宿主操作正在自己的节点循环里。execute() 的循环
遇到暂停/停止状态会 sleep(1) 空转，嵌套进来会把整个登录流程卡死。
所以这里自己跑一个有时限的循环，每轮自己截图，不碰宿主的轮次状态。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from one_dragon.base.operation.operation import Operation
from one_dragon.base.screen import screen_utils
from one_dragon.utils import str_utils
from one_dragon.utils.i18_utils import gt
from one_dragon.utils.log_utils import log
from zzz_od.operation.zzz_operation import ZOperation

from .inside_screen import SCREEN_NAME, ensure_screens, is_in_hollow_inside

if TYPE_CHECKING:
    from one_dragon.base.operation.operation_base import OperationResult
    from zzz_od.context.zzz_context import ZContext

TOTAL_TIMEOUT: float = 120.0
"""整条退出链的总时长上限，超时按失败上报。"""
ROUND_WAIT: float = 0.6
"""每轮之间的间隔，给菜单与页面动画留时间。"""
TRANSITION_GRACE_SECONDS: float = 12.0
"""已进入退出流程后，点击与加载过渡黑屏的最大宽限等待时间。"""
RE_CLICK_INTERVAL: float = 2.5
"""点过一次后至少等这么久，画面还没变化才补点。"""
MAX_RE_CLICKS: int = 3
"""同一处最多补点几次；仍无效就停止，避免无限循环。"""
MAX_MENU_PRESSES: int = 3
"""打开暂停菜单最多尝试几次。"""


@dataclass
class _ClickState:
    """记录同一处按钮的点击节流与补点计数。"""

    clicked_at: float = 0.0
    retry: int = 0


class ExitHollowInside(ZOperation):
    """把卡在空洞类玩法局内、结算或仓库界面的角色带回大世界。"""

    def __init__(self, ctx: ZContext) -> None:
        """只做初始化；真正的循环在 run() 里，不走 execute()。"""
        super().__init__(
            ctx,
            op_name='退出空洞局内',
            timeout_seconds=-1,
            need_check_game_win=False,
        )
        self.menu_presses: int = 0
        self.menu_exit_state: _ClickState = _ClickState()
        self.confirm_state: _ClickState = _ClickState()
        self.continue_state: _ClickState = _ClickState()
        self.mimic_notice_state: _ClickState = _ClickState()
        self.auction_notice_state: _ClickState = _ClickState()
        self.warehouse_state: _ClickState = _ClickState()
        self.reward_state: _ClickState = _ClickState()
        self.exit_progressed: bool = False
        self.warehouse_seen: bool = False
        self.unknown_since: float | None = None

    def _has(self, area_name: str) -> bool:
        """核对画面里的区域是否出现。"""
        return self.round_by_find_area(self.last_screenshot, SCREEN_NAME, area_name).is_success

    def _refresh(self) -> None:
        """重新截图，避免用宿主的旧帧做多步判断。"""
        self.last_screenshot_time, self.last_screenshot = self.ctx.controller.screenshot()

    def _click(self, area_name: str) -> bool:
        """点一个区域；点成功返回 True。"""
        result = self.round_by_click_area(SCREEN_NAME, area_name)
        return result.is_success

    def _wait_if_paused(self) -> bool:
        """全局暂停时等待恢复；若等待期间收到停止信号则返回 False。"""
        while self.ctx.run_context.is_context_pause:
            if self.ctx.run_context.is_context_stop:
                return False
            time.sleep(0.5)
        return not self.ctx.run_context.is_context_stop

    def _execute_foreign(self, operation: Operation) -> OperationResult:
        """执行主仓操作并清理其在运行事件总线上新增的操作回调。"""
        bus = self.ctx.run_context.event_bus
        before = {event_id: list(callbacks) for event_id, callbacks in bus.callbacks.items()}
        try:
            return operation.execute()
        finally:
            for event_id, callbacks in list(bus.callbacks.items()):
                existed = before.get(event_id, [])
                for callback in list(callbacks):
                    if callback not in existed and isinstance(getattr(callback, '__self__', None), Operation):
                        bus.unlisten_event(event_id, callback)

    def _back_to_world(self) -> tuple[bool, str]:
        """从研究站或玩法入口回到普通大世界。一条龙只认大世界，停在研究站等于没退出。"""
        from zzz_od.operation.back_to_normal_world import BackToNormalWorld

        if not self._wait_if_paused():
            return False, '运行已停止'

        log.info('已离开空洞结算仓库，开始返回大世界')
        result = self._execute_foreign(
            BackToNormalWorld(self.ctx, ensure_normal_world=True, timeout_seconds=60),
        )
        if not result.success:
            log.error('退出空洞局内后返回大世界失败：%s', result.status)
            return False, f'返回大世界失败：{result.status}'
        return True, '已回到大世界'

    def _is_warehouse(self) -> bool:
        """是不是结算仓库界面。

        「放入仓库」和「返回研究站」两个按钮同时可见才认，单独一个在过渡画面
        上也可能闪出来，或者被撤离奖励弹窗遮挡时误判。
        """
        return self._has('仓库-放入仓库') and self._has('仓库-返回研究站')

    def _at_reward_notice(self) -> bool:
        """是不是离开仓库后弹出的撤离奖励提示弹窗。"""
        return self._has('撤离奖励-标题') and self._has('撤离奖励-说明')

    def _settle_notice_target(self) -> tuple[_ClickState, str, str] | None:
        """若结算提示盖住仓库，返回对应的 (节流状态, 确认按钮区域名, 日志名)。"""
        if self._has('拟态单质-标题'):
            return self.mimic_notice_state, '拟态单质-确认', '拟态单质确认'
        if self._has('竞拍卡-标题'):
            return self.auction_notice_state, '竞拍卡-确认', '竞拍卡转化确认'
        return None

    def _at_exit_destination(self) -> bool:
        """已离开结算与仓库、到达玩法入口或研究站，可交给返回大世界。"""
        if self._has('主页面-标题') and self._has('主页面-前往空洞'):
            return True
        if self._has('选图-前往备战'):
            return True
        if screen_utils.is_target_screen(self.ctx, self.last_screenshot, '大世界-勘域'):
            return True
        area = self.ctx.screen_loader.get_area('画面-通用', '左上角-区域')
        if area is None:
            return False
        labels = {gt(word, 'game') for word in ('街区', '勘域', '区域')}
        matches = self.ctx.ocr_service.get_ocr_result_list(
            image=self.last_screenshot,
            rect=area.rect,
        )
        return any(str_utils.remove_whitespace(match.data) in labels for match in matches)

    def _throttle(self, state: _ClickState, label: str) -> tuple[bool, bool]:
        """同一处点击的节流：返回 (是否现在点击, 是否已超过最大补点次数)。"""
        if state.clicked_at <= 0:
            return True, False
        if time.time() - state.clicked_at < RE_CLICK_INTERVAL:
            return False, False
        if state.retry >= MAX_RE_CLICKS:
            return False, True
        state.retry += 1
        log.info('%s 未生效，补点第 %s 次', label, state.retry)
        return True, False

    def _handle_throttled_click(
        self,
        state: _ClickState,
        area_name: str,
        label: str,
        wait_after: float = ROUND_WAIT,
    ) -> tuple[bool, str | None]:
        """按节流点击区域；超限则返回 (False, 失败原因)。"""
        can_click, exhausted = self._throttle(state, label)
        if exhausted:
            return False, f'{label}点击后画面仍未变化'
        if can_click:
            if self._click(area_name):
                state.clicked_at = time.time()
            time.sleep(wait_after)
        else:
            time.sleep(ROUND_WAIT)
        return True, None

    def _open_pause_menu(self) -> None:
        """打开局内暂停菜单；后台手柄模式用菜单热键区域避免 esc 抛错。"""
        if self.ctx.controller.background_mode:
            self.round_by_click_area('战斗画面', '菜单')
        else:
            self.ctx.controller.btn_press('esc', press_time=0.1)

    def run(self) -> tuple[bool, str]:
        """跑完整条退出链；返回 (是否成功, 状态说明)。"""
        ensure_screens(self.ctx.screen_loader)
        start = time.time()
        while time.time() - start < TOTAL_TIMEOUT:
            if not self._wait_if_paused():
                return False, '运行已停止'
            self._refresh()

            if screen_utils.is_target_screen(self.ctx, self.last_screenshot, '大世界-普通'):
                return True, '已回到大世界'

            # 撤离奖励提示（仓库点返回研究站后若带出物资会弹出，必须点确认而不是 Esc/取消）。
            if self._at_reward_notice():
                self.exit_progressed = True
                self.unknown_since = None
                ok, err = self._handle_throttled_click(
                    self.reward_state, '撤离奖励-确认', '撤离奖励确认', wait_after=1.0,
                )
                if not ok:
                    return False, err or '撤离奖励提示确认后仍未关闭'
                # 确认后可能回到仓库或直接切走，清除仓库点击冷却以便立即响应。
                self.warehouse_state.clicked_at = 0.0
                continue

            # 结算后盖住仓库的提示（拟态单质失活、竞拍卡转化）。
            notice_target = self._settle_notice_target()
            if notice_target is not None:
                notice_state, notice_confirm, notice_label = notice_target
                self.exit_progressed = True
                self.unknown_since = None
                ok, err = self._handle_throttled_click(
                    notice_state, notice_confirm, notice_label, wait_after=0.8,
                )
                if not ok:
                    return False, err or f'{notice_label}点击后仍未关闭'
                continue

            # 结算仓库：点「返回研究站」后不能认为立刻离开了，必须留在本循环里接住后续撤离奖励确认。
            if self._is_warehouse():
                self.exit_progressed = True
                self.warehouse_seen = True
                self.unknown_since = None
                can_click, exhausted = self._throttle(self.warehouse_state, '仓库返回研究站')
                if exhausted:
                    return False, '结算仓库点返回研究站后仍未离开'
                if can_click:
                    if (
                        self.warehouse_state.retry > 0
                        and self.warehouse_state.retry % 2 == 1
                        and not self.ctx.controller.background_mode
                    ):
                        log.info('仓库界面未消失，按 Esc 兜底')
                        self.ctx.controller.btn_press('esc', press_time=0.1)
                        self.warehouse_state.clicked_at = time.time()
                    elif self._click('仓库-返回研究站'):
                        self.warehouse_state.clicked_at = time.time()
                    time.sleep(1.2)
                else:
                    time.sleep(ROUND_WAIT)
                continue

            if self._has('结算-继续'):
                self.exit_progressed = True
                self.unknown_since = None
                ok, err = self._handle_throttled_click(
                    self.continue_state, '结算-继续', '结算继续', wait_after=0.8,
                )
                if not ok:
                    return False, err or '结算继续点击后画面仍未变化'
                continue

            if self._has('退出确认-提示'):
                self.exit_progressed = True
                self.unknown_since = None
                ok, err = self._handle_throttled_click(
                    self.confirm_state, '退出确认-确认', '退出确认', wait_after=0.8,
                )
                if not ok:
                    return False, err or '退出确认点击后仍未关闭'
                continue

            if self._has('菜单-退出战斗'):
                self.exit_progressed = True
                self.unknown_since = None
                ok, err = self._handle_throttled_click(
                    self.menu_exit_state, '菜单-退出战斗', '菜单退出战斗', wait_after=0.8,
                )
                if not ok:
                    return False, err or '菜单退出战斗点击后仍未响应'
                continue

            if is_in_hollow_inside(self.ctx, self.last_screenshot):
                self.exit_progressed = True
                self.unknown_since = None
                if self.menu_presses >= MAX_MENU_PRESSES:
                    return False, f'按了 {self.menu_presses} 次菜单仍未打开暂停菜单'
                self.menu_presses += 1
                self._open_pause_menu()
                time.sleep(1.2)
                continue

            if self._at_exit_destination():
                return self._back_to_world()

            # 已触发过退出动作时，切屏与结算加载期间不要当成「已离开」提前结束。
            if not self.exit_progressed:
                return True, '不在空洞退出流程内'

            now = time.time()
            if self.unknown_since is None:
                self.unknown_since = now
            if now - self.unknown_since < TRANSITION_GRACE_SECONDS:
                time.sleep(ROUND_WAIT)
                continue

            if self.warehouse_seen or self.continue_state.clicked_at > 0 or self.confirm_state.clicked_at > 0:
                return self._back_to_world()
            return False, '退出空洞局内后画面长时间未能识别'

        return False, '退出空洞局内超时'
