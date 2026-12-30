use serde_json::{json, Value};
use std::{
    future::{poll_fn, Future},
    sync::Mutex,
    task::Poll,
    time::Duration,
};
use tauri_plugin_py_runtime::{
    bridge::{CallOptions, Payload},
    runtime::{Status, Supervisor},
};
use tokio::sync::{Semaphore, SemaphorePermit};

pub type Reply = Result<Value, &'static str>;

// Reserve capacity at ingress, BEFORE scheduling an async task. All heartbeats
// (including full and recording pulses) stay independent of slow model checks.
struct Lanes {
    normal: Semaphore,
    heartbeat: Semaphore,
    stop: Semaphore,
    emergency: Semaphore,
    generation: Mutex<u64>,
}

pub struct Request<'a> {
    lanes: &'a Lanes,
    _permit: SemaphorePermit<'a>,
    generation: Option<u64>,
    pub method: &'static str,
    args: Vec<Value>,
}

static LANES: Lanes = Lanes::new();

// Mirror the public Python bridge. No raw plugin commands, object paths, or
// private Python names are dispatchable. Window-only actions stay in Rust.
const METHODS: &[&str] = &[
    "js_log", "ready", "get_state", "submit", "confirm", "stop", "reader_control",
    "list_profile_models", "save_model_profile", "test_model_profile", "set_execution_style",
    "script_list", "script_preview", "script_replay", "script_save_result",
    "set_route", "set_network_mode", "set_voice_route", "pick_wav", "resize_height", "start_drag",
    "drag_start", "drag_move", "drag_end", "set_compact", "set_permanent_grant",
    "set_voice_smart_correction", "set_voice_hotwords", "set_pointer_blocked", "set_pointer_mode",
    "set_voice_cloud_config", "set_voice_corrections", "set_voice_input_device",
    "list_voice_input_devices", "list_voice_models", "voice_test_start", "voice_test_stop",
    "voice_test_cancel", "voice_test_retry", "set_voice_tts", "set_bubble_position",
    "set_ui_theme", "set_subtitle_size", "preview_file",
    "retry_last_voice", "set_voice_preferences", "discard_voice", "send_review", "set_edge_snap",
    "set_continuous", "set_mode", "hotkey_toggle_voice", "voice_start", "voice_stop", "voice_cancel",
    "voice_queue_cancel",
    "script_record_start", "script_record_stop", "script_record_status", "script_record_discard",
    "set_mini", "set_edge_auto_hide", "emergency_stop",
    "agent_pause", "agent_resume", "agent_steer", "agent_state",
    "agent_save_last", "agent_plan_list", "agent_plan_preview", "agent_plan_replay",
    "flow_list", "flow_get", "flow_journal_brief", "flow_create_from_session", "flow_update",
    "flow_convert_batch", "flow_make_tool", "flow_delete", "flow_preview", "flow_run",
    "flow_debug_control", "flow_debug_state", "flow_versions", "flow_version_detail",
    "flow_rollback", "flow_runs", "flow_run_detail", "flow_export", "flow_import",
    "flow_set_schedule", "flow_schedule_enable", "flow_delete_schedule", "flow_schedules",
    "flow_healing_config", "flow_set_healing_config", "flow_healing_suggestions", "flow_apply_healing",
];

fn error_code(code: &str) -> &'static str {
    // The SDK's message/data may include paths, validation inputs or a remote
    // service response. Only these literal codes cross back to the renderer.
    match code {
        "forbidden" => "forbidden",
        "invalid_args" | "frame_too_large" => "invalid_args",
        "config" => "config",
        "timeout" => "timeout",
        "cancelled" => "cancelled",
        "runtime_unavailable" => "runtime_unavailable",
        "runtime_exited" => "runtime_exited",
        "protocol_mismatch" => "protocol_mismatch",
        _ => "internal",
    }
}

// Suffixes whose keys must never cross back to the renderer. Matching is
// allocation-free and byte-wise: ASCII uppercase is folded, '-' maps to '_',
// and the key is trimmed first, which is exactly the legacy
// `trim().to_ascii_lowercase().replace('-', "_")` + ends_with semantics.
const CREDENTIAL_SUFFIXES: [&[u8]; 10] = [
    b"api_key", b"apikey", b"password", b"passwd", b"secret", b"secret_key",
    b"private_key", b"token", b"authorization", b"credential",
];

