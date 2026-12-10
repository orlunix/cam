//! Loopback-only streaming API proxy. Each connection owns its request/body
//! futures, so shutdown or client disconnect drops the upstream immediately.
use super::{
    http::{self, HttpClient},
    invalid,
    proxy_policy::{self as policy, ResponseCache},
    string_or, truth,
};
use crate::{paths::CamPaths, Result};
use hyper::{
    header::{HeaderValue, CONNECTION, CONTENT_TYPE},
    service::service_fn,
    Body, Method, Request, Response, StatusCode,
};
use serde_json::{json, Value};
use std::{
    collections::VecDeque,
    convert::Infallible,
    fs,
    future::Future,
    io::Write,
    net::TcpListener,
    os::unix::fs::OpenOptionsExt,
    path::PathBuf,
    sync::{
        atomic::{AtomicU64, Ordering},
        Arc, Mutex,
    },
    time::{Duration, Instant},
};

#[derive(Clone)]
pub struct Config {
    pub port: u16,
    pub upstream_url: String,
    pub model: String,
    pub alias: String,
    pub owner: String,
    pub reasoning_mapping: Value,
    pub available_endpoints: Option<Vec<String>>,
}
struct State {
    config: Config,
    client: HttpClient,
    cache: Mutex<ResponseCache>,
    cam_dir: PathBuf,
    transaction: AtomicU64,
}
pub struct BoundProxy {
    listener: TcpListener,
    state: Arc<State>,
    pub port: u16,
}
impl BoundProxy {
    pub fn bind(config: Config, paths: &CamPaths) -> Result<Self> {
        let listener = TcpListener::bind(("127.0.0.1", config.port))
            .map_err(|_| invalid("Cannot bind loopback API proxy"))?;
        listener
            .set_nonblocking(true)
            .map_err(|_| invalid("Cannot configure API listener"))?;
        let port = listener
            .local_addr()
            .map_err(|_| invalid("Cannot resolve API listener port"))?
            .port();
        let client = HttpClient::upstream().map_err(|e| invalid(e.to_string()))?;
        Ok(Self {
            listener,
            port,
            state: Arc::new(State {
                config,
                client,
                cache: Mutex::new(ResponseCache::new(128)),
                cam_dir: paths.cam_dir.clone(),
                transaction: AtomicU64::new(0),
            }),
        })
    }
    pub async fn serve_until(self, shutdown: impl Future<Output = ()>) -> Result<()> {
        let listener = tokio::net::TcpListener::from_std(self.listener)
            .map_err(|_| invalid("Cannot open API listener"))?;
        let mut connections = tokio::task::JoinSet::new();
        tokio::pin!(shutdown);
        loop {
            tokio::select! {
                _ = &mut shutdown => return Ok(()),
                _ = connections.join_next(), if !connections.is_empty() => {},
                accepted = listener.accept() => {
                    let (stream, _) = accepted.map_err(|_| invalid("Cannot accept API connection"))?;
                    let state = self.state.clone();
                    connections.spawn(async move {
                        let service = service_fn(move |request| forward(request, state.clone()));
                        let _ = hyper::server::conn::Http::new().http1_only(true).serve_connection(stream, service).await;
                    });
                }
            }
        }
    }
}

