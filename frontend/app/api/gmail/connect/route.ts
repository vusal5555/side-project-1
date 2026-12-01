import { auth } from "@clerk/nextjs/server";
import { NextRequest, NextResponse } from "next/server";

export async function GET(request: NextRequest) {
  const hotelId = request.nextUrl.searchParams.get("hotel_id");

  if (!hotelId || !/^[1-9]\d*$/.test(hotelId)) {
    return NextResponse.json({ error: "Invalid hotel ID" }, { status: 400 });
  }

  const { userId, orgId, getToken } = await auth();

  if (!userId || !orgId) {
    return NextResponse.json({ error: "Not authenticated" }, { status: 401 });
  }

  const token = await getToken();

  if (!token) {
    return NextResponse.json(
      { error: "Missing authentication token" },
      { status: 401 },
    );
  }

  const backendUrl = process.env.FASTAPI_URL;

  if (!backendUrl) {
    return NextResponse.json(
      { error: "Backend is not configured" },
      { status: 500 },
    );
  }

  const response = await fetch(
    `${backendUrl}/api/v1/hotels/${hotelId}/gmail/connect`,
    {
      headers: {
        Authorization: `Bearer ${token}`,
      },
      redirect: "manual",
      cache: "no-store",
    },
  );

  const location = response.headers.get("location");
  const stateCookie = response.headers.get("set-cookie");

  if (
    ![302, 303, 307, 308].includes(response.status) ||
    !location ||
    !stateCookie ||
    new URL(location).origin !== "https://accounts.google.com"
  ) {
    return NextResponse.json(
      { error: "Could not start Gmail connection" },
      { status: 502 },
    );
  }

  const redirect = NextResponse.redirect(location, 303);
  redirect.headers.append("set-cookie", stateCookie);

  return redirect;
}
