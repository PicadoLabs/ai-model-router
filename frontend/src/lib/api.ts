const API_BASE = (import.meta.env.VITE_API_URL || '').replace(/\/$/, '');
// Keep user-entered admin API keys in memory only (never embed via VITE_* or persist in localStorage)
let storedApiKey: string = '';

// Clean up any legacy key that may have been persisted in localStorage by an earlier build
try {
  if (typeof window !== 'undefined') {
    window.localStorage.removeItem('model_router_api_key');
  }
} catch {
  // Ignore storage access errors in restricted environments
}

export function getApiUrl(endpoint: string): string {
  return endpoint.startsWith('http') ? endpoint : `${API_BASE}${endpoint}`;
}

export function getStoredApiKey(): string {
  return storedApiKey;
}

export function setStoredApiKey(key: string): boolean {
  storedApiKey = key.trim();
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
