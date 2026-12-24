//! A small HTTP/1.1 server: the UI's app port behind Traefik and its ops
//! port for the kubelet and monitoring. One thread per connection, keep-alive,
//! request heads parsed by httparse, whole bodies read before the handler
//! runs (the UI's forms are a few bytes), whole answers written with their
//! length. The limits are those the Go server had: 10 seconds to send a
//! request's head, 2 minutes idle between requests, 1 MiB of head.
//!
//! Not supported, as nothing MainBus serves needs it: HTTP/2, upgrades,
//! ranges, streaming answers.

use std::io::{self, Read, Write};
use std::net::{SocketAddr, TcpListener, TcpStream, ToSocketAddrs};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Condvar, Mutex};
use std::time::{Duration, Instant, SystemTime};

/// One request, its body already read.
#[derive(Clone, Debug, Default)]
pub struct Request {
    pub method: String,
    /// The path, percent-decoded.
    pub path: String,
    /// The path as sent, escapes kept (Go's URL.EscapedPath): what an
    /// unclean-path redirect is computed from.
    pub raw_path: String,
    /// The query, as sent, without the ?.
    pub query: String,
    pub headers: Vec<(String, String)>,
    pub body: Vec<u8>,
}

impl Request {
    /// A request for target (a path with an optional query), as a test or
    /// the parser builds it. None if the path's escapes are broken.
    pub fn new(method: &str, target: &str) -> Option<Request> {
        let (path, query) = target.split_once('?').unwrap_or((target, ""));
        Some(Request {
            method: method.to_string(),
            path: crate::form::unescape(path, false)?,
            raw_path: path.to_string(),
            query: query.to_string(),
            ..Default::default()
        })
    }

    pub fn with_header(mut self, name: &str, value: &str) -> Self {
        self.headers.push((name.to_string(), value.to_string()));
        self
    }

    pub fn with_body(mut self, body: &[u8]) -> Self {
        self.body = body.to_vec();
        self
    }

    /// The first value of a header, "" if there is none (Go's Header.Get).
    pub fn header(&self, name: &str) -> &str {
        self.headers.iter().find(|(k, _)| k.eq_ignore_ascii_case(name)).map(|(_, v)| v.as_str()).unwrap_or("")
    }

    pub fn query_pairs(&self) -> Vec<(String, String)> {
        crate::form::parse_query(&self.query)
    }

    /// The first value of a query parameter, "" if there is none.
    pub fn query_value(&self, key: &str) -> String {
        crate::form::get(&self.query_pairs(), key).to_string()
    }

    /// A cookie's value from the Cookie headers, the first of that name.
    pub fn cookie(&self, name: &str) -> Option<String> {
        for (k, v) in &self.headers {
            if !k.eq_ignore_ascii_case("cookie") {
                continue;
            }
            for part in v.split(';') {
                if let Some((n, val)) = part.trim().split_once('=')
                    && n == name
                {
                    let val = val.strip_prefix('"').and_then(|s| s.strip_suffix('"')).unwrap_or(val);
                    return Some(val.to_string());
                }
            }
        }
        None
    }

    /// A value of a form body (application/x-www-form-urlencoded), "" if
    /// there is none or the body is another type (Go's PostFormValue).
    pub fn post_form_value(&self, key: &str) -> String {
        let ct = self.header("Content-Type");
        let media = ct.split(';').next().unwrap_or("").trim();
        if !media.eq_ignore_ascii_case("application/x-www-form-urlencoded") {
            return String::new();
        }
        let body = String::from_utf8_lossy(&self.body);
        crate::form::get(&crate::form::parse_query(&body), key).to_string()
    }
}

/// One answer, written whole.
#[derive(Clone, Debug)]
pub struct Response {
    pub status: u16,
    pub headers: Vec<(String, String)>,
    pub body: Vec<u8>,
}

impl Response {
    pub fn new(status: u16) -> Self {
        Response { status, headers: Vec::new(), body: Vec::new() }
    }

    /// Sets a header, replacing any of that name.
    pub fn set(&mut self, name: &str, value: &str) {
        self.headers.retain(|(k, _)| !k.eq_ignore_ascii_case(name));
        self.headers.push((name.to_string(), value.to_string()));
    }

    /// Adds a header next to any of that name (Set-Cookie).
    pub fn add(&mut self, name: &str, value: &str) {
        self.headers.push((name.to_string(), value.to_string()));
    }

    /// The first value of a header.
    pub fn header(&self, name: &str) -> Option<&str> {
        self.headers.iter().find(|(k, _)| k.eq_ignore_ascii_case(name)).map(|(_, v)| v.as_str())
    }

    /// Every value of a header.
    pub fn header_values(&self, name: &str) -> Vec<&str> {
        self.headers.iter().filter(|(k, _)| k.eq_ignore_ascii_case(name)).map(|(_, v)| v.as_str()).collect()
    }

