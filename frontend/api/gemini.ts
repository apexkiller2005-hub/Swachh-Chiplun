// Narrow relay for Gemini API calls.
//
// Render's free instances egress from Singapore, and Google answers those IPs with
// 400 FAILED_PRECONDITION "User location is not supported for the API use" for every
// model (check the backend's egress with /api/health/net). The backend therefore sends
// Gemini requests here, and this function replays them from Vercel.
//
// The target path arrives as a query parameter from vercel.json:
//   POST /api/gemini/v1beta/models/gemini-3.5-flash-lite:generateContent
//     -> /api/gemini?target=v1beta/models/gemini-3.5-flash-lite:generateContent
//
// The caller supplies the API key in `x-goog-api-key`; nothing is stored here, so the
// endpoint cannot be used to spend this project's quota without the key.

const SEGMENT_RE = /^[A-Za-z0-9._:-]+$/;
const UPSTREAM = "https://generativelanguage.googleapis.com";
const MAX_BODY = 12_000_000;

type Req = {
  method?: string;
  headers: Record<string, string | string[] | undefined>;
  query: Record<string, string | string[] | undefined>;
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

  const first = (value: string | string[] | undefined) =>
    (Array.isArray(value) ? value[0] : (value ?? "")).replace(/^\/+|\/+$/g, "");

  const key = first(req.headers["x-goog-api-key"]);
  const target = first(req.query.target) || first(req.headers["x-gemini-target"]);
  const segments = target.split("/").filter(Boolean);
  if (!key || segments.length < 3 || !segments.every((s) => SEGMENT_RE.test(s))) {
    return send(res, 400, { error: "missing or invalid x-goog-api-key / target" });
  }

  const body = typeof req.body === "string" ? req.body : JSON.stringify(req.body ?? {});
  if (body.length > MAX_BODY) {
    return send(res, 413, { error: "request body too large" });
  }

  try {
    const upstream = await fetch(`${UPSTREAM}/${segments.join("/")}`, {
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