struct Log {
    file: Option<PathBuf>,
    transaction: u64,
    started: Instant,
    method: String,
    path: String,
    model: String,
}
impl Log {
    fn new(state: &State, method: &Method, path: &str) -> Self {
        let enabled = fs::read(state.cam_dir.join("api-models.json"))
            .ok()
            .and_then(|v| cam_json::parse(&v).ok())
            .map(|v| v["debug_api_proxy"] == true)
            .unwrap_or(false);
        let owner = state
            .config
            .owner
            .chars()
            .map(|c| {
                if c.is_ascii_alphanumeric() || "_.-".contains(c) {
                    c
                } else {
                    '_'
                }
            })
            .collect::<String>();
        Self {
            file: enabled.then(|| {
                state
                    .cam_dir
                    .join("logs")
                    .join(format!("api-proxy-{owner}.log"))
            }),
            transaction: state.transaction.fetch_add(1, Ordering::Relaxed) + 1,
            started: Instant::now(),
            method: method.to_string(),
            path: policy::split_request(path).0,
            model: state.config.model.clone(),
        }
    }
    fn write(&self, event: &str, status: &str, error: &str, shape: &str) {
        let file = match &self.file {
            Some(file) => file,
            None => return,
        };
        let clean = |v: &str| {
            v.chars()
                .map(|c| {
                    if c.is_control() || c.is_whitespace() {
                        '_'
                    } else {
                        c
                    }
                })
                .collect::<String>()
        };
        let shape = shape
            .chars()
            .map(|c| {
                if c.is_ascii_alphanumeric() || "_=,.-".contains(c) {
                    c
                } else {
                    '_'
                }
            })
            .collect::<String>();
        let line = format!(
            "{} tx={} event={} method={} path={} model={} status={} duration_ms={} error={}{}\n",
            chrono::Utc::now().format("%Y-%m-%dT%H:%M:%SZ"),
            self.transaction,
            event,
            clean(&self.method),
            clean(&self.path),
            clean(&self.model),
            status,
            self.started.elapsed().as_millis(),
            if error.is_empty() { "-" } else { error },
            if shape.is_empty() {
                String::new()
            } else {
                format!(" shape={shape}")
            }
        );
        if let Some(parent) = file.parent() {
            let _ = fs::create_dir_all(parent);
        }
        if let Ok(mut output) = fs::OpenOptions::new()
            .create(true)
            .append(true)
            .mode(0o600)
            .open(file)
        {
            let _ = output.write_all(line.as_bytes());
        }
    }
}
fn json_response(status: StatusCode, value: Value) -> Response<Body> {
    Response::builder()
        .status(status)
        .header(CONTENT_TYPE, "application/json")
        .body(Body::from(serde_json::to_vec(&value).unwrap()))
        .unwrap()
}
async fn forward(
    request: Request<Body>,
    state: Arc<State>,
) -> std::result::Result<Response<Body>, Infallible> {
    let method = request.method().clone();
    let path = request.uri().to_string();
    let (plain, _) = policy::split_request(&path);
    if method == Method::GET && ["/health", "/healthz"].contains(&plain.trim_end_matches('/')) {
        return Ok(json_response(
            StatusCode::OK,
            json!({"ok":true,"status":"ok","route":"camc_proxy","mode":"native-endpoints-only"}),
        ));
    }
    if method != Method::GET && method != Method::POST {
        return Ok(json_response(
            StatusCode::NOT_IMPLEMENTED,
            json!({"error":"unsupported method"}),
        ));
    }
    let endpoint = policy::endpoint(&path);
    let available = state.config.available_endpoints.as_ref();
    if endpoint.is_none()
        || available
            .map(|a| !a.is_empty() && !a.iter().any(|e| Some(e.as_str()) == endpoint))
            .unwrap_or(false)
    {
        return Ok(json_response(
            if endpoint.is_none() {
                StatusCode::NOT_FOUND
            } else {
                StatusCode::BAD_REQUEST
            },
            json!({"error":{"type":"invalid_request_error","message":"native endpoint unavailable; protocol conversion is disabled"}}),
        ));
    }
    let log = Log::new(&state, &method, &path);
    log.write("request", "-", "", "");
    let headers = request.headers().clone();
    let mut body = match tokio::time::timeout(
        Duration::from_secs(90),
        hyper::body::to_bytes(request.into_body()),
    )
    .await
    {
        Ok(Ok(body)) => body.to_vec(),
        _ => {
            return Ok(json_response(
                StatusCode::BAD_REQUEST,
                json!({"error":"could not read request"}),
            ))
        }
    };
    if let Ok(mut payload) = cam_json::parse(&body) {
        if payload.is_object() {
            let mut expanded = false;
            let mut normalized = false;
            let mut text_normalized = false;
            let mut input = Vec::new();
            let mut previous = false;
            if endpoint == Some("responses") {
                input = payload["input"]
                    .as_array()
                    .into_iter()
                    .flatten()
                    .filter(|v| v.is_object())
                    .map(|v| string_or(&v["type"], "-"))
                    .collect();
                previous = truth(&payload["previous_response_id"]);
                expanded = policy::expand_continuation(&mut payload, &state.cache.lock().unwrap());
                normalized = policy::normalize_history(&mut payload);
                text_normalized = policy::normalize_text(&mut payload);
            }
            let reasoning =
                policy::normalize_reasoning(&mut payload, &state.config.reasoning_mapping);
            log.write(
                "request_shape",
                "-",
                "",
                &format!(
                    "previous={},expanded={},normalized={},input={}",
                    i32::from(previous),
                    i32::from(expanded),
                    i32::from(normalized),
                    if input.is_empty() {
                        "-".into()
                    } else {
                        input.join(",")
                    }
                ),
            );
            let model_changed = payload["model"] != state.config.model;
            payload["model"] = json!(state.config.model);
            if expanded || normalized || text_normalized || reasoning || model_changed {
                body = serde_json::to_vec(&payload).unwrap();
            }
        }
    }
    let result = async {
        let url = http::upstream_url(&state.config.upstream_url, &path)?;
        let headers = http::request_headers(&headers, body.len());
        state
            .client
            .request_with_retry(method, url, body, headers, |retry| {
                log.write(
                    "retry",
                    &retry
                        .status
                        .map(|s| s.to_string())
                        .unwrap_or_else(|| "connection".into()),
                    "",
                    &format!(
                        "attempt={},delay_ms={}",
                        retry.attempt,
                        retry.delay.as_millis()
                    ),
                );
            })
            .await
    }
    .await;
    let upstream = match result {
        Ok(response) => response,
        Err(error) => {
            log.write(
                "error",
                "-",
                if error == http::Failure::Timeout {
                    "Timeout"
                } else {
                    "UpstreamConnection"
                },
                "",
            );
            return Ok(json_response(
                StatusCode::BAD_GATEWAY,
                json!({"error":{"type":"api_connection_error","message":error.to_string()}}),
            ));
        }
    };
    let status = upstream.status();
    log.write("response", &status.to_string(), "", "");
    let mut response = Response::builder().status(status);
    for (name, value) in upstream.headers() {
        if !policy::hop_header(name.as_str()) && !["server", "date"].contains(&name.as_str()) {
            response.headers_mut().unwrap().append(name, value.clone());
        }
    }
    response
        .headers_mut()
        .unwrap()
        .insert(CONNECTION, HeaderValue::from_static("close"));
    let stream = futures_util::stream::unfold(
        Stream {
            upstream,
            capture: VecDeque::new(),
            log,
            state,
            status,
            responses: endpoint == Some("responses"),
            finished: false,
        },
        |mut stream| async move {
            match stream.upstream.next_chunk().await {
                Ok(Some(chunk)) => {
                    stream.capture.extend(&chunk);
                    let excess = stream
                        .capture
                        .len()
                        .saturating_sub(policy::MAX_RESPONSE_CAPTURE);
                    stream.capture.drain(..excess);
                    Some((Ok::<_, std::io::Error>(chunk), stream))
                }
                Ok(None) => {
                    stream.finish(true, "");
                    None
                }
                Err(_) => {
                    stream.finish(false, "UpstreamConnection");
                    Some((
                        Err(std::io::Error::new(
                            std::io::ErrorKind::ConnectionAborted,
                            "API response stream interrupted",
                        )),
                        stream,
                    ))
                }
            }
        },
    );
    Ok(response.body(Body::wrap_stream(stream)).unwrap())
}

struct Stream {
    upstream: http::Response,
    capture: VecDeque<u8>,
    log: Log,
    state: Arc<State>,
    status: u16,
    responses: bool,
    finished: bool,
}
impl Stream {
    fn finish(&mut self, complete: bool, error: &str) {
        if self.finished {
            return;
        }
        self.finished = true;
        let bytes = self.capture.iter().copied().collect::<Vec<_>>();
        self.log.write(
            "request_complete",
            &self.status.to_string(),
            error,
            &policy::usage_shape(&policy::usage(&bytes), complete),
        );
        if self.status == 200 && self.responses {
            let (id, calls) = policy::response_output(&bytes);
            self.log.write(
                "response_shape",
                &self.status.to_string(),
                "",
                &format!(
                    "id={},output={}",
                    i32::from(!id.is_empty()),
                    if calls.is_empty() {
                        "-".into()
                    } else {
                        calls
                            .iter()
                            .map(|v| string_or(&v["type"], "-"))
                            .collect::<Vec<_>>()
                            .join(",")
                    }
                ),
            );
            self.state.cache.lock().unwrap().put(&id, calls);
        }
    }
}
impl Drop for Stream {
    fn drop(&mut self) {
        self.finish(false, "ClientDisconnect");
    }
}
