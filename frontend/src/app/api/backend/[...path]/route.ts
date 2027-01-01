import { NextRequest } from "next/server";

import { publicApiPath } from "@/lib/public-api";
import { AUTH_COOKIE_NAME } from "@/lib/auth";

export const runtime = "nodejs";

const backendBaseUrl =
  process.env.BACKEND_BASE_URL?.replace(/\/$/, "") ?? "http://127.0.0.1:32007";

async function proxy(request: NextRequest, path: string[]) {
  const route = publicApiPath(path);
  if (!route) return new Response(null, { status: 404 });
  const upstreamUrl = new URL(backendBaseUrl + route);
  const query = request.nextUrl.searchParams.toString();
  if (query) {
    upstreamUrl.search = query;
  }

  const headers = new Headers();
  const contentType = request.headers.get("content-type");
  const accept = request.headers.get("accept");

  if (contentType) {
    headers.set("content-type", contentType);
  }
  if (accept) {
    headers.set("accept", accept);
  }
  const lastEventId = request.headers.get("last-event-id");
  if (lastEventId) headers.set("last-event-id", lastEventId);
  const token = request.cookies.get(AUTH_COOKIE_NAME)?.value;
  if (token) {
    headers.set("authorization", `Bearer ${token}`);
  }

  const body =
    request.method === "GET" || request.method === "HEAD"
      ? undefined
      : await request.arrayBuffer();

  const upstream = await fetch(upstreamUrl, {
    method: request.method,
    headers,
    body: body && body.byteLength > 0 ? body : undefined,
    cache: "no-store",
    redirect: "manual",
    signal: request.signal,
  }).catch((error: unknown) => {
    // 客户端已断开时只处理同一信号引发的取消，其他上游异常仍交给 Next。
    if (request.signal.aborted && error === request.signal.reason) return null;
    throw error;
  });
  if (!upstream) return new Response(null, { status: 499 });

  const responseHeaders = new Headers();
  const upstreamContentType = upstream.headers.get("content-type");
  const upstreamCacheControl = upstream.headers.get("cache-control");
  const upstreamContentDisposition = upstream.headers.get("content-disposition");

  if (upstreamContentType) {
    responseHeaders.set("content-type", upstreamContentType);
  }
  if (upstreamCacheControl) {
    responseHeaders.set("cache-control", upstreamCacheControl);
  }
  if (upstreamContentType?.includes("text/event-stream")) responseHeaders.set("x-accel-buffering", "no");
  const upstreamContentTypeOptions = upstream.headers.get("x-content-type-options");
  if (upstreamContentTypeOptions) {
    responseHeaders.set("x-content-type-options", upstreamContentTypeOptions);
  }
  if (upstreamContentDisposition) {
    responseHeaders.set("content-disposition", upstreamContentDisposition);
  }

  return new Response(upstream.body, {
    status: upstream.status,
    headers: responseHeaders,
  });
}

type RouteContext = {
  params: Promise<{ path: string[] }>;
};

export async function GET(request: NextRequest, context: RouteContext) {
  const { path } = await context.params;
  return proxy(request, path);
}

export async function POST(request: NextRequest, context: RouteContext) {
  const { path } = await context.params;
  return proxy(request, path);
}

export async function PATCH(request: NextRequest, context: RouteContext) {
  const { path } = await context.params;
  return proxy(request, path);
}

export async function PUT(request: NextRequest, context: RouteContext) {
  const { path } = await context.params;
  return proxy(request, path);
}

export async function DELETE(request: NextRequest, context: RouteContext) {
  const { path } = await context.params;
  return proxy(request, path);
}
