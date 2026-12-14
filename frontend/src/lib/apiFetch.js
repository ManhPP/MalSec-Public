// Same-origin API calls authenticate with the HttpOnly session cookie set by
// /api/auth/login. Mutating requests echo the readable malsec_csrf cookie in
// X-CSRF-Token (double-submit; the backend checks it against the signed JWT).
const SAFE_METHODS = ['GET', 'HEAD', 'OPTIONS']

const readCookie = (name) => {
  const entry = document.cookie.split('; ').find(item => item.startsWith(`${name}=`))
  return entry ? decodeURIComponent(entry.slice(name.length + 1)) : ''
}

const originalFetch = window.fetch.bind(window)

window.fetch = (input, init = {}) => {
  const isRequest = input instanceof Request
  const url = new URL(isRequest ? input.url : String(input), window.location.href)
  if (url.origin !== window.location.origin || !url.pathname.startsWith('/api/')) {
    return originalFetch(input, init)
  }
  const method = (init.method || (isRequest ? input.method : 'GET')).toUpperCase()
  const headers = new Headers(init.headers || (isRequest ? input.headers : undefined))
  if (!SAFE_METHODS.includes(method)) headers.set('X-CSRF-Token', readCookie('malsec_csrf'))
  return originalFetch(input, { ...init, headers, credentials: 'include' })
}
