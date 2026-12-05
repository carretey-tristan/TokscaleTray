//! Fast reader for Claude Code / Claude Desktop transcripts, Codex rollouts and Antigravity databases (data.py calls it).
//!
//! Usage: tokscale-reader <since_ms> <claude_projects_dir> <codex_home> <gemini_dir> <cache_file>
//! Prints {"claude": [[ts, entrypoint, model, session, cwd, input, output, thinking, cache_read, write_5m, write_1h]],
//!         "codex":  [[ts, model, session, cwd, input, output, reasoning, cache_read, cache_write]],
//!         "antigravity": [[ts, model, session, project, input, output, reasoning, cache_read, cache_write]]}
//! Pricing and client names stay in data.py. Same rules as data.read_claude / data.read_codex: files are taken in
//! sorted path order and the first copy of a message wins. Files are parsed in parallel, then merged in that order.

use std::collections::{HashMap, HashSet};
use std::fs::{self, File};
use std::io::{BufRead, BufReader, BufWriter, Read, Write};
use std::path::{Path, PathBuf};

use memchr::memmem;
use rayon::prelude::*;
use serde::{Deserialize, Serialize};
use serde_json::json;

// ---------- files ----------

struct Src {
    path: PathBuf,
    key: String,
    size: u64,
    mtime: i64,
}

fn mtime_of(m: &fs::Metadata) -> i64 {
    m.modified().ok().and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok()).map_or(0, |d| d.as_millis() as i64)
}

/// Files under `dir` whose name ends with `suffix`, modified at or after `since_ms`, sorted by path.
fn files(dir: &Path, suffix: &str, since_ms: i64, recursive: bool) -> Vec<Src> {
    fn walk(dir: &Path, suffix: &str, recursive: bool, out: &mut Vec<Src>) {
        let Ok(entries) = fs::read_dir(dir) else { return };
        for e in entries.flatten() {
            let path = e.path();
            if path.is_dir() {
                if recursive {
                    walk(&path, suffix, recursive, out);
                }
                continue;
            }
            let key = path.to_string_lossy().into_owned();
            if !key.ends_with(suffix) {
                continue;
            }
            let Ok(m) = e.metadata() else { continue };
            out.push(Src { path, key, size: m.len(), mtime: mtime_of(&m) });
        }
    }
    let mut out = Vec::new();
    walk(dir, suffix, recursive, &mut out);
    out.retain(|f| f.mtime >= since_ms);
    out.sort_by(|a, b| a.key.cmp(&b.key));
    out
}

// ---------- per-file cache: rows of a file are reused while its size and mtime are unchanged ----------

const CACHE_VERSION: u32 = 1; // bump when the parsing rules change

type Rows = Vec<(Option<String>, serde_json::Value)>;

#[derive(Serialize, Deserialize)]
struct Entry {
    size: u64,
    mtime: i64,
    rows: Rows,
}

#[derive(Serialize, Deserialize, Default)]
struct Cache {
    version: u32,
    files: HashMap<String, Entry>,
}

fn load_cache(p: &Path) -> Cache {
    fs::read(p).ok().and_then(|b| serde_json::from_slice::<Cache>(&b).ok())
        .filter(|c| c.version == CACHE_VERSION).unwrap_or_default()
}

/// Rows of every file (cached ones reused, others parsed in parallel with since = 0), plus the parsed entries.
fn rows_of(srcs: &[Src], cache: &Cache, parse: fn(&Path, i64) -> Rows) -> (Vec<Rows>, Vec<(String, Entry)>) {
    let results: Vec<(Rows, Option<Entry>)> = srcs.par_iter().map(|f| match cache.files.get(&f.key) {
        Some(e) if e.size == f.size && e.mtime == f.mtime => (e.rows.clone(), None),
        _ => {
            let rows = parse(&f.path, 0);
            (rows.clone(), Some(Entry { size: f.size, mtime: f.mtime, rows }))
        }
    }).collect();
    let mut fresh = Vec::new();
    let rows = results.into_iter().zip(srcs).map(|((rows, e), f)| {
        if let Some(e) = e {
            fresh.push((f.key.clone(), e));
        }
        rows
    }).collect();
    (rows, fresh)
}

