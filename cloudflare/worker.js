/**
 * 云萤 · flitfancy —— 公网 API Worker
 *
 * 部署：仓库 push 后由 Workers Builds 自动构建部署。
 * 必需加密变量：ADMIN_TOKEN；模型凭据按所选服务配置。
 * 必需绑定：KV（CONFIG）、D1（DB）与三个 Rate Limiting 绑定。
 */

import { handleChat } from "./worker-chat.js";
import { handleGPTChat, handleGPTStatus, handleModelAdmin } from "./worker-gpt.js";
import { handleFlitimeTime, handleFlitimeWeather } from "./worker-flitime.js";
import { handleConfig, handleFeaturedEssay, handleToggle, handleContentConfig } from "./worker-config.js";
import {
  handleAnchorCreate,
  handleAnchors,
  handleEssayCreate,
  handleEssays,
  handleMemories,
  handleMemoryCreate,
} from "./worker-content.js";
import {
  handleObservationCreate,
  handleObservationLinkCreate,
  handleObservations,
} from "./worker-observations.js";
import {
  adminOriginAllowed,
  corsPolicy,
  json,
  withCors,
} from "./worker-core.js";
import {
  handleHistoryGet,
  handleHistoryUpdate,
  handleSensorsLatest,
  handleSensorUpdate,
  pruneSensorHistory,
} from "./worker-sensors.js";
import { handleTrack, handleVisits } from "./worker-visits.js";

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    const policy = corsPolicy(url.pathname);
    const origin = request.headers.get("Origin") || "";

    if (request.method === "OPTIONS") {
      if (policy === "none") {
        return withCors(json({ ok: false, error: "not found" }, 404), request, policy);
      }
      if (policy === "admin" && (!origin || !adminOriginAllowed(origin))) {
        return withCors(json({ ok: false, error: "origin not allowed" }, 403), request, "none");
      }
      return withCors(new Response(null, { status: 204 }), request, policy);
    }

    // CORS 不是认证，但实际管理请求也必须做来源限制；无 Origin 的服务端调用仍靠令牌鉴权。
    if (policy === "admin" && origin && !adminOriginAllowed(origin)) {
      return withCors(json({ ok: false, error: "origin not allowed" }, 403), request, "none");
    }

    const response = await routeRequest(request, env, ctx, url);
    return withCors(response, request, policy);
  },

  async scheduled(controller, env) {
    await pruneSensorHistory(env, controller.scheduledTime);
  },
};

async function routeRequest(request, env, ctx, url) {
  const { pathname } = url;

  if (pathname === "/admin/toggle" && request.method === "POST") {
    return handleToggle(request, env);
  }
  if (pathname === "/admin/content-config" && request.method === "POST") {
    return handleContentConfig(request, env);
  }
  if (pathname === "/config" && request.method === "GET") {
    return handleConfig(request, env, ctx);
  }
  if (pathname === "/gpt/status" && request.method === "GET") {
    return handleGPTStatus(request, env);
  }
  if (pathname === "/gpt/chat" && request.method === "POST") {
    return handleGPTChat(request, env, ctx);
  }
  if (pathname === "/admin/model/status" && request.method === "GET") {
    return handleModelAdmin(request, env, "status");
  }
  if (pathname === "/admin/model/catalog" && request.method === "GET") {
    return handleModelAdmin(request, env, "catalog");
  }
  if (pathname === "/admin/model/usage" && request.method === "GET") {
    return handleModelAdmin(request, env, "usage");
  }
  if (pathname === "/admin/model/config" && request.method === "POST") {
    return handleModelAdmin(request, env, "config");
  }
  if (pathname === "/admin/model/chat" && request.method === "POST") {
    return handleModelAdmin(request, env, "chat", ctx);
  }
  if (pathname === "/admin/model/cleanup-old" && request.method === "POST") {
    return handleModelAdmin(request, env, "cleanup-old");
  }
  if (pathname === "/flitime/time" && request.method === "GET") {
    return handleFlitimeTime();
  }
  if (pathname === "/flitime/weather" && request.method === "GET") {
    return handleFlitimeWeather(request, ctx);
  }
  if (pathname === "/track" && (request.method === "GET" || request.method === "POST")) {
    return handleTrack(request, env);
  }
  if (pathname === "/visits" && request.method === "GET") {
    return handleVisits(request, env);
  }
  if (pathname === "/memories" && request.method === "GET") {
    return handleMemories(env);
  }
  if (pathname === "/anchors" && request.method === "GET") {
    return handleAnchors(env);
  }
  if (pathname === "/essays/featured" && request.method === "GET") {
    return handleFeaturedEssay(env);
  }
  if (pathname === "/essays" && request.method === "GET") {
    return handleEssays(env);
  }
  if (pathname === "/observations" && request.method === "GET") {
    return handleObservations(env);
  }
  if (pathname === "/admin/memories" && request.method === "POST") {
    return handleMemoryCreate(request, env);
  }
  if (pathname === "/admin/anchors" && request.method === "POST") {
    return handleAnchorCreate(request, env);
  }
  if (pathname === "/admin/essays" && request.method === "POST") {
    return handleEssayCreate(request, env);
  }
  if (pathname === "/admin/observations" && request.method === "POST") {
    return handleObservationCreate(request, env);
  }
  if (pathname === "/admin/observation-links" && request.method === "POST") {
    return handleObservationLinkCreate(request, env);
  }
  if (pathname === "/sensors/latest" && request.method === "GET") {
    return handleSensorsLatest(env);
  }
  if (pathname === "/sensors/history" && request.method === "GET") {
    return handleHistoryGet(request, env);
  }
  if (pathname === "/admin/sensors-history" && request.method === "POST") {
    return handleHistoryUpdate(request, env);
  }
  if (pathname === "/admin/sensors" && request.method === "POST") {
    return handleSensorUpdate(request, env);
  }
  if (pathname !== "/chat") {
    return json({ ok: false, error: "not found" }, 404);
  }
  if (request.method !== "POST") {
    return json({ ok: false, error: "method not allowed" }, 405);
  }
  return handleChat(request, env);
}
