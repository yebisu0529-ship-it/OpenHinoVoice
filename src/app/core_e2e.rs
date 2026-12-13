use super::*;
use std::ffi::c_void;
use std::os::windows::process::CommandExt;
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use windows::core::w;
use windows::Win32::Foundation::{HINSTANCE, HWND, LPARAM, WPARAM};
use windows::Win32::System::LibraryLoader::GetModuleHandleW;
use windows::Win32::System::Threading::GetCurrentThreadId;
use windows::Win32::UI::Input::KeyboardAndMouse::{
    SendInput, SetFocus, INPUT, INPUT_0, INPUT_KEYBOARD, INPUT_MOUSE, KEYBDINPUT,
    KEYEVENTF_EXTENDEDKEY, KEYEVENTF_KEYUP, KEYEVENTF_SCANCODE, MOUSEEVENTF_WHEEL, MOUSEINPUT,
    VIRTUAL_KEY,
};
use windows::Win32::UI::WindowsAndMessaging::{
    CreateWindowExW, DestroyWindow, DispatchMessageW, GetForegroundWindow, GetMessageW,
    GetWindowThreadProcessId, PostThreadMessageW, SendMessageTimeoutW, SendMessageW,
    SetForegroundWindow, TranslateMessage, MSG, SMTO_ABORTIFHUNG, WINDOW_EX_STYLE, WINDOW_STYLE,
    WM_GETTEXT, WM_QUIT, WS_CHILD, WS_EX_LAYERED, WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW,
    WS_EX_TOPMOST, WS_EX_TRANSPARENT, WS_OVERLAPPEDWINDOW, WS_POPUP, WS_VISIBLE,
};

#[link(name = "user32")]
extern "system" {
    fn OpenInputDesktop(flags: u32, inherit: i32, access: u32) -> *mut c_void;
    fn GetThreadDesktop(thread: u32) -> *mut c_void;
    fn GetProcessWindowStation() -> *mut c_void;
    fn GetUserObjectInformationW(
        object: *mut c_void,
        index: i32,
        value: *mut c_void,
        bytes: u32,
        needed: *mut u32,
    ) -> i32;
    fn CloseDesktop(desktop: *mut c_void) -> i32;
    fn OpenClipboard(owner: *mut c_void) -> i32;
    fn CloseClipboard() -> i32;
    fn GetClipboardData(format: u32) -> *mut c_void;
}

#[link(name = "kernel32")]
extern "system" {
    fn GlobalLock(memory: *mut c_void) -> *mut c_void;
    fn GlobalUnlock(memory: *mut c_void) -> i32;
    fn GlobalSize(memory: *mut c_void) -> usize;
}

fn object_name(object: *mut c_void) -> String {
    let mut value = [0u16; 256];
    let mut needed = 0;
    assert_ne!(
        unsafe {
            GetUserObjectInformationW(
                object,
                2,
                value.as_mut_ptr().cast(),
                std::mem::size_of_val(&value) as u32,
                &mut needed,
            )
        },
        0
    );
    String::from_utf16_lossy(&value[..value.iter().position(|&ch| ch == 0).unwrap()])
}

fn require_hosted_input_desktop() {
    assert_eq!(std::env::var("GITHUB_ACTIONS").as_deref(), Ok("true"));
    assert_eq!(
        std::env::var("RUNNER_ENVIRONMENT").as_deref(),
        Ok("github-hosted")
    );
    assert_eq!(std::env::var("RUNNER_OS").as_deref(), Ok("Windows"));
    assert!(config::is_test_sandbox());
    unsafe {
        assert_eq!(object_name(GetProcessWindowStation()), "WinSta0");
        let input = OpenInputDesktop(0, 0, 1);
        assert!(!input.is_null(), "The CI input desktop must be available");
        let input_name = object_name(input);
        assert_ne!(CloseDesktop(input), 0);
        assert_eq!(input_name, "Default");
        assert_eq!(
            object_name(GetThreadDesktop(GetCurrentThreadId())),
            input_name
        );
    }
}

struct OwnerWindow(HWND);
impl OwnerWindow {
    fn new() -> Self {
        unsafe {
            Self(
                CreateWindowExW(
                    WS_EX_LAYERED
                        | WS_EX_TOPMOST
                        | WS_EX_NOACTIVATE
                        | WS_EX_TOOLWINDOW
                        | WS_EX_TRANSPARENT,
                    w!("STATIC"),
                    w!("OpenHinoVoice core test owner"),
                    WS_POPUP,
                    0,
                    0,
                    1,
                    1,
                    None,
                    None,
                    HINSTANCE(GetModuleHandleW(None).unwrap().0),
                    None,
                )
                .unwrap(),
            )
        }
    }
}
impl Drop for OwnerWindow {
    fn drop(&mut self) {
        let _ = unsafe { DestroyWindow(self.0) };
    }
}

