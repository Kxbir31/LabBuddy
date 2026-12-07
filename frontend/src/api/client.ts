import type { ApiEnvelope } from "../types/api";

const TOKEN_STORAGE_KEY = "labbuddy_token";

export function getStoredToken(): string | null {
  return sessionStorage.getItem(TOKEN_STORAGE_KEY);
}

export function storeToken(token: string): void {
  sessionStorage.setItem(TOKEN_STORAGE_KEY, token);
}

export function clearStoredToken(): void {
  sessionStorage.removeItem(TOKEN_STORAGE_KEY);
}

export class ApiError extends Error {
  status: number;
  constructor(message: string, status: number) {
    super(message);
    this.status = status;
  }
}

let onUnauthorizedCallback: (() => void) | null = null;

export function setOnUnauthorized(cb: (() => void) | null): void {
  onUnauthorizedCallback = cb;
}

export async function apiFetch<T>(
  path: string,
  options: RequestInit = {}
): Promise<T> {
  const token = getStoredToken();
  const headers = new Headers(options.headers || {});
  if (token) {
    headers.set("Authorization", `Bearer ${token}`);
  }

  const res = await fetch(path, { ...options, headers });
  let payload: ApiEnvelope<T> | null = null;
  try {
    payload = (await res.json()) as ApiEnvelope<T>;
  } catch {
    payload = null;
  }

  if (!res.ok || (payload && payload.success === false)) {
    const msg =
      (payload && (payload.message || payload.error?.detail)) ||
      `Request failed (${res.status})`;
    if (
      res.status === 401 &&
      token &&
      !path.startsWith("/api/v1/auth/login")
    ) {
      clearStoredToken();
      onUnauthorizedCallback?.();
    }
    throw new ApiError(msg, res.status);
  }

  return (payload ? payload.data : null) as T;
}

export function uploadWithProgress<T>(
  path: string,
  formData: FormData,
  onProgress?: (percent: number | null) => void
): Promise<T> {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", path);
    const token = getStoredToken();
    if (token) {
      xhr.setRequestHeader("Authorization", `Bearer ${token}`);
    }

    xhr.upload.onprogress = (event) => {
      if (event.lengthComputable && onProgress) {
        onProgress(Math.round((event.loaded / event.total) * 100));
      } else if (onProgress) {
        onProgress(null);
      }
    };

    xhr.onload = () => {
      let payload: ApiEnvelope<T> | null = null;
      try {
        payload = JSON.parse(xhr.responseText) as ApiEnvelope<T>;
      } catch {
        payload = null;
      }

      if (xhr.status < 200 || xhr.status >= 300 || (payload && payload.success === false)) {
        const msg =
          (payload && (payload.message || payload.error?.detail)) ||
          `Upload failed (${xhr.status})`;
        if (xhr.status === 401 && token) {
          clearStoredToken();
          onUnauthorizedCallback?.();
        }
        reject(new ApiError(msg, xhr.status));
        return;
      }
      resolve((payload ? payload.data : null) as T);
    };

    xhr.onerror = () => {
      reject(new ApiError("Network error during upload.", 0));
    };

    xhr.send(formData);
  });
}