fn key_has_credential_suffix(key: &str) -> bool {
    let trimmed = key.trim().as_bytes();
    CREDENTIAL_SUFFIXES.iter().any(|suffix| {
        if trimmed.len() < suffix.len() {
            return false;
        }
        trimmed[trimmed.len() - suffix.len()..]
            .iter()
            .zip(suffix.iter())
            .all(|(b, s)| {
                let normalized = match b {
                    b'-' => b'_',
                    b'A'..=b'Z' => b + 32,
                    _ => *b,
                };
                normalized == *s
            })
    })
}

fn remove_credentials(value: &mut Value, category_labels: bool) {
    match value {
        Value::Object(fields) => fields.retain(|key, child| {
            // This is a safety prompt's category name, not a credential.
            if category_labels && key == "credential" && child.as_str() == Some("凭据/密码") {
                return true;
            }
            if key_has_credential_suffix(key) {
                return false;
            }
            remove_credentials(child, key == "category_labels");
            true
        }),
        Value::Array(items) => items.iter_mut().for_each(|v| remove_credentials(v, false)),
        _ => {}
    }
}

fn redact(value: &mut Value, args: &[Value]) {
    remove_credentials(value, false);
    // Local keys can be as short as a single character. Only scrub possible
    // provider echoes, never rewrite routes, review IDs or unrelated state.
    let Some(key) = args.first().and_then(|v| v.get("api_key")).and_then(Value::as_str)
        .map(str::trim).filter(|s| !s.is_empty()) else { return };
    for field in ["error", "message"] {
        if let Some(Value::String(text)) = value.get_mut(field) {
            *text = text.replace(key, "•••");
        }
    }
    if let Some(Value::Array(models)) = value.get_mut("models") {
        models.retain(|model| model.as_str().is_some_and(|id| !id.contains(key)));
        let count = models.len();
        value["count"] = json!(count);
    }
}

// No IPC method takes screenshots or binary data. Reject oversized or deeply
// nested inputs before cloning them into the plugin's unbounded writer queue.
// Count UTF-8 bytes plus a per-node charge for dense arrays of tiny values.
fn within_budget(v: &Value, remaining: &mut usize, depth: u8) -> bool {
    if depth == 0 || *remaining < 16 {
        return false;
    }
    *remaining -= 16;
    match v {
        Value::String(s) if s.len() > *remaining => false,
        Value::String(s) => { *remaining -= s.len(); true }
        Value::Array(items) => items.iter().all(|item| within_budget(item, remaining, depth - 1)),
        Value::Object(fields) => fields.iter().all(|(key, value)| {
            if key.len() > *remaining { return false; }
            *remaining -= key.len();
            within_budget(value, remaining, depth - 1)
        }),
        _ => true,
    }
}

impl Lanes {
    const fn new() -> Self {
        Self {
            normal: Semaphore::const_new(5),
            heartbeat: Semaphore::const_new(1),
            stop: Semaphore::const_new(1),
            emergency: Semaphore::const_new(1),
            generation: Mutex::new(0),
        }
    }

    fn admit(&self, method: &str, args: &[Value]) -> Result<Request<'_>, &'static str> {
        let method = METHODS.iter().copied().find(|&name| name == method).ok_or("forbidden")?;
        let braking = matches!(method, "stop" | "emergency_stop");
        if args.len() > 12 || ((braking || method == "hotkey_toggle_voice") && !args.is_empty()) {
            return Err("invalid_args");
        }
        let lane = match method {
            "emergency_stop" => &self.emergency,
            "stop" => &self.stop,
            "get_state" => &self.heartbeat,
            _ => &self.normal,
        };
        let permit = lane.try_acquire().map_err(|_| "busy")?;
        let generation = if braking {
            let mut current = self.generation.lock().map_err(|_| "internal")?;
            *current = current.wrapping_add(1);
            None
        } else if matches!(method, "submit" | "confirm" | "send_review" | "script_preview" | "script_replay"
            | "set_continuous" | "set_mode" | "hotkey_toggle_voice" | "pick_wav" | "retry_last_voice"
            | "voice_start" | "voice_stop" | "voice_test_start" | "voice_test_stop" | "voice_test_retry"
            | "flow_preview" | "flow_run") {
            let current = self.generation.lock().map_err(|_| "internal")?;
            if self.stop.available_permits() == 0 || self.emergency.available_permits() == 0 {
                return Err("cancelled");
            }
            Some(*current)
        } else {
            None
        };
        // A full script may carry up to 200 strings of 2000 Unicode characters.
        let mut budget = if method == "script_replay" || method == "flow_import" || method == "flow_update" { 2 * 1024 * 1024 } else { 64 * 1024 };
        if !args.iter().all(|item| within_budget(item, &mut budget, 8)) {
            return Err("invalid_args");
        }
        Ok(Request { lanes: self, _permit: permit, generation, method, args: args.to_vec() })
    }
}