#[derive(serde::Serialize, serde::Deserialize)]
struct EditReady {
    pid: u32,
    thread_id: u32,
    top: isize,
    edit: isize,
}

struct EditTarget {
    top: HWND,
    edit: HWND,
    thread_id: u32,
    child: Child,
}
impl EditTarget {
    fn new() -> Self {
        let directory = PathBuf::from(std::env::var_os("APPDATA").unwrap())
            .join(format!("core-edit-target-{}", std::process::id()));
        std::fs::create_dir(&directory).unwrap();
        let ready_path = directory.join("ready.json");
        let log = std::fs::File::create(directory.join("child.log")).unwrap();
        let child = Command::new(std::env::current_exe().unwrap())
            .args([
                "--exact",
                "app::core_e2e::edit_target_fixture",
                "--ignored",
                "--nocapture",
                "--test-threads=1",
            ])
            .env("OHV_CORE_EDIT_READY", &ready_path)
            .stdin(Stdio::null())
            .stdout(Stdio::from(log.try_clone().unwrap()))
            .stderr(Stdio::from(log))
            .creation_flags(0x0800_0000)
            .spawn()
            .unwrap();
        let mut target = Self {
            top: HWND::default(),
            edit: HWND::default(),
            thread_id: 0,
            child,
        };
        assert_ne!(target.child.id(), std::process::id());
        let deadline = Instant::now() + Duration::from_secs(10);
        let ready: EditReady = loop {
            if let Some(status) = target.child.try_wait().unwrap() {
                panic!(
                    "EDIT fixture exited before readiness: {status}; {}",
                    std::fs::read_to_string(directory.join("child.log")).unwrap_or_default()
                );
            }
            match std::fs::read(&ready_path) {
                Ok(bytes) => break serde_json::from_slice(&bytes).unwrap(),
                Err(error) if error.kind() == std::io::ErrorKind::NotFound => {}
                Err(error) => panic!("Cannot read EDIT readiness: {error}"),
            }
            assert!(
                Instant::now() < deadline,
                "EDIT fixture readiness timed out"
            );
            std::thread::sleep(Duration::from_millis(5));
        };
        assert_eq!(ready.pid, target.child.id());
        target.top = HWND(ready.top as *mut c_void);
        target.edit = HWND(ready.edit as *mut c_void);
        target.thread_id = ready.thread_id;
        for window in [target.top, target.edit] {
            let mut actual_pid = 0;
            let actual_thread = unsafe { GetWindowThreadProcessId(window, Some(&mut actual_pid)) };
            assert_eq!(actual_pid, target.child.id());
            assert_eq!(actual_thread, ready.thread_id);
        }
        assert_eq!(unsafe { GetForegroundWindow() }, target.top);
        println!(
            "core_e2e: target PID {} differs from app PID {}",
            target.child.id(),
            std::process::id()
        );
        target
    }

    fn text(&self) -> String {
        let mut text = [0u16; 4096];
        let mut length = 0usize;
        let result = unsafe {
            SendMessageTimeoutW(
                self.edit,
                WM_GETTEXT,
                WPARAM(text.len()),
                LPARAM(text.as_mut_ptr() as isize),
                SMTO_ABORTIFHUNG,
                1000,
                Some(&mut length),
            )
        };
        assert_ne!(result.0, 0, "Owned EDIT must answer WM_GETTEXT");
        assert!(length < text.len());
        String::from_utf16(&text[..length]).unwrap()
    }

    fn close(&mut self) -> Result<(), String> {
        if let Some(status) = self.child.try_wait().map_err(|error| error.to_string())? {
            return if status.success() {
                Ok(())
            } else {
                Err(format!("EDIT fixture exited: {status}"))
            };
        }
        if self.thread_id == 0 {
            return Err("EDIT fixture did not provide a message-loop thread".into());
        }
        let mut actual_pid = 0;
        let actual_thread = unsafe { GetWindowThreadProcessId(self.top, Some(&mut actual_pid)) };
        if actual_pid != self.child.id() || actual_thread != self.thread_id {
            return Err("EDIT fixture window identity changed before shutdown".into());
        }
        unsafe { PostThreadMessageW(self.thread_id, WM_QUIT, WPARAM(0), LPARAM(0)) }
            .map_err(|error| error.to_string())?;
        let deadline = Instant::now() + Duration::from_secs(5);
        loop {
            if let Some(status) = self.child.try_wait().map_err(|error| error.to_string())? {
                return if status.success() {
                    Ok(())
                } else {
                    Err(format!("EDIT fixture exited: {status}"))
                };
            }
            if Instant::now() >= deadline {
                return Err("EDIT fixture failed to exit before its deadline".into());
            }
            std::thread::sleep(Duration::from_millis(5));
        }
    }
}
impl Drop for EditTarget {
    fn drop(&mut self) {
        if let Err(error) = self.close() {
            eprintln!("{error}; cleaning up only the owned fixture process");
            let _ = self.child.kill();
            let _ = self.child.wait();
        }
    }
}

