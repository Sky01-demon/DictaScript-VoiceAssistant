#![windows_subsystem = "windows"]

mod bridge;
mod hotkey;

use serde_json::json;
use std::{
    os::windows::io::{FromRawHandle, OwnedHandle},
    ptr::{null, null_mut},
    time::Duration,
};
use tauri::{
    ipc::{Invoke, InvokeBody},
    webview::NewWindowResponse,
    Manager, Url, WebviewWindow, WebviewWindowBuilder,
};
use tauri_plugin_py_runtime::PyRuntimeExt;
use windows_sys::{
    core::w,
    Win32::{
        Foundation::{GetLastError, ERROR_ALREADY_EXISTS},
        System::LibraryLoader::GetModuleHandleW,
        System::Threading::CreateMutexW,
        UI::WindowsAndMessaging::{
            LoadImageW, MessageBoxW, SendMessageW, IMAGE_ICON, ICON_BIG, ICON_SMALL, LR_DEFAULTSIZE,
            LR_SHARED, MB_ICONERROR, MB_OK, WM_SETICON,
        },
    },
};

const MAIN: &str = "main";

fn embedded(url: &Url) -> bool {
    // Windows WebView2 maps Tauri's built-in index.html to the origin root.
    matches!(url.as_str(), "http://tauri.localhost/" | "http://tauri.localhost/index.html")
}

enum Command {
    Minimize,
    Close,
    Engine(bridge::Request<'static>),
}

fn command(body: &InvokeBody) -> Result<Command, &'static str> {
    let InvokeBody::Json(body) = body else { return Err("invalid_args"); };
    let method = body["method"].as_str().ok_or("invalid_args")?;
    let args = body["args"].as_array().ok_or("invalid_args")?;
    match method {
        "minimize" | "close_window" if !args.is_empty() => Err("invalid_args"),
        "minimize" => Ok(Command::Minimize),
        "close_window" => Ok(Command::Close),
        _ => bridge::admit(method, args).map(Command::Engine),
    }
}

// Admission must precede asynchronous scheduling. #[tauri::command] async fn
// would only see the request when Tokio polls it, possibly *after* a later
// stop has already returned. Tauri resolves our local allow-ds-call ACL first.
fn ds_call(invoke: Invoke) -> bool {
    if invoke.message.command() != "ds_call" {
        return false;
    }
    let sender = invoke.message.webview_ref();
    if invoke.acl.is_none() || sender.label() != MAIN || sender.window().label() != MAIN {
        invoke.resolver.reject("forbidden");
        return true;
    }
    let Some(window) = sender.get_webview_window(MAIN) else {
        invoke.resolver.reject("window_unavailable");
        return true;
    };
    match command(invoke.message.payload()) {
        Ok(request) => invoke.resolver.respond_async(async move {
            execute(window, request).await.map_err(Into::into)
        }),
        Err(code) => invoke.resolver.reject(code),
    }
    true
}

async fn execute(window: WebviewWindow, command: Command) -> bridge::Reply {
    if window.label() != MAIN || !window.url().is_ok_and(|url| embedded(&url)) {
        return Err("forbidden");
    }
    let Command::Engine(request) = command else {
        if matches!(command, Command::Minimize) {
            window.minimize()
        } else {
            // The plugin handles shutdown during RunEvent::Exit, even when
            // Python is still starting or another RPC is in progress.
            window.close()
        }
        .map_err(|_| "window_unavailable")?;
        return Ok(json!({"ok": true}));
    };

    let hwnd = window.hwnd().map_err(|_| "window_unavailable")?.0 as usize;
    if hwnd == 0 {
        return Err("window_unavailable");
    }
    let hwnd = hwnd.to_string();
    let host = window.py_runtime().supervisor();
    let ready = request.method == "ready";
    let mut reply = request.dispatch(host, &hwnd).await?;
    if ready && reply["ready"] == true {
        let combo = reply["voice_toggle_hotkey"].as_str().unwrap_or("ctrl+alt+d");
        let keys = window.state::<hotkey::Registry>();
        reply["native_hotkeys"] = keys.start(combo, host.clone(), hwnd);
    }
    Ok(reply)
}

fn single_instance() -> std::io::Result<Option<OwnedHandle>> {
    // Share the old standalone GUI's session-local name. The lifetime of the
    // handle, not thread ownership of the mutex, guards the whole plugin run.
    unsafe {
        let raw = CreateMutexW(null(), 0, w!(r"Local\DictaScript.Standalone.Desktop.GUI.Singleton.v1"));
        if raw.is_null() {
            return Err(std::io::Error::last_os_error());
        }
        let existing = GetLastError() == ERROR_ALREADY_EXISTS;
        let handle = OwnedHandle::from_raw_handle(raw);
        Ok((!existing).then_some(handle))
    }
}