    /// A plain-text error answer (Go's http.Error).
    pub fn text(status: u16, msg: &str) -> Self {
        let mut r = Response::new(status);
        r.set("Content-Type", "text/plain; charset=utf-8");
        r.set("X-Content-Type-Options", "nosniff");
        r.body = format!("{msg}\n").into_bytes();
        r
    }

    /// A redirect (Go's http.Redirect): a GET or HEAD gets a short HTML
    /// body with the link.
    pub fn redirect(req: &Request, location: &str, status: u16) -> Self {
        let mut r = Response::new(status);
        r.set("Location", location);
        if req.method == "GET" || req.method == "HEAD" {
            r.set("Content-Type", "text/html; charset=utf-8");
            r.body = format!("<a href=\"{}\">{}</a>.\n\n", html_escape(location), status_text(status)).into_bytes();
        }
        r
    }
}

/// Text for HTML: Go's html.EscapeString.
fn html_escape(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    for c in s.chars() {
        match c {
            '<' => out.push_str("&lt;"),
            '>' => out.push_str("&gt;"),
            '&' => out.push_str("&amp;"),
            '\'' => out.push_str("&#39;"),
            '"' => out.push_str("&#34;"),
            c => out.push(c),
        }
    }
    out
}

pub fn status_text(code: u16) -> &'static str {
    match code {
        100 => "Continue",
        200 => "OK",
        201 => "Created",
        204 => "No Content",
        301 => "Moved Permanently",
        302 => "Found",
        303 => "See Other",
        304 => "Not Modified",
        307 => "Temporary Redirect",
        400 => "Bad Request",
        401 => "Unauthorized",
        403 => "Forbidden",
        404 => "Not Found",
        405 => "Method Not Allowed",
        409 => "Conflict",
        411 => "Length Required",
        413 => "Request Entity Too Large",
        422 => "Unprocessable Entity",
        431 => "Request Header Fields Too Large",
        500 => "Internal Server Error",
        501 => "Not Implemented",
        502 => "Bad Gateway",
        503 => "Service Unavailable",
        _ => "",
    }
}

/// What answers requests. The server calls it from many threads.
pub trait Handler: Send + Sync {
    fn serve(&self, req: &Request) -> Response;
}

/// A connection the server can set read timeouts on: a TCP stream, or a
/// TLS stream in the tests.
pub trait Conn: Read + Write {
    fn set_read_timeout(&self, d: Option<Duration>) -> io::Result<()>;
}

impl Conn for TcpStream {
    fn set_read_timeout(&self, d: Option<Duration>) -> io::Result<()> {
        TcpStream::set_read_timeout(self, d)
    }
}

/// The limits of one server.
#[derive(Clone, Copy)]
pub struct Limits {
    /// To send a request's head, from its first byte.
    pub header_timeout: Duration,
    /// Between two requests on one connection.
    pub idle_timeout: Duration,
}

impl Default for Limits {
    fn default() -> Self {
        Limits { header_timeout: Duration::from_secs(10), idle_timeout: Duration::from_secs(120) }
    }
}

const MAX_HEAD: usize = (1 << 20) + 4096;
const MAX_BODY: usize = 10 << 20;
const MAX_HEADERS: usize = 128;
const MAX_TRAILERS: usize = 64;
/// Connections served at once; more wait in the kernel's backlog.
const MAX_CONNS: usize = 512;

/// Stops servers: no new connections, no new requests on idle ones, and a
/// count of the requests still being answered.
pub struct Stopper {
    stopping: AtomicBool,
    busy: Mutex<usize>,
    idle: Condvar,
}

impl Default for Stopper {
    fn default() -> Self {
        Self::new()
    }
}

impl Stopper {
    pub fn new() -> Self {
        Stopper { stopping: AtomicBool::new(false), busy: Mutex::new(0), idle: Condvar::new() }
    }

    pub fn stopping(&self) -> bool {
        self.stopping.load(Ordering::SeqCst)
    }

    /// Stops the servers listening on addrs: each accept loop is woken by a
    /// connection of its own and returns.
    pub fn stop(&self, addrs: &[SocketAddr]) {
        self.stopping.store(true, Ordering::SeqCst);
        for a in addrs {
            let mut a = *a;
            if a.ip().is_unspecified() {
                a.set_ip(if a.is_ipv4() { [127, 0, 0, 1].into() } else { std::net::Ipv6Addr::LOCALHOST.into() });
            }
            let _ = TcpStream::connect_timeout(&a, Duration::from_secs(1));
        }
    }

    /// Waits until no request is being answered, at most timeout. False if
    /// some still are.
    pub fn wait_idle(&self, timeout: Duration) -> bool {
        let busy = self.busy.lock().unwrap_or_else(|e| e.into_inner());
        let (busy, _) = self.idle.wait_timeout_while(busy, timeout, |n| *n > 0).unwrap_or_else(|e| e.into_inner());
        *busy == 0
    }

