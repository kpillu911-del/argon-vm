/**
 * Argon AI — Free Serverless Backend (Cloudflare Worker)
 * Zero dependencies, zero credit card required on Cloudflare Workers Free tier.
 *
 * Endpoints:
 *   GET  /health
 *   POST /api/chat
 *   GET  /api/memory | POST /api/memory | DELETE /api/memory?key=...
 *   GET  /api/reminders/check | POST /api/reminders | POST /api/reminders/done
 *   GET  /api/video/jobs | POST /api/video/jobs | GET /api/video/jobs/:id
 *   POST /api/video/jobs/claim | POST /api/video/jobs/:id/complete
 *   POST /api/sites | GET /site/:id (Free static HTML hosting for Website Artifacts)
 *   POST /api/files | GET /file/:id.mp4 (Public MP4 upload & streaming via KV chunks)
 *   POST /api/vm/exec | POST /api/vm/run | POST /api/vm/claim | POST /api/vm/:id/complete
 */

const EPHEMERAL_STORE = new Map();
const FILE_CHUNK_BYTES = 1024 * 1024; // 1 MiB per KV chunk (well under KV 25 MiB cap)
const FILE_TTL_SEC = 60 * 60 * 24 * 7; // 7 days

const SENSITIVE_PATTERN = /\b(pin|upipin|mpin|atm|password|passwd|passcode|otp|cvv|cvc|netbanking|aadhaar|aadhar|api_key|apikey|secret)\b/i;

function jsonResponse(data, status = 200) {
  return new Response(JSON.stringify(data, null, 2), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Access-Control-Allow-Origin": "*",
      "Access-Control-Allow-Methods": "GET, POST, DELETE, OPTIONS",
      "Access-Control-Allow-Headers": "Content-Type, X-API-Key, X-Argon-Token, Authorization"
    }
  });
}

async function kvGetJson(env, key, fallback) {
  if (env.ARGON_KV) {
    const raw = await env.ARGON_KV.get(key);
    if (!raw) return fallback;
    try { return JSON.parse(raw); } catch { return fallback; }
  }
  return EPHEMERAL_STORE.has(key) ? EPHEMERAL_STORE.get(key) : fallback;
}

async function kvPutJson(env, key, value, ttlSec = 0) {
  if (env.ARGON_KV) {
    const opts = ttlSec > 0 ? { expirationTtl: ttlSec } : undefined;
    await env.ARGON_KV.put(key, JSON.stringify(value), opts);
    return true;
  }
  EPHEMERAL_STORE.set(key, value);
  return false;
}

function isAuthorized(request, env) {
  if (!env.ARGON_ACCESS_TOKEN) return true;
  const tok = request.headers.get("X-Argon-Token") || "";
  return tok === env.ARGON_ACCESS_TOKEN;
}

