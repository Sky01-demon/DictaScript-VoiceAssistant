//! Thread-local Windows registrations; no global hooks, keyboard recording or polling.
use serde_json::{json, Value};
use std::{
    ptr::null_mut,
    sync::{mpsc, Arc, Mutex},
    thread,
    time::Duration,
};
use tauri_plugin_py_runtime::runtime::Supervisor;
use windows_sys::Win32::{
    System::Threading::GetCurrentThreadId,
    UI::{
        Input::KeyboardAndMouse::{RegisterHotKey, UnregisterHotKey, MOD_ALT, MOD_CONTROL, MOD_NOREPEAT, MOD_SHIFT, MOD_WIN},
        WindowsAndMessaging::{GetMessageW, PeekMessageW, PostThreadMessageW, MSG, PM_NOREMOVE, WM_HOTKEY, WM_QUIT},
    },
};

const VOICE: i32 = 0x2661;
const STOP: i32 = 0x2662;
const BRAKE: (u32, u32) = (MOD_CONTROL | MOD_ALT, b'Q' as u32);

fn parse(combo: &str) -> Option<(u32,u32)> {
    let normalized = combo.to_ascii_lowercase();
    let mut words: Vec<_> = normalized.split('+').map(str::trim).collect();
    let key = words.pop()?;
    let mut mods = 0;
    for word in words {
        mods |= match word {
            "ctrl" | "control" => MOD_CONTROL, "alt" => MOD_ALT, "shift" => MOD_SHIFT,
            "win" | "windows" | "super" | "cmd" => MOD_WIN, _ => return None,
        };
    }
    let vk = match key {
        "space" => 0x20, "esc" | "escape" => 0x1b, "tab" => 9, "enter" | "return" => 13,
        "backspace" => 8, "delete" | "del" => 0x2e, "up" => 0x26, "down" => 0x28,
        "left" => 0x25, "right" => 0x27, "home" => 0x24, "end" => 0x23, "pageup" => 0x21, "pagedown" => 0x22,
        k if k.len()==1 && k.as_bytes()[0].is_ascii_alphanumeric() => k.as_bytes()[0].to_ascii_uppercase() as u32,
        k => {
            let n = k.strip_prefix('f')?.parse::<u32>().ok()?;
            if !(1..=24).contains(&n) { return None; }
            0x6f + n
        }
    };
    (mods != 0 && (mods,vk) != BRAKE).then_some((mods,vk))
}

struct Registration {
    tid: u32,
    status: Value,
    thread: thread::JoinHandle<()>,
}

#[derive(Default)]
struct State {
    active: Option<Registration>,
    closed: bool,
}

#[derive(Default)]
pub struct Registry(Mutex<State>);

impl Registry {
    pub fn start(&self, combo: &str, host: Arc<Supervisor>, hwnd: String) -> Value {
        if std::env::var("DICTASCRIPT_NO_HOTKEY").as_deref() == Ok("1") {
            return json!({"voice":false,"stop":false,"disabled":true});
        }
        let unavailable = json!({"voice":false,"stop":false});
        let Ok(mut guard) = self.0.lock() else {return unavailable;};
        if guard.closed {return unavailable;}
        if let Some(active) = guard.active.as_ref() {return active.status.clone();}
        let voice = parse(combo);
        let (sender,receiver) = mpsc::sync_channel(0);
        let spawned = thread::Builder::new().name("dictascript-hotkeys".to_string()).spawn(move || {
            // SAFETY: the queue and both hotkeys belong to the registering thread.
            // Nothing from a Windows message is passed through to Python.
            unsafe {
                let mut msg: MSG = std::mem::zeroed();
                PeekMessageW(&mut msg,null_mut(),0,0,PM_NOREMOVE);
                let stop_ok = RegisterHotKey(null_mut(),STOP,BRAKE.0|MOD_NOREPEAT,BRAKE.1)!=0;
                let voice_ok = voice.is_some_and(|(mods,vk)| RegisterHotKey(null_mut(),VOICE,mods|MOD_NOREPEAT,vk)!=0);
                if sender.send((GetCurrentThreadId(),voice_ok,stop_ok)).is_ok() {
                    while GetMessageW(&mut msg,null_mut(),0,0)>0 {
                        if msg.message != WM_HOTKEY {continue;}
                        let method = match msg.wParam as i32 {
                            STOP if stop_ok => "emergency_stop",
                            VOICE if voice_ok => "hotkey_toggle_voice",
                            _ => continue,
                        };
                        // Take the ticket here, not in the spawned future. An
                        // older toggle must not re-arm the mic after braking.
                        let Ok(request) = super::bridge::admit(method, &[]) else {continue;};
                        let supervisor = host.clone();
                        let id = hwnd.clone();
                        tauri::async_runtime::spawn(async move {
                            let _ = request.dispatch(&supervisor, &id).await;
                        });
                    }
                }
                if voice_ok { UnregisterHotKey(null_mut(),VOICE); }
                if stop_ok { UnregisterHotKey(null_mut(),STOP); }
            }
        });
        let Ok(thread) = spawned else {return unavailable;};
        let Ok((tid,voice,stop)) = receiver.recv_timeout(Duration::from_secs(1)) else {return unavailable;};
        let status = json!({"voice":voice,"stop":stop});
        guard.active = Some(Registration{tid,status:status.clone(),thread});
        status
    }

    pub fn stop(&self) {
        if let Ok(mut guard) = self.0.lock() {
            // A late ready response must never re-register after Destroyed.
            guard.closed = true;
            if let Some(item) = guard.active.take() {
                // SAFETY: the receiver published its ID after creating its message queue.
                if !item.thread.is_finished() && unsafe {PostThreadMessageW(item.tid,WM_QUIT,0,0)} != 0 {
                    let _ = item.thread.join();
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn key_syntax_and_reserved_brake() {
        assert_eq!(parse("Ctrl + Alt + d"), Some((MOD_CONTROL | MOD_ALT, 68)));
        assert_eq!(parse("win+shift+f5"), Some((MOD_WIN | MOD_SHIFT, 0x74)));
        for bad in ["q", "ctrl+alt+q", "ctrl+", "ctrl+f25", "alt+ctrl+Q", "ctrl+s+t"] {
            assert_eq!(parse(bad), None);
        }
    }
}
