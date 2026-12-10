//! Async HTTP/TLS transport with per-I/O timeouts, safe errors and stream reads.
//! TLS verification is always enabled. Upstream proxying deliberately ignores
//! ambient HTTP proxies/redirects, matching Python http.client; catalog fetching
//! retains ordinary system-proxy and redirect behavior.
use super::proxy_policy::{self, MAX_ERROR_INSPECT};
use hyper::body::Bytes;
use reqwest::{
    header::{HeaderMap, HeaderValue, ACCEPT_ENCODING, CONTENT_LENGTH},
    Client, Method, StatusCode,
};
use std::{
    collections::VecDeque,
    fmt,
    time::{Duration, Instant, SystemTime},
};

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Failure {
    InvalidUrl,
    InvalidHeader,
    Timeout,
    Connection,
    ConnectionRefused,
    Tls(&'static str),
    Decode,
    Status(u16),
}
impl fmt::Display for Failure {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::InvalidUrl => f.write_str("invalid API URL (expected http or https)"),
            Self::InvalidHeader => f.write_str("invalid API request header"),
            Self::Timeout => f.write_str("API request timed out"),
            Self::Connection => f.write_str("API connection failed"),
            Self::ConnectionRefused => f.write_str("API connection refused"),
            Self::Tls(reason) => write!(f, "API TLS verification failed: {reason}"),
            Self::Decode => f.write_str("invalid API JSON response"),
            Self::Status(status) => write!(
                f,
                "HTTP Error {status}: {}",
                StatusCode::from_u16(*status)
                    .ok()
                    .and_then(|s| s.canonical_reason())
                    .unwrap_or("Unknown")
            ),
        }
    }
}
impl std::error::Error for Failure {}
fn transport_error(error: reqwest::Error) -> Failure {
    use std::error::Error;
    if error.is_timeout() {
        return Failure::Timeout;
    }
    let mut cause: Option<&(dyn Error + 'static)> = Some(&error);
    while let Some(current) = cause {
        if let Some(error) = current.downcast_ref::<rustls::Error>() {
            return Failure::Tls(match error {
                rustls::Error::InvalidCertificate(rustls::CertificateError::UnknownIssuer) => {
                    "untrusted issuer"
                }
                rustls::Error::InvalidCertificate(rustls::CertificateError::NotValidForName) => {
                    "hostname mismatch"
                }
                rustls::Error::InvalidCertificate(rustls::CertificateError::Expired) => {
                    "expired certificate"
                }
                rustls::Error::InvalidCertificate(rustls::CertificateError::NotValidYet) => {
                    "certificate not valid yet"
                }
                _ => "invalid certificate or handshake",
            });
        }
        if current
            .downcast_ref::<std::io::Error>()
            .map(|e| e.kind() == std::io::ErrorKind::ConnectionRefused)
            .unwrap_or(false)
        {
            return Failure::ConnectionRefused;
        }
        // io::Error::source can skip its boxed leaf. Inspect that inner error
        // explicitly so TLS certificate failures retain a useful safe class.
        cause = current
            .downcast_ref::<std::io::Error>()
            .and_then(|e| e.get_ref().map(|e| e as &(dyn Error + 'static)))
            .or_else(|| current.source());
    }
    Failure::Connection
}
pub type Result<T> = std::result::Result<T, Failure>;

pub fn request_headers(headers: &HeaderMap, length: usize) -> HeaderMap {
    let mut result = HeaderMap::new();
    for (name, value) in headers {
        if !proxy_policy::hop_header(name.as_str()) {
            result.append(name, value.clone());
        }
    }
    result.insert(ACCEPT_ENCODING, HeaderValue::from_static("identity"));
    result.insert(
        CONTENT_LENGTH,
        HeaderValue::from_str(&length.to_string()).unwrap(),
    );
    result
}

pub fn upstream_url(base: &str, path: &str) -> Result<url::Url> {
    let mut url = parse_url(base)?;
    // Python's connection uses hostname/port, not URL userinfo or base query.
    let _ = url.set_username("");
    let _ = url.set_password(None);
    let joined = proxy_policy::upstream_path(base, path);
    let (path, query) = joined
        .split_once('?')
        .map(|(p, q)| (p, Some(q)))
        .unwrap_or((&joined, None));
    url.set_path(path);
    url.set_query(query);
    url.set_fragment(None);
    Ok(url)
}
fn parse_url(value: &str) -> Result<url::Url> {
    let url = url::Url::parse(value).map_err(|_| Failure::InvalidUrl)?;
    if !["http", "https"].contains(&url.scheme()) || url.host_str().is_none() {
        return Err(Failure::InvalidUrl);
    }
    Ok(url)
}

#[derive(Clone)]
pub struct HttpClient {
    client: Client,
    io_timeout: Duration,
}
impl HttpClient {
    pub fn upstream() -> Result<Self> {
        Self::new(false, Duration::from_secs(90))
    }
    pub fn catalog(io_timeout: Duration) -> Result<Self> {
        Self::new(true, io_timeout)
    }
    fn new(catalog: bool, io_timeout: Duration) -> Result<Self> {
        let mut builder = Client::builder()
            .use_rustls_tls()
            .tls_built_in_root_certs(false)
            .connect_timeout(io_timeout);
        for cert in super::tls::roots() {
            builder = builder.add_root_certificate(cert);
        }
        if !catalog {
            builder = builder
                .no_proxy()
                .redirect(reqwest::redirect::Policy::none());
        }
        let client = builder.build().map_err(transport_error)?;
        Ok(Self { client, io_timeout })
    }
    pub fn with_timeout(&self, io_timeout: Duration) -> Self {
        Self {
            client: self.client.clone(),
            io_timeout,
        }
    }
    pub async fn request(
        &self,
        method: Method,
        url: url::Url,
        body: Vec<u8>,
        headers: HeaderMap,
    ) -> Result<Response> {
        let response = tokio::time::timeout(
            self.io_timeout,
            self.client
                .request(method, url)
                .headers(headers)
                .body(body)
                .send(),
        )
        .await
        .map_err(|_| Failure::Timeout)?
        .map_err(transport_error)?;
        Ok(Response {
            inner: response,
            prefix: VecDeque::new(),
            io_timeout: self.io_timeout,
        })
    }
    pub async fn json(&self, url: &str, headers: HeaderMap) -> Result<serde_json::Value> {
        let mut response = self
            .request(Method::GET, parse_url(url)?, Vec::new(), headers)
            .await?;
        if !response.inner.status().is_success() {
            return Err(Failure::Status(response.status()));
        }
        let mut bytes = Vec::new();
        while let Some(chunk) = response.next_chunk().await? {
            bytes.extend_from_slice(&chunk);
        }
        cam_json::parse(&bytes).map_err(|_| Failure::Decode)
    }
    pub async fn request_with_retry<F: FnMut(RetryEvent)>(
        &self,
        method: Method,
        url: url::Url,
        body: Vec<u8>,
        headers: HeaderMap,
        mut on_retry: F,
    ) -> Result<Response> {
        let started = Instant::now();
        let mut attempts = 0u32;
        loop {
            let mut response = match self
                .request(method.clone(), url.clone(), body.clone(), headers.clone())
                .await
            {
                Ok(response) => response,
                Err(error) => {
                    attempts = attempts.saturating_add(1);
                    if attempts >= 3 {
                        return Err(error);
                    }
                    let delay =
                        Duration::from_secs_f64((0.5 * 2f64.powi((attempts - 1) as i32)).min(2.));
                    on_retry(RetryEvent {
                        status: None,
                        attempt: attempts,
                        delay,
                    });
                    tokio::time::sleep(delay).await;
                    continue;
                }
            };
            let inspected = if response.status() == 400 {
                response
                    .inspect(MAX_ERROR_INSPECT)
                    .await
                    .unwrap_or_default()
            } else {
                Vec::new()
            };
            let policy = match proxy_policy::retry_policy(response.status(), &inspected) {
                Some(policy) => policy,
                None => return Ok(response),
            };
            let retry_after = response
                .headers()
                .get("Retry-After")
                .and_then(|v| v.to_str().ok())
                .and_then(|v| proxy_policy::retry_after(v, SystemTime::now()));
            let random = uuid::Uuid::new_v4();
            let jitter = 0.8 + f64::from(random.as_bytes()[0]) / 255. * 0.4;
            let delay = match proxy_policy::retry_delay(
                policy,
                attempts,
                started.elapsed().as_secs_f64(),
                retry_after,
                jitter,
            ) {
                Some(delay) => Duration::from_secs_f64(delay),
                None => return Ok(response),
            };
            let status = response.status();
            while response.next_chunk().await?.is_some() {}
            drop(response);
            attempts = attempts.saturating_add(1);
            on_retry(RetryEvent {
                status: Some(status),
                attempt: attempts,
                delay,
            });
            tokio::time::sleep(delay).await;
        }
    }
}

#[derive(Clone, Copy, Debug)]
pub struct RetryEvent {
    pub status: Option<u16>,
    pub attempt: u32,
    pub delay: Duration,
}
pub struct Response {
    inner: reqwest::Response,
    prefix: VecDeque<Bytes>,
    io_timeout: Duration,
}
impl Response {
    pub fn status(&self) -> u16 {
        self.inner.status().as_u16()
    }
    pub fn headers(&self) -> &HeaderMap {
        self.inner.headers()
    }
    pub async fn next_chunk(&mut self) -> Result<Option<Bytes>> {
        if let Some(chunk) = self.prefix.pop_front() {
            return Ok(Some(chunk));
        }
        self.read_chunk().await
    }
    async fn read_chunk(&mut self) -> Result<Option<Bytes>> {
        tokio::time::timeout(self.io_timeout, self.inner.chunk())
            .await
            .map_err(|_| Failure::Timeout)?
            .map_err(transport_error)
    }
    async fn inspect(&mut self, limit: usize) -> Result<Vec<u8>> {
        let mut inspected = Vec::new();
        while inspected.len() < limit {
            let chunk = match self.read_chunk().await? {
                Some(chunk) => chunk,
                None => break,
            };
            inspected.extend_from_slice(&chunk[..chunk.len().min(limit - inspected.len())]);
            self.prefix.push_back(chunk);
        }
        Ok(inspected)
    }
}
