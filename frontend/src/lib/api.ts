const API_BASE = (import.meta.env.VITE_API_URL || '').replace(/\/$/, '');
// Keep user-entered admin API keys in memory instead of clear-text browser storage
let storedApiKeyOverride: string | null = null;

export function getApiUrl(endpoint: string): string {
  return endpoint.startsWith('http') ? endpoint : `${API_BASE}${endpoint}`;
}

export function getStoredApiKey(): string {
  // Distinguish "explicitly cleared" ("") from "no saved override" (null)
  if (storedApiKeyOverride !== null) {
    return storedApiKeyOverride;
  }
  return (import.meta.env.VITE_API_KEY || '').trim();
}

export function setStoredApiKey(key: string): boolean {
  // Store even an empty string so clearing explicitly disables any VITE_API_KEY fallback
  storedApiKeyOverride = key.trim();
  return true;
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
