//! Headless, real plugin round trip. No App/WebView, model service or microphone.
//! probe.exe [engine.exe]  OR  probe.exe <venv-python.exe> <absolute-sidecar.py>
//! stdout is one JSON report, never a state payload, script ticket or child log.

use serde_json::{json, Value};
#[path = "../bridge.rs"]
mod bridge;
const MAIN: &str = "main";
use std::{
    env, fs,
    path::{absolute, Path, PathBuf},
    sync::Arc,
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};
use tauri_plugin_py_runtime::{
    bridge::{CallOptions, EventSink, Payload, DEFAULT_MAX_FRAME_SIZE},
    runtime::{ProcessConfig, Status, Supervisor, SupervisorConfig},
};

type Result<T> = std::result::Result<T, Box<dyn std::error::Error>>;
const WAIT: &str = "等待 200 毫秒";
const POLL_MS: u64 = 10;

struct Headless;
impl EventSink for Headless {
    fn emit(&self, _: &str, _: Option<&str>, _: Payload) {}
    fn exited(&self, code: Option<i32>) {
        eprintln!("sidecar exited unexpectedly: {code:?}");
    }
}

fn process(root: &Path) -> Result<ProcessConfig> {
    let mut args = env::args().skip(1);
    let program = match args.next() {
        Some(path) => absolute(path)?,
        None => env::current_exe()?.with_file_name("engine").join("engine.exe"),
    };
    if !program.is_file() {
        return Err("expected probe.exe [program [args...]]; sidecar program not found".into());
    }

    // ProcessConfig extends (does not replace) the environment. Blank inherited
    // variables, including service credentials and model/path overrides, in the
    // child only. The isolated cwd also catches accidental relative writes.
    let mut envs: Vec<_> = env::vars_os()
        .filter_map(|(key, _)| key.into_string().ok())
        .filter(|key| {
            !key.starts_with('=') && !matches!(key.to_ascii_uppercase().as_str(),
                "SYSTEMROOT" | "WINDIR" | "SYSTEMDRIVE" | "COMSPEC" | "PATHEXT"
                | "PROGRAMFILES" | "PROGRAMFILES(X86)" | "PROGRAMW6432" | "PROGRAMDATA"
                | "NUMBER_OF_PROCESSORS" | "PROCESSOR_ARCHITECTURE")
        })
        .map(|key| (key, String::new()))
        .collect();
    let windows = PathBuf::from(env::var("SystemRoot")?);
    envs.push(("PATH".into(), env::join_paths([windows.join("System32"), windows])?
        .into_string().map_err(|_| "invalid system path")?));
    for (key, sub) in [
        ("APPDATA", "roaming"), ("LOCALAPPDATA", "local"),
        ("USERPROFILE", "home"), ("HOME", "home"), ("TEMP", "tmp"), ("TMP", "tmp"),
        ("DICTASCRIPT_DATA", "data"), ("DICTASCRIPT_CONFIG", "settings.json"),
    ] {
        let path = root.join(sub);
        if key != "DICTASCRIPT_CONFIG" {
            fs::create_dir_all(&path)?;
        }
        envs.push((key.into(), path.to_str().ok_or("invalid profile path")?.into()));
    }
    for key in ["DICTASCRIPT_HEADLESS_CHECK", "DICTASCRIPT_NO_HOTKEY", "PYTHONUTF8",
        "PYTHONNOUSERSITE", "PYTHONDONTWRITEBYTECODE"] {
        envs.push((key.into(), "1".into()));
    }
    Ok(ProcessConfig { program, args: args.collect(), envs, cwd: Some(root.into()) })
}

async fn dispatch(host: &Supervisor, window: &str, method: &str, args: Value) -> tauri_plugin_py_runtime::Result<Payload> {
    let body = json!({"method": method, "args": args, "hwnd": "0"});
    let opts = CallOptions { window: Some(window.into()), ..Default::default() };
    host.call("dispatch", Payload::Json(body), vec![], opts).await
}

async fn request(host: &Supervisor, method: &str, args: &[Value]) -> bridge::Reply {
    bridge::admit(method, args)?.dispatch(host, "0").await
}

async fn call(host: &Supervisor, method: &str, args: Value) -> Result<Value> {
    let v = request(host, method, args.as_array().ok_or("args")?).await
        .map_err(|code| format!("{method}: {code}"))?;
    if v["ok"] != true && !(matches!(method, "ready" | "get_state") && v["ready"] == true) {
        return Err(format!("{method}: unsuccessful response").into());
    }
    Ok(v)
}

