const API_BASE = (import.meta.env.VITE_API_URL || '').replace(/\/$/, '');
const API_KEY_STORAGE_KEY = 'model_router_api_key';

export function getApiUrl(endpoint: string): string {
  return endpoint.startsWith('http') ? endpoint : `${API_BASE}${endpoint}`;
}

export function getStoredApiKey(): string {
  try {
    const stored = typeof window !== 'undefined' ? window.localStorage.getItem(API_KEY_STORAGE_KEY) : null;
    // Distinguish "explicitly cleared" ("") from "no saved override" (null)
    if (stored !== null) {
      return stored.trim();
    }
  } catch {
    // Ignore storage access errors in restricted environments
  }
  return (import.meta.env.VITE_API_KEY || '').trim();
}

export function setStoredApiKey(key: string): boolean {
  try {
    if (typeof window === 'undefined') return false;
    // Persist even an empty string so clearing explicitly disables any VITE_API_KEY fallback
    window.localStorage.setItem(API_KEY_STORAGE_KEY, key.trim());
    return true;
  } catch {
    return false;
  }
}

export async function fetchApi<T>(endpoint: string, options?: RequestInit): Promise<T> {
  const url = getApiUrl(endpoint);
  const headers = new Headers(options?.headers);
  if (!headers.has('Content-Type')) {
    headers.set('Content-Type', 'application/json');
  }
  const apiKey = getStoredApiKey();
  if (apiKey && !headers.has('X-API-Key') && !headers.has('Authorization')) {
    headers.set('X-API-Key', apiKey);
  }

  const res = await fetch(url, {
    ...options,
    headers,
  });
  if (!res.ok) {
    const errData = await res.json().catch(() => ({ detail: res.statusText }));
    throw new Error(errData.detail || `Request failed with status ${res.status}`);
  }
  return res.json();
}
