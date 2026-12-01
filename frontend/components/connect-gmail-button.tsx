"use client";

import { useEffect, useState } from "react";
import { AlertCircle, ArrowUpRight, LoaderCircle, Mail } from "lucide-react";

type ConnectGmailButtonProps = {
  hotelId: number | null;
  onChooseHotel?: () => void;
};

export default function ConnectGmailButton({
  hotelId,
  onChooseHotel,
}: ConnectGmailButtonProps) {
  const [needsHotel, setNeedsHotel] = useState(false);
  const [connecting, setConnecting] = useState(false);

  useEffect(() => {
    setNeedsHotel(false);
    setConnecting(false);
  }, [hotelId]);

  function handleConnect() {
    if (hotelId === null) {
      setNeedsHotel(true);
      onChooseHotel?.();
      return;
    }

    setNeedsHotel(false);
    setConnecting(true);
    // Use a full browser navigation so Google's OAuth redirect actually opens.
    window.location.assign(`/api/gmail/connect?hotel_id=${hotelId}`);
  }

  return (
    <div className="relative">
      <button
        type="button"
        onClick={handleConnect}
        disabled={connecting}
        aria-describedby={needsHotel ? "gmail-hotel-help" : undefined}
        className="group inline-flex h-11 items-center justify-center gap-2 rounded-xl border border-teal-200 bg-gradient-to-r from-teal-50 via-white to-cyan-50 px-3.5 text-sm font-bold text-[#17666c] shadow-sm transition-all duration-200 hover:-translate-y-0.5 hover:border-teal-300 hover:shadow-md focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-teal-500 focus-visible:ring-offset-2 disabled:cursor-wait disabled:opacity-70"
      >
        <span className="flex h-7 w-7 items-center justify-center rounded-lg bg-white text-[#d34836] shadow-sm ring-1 ring-slate-100">
          {connecting ? (
            <LoaderCircle size={17} className="animate-spin text-teal-700" />
          ) : (
            <Mail size={17} strokeWidth={2.2} />
          )}
        </span>
        <span className="whitespace-nowrap">
          {connecting ? "Opening Google…" : "Connect Gmail"}
        </span>
        {!connecting && (
          <ArrowUpRight
            size={15}
            className="text-teal-600 transition-transform group-hover:-translate-y-0.5 group-hover:translate-x-0.5"
          />
        )}
      </button>

      {needsHotel && (
        <div
          id="gmail-hotel-help"
          role="alert"
          className="absolute left-0 top-full z-30 mt-2 flex w-64 items-start gap-2 rounded-xl border border-amber-200 bg-white px-3 py-2.5 text-xs font-medium leading-relaxed text-slate-700 shadow-lg"
        >
          <AlertCircle size={16} className="mt-0.5 shrink-0 text-amber-600" />
          Select a specific hotel from the dropdown first.
        </div>
      )}
    </div>
  );
}