fn credential_field(v: &Value) -> bool {
    match v {
        Value::Object(obj) => obj.iter().any(|(name, item)| {
            // The safety settings contain a literal category name, not an account secret.
            if name == "category_labels" && item["credential"] == "凭据/密码" {
                let mut labels = item.clone();
                labels.as_object_mut().unwrap().remove("credential");
                return credential_field(&labels);
            }
            let name = name.to_ascii_lowercase().replace('-', "_");
            ["api_key", "apikey", "token", "secret", "password", "authorization", "credential"]
                .iter().any(|key| name.ends_with(key)) || credential_field(item)
        }),
        Value::Array(items) => items.iter().any(credential_field),
        _ => false,
    }
}

fn elapsed(start: Instant) -> f64 {
    start.elapsed().as_micros() as f64 / 1000.0
}

async fn finished(host: &Supervisor, stage: &str) -> Result<Value> {
    let start = Instant::now();
    while start.elapsed() < Duration::from_secs(20) {
        let state = call(host, "get_state", json!([])).await?;
        if state["phase"] == "error" || state["phase"] == "cancelled" || state["status_kind"] == "error" {
            return Err(format!("{stage} failed").into());
        }
        if state["busy"] == false && state["phase"] == "done" && state["script_generating"] == false {
            let result = &state["result"];
            if result["ok"] != true || result["executed"] != 1 || result["route"] != "fast"
                || result["cancelled"] != false || result["unverified"] != false {
                return Err(format!("{stage}: expected one successful local action").into());
            }
            return Ok(state);
        }
        tokio::time::sleep(Duration::from_millis(POLL_MS)).await;
    }
    Err(format!("{stage} did not complete").into())
}

fn text(v: &Value) -> Result<&str> {
    v.as_str().filter(|s| !s.is_empty()).ok_or_else(|| "missing run/script/review ID".into())
}

async fn exercise(host: &Supervisor, root: &Path, start: Instant) -> Result<Value> {
    // Supervisor.call waits for a compatible hello + ready handshake.
    let ready = call(host, "ready", json!([{}])).await?;
    let startup_ms = elapsed(start);
    let first = Instant::now();
    let state = call(host, "get_state", json!([])).await?;
    let first_ms = elapsed(first);
    // Headless Session adds a second, fresh TemporaryDirectory inside our TMP.
    let config = Path::new(state["config_path"].as_str().unwrap_or_default());
    let data = Path::new(state["data_dir"].as_str().unwrap_or_default());
    if host.status() != Status::Running || state["busy"] != false || state["voice_recording"] != false
        || state["voice_enabled"] != false || !config.starts_with(root) || !data.starts_with(root)
        || config.parent() != data.parent() || !config.ends_with("settings.json") || !data.ends_with("data") {
        return Err("headless profile not isolated or not ready".into());
    }
    if credential_field(&ready) || credential_field(&state) || state["voice_cloud_key_set"] != false
        || ["cloud", "local"].iter().any(|key| state["model_profiles"][*key]["key_set"] != false) {
        return Err("unexpected credential in public state".into());
    }
    let mut timings = Vec::new();
    for _ in 0..20 {
        let t = Instant::now();
        call(host, "get_state", json!([])).await?;
        timings.push(elapsed(t));
    }
    timings.sort_by(f64::total_cmp);
    let submit = Instant::now();
    call(host, "submit", json!([WAIT])).await?;
    let submit_ms = elapsed(submit);
    let result = finished(host, "submit").await?;
    let submit_done_ms = elapsed(submit);
    let run_id = text(&result["result"]["run_id"])?;
    if result["result"]["can_save_script"] != true || submit_done_ms < 190.0 {
        return Err("wait did not complete as a reusable turn".into());
    }

    let save = Instant::now();
    call(host, "script_save_result", json!([run_id])).await?;
    let saved = finished(host, "script_save_result").await?;
    let id = text(&saved["script_last"]["id"])?;
    let list = call(host, "script_list", json!([])).await?;
    let save_list_ms = elapsed(save);
    if list["scripts"].as_array().map(Vec::len) != Some(1) || list["scripts"][0]["id"] != id {
        return Err("expected only the newly saved script".into());
    }
    let preview = call(host, "script_preview", json!([id])).await?;
    if preview["runnable"] != true || preview["actions"] != json!([WAIT]) {
        return Err("refusing to replay anything other than the single wait".into());
    }
    let ticket = text(&preview["review_id"])?;
    let replay = Instant::now();
    call(host, "script_replay", json!([id, {}, ticket])).await?;
    let replay_ms = elapsed(replay);
    let done = finished(host, "script_replay").await?;
    let replay_done_ms = elapsed(replay);
    if text(&done["result"]["run_id"])? == run_id || replay_done_ms < 190.0 {
        return Err("missing independent replay result".into());
    }
    // A transport failure, internal exception or timeout is not proof of denial.
    if !matches!(dispatch(host, MAIN, "_public_state", json!([])).await, Err(e) if e.code == "forbidden") {
        return Err("private method not rejected with forbidden".into());
    }
    if !matches!(dispatch(host, "other", "get_state", json!([])).await, Err(e) if e.code == "forbidden") {
        return Err("wrong window not rejected with forbidden".into());
    }
    // Delay polling the already-admitted request until after stop has been
    // acknowledged. It must not start another turn, even with an idle engine.
    let stale = bridge::admit("submit", &[json!(WAIT)])?;
    call(host, "emergency_stop", json!([])).await?;
    if !matches!(stale.dispatch(host, "0").await, Err("cancelled")) {
        return Err("a pre-stop turn survived the emergency fence".into());
    }
    let after = call(host, "get_state", json!([])).await?;
    if after["busy"] != false || after["result"]["run_id"] != done["result"]["run_id"] {
        return Err("a stale turn changed engine state".into());
    }
    Ok(json!({
        "ok": true, "credentials_absent": true, "private_method_rejected": true, "wrong_window_rejected": true,
        "pre_stop_turn_rejected": true,
        "submit_executed": 1, "replay_executed": 1, "poll_ms": POLL_MS,
        "start_to_ready_ms": startup_ms, "first_get_state_ms": first_ms,
        "get_state_count": timings.len(), "get_state_median_ms": (timings[9] + timings[10]) / 2.0,
        "get_state_p95_ms": timings[18], "submit_ack_ms": submit_ms, "submit_to_done_ms": submit_done_ms,
        "save_to_list_ms": save_list_ms, "replay_ack_ms": replay_ms, "replay_to_done_ms": replay_done_ms,
    }))
}