/// Atomic write (the tray and the dashboard may run the reader at the same time).
fn save_cache(p: &Path, cache: &Cache) {
    let tmp = p.with_extension(format!("{}.tmp", std::process::id()));
    if fs::write(&tmp, serde_json::to_vec(cache).unwrap_or_default()).is_ok() {
        let _ = fs::rename(&tmp, p);
    }
}

/// Calls `f` on each line (without the newline) of a .jsonl or zstd-compressed .jsonl.zst.
/// Stops quietly at a truncated archive or invalid UTF-8, like data._lines.
fn for_each_line(p: &Path, mut f: impl FnMut(&[u8])) {
    let Ok(file) = File::open(p) else { return };
    let src: Box<dyn Read> = if p.to_string_lossy().ends_with(".zst") {
        match ruzstd::decoding::StreamingDecoder::new(BufReader::new(file)) {
            Ok(d) => Box::new(d),
            Err(_) => return,
        }
    } else {
        Box::new(file)
    };
    let mut r = BufReader::with_capacity(1 << 20, src);
    let mut buf = Vec::with_capacity(1 << 16);
    loop {
        buf.clear();
        match r.read_until(b'\n', &mut buf) {
            Ok(0) | Err(_) => return,
            Ok(_) => {}
        }
        if std::str::from_utf8(&buf).is_err() {
            return;
        }
        f(&buf);
    }
}

fn iso_ms(s: &str) -> Option<i64> {
    Some(chrono::DateTime::parse_from_rfc3339(s).ok()?.timestamp_millis())
}

fn n(v: Option<i64>) -> i64 {
    v.unwrap_or(0)
}

// ---------- Claude ----------

#[derive(Deserialize)]
struct ClaudeLine {
    timestamp: Option<String>,
    message: Option<ClaudeMsg>,
    uuid: Option<String>,
    entrypoint: Option<String>,
    #[serde(rename = "sessionId")]
    session_id: Option<String>,
    cwd: Option<String>,
}

#[derive(Deserialize)]
struct ClaudeMsg {
    id: Option<String>,
    model: Option<String>,
    usage: Option<ClaudeUsage>,
}

#[derive(Deserialize, Default)]
#[serde(default)]
struct ClaudeUsage {
    input_tokens: Option<i64>,
    output_tokens: Option<i64>,
    cache_read_input_tokens: Option<i64>,
    cache_creation_input_tokens: Option<i64>,
    cache_creation: Option<CacheCreation>,
    output_tokens_details: Option<OutputDetails>,
}

#[derive(Deserialize, Default)]
#[serde(default)]
struct CacheCreation {
    ephemeral_1h_input_tokens: Option<i64>,
}

#[derive(Deserialize, Default)]
#[serde(default)]
struct OutputDetails {
    thinking_tokens: Option<i64>,
}

/// (dedupe key, row) for each assistant response with usage in one transcript.
fn claude_file(p: &Path, since_ms: i64) -> Vec<(Option<String>, serde_json::Value)> {
    let usage = memmem::Finder::new(b"\"usage\"");
    let mut out = Vec::new();
    for_each_line(p, |line| {
        if usage.find(line).is_none() {
            return;
        }
        let Ok(o) = serde_json::from_slice::<ClaudeLine>(line) else { return };
        let Some(ts) = o.timestamp.as_deref().and_then(iso_ms) else { return };
        let Some(msg) = o.message else { return };
        let Some(u) = msg.usage else { return };
        let model = msg.model.unwrap_or_else(|| "unknown".into());
        if ts < since_ms || model.starts_with('<') {
            return; // <synthetic> messages have no real usage
        }
        let w1h = n(u.cache_creation.and_then(|c| c.ephemeral_1h_input_tokens));
        let w5m = n(u.cache_creation_input_tokens) - w1h;
        let think = n(u.output_tokens_details.and_then(|d| d.thinking_tokens));
        let row = json!([ts, o.entrypoint.unwrap_or_default(), model, o.session_id.unwrap_or_default(),
                         o.cwd.unwrap_or_default(), n(u.input_tokens), n(u.output_tokens), think,
                         n(u.cache_read_input_tokens), w5m, w1h]);
        out.push((msg.id.or(o.uuid), row));
    });
    out
}

