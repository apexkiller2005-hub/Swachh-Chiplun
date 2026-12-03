// Narrow relay for Gemini API calls.
//
// Render's free instances egress from Singapore, and Google answers those IPs with
// 400 FAILED_PRECONDITION "User location is not supported for the API use" for every
// model. Relay the same request from Vercel instead (see /api/health/net for the
// backend's own egress).
//
// The caller supplies the API key in `x-goog-api-key`; nothing is stored here, so the
// endpoint cannot be used to spend this project's quota without the key.
//
// Usage:
//   POST /api/gemini
//   x-goog-api-key: <GEMINI_API_KEY>
//   x-gemini-target: v1beta/models/gemini-3.5-flash-lite:generateContent
//   body: the same JSON body the Gemini REST API expects

const TARGET_RE = /^v1(?:beta)?\/models\/[A-Za-z0-9._-]+:(?:generateContent|streamGenerateContent)$/;
const UPSTREAM = "https://generativelanguage.googleapis.com";

type Req = {
  method?: string;
  headers: Record<string, string | string[] | undefined>;
  body?: unknown;
};
type Res = {
  status: (code: number) => Res;
  setHeader: (name: string, value: string) => void;
  send: (body: string) => void;
};

export default async function handler(req: Req, res: Res) {
  if (req.method !== "POST") {
    return send(res, 405, { error: "method not allowed" });
  }

  const raw = (name: string) => {
    const value = req.headers[name];
    return Array.isArray(value) ? value[0] : (value ?? "");
  };
  const key = raw("x-goog-api-key");
  const target = raw("x-gemini-target");
  if (!key || !TARGET_RE.test(target)) {
    return send(res, 400, { error: "missing or invalid x-goog-api-key / x-gemini-target" });
  }

  const body = typeof req.body === "string" ? req.body : JSON.stringify(req.body ?? {});
  if (body.length > 12_000_000) {
    return send(res, 413, { error: "request body too large" });
  }

  try {
    const upstream = await fetch(`${UPSTREAM}/${target}`, {
      method: "POST",
      headers: { "content-type": "application/json", "x-goog-api-key": key },
      body,
    });
    const text = await upstream.text();
    res.status(upstream.status).setHeader("content-type", "application/json");
    res.setHeader("cache-control", "no-store");
    res.send(text);
  } catch {
    send(res, 502, { error: "upstream unreachable" });
  }
}

function send(res: Res, status: number, payload: unknown) {
  res.status(status).setHeader("content-type", "application/json");
  res.setHeader("cache-control", "no-store");
  res.send(JSON.stringify(payload));
}