async function handleChatProxy(request, env) {
  const body = await request.json().catch(() => ({}));
  const provider = (body.provider || "gemini").toLowerCase();
  const model = body.model || (provider === "groq" ? "llama-3.3-70b-versatile" : "gemini-2.5-flash");
  const systemPrompt = body.systemPrompt || "Tum Argon AI ho. Short aur natural Hinglish me jawab do.";
  const prompt = (body.prompt || "").trim();
  const history = Array.isArray(body.history) ? body.history : [];
  const maxTokens = Number(body.maxTokens || 600);

  if (!prompt) return jsonResponse({ error: "prompt is required" }, 400);

  const callerKey = request.headers.get("X-API-Key") || "";
  if (provider === "gemini") {
    const apiKey = callerKey || env.GEMINI_API_KEY || "";
    if (!apiKey) return jsonResponse({ error: "Missing Gemini API key (X-API-Key header or GEMINI_API_KEY secret)" }, 400);

    const contents = history.map((h) => ({
      role: h.role === "assistant" ? "model" : "user",
      parts: [{ text: String(h.content || "") }]
    }));
    contents.push({ role: "user", parts: [{ text: prompt }] });

    const upstream = await fetch(
      `https://generativelanguage.googleapis.com/v1beta/models/${encodeURIComponent(model)}:generateContent`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json", "x-goog-api-key": apiKey },
        body: JSON.stringify({
          system_instruction: { parts: [{ text: systemPrompt }] },
          contents,
          generationConfig: { temperature: 0.7, maxOutputTokens: maxTokens }
        })
      }
    );
    const resJson = await upstream.json().catch(() => ({}));
    if (!upstream.ok) return jsonResponse({ error: "Gemini error", status: upstream.status, detail: resJson }, upstream.status);

    const text = resJson?.candidates?.[0]?.content?.parts?.map((p) => p.text || "").join("\n").trim() || "";
    return jsonResponse({ ok: true, provider: "gemini", model, text });
  }

  const isGroq = provider === "groq";
  const endpoint = isGroq
    ? "https://api.groq.com/openai/v1/chat/completions"
    : "https://openrouter.ai/api/v1/chat/completions";
  const apiKey = callerKey || (isGroq ? env.GROQ_API_KEY : env.OPENROUTER_API_KEY) || "";
  if (!apiKey) return jsonResponse({ error: `Missing ${provider} API key` }, 400);

  const messages = [
    { role: "system", content: systemPrompt },
    ...history.map((h) => ({ role: h.role === "assistant" ? "assistant" : "user", content: String(h.content || "") })),
    { role: "user", content: prompt }
  ];

  const upstream = await fetch(endpoint, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "Authorization": `Bearer ${apiKey}`
    },
    body: JSON.stringify({ model, messages, max_tokens: maxTokens, temperature: 0.7 })
  });
  const resJson = await upstream.json().catch(() => ({}));
  if (!upstream.ok) return jsonResponse({ error: `${provider} error`, status: upstream.status, detail: resJson }, upstream.status);

  const text = resJson?.choices?.[0]?.message?.content?.trim() || "";
  return jsonResponse({ ok: true, provider, model, text });
}

async function handleMemory(request, env, url) {
  const userId = url.searchParams.get("userId") || "default";
  const kvKey = `memory:${userId}`;
  const list = await kvGetJson(env, kvKey, []);

  if (request.method === "GET") {
    return jsonResponse({ ok: true, userId, count: list.length, items: list, persistent: Boolean(env.ARGON_KV) });
  }

  if (request.method === "POST") {
    const body = await request.json().catch(() => ({}));
    const key = String(body.key || "").trim();
    const value = String(body.value || "").trim();
    const category = String(body.category || "NOTE").trim();
    if (!key || !value) return jsonResponse({ error: "key and value required" }, 400);
    if (SENSITIVE_PATTERN.test(`${key} ${value}`)) {
      return jsonResponse({ error: "Blocked: PIN/Password/OTP/API key cannot be saved in cloud memory." }, 403);
    }
    const filtered = list.filter((m) => m.key !== key);
    filtered.unshift({ key, value, category, updatedAt: Date.now() });
    const persistent = await kvPutJson(env, kvKey, filtered.slice(0, 100));
    return jsonResponse({ ok: true, saved: key, persistent });
  }

  if (request.method === "DELETE") {
    const key = url.searchParams.get("key") || "";
    const filtered = key ? list.filter((m) => m.key !== key) : [];
    await kvPutJson(env, kvKey, filtered);
    return jsonResponse({ ok: true, remaining: filtered.length });
  }

  return jsonResponse({ error: "Method not allowed" }, 405);
}