#[test]
#[ignore = "child fixture launched only by the mandatory core E2E test"]
fn edit_target_fixture() {
    require_hosted_input_desktop();
    let ready_path = PathBuf::from(std::env::var_os("OHV_CORE_EDIT_READY").unwrap());
    let app_data = PathBuf::from(std::env::var_os("APPDATA").unwrap());
    assert!(ready_path.is_absolute());
    assert!(ready_path
        .parent()
        .unwrap()
        .canonicalize()
        .unwrap()
        .starts_with(app_data.canonicalize().unwrap()));
    assert!(!ready_path.exists());
    unsafe {
        let instance = HINSTANCE(GetModuleHandleW(None).unwrap().0);
        let top = OwnerWindow(
            CreateWindowExW(
                WINDOW_EX_STYLE::default(),
                w!("STATIC"),
                w!("OpenHinoVoice CI input target"),
                WS_OVERLAPPEDWINDOW | WS_VISIBLE,
                100,
                100,
                640,
                240,
                None,
                None,
                instance,
                None,
            )
            .unwrap(),
        );
        let edit = CreateWindowExW(
            WINDOW_EX_STYLE::default(),
            w!("EDIT"),
            w!("前置き:"),
            WS_CHILD | WS_VISIBLE | WINDOW_STYLE(0x0004 | 0x0040 | 0x0080),
            8,
            8,
            600,
            180,
            top.0,
            None,
            instance,
            None,
        )
        .unwrap();
        assert!(SetForegroundWindow(top.0).as_bool());
        let _ = SetFocus(edit);
        let caret = "前置き:".encode_utf16().count();
        SendMessageW(edit, 0x00B1, WPARAM(caret), LPARAM(caret as isize));
        let ready = EditReady {
            pid: std::process::id(),
            thread_id: GetCurrentThreadId(),
            top: top.0 .0 as isize,
            edit: edit.0 as isize,
        };
        let pending = ready_path.with_extension("tmp");
        std::fs::write(&pending, serde_json::to_vec(&ready).unwrap()).unwrap();
        std::fs::rename(pending, ready_path).unwrap();
        let mut message = MSG::default();
        loop {
            let result = GetMessageW(&mut message, None, 0, 0).0;
            assert_ne!(result, -1, "EDIT fixture message loop failed");
            if result == 0 {
                break;
            }
            let _ = TranslateMessage(&message);
            DispatchMessageW(&message);
        }
    }
}

struct InstalledHook;
impl Drop for InstalledHook {
    fn drop(&mut self) {
        hook::uninstall();
    }
}

struct RunningApp(App);
impl Drop for RunningApp {
    fn drop(&mut self) {
        self.0.paste_transaction.take();
        self.0.teardown_session();
        if let Some(kept) = self.0.kept_worker.take() {
            kept.worker.shutdown();
        }
    }
}

fn key_press(vk: u16) {
    send_key_events(vk, [false, true]);
}

fn wheel() {
    let input = INPUT {
        r#type: INPUT_MOUSE,
        Anonymous: INPUT_0 {
            mi: MOUSEINPUT {
                dwFlags: MOUSEEVENTF_WHEEL,
                mouseData: 120,
                ..Default::default()
            },
        },
    };
    assert_eq!(
        unsafe { SendInput(&[input], std::mem::size_of::<INPUT>() as i32) },
        1
    );
}

fn send_key_events<const N: usize>(vk: u16, key_up: [bool; N]) {
    let (virtual_key, scan, flags) = match vk {
        0x14 => (0, 0x3a, KEYEVENTF_SCANCODE),
        0x87 => (0, 0x76, KEYEVENTF_SCANCODE),
        0xA0 => (0, 0x2a, KEYEVENTF_SCANCODE),
        0xA1 => (0, 0x36, KEYEVENTF_SCANCODE),
        0xA3 | 0xA5 => (vk, 0, KEYEVENTF_EXTENDEDKEY),
        _ => (vk, 0, Default::default()),
    };
    let keys = key_up.map(|up| INPUT {
        r#type: INPUT_KEYBOARD,
        Anonymous: INPUT_0 {
            ki: KEYBDINPUT {
                wVk: VIRTUAL_KEY(virtual_key),
                wScan: scan,
                dwFlags: if up { flags | KEYEVENTF_KEYUP } else { flags },
                ..Default::default()
            },
        },
    });
    assert_eq!(
        unsafe { SendInput(&keys, std::mem::size_of::<INPUT>() as i32) },
        N as u32
    );
}

fn pump(app: &mut App, keys: &Receiver<hook::KeyEvent>) {
    assert!(!app.resident_iteration(keys), "Resident must remain active");
}

