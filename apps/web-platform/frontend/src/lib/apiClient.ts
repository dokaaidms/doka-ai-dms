import { CLOUD_API_ORIGIN } from './cloudDocuments';
import { getAccessToken, getCurrentUser, refreshSession } from './supabaseAuth';

export const DOKA_API_BASE = `${CLOUD_API_ORIGIN}/api`;

export function getDokaAuthTokenSync(): string | null {
  return getAccessToken() || localStorage.getItem('access_token');
}

export async function getDokaAuthToken(): Promise<string | null> {
  let token = getAccessToken() || localStorage.getItem('access_token');
  if (!token) {
    try {
      await getCurrentUser();
      token = getAccessToken();
    } catch {
      // Unauthenticated caller (e.g., ForgotPassword or local session)
    }
  }
  return token;
}

export async function dokaApiFetch(path: string, options: RequestInit = {}): Promise<Response> {
  const cleanPath = path.startsWith('/api/')
    ? path.slice(4)
    : path === '/api'
      ? ''
      : path.startsWith('/')
        ? path
        : `/${path}`;
  const url = path.startsWith('http') ? path : `${DOKA_API_BASE}${cleanPath}`;

  const buildHeaders = (token: string | null) => {
    const headers = new Headers(options.headers || {});
    if (options.body && !(options.body instanceof FormData) && !headers.has('Content-Type')) {
      headers.set('Content-Type', 'application/json');
    }
    if (token && !headers.has('Authorization')) {
      headers.set('Authorization', `Bearer ${token}`);
    }
    return headers;
  };

  const token = await getDokaAuthToken();
  let response = await fetch(url, { ...options, headers: buildHeaders(token) });
  if (response.status === 401 && getAccessToken()) {
    const refreshed = await refreshSession();
    if (refreshed?.access_token) {
      response = await fetch(url, { ...options, headers: buildHeaders(refreshed.access_token) });
    }
  }
  return response;
}