// ---------- Codex ----------

#[derive(Deserialize)]
struct CodexLine {
    #[serde(rename = "type")]
    kind: Option<String>,
    timestamp: Option<String>,
    payload: Option<CodexPayload>,
}

#[derive(Deserialize, Default)]
#[serde(default)]
struct CodexPayload {
    session_id: Option<String>,
    id: Option<String>,
    cwd: Option<String>,
    model: Option<String>,
    response_id: Option<String>,
    usage: Option<CodexUsage>,
}

#[derive(Deserialize, Default)]
#[serde(default)]
struct CodexUsage {
    input_tokens: Option<i64>,
    cached_input_tokens: Option<i64>,
    output_tokens: Option<i64>,
    cache_write_input_tokens: Option<i64>,
    reasoning_output_tokens: Option<i64>,
}

fn codex_file(p: &Path, since_ms: i64) -> Vec<(Option<String>, serde_json::Value)> {
    let finders = [memmem::Finder::new(b"\"session_meta\""), memmem::Finder::new(b"\"turn_context\""),
                   memmem::Finder::new(b"\"token_usage_record\"")];
    let name = p.file_name().map(|s| s.to_string_lossy().into_owned()).unwrap_or_default();
    let (mut model, mut session, mut cwd) = ("unknown".to_string(), name.split('.').next().unwrap_or("").to_string(), String::new());
    let mut out = Vec::new();
    let nonempty = |s: &Option<String>| s.as_ref().filter(|v| !v.is_empty()).cloned();
    for_each_line(p, |line| {
        if !finders.iter().any(|f| f.find(line).is_some()) {
            return;
        }
        let Ok(o) = serde_json::from_slice::<CodexLine>(line) else { return };
        let pl = o.payload.unwrap_or_default();
        match o.kind.as_deref() {
            Some("session_meta") => {
                session = nonempty(&pl.session_id).or_else(|| nonempty(&pl.id)).unwrap_or(session.clone());
                cwd = pl.cwd.unwrap_or(cwd.clone());
            }
            Some("turn_context") => {
                model = nonempty(&pl.model).unwrap_or(model.clone());
                cwd = pl.cwd.unwrap_or(cwd.clone());
            }
            Some("token_usage_record") => {
                let Some(ts) = o.timestamp.as_deref().and_then(iso_ms) else { return };
                if ts < since_ms {
                    return;
                }
                let u = pl.usage.unwrap_or_default();
                let cached = n(u.cached_input_tokens);
                let row = json!([ts, model, session, cwd, n(u.input_tokens) - cached, n(u.output_tokens),
                                 n(u.reasoning_output_tokens), cached, n(u.cache_write_input_tokens)]);
                out.push((pl.response_id, row));
            }
            _ => {}
        }
    });
    out
}

// ---------- Antigravity: protobuf blobs in SQLite (field numbers as in data.read_antigravity) ----------

#[derive(Clone, Copy)]
enum Pb<'a> {
    Int(u64),
    Bytes(&'a [u8]),
}