fn apply_native_window_icon(window: &WebviewWindow) {
    // tauri-build embeds bundle.icon into the EXE under resource id 32512
    // (WINDOWS_APP_ICON_RESOURCE_ID).  Attach it directly via WM_SETICON so
    // both ICON_BIG (taskbar / Alt+Tab) and ICON_SMALL exist immediately,
    // without depending on optional image-codec crates.
    unsafe {
        let Ok(raw_hwnd) = window.hwnd() else { return; };
        let hwnd = raw_hwnd.0 as *mut core::ffi::c_void;
        if hwnd.is_null() {
            return;
        }
        let module = GetModuleHandleW(null_mut());
        if module.is_null() {
            return;
        }
        const ICON_RES: *const u16 = 32512usize as *const u16;
        let big = LoadImageW(module, ICON_RES, IMAGE_ICON, 0, 0, LR_SHARED | LR_DEFAULTSIZE);
        let small = LoadImageW(module, ICON_RES, IMAGE_ICON, 16, 16, LR_SHARED);
        if !big.is_null() {
            SendMessageW(hwnd, WM_SETICON, ICON_BIG as usize, big as isize);
        }
        if !small.is_null() {
            SendMessageW(hwnd, WM_SETICON, ICON_SMALL as usize, small as isize);
        }
    }
}

fn runtime() -> tauri_plugin_py_runtime::Builder {
    let plugin = tauri_plugin_py_runtime::Builder::new()
        .env("DICTASCRIPT_HEADLESS_CHECK", "0")
        .env("TAURI_RUNTIME_DEBUG", "0")
        .env("PYTHONNOUSERSITE", "1")
        .env("PYTHONUTF8", "1")
        .env("PYTHONPATH", "")
        .env("PYTHONHOME", "")
        .handshake_timeout(Duration::from_secs(45))
        .shutdown_timeout(Duration::from_secs(6))
        .restart_on_crash(false);
    #[cfg(debug_assertions)]
    {
        let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).parent().unwrap();
        plugin
            .python(root.join(".venv/Scripts/python.exe").to_string_lossy())
            .script(root.join("desktop-agent/tauri_sidecar.py"))
    }
    #[cfg(not(debug_assertions))]
    plugin.bundle("engine")
}

fn startup_error() {
    // Never display raw setup errors, child logs or local paths.
    unsafe {
        MessageBoxW(null_mut(), w!("无法启动本机助手。请检查应用及其运行组件是否完整。"),
            w!("DictaScript"), MB_OK | MB_ICONERROR);
    }
}

fn main() {
    let _instance = match single_instance() {
        Ok(Some(guard)) => guard,
        Ok(None) => return,
        Err(_) => return startup_error(),
    };
    let result = tauri::Builder::default()
        .manage(hotkey::Registry::default())
        .plugin(runtime().build())
        .invoke_handler(ds_call)
        .on_window_event(|window, event| {
            if window.label() == MAIN && matches!(event, tauri::WindowEvent::Destroyed) {
                window.state::<hotkey::Registry>().stop();
            }
        })
        .setup(|app| {
            let config = app.config().app.windows.iter().find(|w| w.label == MAIN)
                .ok_or("missing main window configuration")?;
            let window = WebviewWindowBuilder::from_config(app, config)?
                .window_classname("DictaScript.Main")
                .on_navigation(embedded)
                .on_new_window(|_, _| NewWindowResponse::Deny)
                .build()?;
            apply_native_window_icon(&window);
            Ok(())
        })
        .run(tauri::generate_context!());
    if result.is_err() {
        startup_error();
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn only_valid_envelopes_dispatch() {
        assert!(matches!(command(&InvokeBody::Json(json!({"method":"close_window","args":[]}))), Ok(Command::Close)));
        assert!(matches!(command(&InvokeBody::Json(json!({"method":"minimize","args":[]}))), Ok(Command::Minimize)));
        assert!(matches!(command(&InvokeBody::Json(json!({"method":"ready","args":[{}]}))), Ok(Command::Engine(_))));
        assert!(matches!(command(&InvokeBody::Json(json!({"method":"_private","args":[]}))), Err("forbidden")));
        for invalid in [
            InvokeBody::Raw(vec![1, 2]),
            InvokeBody::Json(json!({"method":"submit","args":"text"})),
            InvokeBody::Json(json!({"method":"close_window","args":[1]})),
            InvokeBody::Json(json!({"method":"stop"})),
            InvokeBody::Json(json!({"args":["invalid"]})),
        ] {
            assert!(matches!(command(&invalid), Err("invalid_args")));
        }
    }

    #[test]
    fn only_embedded_main_can_dispatch() {
        for path in ["http://tauri.localhost/", "http://tauri.localhost/index.html"] {
            assert!(embedded(&Url::parse(path).unwrap()));
        }
        for path in ["https://example.invalid/", "http://tauri.localhost.evil/", "http://tauri.localhost:9000/",
                     "http://tauri.localhost/other", "file:///C:/index.html", "http://tauri.localhost/?redirect=1"] {
            assert!(!embedded(&Url::parse(path).unwrap()));
        }
    }
}