fn wait_for(
    app: &mut App,
    keys: &Receiver<hook::KeyEvent>,
    label: &str,
    ready: impl Fn(&App) -> bool,
) {
    let deadline = Instant::now() + Duration::from_secs(5);
    loop {
        pump(app, keys);
        if ready(app) {
            return;
        }
        assert!(
            Instant::now() < deadline,
            "Timed out waiting for {label}; state={:?}, recovery={}",
            app.state,
            app.recoveries.count()
        );
        std::thread::sleep(Duration::from_millis(1));
    }
}

fn clipboard_text(owner: HWND) -> String {
    unsafe {
        assert_ne!(OpenClipboard(owner.0), 0);
        let memory = GetClipboardData(13);
        if memory.is_null() {
            CloseClipboard();
            panic!("Clipboard must contain the seeded Unicode text");
        }
        let pointer = GlobalLock(memory) as *const u16;
        if pointer.is_null() {
            CloseClipboard();
            panic!("Clipboard Unicode data must be readable");
        }
        let bytes = GlobalSize(memory);
        let text = std::slice::from_raw_parts(pointer, bytes / 2);
        let length = text.iter().position(|&ch| ch == 0).unwrap();
        let value = String::from_utf16(&text[..length]).unwrap();
        GlobalUnlock(memory);
        CloseClipboard();
        value
    }
}

