// Narrow relay for Gemini API calls.
//
// Render's free instances egress from Singapore, and Google answers those IPs with
// 400 FAILED_PRECONDITION "User location is not supported for the API use" for every
// model. Relay the same request from Vercel's US region instead.
//
// The caller supplies the API key in `x-goog-api-key`; nothing is stored here, so the
// endpoint cannot be used to spend this project's quota without the key.
//
// Usage:
//   POST /api/gemini
//   x-goog-api-key: <GEMINI_API_KEY>
//   x-gemini-target: v1beta/models/gemini-3.5-flash-lite:generateContent
//   body: <same JSON body the Gemini REST API expects>

export const config = { regions: ["iad1"] };

const TARGET_RE = /^v1(?:beta)?\/models\/[A-Za-z0-9._-]+:(?:generateContent|streamGenerateContent)$/;
const UPSTREAM = "https://generativelanguage.googleapis.com";

export default async function handler(req: Request): Promise<Response> {
  if (req.method !== "POST") {
    return json({ error: "method not allowed" }, 405);
  }
  const key = req.headers.get("x-goog-api-key") ?? "";
  const target = req.headers.get("x-gemini-target") ?? "";
  if (!key || !TARGET_RE.test(target)) {
    return json({ error: "missing or invalid x-goog-api-key / x-gemini-target" }, 400);
  }

  const body = await req.text();
  if (body.length > 12_000_000) {
    return json({ error: "request body too large" }, 413);
  }

  try {
    const upstream = await fetch(`${UPSTREAM}/${target}`, {
      method: "POST",
      headers: { "content-type": "application/json", "x-goog-api-key": key },
      body,
    });
    return new Response(await upstream.text(), {
      status: upstream.status,
      headers: { "content-type": "application/json", "cache-control": "no-store" },
    });
  } catch {
    return json({ error: "upstream unreachable" }, 502);
  }
}

function json(payload: unknown, status: number): Response {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { "content-type": "application/json", "cache-control": "no-store" },
  });
}
