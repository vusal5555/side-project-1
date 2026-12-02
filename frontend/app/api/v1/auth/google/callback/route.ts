import { NextRequest, NextResponse } from "next/server";

export async function GET(request: NextRequest) {
  // 1. Get the OAuth state cookie from the browser
  const stateCookie = request.cookies.get("gmail_oauth_state")?.value;

  if (!stateCookie) {
    return NextResponse.json(
      { error: "Missing OAuth state cookie" },
      { status: 400 },
    );
  }

  // 2. Build the FastAPI callback URL
  const backendUrl = process.env.FASTAPI_URL;

  if (!backendUrl) {
    return NextResponse.json(
      { error: "Backend is not configured" },
      { status: 500 },
    );
  }

  const url = new URL("/api/v1/auth/google/callback", backendUrl);

  // 3. Forward Google's response parameters
  for (const key of ["code", "state", "error"]) {
    const value = request.nextUrl.searchParams.get(key);

    if (value !== null) {
      url.searchParams.set(key, value);
    }
  }

  // 4. Forward the request to FastAPI
  let response: Response;

  try {
    response = await fetch(url, {
      headers: {
        Cookie: `gmail_oauth_state=${stateCookie}`,
      },
      cache: "no-store",
      redirect: "manual",
    });
  } catch {
    return NextResponse.json(
      { error: "Could not reach backend" },
      { status: 502 },
    );
  }

  // 5. Return the backend result to the browser
  const result = await response.json();

  const nextResponse = NextResponse.json(result, {
    status: response.status,
  });

  // 6. Remove the temporary OAuth cookie
  nextResponse.cookies.set("gmail_oauth_state", "", {
    path: "/api/v1/auth/google/callback",
    httpOnly: true,
    secure: process.env.NODE_ENV === "production",
    sameSite: "lax",
    maxAge: 0,
  });

  return NextResponse.redirect(new URL("/?gmail=connected", request.url));
}