async function handleReminders(request, env, url, path) {
  const userId = url.searchParams.get("userId") || "default";
  const kvKey = `reminders:${userId}`;
  const list = await kvGetJson(env, kvKey, []);
  const now = Date.now();

  if (path === "/api/reminders/check" && request.method === "GET") {
    const due = list.filter((r) => !r.done && Number(r.triggerAtMs) <= now);
    const upcoming = list.filter((r) => !r.done && Number(r.triggerAtMs) > now);
    return jsonResponse({ ok: true, serverTimeMs: now, dueCount: due.length, due, upcomingCount: upcoming.length });
  }

  if (path === "/api/reminders" && request.method === "POST") {
    const body = await request.json().catch(() => ({}));
    const title = String(body.title || "").trim();
    const triggerAtMs = Number(body.triggerAtMs || (now + 15 * 60_000));
    if (!title) return jsonResponse({ error: "title is required" }, 400);
    const item = {
      id: body.id || `rem_${now}_${Math.floor(Math.random() * 1000)}`,
      title,
      triggerAtMs,
      done: false,
      createdAt: now
    };
    list.push(item);
    await kvPutJson(env, kvKey, list.slice(-100));
    return jsonResponse({ ok: true, reminder: item }, 201);
  }

  if (path === "/api/reminders/done" && request.method === "POST") {
    const body = await request.json().catch(() => ({}));
    const id = String(body.id || "");
    const updated = list.map((r) => (String(r.id) === id ? { ...r, done: true } : r));
    await kvPutJson(env, kvKey, updated);
    return jsonResponse({ ok: true, id, done: true });
  }

  return jsonResponse({ error: "Not found" }, 404);
}

async function handleVideoJobs(request, env, path) {
  const kvKey = "video:jobs";
  const jobs = await kvGetJson(env, kvKey, []);
  const now = Date.now();

  if (path === "/api/video/jobs" && request.method === "GET") {
    return jsonResponse({ ok: true, count: jobs.length, jobs: jobs.slice(0, 25) });
  }

  if (path === "/api/video/jobs" && request.method === "POST") {
    const body = await request.json().catch(() => ({}));
    const job = {
      id: `vid_${now}_${Math.floor(Math.random() * 1000)}`,
      title: String(body.title || "Argon Video").slice(0, 120),
      voiceScript: String(body.voiceScript || ""),
      srt: String(body.srt || ""),
      scenes: Array.isArray(body.scenes) ? body.scenes : [],
      status: "queued",
      outputUrl: null,
      error: null,
      createdAt: now,
      updatedAt: now
    };
    jobs.unshift(job);
    await kvPutJson(env, kvKey, jobs.slice(0, 50));
    return jsonResponse({ ok: true, jobId: job.id, status: job.status, message: "Queued for VM/Cloud FFmpeg worker." }, 201);
  }

  if (path === "/api/video/jobs/claim" && request.method === "POST") {
    const idx = jobs.findIndex((j) => j.status === "queued");
    if (idx < 0) return jsonResponse({ ok: true, job: null, message: "No queued jobs" });
    jobs[idx].status = "processing";
    jobs[idx].updatedAt = now;
    await kvPutJson(env, kvKey, jobs);
    return jsonResponse({ ok: true, job: jobs[idx] });
  }

  const completeMatch = path.match(/^\/api\/video\/jobs\/([^/]+)\/complete$/);
  if (completeMatch && request.method === "POST") {
    const jobId = completeMatch[1];
    const body = await request.json().catch(() => ({}));
    const idx = jobs.findIndex((j) => j.id === jobId);
    if (idx < 0) return jsonResponse({ error: "Job not found" }, 404);
    jobs[idx].status = body.error ? "failed" : "completed";
    jobs[idx].outputUrl = body.outputUrl || null;
    jobs[idx].error = body.error || null;
    jobs[idx].updatedAt = now;
    await kvPutJson(env, kvKey, jobs);
    return jsonResponse({ ok: true, job: jobs[idx] });
  }

  const getOneMatch = path.match(/^\/api\/video\/jobs\/([^/]+)$/);
  if (getOneMatch && request.method === "GET") {
    const job = jobs.find((j) => j.id === getOneMatch[1]);
    if (!job) return jsonResponse({ error: "Job not found" }, 404);
    return jsonResponse({ ok: true, job });
  }

  return jsonResponse({ error: "Not found" }, 404);
}

