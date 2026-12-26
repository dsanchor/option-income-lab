import { API_BASE_URL } from "@/lib/api";
import { NextResponse } from "next/server";

async function proxy(req: Request, context: { params: Promise<{ kind: string }> }) {
  const { kind } = await context.params;
  if (!["reference", "forecast", "history-summary", "scenario-summary"].includes(kind)) return NextResponse.json({ error: "Not found" }, { status: 404 });
  if ((kind === "reference" && req.method !== "GET") || (kind !== "reference" && req.method !== "POST")) {
    return NextResponse.json({ error: "Method not allowed" }, { status: 405 });
  }
  try {
    const upstream = await fetch(`${API_BASE_URL}/api/economics/projection/${kind}${new URL(req.url).search}`, {
      method: req.method,
      headers: { "content-type": "application/json" },
      body: req.method === "POST" ? await req.text() : undefined,
      cache: "no-store",
    });
    return NextResponse.json(await upstream.json(), { status: upstream.status });
  } catch {
    return NextResponse.json({ error: "Projection service unavailable" }, { status: 502 });
  }
}

export const GET = proxy;
export const POST = proxy;