/// (field, value) pairs of a protobuf message; stops at a truncated value or an unknown wire type, like data._pb_fields.
fn pb_fields(buf: &[u8]) -> Vec<(u64, Pb<'_>)> {
    let n = buf.len();
    let varint = |i: &mut usize| -> Option<u64> {
        let (mut v, mut shift) = (0u64, 0u32);
        while *i < n {
            let b = buf[*i];
            *i += 1;
            if shift < 64 {
                v |= u64::from(b & 0x7f) << shift;
            }
            if b < 0x80 {
                return Some(v);
            }
            shift += 7;
        }
        None
    };
    let (mut i, mut out) = (0usize, Vec::new());
    while i < n {
        let Some(tag) = varint(&mut i) else { break };
        match tag & 7 {
            0 => match varint(&mut i) {
                Some(v) => out.push((tag >> 3, Pb::Int(v))),
                None => break,
            },
            2 => {
                let Some(len) = varint(&mut i) else { break };
                let end = i.saturating_add(len as usize);
                out.push((tag >> 3, Pb::Bytes(&buf[i..end.min(n)])));
                i = end;
            }
            w @ (1 | 5) => {
                let end = i + if w == 1 { 8 } else { 4 };
                let v = buf[i..end.min(n)].iter().rev().fold(0u64, |a, &b| a << 8 | u64::from(b));
                out.push((tag >> 3, Pb::Int(v)));
                i = end;
            }
            _ => break,
        }
    }
    out
}

/// First value at a nested field path: intermediate values are messages, the last one an int or bytes (data._pb).
fn pb_get<'a>(buf: &'a [u8], path: &[u64], want_int: bool) -> Option<Pb<'a>> {
    let mut cur = buf;
    for (depth, field) in path.iter().enumerate() {
        let int = want_int && depth + 1 == path.len();
        let (_, v) = pb_fields(cur).into_iter()
            .find(|(k, v)| k == field && matches!((v, int), (Pb::Int(_), true) | (Pb::Bytes(_), false)))?;
        match v {
            Pb::Bytes(b) if depth + 1 < path.len() => cur = b,
            v => return Some(v),
        }
    }
    None
}

fn pb_bytes<'a>(buf: &'a [u8], path: &[u64]) -> &'a [u8] {
    match pb_get(buf, path, false) {
        Some(Pb::Bytes(b)) => b,
        _ => &[],
    }
}

fn pb_int(buf: &[u8], path: &[u64]) -> Option<i64> {
    match pb_get(buf, path, true) {
        Some(Pb::Int(v)) => Some(v as i64),
        _ => None,
    }
}

fn pb_str(buf: &[u8], path: &[u64]) -> String {
    std::str::from_utf8(pb_bytes(buf, path)).map(|s| s.trim().to_string()).unwrap_or_default()
}

/// google.protobuf.Timestamp → ms; None when absent or zero.
fn pb_ts(buf: &[u8]) -> Option<i64> {
    let s = pb_int(buf, &[1]).filter(|&s| s != 0)?;
    Some(s * 1000 + pb_int(buf, &[2]).unwrap_or(0) / 1_000_000)
}

/// urllib.parse.unquote: %XX → bytes, then UTF-8 with replacement characters.
fn unquote(s: &str) -> String {
    let (b, mut out, mut i) = (s.as_bytes(), Vec::with_capacity(s.len()), 0);
    while i < b.len() {
        let hex = |c: u8| (c as char).to_digit(16);
        match (b[i], b.get(i + 1).copied().and_then(hex), b.get(i + 2).copied().and_then(hex)) {
            (b'%', Some(h), Some(l)) => {
                out.push((h * 16 + l) as u8);
                i += 3;
            }
            (c, _, _) => {
                out.push(c);
                i += 1;
            }
        }
    }
    String::from_utf8_lossy(&out).into_owned()
}