pub fn admit(method: &str, args: &[Value]) -> Result<Request<'static>, &'static str> {
    LANES.admit(method, args)
}

impl Request<'_> {
    // A stop can overtake an earlier Tauri command or WM_HOTKEY before its
    // future is polled. Recheck under the same short lock as stop admission.
    // With a running v0.3 Supervisor (no restarts), the first poll allocates
    // the SDK Command.id and enqueues the frame before awaiting the reply.
    // Don't hold a lock across that wait: Python fences already-issued IDs.
    async fn launch<F, T>(&self, call: F) -> Result<T, &'static str>
    where
        F: Future<Output = Result<T, &'static str>>,
    {
        let mut call = std::pin::pin!(call);
        let mut pending = self.generation;
        poll_fn(|cx| {
            if let Some(generation) = pending.take() {
                let current = self.lanes.generation.lock().map_err(|_| "internal")?;
                if generation != *current {
                    return Poll::Ready(Err("cancelled"));
                }
                return call.as_mut().poll(cx);
            }
            call.as_mut().poll(cx)
        }).await
    }

    pub async fn dispatch(self, host: &Supervisor, hwnd: &str) -> Reply {
        let method = self.method;
        if self.generation.is_some() && host.status() != Status::Running {
            return Err("runtime_unavailable");
        }
        let opts = CallOptions {
            window: Some(super::MAIN.into()),
            timeout: match method {
                "pick_wav" | "test_model_profile" | "list_profile_models" | "list_voice_models" => Some(Duration::from_secs(300)),
                _ => None,
            },
            ..Default::default()
        };
        let body = json!({"method": method, "args": self.args, "hwnd": hwnd});
        let response = self.launch(async {
            host.call("dispatch", Payload::Json(body), vec![], opts).await
                .map_err(|e| error_code(&e.code))
        }).await?;
        let Payload::Json(mut result) = response else {
            return Err("internal");
        };
        redact(&mut result, &self.args);
        Ok(result)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn stop_fences_unpolled_commands_and_hotkeys_but_allows_fresh_work() {
        for brake in ["stop", "emergency_stop"] {
            for method in ["submit", "confirm", "script_replay", "send_review", "hotkey_toggle_voice",
                           "pick_wav", "voice_start", "set_mode", "set_continuous", "voice_test_retry"] {
                let lanes = Lanes::new();
                let earlier = lanes.admit(method, &[]).unwrap();
                let stop = lanes.admit(brake, &[]).unwrap();
                assert!(matches!(lanes.admit(method, &[]), Err("cancelled")));
                drop(stop);
                let never = async { panic!("stale {method} was dispatched after {brake}") };
                let result: Result<(), _> = tauri::async_runtime::block_on(earlier.launch(never));
                assert_eq!(result, Err("cancelled"));
                let fresh = lanes.admit(method, &[]).unwrap();
                assert_eq!(tauri::async_runtime::block_on(fresh.launch(async { Ok(()) })), Ok(()));
            }
        }
    }

    #[test]
    fn dispatch_does_not_hold_a_gate_while_waiting_for_the_reply() {
        let lanes = Lanes::new();
        let request = lanes.admit("submit", &[]).unwrap();
        tauri::async_runtime::block_on(request.launch(async {
            assert!(lanes.generation.try_lock().is_err());
            tokio::task::yield_now().await;
            assert!(lanes.generation.try_lock().is_ok());
            let _stop = lanes.admit("emergency_stop", &[]).unwrap();
            Ok(())
        })).unwrap();
    }

    #[test]
    fn saturated_normal_work_does_not_disable_stop_or_heartbeat() {
        let lanes = Lanes::new();
        let _active: Vec<_> = (0..5).map(|_| lanes.admit("list_profile_models", &[]).unwrap()).collect();
        assert!(matches!(lanes.admit("submit", &[]), Err("busy")));
        let _heartbeat = lanes.admit("get_state", &[]).unwrap();
        let _stop = lanes.admit("stop", &[]).unwrap();
        let _emergency = lanes.admit("emergency_stop", &[]).unwrap();
        assert!(matches!(lanes.admit("emergency_stop", &[]), Err("busy")));
    }

    #[test]
    fn reject_oversized_or_ambiguous_requests_before_queueing() {
        let lanes = Lanes::new();
        for method in ["emergency_stop", "stop", "hotkey_toggle_voice"] {
            assert!(matches!(lanes.admit(method, &[json!(null)]), Err("invalid_args")));
        }
        let deep = (0..9).fold(Value::Null, |v, _| Value::Array(vec![v]));
        for bad in [deep, json!("字".repeat(23000)), json!(vec![true; 5000])] {
            assert!(matches!(lanes.admit("submit", &[bad]), Err("invalid_args")));
        }
        let replay: Value = (1..=200).map(|n| (format!("text_{n}"), json!("😀".repeat(2000)))).collect();
        assert!(lanes.admit("script_replay", &[json!("id"), replay, json!("ticket")]).is_ok());
    }

    #[test]
    fn secrets_removed_without_changing_flow_ids() {
        let mut v = json!({"category_labels":{"credential":"凭据/密码"}, "credential":"x", "review_id":"xx",
                           "nested":[{"api_key":"x"}],"error":"xx", "models":["x","keep"]});
        redact(&mut v,&[json!({"api_key":"x"})]);
        assert!(v.get("credential").is_none());
        assert_eq!(v["nested"][0],json!({}));
        assert_eq!(v["category_labels"]["credential"],"凭据/密码");
        assert_eq!(v["review_id"],"xx");
        assert_eq!(v["models"],json!(["keep"]));
        assert!(!v["error"].as_str().unwrap().contains('x'));
        assert_eq!(error_code("private details"),"internal");
    }

    #[test]
    fn credential_key_matching_keeps_legacy_trim_case_and_dash_rules() {
        fn legacy(key: &str) -> bool {
            let name = key.trim().to_ascii_lowercase().replace('-', "_");
            ["api_key", "apikey", "password", "passwd", "secret", "secret_key", "private_key",
             "token", "authorization", "credential"]
                .iter().any(|suffix| name.ends_with(*suffix))
        }
        for key in [
            "api_key", "API_KEY", " Api-Key ", "\tPassWord\n", "apikey", "PASSWD",
            "secret", "Secret-Key", "private-key", "my-token", "x-authorization",
            "credential", "\u{3000}TOKEN\u{3000}", "a-b-c-Api_Key",
        ] {
            assert!(key_has_credential_suffix(key), "expected secret key: {key:?}");
            assert!(legacy(key), "legacy disagreed on secret key: {key:?}");
        }
        for key in [
            "", "key", "token_count", "tokens", "authorization_header", "credentials",
            "monkey", "password_hint", "x_api_key_id", "密码", "tökén", "ａｐｉ＿ｋｅｙ",
        ] {
            assert!(!key_has_credential_suffix(key), "unexpected secret key: {key:?}");
            assert!(!legacy(key), "legacy disagreed on public key: {key:?}");
        }

        let mut v = json!({
            "API-KEY": "a", "Nested": {"PassWord": "b", "keep": 1},
            "items": [{"Authorization": "c"}, {"a": 1}],
            "category_labels": {"credential": "凭据/密码", "TOKEN": "d"},
            "category_labels_extra": {"credential": "凭据/密码"},
            "Password": "e",
        });
        remove_credentials(&mut v, false);
        assert_eq!(v, json!({
            "Nested": {"keep": 1}, "items": [{}, {"a": 1}],
            "category_labels": {"credential": "凭据/密码"},
            "category_labels_extra": {},
        }));
    }
}