    fn enter(&self) -> Busy<'_> {
        *self.busy.lock().unwrap_or_else(|e| e.into_inner()) += 1;
        Busy(self)
    }
}

/// One request being answered; dropped (also by a panic) when it is done.
struct Busy<'a>(&'a Stopper);

impl Drop for Busy<'_> {
    fn drop(&mut self) {
        let mut n = self.0.busy.lock().unwrap_or_else(|e| e.into_inner());
        *n -= 1;
        if *n == 0 {
            self.0.idle.notify_all();
        }
    }
}

/// Listens on addr. Go's ":8080" (no host) means every address: IPv6 and
/// IPv4 where the pod has IPv6, IPv4 alone otherwise.
pub fn listen(addr: &str) -> io::Result<TcpListener> {
    if let Some(port) = addr.strip_prefix(':') {
        return TcpListener::bind(format!("[::]:{port}")).or_else(|_| TcpListener::bind(format!("0.0.0.0:{port}")));
    }
    let addrs: Vec<SocketAddr> = addr.to_socket_addrs()?.collect();
    TcpListener::bind(&addrs[..])
}

/// One active connection slot; dropped (also by a panic) when it ends.
struct Slot(Arc<(Mutex<usize>, Condvar)>);

impl Drop for Slot {
    fn drop(&mut self) {
        let (n, cv) = &*self.0;
        *n.lock().unwrap_or_else(|e| e.into_inner()) -= 1;
        cv.notify_one();
    }
}

/// Accepts connections until the stopper stops, each on a thread of its own.
pub fn serve(listener: TcpListener, handler: Arc<dyn Handler>, limits: Limits, stop: Arc<Stopper>) {
    let slots = Arc::new((Mutex::new(0usize), Condvar::new()));
    let mut backoff = Duration::from_millis(5);
    loop {
        {
            let (n, cv) = &*slots;
            let mut n = n.lock().unwrap_or_else(|e| e.into_inner());
            while *n >= MAX_CONNS {
                n = cv.wait(n).unwrap_or_else(|e| e.into_inner());
            }
        }
        let conn = listener.accept();
        if stop.stopping() {
            return;
        }
        let (conn, _) = match conn {
            Ok(c) => c,
            Err(_) => {
                // Too many open files and the like: wait, as Go's server does.
                std::thread::sleep(backoff);
                backoff = (backoff * 2).min(Duration::from_secs(1));
                continue;
            }
        };
        backoff = Duration::from_millis(5);
        let (handler, stop) = (handler.clone(), stop.clone());
        *slots.0.lock().unwrap_or_else(|e| e.into_inner()) += 1;
        let slot = Slot(slots.clone());
        std::thread::spawn(move || {
            let _slot = slot;
            let _ = conn.set_nodelay(true);
            serve_conn(conn, &*handler, &limits, &stop);
        });
    }
}