fn antigravity_file(p: &Path, _since: i64) -> Rows {
    use rusqlite::{types::ValueRef, OpenFlags, OptionalExtension};
    let Ok(conn) = rusqlite::Connection::open_with_flags(p, OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX)
    else { return Vec::new() };
    let _ = conn.busy_timeout(std::time::Duration::from_secs(5));
    let blob = |r: &rusqlite::Row, i: usize| match r.get_ref(i) {
        Ok(ValueRef::Blob(b)) | Ok(ValueRef::Text(b)) => b.to_vec(),
        _ => Vec::new(),
    };
    let query = || -> rusqlite::Result<(Vec<(i64, Vec<u8>)>, Vec<u8>, Vec<Vec<u8>>)> {
        let gens = conn.prepare("SELECT idx, data FROM gen_metadata ORDER BY idx")?
            .query_map([], |r| Ok((r.get::<_, i64>(0)?, blob(r, 1))))?.collect::<Result<_, _>>()?;
        let meta = conn.query_row("SELECT data FROM trajectory_metadata_blob LIMIT 1", [], |r| Ok(blob(r, 0)))
            .optional()?.unwrap_or_default();
        let steps = conn.prepare("SELECT metadata FROM steps WHERE step_type = 15 AND metadata IS NOT NULL")?
            .query_map([], |r| Ok(blob(r, 0)))?.collect::<Result<_, _>>()?;
        Ok((gens, meta, steps))
    };
    let Ok((gens, meta, steps)) = query() else { return Vec::new() };

    let db_mtime = fs::metadata(p).map_or(0, |m| mtime_of(&m));
    let session_ts = pb_ts(pb_bytes(&meta, &[2])).unwrap_or(db_mtime);
    let uri = pb_str(&meta, &[1, 1]);
    let project = if uri.starts_with("file:") {
        unquote(uri.strip_prefix("file:///").unwrap_or(&uri)).replace('/', "\\")
    } else {
        String::new()
    };
    let (mut by_resp, mut by_idx) = (HashMap::new(), HashMap::new());
    for m in &steps {
        if let Some(ts) = pb_ts(pb_bytes(m, &[1])) {
            let rid = pb_str(m, &[9, 11]);
            if !rid.is_empty() {
                by_resp.insert(rid, ts);
            }
            if let Some(gi) = pb_int(m, &[20, 3]) {
                by_idx.insert(gi, ts);
            }
        }
    }
    // rows without #19 inherit the model another row of the same file paired with their display label
    let mut label_model: HashMap<String, String> = HashMap::new();
    for (_, b) in &gens {
        let (m19, m21) = (pb_str(b, &[1, 19]), pb_str(b, &[1, 21]));
        if !m19.is_empty() && !m21.is_empty() && m19.to_lowercase() != "gemini-default" {
            label_model.entry(m21).or_insert(m19);
        }
    }
    let session = p.file_stem().map(|s| s.to_string_lossy().into_owned()).unwrap_or_default();
    let mut out = Vec::new();
    for (idx, b) in &gens {
        let chat = pb_bytes(b, &[1]);
        let usage = pb_bytes(chat, &[4]);
        if usage.is_empty() {
            continue;
        }
        let g = |f| pb_int(usage, &[f]).unwrap_or(0);
        let (inp, total_out, cw, cr, reasoning, resp_out) = (g(2), g(3), g(4), g(5), g(9), g(10));
        let o = if resp_out != 0 { resp_out } else { (total_out - reasoning).max(0) };
        if inp == 0 && o == 0 && cr == 0 && cw == 0 && reasoning == 0 {
            continue;
        }
        let rid = pb_str(usage, &[11]);
        let ts = pb_ts(pb_bytes(chat, &[9, 4])).or_else(|| by_resp.get(&rid).copied())
            .or_else(|| by_idx.get(idx).copied()).unwrap_or(session_ts);
        let m19 = pb_str(chat, &[19]);
        let model = Some(m19.clone()).filter(|m| !m.is_empty() && m.to_lowercase() != "gemini-default")
            .or_else(|| label_model.get(&pb_str(chat, &[21])).cloned())
            .or_else(|| Some(m19).filter(|m| !m.is_empty()))
            .unwrap_or_else(|| "unknown".into());
        let row = json!([ts, model, session, project, inp, o, reasoning, cr, cw]);
        out.push((Some(rid).filter(|r| !r.is_empty()), row));
    }
    out
}