// Test tool only. The browser test sends the same ds_call payloads as the UI.
// The plugin, command permissions and assistant are real. The process runs in
// a disposable profile under the sidecar's wait-only, windowless restrictions.
async fn renderer(host: &Supervisor) -> Result<Value> {
    use std::io::{self, BufRead, Write};
    for input in io::stdin().lock().lines() {
        let line = input?;
        if line.len() > 8192 { return Err("test payload too large".into()); }
        let req: Value = serde_json::from_str(&line)?;
        let method = req["method"].as_str().ok_or("missing method")?;
        let args = req["args"].as_array().ok_or("missing args")?;
        let response = match request(host, method, args).await {
            Ok(v) if !credential_field(&v) => json!({"result":v}),
            Ok(_) => return Err("unexpected private field".into()),
            Err(code) => json!({"error":code}),
        };
        println!("{response}");
        io::stdout().flush()?;
    }
    Ok(json!({"ok":true}))
}

async fn run(root: &Path) -> Result<Value> {
    let host = Supervisor::new(SupervisorConfig {
        process: process(root)?,
        handshake_timeout: Duration::from_secs(45),
        invoke_timeout: Duration::from_secs(30),
        shutdown_timeout: Duration::from_secs(5),
        restart_on_crash: false,
        max_frame_size: DEFAULT_MAX_FRAME_SIZE,
        app_name: "DictaScript".into(),
        app_version: env!("CARGO_PKG_VERSION").into(),
    }, Arc::new(Headless));
    let start = Instant::now();
    host.start();
    let result = if env::var("DICTASCRIPT_RENDER_TEST").as_deref() == Ok("1") {
        renderer(&host).await
    } else {
        exercise(&host, root, start).await
    };
    let shutdown = Instant::now();
    host.shutdown().await; // including failed assertions / handshake errors
    let mut report = result?;
    if host.status() != Status::Stopped || shutdown.elapsed() >= Duration::from_secs(6) {
        return Err("sidecar did not stop within its shutdown budget".into());
    }
    report["shutdown_ms"] = json!(elapsed(shutdown));
    Ok(report)
}

fn main() -> Result<()> {
    let nonce = SystemTime::now().duration_since(UNIX_EPOCH)?.as_nanos();
    let root = absolute(env::temp_dir())?.join(format!("ds-probe-{}-{nonce}", std::process::id()));
    fs::create_dir(&root)?; // never reuse a pre-existing profile
    let result = tauri::async_runtime::block_on(run(&root));
    fs::remove_dir_all(root)?;
    println!("{}", result?);
    Ok(())
}