async function handleSites(request, env, url, path) {
  if (path === "/api/sites" && request.method === "POST") {
    const body = await request.json().catch(() => ({}));
    const html = String(body.html || "").trim();
    const title = String(body.title || "Argon Site").slice(0, 80);
    if (!html) return jsonResponse({ error: "html is required" }, 400);
    const id = `site_${Date.now().toString(36)}_${Math.floor(Math.random() * 999)}`;
    await kvPutJson(env, `site:${id}`, { id, title, html, createdAt: Date.now() });
    const siteUrl = `${url.origin}/site/${id}`;
    return jsonResponse({ ok: true, id, url: siteUrl }, 201);
  }

  const siteMatch = path.match(/^\/site\/([a-zA-Z0-9_-]+)$/);
  if (siteMatch && request.method === "GET") {
    const data = await kvGetJson(env, `site:${siteMatch[1]}`, null);
    if (!data || !data.html) {
      return new Response("<h1>404 - Site not found</h1>", { status: 404, headers: { "Content-Type": "text/html; charset=utf-8" } });
    }
    return new Response(data.html, {
      status: 200,
      headers: { "Content-Type": "text/html; charset=utf-8", "Cache-Control": "public, max-age=300" }
    });
  }
  return jsonResponse({ error: "Not found" }, 404);
}

async function kvPutBytes(env, key, bytes) {
  if (env.ARGON_KV) {
    await env.ARGON_KV.put(key, bytes, { expirationTtl: FILE_TTL_SEC });
    return true;
  }
  EPHEMERAL_STORE.set(key, bytes);
  return false;
}

async function kvGetBytes(env, key) {
  if (env.ARGON_KV) {
    const buf = await env.ARGON_KV.get(key, "arrayBuffer");
    return buf ? new Uint8Array(buf) : null;
  }
  const val = EPHEMERAL_STORE.get(key);
  return val instanceof Uint8Array ? val : null;
}

function base64ToBytes(b64) {
  const clean = String(b64 || "")
    .replace(/^data:[^;]+;base64,/, "")
    .replace(/\s+/g, "");
  if (!clean) return new Uint8Array(0);
  const pad = clean.endsWith("==") ? 2 : clean.endsWith("=") ? 1 : 0;
  const maxLen = Math.max(0, Math.floor((clean.length * 3) / 4) - pad);
  const out = new Uint8Array(maxLen);
  const sliceChars = 65536; // multiple of 4
  let offset = 0;
  for (let i = 0; i < clean.length; i += sliceChars) {
    const bin = atob(clean.slice(i, i + sliceChars));
    for (let j = 0; j < bin.length; j++) {
      out[offset++] = bin.charCodeAt(j);
    }
  }
  return offset === out.length ? out : out.subarray(0, offset);
}

function parseByteRange(rangeHeader, totalSize) {
  if (!rangeHeader || !rangeHeader.startsWith("bytes=") || totalSize <= 0) return null;
  const spec = rangeHeader.slice(6).split(",")[0].trim();
  const dash = spec.indexOf("-");
  if (dash < 0) return null;
  const startStr = spec.slice(0, dash).trim();
  const endStr = spec.slice(dash + 1).trim();
  let start = 0;
  let end = totalSize - 1;
  if (startStr === "") {
    const suffix = Number(endStr);
    if (!Number.isFinite(suffix) || suffix <= 0) return null;
    start = Math.max(0, totalSize - suffix);
  } else {
    start = Number(startStr);
    end = endStr === "" ? totalSize - 1 : Number(endStr);
  }
  if (!Number.isFinite(start) || !Number.isFinite(end) || start < 0 || start >= totalSize || end < start) {
    return null;
  }
  return { start, end: Math.min(end, totalSize - 1) };
}

