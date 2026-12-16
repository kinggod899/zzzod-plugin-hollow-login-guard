from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import cv2
import numpy as np
import pytest

# 让测试可以直接按插件包名导入，并可导入主仓源码（src-layout）。
_REPO_ROOT = Path(__file__).resolve().parents[1]
_MAIN_SRC = Path(__file__).resolve().parents[3] / 'src'
for _p in (str(_REPO_ROOT), str(_MAIN_SRC)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from hollow_login_guard import exit_inside, inside_screen, login_patch  # noqa: E402

from zzz_od.operation.enter_game.enter_game import EnterGame  # noqa: E402


def _make_dummy_screen() -> np.ndarray:
    """构造 1920x1080 RGB 黑底图，供纯状态机测试使用。"""
    return np.zeros((1080, 1920, 3), dtype=np.uint8)


def _make_mock_ctx(background_mode: bool = False) -> MagicMock:
    """构造仅暴露 ExitHollowInside 所需最小接口的伪造 ZContext。"""
    ctx = MagicMock()
    ctx.run_context.is_context_pause = False
    ctx.run_context.is_context_stop = False
    ctx.run_context.event_bus.callbacks = {}
    ctx.controller.background_mode = background_mode
    ctx.controller.screenshot.return_value = (1.0, _make_dummy_screen())
    ctx.screen_loader.get_area.return_value = MagicMock()
    return ctx


def test_transition_frames_do_not_exit_early_and_reward_popup_is_confirmed(monkeypatch) -> None:
    """模拟从 HUD 退出 -> 确认 -> 6 帧过渡黑屏 -> 结算继续 -> 拟态提示 -> 仓库 -> 撤离奖励 -> 回大世界。"""
    ctx = _make_mock_ctx(background_mode=False)
    op = exit_inside.ExitHollowInside(ctx)

    # 状态序列：每帧决定当前画面命中哪个区域。
    frames = [
        {'inside'},               # 1. HUD -> 按 Esc
        {'菜单-退出战斗'},         # 2. 暂停菜单 -> 点退出战斗
        {'退出确认-提示'},         # 3. 退出确认 -> 点确认
        set(),                    # 4. 过渡黑屏（绝不能提前退出！）
        set(),                    # 5. 过渡黑屏
        {'结算-继续'},             # 6. DEFEAT 结算 -> 点继续
        set(),                    # 7. 过渡黑屏
        {'拟态单质-标题'},         # 8. 拟态单质失活提示 -> 点确认
        {'竞拍卡-标题'},           # 9. 竞拍卡转化提示 -> 点确认（连续弹窗不共用冷却）
        {'仓库-放入仓库', '仓库-返回研究站'},  # 10. 结算仓库 -> 点返回研究站
        {'撤离奖励-标题', '撤离奖励-说明'},    # 11. 撤离奖励提示 -> 点撤离奖励-确认
        {'仓库-放入仓库', '仓库-返回研究站'},  # 12. 若回到仓库（如曾经误关或二次确认）-> 再点返回研究站
        {'主页面-标题', '主页面-前往空洞'},    # 13. 到达贝果主页面 -> 调用 _back_to_world
    ]
    state_idx = {'i': 0}
    clicked: list[str] = []
    esc_count = {'n': 0}

    def fake_refresh() -> None:
        idx = min(state_idx['i'], len(frames) - 1)
        state_idx['i'] += 1
        op.last_screenshot_time = float(idx + 1)
        op.last_screenshot = _make_dummy_screen()

    def current_areas() -> set[str]:
        idx = max(0, min(state_idx['i'] - 1, len(frames) - 1))
        return frames[idx]

    monkeypatch.setattr(exit_inside, 'ensure_screens', lambda _loader: False)
    monkeypatch.setattr(exit_inside.time, 'sleep', lambda _sec: None)
    monkeypatch.setattr(op, '_refresh', fake_refresh)
    monkeypatch.setattr(op, '_has', lambda name: name in current_areas())
    monkeypatch.setattr(
        exit_inside,
        'is_in_hollow_inside',
        lambda _ctx, _scr: 'inside' in current_areas(),
    )
    monkeypatch.setattr(
        exit_inside.screen_utils,
        'is_target_screen',
        lambda _ctx, _scr, name: name in current_areas(),
    )

    def fake_click(name: str) -> bool:
        clicked.append(name)
        return True

    monkeypatch.setattr(op, '_click', fake_click)
    ctx.controller.btn_press.side_effect = lambda *_a, **_kw: esc_count.__setitem__('n', esc_count['n'] + 1)
    monkeypatch.setattr(op, '_back_to_world', lambda: (True, '已回到大世界'))

    ok, status = op.run()
    assert ok is True
    assert status == '已回到大世界'
    assert esc_count['n'] == 1
    assert clicked == [
        '菜单-退出战斗',
        '退出确认-确认',
        '结算-继续',
        '拟态单质-确认',
        '竞拍卡-确认',
        '仓库-返回研究站',
        '撤离奖励-确认',
        '仓库-返回研究站',
    ]


def test_reward_popup_stuck_fails_after_retries(monkeypatch) -> None:
    """撤离奖励弹窗多次确认仍不消失时必须明确失败，不能死循环。"""
    ctx = _make_mock_ctx()
    op = exit_inside.ExitHollowInside(ctx)

    clock = {'t': 100.0}

    def fake_sleep(sec: float) -> None:
        clock['t'] += sec + exit_inside.RE_CLICK_INTERVAL

    monkeypatch.setattr(exit_inside, 'ensure_screens', lambda _loader: False)
    monkeypatch.setattr(exit_inside.time, 'time', lambda: clock['t'])
    monkeypatch.setattr(exit_inside.time, 'sleep', fake_sleep)
    monkeypatch.setattr(op, '_refresh', lambda: setattr(op, 'last_screenshot', _make_dummy_screen()))
    monkeypatch.setattr(op, '_has', lambda name: name in {'撤离奖励-标题', '撤离奖励-说明'})
    monkeypatch.setattr(exit_inside, 'is_in_hollow_inside', lambda _ctx, _scr: False)
    monkeypatch.setattr(exit_inside.screen_utils, 'is_target_screen', lambda _ctx, _scr, _name: False)
    clicked: list[str] = []
    monkeypatch.setattr(op, '_click', lambda name: clicked.append(name) or True)

    ok, status = op.run()
    assert ok is False
    assert '撤离奖励确认' in status
    assert len(clicked) == exit_inside.MAX_RE_CLICKS + 1


def test_background_mode_uses_menu_area_instead_of_esc(monkeypatch) -> None:
    """后台模式打开暂停菜单不能调 btn_press('esc')，应点击 战斗画面/菜单。"""
    ctx = _make_mock_ctx(background_mode=True)
    op = exit_inside.ExitHollowInside(ctx)

    frames = [{'inside'}, {'大世界-普通'}]
    idx = {'i': 0}

    def fake_refresh() -> None:
        op.last_screenshot = _make_dummy_screen()
        idx['i'] += 1

    def cur() -> set[str]:
        return frames[min(idx['i'] - 1, len(frames) - 1)]

    menu_clicks: list[tuple[str, str]] = []
    monkeypatch.setattr(exit_inside, 'ensure_screens', lambda _loader: False)
    monkeypatch.setattr(exit_inside.time, 'sleep', lambda _sec: None)
    monkeypatch.setattr(op, '_refresh', fake_refresh)
    monkeypatch.setattr(op, '_has', lambda _name: False)
    monkeypatch.setattr(exit_inside, 'is_in_hollow_inside', lambda _ctx, _scr: 'inside' in cur())
    monkeypatch.setattr(exit_inside.screen_utils, 'is_target_screen', lambda _ctx, _scr, name: name in cur())
    monkeypatch.setattr(
        op,
        'round_by_click_area',
        lambda s, a: menu_clicks.append((s, a)) or SimpleNamespace(is_success=True),
    )

    ok, _ = op.run()
    assert ok is True
    assert ctx.controller.btn_press.call_count == 0
    assert menu_clicks == [('战斗画面', '菜单')]


def test_login_patch_wrappers_and_annotations() -> None:
    """验证补丁保留框架注解、未知画面不误报已退出、wait_loading 退出后重截帧。"""
    assert login_patch.apply_patch() is True
    # 幂等重打补丁不丢节点与边注解
    assert login_patch.apply_patch() is True
    for method_name in ('check_enter_click_status', 'check_screen', 'wait_loading'):
        fn = getattr(EnterGame, method_name)
        node = getattr(fn, 'operation_node_annotation', None)
        assert node is not None
        assert node.op_method is fn

    dummy_self = MagicMock()
    dummy_self.last_screenshot = _make_dummy_screen()
    dummy_self.ctx.controller.screenshot.return_value = (2.0, _make_dummy_screen())
    dummy_self.round_retry.side_effect = lambda status, wait=1: ('retry', status, wait)
    dummy_self.round_wait.side_effect = lambda status, wait=1: ('wait', status, wait)
    dummy_self.round_fail.side_effect = lambda status: ('fail', status)

    # 非空洞画面时，check_screen 保持原始「未知画面」状态，不误报「已退出空洞局内」
    with patch.object(login_patch, 'is_in_hollow_exit_scene', return_value=False):
        wrapped_cs = login_patch._wrap_check_screen(lambda _s: SimpleNamespace(status='未知画面'))
        res = wrapped_cs(dummy_self)
        assert res.status == '未知画面'

    # 在空洞/仓库画面时，wait_loading 退出后返回 round_wait，不拿旧截图调原逻辑
    orig_called = {'n': 0}

    def fake_orig(_s):
        orig_called['n'] += 1
        return ('orig',)

    with (
        patch.object(login_patch, 'is_in_hollow_exit_scene', return_value=True),
        patch.object(login_patch, 'ExitHollowInside') as mock_exit_cls,
    ):
        mock_exit_cls.return_value.run.return_value = (True, '已回到大世界')
        wrapped_wl = login_patch._wrap_wait_loading(fake_orig)
        res = wrapped_wl(dummy_self)
        assert res[0] == 'wait'
        assert orig_called['n'] == 0


def test_real_warehouse_screenshots_recognized_with_ocr() -> None:
    """用实机仓库截图跑真实 ScreenLoader + OCR，确认入口可识别结算仓库。"""
    from one_dragon.utils import cv2_utils
    from zzz_od.context.zzz_context import ZContext

    raw_paths = os.environ.get('HOLLOW_LOGIN_GUARD_SAMPLE_IMAGES', '').strip()
    if not raw_paths:
        pytest.skip('未设置 HOLLOW_LOGIN_GUARD_SAMPLE_IMAGES，跳过本地实机截图 OCR 测试')
    sample_paths = [Path(p) for p in raw_paths.split(';') if p.strip()]
    ctx = ZContext()
    ctx.init_ocr()
    inside_screen.ensure_screens(ctx.screen_loader)

    checked = 0
    for path in sample_paths:
        if not path.exists():
            continue
        img = cv2_utils.read_image(str(path))
        assert img is not None
        img_1080p = cv2.resize(img, (1920, 1080), interpolation=cv2.INTER_LINEAR)
        assert inside_screen.is_in_hollow_inside(ctx, img_1080p) is False
        assert inside_screen.is_in_hollow_exit_scene(ctx, img_1080p) is True
        checked += 1
    assert checked > 0