// ---------- merge ----------

/// Per-file rows in file order; the first row of each key wins (keyless rows all kept) and rows before `since` drop.
/// `dedupe_first`: a row before `since` still claims its key (Antigravity's rule; Claude / Codex filter first).
fn merge(parts: Vec<Rows>, since: i64, dedupe_first: bool) -> Vec<serde_json::Value> {
    let mut seen = HashSet::new();
    let recent = |row: &serde_json::Value| row[0].as_i64().map_or(false, |ts| ts >= since);
    parts.into_iter().flatten()
        .filter(|(k, row)| {
            if !dedupe_first && !recent(row) {
                return false;
            }
            k.as_ref().map_or(true, |k| seen.insert(k.clone())) && recent(row)
        })
        .map(|(_, row)| row)
        .collect()
}

fn main() {
    let args: Vec<String> = std::env::args().collect();
    if args.len() != 6 {
        eprintln!("usage: tokscale-reader <since_ms> <claude_projects_dir> <codex_home> <gemini_dir> <cache_file>");
        std::process::exit(2);
    }
    let since: i64 = args[1].parse().unwrap_or(0);
    let (claude_dir, codex_home, gemini_dir, cache_path) =
        (Path::new(&args[2]), Path::new(&args[3]), Path::new(&args[4]), Path::new(&args[5]));

    let claude_files = files(claude_dir, ".jsonl", since, true);
    // same group order as data.read_codex: sessions/*.jsonl, sessions/*.jsonl.zst, then archived_sessions
    let codex_files: Vec<Src> = ["sessions", "archived_sessions"].iter()
        .flat_map(|d| [".jsonl", ".jsonl.zst"].map(|ext| files(&codex_home.join(d), ext, since, true)))
        .flatten().collect();
    // same list and order as data.ANTIGRAVITY_APPS: agent, CLI, IDE
    let mut agy_files: Vec<Src> = ["antigravity", "antigravity-cli", "antigravity-ide"].iter()
        .flat_map(|d| files(&gemini_dir.join(d).join("conversations"), ".db", i64::MIN, false)).collect();
    for f in &mut agy_files {
        // SQLite WAL: new rows can sit in the -wal file while the .db itself is untouched
        if let Ok(m) = fs::metadata(format!("{}-wal", f.key)) {
            f.size += m.len();
            f.mtime = f.mtime.max(mtime_of(&m));
        }
    }
    agy_files.retain(|f| f.mtime >= since);

    let mut cache = load_cache(cache_path);
    let ((claude_rows, claude_new), ((codex_rows, codex_new), (agy_rows, agy_new))) = rayon::join(
        || rows_of(&claude_files, &cache, claude_file),
        || rayon::join(|| rows_of(&codex_files, &cache, codex_file), || rows_of(&agy_files, &cache, antigravity_file)),
    );
    let (claude, codex, agy) =
        (merge(claude_rows, since, false), merge(codex_rows, since, false), merge(agy_rows, since, true));

    let pruned = since == 0 && {
        // a full scan lists every file: forget the ones that are gone
        let live: HashSet<&str> = claude_files.iter().chain(&codex_files).chain(&agy_files).map(|f| f.key.as_str()).collect();
        let before = cache.files.len();
        cache.files.retain(|k, _| live.contains(k.as_str()));
        cache.files.len() != before
    };
    if pruned || !claude_new.is_empty() || !codex_new.is_empty() || !agy_new.is_empty() {
        cache.version = CACHE_VERSION;
        cache.files.extend(claude_new.into_iter().chain(codex_new).chain(agy_new));
        save_cache(cache_path, &cache);
    }

    let mut w = BufWriter::new(std::io::stdout().lock());
    serde_json::to_writer(&mut w, &json!({"claude": claude, "codex": codex, "antigravity": agy})).expect("stdout");
    w.flush().expect("stdout");
}
