const API_BASE = import.meta.env.VITE_API_BASE_URL || "http://localhost:8001";

export function getToken() {
  return window.localStorage.getItem("authToken");
}

export function setToken(token) {
  if (token) {
    window.localStorage.setItem("authToken", token);
  } else {
    window.localStorage.removeItem("authToken");
  }
}

// Accounts share a single token across every tab/device (see
// accounts/models.py — Token.user is a OneToOneField, not per-session), so
// signing out in one tab deletes the exact token another open tab is still
// using. Without this, that other tab would just show DRF's raw "Invalid
// token." text as a generic inline error on whatever it was doing, with no
// indication that the fix is "sign in again." App.jsx listens for this event
// and falls back to the sign-in screen instead.
function notifyUnauthorized() {
  setToken(null);
  window.dispatchEvent(new Event("auth:invalid"));
}

async function request(path, options = {}) {
  const token = getToken();
  const headers = { "Content-Type": "application/json", ...options.headers };
  if (token) headers.Authorization = `Token ${token}`;

  const res = await fetch(`${API_BASE}${path}`, { ...options, headers });
  if (res.status === 401 && token) notifyUnauthorized();
  if (!res.ok) {
    let message = `Request failed (${res.status})`;
    try {
      const body = await res.json();
      message = body.detail || body.error || message;
    } catch {
      // response wasn't JSON — fall back to the generic message
    }
    throw new Error(message);
  }
  if (res.status === 204) return null;
  return res.json();
}

export function requestSignInLink(email) {
  return request("/api/auth/request-link/", {
    method: "POST",
    body: JSON.stringify({ email }),
  });
}

export function fetchMe() {
  return request("/api/auth/me/");
}

export function logout() {
  return request("/api/auth/logout/", { method: "POST" });
}

export function listDocuments() {
  return request("/api/documents/");
}

// The one shared, synthetic document behind the guided product tour — real
// document, real annotations, viewable through the exact same endpoints
// (file/annotations/explain) any real upload uses. See documents/views.py's
// DocumentViewSet.tour.
export function fetchTourDocument() {
  return request("/api/documents/tour/");
}

export function deleteDocument(id) {
  return request(`/api/documents/${id}/`, { method: "DELETE" });
}

export function renameDocument(id, displayName) {
  return request(`/api/documents/${id}/`, {
    method: "PATCH",
    body: JSON.stringify({ display_name: displayName }),
  });
}

export function fetchAnnotations(id, language = "en") {
  return request(`/api/documents/${id}/annotations/?language=${language}`);
}

export function explainTerm(id, term, language = "en") {
  return request(`/api/documents/${id}/explain/`, {
    method: "POST",
    body: JSON.stringify({ term, language }),
  });
}

// The words of a document awaiting review, where they sit on the page, and
// which are hidden from the AI.
export function fetchReview(id) {
  return request(`/api/documents/${id}/review/`);
}

export function saveReview(id, choices) {
  return request(`/api/documents/${id}/review/`, { method: "POST", body: JSON.stringify(choices) });
}

// Locks in the redactions and generates the explanation — takes about a minute.
export function confirmReview(id, choices) {
  return request(`/api/documents/${id}/confirm/`, { method: "POST", body: JSON.stringify(choices) });
}

export function fetchDocumentFile(id) {
  return fetchBlob(`/api/documents/${id}/file/`);
}

// A photo upload as a JPEG any browser can show, the right way up.
export function fetchDocumentPreview(id) {
  return fetchBlob(`/api/documents/${id}/preview/`);
}

async function fetchBlob(path) {
  const token = getToken();
  const headers = {};
  if (token) headers.Authorization = `Token ${token}`;

  // A plain <iframe src="..."> load can't attach an Authorization header,
  // so the PDF is fetched here and handed to the viewer as a blob URL instead.
  const res = await fetch(`${API_BASE}${path}`, { headers });
  if (res.status === 401 && token) notifyUnauthorized();
  if (!res.ok) throw new Error(`Failed to load file (${res.status})`);
  return res.blob();
}

export async function uploadDocument(file, displayName) {
  const token = getToken();
  const headers = {};
  if (token) headers.Authorization = `Token ${token}`;

  const formData = new FormData();
  formData.append("file", file);
  if (displayName) formData.append("display_name", displayName);

  // Deliberately not using request() here — a multipart upload needs the
  // browser to set its own Content-Type (with the boundary), not the
  // "application/json" header request() always adds.
  const res = await fetch(`${API_BASE}/api/documents/`, {
    method: "POST",
    headers,
    body: formData,
  });
  if (res.status === 401 && token) notifyUnauthorized();
  if (!res.ok) {
    let message = `Upload failed (${res.status})`;
    try {
      const body = await res.json();
      message = body.detail || body.file?.[0] || body.display_name?.[0] || message;
    } catch {
      // response wasn't JSON — fall back to the generic message
    }
    throw new Error(message);
  }
  return res.json();
}