enum ReadError {
    /// The connection closed or timed out between requests: nothing to say.
    Gone,
    /// A broken request: answer with this status and close.
    Bad(u16, &'static str),
}

/// Serves the requests of one connection until it closes, breaks, idles out
/// or the server stops.
pub fn serve_conn<C: Conn>(mut conn: C, handler: &dyn Handler, limits: &Limits, stop: &Stopper) {
    let mut buf: Vec<u8> = Vec::new();
    let mut first = true;
    loop {
        let req = read_request(&mut conn, &mut buf, first, limits);
        first = false;
        let (req, keep_alive) = match req {
            Ok(r) => r,
            Err(ReadError::Gone) => return,
            Err(ReadError::Bad(status, msg)) => {
                let body = format!("{status} {msg}");
                let _ = write!(
                    conn,
                    "HTTP/1.1 {status} {}\r\nContent-Type: text/plain; charset=utf-8\r\nConnection: close\r\n\r\n{body}",
                    status_text(status)
                );
                let _ = conn.flush();
                return;
            }
        };
        let resp = {
            let _busy = stop.enter();
            handler.serve(&req)
        };
        let close = !keep_alive || stop.stopping();
        if write_response(&mut conn, &req, &resp, close).is_err() || close {
            return;
        }
    }
}

/// Reads into buf until it holds a whole head, within the deadline.
fn fill<C: Conn>(conn: &mut C, buf: &mut Vec<u8>, deadline: Instant) -> Result<usize, ReadError> {
    let left = deadline.saturating_duration_since(Instant::now());
    if left.is_zero() {
        return Err(ReadError::Gone);
    }
    conn.set_read_timeout(Some(left)).map_err(|_| ReadError::Gone)?;
    let mut chunk = [0u8; 8192];
    match conn.read(&mut chunk) {
        Ok(0) | Err(_) => Err(ReadError::Gone),
        Ok(n) => {
            buf.extend_from_slice(&chunk[..n]);
            Ok(n)
        }
    }
}

/// RFC 9110 optional whitespace (SP and HTAB only).
fn trim_ows(s: &str) -> &str {
    s.trim_matches([' ', '\t'])
}

fn read_request<C: Conn>(
    conn: &mut C,
    buf: &mut Vec<u8>,
    first: bool,
    limits: &Limits,
) -> Result<(Request, bool), ReadError> {
    // Between requests the idle timeout runs; from the first byte of a
    // request (from the connection on the first), the header timeout.
    if buf.is_empty() && !first {
        fill(conn, buf, Instant::now() + limits.idle_timeout)?;
    }
    let deadline = Instant::now() + limits.header_timeout;
    let (head_len, mut req, version) = loop {
        let mut headers = [httparse::EMPTY_HEADER; MAX_HEADERS];
        let mut parsed = httparse::Request::new(&mut headers);
        match parsed.parse(buf) {
            Ok(httparse::Status::Complete(n)) => {
                let target = parsed.path.unwrap_or("");
                let req = request_from(parsed.method.unwrap_or(""), target, parsed.headers)
                    .ok_or(ReadError::Bad(400, "Bad Request"))?;
                break (n, req, parsed.version.unwrap_or(1));
            }
            Ok(httparse::Status::Partial) => {
                if buf.len() > MAX_HEAD {
                    return Err(ReadError::Bad(431, "Request Header Fields Too Large"));
                }
                fill(conn, buf, deadline)?;
            }
            Err(httparse::Error::TooManyHeaders) => return Err(ReadError::Bad(431, "Request Header Fields Too Large")),
            Err(_) => return Err(ReadError::Bad(400, "Bad Request")),
        }
    };
    buf.drain(..head_len);
    let hosts: Vec<&str> =
        req.headers.iter().filter(|(k, _)| k.eq_ignore_ascii_case("host")).map(|(_, v)| v.as_str()).collect();
    if version == 1 {
        if hosts.is_empty() {
            return Err(ReadError::Bad(400, "Bad Request: missing required Host header"));
        }
        if hosts.len() > 1 || trim_ows(hosts[0]).is_empty() {
            return Err(ReadError::Bad(400, "Bad Request"));
        }
    }
    let mut conn_close = false;
    let mut conn_keep_alive = false;
    for (k, v) in &req.headers {
        if !k.eq_ignore_ascii_case("connection") {
            continue;
        }
        for tok in v.split(',') {
            let tok = trim_ows(tok);
            if tok.eq_ignore_ascii_case("close") {
                conn_close = true;
            } else if tok.eq_ignore_ascii_case("keep-alive") {
                conn_keep_alive = true;
            }
        }
    }
    let keep_alive = if version == 1 { !conn_close } else { conn_keep_alive && !conn_close };

    // The body: by Content-Length or chunked, whole, before the handler.
    let tes: Vec<&str> = req
        .headers
        .iter()
        .filter(|(k, _)| k.eq_ignore_ascii_case("transfer-encoding"))
        .map(|(_, v)| v.as_str())
        .collect();
    let lengths: Vec<&str> = req
        .headers
        .iter()
        .filter(|(k, _)| k.eq_ignore_ascii_case("content-length"))
        .map(|(_, v)| trim_ows(v))
        .collect();
    let body_deadline = Instant::now() + limits.idle_timeout;
    if !tes.is_empty() {
        if version == 0 || !lengths.is_empty() {
            return Err(ReadError::Bad(400, "Bad Request"));
        }
        let mut codings = Vec::new();
        for v in tes {
            for part in v.split(',') {
                let tok = trim_ows(part);
                if tok.is_empty() {
                    return Err(ReadError::Bad(400, "Bad Request"));
                }
                codings.push(tok);
            }
        }
        if codings.len() != 1 || !codings[0].eq_ignore_ascii_case("chunked") {
            return Err(ReadError::Bad(501, "Not Implemented"));
        }
        continue_if_expected(conn, &req, version)?;
        req.body = read_chunked(conn, buf, body_deadline)?;
    } else if let Some(first_len) = lengths.first() {
        if lengths.iter().any(|l| l != first_len) {
            return Err(ReadError::Bad(400, "Bad Request"));
        }
        // Digits only, as Go's ParseUint: Rust's parse would take "+5".
        if first_len.is_empty() || !first_len.bytes().all(|b| b.is_ascii_digit()) {
            return Err(ReadError::Bad(400, "Bad Request"));
        }
        let n: usize = first_len.parse().map_err(|_| ReadError::Bad(400, "Bad Request"))?;
        if n > MAX_BODY {
            return Err(ReadError::Bad(413, "Request Entity Too Large"));
        }
        if n > 0 {
            continue_if_expected(conn, &req, version)?;
        }
        while buf.len() < n {
            fill(conn, buf, body_deadline)?;
        }
        req.body = buf.drain(..n).collect();
    }
    Ok((req, keep_alive))
}

fn continue_if_expected<C: Conn>(conn: &mut C, req: &Request, version: u8) -> Result<(), ReadError> {
    if version == 1 && req.header("Expect").eq_ignore_ascii_case("100-continue") {
        conn.write_all(b"HTTP/1.1 100 Continue\r\n\r\n").map_err(|_| ReadError::Gone)?;
        conn.flush().map_err(|_| ReadError::Gone)?;
    }
    Ok(())
}

fn read_line<C: Conn>(conn: &mut C, buf: &mut Vec<u8>, deadline: Instant) -> Result<String, ReadError> {
    loop {
        if let Some(i) = buf.windows(2).position(|w| w == b"\r\n") {
            let line: Vec<u8> = buf.drain(..i + 2).take(i).collect();
            return String::from_utf8(line).map_err(|_| ReadError::Bad(400, "Bad Request"));
        }
        if buf.len() > 4096 {
            return Err(ReadError::Bad(400, "Bad Request"));
        }
        fill(conn, buf, deadline)?;
    }
}

fn read_chunked<C: Conn>(conn: &mut C, buf: &mut Vec<u8>, deadline: Instant) -> Result<Vec<u8>, ReadError> {
    let mut body = Vec::new();
    loop {
        let line = read_line(conn, buf, deadline)?;
        // RFC 9112, section 7.1: the size starts the line, and only BWS may
        // follow it (before ";" or the end, as Go's reader allows).
        let size = line.split(';').next().unwrap_or("").trim_end_matches([' ', '\t']);
        // Hex digits only: from_str_radix would take a sign.
        if size.is_empty() || !size.bytes().all(|b| b.is_ascii_hexdigit()) {
            return Err(ReadError::Bad(400, "Bad Request"));
        }
        let size = usize::from_str_radix(size, 16).map_err(|_| ReadError::Bad(400, "Bad Request"))?;
        if size == 0 {
            // Trailers, up to the empty line.
            let mut trailers = 0;
            while !read_line(conn, buf, deadline)?.is_empty() {
                trailers += 1;
                if trailers > MAX_TRAILERS {
                    return Err(ReadError::Bad(431, "Request Header Fields Too Large"));
                }
            }
            return Ok(body);
        }
        if size > MAX_BODY || body.len() > MAX_BODY - size {
            return Err(ReadError::Bad(413, "Request Entity Too Large"));
        }
        let need = size.checked_add(2).ok_or(ReadError::Bad(413, "Request Entity Too Large"))?;
        while buf.len() < need {
            fill(conn, buf, deadline)?;
        }
        body.extend(buf.drain(..size));
        if buf.drain(..2).as_slice() != b"\r\n" {
            return Err(ReadError::Bad(400, "Bad Request"));
        }
    }
}

fn request_from(method: &str, target: &str, headers: &[httparse::Header]) -> Option<Request> {
    // The absolute form a proxy may send: keep the path only.
    let target = match target.strip_prefix("http://").or_else(|| target.strip_prefix("https://")) {
        Some(rest) => rest.find('/').map(|i| &rest[i..]).unwrap_or("/"),
        None => target,
    };
    if !target.starts_with('/') {
        return None;
    }
    let mut req = Request::new(method, target)?;
    for h in headers {
        req.headers.push((h.name.to_string(), String::from_utf8_lossy(h.value).into_owned()));
    }
    Some(req)
}

fn write_response<C: Conn>(conn: &mut C, req: &Request, resp: &Response, close: bool) -> io::Result<()> {
    let mut head = format!("HTTP/1.1 {} {}\r\n", resp.status, status_text(resp.status));
    for (k, v) in &resp.headers {
        // A header value never ends a line: CR and LF become spaces.
        head.push_str(&format!("{k}: {}\r\n", v.replace(['\r', '\n'], " ")));
    }
    if resp.header("Date").is_none() {
        head.push_str(&format!("Date: {}\r\n", crate::clock::http_date(SystemTime::now())));
    }
    let bodyless = resp.status == 204 || resp.status == 304;
    if !bodyless && resp.header("Content-Length").is_none() {
        head.push_str(&format!("Content-Length: {}\r\n", resp.body.len()));
    }
    if close {
        head.push_str("Connection: close\r\n");
    }
    head.push_str("\r\n");
    let mut out = head.into_bytes();
    if req.method != "HEAD" && !bodyless {
        out.extend_from_slice(&resp.body);
    }
    conn.write_all(&out)?;
    conn.flush()
}

/// As Go's ServeMux: a request whose path, as sent, is not clean is sent to
/// its clean form with a 307 (the method and body are kept). Go cleans the
/// escaped path, so an escaped slash or backslash never becomes a separator,
/// and the Location carries no character a browser would read as another
/// host (/\evil.example is //evil.example to a browser).
pub fn clean_redirect(req: &Request) -> Option<Response> {
    let clean = clean_path(&req.raw_path);
    if clean == req.raw_path {
        return None;
    }
    let q = if req.query.is_empty() { String::new() } else { format!("?{}", req.query) };
    Some(Response::redirect(req, &format!("{}{q}", crate::form::escaped_path(&clean)), 307))
}

/// Go's ServeMux cleanPath: one slash between segments, no . or ..
/// segments, a trailing slash kept.
pub fn clean_path(p: &str) -> String {
    if p.is_empty() {
        return "/".to_string();
    }
    let mut parts: Vec<&str> = Vec::new();
    for seg in p.split('/') {
        match seg {
            "" | "." => {}
            ".." => {
                parts.pop();
            }
            s => parts.push(s),
        }
    }
    let mut out = format!("/{}", parts.join("/"));
    if p.ends_with('/') && out != "/" {
        out.push('/');
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::{BufRead, BufReader};

    #[test]
    fn clean_path_like_go() {
        for (p, want) in [
            ("/", "/"),
            ("", "/"),
            ("//", "/"),
            ("/a//b", "/a/b"),
            ("/a/./b/", "/a/b/"),
            ("/a/../b", "/b"),
            ("/../x", "/x"),
            ("/static/", "/static/"),
        ] {
            assert_eq!(clean_path(p), want, "{p}");
        }
    }

    #[test]
    fn cookies_and_forms() {
        let r = Request::new("POST", "/x?a=1")
            .unwrap()
            .with_header("Cookie", "a=1; mainbus_ui_session=\"v.s\"; b=2")
            .with_header("Content-Type", "application/x-www-form-urlencoded; charset=utf-8")
            .with_body(b"name=web+2&x=%2F");
        assert_eq!(r.cookie("mainbus_ui_session").as_deref(), Some("v.s"));
        assert_eq!(r.cookie("none"), None);
        assert_eq!(r.post_form_value("name"), "web 2");
        assert_eq!(r.post_form_value("a"), "");
        assert_eq!(r.query_value("a"), "1");
        let r = r.with_header("content-type", "text/plain");
        // The first Content-Type counts, as in Go.
        assert_eq!(r.post_form_value("name"), "web 2");
    }

    struct Echo;
    impl Handler for Echo {
        fn serve(&self, req: &Request) -> Response {
            let mut r = Response::new(200);
            r.set("Content-Type", "text/plain");
            r.body = format!("{} {} {} {}", req.method, req.path, req.query, String::from_utf8_lossy(&req.body))
                .into_bytes();
            r
        }
    }

    fn start(limits: Limits) -> SocketAddr {
        let l = listen("127.0.0.1:0").unwrap();
        let addr = l.local_addr().unwrap();
        std::thread::spawn(move || serve(l, Arc::new(Echo), limits, Arc::new(Stopper::new())));
        addr
    }

    fn read_answer(r: &mut BufReader<TcpStream>) -> (String, Vec<String>, String) {
        let mut status = String::new();
        r.read_line(&mut status).unwrap();
        let mut headers = Vec::new();
        let mut len = 0;
        loop {
            let mut l = String::new();
            r.read_line(&mut l).unwrap();
            let l = l.trim_end().to_string();
            if l.is_empty() {
                break;
            }
            if let Some(v) = l.strip_prefix("Content-Length: ") {
                len = v.parse().unwrap();
            }
            headers.push(l);
        }
        let mut body = vec![0; len];
        r.read_exact(&mut body).unwrap();
        (status.trim_end().to_string(), headers, String::from_utf8(body).unwrap())
    }

    #[test]
    fn keep_alive_bodies_and_errors() {
        let addr = start(Limits::default());
        let mut s = TcpStream::connect(addr).unwrap();
        s.write_all(
            b"POST /a%2Fb?x=1 HTTP/1.1\r\nHost: h\r\nContent-Length: 5\r\n\r\nhello\
              POST /c HTTP/1.1\r\nHost: h\r\nTransfer-Encoding: chunked\r\n\r\n3\r\nabc\r\n2\r\nde\r\n0\r\n\r\n\
              HEAD /d HTTP/1.1\r\nHost: h\r\n\r\n",
        )
        .unwrap();
        let mut r = BufReader::new(s.try_clone().unwrap());
        let (st, h, body) = read_answer(&mut r);
        assert_eq!(st, "HTTP/1.1 200 OK");
        assert_eq!(body, "POST /a/b x=1 hello");
        assert!(h.iter().any(|l| l.starts_with("Date: ")));
        let (_, _, body) = read_answer(&mut r);
        assert_eq!(body, "POST /c  abcde");
        // HEAD: the length of the body, no body.
        let mut status = String::new();
        r.read_line(&mut status).unwrap();
        assert_eq!(status, "HTTP/1.1 200 OK\r\n");

        let mut s = TcpStream::connect(addr).unwrap();
        s.write_all(b"GET / HTTP/1.1\r\n\r\n").unwrap();
        let mut out = String::new();
        s.read_to_string(&mut out).unwrap();
        assert!(out.starts_with("HTTP/1.1 400 Bad Request\r\n"), "{out}");
        assert!(out.ends_with("400 Bad Request: missing required Host header"), "{out}");

        // A length or chunk size with a sign is no number.
        for req in [
            &b"POST / HTTP/1.1\r\nHost: h\r\nContent-Length: +5\r\n\r\nhello"[..],
            &b"POST / HTTP/1.1\r\nHost: h\r\nTransfer-Encoding: chunked\r\n\r\n+3\r\nabc\r\n0\r\n\r\n"[..],
        ] {
            let mut s = TcpStream::connect(addr).unwrap();
            s.write_all(req).unwrap();
            let mut out = String::new();
            s.read_to_string(&mut out).unwrap();
            assert!(out.starts_with("HTTP/1.1 400 Bad Request\r\n"), "{out}");
        }

        let mut s = TcpStream::connect(addr).unwrap();
        s.write_all(b"GET / HTTP/1.1\r\nHost: h\r\nConnection: close\r\n\r\n").unwrap();
        let mut out = String::new();
        s.read_to_string(&mut out).unwrap();
        assert!(out.contains("Connection: close\r\n"), "{out}");
    }

    #[test]
    fn a_slow_head_is_cut_off() {
        let addr = start(Limits { header_timeout: Duration::from_millis(200), idle_timeout: Duration::from_secs(5) });
        let mut s = TcpStream::connect(addr).unwrap();
        s.write_all(b"GET / HTTP/1.1\r\n").unwrap();
        s.set_read_timeout(Some(Duration::from_secs(5))).unwrap();
        let t = Instant::now();
        let mut out = Vec::new();
        let _ = s.read_to_end(&mut out);
        assert!(out.is_empty());
        assert!(t.elapsed() < Duration::from_secs(3));
    }

    #[test]
    fn stop_waits_for_requests_in_flight() {
        struct Slow;
        impl Handler for Slow {
            fn serve(&self, _: &Request) -> Response {
                std::thread::sleep(Duration::from_millis(300));
                Response::new(204)
            }
        }
        let l = listen("127.0.0.1:0").unwrap();
        let addr = l.local_addr().unwrap();
        let stop = Arc::new(Stopper::new());
        let st = stop.clone();
        let server = std::thread::spawn(move || serve(l, Arc::new(Slow), Limits::default(), st));
        let mut s = TcpStream::connect(addr).unwrap();
        s.write_all(b"GET / HTTP/1.1\r\nHost: h\r\n\r\n").unwrap();
        std::thread::sleep(Duration::from_millis(100));
        stop.stop(&[addr]);
        server.join().unwrap();
        assert!(stop.wait_idle(Duration::from_secs(5)));
        let mut out = String::new();
        s.read_to_string(&mut out).unwrap();
        assert!(out.starts_with("HTTP/1.1 204 No Content\r\n") && out.contains("Connection: close"), "{out}");
    }

    #[test]
    fn chunked_overflow_and_trailer_bounds() {
        let addr = start(Limits::default());
        for hex in ["ffffffffffffffff", "fffffffffffffffe"] {
            let mut s = TcpStream::connect(addr).unwrap();
            let req = format!("POST / HTTP/1.1\r\nHost: h\r\nTransfer-Encoding: chunked\r\n\r\n1\r\na\r\n{hex}\r\n");
            s.write_all(req.as_bytes()).unwrap();
            let mut out = String::new();
            s.read_to_string(&mut out).unwrap();
            assert!(out.starts_with("HTTP/1.1 413 Request Entity Too Large\r\n"), "{hex}: {out}");
        }

        let mut trailers = String::new();
        for i in 0..=MAX_TRAILERS {
            trailers.push_str(&format!("X-T-{i}: v\r\n"));
        }
        let req = format!("POST / HTTP/1.1\r\nHost: h\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n{trailers}\r\n");
        let mut s = TcpStream::connect(addr).unwrap();
        s.write_all(req.as_bytes()).unwrap();
        let mut out = String::new();
        s.read_to_string(&mut out).unwrap();
        assert!(out.starts_with("HTTP/1.1 431 Request Header Fields Too Large\r\n"), "{out}");
    }

    #[test]
    fn chunk_size_takes_no_leading_whitespace() {
        // RFC 9112, section 7.1: the size starts the line; only BWS may come
        // before ";". Trailing whitespace is tolerated, as Go's reader does.
        let addr = start(Limits::default());
        let send = |req: &[u8]| {
            let mut s = TcpStream::connect(addr).unwrap();
            s.write_all(req).unwrap();
            let mut out = String::new();
            s.read_to_string(&mut out).unwrap();
            out
        };
        for line in [" 3", "\t3", " 3 ;x=1"] {
            let req = format!(
                "POST / HTTP/1.1\r\nHost: h\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n{line}\r\nabc\r\n0\r\n\r\n"
            );
            let out = send(req.as_bytes());
            assert!(out.starts_with("HTTP/1.1 400 Bad Request\r\n"), "{line:?}: {out}");
        }
        for line in ["3", "3 ", "3\t;x=1", "3 ; x=1"] {
            let req = format!(
                "POST / HTTP/1.1\r\nHost: h\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n{line}\r\nabc\r\n0\r\n\r\n"
            );
            let out = send(req.as_bytes());
            assert!(out.starts_with("HTTP/1.1 200 OK\r\n") && out.ends_with("abc"), "{line:?}: {out}");
        }
    }

    #[test]
    fn slot_releases_on_panic() {
        let slots = Arc::new((Mutex::new(1usize), Condvar::new()));
        let s = slots.clone();
        let _ = std::panic::catch_unwind(std::panic::AssertUnwindSafe(move || {
            let _slot = Slot(s);
            panic!("boom");
        }));
        assert_eq!(*slots.0.lock().unwrap(), 0);

        struct Flaky;
        impl Handler for Flaky {
            fn serve(&self, req: &Request) -> Response {
                if req.path == "/panic" {
                    panic!("handler failed");
                }
                Response::new(204)
            }
        }
        let l = listen("127.0.0.1:0").unwrap();
        let addr = l.local_addr().unwrap();
        let stop = Arc::new(Stopper::new());
        let st = stop.clone();
        let server = std::thread::spawn(move || serve(l, Arc::new(Flaky), Limits::default(), st));

        let mut s = TcpStream::connect(addr).unwrap();
        s.write_all(b"GET /panic HTTP/1.1\r\nHost: h\r\n\r\n").unwrap();
        let mut buf = Vec::new();
        let _ = s.read_to_end(&mut buf);

        let mut s = TcpStream::connect(addr).unwrap();
        s.write_all(b"GET /ok HTTP/1.1\r\nHost: h\r\nConnection: close\r\n\r\n").unwrap();
        let mut out = String::new();
        s.read_to_string(&mut out).unwrap();
        assert!(out.starts_with("HTTP/1.1 204 No Content\r\n"), "{out}");

        stop.stop(&[addr]);
        server.join().unwrap();
        assert!(stop.wait_idle(Duration::from_secs(5)));
    }

    #[test]
    fn framing_validation_rejects_ambiguous_headers() {
        let addr = start(Limits::default());
        let send = |raw: &[u8]| {
            let mut s = TcpStream::connect(addr).unwrap();
            s.write_all(raw).unwrap();
            let mut out = String::new();
            s.read_to_string(&mut out).unwrap();
            out
        };

        // Empty Transfer-Encoding followed by chunked + Content-Length (TE.CL smuggling): 400.
        let out = send(
            b"POST / HTTP/1.1\r\nHost: h\r\nTransfer-Encoding:\r\nTransfer-Encoding: chunked\r\nContent-Length: 5\r\n\r\nhello",
        );
        assert!(out.starts_with("HTTP/1.1 400 Bad Request\r\n"), "{out}");

        // Empty Transfer-Encoding without Content-Length: 400.
        let out =
            send(b"POST / HTTP/1.1\r\nHost: h\r\nTransfer-Encoding:\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n");
        assert!(out.starts_with("HTTP/1.1 400 Bad Request\r\n"), "{out}");

        // Second Transfer-Encoding header with unsupported coding: 501.
        let out = send(
            b"POST / HTTP/1.1\r\nHost: h\r\nTransfer-Encoding: chunked\r\nTransfer-Encoding: gzip\r\n\r\n0\r\n\r\n",
        );
        assert!(out.starts_with("HTTP/1.1 501 Not Implemented\r\n"), "{out}");

        // Transfer-Encoding on HTTP/1.0: 400.
        let out = send(b"POST / HTTP/1.0\r\nHost: h\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n");
        assert!(out.starts_with("HTTP/1.1 400 Bad Request\r\n"), "{out}");

        // Duplicate or whitespace-only Host on HTTP/1.1: 400.
        for bad_host in
            [&b"GET / HTTP/1.1\r\nHost: a\r\nHost: b\r\n\r\n"[..], &b"GET / HTTP/1.1\r\nHost:   \r\n\r\n"[..]]
        {
            let out = send(bad_host);
            assert!(out.starts_with("HTTP/1.1 400 Bad Request\r\n"), "{out}");
        }

        // Second Connection header carrying close overrides keep-alive and closes socket.
        let out = send(b"GET / HTTP/1.1\r\nHost: h\r\nConnection: keep-alive\r\nConnection: close\r\n\r\n");
        assert!(out.starts_with("HTTP/1.1 200 OK\r\n") && out.contains("Connection: close\r\n"), "{out}");
    }
}
