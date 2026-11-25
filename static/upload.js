"use strict";
// Sends files over 2 MB in pieces so slow or unreliable connections never hit the
// server's single-request time limit; each piece is retried before giving up.
window.SageUpload = (() => {
  const PIECE_LIMIT = 2 * 1024 * 1024;

  async function request(path, csrf, body, type) {
    const response = await fetch(path, {
      method: "POST",
      headers: { "X-CSRF-Token": csrf, ...(type ? { "Content-Type": type } : {}) },
      body,
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      const error = new Error(data.error || `The upload failed (HTTP ${response.status}).`);
      error.status = response.status;
      throw error;
    }
    return data;
  }

  async function retry(task, attempts = 4) {
    for (let attempt = 1; ; attempt += 1) {
      try {
        return await task();
      } catch (error) {
        const permanent = error.status && error.status < 500 && error.status !== 408 && error.status !== 429;
        if (permanent || attempt >= attempts) throw error;
        await new Promise(resolve => setTimeout(resolve, 1500 * attempt));
      }
    }
  }

  // Text data compresses well; Excel files are already compressed, so they are sent as they are.
  async function compressed(file) {
    if (!/\.(csv|tsv|txt|json|jsonl)$/i.test(file.name) || typeof CompressionStream !== "function") return null;
    const blob = await new Response(file.stream().pipeThrough(new CompressionStream("gzip"))).blob();
    return blob.size < file.size * 0.9 ? blob : null;
  }

  async function send(file, csrf, onProgress = () => {}, target = "auto") {
    const packed = await compressed(file);
    const body = packed || file;
    const start = await retry(() => request("/api/upload-chunks", csrf, JSON.stringify({
      name: file.name, size: body.size, target, encoding: packed ? "gzip" : "identity", original_size: file.size,
    }), "application/json"));
    for (let index = 0; index < start.pieces; index += 1) {
      const piece = body.slice(index * start.chunk_bytes, (index + 1) * start.chunk_bytes);
      await retry(() => request(`/api/upload-chunks/${start.upload_id}/${index}`, csrf, piece, "application/octet-stream"));
      onProgress(Math.round(((index + 1) / start.pieces) * 100));
    }
    // Not retried: the server removes the pieces once it has assembled them.
    return request(`/api/upload-chunks/${start.upload_id}/finish`, csrf, "{}", "application/json");
  }

  const shouldSend = file => file.size > PIECE_LIMIT || /\.(csv|tsv|txt|json|jsonl)$/i.test(file.name);
  return { send, shouldSend, PIECE_LIMIT };
})();