#[test]
#[ignore = "requires the dedicated GitHub-hosted input desktop; mandatory core CI step"]
fn record_enter_pastes_once_and_restores_clipboard() {
    require_hosted_input_desktop();
    let owner = OwnerWindow::new();
    let _owner_binding = overlay::test_owner(owner.0);
    let mut target = EditTarget::new();
    let (key_tx, key_rx) = channel();
    let hotkey = config::Hotkey { mods: 0, vk: 0x77 };
    hook::install(key_tx.clone(), hotkey, false).unwrap();
    let _hook = InstalledHook;
    let mut cfg = config::parse(config::EXAMPLE_TOML).unwrap();
    cfg.sounds = false;
    cfg.live_caption = false;
    cfg.partial_caption = false;
    cfg.edit_mode = false;
    cfg.recovery_history = false;
    cfg.keep_worker_minutes = 1;
    cfg.format.provider = "disabled".into();
    cfg.format.offline = false;
    cfg.format.save_history = false;
    cfg.format.usage_log = false;
    cfg.format.api_key.clear();
    cfg.format.openai_api_key.clear();
    let (terminals, lines) = channel();
    let (worker, sent) = asr::test_worker_with_recorder(lines);
    let key = WorkerKey::for_config(&cfg);
    let mut running = RunningApp(App::new(cfg));
    let app = &mut running.0;
    assert!(app.replay.is_none());
    app.kept_worker = Some(KeptWorker {
        worker,
        key,
        expires: Some(Instant::now() + Duration::from_secs(60)),
    });
    app.sync_mirror();
    let ctrl_alt = config::parse_hotkey("LCtrl+RAlt").unwrap();
    hook::set_hotkey(Some(ctrl_alt), true);
    let expect_idle = || {
        assert_eq!(
            key_rx.recv_timeout(Duration::from_millis(400)),
            Err(std::sync::mpsc::RecvTimeoutError::Timeout),
            "Unexpected activation during a tap or another shortcut"
        );
    };
    send_key_events(0xA2, [false]);
    key_press(0xA5);
    send_key_events(0xA2, [true]);
    expect_idle();
    send_key_events(0xA5, [false]);
    expect_idle();
    send_key_events(0xA2, [false]);
    expect_idle();
    send_key_events(0xA5, [true]);
    send_key_events(0xA2, [true]);
    send_key_events(0xA3, [false]);
    send_key_events(0xA5, [false]);
    expect_idle();
    send_key_events(0xA5, [true]);
    send_key_events(0xA3, [true]);
    send_key_events(0xA2, [false]);
    send_key_events(0xA5, [false]);
    key_press(0x78);
    expect_idle();
    send_key_events(0xA5, [true]);
    send_key_events(0xA2, [true]);
    println!(
        "core_e2e: short tap, Alt alone, Alt first, right Ctrl and interrupted chord stayed idle"
    );
    let right_shift = config::parse_hotkey("RShift").unwrap();
    hook::set_hotkey(Some(right_shift), true);
    key_press(0xA1);
    expect_idle();
    send_key_events(0xA1, [false]);
    wheel();
    expect_idle();
    send_key_events(0xA1, [true]);
    println!("core_e2e: right Shift+wheel stayed idle");
    send_key_events(0xA0, [false]);
    expect_idle();
    send_key_events(0xA0, [true]);
    send_key_events(0xA1, [false]);
    key_press(0x41);
    expect_idle();
    send_key_events(0xA1, [true]);
    let mut expected = String::from("前置き:A");
    assert_eq!(target.text(), expected);
    println!("core_e2e: short right Shift and held left Shift stayed idle, right Shift+A typed A");
    let caps_lock = config::parse_hotkey("Caps Lock").unwrap();
    hook::set_hotkey(Some(caps_lock), true);
    key_press(0x14);
    expect_idle();
    assert!(!hook::dedicated_key_held());
    key_press(0x43);
    expected.push('c');
    wait_for(app, &key_rx, "Caps Lock tap keeps lowercase typing", |_| {
        target.text() == expected
    });
    send_key_events(0x14, [false]);
    wheel();
    expect_idle();
    send_key_events(0x14, [true]);
    send_key_events(0xA1, [false]);
    expect_idle();
    send_key_events(0xA1, [true]);
    println!("core_e2e: Caps Lock tap preserved lowercase, wheel cancelled hold, right Shift stayed idle");
    let f24 = config::parse_hotkey("F24").unwrap();
    assert_eq!(f24.vk, config::VK_F24);
    let f24_vk = f24.vk as u16;
    hook::set_hotkey(Some(f24), true);
    let before_f24_tap = sent.lock().unwrap().len();
    let clipboard_before_f24_tap = "clipboard before F24 tap";
    paste::copy_text_to_clipboard(clipboard_before_f24_tap, owner.0).unwrap();
    key_press(f24_vk);
    expect_idle();
    assert_eq!(app.state, State::Idle);
    assert!(!hook::dedicated_key_held());
    assert_eq!(target.text(), expected);
    assert_eq!(clipboard_text(owner.0), clipboard_before_f24_tap);
    assert_eq!(sent.lock().unwrap().len(), before_f24_tap);
    println!("core_e2e: F24 tap produced no hook event and left EDIT and clipboard unchanged");
    for (index, text) in [
        "音声入力テスト😀",
        "次の文章",
        "長押しの文章",
        "設定変更後の文章",
        "右Altから離す",
        "左Ctrlから離す",
        "右Alt単独",
        "右Shift単独",
        "Caps Lockで確定",
        "F24長押しで確定",
    ]
    .into_iter()
    .enumerate()
    {
        let chord = matches!(index, 4 | 5);
        let delayed_hold = index >= 4;
        let f24_hold = index == 9;
        app.cfg.hold_to_talk = f24_hold || (index != 0 && !delayed_hold);
        let binding = if chord {
            ctrl_alt
        } else if index == 6 {
            config::parse_hotkey("RAlt").unwrap()
        } else if index == 7 {
            right_shift
        } else if index == 8 {
            caps_lock
        } else if f24_hold {
            f24
        } else {
            hotkey
        };
        hook::set_hotkey(Some(binding), app.cfg.hold_to_talk);
        let seeded_clipboard = format!("previous clipboard {index}");
        paste::copy_text_to_clipboard(&seeded_clipboard, owner.0).unwrap();
        assert_eq!(unsafe { GetForegroundWindow() }, target.top);
        let captured = paste::capture_target().unwrap();
        assert_eq!(captured.process_id(), target.child.id());
        assert_ne!(captured.process_id(), std::process::id());
        let samples = [vec![0.0; 3200], vec![0.3; 6400]].concat();
        app.fixture_recorder = Some(Recorder::fixture(16000, samples));
        let held = index != 1 && !delayed_hold;
        if delayed_hold {
            if chord {
                send_key_events(0xA2, [false]);
            }
            send_key_events(binding.vk as u16, [false]);
        } else if held {
            send_key_events(0x77, [false]);
        } else {
            key_press(0x77);
        }
        wait_for(app, &key_rx, "hotkey to start recording", |app| {
            app.state == State::Recording
        });
        assert_eq!(app.session.paste_target, Some(captured));
        assert!(app.session.recorder.is_some());
        if binding == caps_lock {
            assert!(hook::dedicated_key_held());
            send_key_events(0x14, [false, false]);
        }
        if f24_hold {
            assert!(hook::dedicated_key_held());
            send_key_events(f24_vk, [false, false]);
            send_key_events(0x0D, [false, false, true]);
            expect_idle();
            assert_eq!(target.text(), expected);
        }
        if index == 3 {
            hook::set_hotkey(Some(config::Hotkey { mods: 0, vk: 0x78 }), true);
            hook::set_hotkey(Some(hotkey), true);
        }
        if held {
            std::thread::sleep(Duration::from_millis(275));
            key_press(0x78);
        }
        let commit_started = Instant::now();
        if chord {
            let (first, second) = if index == 4 {
                (0xA5, 0xA2)
            } else {
                (0xA2, 0xA5)
            };
            send_key_events(first, [true]);
            pump(app, &key_rx);
            assert_eq!(app.state, State::Recording);
            send_key_events(second, [true]);
        } else if delayed_hold {
            send_key_events(binding.vk as u16, [true]);
        } else if held {
            send_key_events(0x77, [false, true]);
        }
        if !delayed_hold && index != 2 {
            key_press(0x0D);
        }
        wait_for(app, &key_rx, "commit to request recognition", |_| {
            sent.lock()
                .unwrap()
                .lines()
                .filter(|line| {
                    serde_json::from_str::<serde_json::Value>(line)
                        .is_ok_and(|v| v["type"] == "transcribe" && v["id"] == "s0")
                })
                .count()
                == index + 1
        });
        assert_eq!(
            app.state,
            State::Recognizing {
                raw_requested: false
            }
        );
        let request_elapsed = commit_started.elapsed();
        terminals
            .send(
                serde_json::json!({"type":"end", "id":"s0", "text":text, "stop":"complete"})
                    .to_string(),
            )
            .unwrap();
        wait_for(
            app,
            &key_rx,
            "recognized text to enter the paste transaction",
            |app| app.paste_transaction.is_some(),
        );
        expected.push_str(text);
        let deadline = Instant::now() + Duration::from_millis(200);
        while target.text() != expected {
            assert!(
                Instant::now() < deadline,
                "Native EDIT did not receive exactly one transcript: {:?}",
                target.text()
            );
            std::thread::yield_now();
        }
        if index == 2 {
            println!(
                "core_e2e synthetic audio and ASR, F8 release to request {} us, to observed EDIT text {} us",
                request_elapsed.as_micros(),
                commit_started.elapsed().as_micros()
            );
        } else if delayed_hold {
            println!(
                "core_e2e: {text}, release to observed EDIT text {} us",
                commit_started.elapsed().as_micros()
            );
        }
        let independent_copy = index == 1;
        if independent_copy {
            paste::copy_text_to_clipboard("newer independent copy", target.top).unwrap();
        }
        wait_for(app, &key_rx, "clipboard transaction completion", |app| {
            app.paste_transaction.is_none() && app.pending_paste.is_none()
        });
        assert_eq!(app.state, State::Idle);
        assert_eq!(app.recoveries.count(), 0);
        assert_eq!(
            target.text(),
            expected,
            "Commit must insert exactly one transcript without an extra keystroke"
        );
        assert_eq!(
            clipboard_text(owner.0),
            if independent_copy {
                "newer independent copy"
            } else {
                seeded_clipboard.as_str()
            }
        );
        println!(
            "core_e2e: cycle {} passed; actual EDIT text matched; clipboard {}",
            index + 1,
            if independent_copy {
                "preserved newer copy"
            } else {
                "restored"
            }
        );
        app.copy_last_text();
        assert_eq!(
            clipboard_text(owner.0),
            text,
            "Successful insertion must leave the latest transcript available without history"
        );
        assert_eq!(target.text(), expected, "Copying must not insert again");
        if f24_hold {
            println!("core_e2e: F24 release inserted exactly once after F24 and Enter repeats");
        }
    }
    assert!(!hook::dedicated_key_held());
    key_press(0x44);
    expected.push('d');
    wait_for(
        app,
        &key_rx,
        "held Caps Lock keeps lowercase typing",
        |_| target.text() == expected,
    );
    println!("core_e2e: Caps Lock repeats committed once and preserved lowercase");
    hook::set_hotkey(Some(right_shift), true);
    let original = clipboard_text(owner.0);
    let previous = "先に確定した文。";
    let following = "続けて録音した文。";
    let id = app.recoveries.reserve(false).unwrap();
    app.recoveries.update_raw(id, previous.into());
    app.session.recovery_id = Some(id);
    app.session.paste_target = Some(paste::capture_target().unwrap());
    app.set_state(State::Formatting {
        raw: previous.into(),
    });
    let generation = app.format_generation.start();
    let before_follow = sent.lock().unwrap().len();
    app.fixture_recorder = Some(Recorder::fixture(16000, vec![0.3; 9600]));
    send_key_events(0xA1, [false]);
    wait_for(
        app,
        &key_rx,
        "next hold during formatting",
        App::capturing_next,
    );
    wheel();
    wait_for(app, &key_rx, "mouse cancels only the next hold", |app| {
        app.next_hold.is_none()
    });
    send_key_events(0xA1, [true]);
    assert!(matches!(app.state, State::Formatting { .. }));
    assert_eq!(target.text(), expected);
    assert_eq!(sent.lock().unwrap().len(), before_follow);
    println!("core_e2e: wheel during the next hold kept the previous result intact");

    hook::set_hotkey(Some(f24), true);
    app.fixture_recorder = Some(Recorder::fixture(
        16000,
        [vec![0.0; 3200], vec![0.3; 6400]].concat(),
    ));
    send_key_events(f24_vk, [false]);
    wait_for(
        app,
        &key_rx,
        "next F24 capture during formatting",
        App::capturing_next,
    );
    app.receive_format(FormatOutcome::Done {
        generation,
        text: previous.into(),
        fallback_chunks: 0,
    });
    pump(app, &key_rx);
    assert!(app.pending_paste.is_some());
    assert!(app.paste_transaction.is_none());
    assert!(hook::dedicated_key_held());
    assert_eq!(target.text(), expected);
    assert_eq!(clipboard_text(owner.0), original);
    send_key_events(f24_vk, [true]);
    expected.push_str(previous);
    wait_for(
        app,
        &key_rx,
        "first insertion and next audio request",
        |app| {
            matches!(app.state, State::Recognizing { .. })
                && target.text() == expected
                && sent.lock().unwrap()[before_follow..].lines().any(|line| {
                    serde_json::from_str::<serde_json::Value>(line)
                        .is_ok_and(|v| v["type"] == "transcribe" && v["id"] == "s0")
                })
        },
    );
    assert!(app.next_hold.is_none());
    assert!(app.fixture_recorder.is_none());
    terminals
        .send(
            serde_json::json!({"type":"end", "id":"s0", "text":following, "stop":"complete"})
                .to_string(),
        )
        .unwrap();
    expected.push_str(following);
    wait_for(
        app,
        &key_rx,
        "two ordered inserts and clipboard restoration",
        |app| {
            app.state == State::Idle
                && app.pending_paste.is_none()
                && app.paste_transaction.is_none()
                && target.text() == expected
        },
    );
    assert_eq!(clipboard_text(owner.0), original);
    assert_eq!(app.recoveries.count(), 0);
    println!("core_e2e: F24 held the previous paste, then both dictations inserted in order");
    app.cfg.model = "core-e2e.safetensors".into();
    app.cfg.keep_worker_resident = true;
    let kept = app.kept_worker.as_mut().unwrap();
    kept.key = WorkerKey::for_config(&app.cfg);
    kept.expires = None;
    let warm_pid = kept.worker.process_id();
    app.tick_idle_worker(Instant::now() + Duration::from_secs(24 * 60 * 60));
    for cancellation in ["Escape", "hotkey settings change"] {
        app.fixture_recorder = Some(Recorder::fixture(16000, vec![0.3; 9600]));
        send_key_events(f24_vk, [false]);
        wait_for(app, &key_rx, "F24 recording before cancellation", |app| {
            app.state == State::Recording
        });
        let before_cancel = sent.lock().unwrap().len();
        if cancellation == "Escape" {
            key_press(0x1B);
            wait_for(app, &key_rx, "Escape to cancel F24", |app| {
                app.state == State::Idle
            });
        } else {
            hook::set_hotkey(Some(hotkey), true);
            hook::set_hotkey(Some(f24), true);
        }
        send_key_events(f24_vk, [true]);
        wait_for(app, &key_rx, "F24 release after cancellation", |app| {
            app.state == State::Idle && !hook::dedicated_key_held()
        });
        expect_idle();
        assert_eq!(target.text(), expected);
        assert_eq!(
            app.kept_worker.as_ref().unwrap().worker.process_id(),
            warm_pid
        );
        let requests = sent.lock().unwrap();
        assert!(!requests[before_cancel..].lines().any(|line| {
            serde_json::from_str::<serde_json::Value>(line).is_ok_and(|v| v["type"] == "transcribe")
        }));
        println!("core_e2e: F24 {cancellation} produced no recognition or EDIT insertion");
    }
    hook::set_hotkey(Some(right_shift), true);
    let before_typing = sent.lock().unwrap().len();
    app.fixture_recorder = Some(Recorder::fixture(16000, vec![0.3; 9600]));
    send_key_events(0xA1, [false]);
    wait_for(app, &key_rx, "right Shift hold", |app| {
        app.state == State::Recording
    });
    key_press(0x42);
    send_key_events(0xA1, [true]);
    expected.push('B');
    wait_for(app, &key_rx, "shifted letter to cancel recording", |app| {
        app.state == State::Idle && target.text() == expected
    });
    let new_requests = sent.lock().unwrap();
    assert!(!new_requests[before_typing..].lines().any(|line| {
        serde_json::from_str::<serde_json::Value>(line).is_ok_and(|v| v["type"] == "transcribe")
    }));
    drop(new_requests);
    assert_eq!(app.recoveries.count(), 0);
    println!("core_e2e: right Shift+B after recording began typed B without transcription");
    hook::set_hotkey(Some(hotkey), true);
    let text = "publication lock must not deliver this text";
    let seeded_clipboard = "original clipboard before publication lock";
    paste::copy_text_to_clipboard(seeded_clipboard, owner.0).unwrap();
    let held_reader = std::rc::Rc::new(std::cell::RefCell::new(None));
    let reader_slot = held_reader.clone();
    paste::after_next_clipboard_write_for_test(move || {
        *reader_slot.borrow_mut() = Some(paste::ClipboardReadLockForTest::acquire());
    });
    let id = app.recoveries.reserve(false).unwrap();
    app.recoveries.update_raw(id, text.into());
    app.session.recovery_id = Some(id);
    app.session.paste_target = Some(paste::capture_target().unwrap());
    assert!(app.execute(Action::Paste { text: text.into() }));
    wait_for(
        app,
        &key_rx,
        "failed delivery retains restoration ownership",
        |app| app.paste_transaction.is_some(),
    );
    assert!(app
        .paste_transaction
        .as_ref()
        .unwrap()
        .delivery_error()
        .is_some());
    assert_eq!(target.text(), expected, "Failed publication must not paste");
    assert_eq!(app.recoveries.first_text(), Some((id, text)));
    drop(held_reader.borrow_mut().take());
    wait_for(
        app,
        &key_rx,
        "original clipboard restored after reader release",
        |app| app.paste_transaction.is_none(),
    );
    assert_eq!(clipboard_text(owner.0), seeded_clipboard);
    assert_eq!(
        target.text(),
        expected,
        "Restoration must not retry delivery"
    );
    assert_eq!(app.recoveries.first_text(), Some((id, text)));
    app.copy_failed_text();
    assert_eq!(clipboard_text(owner.0), text);
    assert_eq!(app.recoveries.count(), 0);
    println!("core_e2e: blocked publication retained the original clipboard and recoverable text without insertion");

    for quit in [false, true] {
        let cancellation = if quit { "WM_QUIT" } else { "Esc" };
        let text = format!("must not paste before {cancellation}");
        let seeded_clipboard = format!("clipboard before {cancellation}");
        paste::copy_text_to_clipboard(&seeded_clipboard, owner.0).unwrap();
        let id = app.recoveries.reserve(false).unwrap();
        app.recoveries.update_raw(id, text.clone());
        app.session.recovery_id = Some(id);
        app.session.paste_target = Some(paste::capture_target().unwrap());
        assert!(app.execute(Action::Paste { text: text.clone() }));
        app.request_recording(|_| panic!("pending output must defer selection probing"));
        assert!(app.pending_paste.is_some());
        assert!(app.start_requested);
        app.fixture_recorder = Some(Recorder::fixture(16000, vec![0.0; 320]));
        if quit {
            unsafe { PostThreadMessageW(GetCurrentThreadId(), WM_QUIT, WPARAM(0), LPARAM(0)) }
                .unwrap();
        } else {
            app.sync_mirror();
            hook::set_hotkey(Some(f24), true);
            send_key_events(f24_vk, [false]);
            let wait_key = |pressed| {
                let until = Instant::now() + Duration::from_secs(2);
                while hook::dedicated_key_held() != pressed {
                    assert!(Instant::now() < until, "F24 input was not observed");
                    std::thread::sleep(Duration::from_millis(1));
                }
            };
            wait_key(true);
            let now = Instant::now();
            app.pending_paste.as_mut().unwrap().deadline = now;
            app.tick_output(now);
            assert!(app.pending_paste.is_some());
            assert!(app.paste_transaction.is_none());
            assert_eq!(target.text(), expected);
            key_press(0x1B);
            send_key_events(f24_vk, [true]);
            wait_key(false);
            println!(
                "core_e2e: F24 deferred an expired paste and accepted Escape before recording"
            );
        }
        pump(app, &key_rx);
        assert_eq!(
            target.text(),
            expected,
            "Queued {cancellation} must be handled before pending text is inserted"
        );
        assert_eq!(clipboard_text(owner.0), seeded_clipboard);
        assert!(app.pending_paste.is_none());
        assert!(app.paste_transaction.is_none());
        assert!(!app.start_requested);
        assert!(
            app.fixture_recorder.is_some(),
            "The queued start must not run"
        );
        assert_eq!(app.state, State::Idle);
        assert_eq!(app.recoveries.first_text(), Some((id, text.as_str())));
        app.copy_failed_text();
        assert_eq!(clipboard_text(owner.0), text);
        assert_eq!(app.recoveries.count(), 0);
        assert!(!overlay::EXIT_REQUESTED.load(Ordering::SeqCst));
        drop(app.fixture_recorder.take());
        println!("core_e2e: queued {cancellation} prevented insertion and preserved recovery");
    }
    for quit in [false, true] {
        let cancellation = if quit { "WM_QUIT" } else { "Esc" };
        app.start_requested = true;
        app.fixture_recorder = Some(Recorder::fixture(16000, vec![0.0; 320]));
        if quit {
            unsafe { PostThreadMessageW(GetCurrentThreadId(), WM_QUIT, WPARAM(0), LPARAM(0)) }
                .unwrap();
        } else {
            key_tx.send(hook::KeyEvent::Esc).unwrap();
        }
        assert_eq!(app.resident_iteration(&key_rx), quit);
        assert!(
            app.fixture_recorder.is_some(),
            "Queued {cancellation} must cancel the next start before the recorder is taken"
        );
        assert!(!app.start_requested);
        assert_eq!(app.state, State::Idle);
        assert_eq!(target.text(), expected);
        drop(app.fixture_recorder.take());
        println!("core_e2e: queued {cancellation} prevented the next recording from starting");
    }
    overlay::EXIT_REQUESTED.store(false, Ordering::SeqCst);
    target
        .close()
        .expect("The owned EDIT process must exit cleanly");
    println!("core_e2e: separate target process exited successfully");
}