async function handleFiles(request, env, url, path) {
  if (path === "/api/files" && request.method === "POST") {
    const body = await request.json().catch(() => ({}));
    const rawB64 = String(body.dataBase64 || body.base64 || body.data || "").trim();
    if (!rawB64) return jsonResponse({ error: "dataBase64 is required" }, 400);

    let bytes;
    try {
      bytes = base64ToBytes(rawB64);
    } catch (e) {
      return jsonResponse({ error: "Invalid base64 payload", detail: String(e) }, 400);
    }
    if (!bytes.length) return jsonResponse({ error: "Empty file payload" }, 400);

    const contentType = String(body.contentType || body.mimeType || "video/mp4").trim() || "video/mp4";
    const requestedId = String(body.uploadId || body.id || "")
      .replace(/[^a-zA-Z0-9_-]/g, "")
      .slice(0, 64);
    const id = requestedId || `vid_${Date.now().toString(36)}_${Math.floor(Math.random() * 10000)}`;
    const filename = String(body.filename || `${id}.mp4`).replace(/[^a-zA-Z0-9._-]/g, "_").slice(0, 120);

    const isChunkedUpload = Number.isInteger(body.chunkIndex) && Number.isInteger(body.totalChunks) && body.totalChunks > 1;
    if (isChunkedUpload) {
      const idx = Number(body.chunkIndex);
      const totalChunks = Number(body.totalChunks);
      if (idx < 0 || idx >= totalChunks || totalChunks > 64) {
        return jsonResponse({ error: "Invalid chunkIndex or totalChunks" }, 400);
      }
      const persistent = await kvPutBytes(env, `file:${id}:chunk:${idx}`, bytes);
      const stateKey = `file:${id}:upload`;
      const state = await kvGetJson(env, stateKey, { chunks: {} });
      state.chunks[String(idx)] = bytes.length;
      await kvPutJson(env, stateKey, state, FILE_TTL_SEC);

      const receivedCount = Object.keys(state.chunks).length;
      if (receivedCount < totalChunks) {
        return jsonResponse({
          ok: true,
          id,
          chunkIndex: idx,
          receivedChunks: receivedCount,
          totalChunks,
          complete: false,
          persistent
        }, 202);
      }

      const chunkSizes = [];
      let totalSize = 0;
      for (let c = 0; c < totalChunks; c++) {
        const sz = Number(state.chunks[String(c)] || 0);
        chunkSizes.push(sz);
        totalSize += sz;
      }
      const meta = {
        id,
        filename,
        contentType,
        size: totalSize,
        chunkCount: totalChunks,
        chunkSizes,
        createdAt: Date.now()
      };
      await kvPutJson(env, `file:${id}:meta`, meta, FILE_TTL_SEC);
      const publicUrl = `${url.origin}/file/${id}.mp4`;
      return jsonResponse({ ok: true, id, filename, contentType, size: totalSize, chunkCount: totalChunks, complete: true, persistent, url: publicUrl }, 201);
    }

    const chunkCount = Math.max(1, Math.ceil(bytes.length / FILE_CHUNK_BYTES));
    const chunkSizes = [];
    let persistent = true;
    for (let i = 0; i < chunkCount; i++) {
      const start = i * FILE_CHUNK_BYTES;
      const slice = bytes.subarray(start, Math.min(bytes.length, start + FILE_CHUNK_BYTES));
      chunkSizes.push(slice.length);
      const okPut = await kvPutBytes(env, `file:${id}:chunk:${i}`, slice);
      if (!okPut) persistent = false;
    }

    const meta = {
      id,
      filename,
      contentType,
      size: bytes.length,
      chunkCount,
      chunkSizes,
      createdAt: Date.now()
    };
    await kvPutJson(env, `file:${id}:meta`, meta);
    const publicUrl = `${url.origin}/file/${id}.mp4`;
    return jsonResponse({ ok: true, id, filename, contentType, size: bytes.length, chunkCount, complete: true, persistent, url: publicUrl }, 201);
  }

  const fileMatch = path.match(/^\/file\/([a-zA-Z0-9_-]+?)(?:\.mp4)?$/);
  if (fileMatch && (request.method === "GET" || request.method === "HEAD")) {
    const id = fileMatch[1];
    const meta = await kvGetJson(env, `file:${id}:meta`, null);
    if (!meta || !meta.size || !meta.chunkCount) {
      return new Response("404 - Video file not found or expired", {
        status: 404,
        headers: { "Content-Type": "text/plain; charset=utf-8", "Access-Control-Allow-Origin": "*" }
      });
    }

    const totalSize = Number(meta.size);
    const contentType = meta.contentType || "video/mp4";
    const rangeHeader = request.headers.get("Range");
    const range = parseByteRange(rangeHeader, totalSize);
    if (rangeHeader && !range) {
      return new Response("Range Not Satisfiable", {
        status: 416,
        headers: {
          "Content-Range": `bytes */${totalSize}`,
          "Access-Control-Allow-Origin": "*"
        }
      });
    }

    const startByte = range ? range.start : 0;
    const endByte = range ? range.end : totalSize - 1;
    const respLen = endByte - startByte + 1;
    const baseHeaders = {
      "Content-Type": contentType,
      "Content-Length": String(respLen),
      "Accept-Ranges": "bytes",
      "Content-Disposition": `inline; filename="${meta.filename || `${id}.mp4`}"`,
      "Cache-Control": "public, max-age=86400",
      "Access-Control-Allow-Origin": "*"
    };
    if (range) {
      baseHeaders["Content-Range"] = `bytes ${startByte}-${endByte}/${totalSize}`;
    }

    if (request.method === "HEAD") {
      return new Response(null, { status: range ? 206 : 200, headers: baseHeaders });
    }

    const chunkCount = Number(meta.chunkCount);
    const chunkSizes = Array.isArray(meta.chunkSizes) ? meta.chunkSizes : [];
    let chunkIndex = 0;
    let chunkOffset = 0;
    while (chunkIndex < chunkCount) {
      const sz = Number(chunkSizes[chunkIndex] || FILE_CHUNK_BYTES);
      if (chunkOffset + sz > startByte) break;
      chunkOffset += sz;
      chunkIndex++;
    }

    let emitted = 0;
    const stream = new ReadableStream({
      async pull(controller) {
        if (emitted >= respLen || chunkIndex >= chunkCount) {
          controller.close();
          return;
        }
        const raw = await kvGetBytes(env, `file:${id}:chunk:${chunkIndex}`);
        if (!raw) {
          controller.error(new Error(`Missing chunk ${chunkIndex} for ${id}`));
          return;
        }
        const localStart = Math.max(0, startByte - chunkOffset);
        const remaining = respLen - emitted;
        const localEnd = Math.min(raw.length, localStart + remaining);
        if (localEnd > localStart) {
          controller.enqueue(raw.subarray(localStart, localEnd));
          emitted += (localEnd - localStart);
        }
        chunkOffset += raw.length;
        chunkIndex++;
        if (emitted >= respLen || chunkIndex >= chunkCount) {
          controller.close();
        }
      }
    });

    return new Response(stream, { status: range ? 206 : 200, headers: baseHeaders });
  }

  return jsonResponse({ error: "Not found" }, 404);
}

