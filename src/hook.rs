use crate::config::{
    Hotkey, MOD_ALT, MOD_CTRL, MOD_SHIFT, MOD_WIN, VK_CAPS_LOCK, VK_F24, VK_RIGHT_ALT,
    VK_RIGHT_SHIFT,
};
use std::cell::Cell;
use std::sync::atomic::{AtomicBool, AtomicIsize, AtomicU32, AtomicU64, AtomicU8, Ordering};
use std::sync::mpsc::{channel, Sender};
use std::sync::{Mutex, OnceLock};
use windows::Win32::Foundation::{LPARAM, LRESULT, WPARAM};
use windows::Win32::UI::Input::KeyboardAndMouse::{
    GetAsyncKeyState, SendInput, INPUT, INPUT_0, INPUT_KEYBOARD, KEYBDINPUT, KEYEVENTF_KEYUP,
    VIRTUAL_KEY, VK_DBE_ALPHANUMERIC,
};
use windows::Win32::UI::WindowsAndMessaging::{
    CallNextHookEx, DispatchMessageW, GetMessageW, KillTimer, PeekMessageW, PostThreadMessageW,
    SetTimer, SetWindowsHookExW, UnhookWindowsHookEx, HC_ACTION, HHOOK, KBDLLHOOKSTRUCT, MSG,
    PM_NOREMOVE, WH_KEYBOARD_LL, WH_MOUSE_LL, WM_KEYDOWN, WM_KEYUP, WM_LBUTTONDOWN, WM_MBUTTONDOWN,
    WM_MOUSEHWHEEL, WM_MOUSEWHEEL, WM_QUIT, WM_RBUTTONDOWN, WM_SYSKEYDOWN, WM_SYSKEYUP, WM_TIMER,
    WM_XBUTTONDOWN,
};

