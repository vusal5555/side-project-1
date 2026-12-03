"use client";

import { useEffect, useState } from "react";
import {
  AlertCircle,
  ArrowUpRight,
  CheckCircle2,
  LoaderCircle,
  Mail,
  RefreshCw,
  Unplug,
  X,
} from "lucide-react";

type ConnectGmailButtonProps = {
  hotelId: number | null;
  orgId?: string | null;
  onChooseHotel?: () => void;
};

type GmailConnectionStatus = {
  connected: boolean;
  gmail_address: string | null;
};

type Notice = {
  kind: "success" | "error";
  message: string;
};

type LoadState = "idle" | "loading" | "ready" | "error";

function apiError(payload: unknown, fallback: string): string {
  if (typeof payload === "object" && payload !== null && "detail" in payload) {
    const detail = (payload as { detail?: unknown }).detail;
    if (typeof detail === "string" && detail.trim()) return detail;
  }
  return fallback;
}

export default function ConnectGmailButton({
  hotelId,
  orgId,
  onChooseHotel,
}: ConnectGmailButtonProps) {
  const [loadState, setLoadState] = useState<LoadState>("idle");
  const [connection, setConnection] = useState<GmailConnectionStatus | null>(
    null,
  );
  const [error, setError] = useState("");
  const [notice, setNotice] = useState<Notice | null>(null);
  const [confirmDisconnect, setConfirmDisconnect] = useState(false);
  const [disconnecting, setDisconnecting] = useState(false);
  const [connecting, setConnecting] = useState(false);
  const [refreshKey, setRefreshKey] = useState(0);
  const [needsHotel, setNeedsHotel] = useState(false);

  // Gmail connections belong to individual hotels. Never carry a previous
  // hotel's Gmail status into a different hotel or Clerk organization.
  useEffect(() => {
    setConnection(null);
    setNotice(null);
    setError("");
    setConfirmDisconnect(false);
    setNeedsHotel(false);
    setConnecting(false);
    setDisconnecting(false);

    if (hotelId === null) {
      setLoadState("idle");
      return;
    }

    const controller = new AbortController();
    setLoadState("loading");

    fetch(`/backend/hotels/${hotelId}/gmail`, {
      method: "GET",
      cache: "no-store",
      signal: controller.signal,
    })
      .then(async (response) => {
        const payload: unknown = await response.json().catch(() => null);
        if (!response.ok) {
          throw new Error(
            apiError(
              payload,
              `Couldn't check Gmail status (${response.status})`,
            ),
          );
        }
        const status = payload as Partial<GmailConnectionStatus> | null;
        if (!status || typeof status.connected !== "boolean") {
          throw new Error("Invalid Gmail status response from server");
        }
        return {
          connected: status.connected,
          gmail_address:
            typeof status.gmail_address === "string"
              ? status.gmail_address
              : null,
        } satisfies GmailConnectionStatus;
      })
      .then((status) => {
        if (controller.signal.aborted) return;
        setConnection(status);
        setLoadState("ready");
      })
      .catch((cause: unknown) => {
        if (controller.signal.aborted) return;
        setError(
          cause instanceof Error ? cause.message : "Couldn't load Gmail status",
        );
        setLoadState("error");
      });

    return () => controller.abort();
  }, [hotelId, orgId, refreshKey]);

  function startConnection() {
    if (hotelId === null) {
      setNeedsHotel(true);
      onChooseHotel?.();
      return;
    }
    if (loadState !== "ready" || connection?.connected || connecting) return;

    setNotice(null);
    setConnecting(true);
    // Retain the existing Next.js OAuth launch route that already works in
    // this project. Full navigation is required for Google's consent screen.
    window.location.assign(`/api/gmail/connect?hotel_id=${hotelId}`);
  }

  async function disconnect() {
    if (hotelId === null || !connection?.connected || disconnecting) return;

    setDisconnecting(true);
    setNotice(null);
    try {
      const response = await fetch(`/backend/hotels/${hotelId}/gmail`, {
        method: "DELETE",
        cache: "no-store",
      });
      const payload: unknown = await response.json().catch(() => null);
      if (!response.ok) {
        throw new Error(
          apiError(payload, `Couldn't disconnect Gmail (${response.status})`),
        );
      }

      setConnection({ connected: false, gmail_address: null });
      setConfirmDisconnect(false);
      setNotice({
        kind: "success",
        message: "Gmail disconnected for this hotel.",
      });
    } catch (cause: unknown) {
      // The backend preserves its connection when Google revocation fails.
      // Do not incorrectly show the hotel as disconnected.
      setNotice({
        kind: "error",
        message:
          cause instanceof Error ? cause.message : "Couldn't disconnect Gmail",
      });
    } finally {
      setDisconnecting(false);
    }
  }

  if (hotelId === null) {
    return (
      <div className="relative">
        <button
          type="button"
          onClick={startConnection}
          className="inline-flex h-11 items-center gap-2 rounded-xl border border-teal-200 bg-teal-50 px-3.5 text-sm font-semibold text-teal-800 hover:bg-teal-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-teal-500"
        >
          <Mail size={17} /> Connect Gmail
        </button>
        {needsHotel && (
          <p
            role="alert"
            className="absolute left-0 top-full z-30 mt-2 w-64 rounded-xl border border-amber-200 bg-white p-3 text-xs text-amber-800 shadow-lg"
          >
            Select a specific hotel first.
          </p>
        )}
      </div>
    );
  }

  if (loadState === "loading" || loadState === "idle") {
    return (
      <button
        type="button"
        disabled
        className="inline-flex h-11 items-center gap-2 rounded-xl border border-slate-200 bg-white px-3.5 text-sm font-semibold text-slate-500"
      >
        <LoaderCircle size={17} className="animate-spin" /> Checking Gmail…
      </button>
    );
  }

  if (loadState === "error") {
    return (
      <div className="flex max-w-sm flex-col gap-1.5">
        <button
          type="button"
          onClick={() => setRefreshKey((count) => count + 1)}
          className="inline-flex h-11 items-center gap-2 rounded-xl border border-amber-200 bg-amber-50 px-3.5 text-sm font-semibold text-amber-900 hover:bg-amber-100"
        >
          <RefreshCw size={16} /> Retry Gmail status
        </button>
        <p role="alert" className="text-xs text-red-700">
          {error}
        </p>
      </div>
    );
  }

  if (!connection?.connected) {
    return (
      <div className="flex flex-col gap-1.5">
        <button
          type="button"
          disabled={connecting}
          onClick={startConnection}
          className="group inline-flex h-11 items-center justify-center gap-2 rounded-xl border border-teal-200 bg-gradient-to-r from-teal-50 via-white to-cyan-50 px-3.5 text-sm font-bold text-teal-800 shadow-sm transition hover:border-teal-300 hover:shadow-md disabled:cursor-wait disabled:opacity-60"
        >
          {connecting ? (
            <LoaderCircle size={17} className="animate-spin" />
          ) : (
            <Mail size={17} />
          )}
          <span>{connecting ? "Opening Google…" : "Connect Gmail"}</span>
          {!connecting && <ArrowUpRight size={15} />}
        </button>
        {notice && (
          <p
            role="status"
            className={`text-xs ${notice.kind === "error" ? "text-red-700" : "text-emerald-700"}`}
          >
            {notice.message}
          </p>
        )}
      </div>
    );
  }

  return (
    <div className="flex max-w-[380px] flex-col gap-2">
      <div className="flex flex-wrap items-center gap-2 rounded-xl border border-emerald-200 bg-emerald-50 px-3 py-2">
        <CheckCircle2 size={18} className="shrink-0 text-emerald-700" />
        <div className="min-w-0 flex-1">
          <p className="text-xs font-bold text-emerald-800">Gmail connected</p>
          {connection.gmail_address && (
            <p
              className="max-w-[185px] truncate text-xs text-emerald-800"
              title={connection.gmail_address}
            >
              {connection.gmail_address}
            </p>
          )}
        </div>
        <button
          type="button"
          onClick={() => setConfirmDisconnect(true)}
          disabled={disconnecting}
          className="inline-flex items-center gap-1 rounded-lg border border-emerald-200 bg-white px-2.5 py-1.5 text-xs font-semibold text-slate-700 hover:border-red-300 hover:text-red-700 disabled:opacity-60"
        >
          <Unplug size={13} /> Disconnect
        </button>
      </div>

      {confirmDisconnect && (
        <div
          className="rounded-xl border border-slate-200 bg-white p-3 shadow-sm"
          role="group"
          aria-label="Confirm Gmail disconnection"
        >
          <p className="text-xs text-slate-700">
            Stop importing new Gmail enquiries for this hotel? Existing
            enquiries stay saved.
          </p>
          <div className="mt-2 flex flex-wrap gap-2">
            <button
              type="button"
              onClick={disconnect}
              disabled={disconnecting}
              className="inline-flex items-center gap-1.5 rounded-lg bg-red-700 px-3 py-2 text-xs font-semibold text-white hover:bg-red-800 disabled:opacity-60"
            >
              {disconnecting && (
                <LoaderCircle size={14} className="animate-spin" />
              )}
              {disconnecting ? "Disconnecting…" : "Yes, disconnect"}
            </button>
            <button
              type="button"
              onClick={() => setConfirmDisconnect(false)}
              disabled={disconnecting}
              className="inline-flex items-center gap-1 rounded-lg border border-slate-200 px-3 py-2 text-xs font-semibold text-slate-700 hover:bg-slate-50 disabled:opacity-60"
            >
              <X size={13} /> Cancel
            </button>
          </div>
        </div>
      )}

      {notice && (
        <div
          role="alert"
          className={`flex items-start gap-2 text-xs ${notice.kind === "error" ? "text-red-700" : "text-emerald-700"}`}
        >
          {notice.kind === "error" ? (
            <AlertCircle size={15} className="shrink-0" />
          ) : (
            <CheckCircle2 size={15} className="shrink-0" />
          )}
          <span>{notice.message}</span>
        </div>
      )}
    </div>
  );
}