async function handleVmJobs(request, env, path) {
  const kvKey = "vm:tasks";
  const tasks = await kvGetJson(env, kvKey, []);
  const now = Date.now();

  if ((path === "/api/vm/exec" || path === "/api/vm/run") && request.method === "POST") {
    const body = await request.json().catch(() => ({}));
    const task = {
      id: `vm_${now}_${Math.floor(Math.random() * 1000)}`,
      kind: path.endsWith("/run") ? "code" : "exec",
      command: String(body.command || ""),
      language: String(body.language || "python"),
      code: String(body.code || ""),
      status: "queued",
      output: "",
      createdAt: now
    };
    tasks.unshift(task);
    await kvPutJson(env, kvKey, tasks.slice(0, 40));
    return jsonResponse({
      ok: true,
      taskId: task.id,
      status: "queued",
      message: `Task ${task.id} queued for VM agent (run python3 backend/vm-agent.py --poll-worker <url>).`
    }, 202);
  }

  if (path === "/api/vm/claim" && request.method === "POST") {
    const idx = tasks.findIndex((t) => t.status === "queued");
    if (idx < 0) return jsonResponse({ ok: true, task: null });
    tasks[idx].status = "running";
    await kvPutJson(env, kvKey, tasks);
    return jsonResponse({ ok: true, task: tasks[idx] });
  }

  const completeMatch = path.match(/^\/api\/vm\/([^/]+)\/complete$/);
  if (completeMatch && request.method === "POST") {
    const body = await request.json().catch(() => ({}));
    const idx = tasks.findIndex((t) => t.id === completeMatch[1]);
    if (idx < 0) return jsonResponse({ error: "Task not found" }, 404);
    tasks[idx].status = body.error ? "failed" : "completed";
    tasks[idx].output = String(body.output || body.error || "");
    await kvPutJson(env, kvKey, tasks);
    return jsonResponse({ ok: true, task: tasks[idx] });
  }

  if (path === "/api/vm/tasks" && request.method === "GET") {
    return jsonResponse({ ok: true, tasks: tasks.slice(0, 20) });
  }
  return jsonResponse({ error: "Not found" }, 404);
}