const HOLD_MS: u32 = 250;
const VK_ENTER: u32 = 0x0D;
const VK_ESC: u32 = 0x1B;
const VK_LEFT_CTRL: u32 = 0xA2;
const VK_RIGHT_CTRL: u32 = 0xA3;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum KeyEvent {
    Hotkey(Option<HotkeyPress>),
    HotkeyReleased(HotkeyPress),
    HotkeyInterrupted(u64),
    Enter,
    Esc,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct HotkeyPress {
    settings: u64,
    id: u64,
    down_at: u32,
}

impl HotkeyPress {
    pub fn id(self) -> u64 {
        self.id
    }

    pub fn is_current(self) -> bool {
        self.settings == HOTKEY.load(Ordering::SeqCst)
    }

    fn release(self, up_at: u32) -> Option<KeyEvent> {
        (up_at.wrapping_sub(self.down_at) >= HOLD_MS).then_some(KeyEvent::HotkeyReleased(self))
    }

    fn vk(self) -> u32 {
        self.settings as u32 & 0xffff
    }

    pub fn is_solo_hold(self) -> bool {
        matches!(self.vk(), VK_RIGHT_SHIFT | VK_CAPS_LOCK) || self.is_f24_hold()
    }

    pub fn is_delayed_hold(self) -> bool {
        self.is_solo_hold() || self.vk() == VK_RIGHT_ALT
    }

    fn is_f24_hold(self) -> bool {
        self.settings as u32 == (VK_F24 | HOLD_TO_TALK)
    }

    fn needs_left_ctrl(self) -> bool {
        (self.settings >> 16) as u8 == MOD_CTRL
    }

    #[cfg(test)]
    pub(crate) fn fixture() -> Self {
        Self {
            settings: HOTKEY.load(Ordering::SeqCst),
            id: NEXT_PRESS_ID.fetch_add(1, Ordering::Relaxed),
            down_at: 0,
        }
    }
}

#[derive(Clone, Copy)]
enum HotkeyDown {
    PassedThrough,
    Captured(Option<HotkeyPress>),
}

#[derive(Clone, Copy)]
enum ModifierHold {
    Waiting(HotkeyPress, usize),
    Recording(HotkeyPress),
}

type KeyStates = [Cell<Option<HotkeyDown>>; 256];

pub const MIRROR_IDLE: u8 = 0;
pub const MIRROR_RECORDING: u8 = 1;
pub const MIRROR_RECOGNIZING: u8 = 2;
pub const MIRROR_FORMATTING: u8 = 3;

static SENDER: OnceLock<Sender<KeyEvent>> = OnceLock::new();
static RESIDENT_WINDOW: AtomicIsize = AtomicIsize::new(0);
static MIRROR: AtomicU8 = AtomicU8::new(MIRROR_IDLE);
static PENDING_KEYS: AtomicU32 = AtomicU32::new(0);
const HOLD_TO_TALK: u32 = 1 << 24;
// 上位32ビットは設定の世代。同じ設定に戻しても、変更前の押下を確定に使わない。
static HOTKEY: AtomicU64 = AtomicU64::new(0x77);
static NEXT_PRESS_ID: AtomicU64 = AtomicU64::new(0);
static CAPS_CAPTURED: AtomicBool = AtomicBool::new(false);
static F24_HOLD_CAPTURED: AtomicBool = AtomicBool::new(false);

pub(crate) fn dedicated_key_held() -> bool {
    CAPS_CAPTURED.load(Ordering::Acquire) || F24_HOLD_CAPTURED.load(Ordering::Acquire)
}
thread_local! {
    static HOTKEY_KEYS: KeyStates = const { [const { Cell::new(None) }; 256] };
    static MODIFIER_HOLD: Cell<Option<ModifierHold>> = const { Cell::new(None) };
    static HOLD_MOUSE: Cell<Option<HHOOK>> = const { Cell::new(None) };
}
// A held Enter produces repeated WM_KEYDOWN messages. Only its first physical
// press may advance Recording -> Recognizing or request raw text.
static ENTER_HELD: AtomicBool = AtomicBool::new(false);
static ENTER_CAPTURED: AtomicBool = AtomicBool::new(false);
static ESC_HELD: AtomicBool = AtomicBool::new(false);
static ESC_CAPTURED: AtomicBool = AtomicBool::new(false);
static PUMP: Mutex<Option<(u32, std::thread::JoinHandle<()>)>> = Mutex::new(None);

/// キーの通知を待ちループに知らせる。待機中はスリープでなくメッセージ待ちで
/// 起きるため、通知にはウィンドウメッセージを使う
pub fn wake_resident() {
    use windows::Win32::UI::WindowsAndMessaging::PostMessageW;
    let hwnd = windows::Win32::Foundation::HWND(
        RESIDENT_WINDOW.load(Ordering::Acquire) as *mut std::ffi::c_void
    );
    if !hwnd.0.is_null() {
        unsafe {
            let _ = PostMessageW(hwnd, crate::overlay::WM_WAKE, WPARAM(0), LPARAM(0));
        }
    }
}

/// Returns (swallow, send_event). Also captures the matching key-up even if
/// the app state changes while the key is held.
fn capture_press(
    held: &AtomicBool,
    captured: &AtomicBool,
    is_down: bool,
    active: bool,
) -> (bool, bool) {
    if is_down {
        if held.swap(true, Ordering::SeqCst) {
            return (captured.load(Ordering::SeqCst), false);
        }
        captured.store(active, Ordering::SeqCst);
        (active, active)
    } else {
        held.store(false, Ordering::SeqCst);
        (captured.swap(false, Ordering::SeqCst), false)
    }
}

pub fn set_mirror(state: u8) {
    MIRROR.store(state, Ordering::SeqCst);
}

pub fn acknowledge_hotkey() {
    let _ = PENDING_KEYS.try_update(Ordering::SeqCst, Ordering::SeqCst, |n| {
        Some(n.saturating_sub(1))
    });
}

pub(crate) fn preview_blocked() -> bool {
    mirror() != MIRROR_IDLE || PENDING_KEYS.load(Ordering::SeqCst) > 0
}

pub fn mirror() -> u8 {
    MIRROR.load(Ordering::SeqCst)
}

pub fn set_hotkey(hotkey: Option<Hotkey>, hold_to_talk: bool) {
    let _ = HOTKEY.try_update(Ordering::SeqCst, Ordering::SeqCst, |current| {
        let key = hotkey.map_or(current as u32 & 0x00ff_ffff, |h| {
            h.vk | (u32::from(h.mods) << 16)
        });
        let settings = key | if hold_to_talk { HOLD_TO_TALK } else { 0 };
        (settings != current as u32)
            .then_some((current & !u64::from(u32::MAX)).wrapping_add(1 << 32) | u64::from(settings))
    });
}

pub fn install(sender: Sender<KeyEvent>, hotkey: Hotkey, hold_to_talk: bool) -> Result<(), String> {
    SENDER
        .set(sender)
        .map_err(|_| "キーフックは既に初期化されています".to_string())?;
    set_hotkey(Some(hotkey), hold_to_talk);
    RESIDENT_WINDOW.store(crate::overlay::hwnd().0 as isize, Ordering::Release);
    let (ready, result) = channel();
    let thread = std::thread::Builder::new()
        .name("keyboard-hook".into())
        .spawn(move || unsafe {
            // 最初にメッセージキューを作り、終了通知を受け取れる状態で知らせる。
            let mut message = MSG::default();
            let _ = PeekMessageW(&mut message, None, 0, 0, PM_NOREMOVE);
            let id = windows::Win32::System::Threading::GetCurrentThreadId();
            match SetWindowsHookExW(WH_KEYBOARD_LL, Some(hook_proc), None, 0) {
                Ok(hook) => {
                    if ready.send(Ok(id)).is_ok() {
                        while GetMessageW(&mut message, None, 0, 0).0 > 0 {
                            if message.message == WM_TIMER {
                                start_modifier_hold(message.wParam.0, message.time);
                                continue;
                            }
                            DispatchMessageW(&message);
                        }
                    }
                    clear_modifier_hold();
                    F24_HOLD_CAPTURED.store(false, Ordering::Release);
                    let _ = UnhookWindowsHookEx(hook);
                }
                Err(error) => {
                    let _ = ready.send(Err(format!("キーフックを設置できません: {error}")));
                }
            }
        })
        .map_err(|e| format!("キー入力の担当を起動できません: {e}"))?;
    let id = result
        .recv()
        .map_err(|_| "キー入力の担当が起動中に終了しました".to_string())??;
    *PUMP.lock().unwrap_or_else(|p| p.into_inner()) = Some((id, thread));
    Ok(())
}

pub fn uninstall() {
    if let Some((id, thread)) = PUMP.lock().unwrap_or_else(|p| p.into_inner()).take() {
        let sent = unsafe { PostThreadMessageW(id, WM_QUIT, WPARAM(0), LPARAM(0)) };
        if sent.is_ok() {
            let _ = thread.join();
        }
    }
}

unsafe fn current_mods() -> u8 {
    let down = |vk: i32| GetAsyncKeyState(vk) as u16 & 0x8000 != 0;
    let mut mods = 0;
    if down(0x11) {
        mods |= MOD_CTRL;
    }
    if down(0x12) {
        mods |= MOD_ALT;
    }
    if down(0x10) {
        mods |= MOD_SHIFT;
    }
    if down(0x5B) || down(0x5C) {
        mods |= MOD_WIN;
    }
    mods
}

/// Alt や Win を単独で離したとみなされるとメニューバーやスタートメニューが開くので、割り当てのないキーを挟んで打ち消す
unsafe fn send_mask_key() {
    let key = |flags| INPUT {
        r#type: INPUT_KEYBOARD,
        Anonymous: INPUT_0 {
            ki: KEYBDINPUT {
                wVk: VIRTUAL_KEY(0xE8),
                dwFlags: flags,
                ..Default::default()
            },
        },
    };
    let inputs = [key(Default::default()), key(KEYEVENTF_KEYUP)];
    SendInput(&inputs, std::mem::size_of::<INPUT>() as i32);
}

fn notify_start(press: Option<HotkeyPress>) -> bool {
    let Some(sender) = SENDER.get() else {
        return false;
    };
    // 本体が開始を処理する前の Enter/Esc も同じ録音の操作として捕捉する。
    PENDING_KEYS.fetch_add(1, Ordering::SeqCst);
    if sender.send(KeyEvent::Hotkey(press)).is_err() {
        acknowledge_hotkey();
        return false;
    }
    wake_resident();
    true
}

fn notify_key_event(event: KeyEvent) {
    if let Some(sender) = SENDER.get() {
        let _ = sender.send(event);
    }
    wake_resident();
}

fn clear_modifier_hold() {
    if let Some(ModifierHold::Waiting(_, timer)) = MODIFIER_HOLD.take() {
        unsafe {
            let _ = KillTimer(None, timer);
        }
    }
    if let Some(hook) = HOLD_MOUSE.take() {
        unsafe {
            let _ = UnhookWindowsHookEx(hook);
        }
    }
}

fn interrupts_solo_hold(message: u32) -> bool {
    matches!(
        message,
        WM_LBUTTONDOWN
            | WM_RBUTTONDOWN
            | WM_MBUTTONDOWN
            | WM_XBUTTONDOWN
            | WM_MOUSEWHEEL
            | WM_MOUSEHWHEEL
    )
}

unsafe extern "system" fn hold_mouse_proc(code: i32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
    if code == HC_ACTION as i32 && interrupts_solo_hold(wparam.0 as u32) {
        let hold = MODIFIER_HOLD.get();
        clear_modifier_hold();
        if let Some(ModifierHold::Recording(press)) = hold {
            notify_key_event(KeyEvent::HotkeyInterrupted(press.id()));
        }
    }
    CallNextHookEx(None, code, wparam, lparam)
}

fn arm_modifier_hold(press: HotkeyPress, keys: &KeyStates) -> bool {
    let chord = press.needs_left_ctrl();
    if press.is_solo_hold()
        && keys.iter().enumerate().any(|(vk, key)| {
            vk != press.vk() as usize
                && key.get().is_some()
                && unsafe { GetAsyncKeyState(vk as i32) } < 0
        })
    {
        return false;
    }
    if chord
        && (keys[VK_LEFT_CTRL as usize].get().is_none()
            || keys[VK_RIGHT_CTRL as usize].get().is_some())
    {
        return false;
    }
    if MODIFIER_HOLD.get().is_none() {
        if matches!(press.vk(), VK_RIGHT_SHIFT | VK_CAPS_LOCK) {
            if [0x01, 0x02, 0x04, 0x05, 0x06]
                .into_iter()
                .any(|button| unsafe { GetAsyncKeyState(button) } < 0)
            {
                return false;
            }
            let Ok(mouse) =
                (unsafe { SetWindowsHookExW(WH_MOUSE_LL, Some(hold_mouse_proc), None, 0) })
            else {
                return false;
            };
            HOLD_MOUSE.set(Some(mouse));
        }
        return schedule_hold(press, HOLD_MS) && chord;
    }
    chord
}

fn schedule_hold(press: HotkeyPress, delay: u32) -> bool {
    let timer = unsafe { SetTimer(None, 0, delay, None) };
    if timer == 0 {
        clear_modifier_hold();
        return false;
    }
    MODIFIER_HOLD.set(Some(ModifierHold::Waiting(press, timer)));
    true
}

fn remaining_hold_ms(down_at: u32, now: u32) -> u32 {
    HOLD_MS.saturating_sub(now.wrapping_sub(down_at))
}

fn start_modifier_hold(timer: usize, now: u32) {
    let Some(ModifierHold::Waiting(press, expected)) = MODIFIER_HOLD.get() else {
        return;
    };
    if timer != expected {
        return;
    }
    unsafe {
        let _ = KillTimer(None, timer);
    }
    MODIFIER_HOLD.set(None);
    let remaining = remaining_hold_ms(press.down_at, now);
    if remaining > 0 {
        schedule_hold(press, remaining);
        return;
    }
    let expected_mods = match press.vk() {
        VK_CAPS_LOCK | VK_F24 => 0,
        VK_RIGHT_SHIFT => MOD_SHIFT,
        _ if press.needs_left_ctrl() => MOD_CTRL,
        _ => MOD_ALT,
    };
    if !press.is_current()
        || (preview_blocked() && !press.is_solo_hold())
        || unsafe { current_mods() } != expected_mods
        || !notify_start(Some(press))
    {
        clear_modifier_hold();
        return;
    }
    MODIFIER_HOLD.set(Some(ModifierHold::Recording(press)));
    if press.vk() == VK_RIGHT_ALT && !press.needs_left_ctrl() {
        unsafe { send_mask_key() };
    }
}

fn update_modifier_hold(vk: u32, is_down: bool, keys: &KeyStates) {
    match MODIFIER_HOLD.get() {
        Some(ModifierHold::Waiting(press, _)) => {
            if press.is_f24_hold() && vk == VK_ENTER {
                return;
            }
            let member = vk == press.vk() || (vk == VK_LEFT_CTRL && press.needs_left_ctrl());
            if is_down != member {
                clear_modifier_hold();
            }
        }
        Some(ModifierHold::Recording(press))
            if press.is_solo_hold() && is_down && vk != press.vk() =>
        {
            if press.is_f24_hold() && vk == VK_ENTER {
                return;
            }
            clear_modifier_hold();
            if vk != VK_ESC {
                notify_key_event(KeyEvent::HotkeyInterrupted(press.id()));
            }
        }
        Some(ModifierHold::Recording(press)) if !is_down => {
            let finished = if press.needs_left_ctrl() {
                match vk {
                    VK_LEFT_CTRL => keys[VK_RIGHT_ALT as usize].get().is_none(),
                    VK_RIGHT_ALT => keys[VK_LEFT_CTRL as usize].get().is_none(),
                    _ => false,
                }
            } else {
                vk == press.vk()
            };
            if finished {
                clear_modifier_hold();
                notify_key_event(KeyEvent::HotkeyReleased(press));
            }
        }
        _ => {}
    }
}

fn capture_hotkey(vk: u32, is_down: bool, timestamp: u32) -> bool {
    HOTKEY_KEYS.with(|keys| {
        let Some(key) = keys.get(vk as usize) else {
            return false;
        };
        if !is_down {
            match vk {
                VK_CAPS_LOCK => CAPS_CAPTURED.store(false, Ordering::Release),
                VK_F24 => F24_HOLD_CAPTURED.store(false, Ordering::Release),
                _ => {}
            }
        }
        update_modifier_hold(vk, is_down, keys);
        if !is_down {
            let Some(HotkeyDown::Captured(press)) = key.take() else {
                return false;
            };
            if let Some(event) = press.and_then(|press| press.release(timestamp)) {
                notify_key_event(event);
            }
            return true;
        }
        if let Some(previous) = key.get() {
            return matches!(previous, HotkeyDown::Captured(_));
        }
        key.set(Some(HotkeyDown::PassedThrough));
        let settings = HOTKEY.load(Ordering::SeqCst);
        let packed = settings as u32;
        let mods = (packed >> 16) as u8;
        if vk != packed & 0xffff || unsafe { current_mods() } != mods {
            return false;
        }
        let new_press = || HotkeyPress {
            settings,
            id: NEXT_PRESS_ID.fetch_add(1, Ordering::Relaxed),
            down_at: timestamp,
        };
        if packed == (VK_F24 | HOLD_TO_TALK) {
            F24_HOLD_CAPTURED.store(true, Ordering::Release);
            arm_modifier_hold(new_press(), keys);
            key.set(Some(HotkeyDown::Captured(None)));
            return true;
        }
        if matches!(vk, VK_RIGHT_ALT | VK_RIGHT_SHIFT | VK_CAPS_LOCK) {
            // Lock state changes on the first down. Consume even taps and repeats.
            if vk == VK_CAPS_LOCK {
                CAPS_CAPTURED.store(true, Ordering::Release);
            }
            let capture = arm_modifier_hold(new_press(), keys) || vk == VK_CAPS_LOCK;
            if capture {
                key.set(Some(HotkeyDown::Captured(None)));
            }
            return capture;
        }
        let press = (packed & HOLD_TO_TALK != 0).then(new_press);
        if !notify_start(press) {
            return false;
        }
        key.set(Some(HotkeyDown::Captured(press)));
        if mods & (MOD_ALT | MOD_WIN) != 0 {
            unsafe { send_mask_key() };
        }
        true
    })
}

fn physical_key(vk: u32, scan: u32) -> u32 {
    if scan == 0x3a && vk == u32::from(VK_DBE_ALPHANUMERIC.0) {
        VK_CAPS_LOCK
    } else {
        vk
    }
}

unsafe extern "system" fn hook_proc(code: i32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
    if code != HC_ACTION as i32 {
        return CallNextHookEx(None, code, wparam, lparam);
    }
    let kb = &*(lparam.0 as *const KBDLLHOOKSTRUCT);
    {
        let vk = physical_key(kb.vkCode, kb.scanCode);
        let msg = wparam.0 as u32;
        let is_down = msg == WM_KEYDOWN || msg == WM_SYSKEYDOWN;
        let is_up = msg == WM_KEYUP || msg == WM_SYSKEYUP;
        if is_down || is_up {
            if capture_hotkey(vk, is_down, kb.time) {
                return LRESULT(1);
            }
            let active = mirror() != MIRROR_IDLE || PENDING_KEYS.load(Ordering::SeqCst) > 0;
            let f24_held = F24_HOLD_CAPTURED.load(Ordering::Acquire);
            if vk == VK_ENTER {
                let trigger = HOTKEY.load(Ordering::SeqCst) as u32 & 0xffff;
                let typing = matches!(trigger, VK_RIGHT_SHIFT | VK_CAPS_LOCK)
                    && HOTKEY_KEYS.with(|keys| keys[trigger as usize].get().is_some());
                let (swallow, send) = capture_press(
                    &ENTER_HELD,
                    &ENTER_CAPTURED,
                    is_down,
                    f24_held || (active && !typing),
                );
                if send && !f24_held {
                    if let Some(sender) = SENDER.get() {
                        let _ = sender.send(KeyEvent::Enter);
                    }
                    wake_resident();
                }
                if swallow {
                    return LRESULT(1);
                }
                return CallNextHookEx(None, code, wparam, lparam);
            }
            if vk == VK_ESC {
                let (swallow, send) =
                    capture_press(&ESC_HELD, &ESC_CAPTURED, is_down, f24_held || active);
                if send && active {
                    if let Some(sender) = SENDER.get() {
                        let _ = sender.send(KeyEvent::Esc);
                    }
                    wake_resident();
                }
                if swallow {
                    return LRESULT(1);
                }
            }
        }
    }
    CallNextHookEx(None, code, wparam, lparam)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn jis_alphanumeric_only_counts_as_caps_on_the_physical_caps_key() {
        assert_eq!(physical_key(0x14, 0x3a), VK_CAPS_LOCK);
        assert_eq!(physical_key(0xf0, 0x3a), VK_CAPS_LOCK);
        assert_eq!(physical_key(0xf0, 0), 0xf0);
        assert_eq!(physical_key(VK_LEFT_CTRL, 0x3a), VK_LEFT_CTRL);
    }

    #[test]
    fn clicks_and_scrolling_cancel_solo_holds_but_pointer_motion_does_not() {
        use windows::Win32::UI::WindowsAndMessaging::{WM_LBUTTONUP, WM_MOUSEMOVE};
        for message in [
            WM_LBUTTONDOWN,
            WM_RBUTTONDOWN,
            WM_MBUTTONDOWN,
            WM_XBUTTONDOWN,
            WM_MOUSEWHEEL,
            WM_MOUSEHWHEEL,
        ] {
            assert!(interrupts_solo_hold(message));
        }
        assert!(!interrupts_solo_hold(WM_MOUSEMOVE));
        assert!(!interrupts_solo_hold(WM_LBUTTONUP));
    }

    #[test]
    fn early_hold_timer_waits_only_for_the_remaining_milliseconds() {
        let down = u32::MAX - 100;
        assert_eq!(remaining_hold_ms(down, 134), 15);
        assert_eq!(remaining_hold_ms(down, 148), 1);
        assert_eq!(remaining_hold_ms(down, 149), 0);
        assert_eq!(remaining_hold_ms(down, 150), 0);
    }

    #[test]
    fn f24_release_before_the_timer_cancels_the_wait() {
        let press = HotkeyPress {
            settings: u64::from(HOLD_TO_TALK | VK_F24),
            ..HotkeyPress::fixture()
        };
        assert!(schedule_hold(press, HOLD_MS));
        let Some(ModifierHold::Waiting(_, timer)) = MODIFIER_HOLD.get() else {
            panic!("hold not armed");
        };
        start_modifier_hold(timer, HOLD_MS - 1);
        assert!(matches!(
            MODIFIER_HOLD.get(),
            Some(ModifierHold::Waiting(..))
        ));
        HOTKEY_KEYS.with(|keys| update_modifier_hold(VK_F24, false, keys));
        assert!(MODIFIER_HOLD.get().is_none());
    }

    #[test]
    fn hotkey_release_uses_the_250_ms_boundary_across_timestamp_wrap() {
        let press = HotkeyPress {
            settings: u64::from(HOLD_TO_TALK | 0x77),
            id: 0,
            down_at: u32::MAX - 100,
        };
        assert_eq!(press.release(148), None);
        assert_eq!(press.release(149), Some(KeyEvent::HotkeyReleased(press)));
    }

    #[test]
    fn enter_repeat_never_issues_second_event_after_state_transition() {
        let held = AtomicBool::new(false);
        let captured = AtomicBool::new(false);
        assert_eq!(capture_press(&held, &captured, true, true), (true, true));
        assert_eq!(capture_press(&held, &captured, true, true), (true, false));
        assert_eq!(capture_press(&held, &captured, true, false), (true, false));
        assert_eq!(capture_press(&held, &captured, false, false), (true, false));
        assert_eq!(capture_press(&held, &captured, true, true), (true, true));
    }

    #[test]
    fn enter_pressed_in_idle_does_not_become_capture_on_repeat() {
        let held = AtomicBool::new(false);
        let captured = AtomicBool::new(false);
        assert_eq!(capture_press(&held, &captured, true, false), (false, false));
        assert_eq!(capture_press(&held, &captured, true, true), (false, false));
        assert_eq!(capture_press(&held, &captured, false, true), (false, false));
        assert_eq!(capture_press(&held, &captured, true, true), (true, true));
        assert_eq!(capture_press(&held, &captured, false, false), (true, false));
    }
}
