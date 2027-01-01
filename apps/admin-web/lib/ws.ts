"use client";

import { useEffect, useRef, useState } from "react";
import type { WsEvent } from "@/lib/types";

/**
 * Live booking events from gateway-edge, fanned out over WebSocket via APISIX:
 *   {base}/ws?tenant={slug}   with the sign-in token in Sec-WebSocket-Protocol: bearer.<token>
 * The base is NEXT_PUBLIC_WS_BASE when it was set at build time (it may already end in "/ws"), otherwise the
 * site's own address (wss://<this host>/ws). 2027-01-01: the build had no NEXT_PUBLIC_WS_BASE, so every page tried
 * ws://localhost:9080 with the token in the URL; gateway-edge accepts the token as a subprotocol, so it stays out of
 * URLs and logs. Reconnects with capped exponential backoff.
 */

function wsBase(): string {
  const configured = process.env.NEXT_PUBLIC_WS_BASE;
  if (configured) return configured;
  if (typeof window !== "undefined") {
    const scheme = window.location.protocol === "https:" ? "wss" : "ws";
    return `${scheme}://${window.location.host}/ws`;
  }
  return "ws://localhost:9080/ws";
}

export function wsUrl(tenant: string): string {
  const base = wsBase().replace(/\/+$/, "");
  const withPath = base.endsWith("/ws") ? base : `${base}/ws`;
  return `${withPath}?${new URLSearchParams({ tenant }).toString()}`;
}

export interface BookingEventsState {
  connected: boolean;
}

/**
 * The /ws channel fans out booking events (BookingCreated etc.) and, since
 * Wave 3, EscalationRequested events from the voice runtime warm handoff.
 */
export function useBookingEvents(
  tenant: string,
  token: string | undefined,
  onEvent: (event: WsEvent) => void,
): BookingEventsState {
  const [connected, setConnected] = useState(false);
  const handlerRef = useRef(onEvent);
  handlerRef.current = onEvent;

  useEffect(() => {
    if (!tenant || !token) return;

    let ws: WebSocket | null = null;
    let closed = false;
    let attempts = 0;
    let timer: ReturnType<typeof setTimeout> | undefined;

    const connect = () => {
      if (closed) return;
      try {
        ws = new WebSocket(wsUrl(tenant), [`bearer.${token}`]);
      } catch {
        schedule();
        return;
      }

      ws.onopen = () => {
        attempts = 0;
        setConnected(true);
      };
      ws.onmessage = (msg) => {
        try {
          const event = JSON.parse(String(msg.data)) as WsEvent;
          handlerRef.current(event);
        } catch {
          // ignore malformed frames
        }
      };
      ws.onclose = () => {
        setConnected(false);
        schedule();
      };
      ws.onerror = () => {
        ws?.close();
      };
    };

    const schedule = () => {
      if (closed) return;
      attempts += 1;
      const delay = Math.min(15000, 500 * 2 ** attempts);
      timer = setTimeout(connect, delay);
    };

    connect();

    return () => {
      closed = true;
      setConnected(false);
      if (timer) clearTimeout(timer);
      ws?.close();
    };
  }, [tenant, token]);

  return { connected };
}