export default {
  async fetch(request, env) {
    if (request.method === "OPTIONS") return jsonResponse({ ok: true });

    const url = new URL(request.url);
    const path = url.pathname;

    if (path.startsWith("/site/") && request.method === "GET") {
      return handleSites(request, env, url, path);
    }
    if (path.startsWith("/file/") && (request.method === "GET" || request.method === "HEAD")) {
      return handleFiles(request, env, url, path);
    }

    if (path === "/health" || path === "/") {
      return jsonResponse({
        ok: true,
        service: "Argon AI Serverless Worker",
        version: "3.1.0",
        kvBound: Boolean(env.ARGON_KV),
        endpoints: [
          "POST /api/chat",
          "GET|POST|DELETE /api/memory",
          "GET /api/reminders/check",
          "POST /api/reminders",
          "GET|POST /api/video/jobs",
          "POST /api/files & GET /file/:id.mp4",
          "POST /api/sites & GET /site/:id",
          "POST /api/vm/exec & POST /api/vm/run"
        ]
      });
    }

    if (!isAuthorized(request, env)) {
      return jsonResponse({ error: "Unauthorized (invalid X-Argon-Token)" }, 401);
    }

    if (path === "/api/chat" && request.method === "POST") {
      return handleChatProxy(request, env);
    }
    if (path === "/api/memory") {
      return handleMemory(request, env, url);
    }
    if (path.startsWith("/api/reminders")) {
      return handleReminders(request, env, url, path);
    }
    if (path.startsWith("/api/video/jobs")) {
      return handleVideoJobs(request, env, path);
    }
    if (path.startsWith("/api/sites")) {
      return handleSites(request, env, url, path);
    }
    if (path === "/api/files") {
      return handleFiles(request, env, url, path);
    }
    if (path.startsWith("/api/vm/")) {
      return handleVmJobs(request, env, path);
    }

    return jsonResponse({ error: "Endpoint not found", path }, 404);
  },

  async scheduled(_event, env, _ctx) {
    const list = await kvGetJson(env, "reminders:default", []);
    const now = Date.now();
    const due = list.filter((r) => !r.done && Number(r.triggerAtMs) <= now);
    await kvPutJson(env, "reminders:last_cron_check", { checkedAt: now, dueCount: due.length });
  }
};
